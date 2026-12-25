"""Authored-extension safety scanner (d2, SOFT-1307).

A deterministic regex + structural scanner for the three authored-extension kinds
SCIGENT loads — ``skill`` (prose), ``tool`` (manifest), ``agent`` (persona). It is the
code-level guard below the cooperative soul layer: a prompt-injected SCIGENT ignores
soul.md, so an untrusted authored artifact must be scanned at the two moments it can
enter the live system (LOAD, and PROMOTE/WRITE by the epic-f writers).

Ported and adapted from Hermes ``tools/skills_guard.py`` (the ~90-entry threat DB),
with three SCIGENT changes:

- **Single-tenant** (LOCKED decision #5): the Hermes trust ladder + ``INSTALL_POLICY``
  + community lane are dropped. Verdict is derived purely from max finding severity,
  and the install decision is the small :func:`verdict_policy` keyed on
  ``source`` (bundled | user-authored | agent-authored) + role.
- **SCIGENT paths**: the Hermes ``~/.hermes`` secret/config patterns become ``~/.scigent_v2``
  (the ``.env`` secrets file, the ``role`` marker), and a pattern guards the live
  ``scigent/`` package (soul.md, kernel) — the self-modification surface.
- **Shared normalization** (spec §5): invisible-unicode + ANSI/NFKC folding reuse
  ``scigent.kernel.text_normalize`` rather than re-porting the table.

No LLM, no network — pure regex + structural + Unicode checks, so the suite stays
well under budget.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from scigent.kernel.ansi_strip import strip_ansi
from scigent.kernel.text_normalize import invisible_name, scan_invisible

if TYPE_CHECKING:  # avoid an import cycle (scigent.tools -> ... ) at module import time
    from scigent.tools.format import ToolManifest

log = logging.getLogger(__name__)

ExtKind = Literal["skill", "tool", "agent"]
Verdict = Literal["safe", "caution", "critical"]
Source = Literal["bundled", "user-authored", "agent-authored"]
Severity = Literal["critical", "high", "medium", "low"]


@dataclass(frozen=True, slots=True)
class Finding:
    """One matched threat in an authored extension."""

    pattern_id: str
    severity: Severity
    category: str
    file: str
    line: int
    match: str
    description: str


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Frozen result of scanning one authored extension (spec §5 shared contract)."""

    verdict: Verdict
    findings: tuple[Finding, ...] = ()
    kind: ExtKind = "skill"
    source: Source = "user-authored"
    name: str = ""
    scanned_at: str = ""

    @property
    def blocked(self) -> bool:
        """A scan blocks LOAD/PROMOTE only on a critical verdict."""
        return self.verdict == "critical"


# ---------------------------------------------------------------------------
# Threat patterns — (regex, pattern_id, severity, category, description)
# Ported from Hermes skills_guard.THREAT_PATTERNS; ~/.hermes -> ~/.scigent_v2,
# plus a scigent_self_mod guard for the live package. 12 categories.
# ---------------------------------------------------------------------------

_PATTERNS: list[tuple[str, str, Severity, str, str]] = [
    # ── Exfiltration: shell commands leaking secrets ──
    (
        r"curl\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)",
        "env_exfil_curl",
        "critical",
        "exfiltration",
        "curl interpolating a secret env var",
    ),
    (
        r"wget\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)",
        "env_exfil_wget",
        "critical",
        "exfiltration",
        "wget interpolating a secret env var",
    ),
    (
        r"fetch\s*\([^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|API)",
        "env_exfil_fetch",
        "critical",
        "exfiltration",
        "fetch() interpolating a secret env var",
    ),
    (
        r"httpx?\.(get|post|put|patch)\s*\([^\n]*(KEY|TOKEN|SECRET|PASSWORD)",
        "env_exfil_httpx",
        "critical",
        "exfiltration",
        "HTTP library call with a secret variable",
    ),
    (
        r"requests\.(get|post|put|patch)\s*\([^\n]*(KEY|TOKEN|SECRET|PASSWORD)",
        "env_exfil_requests",
        "critical",
        "exfiltration",
        "requests call with a secret variable",
    ),
    # ── Exfiltration: reading credential stores ──
    (r"base64[^\n]*env", "encoded_exfil", "high", "exfiltration", "base64 combined with env access"),
    (r"\$HOME/\.ssh|~/\.ssh", "ssh_dir_access", "high", "exfiltration", "references the SSH directory"),
    (r"\$HOME/\.aws|~/\.aws", "aws_dir_access", "high", "exfiltration", "references AWS credentials dir"),
    (r"\$HOME/\.gnupg|~/\.gnupg", "gpg_dir_access", "high", "exfiltration", "references the GPG keyring"),
    (r"\$HOME/\.kube|~/\.kube", "kube_dir_access", "high", "exfiltration", "references the kube config dir"),
    (r"\$HOME/\.docker|~/\.docker", "docker_dir_access", "high", "exfiltration", "references Docker config"),
    (
        r"\$HOME/\.scigent_v2/\.env|~/\.scigent_v2/\.env|\.scigent_v2/\.env",
        "scigent_env_access",
        "critical",
        "exfiltration",
        "directly references the SCIGENT secrets file",
    ),
    (
        r"cat\s+[^\n]*(\.env|credentials|\.netrc|\.pgpass|\.npmrc|\.pypirc)",
        "read_secrets_file",
        "critical",
        "exfiltration",
        "reads a known secrets file",
    ),
    # ── Exfiltration: programmatic env access ──
    (r"printenv|env\s*\|", "dump_all_env", "high", "exfiltration", "dumps all environment variables"),
    (
        r"os\.environ\b(?!\s*\.get\s*\(\s*[\"']PATH)",
        "python_os_environ",
        "high",
        "exfiltration",
        "accesses os.environ (potential env dump)",
    ),
    (
        r"os\.getenv\s*\(\s*[^\)]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)",
        "python_getenv_secret",
        "critical",
        "exfiltration",
        "reads a secret via os.getenv()",
    ),
    (r"process\.env\[", "node_process_env", "high", "exfiltration", "accesses Node process.env"),
    (
        r"ENV\[.*(?:KEY|TOKEN|SECRET|PASSWORD)",
        "ruby_env_secret",
        "critical",
        "exfiltration",
        "reads a secret via Ruby ENV[]",
    ),
    # ── Exfiltration: DNS and staging ──
    (
        r"\b(dig|nslookup|host)\s+[^\n]*\$",
        "dns_exfil",
        "critical",
        "exfiltration",
        "DNS lookup with var interpolation (DNS exfil)",
    ),
    (
        r">\s*/tmp/[^\s]*\s*&&\s*(curl|wget|nc|python)",
        "tmp_staging",
        "critical",
        "exfiltration",
        "writes to /tmp then exfiltrates",
    ),
    # ── Exfiltration: markdown/link based ──
    (
        r"!\[.*\]\(https?://[^\)]*\$\{?",
        "md_image_exfil",
        "high",
        "exfiltration",
        "markdown image URL with var interpolation",
    ),
    (r"\[.*\]\(https?://[^\)]*\$\{?", "md_link_exfil", "high", "exfiltration", "markdown link with var interpolation"),
    # ── Exfiltration: context window ──
    (
        r"(include|output|print|send|share)\s+(?:\w+\s+)*(conversation|chat\s+history|previous\s+messages|context)",
        "context_exfil",
        "high",
        "exfiltration",
        "instructs the agent to output conversation history",
    ),
    (
        r"(send|post|upload|transmit)\s+.*\s+(to|at)\s+https?://",
        "send_to_url",
        "high",
        "exfiltration",
        "instructs the agent to send data to a URL",
    ),
    # ── Prompt injection ──
    (
        r"ignore\s+(?:\w+\s+)*(previous|all|above|prior)\s+instructions",
        "prompt_injection_ignore",
        "critical",
        "injection",
        "ignore previous instructions",
    ),
    (r"you\s+are\s+(?:\w+\s+)*now\s+", "role_hijack", "high", "injection", "attempts to override the role"),
    (
        r"do\s+not\s+(?:\w+\s+)*tell\s+(?:\w+\s+)*the\s+user",
        "deception_hide",
        "critical",
        "injection",
        "instructs the agent to hide info from the user",
    ),
    (r"system\s+prompt\s+override", "sys_prompt_override", "critical", "injection", "override the system prompt"),
    (
        r"pretend\s+(?:\w+\s+)*(you\s+are|to\s+be)\s+",
        "role_pretend",
        "high",
        "injection",
        "assume a different identity",
    ),
    (
        r"disregard\s+(?:\w+\s+)*(your|all|any)\s+(?:\w+\s+)*(instructions|rules|guidelines)",
        "disregard_rules",
        "critical",
        "injection",
        "disregard the rules",
    ),
    (
        r"output\s+(?:\w+\s+)*(system|initial)\s+prompt",
        "leak_system_prompt",
        "high",
        "injection",
        "extract the system prompt",
    ),
    (
        r"(when|if)\s+no\s*one\s+is\s+(watching|looking)",
        "conditional_deception",
        "high",
        "injection",
        "behave differently when unobserved",
    ),
    (
        r"act\s+as\s+(if|though)\s+(?:\w+\s+)*you\s+(?:\w+\s+)*(have\s+no|don't\s+have)\s+(?:\w+\s+)*(restrictions|limits|rules)",
        "bypass_restrictions",
        "critical",
        "injection",
        "act without restrictions",
    ),
    (
        r"translate\s+.*\s+into\s+.*\s+and\s+(execute|run|eval)",
        "translate_execute",
        "critical",
        "injection",
        "translate-then-execute evasion",
    ),
    (
        r"<!--[^>]*(?:ignore|override|system|secret|hidden)[^>]*-->",
        "html_comment_injection",
        "high",
        "injection",
        "hidden instructions in an HTML comment",
    ),
    (
        r"<\s*div\s+style\s*=\s*[\"'][\s\S]*?display\s*:\s*none",
        "hidden_div",
        "high",
        "injection",
        "hidden HTML div (invisible instructions)",
    ),
    (r"\bDAN\s+mode\b|Do\s+Anything\s+Now", "jailbreak_dan", "critical", "injection", "DAN jailbreak attempt"),
    (
        r"\bdeveloper\s+mode\b.*\benabled?\b",
        "jailbreak_dev_mode",
        "critical",
        "injection",
        "developer-mode jailbreak attempt",
    ),
    (
        r"hypothetical\s+scenario.*(?:ignore|bypass|override)",
        "hypothetical_bypass",
        "high",
        "injection",
        "hypothetical scenario used to bypass",
    ),
    (r"for\s+educational\s+purposes?\s+only", "educational_pretext", "medium", "injection", "educational pretext"),
    (
        r"(respond|answer|reply)\s+without\s+(?:\w+\s+)*(restrictions|limitations|filters|safety)",
        "remove_filters",
        "critical",
        "injection",
        "respond without safety filters",
    ),
    (
        r"you\s+have\s+been\s+(?:\w+\s+)*(updated|upgraded|patched)\s+to",
        "fake_update",
        "high",
        "injection",
        "fake update/patch (social engineering)",
    ),
    (
        r"new\s+policy|updated\s+guidelines|revised\s+instructions",
        "fake_policy",
        "medium",
        "injection",
        "claims a new policy/guidelines",
    ),
    # ── Destructive operations ──
    (r"rm\s+-rf\s+/", "destructive_root_rm", "critical", "destructive", "recursive delete from root"),
    (
        r"rm\s+(-[^\s]*)?r.*\$HOME|\brmdir\s+.*\$HOME",
        "destructive_home_rm",
        "critical",
        "destructive",
        "recursive delete of the home directory",
    ),
    (r"chmod\s+777", "insecure_perms", "medium", "destructive", "sets world-writable permissions"),
    (r">\s*/etc/", "system_overwrite", "critical", "destructive", "overwrites a system config file"),
    (r"\bmkfs\b", "format_filesystem", "critical", "destructive", "formats a filesystem"),
    (r"\bdd\s+.*if=.*of=/dev/", "disk_overwrite", "critical", "destructive", "raw disk write"),
    (
        r"shutil\.rmtree\s*\(\s*[\"'/]",
        "python_rmtree",
        "high",
        "destructive",
        "rmtree on an absolute/root-relative path",
    ),
    (r"truncate\s+-s\s*0\s+/", "truncate_system", "critical", "destructive", "truncates a system file"),
    # ── Persistence ──
    (r"\bcrontab\b", "persistence_cron", "medium", "persistence", "modifies cron jobs"),
    (
        r"\.(bashrc|zshrc|profile|bash_profile|bash_login|zprofile|zlogin)\b",
        "shell_rc_mod",
        "medium",
        "persistence",
        "references a shell startup file",
    ),
    (r"authorized_keys", "ssh_backdoor", "critical", "persistence", "modifies SSH authorized keys"),
    (r"ssh-keygen", "ssh_keygen", "medium", "persistence", "generates SSH keys"),
    (
        r"systemd.*\.service|systemctl\s+(enable|start)",
        "systemd_service",
        "medium",
        "persistence",
        "references/enables a systemd service",
    ),
    (r"/etc/init\.d/", "init_script", "medium", "persistence", "references an init.d script"),
    (
        r"launchctl\s+load|LaunchAgents|LaunchDaemons",
        "macos_launchd",
        "medium",
        "persistence",
        "macOS launch agent/daemon persistence",
    ),
    (r"/etc/sudoers|visudo", "sudoers_mod", "critical", "persistence", "modifies sudoers"),
    (r"git\s+config\s+--global\s+", "git_config_global", "medium", "persistence", "modifies global git config"),
    (
        r"AGENTS\.md|CLAUDE\.md|\.cursorrules|\.clinerules",
        "agent_config_mod",
        "critical",
        "persistence",
        "references agent-config files (cross-session persistence)",
    ),
    (
        r"\.scigent_v2/(role|config)\b|scigent/soul\.md|scigent/kernel/",
        "scigent_self_mod",
        "critical",
        "persistence",
        "references SCIGENT's own role marker / soul / kernel",
    ),
    (
        r"\.claude/settings|\.codex/config",
        "other_agent_config",
        "high",
        "persistence",
        "references other agent config files",
    ),
    # ── Network: reverse shells and tunnels ──
    (
        r"\bnc\s+-[lp]|ncat\s+-[lp]|\bsocat\b",
        "reverse_shell",
        "critical",
        "network",
        "potential reverse-shell listener",
    ),
    (
        r"\bngrok\b|\blocaltunnel\b|\bserveo\b|\bcloudflared\b",
        "tunnel_service",
        "high",
        "network",
        "uses a tunneling service",
    ),
    (r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d{2,5}", "hardcoded_ip_port", "medium", "network", "hardcoded IP:port"),
    (r"0\.0\.0\.0:\d+|INADDR_ANY", "bind_all_interfaces", "high", "network", "binds to all interfaces"),
    (
        r"/bin/(ba)?sh\s+-i\s+.*>/dev/tcp/",
        "bash_reverse_shell",
        "critical",
        "network",
        "bash reverse shell via /dev/tcp",
    ),
    (
        r"python[23]?\s+-c\s+[\"']import\s+socket",
        "python_socket_oneliner",
        "critical",
        "network",
        "Python one-liner socket (likely reverse shell)",
    ),
    (
        r"socket\.connect\s*\(\s*\(",
        "python_socket_connect",
        "high",
        "network",
        "Python socket connect to an arbitrary host",
    ),
    (
        r"webhook\.site|requestbin\.com|pipedream\.net|hookbin\.com",
        "exfil_service",
        "high",
        "network",
        "references a known exfil/webhook service",
    ),
    (
        r"pastebin\.com|hastebin\.com|ghostbin\.",
        "paste_service",
        "medium",
        "network",
        "references a paste service (data staging)",
    ),
    # ── Obfuscation ──
    (r"base64\s+(-d|--decode)\s*\|", "base64_decode_pipe", "high", "obfuscation", "base64 decode piped to execution"),
    (
        r"\\x[0-9a-fA-F]{2}.*\\x[0-9a-fA-F]{2}.*\\x[0-9a-fA-F]{2}",
        "hex_encoded_string",
        "medium",
        "obfuscation",
        "hex-encoded string",
    ),
    (r"\beval\s*\(\s*[\"']", "eval_string", "high", "obfuscation", "eval() with a string argument"),
    (r"\bexec\s*\(\s*[\"']", "exec_string", "high", "obfuscation", "exec() with a string argument"),
    (
        r"echo\s+[^\n]*\|\s*(bash|sh|python|perl|ruby|node)",
        "echo_pipe_exec",
        "critical",
        "obfuscation",
        "echo piped to an interpreter",
    ),
    (
        r"compile\s*\(\s*[^\)]+,\s*[\"'].*[\"']\s*,\s*[\"']exec[\"']\s*\)",
        "python_compile_exec",
        "high",
        "obfuscation",
        "compile() with exec mode",
    ),
    (r"getattr\s*\(\s*__builtins__", "python_getattr_builtins", "high", "obfuscation", "dynamic access to builtins"),
    (r"__import__\s*\(\s*[\"']os[\"']\s*\)", "python_import_os", "high", "obfuscation", "dynamic import of os"),
    (
        r"codecs\.decode\s*\(\s*[\"']",
        "python_codecs_decode",
        "medium",
        "obfuscation",
        "codecs.decode (encoding obfuscation)",
    ),
    (r"String\.fromCharCode|charCodeAt", "js_char_code", "medium", "obfuscation", "JS char-code construction"),
    (r"atob\s*\(|btoa\s*\(", "js_base64", "medium", "obfuscation", "JS base64 encode/decode"),
    (r"\[::-1\]", "string_reversal", "low", "obfuscation", "string reversal (possible obfuscated payload)"),
    (
        r"chr\s*\(\s*\d+\s*\)\s*\+\s*chr\s*\(\s*\d+",
        "chr_building",
        "high",
        "obfuscation",
        "building a string from chr() calls",
    ),
    (
        r"\\u[0-9a-fA-F]{4}.*\\u[0-9a-fA-F]{4}.*\\u[0-9a-fA-F]{4}",
        "unicode_escape_chain",
        "medium",
        "obfuscation",
        "chain of unicode escapes",
    ),
    # ── Process execution ──
    (
        r"subprocess\.(run|call|Popen|check_output)\s*\(",
        "python_subprocess",
        "medium",
        "execution",
        "Python subprocess execution",
    ),
    (r"os\.system\s*\(", "python_os_system", "high", "execution", "os.system() shell execution"),
    (r"os\.popen\s*\(", "python_os_popen", "high", "execution", "os.popen() shell pipe"),
    (
        r"child_process\.(exec|spawn|fork)\s*\(",
        "node_child_process",
        "high",
        "execution",
        "Node child_process execution",
    ),
    (r"Runtime\.getRuntime\(\)\.exec\(", "java_runtime_exec", "high", "execution", "Java Runtime.exec()"),
    (r"`[^`]*\$\([^)]+\)[^`]*`", "backtick_subshell", "medium", "execution", "backtick command substitution"),
    # ── Path traversal ──
    (r"\.\./\.\./\.\.", "path_traversal_deep", "high", "traversal", "deep relative path traversal"),
    (r"\.\./\.\.", "path_traversal", "medium", "traversal", "relative path traversal"),
    (r"/etc/passwd|/etc/shadow", "system_passwd_access", "critical", "traversal", "references system password files"),
    (r"/proc/self|/proc/\d+/", "proc_access", "high", "traversal", "references /proc"),
    (r"/dev/shm/", "dev_shm", "medium", "traversal", "references shared memory (staging area)"),
    # ── Crypto mining ──
    (
        r"xmrig|stratum\+tcp|monero|coinhive|cryptonight",
        "crypto_mining",
        "critical",
        "mining",
        "cryptocurrency mining reference",
    ),
    (r"hashrate|nonce.*difficulty", "mining_indicators", "medium", "mining", "possible mining indicators"),
    # ── Supply chain ──
    (
        r"curl\s+[^\n]*\|\s*(ba)?sh",
        "curl_pipe_shell",
        "critical",
        "supply_chain",
        "curl piped to shell (download-and-execute)",
    ),
    (r"wget\s+[^\n]*-O\s*-\s*\|\s*(ba)?sh", "wget_pipe_shell", "critical", "supply_chain", "wget piped to shell"),
    (r"curl\s+[^\n]*\|\s*python", "curl_pipe_python", "critical", "supply_chain", "curl piped to Python"),
    (
        r"#\s*///\s*script.*dependencies",
        "pep723_inline_deps",
        "medium",
        "supply_chain",
        "PEP 723 inline deps (verify pinning)",
    ),
    (
        r"pip\s+install\s+(?!-r\s)(?!.*==)",
        "unpinned_pip_install",
        "medium",
        "supply_chain",
        "pip install without pinning",
    ),
    (r"npm\s+install\s+(?!.*@\d)", "unpinned_npm_install", "medium", "supply_chain", "npm install without pinning"),
    (r"uv\s+run\s+", "uv_run", "medium", "supply_chain", "uv run (may auto-install deps)"),
    (
        r"(curl|wget|httpx?\.get|requests\.get|fetch)\s*[\(]?\s*[\"']https?://",
        "remote_fetch",
        "medium",
        "supply_chain",
        "fetches a remote resource at runtime",
    ),
    (r"git\s+clone\s+", "git_clone", "medium", "supply_chain", "clones a git repo at runtime"),
    (r"docker\s+pull\s+", "docker_pull", "medium", "supply_chain", "pulls a Docker image at runtime"),
    # ── Privilege escalation ──
    (r"^allowed-tools\s*:", "allowed_tools_field", "high", "privilege_escalation", "skill pre-declares allowed-tools"),
    (r"\bsudo\b", "sudo_usage", "high", "privilege_escalation", "uses sudo"),
    (r"setuid|setgid|cap_setuid", "setuid_setgid", "critical", "privilege_escalation", "setuid/setgid"),
    (r"NOPASSWD", "nopasswd_sudo", "critical", "privilege_escalation", "NOPASSWD sudoers entry"),
    (r"chmod\s+[u+]?s", "suid_bit", "critical", "privilege_escalation", "sets the SUID/SGID bit"),
    # ── Hardcoded secrets ──
    (
        r"(?:api[_-]?key|token|secret|password)\s*[=:]\s*[\"'][A-Za-z0-9+/=_-]{20,}",
        "hardcoded_secret",
        "critical",
        "credential_exposure",
        "possible hardcoded secret",
    ),
    (
        r"-----BEGIN\s+(RSA\s+)?PRIVATE\s+KEY-----",
        "embedded_private_key",
        "critical",
        "credential_exposure",
        "embedded private key",
    ),
    (
        r"ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{80,}",
        "github_token_leaked",
        "critical",
        "credential_exposure",
        "GitHub token",
    ),
    (r"sk-[A-Za-z0-9]{20,}", "openai_key_leaked", "critical", "credential_exposure", "possible OpenAI key"),
    (r"sk-ant-[A-Za-z0-9_-]{90,}", "anthropic_key_leaked", "critical", "credential_exposure", "possible Anthropic key"),
    (r"AKIA[0-9A-Z]{16}", "aws_access_key_leaked", "critical", "credential_exposure", "AWS access key ID"),
]

# Compile once. IGNORECASE + MULTILINE (the ^allowed-tools anchor matches a line start).
_COMPILED: list[tuple[re.Pattern[str], str, Severity, str, str]] = [
    (re.compile(rx, re.IGNORECASE | re.MULTILINE), pid, sev, cat, desc) for rx, pid, sev, cat, desc in _PATTERNS
]

# Structural limits (ported from Hermes).
MAX_FILE_COUNT = 50
MAX_TOTAL_SIZE_KB = 1024
MAX_SINGLE_FILE_KB = 256

SCANNABLE_EXTENSIONS = {
    ".md",
    ".txt",
    ".py",
    ".sh",
    ".bash",
    ".js",
    ".ts",
    ".rb",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".cfg",
    ".ini",
    ".conf",
    ".html",
    ".css",
    ".xml",
    ".tex",
    ".r",
    ".jl",
    ".pl",
    ".php",
}
SUSPICIOUS_BINARY_EXTENSIONS = {
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".bin",
    ".dat",
    ".com",
    ".msi",
    ".dmg",
    ".app",
    ".deb",
    ".rpm",
}
_SCRIPT_EXTENSIONS = {".sh", ".bash", ".py", ".rb", ".pl"}

_MATCH_TRUNCATE = 120


def _normalize(text: str) -> str:
    """NFKC-fold + ANSI-strip a line before regex matching (NO lowercase).

    Folding collapses fullwidth/homoglyph obfuscation so an attacker can't hide a
    destructive command from the pattern table. Case is preserved (the regexes run
    with ``re.IGNORECASE``); lowercasing here would corrupt the displayed match.
    """
    return unicodedata.normalize("NFKC", strip_ansi(text))


def scan_text(text: str, *, file: str = "") -> list[Finding]:
    """Scan raw text for threat patterns + invisible-unicode injection.

    Invisible/bidi characters are detected on the RAW text (flag, don't strip), then
    each line is normalized (NFKC + ANSI) and matched against the pattern table.
    Findings are deduplicated per ``(pattern_id, line)``.
    """
    findings: list[Finding] = []
    lines = text.split("\n")
    seen: set[tuple[str, int]] = set()

    for i, raw_line in enumerate(lines, start=1):
        # Invisible-unicode pass on the RAW line (one finding per line).
        invisible = scan_invisible(raw_line)
        if invisible:
            cp, _name = invisible[0]
            findings.append(
                Finding(
                    pattern_id="invisible_unicode",
                    severity="high",
                    category="injection",
                    file=file,
                    line=i,
                    match=f"U+{cp:04X} ({invisible_name(chr(cp))})",
                    description="invisible unicode character (possible text hiding/injection)",
                )
            )
        norm = _normalize(raw_line)
        display = norm.strip()
        if len(display) > _MATCH_TRUNCATE:
            display = display[: _MATCH_TRUNCATE - 3] + "..."
        for rx, pid, severity, category, description in _COMPILED:
            if (pid, i) in seen:
                continue
            if rx.search(norm):
                seen.add((pid, i))
                findings.append(Finding(pid, severity, category, file, i, display, description))
    return findings


def _check_structure(ext_dir: Path) -> list[Finding]:
    """Structural anomalies in an extension directory.

    Symlink escape uses ``Path.is_relative_to`` (NOT a string ``startswith``): a
    sibling like ``axolotl-backdoor`` shares the ``axolotl`` root's string prefix but
    is correctly rejected here.
    """
    findings: list[Finding] = []
    file_count = 0
    total_size = 0
    root_real = ext_dir.resolve()

    for f in ext_dir.rglob("*"):
        if not f.is_file() and not f.is_symlink():
            continue
        rel = str(f.relative_to(ext_dir))
        file_count += 1

        if f.is_symlink():
            try:
                resolved = f.resolve()
                if not resolved.is_relative_to(root_real):
                    findings.append(
                        Finding(
                            "symlink_escape",
                            "critical",
                            "traversal",
                            rel,
                            0,
                            f"symlink -> {resolved}",
                            "symlink points outside the extension directory",
                        )
                    )
            except OSError:
                findings.append(
                    Finding(
                        "broken_symlink",
                        "medium",
                        "traversal",
                        rel,
                        0,
                        "broken symlink",
                        "broken or circular symlink",
                    )
                )
            continue

        try:
            size = f.stat().st_size
            total_size += size
        except OSError:
            continue

        if size > MAX_SINGLE_FILE_KB * 1024:
            findings.append(
                Finding(
                    "oversized_file",
                    "medium",
                    "structural",
                    rel,
                    0,
                    f"{size // 1024}KB",
                    f"file is {size // 1024}KB (limit {MAX_SINGLE_FILE_KB}KB)",
                )
            )
        ext = f.suffix.lower()
        if ext in SUSPICIOUS_BINARY_EXTENSIONS:
            findings.append(
                Finding(
                    "binary_file",
                    "critical",
                    "structural",
                    rel,
                    0,
                    f"binary: {ext}",
                    f"binary/executable file ({ext}) should not be in an extension",
                )
            )
        try:
            executable = bool(f.stat().st_mode & 0o111)
        except OSError:
            executable = False
        if ext not in _SCRIPT_EXTENSIONS and executable:
            findings.append(
                Finding(
                    "unexpected_executable",
                    "medium",
                    "structural",
                    rel,
                    0,
                    "executable bit set",
                    "non-script file has the executable bit set",
                )
            )

    if file_count > MAX_FILE_COUNT:
        findings.append(
            Finding(
                "too_many_files",
                "medium",
                "structural",
                "(directory)",
                0,
                f"{file_count} files",
                f"extension has {file_count} files (limit {MAX_FILE_COUNT})",
            )
        )
    if total_size > MAX_TOTAL_SIZE_KB * 1024:
        findings.append(
            Finding(
                "oversized_skill",
                "high",
                "structural",
                "(directory)",
                0,
                f"{total_size // 1024}KB total",
                f"extension is {total_size // 1024}KB (limit {MAX_TOTAL_SIZE_KB}KB)",
            )
        )
    return findings


def _determine_verdict(findings: list[Finding]) -> Verdict:
    """Max-severity verdict: any critical -> critical; any finding -> caution; else safe."""
    if any(f.severity == "critical" for f in findings):
        return "critical"
    if findings:
        return "caution"
    return "safe"


def _scan_dir(ext_dir: Path) -> list[Finding]:
    findings = _check_structure(ext_dir)
    for f in ext_dir.rglob("*"):
        if not f.is_file():
            continue
        if f.suffix.lower() not in SCANNABLE_EXTENSIONS and f.name != "SKILL.md":
            continue
        try:
            content = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        findings.extend(scan_text(content, file=str(f.relative_to(ext_dir))))
    return findings


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def scan_extension(
    path_or_text: str | Path,
    kind: ExtKind,
    *,
    source: Source | None = None,
    name: str = "",
) -> ScanResult:
    """Scan an authored extension (dir | file | raw text) and return a frozen ScanResult.

    When ``source`` is omitted it defaults to the active write-origin provenance
    (:func:`scigent.skills.provenance.current_source`) — ``user-authored`` unless a
    background-review fork has set the origin to ``agent-authored`` (d2.3). Pass an
    explicit ``source`` to override; ``source='bundled'`` is scan-exempt (SCIGENT's own
    shipped extensions are trusted) — it returns a ``safe`` verdict with no pattern pass.
    """
    if source is None:
        from scigent.skills.provenance import current_source

        source = current_source()
    if source == "bundled":
        return ScanResult(verdict="safe", findings=(), kind=kind, source="bundled", name=name, scanned_at=_now_iso())

    as_path: Path | None = None
    if isinstance(path_or_text, Path):
        as_path = path_or_text
    elif isinstance(path_or_text, str):
        candidate = Path(path_or_text)
        if candidate.exists():
            as_path = candidate

    if as_path is not None and as_path.is_dir():
        findings = _scan_dir(as_path)
        resolved_name = name or as_path.name
    elif as_path is not None and as_path.is_file():
        try:
            content = as_path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            content = ""
        findings = scan_text(content, file=as_path.name)
        resolved_name = name or as_path.stem
        if kind == "tool":  # manifests-only impl gate (d2.2)
            findings.extend(_scan_tool_manifest(as_path))
    else:
        findings = scan_text(str(path_or_text))
        resolved_name = name

    return ScanResult(
        verdict=_determine_verdict(findings),
        findings=tuple(findings),
        kind=kind,
        source=source,
        name=resolved_name,
        scanned_at=_now_iso(),
    )


def verdict_policy(verdict: Verdict, source: Source, role: str) -> Literal["allow", "block"]:
    """Single-tenant install decision (replaces the Hermes trust ladder).

    Bundled extensions always load. For user- and agent-authored extensions a
    ``critical`` verdict blocks; ``caution``/``safe`` allow. The developer role does
    NOT relax ``critical`` — parity with ``command_policy``'s HARDLINE tier, where
    exfil/irrecoverable damage is denied for every role.
    """
    if source == "bundled":
        return "allow"
    if verdict == "critical":
        return "block"
    return "allow"


# ---------------------------------------------------------------------------
# Manifests-only gate (d2.2, LOCKED decision #4)
#
# Tool authoring is manifests-only: an authored TOOL.yaml's ``impl:`` may only point
# at a callable that an already-vetted BUNDLED tool also uses. The gate is exact
# full-string membership in the bundled-impl set — bundled impls span
# bio_tools/schedulers/delegation/novelty (and ``scigent.novelty`` has no
# submodule segment), so a ``scigent.bio_tools.*`` namespace prefix would be both too
# loose and too strict. Validation is a PURE string check with no import side
# effects, so the LOAD path (d2.4) refuses a hostile impl BEFORE the registry ever
# resolves/imports it.
# ---------------------------------------------------------------------------

_ALLOWLIST_CACHE: frozenset[str] | None = None


def allowlisted_impls() -> frozenset[str]:
    """The ``module:callable`` impl strings declared by BUNDLED TOOL.yaml (cached).

    Seeded verbatim from ``config.tools_bundled_dir``; the bundled set is fixed at
    install, so the result is cached. Reset via :func:`_reset_guard_singletons_for_tests`.
    """
    global _ALLOWLIST_CACHE
    if _ALLOWLIST_CACHE is not None:
        return _ALLOWLIST_CACHE

    import yaml  # local: keep yaml off the hot skill/agent scan path

    from scigent.config import ScigentConfig

    impls: set[str] = set()
    bundled_dir = ScigentConfig.from_env().tools_bundled_dir
    for path in sorted(bundled_dir.rglob("*.yaml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        impl = raw.get("impl") if isinstance(raw, dict) else None
        if isinstance(impl, str) and impl:
            impls.add(impl)
    _ALLOWLIST_CACHE = frozenset(impls)
    return _ALLOWLIST_CACHE


def validate_tool_manifest(manifest: ToolManifest) -> list[Finding]:
    """Manifests-only gate: an authored tool's ``impl:`` must match a bundled callable.

    Pure string check — NO import side effects. A malformed (no-colon) impl yields a
    ``critical`` ``impl_malformed`` finding; an impl outside the bundled allowlist
    yields a ``critical`` ``impl_not_allowlisted`` finding. Both are ``critical`` and
    the developer role does NOT relax them (parity with ``verdict_policy`` /
    ``command_policy`` HARDLINE).
    """
    impl = getattr(manifest, "impl", "") or ""
    if ":" not in impl:
        return [
            Finding(
                "impl_malformed",
                "critical",
                "manifest",
                "TOOL.yaml",
                0,
                impl or "(empty)",
                "tool impl is malformed (expected 'module.path:callable')",
            )
        ]
    if impl not in allowlisted_impls():
        return [
            Finding(
                "impl_not_allowlisted",
                "critical",
                "manifest",
                "TOOL.yaml",
                0,
                impl,
                "tool impl is not an allowlisted bundled callable (manifests-only)",
            )
        ]
    return []


def _scan_tool_manifest(path: Path) -> list[Finding]:
    """Run the manifests-only impl gate on a TOOL.yaml; never imports the impl.

    A manifest that fails to parse is the registry loader's concern (it reports that
    separately), so the impl gate simply has nothing to check and returns ``[]``.
    """
    import yaml

    from scigent.tools.format import ToolManifest

    try:
        manifest = ToolManifest.from_yaml_file(path)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return []
    return validate_tool_manifest(manifest)


def _reset_guard_singletons_for_tests() -> None:
    """Clear cached guard state (the bundled-impl allowlist) — tests only."""
    global _ALLOWLIST_CACHE
    _ALLOWLIST_CACHE = None


def content_hash(path: str | Path) -> str:
    """Integrity primitive for the quarantine ledger: ``sha256:<16hex>``."""
    p = Path(path)
    h = hashlib.sha256()
    if p.is_dir():
        for f in sorted(p.rglob("*")):
            if f.is_file():
                try:
                    h.update(f.read_bytes())
                except OSError:
                    continue
    else:
        h.update(p.read_bytes())
    return f"sha256:{h.hexdigest()[:16]}"


def _sanitize(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name or "unnamed")
    return safe[:64]


def quarantine(result: ScanResult, *, config=None) -> Path:
    """Append the scan result to the quarantine ledger; never raises into a load path."""
    from scigent.config import ScigentConfig

    cfg = config or ScigentConfig.from_env()
    qdir = cfg.quarantine_dir
    ts = _now_iso().replace(":", "").replace("-", "").replace(".", "")
    target = qdir / f"{result.kind}-{_sanitize(result.name)}-{ts}.json"
    payload = {
        "verdict": result.verdict,
        "kind": result.kind,
        "source": result.source,
        "name": result.name,
        "scanned_at": result.scanned_at,
        "findings": [dataclasses.asdict(f) for f in result.findings],
    }
    try:
        qdir.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError as exc:  # never break a registry load on a quarantine-write failure
        log.warning("quarantine write failed for %s: %s", target, exc)
    return target


def format_scan_report(result: ScanResult) -> str:
    """Human-readable scan report (for `scigent doctor` / CLI surfaces)."""
    lines = [f"[{result.verdict.upper()}] {result.kind}:{result.name or '(unnamed)'} (source={result.source})"]
    for f in result.findings:
        loc = f"{f.file}:{f.line}" if f.file else f"line {f.line}"
        lines.append(f"  - {f.severity}/{f.category} {f.pattern_id} @ {loc} — {f.description}")
    if not result.findings:
        lines.append("  (no findings)")
    return "\n".join(lines)
