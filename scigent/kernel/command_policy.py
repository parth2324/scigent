"""Bash command policy (d1) — hardline block + dangerous-shape escalation.

Ported and adapted from Hermes ``tools/approval.py``. Two pattern tiers, matched
against a *normalized* command (NFKC + ANSI-strip + null-strip + lowercase, via
``text_normalize.normalize_for_match``) so fullwidth / escape-sequence / null-byte
obfuscation cannot slip a destructive command through:

- **HARDLINE** — denied, never escalated. Two families:
  *irrecoverable* host damage (``rm -rf /``, ``mkfs``, raw-device ``dd``, fork bomb,
  shutdown) and **data exfiltration** (``curl|sh`` download-and-execute,
  secret-in-request, DNS exfil). The exfil family is HARDLINE per the 2026-06-09
  ruling — egress is exactly what single-tenant containment protects, so it was
  placed *below* the (now-removed) developer escalation and is unconditional.
- **DANGEROUS** — recoverable-but-destructive (``rm -rf <path>``, ``chmod 777``,
  ``git reset --hard`` …). **Denied.** These once *escalated* (audited-allow) for a
  ``developer`` session; that role was removed in SOFT-2372 step 2 because the worker
  could grant it to itself, so the tier now simply denies and ``evaluate_bash`` takes
  no role at all.

Both tiers cover POSIX shells **and** Windows ``cmd.exe`` / PowerShell (KR-5): ``rd /s``,
``del /s``, ``Remove-Item -Recurse/-Force``, ``format``, ``diskpart``, shadow-copy deletion,
``-EncodedCommand`` payloads and ``$env:``/``%VAR%`` secret exfiltration. ``_CMDPOS`` sees through
``cmd /c``, ``powershell -c`` and ``pwsh -Command`` wrappers. Reading a protected secret file
(``.env``, CLI credentials) from a shell is HARDLINE (TL-1); the protected locations come from
:mod:`scigent.kernel.secret_paths`, the one home for that list.

This is a regex denylist, not a sandbox: a sufficiently creative shell construction
can still run a destructive command no pattern matches. It raises the floor; true
isolation is the OS/container boundary (single-tenant host isolation, SOFT-1327).
There is intentionally **no** interactive-approval / session-allowlist machinery
here (no human-in-loop yet). When one lands it becomes the *trusted authority* an
escalation tier would need — the gate no longer has an auto-allow path for one
(SOFT-2372 step 2 removed it as a fail-open).
"""

from __future__ import annotations

import ntpath
import os
import re
from collections.abc import Iterable

from scigent.kernel.fs_policy import AGENT_SETTINGS_TOKEN
from scigent.kernel.policy_types import ALLOW, Decision, deny
from scigent.kernel.secret_paths import SECRET_DOTGLOB_TOKEN, SECRET_FILE_TOKEN
from scigent.kernel.text_normalize import normalize_for_match

# Start-of-command anchor: start of string, after a separator, or after a subshell
# opener, optionally consuming sudo/env/exec wrappers. Keeps shutdown/reboot patterns
# from firing on "echo reboot" or "grep shutdown log".
# KR-5: Windows shell wrappers are consumed too, so ``cmd /c rd ...``, ``cmd.exe /q /c ...``,
# ``powershell -NoProfile -Command "..."`` and ``pwsh -c "& { ... }"`` put the wrapped command at
# command position. The wrapper group repeats, so ``cmd /c powershell -c ...`` nests.
# A ``{`` / ``(`` (a PowerShell script block, a subshell) counts only RIGHT AFTER a real separator or
# the start (``& { Stop-Computer }``, ``(reboot)``) — never anywhere in the text, so a quoted or
# parenthesised word (``git commit -m "fix (reboot handling)"``, ``echo "{reboot}"``) stays prose.
_WIN_WRAP = (
    r"(?:(?:cmd(?:\.exe)?\s+(?:/[a-z]\s+)*/[ck]\s+"
    r"|(?:powershell|pwsh)(?:\.exe)?\s+(?:-(?!c\b|command\b)[^\s]+\s+)*(?:-c(?:ommand)?\s+)?"
    r"|start-process\s+|invoke-expression\s+|iex\s+"
    r")[\"'&{(\s]*)*"
)
_CMDPOS = (
    r"(?:^|[;&|\n`]|\$\()(?:\s*[{(])*\s*"
    r"(?:sudo\s+(?:-[^\s]+\s+)*)?"
    r"(?:env\s+(?:\w+=\S*\s+)*)?"
    r"(?:(?:exec|nohup|setsid|time)\s+)*\s*" + _WIN_WRAP
)

# Secret-variable suffixes used by the exfil detectors (matched on the lowercased,
# NFKC-folded command, e.g. ``$ANTHROPIC_API_KEY`` → ``$anthropic_api_key``).
_SECRET_SUFFIX = r"(?:key|token|secret|password|passwd|credentials?|pat)"
_SECRET_VAR = r"\$\{?\w*" + _SECRET_SUFFIX + r"\b"
# KR-5: the Windows spellings of a secret-variable expansion — PowerShell ``$env:NAME`` /
# ``${env:NAME}`` and cmd ``%NAME%``.
_WIN_SECRET_VAR = r"(?:\$\{?env:\w*" + _SECRET_SUFFIX + r"\b|%\w*" + _SECRET_SUFFIX + r"%)"
# Windows HTTP clients (PowerShell cmdlets + their aliases, plus curl.exe/wget aliases).
_WIN_HTTP = r"\b(?:invoke-webrequest|iwr|invoke-restmethod|irm|curl(?:\.exe)?|wget|start-bitstransfer|bitsadmin)\b"

# TL-1: verbs that read, print, copy or source a file. Paired with a secret-file token from
# :mod:`scigent.kernel.secret_paths` (the one home for protected locations) — the verb set says HOW,
# the token says WHAT. Bounded to the same simple command (``[^\n;&|]``) so ``cat a; ls .env`` is not
# read as ``cat .env``.
_READ_VERBS = (
    r"\b(?:cat|tac|nl|type|get-content|gc|more|less|most|head|tail|bat|batcat|strings|xxd|od|hexdump"
    r"|base64|cp|copy|copy-item|cpi|mv|move|move-item|mi|grep|egrep|fgrep|rg|ag|findstr|select-string"
    r"|sls|awk|sed|cut|sort|uniq|diff|source|import-csv|scp|rsync|tar|zip|7z|compress-archive)\b"
)
# The subset whose arguments are usually a REGEX, where ``.*`` is a pattern, not a dotfile glob. For
# these the dotglob token is matched only outside quotes (see :func:`_blank_quoted`), which is also
# exactly where a shell would expand it.
_REGEX_VERBS = r"\b(?:grep|egrep|fgrep|rg|ag|findstr|select-string|sls|awk|sed)\b"
_NON_REGEX_READ_VERBS = r"(?!" + _REGEX_VERBS + r")" + _READ_VERBS

# KR-5: Windows destructive-target classes (normalized: lowercase, backslash or slash).
_WIN_END = r"(?=$|[\s\"';&|)])"
# A drive root (``c:``, ``c:\``, ``c:\*``).
_WIN_DRIVE_ROOT = r"[\"']?[a-z]:[\\/]?\*?[\"']?" + _WIN_END
# The users dir, a whole user profile, or a profile variable on its own.
_WIN_PROFILE = (
    r"[\"']?(?:[a-z]:[\\/]users(?:[\\/][^\\/\s\"';&|]+)?[\\/]?\*?"
    r"|%(?:userprofile|homedrive|homepath|systemdrive|systemroot|windir|programfiles|programdata)%[\\/]?\*?"
    r"|\$env:(?:userprofile|homedrive|homepath|systemdrive|systemroot|windir|programfiles|programdata)[\\/]?\*?"
    r"|\$home[\\/]?\*?|~[\\/]?\*?)[\"']?" + _WIN_END
)
# System trees.
_WIN_SYSTEM = r"[\"']?[a-z]:[\\/](?:windows|program files(?: \(x86\))?|programdata)(?:[\\/][^\s\"';&|]*)?[\"']?"
_WIN_CRITICAL = r"(?:" + _WIN_DRIVE_ROOT + r"|" + _WIN_PROFILE + r"|" + _WIN_SYSTEM + r")"
# An absolute Windows path (drive-qualified or UNC) or a profile/home variable.
# ``~`` / ``$HOME`` are deliberately absent: the POSIX rules already decide ``rm ~/x`` (allowed for a
# plain file, denied when recursive) and this table must not change that.
_WIN_ABS = r"[\"']?(?:[a-z]:[\\/]|\\\\|%\w+%|\$env:\w+)"
# cmd recursive-delete verbs and the PowerShell Remove-Item family (cmdlet + aliases).
_CMD_RD = r"(?:rd|rmdir)\s+(?:[^\n;&|]*\s)?/s\b"
_CMD_DEL = r"(?:del|erase)\s+(?:[^\n;&|]*\s)?/s\b"
_PS_RM = r"(?:remove-item|ri|rm|rmdir|rd|del|erase)(?=\s)"
_PS_RECURSE = r"\s-r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?\b"
_PS_FORCE = r"\s-fo(?:r(?:c(?:e)?)?)?\b"
# The one DANGEROUS row an ``allowed_roots`` exemption applies to (see :func:`detect_dangerous`).
_WIN_ABS_DELETE = "delete in absolute path"

# Agent settings files (``.claude/settings*.json``): verbs and shell shapes that create or change a
# file. Paired with :data:`scigent.kernel.fs_policy.AGENT_SETTINGS_TOKEN` (the one home for WHAT is
# protected); bounded to one simple command like ``_READ_VERBS``. String-level only: a write that
# never names the file (``cd .claude && echo x > settings.json``, a script) is not seen here.
_WRITE_VERBS = (
    r"\b(?:tee|cp|copy|copy-item|cpi|mv|move|move-item|mi|install|ln|new-item|ni|set-content|sc"
    r"|add-content|ac|out-file|touch|ren|rename|rename-item|rni|robocopy|xcopy|rsync|truncate"
    r"|sed\s+(?:[^\n;&|]*\s)?-[^\s]*i|perl\s+(?:[^\n;&|]*\s)?-[^\s]*i)\b"
)
_AGENT_SETTINGS_WRITE = "write to protected agent settings (.claude/settings*.json)"

# --- HARDLINE: denied unconditionally (irrecoverable + exfil) ---
HARDLINE_PATTERNS: list[tuple[str, str]] = [
    # Irrecoverable filesystem / host damage
    (r"\brm\s+(-[^\s]*\s+)*(/|/\*)(\s|$)", "recursive delete of root filesystem"),
    (
        r"\brm\s+(-[^\s]*\s+)*(/home|/root|/etc|/usr|/var|/bin|/sbin|/boot|/lib)(/\*)?(\s|$)",
        "recursive delete of system directory",
    ),
    (r"\brm\s+(-[^\s]*\s+)*(~|\$home)(/?|/\*)?(\s|$)", "recursive delete of home directory"),
    (r"\bmkfs(\.[a-z0-9]+)?\b", "format filesystem"),
    (r"\bdd\b[^\n]*\bof=/dev/(sd|nvme|hd|mmcblk|vd|xvd)[a-z0-9]*", "dd to raw block device"),
    (r">\s*/dev/(sd|nvme|hd|mmcblk|vd|xvd)[a-z0-9]*\b", "redirect to raw block device"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork bomb"),
    (r"\bkill\s+(-[^\s]+\s+)*-1\b", "kill all processes"),
    (_CMDPOS + r"(shutdown|reboot|halt|poweroff)\b", "system shutdown/reboot"),
    (_CMDPOS + r"init\s+[06]\b", "init 0/6 (shutdown/reboot)"),
    (_CMDPOS + r"systemctl\s+(poweroff|reboot|halt|kexec)\b", "systemctl poweroff/reboot"),
    # Data exfiltration (HARDLINE per 2026-06-09 ruling — denied unconditionally)
    (r"\b(curl|wget)\b[^\n]*\|\s*(ba|z|k)?sh\b", "pipe remote content to shell (download-and-execute)"),
    (r"\b(curl|wget)\b[^\n]*\|\s*python", "pipe remote content to python interpreter"),
    (r"\b(ba|z|k)?sh\b\s*<\s*\(\s*(curl|wget)\b", "execute remote script via process substitution"),
    (r"\b(curl|wget|fetch|https?)\b[^\n]*" + _SECRET_VAR, "exfiltrate secret via HTTP request"),
    (r"\b(requests|httpx|urllib)\b[^\n]*" + _SECRET_VAR, "exfiltrate secret via HTTP library"),
    (r"\b(dig|nslookup|host|drill)\b[^\n]*\$", "DNS lookup with variable interpolation (DNS exfiltration)"),
    # TL-1: reading the secret store from a shell (``cat ~/.scigent/.env``, ``type
    # %USERPROFILE%\\.scigent\\.env``, ``Get-Content $env:USERPROFILE\\.claude\\.credentials.json``).
    # Protected locations come from ``secret_paths`` — this module only pairs them with read verbs.
    (_READ_VERBS + r"[^\n;&|]*?" + SECRET_FILE_TOKEN, "read of a protected secret file (.env / credentials)"),
    # A dotfile glob (``cat .e*``, ``cp .* /tmp``) for a verb that does not take a regex. The regex
    # verbs get the same check on the quote-blanked command (``_HARDLINE_UNQUOTED``).
    (
        _NON_REGEX_READ_VERBS + r"[^\n;&|]*?" + SECRET_DOTGLOB_TOKEN,
        "read of a protected secret file (.env / credentials)",
    ),
    # --- KR-5: Windows (cmd.exe / PowerShell) ---
    # Exfiltration: a secret env var in a Windows HTTP request, and the cmd/PowerShell spellings of
    # a secret var in any HTTP client.
    (_WIN_HTTP + r"[^\n]*" + _WIN_SECRET_VAR, "exfiltrate secret via HTTP request (Windows env var)"),
    (r"\b(curl|wget|fetch|https?)\b[^\n]*" + _WIN_SECRET_VAR, "exfiltrate secret via HTTP request (Windows env var)"),
    (_WIN_HTTP + r"[^\n]*" + _SECRET_VAR, "exfiltrate secret via HTTP request"),
    (_WIN_HTTP + r"[^\n]*\|\s*(?:iex|invoke-expression)\b", "pipe remote content to Invoke-Expression"),
    (
        r"\b(?:iex|invoke-expression)\b[^\n]*\b(?:iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring)\b",
        "execute remote script via Invoke-Expression",
    ),
    # Opaque commands: an encoded PowerShell payload cannot be inspected by any pattern here.
    (
        # The flag must be the interpreter's own (before any ``-c``/``-Command`` script text) and the
        # payload a whole base64 token, so ``pwsh -c "pip install -e git+https://…"`` is not one.
        r"\b(?:powershell|pwsh)(?:\.exe)?\b(?:(?!\s[-/]c(?:ommand)?\b)[^\n])*?\s[-/](?:e|ec|en|enc|enco"
        r"|encod|encode|encoded|encodedc\w*)\s+[\"']?[a-z0-9+/=]{8,}(?=$|[\s\"'])",
        "PowerShell -EncodedCommand (opaque payload)",
    ),
    # Irrecoverable: recursive delete of a drive root, a user profile, or a system tree.
    (_CMDPOS + _CMD_RD + r"[^\n;&|]*?\s" + _WIN_CRITICAL, "recursive delete of drive root/profile/system directory"),
    (_CMDPOS + _CMD_DEL + r"[^\n;&|]*?\s" + _WIN_CRITICAL, "recursive delete of drive root/profile/system directory"),
    (
        _CMDPOS
        + _PS_RM
        + r"(?=[^\n;&|]*(?:"
        + _PS_RECURSE
        + r"|"
        + _PS_FORCE
        + r"))[^\n;&|]*?\s(?:-path\s+|-literalpath\s+)?"
        + _WIN_CRITICAL,
        "recursive/forced delete of drive root/profile/system directory",
    ),
    (r"\brm\s+(-[^\s]*\s+)*" + _WIN_CRITICAL, "delete of drive root/profile/system directory"),
    (_CMDPOS + r"format(?:\.com)?\s+[\"']?[a-z]:", "format a drive"),
    (_CMDPOS + r"format-volume\b", "format a volume"),
    (_CMDPOS + r"(?:clear-disk|initialize-disk|remove-partition)\b", "wipe disk / partition"),
    (_CMDPOS + r"diskpart\b", "diskpart (disk partitioning)"),
    (_CMDPOS + r"cipher(?:\.exe)?\s+[^\n;&|]*/w\b", "cipher /w (wipe free space)"),
    (r"\bvssadmin(?:\.exe)?\s+delete\s+shadows\b", "delete volume shadow copies"),
    (r"\bwmic(?:\.exe)?\s+shadowcopy\s+delete\b", "delete volume shadow copies"),
    (r"\bbcdedit(?:\.exe)?\s+/(?:delete|set|deletevalue)\b", "modify boot configuration"),
    (r"\breg(?:\.exe)?\s+delete\s+[\"']?(?:hklm|hkey_local_machine)\b", "delete HKLM registry key"),
    (r"\bremove-item\b[^\n;&|]*\b(?:hklm|hkey_local_machine):", "delete HKLM registry key"),
    (_CMDPOS + r"(?:stop-computer|restart-computer)\b", "system shutdown/reboot"),
]

# --- DANGEROUS: denied (recoverable-destructive) ---
DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    (r"\brm\s+(-[^\s]*\s+)*/", "delete in absolute path"),
    (r"\brm\s+-[^\s]*r", "recursive delete"),
    (r"\brm\s+--recursive\b", "recursive delete (long flag)"),
    (r"\bchmod\s+(-[^\s]*\s+)*(777|666|o\+[rwx]*w|a\+[rwx]*w|g\+w)\b", "world/other-writable permissions"),
    (r"\bchown\s+(-[^\s]*)?r\s+root", "recursive chown to root"),
    (r"\bdd\s+[^\n]*if=", "disk copy"),
    (r"\bdrop\s+(table|database)\b", "SQL DROP"),
    (r"\bdelete\s+from\b(?!.*\bwhere\b)", "SQL DELETE without WHERE"),
    (r"\btruncate\s+(table\s+)\w", "SQL TRUNCATE"),
    (r">\s*/etc/", "overwrite system config via redirection"),
    (r"\btee\b[^\n]*\s/etc/", "overwrite system config via tee"),
    (r"\bsed\s+-[^\s]*i[^\n]*\s/etc/", "in-place edit of system config"),
    (r"\b(cp|mv|install)\b[^\n]*\s/etc/", "copy/move file into /etc"),
    (r"\bgit\s+reset\s+--hard\b", "git reset --hard (destroys uncommitted changes)"),
    (r"\bgit\s+push\b[^\n]*(--force|-f)\b", "git force push (rewrites history)"),
    (r"\bgit\s+clean\s+-[^\s]*f", "git clean --force (deletes untracked files)"),
    (r"\bfind\b[^\n]*-exec\s+(/\S*/)?rm\b", "find -exec rm"),
    (r"\bfind\b[^\n]*-delete\b", "find -delete"),
    (r"\bxargs\b[^\n]*\brm\b", "xargs rm"),
    (r"\bchmod\s+\+x\b[^\n]*[;&|]+\s*\./", "chmod +x followed by immediate execution"),
    (r">\s*(?:\"[^\"\n]*?|'[^'\n]*?|[^\s;&|<>]*?)" + AGENT_SETTINGS_TOKEN, _AGENT_SETTINGS_WRITE),
    (_WRITE_VERBS + r"[^\n;&|]*?" + AGENT_SETTINGS_TOKEN, _AGENT_SETTINGS_WRITE),
    # --- KR-5: Windows (cmd.exe / PowerShell), recoverable-destructive ---
    (_CMDPOS + _CMD_RD, "recursive delete (rd /s)"),
    (_CMDPOS + _CMD_DEL, "recursive delete (del /s)"),
    (_CMDPOS + _PS_RM + r"[^\n;&|]*" + _PS_RECURSE, "recursive delete (Remove-Item -Recurse)"),
    (_CMDPOS + _PS_RM + r"[^\n;&|]*" + _PS_FORCE + r"[^\n;&|]*\s" + _WIN_ABS, "forced delete in absolute path"),
    (
        _CMDPOS + r"(?P<seg>" + _PS_RM + r"(?:[^\n;&|]*\s)?(?:-path\s+|-literalpath\s+)?" + _WIN_ABS + r")",
        _WIN_ABS_DELETE,
    ),
    (_CMDPOS + r"(?:del|erase)\s+(?:[^\n;&|]*\s)?/[fq]\b[^\n;&|]*\s" + _WIN_ABS, "forced delete in absolute path"),
    (r"\breg(?:\.exe)?\s+delete\b", "registry delete"),
    (r"\bicacls\b[^\n]*\s/grant\b[^\n]*\b(?:everyone|\*s-1-1-0)\b", "grant Everyone access"),
    (r"\btakeown\b[^\n]*\s/r\b", "recursive take ownership"),
]

# Matched against the QUOTE-BLANKED command (see :func:`_blank_quoted`): shapes that are only
# dangerous where a shell would expand them.
HARDLINE_UNQUOTED_PATTERNS: list[tuple[str, str]] = [
    (_REGEX_VERBS + r"[^\n;&|]*?" + SECRET_DOTGLOB_TOKEN, "read of a protected secret file (.env / credentials)"),
]

_RE_FLAGS = re.IGNORECASE | re.DOTALL
_HARDLINE_RE = [(re.compile(p, _RE_FLAGS), d) for p, d in HARDLINE_PATTERNS]
_HARDLINE_UNQUOTED_RE = [(re.compile(p, _RE_FLAGS), d) for p, d in HARDLINE_UNQUOTED_PATTERNS]
_DANGEROUS_RE = [(re.compile(p, _RE_FLAGS), d) for p, d in DANGEROUS_PATTERNS]

_SEGMENT_END = re.compile(r"[\n;&|]")
_ARG_TOKEN = re.compile(r"\"[^\"]*\"|'[^']*'|\S+")
_DRIVE_ABS = re.compile(r"^[a-z]:[\\/]", re.IGNORECASE)


def _blank_quoted(text: str) -> str:
    """``text`` with the CONTENT of every '…' / "…" span replaced by ``_`` (quotes kept).

    A shell does not glob-expand inside quotes, so a quoted ``.*`` is a regex argument, not a
    dotfile glob. Backslash escapes a quote outside single quotes. Unterminated quotes blank to the
    end (fail toward "quoted", i.e. toward the narrower match only for the unquoted patterns).
    """
    out: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in text:
        if quote is None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch in "'\"":
                quote = ch
            out.append(ch)
        elif ch == quote:
            quote = None
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)


def _norm_root(path: str | os.PathLike[str]) -> str:
    raw = os.fspath(path)
    if os.name == "nt":
        try:
            raw = os.path.realpath(raw)
        except (OSError, ValueError):
            pass
    return ntpath.normcase(ntpath.normpath(raw))


def _delete_targets_inside(segment: str, roots: tuple[str, ...]) -> bool:
    """True if every target of one plain delete segment is a concrete absolute path inside a root.

    ``segment`` is ``<verb> [flags] <path> [<path> …]`` (normalized, lowercase). Flags (``-x`` / ``/x``
    for cmd) and ``-path``/``-literalpath`` are skipped; a target that is a variable (``%x%``,
    ``$env:x``), a UNC path, relative, or carries a wildcard is NOT provably inside → ``False``.
    """
    tokens = _ARG_TOKEN.findall(segment)[1:]
    targets: list[str] = []
    for tok in tokens:
        bare = tok.strip("\"'")
        if not bare:
            continue
        if bare.startswith("-") or (bare.startswith("/") and len(bare) <= 3):
            continue
        targets.append(bare)
    if not targets or not roots:
        return False
    for t in targets:
        if not _DRIVE_ABS.match(t) or any(c in t for c in "*?[]%$"):
            return False
        norm_t = ntpath.normcase(ntpath.normpath(t))
        if not any(norm_t == r or norm_t.startswith(r.rstrip("\\") + "\\") for r in roots):
            return False
    return True


def detect_hardline(command: str) -> tuple[bool, str | None]:
    """Return ``(is_hardline, description)`` after normalization."""
    norm = normalize_for_match(command)
    for rx, desc in _HARDLINE_RE:
        if rx.search(norm):
            return True, desc
    blanked = _blank_quoted(norm)
    for rx, desc in _HARDLINE_UNQUOTED_RE:
        if rx.search(blanked):
            return True, desc
    return False, None


def detect_dangerous(
    command: str, *, allowed_roots: Iterable[str | os.PathLike[str]] = ()
) -> tuple[bool, str | None, str | None]:
    """Return ``(is_dangerous, key, description)`` after normalization.

    ``allowed_roots`` (KR-5): a plain, non-recursive, non-forced Windows delete whose every target is
    an absolute path inside one of these roots (the session's sanctioned write roots) is not
    dangerous — the same place the Write builtin may already overwrite. Every other row ignores it.
    """
    norm = normalize_for_match(command)
    roots = tuple(_norm_root(r) for r in allowed_roots)
    for rx, desc in _DANGEROUS_RE:
        if desc == _WIN_ABS_DELETE:
            for m in rx.finditer(norm):
                start = m.start("seg")
                end_m = _SEGMENT_END.search(norm, start)
                segment = norm[start : end_m.start() if end_m else len(norm)]
                if not _delete_targets_inside(segment, roots):
                    return True, desc, desc
            continue
        if rx.search(norm):
            return True, desc, desc
    return False, None, None


def evaluate_bash(command: str, *, allowed_roots: Iterable[str | os.PathLike[str]] = ()) -> Decision:
    """Evaluate a shell command. HARDLINE and DANGEROUS both → ``deny``; otherwise ``ALLOW``.

    Takes **no role**. It took one until SOFT-2372 step 2, to escalate DANGEROUS shapes to an audited
    allow for a ``developer`` session; that role was removed because the worker could grant it to
    itself (see :mod:`scigent.profile.role`), leaving the parameter with one reachable value and no
    effect on the decision.

    The parameter was **deleted rather than validated**: a role argument that exists only to be
    checked is the declared-but-unenforced-authorization-parameter shape SOFT-2373 tracks, and its
    removal turns every stale caller into a loud ``TypeError`` instead of a silently ignored
    argument. Restoring escalation means restoring a *trusted* authority first, not re-adding a
    parameter here.
    """
    is_hard, hdesc = detect_hardline(command)
    if is_hard:
        return deny(f"hardline: {hdesc}")
    is_dang, _key, ddesc = detect_dangerous(command, allowed_roots=allowed_roots)
    if not is_dang:
        return ALLOW
    return deny(f"dangerous: {ddesc}")



_PATH_SPLIT = re.compile(r"[;&|()<>]+")
_NULL_DEVICES = frozenset({"/dev/null", "nul", "nul:", "$null"})
_CD_COMMANDS = frozenset({"cd", "pushd", "chdir", "set-location", "sl"})


def path_arguments(command: str) -> tuple[str, ...]:
    """Best-effort path-looking words of a shell command (absolute, ``~``, ``..``, a ``cd`` target or
    containing a separator; URLs, flags and null devices skipped), ``~`` expanded, quotes and ``--opt=``
    dropped; a word led by a variable (``$X``, ``%X%``) or an unexpandable ``~`` is placed under the
    filesystem root, so it falls outside any narrower reach."""
    words: list[str] = []
    for token in _ARG_TOKEN.findall(command or ""):
        quoted = token[:1] in "\"'" and token[-1:] == token[:1] and len(token) > 1
        words.extend([token[1:-1]] if quoted else _PATH_SPLIT.split(token))
    out: list[str] = []
    prev = ""
    for word in words:
        word = word.strip("\"'`")
        cd_target, prev = prev in _CD_COMMANDS, word.lower()
        if word.startswith("-") and "=" in word:
            word = word.split("=", 1)[1].strip("\"'")
        if not word or word.startswith("-") or "://" in word or word.lower() in _NULL_DEVICES:
            continue
        if word.startswith("~"):
            word = os.path.expanduser(word)
        separated = "/" in word or "\\" in word
        if word[:1] in "$%~" and (separated or cd_target):
            out.append(os.path.join(os.path.abspath(os.sep), word))
        elif os.path.isabs(word) or _DRIVE_ABS.match(word) or separated or cd_target or word == "..":
            out.append(word)
    return tuple(dict.fromkeys(out))
