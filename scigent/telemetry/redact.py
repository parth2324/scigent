"""Secret-value redaction for verbose telemetry capture (obs5, SOFT-1710 / SOFT-1836).

Verbose capture is an opt-in telemetry mode that persists full prompt/response/tool-result
bodies for debugging. Those bodies can contain live credentials — a model reads an
``Authorization: Bearer …`` header, a config file with ``password=…``, an ``sk-ant-…`` key
pasted into a prompt — and once captured, that text leaves the process (written to disk,
shipped to a telemetry sink). This module is the redaction pass that runs *before* any
verbose body is persisted: it masks the SECRET VALUES and preserves everything else so the
capture stays faithful for debugging.

Scope — VALUES, not references:
    This pass targets *live secret values* (an actual key/token/password literal). It does
    **not** flag ``$ANTHROPIC_API_KEY``-style variable references or ``ignore previous
    instructions``-style prompt-injection — that is :mod:`scigent.kernel.content_guard`'s job
    on the memory/tool-output path. The two passes are complementary; a downstream
    integration runs content_guard for hygiene and this for secret masking.

Fidelity contract (differs from content_guard on purpose):
    content_guard's memory path NFKC-folds, strips invisible/bidi/ANSI, and caps size —
    correct there because stored memory is re-injected verbatim into a later system prompt.
    Verbose capture is the opposite: it must stay BYTE-FOR-BYTE faithful so a human can debug
    exactly what the model saw. So this pass mutates *only* the matched secret spans; every
    other byte (including invisible chars, ANSI, odd unicode) passes through untouched. It
    does not normalize, strip, or truncate.

Purity contract (mirrors content_guard):
    Pure functions, no I/O, no :mod:`scigent.config` import, and NEVER raises on any input —
    including ``None``-ish, empty, huge, or binary-ish strings. On anything unexpected the
    text is returned unchanged rather than erroring, because a redactor that can crash is a
    redactor that can be bypassed (crash → caller falls back to raw capture → secret leaks).

Regex engine — google-re2 (SOFT-1836):
    Every shape pattern is compiled with google-re2 (import name :mod:`re2`), whose automaton
    matches in guaranteed LINEAR time. This retires the ReDoS class STRUCTURALLY — the prior
    stdlib :mod:`re` ``db_uri_password`` pattern was quadratic (a 200KB dash-run took ~8.8s);
    under re2 the same input returns in well under a millisecond. re2 has no lookaround: where the
    stdlib pattern used a lookahead, the boundary is either CONSUMED in the regex (``gcp_api_key``
    eats a trailing ``[^A-Za-z0-9_-]``; ``generic_secret_kv`` uses a positive value class) or, for
    ``openai_key``, checked by a tiny linear Python-side predicate AT MATCH TIME (``_skip_openai_ant``).
    ``_skip_generic_value`` uses that same match-time-predicate mechanism, but carries the layer-2
    entropy/allowlist FILTER (not a boundary). Consuming the boundary in-regex (rather than a
    match-time reject that must restart ``finditer``) is what keeps the scan LINEAR — a per-reject
    restart re-encodes the whole string under re2 and is O(n^2) (SOFT-2091 review). re2 also has no
    DOTALL flag constant, so DOTALL is expressed inline as ``(?s)``.
    re2's ``match.span(name)`` does not accept a group NAME (only an int index), so named
    groups are resolved through each pattern's ``.groupindex`` at match time.

Layered model — keyword-anchored regex → entropy FILTER → allowlist (SOFT-2091):
    The prior standalone, context-free entropy backstop (which masked ANY high-entropy token
    of unknown format) is RETIRED — it over-redacted benign high-entropy telemetry (content
    hashes, UUIDs, base64 payloads, dense code) on the egress path. In its place this module
    follows the strict Gitleaks layered model (ref: "Regex is almost all you need"):

      1. Keyword-anchored regex (recall-first). The precise vendor-shape classes above PLUS a
         generic rule (``generic_secret_kv``) that fires only on an ASSIGNMENT shape — a
         secret-looking KEYWORD (access/auth/api/credential/creds/key/password/secret/token)
         + separator + a 10–150 char value OR a base64 run. A bare high-entropy blob with no
         adjacent keyword does NOT fire.
      2. Entropy as a FILTER (not a detector). Shannon entropy (>= _GENERIC_ENTROPY_MIN_BITS
         bits/char) is applied ONLY to the generic rule's captured value to drop low-entropy
         false positives (e.g. ``Prod1MyService`` @ 3.3 bits), together with an allowlist that
         drops all-``[A-Za-z_.-]`` word/identifier values. See ``_skip_generic_value``.
      3. Allowlist / stopword — anchored to the identity object. SCIGENT's own live secrets
         (the identity layer below) are the source of truth for what MUST be redacted; a
         candidate that is neither an identity secret nor a precise vendor shape and does not
         survive the entropy/allowlist filter is treated as a stopword and passes through.

    The deliberate tradeoff: precision over recall for FOREIGN, unknown-format secrets (a
    random-shaped key with no keyword context that SCIGENT never held). The fail-closed guarantee
    is preserved for SCIGENT's OWN secrets (identity, exhaustive) and for well-known vendor
    shapes (the classes above). This reverses SOFT-1836's "entropy backstop for unknown
    formats" stance on purpose.

Identity backstop (SOFT-1836):
    An optional ``identity`` producer (built by a sibling module) supplies the process's
    OWN known secret literals — values that have no recognisable shape but must never be
    captured. When provided, those literals are masked by exact substring match FIRST so
    identity wins overlaps. The producer is duck-typed (only ``.entries`` is touched) so
    this module keeps its no-config-import purity.

Precedent reuse:
    Reuses :class:`scigent.kernel.content_guard.GuardResult` and
    :class:`~scigent.kernel.content_guard.Finding` verbatim so the shape is precedent-faithful
    and a downstream integration agent can treat both passes uniformly. Also reuses
    content_guard's discipline: dedup findings by class via a ``seen`` set, and the
    collect-spans → sort → merge → rebuild-once technique for applying overlapping edits.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import re2

from scigent.kernel.content_guard import Finding, GuardResult

if TYPE_CHECKING:
    # Duck-typed at runtime (only ``.entries`` is read). Annotated here only, so the module
    # never imports the identity producer at top level and keeps its no-config-import purity.
    from typing import Protocol

    class _Identity(Protocol):
        # A tuple of (secret_value, finding_id) pairs, pre-sorted longest-value-first.
        entries: tuple[tuple[str, str], ...]


# The stable mask marker. The full replacement for a secret value is
# f"[REDACTED:{finding_id}]" — e.g. "[REDACTED:anthropic_key]". No portion of the secret
# value ever appears in the marker (or anywhere in .cleaned / a Finding).
_MARKER_PREFIX = "[REDACTED:"
_MARKER_SUFFIX = "]"


def _marker(finding_id: str) -> str:
    return f"{_MARKER_PREFIX}{finding_id}{_MARKER_SUFFIX}"


# --- Unicode-whitespace class (SOFT-1836 review, Fix 1) ------------------------------------
# re2's ``\s`` matches only ASCII whitespace, unlike stdlib ``re`` (whose ``\s`` matched the
# full Unicode whitespace set). If a pattern used a bare ``\s`` around the key/value
# SEPARATOR, a body that used a Unicode space there (e.g. an NBSP: ``password = x``)
# would EVADE the value match — both a redaction bypass and a byte-identity regression vs the
# shape-only pass on ``main``. So every ``\s`` that sits on/around a separator or token
# boundary is replaced by ``_WS``: ASCII ``\s`` PLUS the exact code points re2's ``\s`` misses
# but stdlib's matched (vertical tab, NBSP, and the Unicode Zs space-separators + the line/
# paragraph separators). Listing them explicitly (rather than a Unicode property class) keeps
# the class re2-portable and its membership auditable against the re-vs-re2 diff.
#
# ``_WS`` is used in separator/boundary positions. The bareword value-capture classes get the
# SAME set spliced into their EXCLUSION (``_WS_VALUE_STOP`` below), because a negated ``[^\s…]``
# value class is likewise ASCII-only under re2 — so without it a Unicode separator (U+2028, NBSP,
# …) is CAPTURED into the value and the mask swallows the following logical line (over-redaction +
# a byte-identity regression vs stdlib ``re`` on ``main``, whose Unicode ``\s`` terminated it).
_WS_CHARS = (
    "\x0b"  # VT   U+000B vertical tab
    "\x1c\x1d\x1e\x1f"  # FS/GS/RS/US information separators (U+001C-U+001F)
    "\x85"  # NEL  U+0085 next line
    "\xa0"  # NBSP U+00A0
    "\u1680"  # OGHAM SPACE MARK
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"  # EN QUAD..HAIR SP
    "\u2028\u2029"  # LINE SEPARATOR, PARAGRAPH SEPARATOR
    "\u202f"  # NARROW NO-BREAK SPACE
    "\u205f"  # MEDIUM MATHEMATICAL SPACE
    "\u3000"  # IDEOGRAPHIC SPACE
)
# ``\s`` on/around a separator → this class. ``*`` / ``+`` are applied at each call site.
_WS = rf"[\s{_WS_CHARS}]"
# The stop-set spliced into the bareword value EXCLUSION classes (see the note above). Joined by
# CONCATENATION at the pattern (not an f-string) because those classes also contain literal
# ``{``/``}`` that an f-string would misparse.
_WS_VALUE_STOP = rf"\s{_WS_CHARS}"

# Anthropic key body (sk-ant- + >=2 dash-delimited segments), shared by the anthropic_key pattern
# and by _skip_openai_ant so the openai skip mirrors the anthropic MATCH exactly (not merely the
# ``sk-ant-`` prefix). A single-segment ``sk-ant-<body>`` is NOT an anthropic key, so openai must
# still mask it — openai_key is the ONLY net for such a token (there is no entropy backstop fallback).
_ANTHROPIC_KEY_BODY = r"sk-ant-[A-Za-z0-9]+(?:-[A-Za-z0-9_-]+)+"


# Secret detection patterns: (compiled_regex, finding_id, human_description, value_group).
#
# Ordering matters. The rebuild step merges overlapping spans (first-writer-wins on the
# finding_id for a given byte range because earlier spans are placed first), so more-specific
# vendor tokens are listed BEFORE the broader families that could otherwise swallow them
# (anthropic_key before openai_key; the specific ``sk-ant-`` prefix must win its own tokens).
#
# Precision over recall: each pattern is well-anchored so it does not corrupt legitimate
# debug text. Where a value shape is inherently ambiguous (a bare 40-char base64 blob, a
# generic key/value literal) the match is gated on a nearby secret-looking KEY NAME.
#
# Engine note (SOFT-1836): patterns are compiled with google-re2 (linear-time, no ReDoS).
# re2 has no lookaround, so three classes that formerly used it (openai_key, gcp_api_key,
# generic_secret_kv) drop the lookaround from the regex and enforce the boundary with a tiny
# linear Python check at match time (the ``_skip_*`` helpers below). re2 also has no DOTALL
# flag object, so DOTALL is written inline as a leading ``(?s)`` on the two patterns that
# need it (private_key_block, db_uri_password — the rest are single-line by shape).
#
# Note on group semantics: for most classes the ENTIRE match is the secret and is masked
# whole. Two classes keep a non-secret prefix visible and mask only a capture group:
#   • bearer_token  — keeps the literal word ``Bearer``; masks only group(1) (the token).
#   • generic_secret_kv — keeps the key name + separator; masks only group("val").
# The rebuild step honours an optional ``value_group`` per pattern to express this.
_SecretPattern = tuple["re2._Regexp", str, str, "int | str | None"]

_PATTERNS: list[tuple[str, str, str, int | str | None]] = [
    # --- Private key PEM block: mask the entire armored block (header→footer). Non-greedy
    #     body, DOTALL (leading (?s)) so it spans newlines. Optional key-type token
    #     (RSA/EC/OPENSSH/DSA). Listed first so a base64 line inside the block is not
    #     separately matched. ---
    (
        r"(?s)-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"
        r".*?"
        r"-----END (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----",
        "private_key_block",
        "PEM-armored private key block",
        None,
    ),
    # --- Anthropic API key: sk-ant-<segment(s)>. MUST precede openai_key so the shared
    #     ``sk-`` prefix resolves to anthropic here. Body is [A-Za-z0-9_-] with at least one
    #     more dash-delimited segment (e.g. sk-ant-api03-...); anchored on a leading
    #     word boundary so it is not matched mid-identifier. ---
    (
        r"\b" + _ANTHROPIC_KEY_BODY,
        "anthropic_key",
        "Anthropic API key (sk-ant-…)",
        None,
    ),
    # --- OpenAI API key: sk-… or sk-proj-… . re2 has no lookahead, so the former
    #     ``(?!ant-)`` is emulated by ``_skip_openai_ant`` at match time (skip only a match the
    #     anthropic class actually claims — a full sk-ant-<seg>-<seg…> key — so a single-segment
    #     ``sk-ant-<body>`` is still masked here). Requires a substantial body (>=20 key chars) so
    #     a hyphenated English word like ``sk-`` used as prose does not match. ---
    (
        r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}",
        "openai_key",
        "OpenAI API key (sk-… / sk-proj-…)",
        None,
    ),
    # --- Stripe API/secret/publishable/restricted key: [rspk]k_(live|test)_<body>. Whole
    #     match. Covers sk_live_/sk_test_/rk_/pk_ across live and test. ---
    (
        r"\b[rspk]k_(?:live|test)_[A-Za-z0-9]{16,}",
        "stripe_key",
        "Stripe API key ([rspk]k_live/test_…)",
        None,
    ),
    # --- AWS access key id: AKIA/ASIA + exactly 16 uppercase alnum. Well-anchored, very
    #     low false-positive rate. ---
    (
        r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
        "aws_access_key_id",
        "AWS access key id (AKIA/ASIA…)",
        None,
    ),
    # --- GitHub token: fine-grained (github_pat_…) or classic prefixes (ghp_/gho_/ghs_/
    #     ghu_/ghr_) + body. ---
    (
        r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}",
        "github_token",
        "GitHub token (ghp_/gho_/ghs_/ghu_…)",
        None,
    ),
    (
        r"\bgithub_pat_[A-Za-z0-9_]{20,}",
        "github_token",
        "GitHub token (github_pat_…)",
        None,
    ),
    # --- Slack token: xox[baprs]- or the app-level xapp- prefix, + segments. ---
    (
        r"\b(?:xox[baprs]|xapp)-[A-Za-z0-9-]{10,}",
        "slack_token",
        "Slack token (xox[baprs]-… / xapp-…)",
        None,
    ),
    # --- Slack incoming webhook URL: the path segments after /services/ ARE the secret, so
    #     the whole URL is masked. ---
    (
        r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+",
        "slack_webhook",
        "Slack incoming webhook URL",
        None,
    ),
    # --- Databricks personal access token: dapi + exactly 32 hex chars. Well-anchored,
    #     distinctive ``dapi`` prefix keeps the false-positive rate low. ---
    (
        r"\bdapi[a-f0-9]{32}\b",
        "databricks_token",
        "Databricks PAT (dapi…)",
        None,
    ),
    # --- Hugging Face token: hf_ + >=20 alnum body. Repo is HF-heavy. ---
    (
        r"\bhf_[A-Za-z0-9]{20,}",
        "huggingface_token",
        "Hugging Face token (hf_…)",
        None,
    ),
    # --- Datadog API key: 32 hex chars, which is SHAPE-IDENTICAL to an md5 hash, so it is
    #     far too generic to mask on its own. GATE it on a nearby datadog-ish KEY NAME
    #     (dd / datadog / dd_api_key / datadog_api_key) + separator so a bare 32-hex md5 is
    #     left untouched. Mask only the 32-hex value (group "val"); keep the key name. ---
    (
        r"(?i:\b(?:dd|datadog)(?:_?api)?(?:_?key)?)"
        rf"[\"']?{_WS}*[=:]{_WS}*"  # _WS (not \s): re2 \s is ASCII-only (Fix 1)
        r"[\"']?(?P<val>[a-f0-9]{32})[\"']?",
        "datadog_api_key",
        "Datadog API key (near a datadog key name)",
        "val",
    ),
    # --- Google API key: AIza + exactly 35 URL-safe chars (39 total). re2 has no lookahead, so
    #     the trailing ``(?![A-Za-z0-9_-])`` is expressed by CONSUMING one non-url-safe char (or end)
    #     AFTER the key — outside the ``val`` group, so it is preserved. This avoids masking a 39-char
    #     prefix of a longer url-safe blob (the consume fails there, so no match), yet a genuine key
    #     nested a few chars into such a blob is still found in the SAME linear finditer pass (re2
    #     advances to the inner ``\bAIza``). This replaces the former ``_skip_gcp_run`` +
    #     ``reconsider_on_reject`` restart loop, whose per-reject finditer re-prime was O(n^2)
    #     (re2 re-encodes the whole str on each finditer call). ---
    (
        r"\b(?P<val>AIza[A-Za-z0-9_-]{35})(?:[^A-Za-z0-9_-]|$)",
        "gcp_api_key",
        "Google API key (AIza…)",
        "val",
    ),
    # --- JWT: three base64url segments separated by dots, header starting ``eyJ`` (the
    #     base64url of ``{"``). Middle/last segments allow ``=`` padding. Anchored so it is
    #     not matched inside a longer token. ---
    (
        r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
        "jwt",
        "JSON Web Token (eyJ….….…)",
        None,
    ),
    # --- Bearer token in an Authorization-style context. Keep the literal word ``Bearer``;
    #     mask only the token (group 1). Requires >=16 token chars so ``Bearer token`` as
    #     prose is not masked. ---
    (
        rf"\bBearer{_WS}+([A-Za-z0-9._~+/=-]{{16,}})",  # _WS (not \s): re2 \s is ASCII-only (Fix 1)
        "bearer_token",
        "Bearer authorization token",
        1,
    ),
    # --- AWS secret access key: a 40-char base64-ish blob is far too generic to mask on its
    #     own (it collides with hashes, base64 data, ids), so this is GATED on a nearby
    #     secret KEY NAME (aws_secret_access_key / aws_secret / secret_access_key), in JSON
    #     or kv form. Only the 40-char value (group "val") is masked; the key name stays.
    #     Tradeoff: a naked 40-char AWS secret with no adjacent key name is intentionally
    #     NOT matched here — precision over recall, the accepted SOFT-2091 stance for foreign
    #     unknown-format secrets (there is no longer an entropy backstop to catch it). ---
    (
        r"(?i:aws_secret_access_key|secret_access_key|aws_secret)"
        rf"{_WS}*[=:]{_WS}*"  # _WS (not \s): re2 \s is ASCII-only (Fix 1)
        r"[\"']?(?P<val>[A-Za-z0-9/+]{40})[\"']?",
        "aws_secret_access_key",
        "AWS secret access key (near a secret key name)",
        "val",
    ),
    # --- DB connection URI password: scheme://user:PASSWORD@host. Mask ONLY the password
    #     (group "val"); keep the scheme, user, and host so the debug text still shows which
    #     endpoint was hit. The user portion uses ``*`` (not ``+``) so a userless authority
    #     like ``redis://:pass@host`` still matches. A URL with no ``user:pass@`` credentials
    #     (``https://example.com/x``) has no ``:...@`` after the authority start and is left
    #     untouched. Compiled with re2 (linear) — the same pattern was quadratic under stdlib
    #     ``re`` (a 200KB dash-run took ~8.8s); (?s) keeps prior DOTALL behaviour. ---
    (
        r"(?s)\b[a-z][a-z0-9+.\-]*://[^\s:@/]*:(?P<val>[^@\s/]+)@",
        "db_uri_password",
        "database connection URI password",
        "val",
    ),
    # --- Generic keyword-anchored rule (SOFT-2091, layer 1 of the strict Gitleaks model).
    #     Fires on an ASSIGNMENT shape ``[boundary][key-name][operator][value]``: a secret-looking
    #     KEY NAME + separator + a >=10 char value. A bare high-entropy blob with NO keyword does NOT
    #     fire (that over-redaction is what SOFT-2091 fixes). Mask ONLY the value (group ``val``); the
    #     key name, separator, and surrounding quotes stay visible (outside the group). Listed LAST so
    #     vendor-specific classes claim their own tokens first (``api_key: "sk-ant-…"`` → anthropic_key).
    #
    #     KEY NAME — a WHOLE TOKEN (SOFT-2091 review fix): a consuming left boundary ``(?:^|[^A-Za-z0-9])``
    #     keeps the keyword from matching mid-word (``monkey``, ``turkey``), and after the keyword only a
    #     plural ``s?`` or ``[_.\-]``-separated segments are allowed — NEVER bare trailing letters — so
    #     ``author``/``secretary``/``authorization`` (keyword + more letters, no separator) do NOT match,
    #     while ``key=``/``auth=``/``credentials=``/``secret_key_base=`` do. Compound forms come first so
    #     camelCase/glued spellings (``apiKey``, ``accessToken``, ``clientSecret``) match under ``(?i)``.
    #
    #     VALUE — a single POSITIVE class ``[A-Za-z0-9_.=+/\-]{10,}`` (SOFT-2091 review fix): the prior
    #     two-alternative form (``[\w.=-]{10,150}`` | base64) leaked, because re2 is leftmost-FIRST — alt 1
    #     (which excludes ``+``/``/``) committed and the base64 tail after the first ``+``/``/`` egressed
    #     raw next to the ``[REDACTED]`` marker. One class captures ``+``/``/`` too; unbounded is
    #     ReDoS-safe under re2 and terminates on any non-value char (masking the WHOLE value).
    #     The captured value then passes the key-name allowlist + entropy FILTER + all-letter allowlist
    #     in ``_skip_generic_value`` (layer 2).
    (
        r"(?:^|[^A-Za-z0-9])"  # consuming left boundary (outside val): keyword is a whole token
        r"(?P<key>"  # the full KEY NAME (leading segments + keyword + plural + trailing segments), so
        # the layer-2 allowlist can inspect it tail-anchored (``foreign_key``/``PRIMARY_API_KEY``).
        r"(?:[A-Za-z0-9]+[_.\-])*"  # optional leading segments that END in a separator (foreign_, DD_, MY_)
        # — a separator is required, so it can NEVER grab a glued stem (``mon`` in ``monkey``).
        r"(?:"
        r"(?i:"
        r"api[_.\-]?key|access[_.\-]?token|client[_.\-]?secret|auth[_.\-]?token|apikey"  # compounds first
        r"|access|auth|api|credential|creds|key|passw(?:or)?d|pwd|secret|token"  # bare high-precision stems
        r")"
        # camelCase branch (case-SENSITIVE): a lowercase run + a Title-cased keyword (``refreshToken``,
        # ``sessionToken``, ``userSecret``, ``appKey``). re2 has no lookaround, so the lowercase→Uppercase
        # boundary is CONSUMED here rather than asserted; the Title-casing is what distinguishes camelCase
        # (``refresh``+``Token``) from a glued English word (``mon``+``key`` in ``monkey`` — lowercase, no match).
        r"|[a-z0-9]+(?:Token|Key|Secret|Password|Passwd|Auth|Credential|Creds)"
        r")"
        r"s?"  # optional plural (credentials / secrets / tokens)
        r"(?:[_.\-][A-Za-z0-9]+)*"  # optional _.\-separated trailing segments (MY_API_KEY_V2, secret_key_base)
        r")"  # end <key>
        r"[" + _WS_VALUE_STOP + r"'\"]{0,3}"  # optional pre-operator ws/quote; _WS (Fix 1)
        r"(?:=|>|:{1,3}=|\|\||:|=>|\?=|,)"  # assignment operator
        r"[\x60'\"" + _WS_VALUE_STOP + r"=]{0,5}"  # optional post-operator ws/quote/=; _WS (Fix 1)
        r"(?P<val>[A-Za-z0-9_.=+/\-]{10,})",  # value: single positive class, unbounded (re2-linear)
        "generic_secret_kv",
        "secret-looking key with an inline value",
        "val",
    ),
]

_COMPILED: list[_SecretPattern] = [(re2.compile(rx), fid, desc, grp) for rx, fid, desc, grp in _PATTERNS]

# re2's match.span() takes an int group index, not a name — resolve each pattern's named
# groups to their int indices once, at import, via the compiled pattern's .groupindex.
_GROUPINDEX: list[dict[str, int]] = [rx.groupindex for rx, _, _, _ in _COMPILED]


# --- Generic-rule entropy FILTER + allowlist constants (SOFT-2091, layer 2). ---------------
# Entropy is a FILTER on the generic rule's captured value, NOT a standalone detector. A value
# is dropped (the candidate is skipped) when EITHER:
#   • it is entirely ``[A-Za-z_.-]`` — a word/identifier, not a secret (the article's allowlist:
#     a secret value must contain at least one non-letter char, i.e. a digit / ``=`` / ``+`` / …); OR
#   • its Shannon entropy is below _GENERIC_ENTROPY_MIN_BITS bits/char (the article's ~3.5 floor,
#     which separates a real random token like ``8dyfuiRyq=vVc3RRr_edRk-fK__JItpZ`` @ 4.41 from a
#     low-entropy false positive like ``extremelySecret123`` @ 3.3 or ``Prod1MyService`` @ 3.3).
# Both checks are O(len(value)); summed over all candidates the value lengths are <= len(text), so
# the whole scan stays linear (no ReDoS). See ``_skip_generic_value``.
_GENERIC_ENTROPY_MIN_BITS = 3.5
# The allowlist "letter" set: a value made up ONLY of these is a word/identifier, not a secret.
_ALLOWLIST_LETTER_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_.-")

# Key-NAME allowlist (SOFT-2091, the scoped slice of the article's generic-rule layer-3 excludes).
# Some key names carry a secret KEYWORD but are not secrets — an ``api_id`` / ``api_name`` /
# ``api_version`` field, or a SQL DDL ``foreign_key`` / ``primary_key``. This regex is tested against
# the KEY-NAME context (match start → value start), never the value.
#
# TIGHTLY ANCHORED (SOFT-2091 review fix): matched TAIL-anchored (``$``) against the captured ``key``
# name (never the value), so it excludes ONLY when the allowlisted token is the OPERATIVE key — the
# segment adjacent to the operator. The prior unanchored ``.search`` over the whole key slice fired on
# a sub-segment anywhere, leaking real secrets under dotted/nested-config names (``db.foreign_key.secret=…``
# → the ``secret`` is the real key, not ``foreign_key``) and over-broad ``(?:foreign|primary|…)[_.\-]``
# (``primary_secret`` / ``public_access_token`` / ``PRIMARY_API_KEY``). Now only a key whose LAST token is
# ``…_id`` / ``…_name`` / ``…_version`` or the DDL ``…_key`` passes; everything else falls to the entropy
# filter. The article's ~1,479-word stopword list is intentionally NOT adopted. See ``_skip_generic_value``.
#
# KNOWN SYMMETRIC EDGE (accepted, SOFT-2091 review): because "operative key = FINAL segment", the mirror
# of the dotted-path fix leaks — a secret whose LAST segment is itself an allowlisted token
# (``secret.foreign_key=<blob>``, ``token.primary_key=<blob>``) is treated as a row key and excluded.
# This needs pathological naming (a real secret named ``foreign_key`` under a secret-y namespace) and is
# consistent with the precision-over-recall stance; identity + vendor shapes stay the fail-closed core.
_GENERIC_ALLOWLIST_RX = re2.compile(
    r"(?i)(?:"
    r"api[_.\-]?(?:id|name|version)"  # …api_id / api.name / api-version (config field, not a secret)
    r"|(?:foreign|primary|natural|unique)[_.\-]?key"  # SQL DDL …foreign_key / primary_key (a row key)
    r")$"  # tail-anchored: the allowlisted token must be the key's FINAL segment (adjacent to the operator)
)


def _value_span(match: re2._Match, value_group: int | str | None, groupindex: dict[str, int]) -> tuple[int, int]:
    """Span of the portion to mask for *match*.

    ``value_group is None`` masks the whole match. Otherwise masks that named/numbered
    group (e.g. ``"val"`` for generic_secret_kv, keeping the key name + separator visible).
    Named groups are resolved to int indices via *groupindex* because re2's
    ``span()`` only accepts an int. If the chosen group did not participate (span is
    ``(-1, -1)``), falls back to the whole match. All patterns here reference groups that
    exist, so the fallback is defensive.
    """
    if value_group is None:
        return match.span()
    idx = groupindex[value_group] if isinstance(value_group, str) else value_group
    start, end = match.span(idx)
    if start < 0 or end < 0:  # pragma: no cover - defensive
        return match.span()
    return start, end


# --- Lookaround emulation: re2 has no lookahead/lookbehind, so each of the three patterns
#     that used it drops the lookaround from the regex and enforces the same boundary with a
#     tiny LINEAR check here at match time (no backtracking, no ReDoS). -----------------------
# Anchored (via .match) mirror of the anthropic_key pattern, used by _skip_openai_ant.
_ANTHROPIC_MATCH_RX = re2.compile(_ANTHROPIC_KEY_BODY)


def _skip_openai_ant(text: str, m: re2._Match) -> bool:
    """openai_key former ``(?!ant-)``: skip a match ONLY when the anthropic class actually claims
    it — i.e. a full ``sk-ant-<seg>-<seg…>`` key — so anthropic wins its own tokens. A bare
    ``sk-ant-<body>`` with no SECOND segment is NOT an anthropic match, so openai must still mask
    it — openai_key is the ONLY net for such a token (there is no entropy backstop fallback).
    Mirrors the anthropic MATCH, not merely the ``sk-ant-`` prefix."""
    return _ANTHROPIC_MATCH_RX.match(m.group()) is not None


# gcp_api_key's former trailing ``(?![A-Za-z0-9_-])`` no longer needs a match-time skip: it is a
# CONSUMING boundary ``(?:[^A-Za-z0-9_-]|$)`` in the pattern (outside the ``val`` group). This both
# avoids masking a 39-char prefix of a longer url-safe blob and keeps a genuine nested key findable
# in a single linear finditer pass — replacing the former ``_skip_gcp_run`` + ``reconsider_on_reject``
# restart loop, whose per-reject finditer re-prime re-encoded the whole string (O(n^2), SOFT-2091).


def _skip_generic_value(text: str, m: re2._Match, groupindex: dict[str, int]) -> bool:
    """generic_secret_kv layer-2 filter: skip a keyword-anchored candidate whose VALUE is not
    secret-shaped. This is the article's entropy-as-a-FILTER + allowlist, applied ONLY to the
    value the keyword-anchored regex already captured (never to the raw body). A candidate is
    skipped (dropped) when EITHER:

      • the KEY NAME is an allowlisted false positive — ``api_id`` / ``api_name`` / ``api_version``
        or a SQL DDL ``foreign_key`` / ``primary_key``; see ``_GENERIC_ALLOWLIST_RX``. Tested on the
        key-name context, never the value; or
      • the value is entirely ``[A-Za-z_.-]`` — a word/identifier, not a secret (the allowlist:
        a real secret value contains at least one non-letter char — a digit / ``=`` / ``+`` / …);
        e.g. ``api_key: "topsecretvalue"`` or ``client_secret='swordfish-99'`` are NOT masked; or
      • the value's Shannon entropy is below ``_GENERIC_ENTROPY_MIN_BITS`` (~3.5 bits/char) — a
        low-entropy false positive (``extremelySecret123`` @ 3.3, ``Prod1MyService`` @ 3.3,
        ``deadbeefcafe1234`` @ 3.0) is dropped, while a real random token (@ >= 3.5) is masked.

    Every check is O(len) over the captured value / key-name span, and those spans sum to <= len(text)
    across all candidates, so the scan stays linear. A high-entropy blob with a non-letter char under
    a genuine secret keyword (``api_key=<40-char blob>``) passes all three and IS masked — the AC-3 case."""
    start, end = m.span(groupindex["val"])
    if start < 0:  # pragma: no cover - defensive; val always participates for a match
        return True
    # Key-name allowlist (article layer-3 excludes): test the captured KEY NAME, tail-anchored, so
    # only a key whose FINAL segment is the allowlisted token is skipped (``api_name``, ``foreign_key``)
    # — never a real secret keyword sitting after an allowlisted sub-segment (``db.foreign_key.secret``).
    # Leaves ``api_key=``/``password=`` intact. Never touches the value.
    ks, ke = m.span(groupindex["key"])
    if ks >= 0 and _GENERIC_ALLOWLIST_RX.search(text[ks:ke]):
        return True
    value = text[start:end]
    # Allowlist: an all-``[A-Za-z_.-]`` value is a word/identifier, not a secret.
    if all(ch in _ALLOWLIST_LETTER_CHARS for ch in value):
        return True
    # Entropy FILTER: drop low-entropy candidates (the article's ~3.5 bits/char floor).
    return _shannon_bits_per_char(value) < _GENERIC_ENTROPY_MIN_BITS


def _iter_matches(rx: re2._Regexp, text: str, skip):
    """Yield the matches of *rx* in *text*, honouring a *skip* predicate.

    ``skip(m) -> bool`` is the lookaround-emulation / layer-2 guard; ``skip is None`` means no
    guard (a thin, fast wrapper over ``finditer``). A single non-overlapping ``finditer`` walk,
    rejected matches simply dropped — always LINEAR (one re2 scan, one UTF-8 encode of *text*).

    There is deliberately NO reconsider-the-rejected-span strategy. The earlier one (SOFT-1836
    "Fix 2", used only by gcp) restarted a fresh ``finditer(text, pos)`` per reject; because re2
    re-encodes the WHOLE string on every ``finditer`` call, that was O(n^2) on a pathological
    all-reject body (SOFT-2091 review). Every guard that could hide a nested must-mask candidate
    inside a rejected span now expresses its boundary IN THE REGEX (gcp consumes a trailing
    ``[^A-Za-z0-9_-]``; generic_secret_kv uses a positive value class), so a single pass finds the
    nested candidate too. openai's rejected ``sk-ant-`` tokens are claimed by the earlier anthropic
    class, and a generic candidate rejected by the entropy/allowlist filter is a foreign non-secret
    we deliberately let pass — neither can hide a must-mask candidate, so dropping them is correct.
    """
    if skip is None:
        yield from rx.finditer(text)
        return
    for m in rx.finditer(text):
        if not skip(m):
            yield m


def _shannon_bits_per_char(token: str) -> float:
    """Shannon entropy of *token* in bits per character (0.0 for empty).

    Used by ``_skip_generic_value`` as the layer-2 entropy FILTER on a generic_secret_kv value.
    """
    n = len(token)
    if n == 0:  # pragma: no cover - callers pass a non-empty captured value
        return 0.0
    counts: dict[str, int] = {}
    for ch in token:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _identity_spans(text: str, identity: _Identity) -> tuple[list[tuple[int, int, str]], list[Finding]]:
    """Exact-substring spans for the process's OWN known secret literals.

    ``identity.entries`` is a tuple of ``(secret_value, finding_id)`` pairs pre-sorted
    longest-value-first. Each literal is located by a plain ``str.find`` loop (linear, no
    regex compilation of untrusted secret values → no ReDoS) and every occurrence contributes
    a span. Collected FIRST so identity wins overlaps (first-writer-wins in the rebuild).
    One Finding per distinct finding_id that fired.
    """
    entries = getattr(identity, "entries", None)
    if not entries:
        return [], []
    spans: list[tuple[int, int, str]] = []
    findings: list[Finding] = []
    seen: set[str] = set()
    for value, fid in entries:
        if not value:
            continue
        fired = False
        start = text.find(value)
        while start != -1:
            spans.append((start, start + len(value), fid))
            fired = True
            start = text.find(value, start + len(value))
        if fired and fid not in seen:
            seen.add(fid)
            findings.append(Finding(finding_id=fid, description="known secret literal (identity)"))
    return spans, findings


def redact_secrets(text: str, *, identity: _Identity | None = None) -> GuardResult:
    """Mask secret VALUES in *text* before it is persisted by verbose telemetry capture.

    Only secret values are replaced (with a stable marker); all other bytes are preserved
    verbatim. Pure, never raises. Returns GuardResult where:
      - .cleaned    = text with each secret value replaced by  [REDACTED:<finding_id>]
      - .findings   = one Finding per distinct secret CLASS that fired (finding_id = class,
                      description = human label). Never contains the secret value itself.
      - .original_len = len(text)
      - invisible_stripped=0, truncated=False (this pass does neither)

    ``identity`` (keyword-only, optional): a duck-typed producer exposing ``.entries`` — a
    tuple of ``(secret_value, finding_id)`` pairs, pre-sorted longest-value-first — of the
    process's OWN known secret literals. When provided they are masked by exact substring
    match FIRST, so identity wins overlaps. ``redact_secrets(text)`` with no identity is
    BYTE-IDENTICAL to the shape-only pass.
    """
    # Never raise: any non-str / falsy input yields an empty, well-formed result.
    if not isinstance(text, str):
        return GuardResult(cleaned="", original_len=0)
    if not text:
        return GuardResult(cleaned="", original_len=0)

    original_len = len(text)
    # re2 scans over UTF-8 bytes and raises UnicodeEncodeError on lone surrogates (which stdlib
    # ``re`` tolerated). A non-UTF-8 body CAN still carry a real secret literal — a valid
    # ``sk-ant-…`` sitting alongside a stray surrogate elsewhere in the same string — so we must
    # NOT blindly pass it through (that would fail OPEN). We also can't safely apply masks: span
    # offsets computed on a sanitized copy don't map back to a string that has no UTF-8 form. So
    # we DETECT instead: scan a byte-safe sanitized copy, and if ANY class fires (a real secret
    # literal is present) fail CLOSED, withholding the body. Every remaining class is high-confidence
    # (a vendor shape, an identity literal, or a keyword-anchored + entropy-filtered generic value) —
    # the low-confidence standalone entropy backstop that used to make binary blobs read as secrets
    # is gone (SOFT-2091), so a probe finding now reliably means a real secret. (Not reachable via
    # the current capture pipeline, which decodes bodies with ``errors="replace"``; this keeps the
    # fail-closed guarantee local rather than dependent on caller decode behavior.)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        scan_text = text.encode("utf-8", "replace").decode("utf-8", "replace")
        probe = redact_secrets(scan_text, identity=identity)
        if probe.findings:
            return GuardResult(
                cleaned="[REDACTION_ERROR]",
                findings=(Finding(finding_id="redaction_error", description="redaction failed; body withheld"),),
                invisible_stripped=0,
                truncated=False,
                original_len=original_len,
            )
        return GuardResult(cleaned=text, findings=(), original_len=original_len)
    try:
        # Collect (start, end, finding_id) for every masked span. Dedup findings by class
        # with a `seen` set — same discipline as content_guard._strip_injections.
        spans: list[tuple[int, int, str]] = []
        findings: list[Finding] = []
        seen: set[str] = set()

        # (E) Identity literals FIRST so they win overlaps (first-writer-wins).
        if identity is not None:
            id_spans, id_findings = _identity_spans(text, identity)
            spans.extend(id_spans)
            for f in id_findings:
                if f.finding_id not in seen:
                    seen.add(f.finding_id)
                    findings.append(f)

        # (A) Shape classes + (layer 1/2) the generic keyword-anchored rule.
        for i, (rx, fid, desc, value_group) in enumerate(_COMPILED):
            groupindex = _GROUPINDEX[i]
            # Two classes carry a per-pattern skip predicate driven through _iter_matches (a single
            # linear finditer walk): openai_key emulates its former ``(?!ant-)`` lookahead, and
            # generic_secret_kv applies the layer-2 entropy/allowlist FILTER. gcp's former trailing
            # lookahead is now a consuming boundary IN the regex (no skip, no reconsider) — see its
            # pattern comment and _iter_matches' docstring for why the old reconsider loop was O(n^2).
            if fid == "openai_key":
                skip = lambda m: _skip_openai_ant(text, m)  # noqa: E731
            elif fid == "generic_secret_kv":
                skip = lambda m, gi=groupindex: _skip_generic_value(text, m, gi)  # noqa: E731
            else:
                skip = None
            matched_here = False
            for m in _iter_matches(rx, text, skip):
                start, end = _value_span(m, value_group, groupindex)
                if start >= end:  # empty value: nothing to mask
                    continue
                spans.append((start, end, fid))
                matched_here = True
            if matched_here and fid not in seen:
                seen.add(fid)
                findings.append(Finding(finding_id=fid, description=desc))

        # NOTE (SOFT-2091): the standalone context-free entropy backstop that used to run here is
        # RETIRED. Entropy now only FILTERS the generic rule's captured value (see
        # _skip_generic_value); a bare high-entropy blob with no keyword context passes through.

        if not spans:
            return GuardResult(cleaned=text, findings=(), original_len=original_len)

        # Sort by start; on ties prefer the wider span (an outer class fully containing a
        # nested one wins the range). Then rebuild once, dropping any span that overlaps a
        # range already emitted (first-writer-wins) so overlapping matches collapse cleanly.
        spans.sort(key=lambda s: (s[0], -s[1]))
        parts: list[str] = []
        cursor = 0
        for start, end, fid in spans:
            if start < cursor:
                # Overlaps an already-masked range — don't emit a second marker, but a CROSSING
                # span (start < cursor < end) must still have its tail covered, or the bytes in
                # ``[cursor, end)`` leak out raw (Fix 3). ``max`` extends the mask; a fully
                # contained span (end <= cursor) leaves the cursor put.
                cursor = max(cursor, end)
                continue
            if start > cursor:
                parts.append(text[cursor:start])
            parts.append(_marker(fid))
            cursor = end
        parts.append(text[cursor:])
        cleaned = "".join(parts)

        return GuardResult(
            cleaned=cleaned,
            findings=tuple(findings),
            invisible_stripped=0,
            truncated=False,
            original_len=original_len,
        )
    except Exception:
        # A redactor that crashes is a redactor that can be bypassed — and worse, one that
        # returns the RAW input on failure would write the very secret it was meant to mask
        # straight to disk. So on ANY unexpected failure we fail CLOSED: withhold the entire
        # body (never the raw input) and record a single ``redaction_error`` finding so the
        # caller can see that a body was dropped. We never propagate the exception.
        return GuardResult(
            cleaned="[REDACTION_ERROR]",
            findings=(Finding(finding_id="redaction_error", description="redaction failed; body withheld"),),
            invisible_stripped=0,
            truncated=False,
            original_len=original_len,
        )
