"""Text-level redaction passes for the share/export egress boundary (SOFT-3072).

Three passes, applied in this order to every string that may leave the server:

1. **Secrets** — delegated verbatim to :func:`scigent.telemetry.redact.redact_secrets`, the
   repo's only secret pass (keyword-anchored vendor regex → entropy as a filter → exact-match
   identity denylist). It is pure, byte-faithful outside matched spans, never raises, and
   fails closed to ``[REDACTION_ERROR]``. No new regex engine is introduced here.
2. **Identity + paths** — NEW, because nothing in this repo rewrites absolute filesystem
   paths (verified on ``main``). Every AUTHOR's email — the session owner's, and the owners of
   the sessions a fork inherited its rows from — becomes a display name FIRST, and only
   then do absolute paths under any prefix in :attr:`RedactionPolicy.path_roots` become
   ``[workspace]/…`` (longest prefix wins). That order is load-bearing: a Databricks workspace
   path embeds the owner's email as a directory component
   (``/Workspace/Users/owner@org.example/nb.py``), and a root rewrite that ran first would
   consume the local part and leave ``@org.example`` — the org-identifying half — behind.
3. **Residual check** — after rewriting, anything that *still* has an absolute-path shape is
   a root the policy missed. It is never shipped raw: the caller either drops the containing
   block (session blocks — see ``snapshot.py``) or masks the span with ``[path withheld]``
   (the title and the ledger's titles/details, where dropping the unit would be a denial of
   the feature rather than a safety win).

**Code-dev sessions** (:attr:`RedactionPolicy.active_dir_root` set, plan I9) get one more step
inside pass 2, after identity and before the roots: every plain absolute path becomes ``./rel``
under the root session's active directory, else ``<outside>/basename``
(:func:`relativize_active_dir_paths`).

Pass 2 is an ENUMERATION (it can only rewrite roots it was told about) and pass 3 is a
SHAPE test (it flags any absolute path, under any root). That asymmetry is deliberate and is
the whole reason the backstop exists: the rewrite is a nicety, the backstop is the guarantee.

Everything in this module is PURE: no env reads, no I/O, no clock. The identity denylist is
built by the caller (:func:`scigent.telemetry.identity.build_identity_denylist` reads
``os.environ``) and passed in, so this pass stays trivially testable and deterministic.
"""

from __future__ import annotations

import os
import re
from bisect import bisect_right
from dataclasses import dataclass
from typing import TYPE_CHECKING

from scigent.code_dev.workspace.active_dir import OUTSIDE_SHARE_PREFIX, relativize_for_share
from scigent.share.contract import RedactionPolicy
from scigent.telemetry.redact import redact_secrets

if TYPE_CHECKING:
    from typing import Protocol

    class _Identity(Protocol):
        # (secret_value, finding_id) pairs, pre-sorted longest-value-first. Duck-typed at
        # runtime exactly as scigent.telemetry.redact does — only ``.entries`` is ever read.
        entries: tuple[tuple[str, str], ...]


#: What a rewritten path root is replaced by. Deliberately not a real path shape, so a
#: rewritten path can never be mistaken for a residual by the pass below.
#:
#: Square brackets, NOT angle brackets: ``<workspace>`` reads as markup to anyone (or any
#: surface) that does not escape it, and would vanish, leaving ``/secret.png`` looking like a
#: path we failed to rewrite rather than one we did. Matches the ``[path withheld]`` and
#: ``[REDACTED:…]`` markers below, so all three read as the same vocabulary.
WORKSPACE_PLACEHOLDER = "[workspace]"

#: What a residual absolute path is replaced by when the containing document cannot be
#: dropped wholesale (the title, ledger titles/details).
PATH_WITHHELD = "[path withheld]"

#: ``redact_secrets`` withholds an entire body under this marker when its own internals fail.
REDACTION_ERROR_MARKER = "[REDACTION_ERROR]"

#: The marker ``redact_secrets`` writes per masked span: ``[REDACTED:<finding_id>]``. Counting
#: markers (rather than ``GuardResult.findings``, which is deduped to one entry per secret
#: CLASS) is what makes "4 secrets masked" mean four masked values.
_MARKER_RE = re.compile(r"\[REDACTED:([A-Za-z0-9_]+)\]")

#: Identity-denylist findings are named ``identity_*`` by scigent/telemetry/identity.py.
_IDENTITY_PREFIX = "identity_"

# --- Absolute-path shapes ------------------------------------------------------------------
# Characters that may START or continue a token. Everything excluded here terminates it:
# whitespace, quotes, angle brackets (so an HTML attribute value ends at its delimiter),
# bracket/brace closers, backtick, comma and semicolon.
_PATH_CHARS = r"[^\s\"'<>()\[\]{}`,;]"

#: The text is scanned ONE token at a time. A single unbounded character class is linear in
#: the length of the input (no alternation, no nested quantifier), which is what keeps an
#: 8 MiB whitespace-free ``data:`` URI from hanging the pass — see the regression test.
_TOKEN_RE = re.compile(rf"{_PATH_CHARS}+")

#: Characters that may continue a path ONCE ONE HAS STARTED — strictly narrower than a token.
#: The separators dropped here (``:`` ``=`` ``|`` ``&`` ``#`` ``?`` ``*`` ``!`` ``^``) open a
#: NEW field rather than continue a path: a ``PATH``-style list, a URL query or fragment, a
#: shell pipeline, a markdown table row. Letting a masked span run to the end of the token
#: swallowed the rest of the line, and — far worse — hid a SECOND absolute path inside the
#: span of the first, where the offset exemption then made it invisible. Unicode is
#: deliberately still allowed: filenames are not ASCII.
_PATH_BODY = r"[^\s\"'<>()\[\]{}`,;:=|&#?*!^\\]"
_PATH_SEGMENT = r"[^\s\"'<>()\[\]{}`,;:=|&#?*!^\\/]"
_POSIX_BODY_RE = re.compile(rf"{_PATH_BODY}*")

#: Qualification AND extent in one match: a POSIX absolute path is two segments or more
#: (``/Users/x`` yes, ``/help`` no, ``//cdn.example.com/x`` no — the protocol-relative URL
#: fails the first segment). One segment is where the false positives live and where the
#: information does not: SCIGENT's own slash commands, HTTP verbs in prose and single-word site
#: roots are all one segment, and nothing that identifies an org, a user or a project fits in
#: one.
_POSIX_PATH_RE = re.compile(rf"/{_PATH_SEGMENT}+/{_PATH_BODY}*")

#: Same, plus the backslash, for the Windows/UNC shapes where it IS the separator.
_WIN_BODY_RE = re.compile(r"[^\s\"'<>()\[\]{}`,;:=|&#?*!^]*")

#: Schemes whose ``//authority`` names a WEB resource rather than a storage location. Only
#: these are exempt from the shape test — see :func:`_classify_start`. Object-store and
#: lakehouse URIs (``s3://``, ``gs://``, ``abfss://``, ``dbfs://``) are deliberately absent:
#: their authority is a bucket/container name, which is exactly the org-identifying signal
#: this pass exists to strip.
_WEB_SCHEMES = frozenset({"http", "https", "ftp", "ftps", "ws", "wss"})

#: Every way an absolute path can BEGIN, as one alternation scanned left to right so that a
#: token yields ALL of its path starts rather than only its first.
#:
#: * ``colon`` — the ``X:\…`` drive letter AND every ``scheme:/…`` URI, including the
#:   scp-style ``user@host:/srv/x``. It is anchored on the COLON, and the scheme name is then
#:   read backwards by :func:`_classify_start`. Matching the name forwards
#:   (``[A-Za-z][A-Za-z0-9+.\-]*:``) put an unbounded quantifier in front of a literal, which
#:   is the classic backtracking shape: on an 8 MiB base64 payload — one long run with no
#:   colon in it — it cost 20x what the whole scan should. Every alternative here is now
#:   constant work per position.
#: * ``unc``   — ``\\fileserv\share\x`` and ``\Users\x\y``. A UNC authority is a file-server
#:   hostname: the same org-identifying signal ``s3://`` is masked for.
#: * ``tilde`` — ``~/x`` AND ``~user/x``; the second form ships an OS username.
#: * ``posix`` — ``/x/y``, including after a ``=``, ``:``, ``#``, ``&`` or ``|`` inside a
#:   longer token. The lookbehind still rejects a ``/`` that continues a word (``and/or``), a
#:   version (``2026/08/12``), a relative fragment (``docs/Users/x``) or a doubled slash, and
#:   now also one that continues a ``+`` — the only base64 character that is not already
#:   excluded, and therefore the only way a payload could enter path territory mid-blob.
#:
#: Every branch opens with its LITERAL character and asserts backwards afterwards
#: (``/(?<![\w.~/+]/)`` rather than ``(?<![\w.~/+])/``). The two are equivalent, but only the
#: first lets the engine prefilter on a four-character set instead of evaluating four
#: assertions at every offset — worth ~1.8x on a payload-shaped input.
_PATH_START_RE = re.compile(
    r"(?P<colon>:(?<=[A-Za-z0-9+.\-]:)(?=[\\/]))"
    r"|(?P<unc>\\(?<![\w.~/:+\\]\\)\\?)"
    r"|(?P<tilde>~(?<![\w.~/:+]~))"
    r"|(?P<posix>/(?<![\w.~/+]/))"
)

#: What a scheme name may contain, walking back from the colon, and how far back it is worth
#: walking (no registered scheme is anywhere near this long).
_SCHEME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+.-")
_SCHEME_MAX = 40

#: What may sit immediately LEFT of a scheme name. A scheme opens a field, so it starts a
#: token or follows a field separator; one that follows a path character is not a scheme at
#: all (``[workspace]/lib:/Users/x`` — ``lib`` is a directory, and masking it as a scheme
#: would eat content that was never a path).
_SCHEME_LEFT = frozenset("=@#&|?:")

#: The same two-segment test with no opinion about where the path ends, for re-qualifying a
#: span that has been truncated.
_POSIX_MULTI_SEGMENT_RE = re.compile(r"/[^/]+/")

#: ``\\host\share…`` (the authority is the signal, so one segment is enough) or ``\a\b`` with
#: two. The single-backslash form requires its first segment to start with a LETTER so that
#: markdown/LaTeX escaping (``\_a\_b``, ``\#x\#y``) is not read as a path.
_UNC_RE = re.compile(r"\\\\[^\\/]+\\.|\\[A-Za-z][^\\/]*\\[^\\/]")

#: The ``posix`` branch on its own — a further path START inside an already-flagged span.
_NESTED_START_RE = re.compile(r"/(?<![\w.~/+]/)")

#: ``~/x`` or ``~user/x``. The username must be two characters or more, which keeps ``~n/2``
#: (prose arithmetic) out while every real account name stays in.
_TILDE_RE = re.compile(r"~(?:[A-Za-z][A-Za-z0-9._\-]+)?/.")

#: Home-shaped roots, matched EVERYWHERE including inside a web URL, where the generic shape
#: test above is suppressed. This is the one place an enumeration survives, and it is additive
#: — it can only ever flag more, never less. Databricks writes workspace paths into URL
#: fragments (``https://…/#workspace/Users/<email>/nb``), and those must not become
#: unreachable just because the surrounding token is a link.
_URL_EMBEDDED_ROOT_RE = re.compile(rf"(?:/Users/|/home/|/root/|/Workspace/){_PATH_BODY}*")

# --- base64 payloads (NOT paths) -----------------------------------------------------------
# Base64's alphabet contains ``+`` and ``/``, so a blob reads as a deep absolute path: every
# embedded image was being replaced by "[path withheld]" and reported as a residual leak. Two
# independent guards, because inline ``data:`` figures are ordinary transcript material.

#: A ``data:`` URI payload is introduced by exactly this, and ``,`` ends the preceding token.
_BASE64_LEAD = "base64,"

#: How much of a run is inspected before judging it. Bounds the cost on an 8 MiB payload.
_BASE64_PROBE = 256

#: A run this long inside one path segment is not a directory name.
_BASE64_MIN_RUN = 40

#: No ``data:`` payload worth carrying is shorter than this, and the check costs a slice.
_BASE64_MIN_TOKEN = 64

#: A noise segment in the first N segments means the whole candidate is a payload, not a path
#: (``/9j/4AAQ…`` — the JPEG data URI). Beyond that the candidate is a real path with a
#: content-addressed tail (``/Users/x/store/<hash>/y``) and is TRUNCATED rather than dropped,
#: so a crafted trailing segment cannot buy an exemption for the path in front of it.
_BASE64_HEAD_SEGMENTS = 2

_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/=]+")
_BASE64_SEGMENT_RE = re.compile(rf"(?<![^/])[A-Za-z0-9+=]{{{_BASE64_MIN_RUN},}}(?![^/])")
_HAS_LOWER_RE = re.compile(r"[a-z]")
_HAS_UPPER_RE = re.compile(r"[A-Z]")
_HAS_DIGIT_RE = re.compile(r"[0-9]")


@dataclass(frozen=True, slots=True)
class TextRedaction:
    """One string, redacted, plus what the passes did to it.

    ``residual_paths`` counts absolute-path shapes that survived the rewrite. In ``text`` they
    are already masked with :data:`PATH_WITHHELD`; a caller that can afford to drop the whole
    block (a session block) should treat any non-zero count as "withhold", per §1.4.3.

    ``secrets_masked`` and ``identity_masked`` deliberately OVERLAP: the first counts every
    masked secret span (identity-denylist literals included, since they are secrets), the
    second counts identity-attributable masks — denylist literals plus owner-email → display
    name rewrites. Summing the two would double-count; the preview reports them side by side.
    """

    text: str
    secrets_masked: int = 0
    identity_masked: int = 0
    paths_rewritten: int = 0
    residual_paths: int = 0
    #: ``redact_secrets`` failed internally and withheld the body (fail-closed).
    redaction_error: bool = False


def _marker_counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for m in _MARKER_RE.finditer(text):
        fid = m.group(1)
        counts[fid] = counts.get(fid, 0) + 1
    return counts


def redact_secret_values(text: str, *, identity: _Identity | None = None) -> tuple[str, int, bool]:
    """Run the secret pass and count MASKED SPANS (not classes).

    Returns ``(cleaned, masked_count, redaction_error)``. Markers already present in the input
    are subtracted, so a transcript that literally contains ``[REDACTED:foo]`` cannot inflate
    the report. Never raises — ``redact_secrets`` owns that guarantee and is not re-wrapped.
    """
    if not text:
        return "", 0, False
    before = _marker_counts(text)
    result = redact_secrets(text, identity=identity)
    cleaned = result.cleaned
    if cleaned == REDACTION_ERROR_MARKER and text != REDACTION_ERROR_MARKER:
        # Fail-closed: the whole body was withheld. Count it as one masked span so the report
        # is never silently zero for a body that was dropped.
        return cleaned, 1, True
    after = _marker_counts(cleaned)
    masked = sum(max(0, n - before.get(fid, 0)) for fid, n in after.items())
    return cleaned, masked, False


def _identity_marker_count(text: str, *, baseline: dict[str, int] | None = None) -> int:
    """Identity markers ADDED by the pass, never the ones the input already carried.

    Same baseline subtraction :func:`redact_secret_values` does for the secret count, for the
    same reason: transcript text is model-controlled, so ``literal [REDACTED:identity_foo]``
    must not be able to inflate the number a human approves egress on.
    """
    before = baseline or {}
    return sum(
        max(0, n - before.get(fid, 0)) for fid, n in _marker_counts(text).items() if fid.startswith(_IDENTITY_PREFIX)
    )


def _is_component_char(ch: str) -> bool:
    """True when *ch* could belong to the path component next to a root boundary.

    Used on BOTH edges of a candidate root match, which is what makes the root replacement a
    path-boundary operation rather than a substring one: ``/Users/parth`` must not fire inside
    ``/Workspace/Users/parth-old/x`` on either side.
    """
    return ch.isalnum() or ch in "_-.~+@%$"


def _root_spans(text: str, roots: tuple[str, ...]) -> list[tuple[int, int]]:
    """Non-overlapping, ordered spans where a policy root sits on a path boundary."""
    candidates: list[tuple[int, int]] = []
    n = len(text)
    for root in roots:  # longest first
        idx = text.find(root)
        while idx != -1:
            end = idx + len(root)
            lead_ok = idx == 0 or not _is_component_char(text[idx - 1])
            tail_ok = end >= n or not _is_component_char(text[end])
            if lead_ok and tail_ok:
                candidates.append((idx, end))
            idx = text.find(root, idx + 1)
    if not candidates:
        return []
    # Longest root wins a tie at the same offset, and an already-claimed region is never
    # re-entered by a shorter root — "longest prefix wins", expressed as a span sort.
    candidates.sort(key=lambda span: (span[0], -span[1]))
    claimed: list[tuple[int, int]] = []
    reached = -1
    for start, end in candidates:
        if start >= reached:
            claimed.append((start, end))
            reached = end
    return claimed


def _identity_reductions(policy: RedactionPolicy) -> list[tuple[str, str]]:
    """Every ``(email, display name)`` this policy reduces, LONGEST ADDRESS FIRST.

    More than one, because the pass follows the CONTENT'S AUTHORS rather than the exporter (see
    :attr:`RedactionPolicy.inherited_emails`): an awakened fork carries the sharer's own prose, so
    an export of it that masked only the exporter's address published somebody else's — the one
    direction where a "smaller" redaction is a disclosure rather than a nicety.

    Longest first for the reason ``path_roots`` sorts that way: one address can sit inside another
    (``a@lab.test`` inside ``ba@lab.test``), and a shorter match landing first would eat the tail
    of the longer one and leave a fragment that still identifies a person.

    A BLANK entry is dropped, and that clause is load-bearing rather than tidy: ``re.escape("")``
    is the empty pattern, which ``re.subn`` matches between every character — one unknown origin
    owner (a NULL email on a forked-from row) would otherwise interleave a display name through
    the whole document and count an identity mask per character. An address the owner already
    holds is dropped too, which is only housekeeping: the first substitution has already consumed
    every occurrence, so the second pass would find nothing.
    """
    pairs: list[tuple[str, str]] = []
    email = (policy.owner_email or "").strip()
    if email:
        pairs.append((email, policy.owner_display_name))
    for raw in policy.inherited_emails:
        address = raw.strip() if isinstance(raw, str) else ""
        if address and address.lower() != email.lower():
            pairs.append((address, policy.inherited_display_name))
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def rewrite_paths(text: str, policy: RedactionPolicy) -> tuple[str, int, int, frozenset[int]]:
    """Rewrite the owner email to a display name, then ``policy.path_roots`` to a placeholder.

    Returns ``(text, paths_rewritten, identity_masked, placeholder_ends)``, where
    ``placeholder_ends`` holds the offsets in the RETURNED text at which a placeholder this
    call wrote comes to an end. That set is the only thing entitled to the residual-scan
    exemption below — a placeholder that was already in the input gets no such credit.

    IDENTITY RUNS FIRST. A Databricks workspace path carries the owner's email as a directory
    component, so a root replacement that ran first would eat the local part
    (``/Workspace/Users/parth@org/x`` → ``/Workspace[workspace]@org/x``) and strand the domain,
    which is the org-identifying half the reduction exists to remove.

    IDENTITY IS PLURAL. It is every author of the content, not the one account that pressed
    Download — see :func:`_identity_reductions`.

    Roots of one character or less (``""``, ``"/"``) are IGNORED: rewriting every ``/`` in a
    document is not redaction, it is destruction, and a caller that passes ``"/"`` has a bug
    the snapshot must survive rather than obey.
    """
    if not text:
        return text, 0, 0, frozenset()
    text, identity_masked = _reduce_identities(text, policy)
    text, rewritten, ends = _rewrite_roots(text, policy)
    return text, rewritten, identity_masked, ends


def _reduce_identities(text: str, policy: RedactionPolicy) -> tuple[str, int]:
    """The identity half of :func:`rewrite_paths`: every author's email to its display name."""
    identity_masked = 0
    for email, display in _identity_reductions(policy):
        # A LAMBDA, never the string itself: ``re.sub`` reads a string replacement as a
        # TEMPLATE. A display name of ``\g<0>`` would put the owner's email straight back and
        # still count as masked, and ``Team \1`` / ``Parth\`` would raise re.PatternError out
        # of a function whose contract is that it never raises. The name is derived from an
        # account-store value, so none of that is hypothetical. The name is bound as a DEFAULT
        # argument rather than closed over: ``subn`` calls the lambda before the loop moves on, so
        # nothing is wrong today, but a lambda over a loop variable is one refactor away from
        # putting one author's display name over another's address.
        text, hits = re.subn(re.escape(email), lambda _match, name=display: name, text, flags=re.IGNORECASE)
        identity_masked += hits
    return text, identity_masked


def _rewrite_roots(text: str, policy: RedactionPolicy) -> tuple[str, int, frozenset[int]]:
    """The root half of :func:`rewrite_paths`: ``policy.path_roots`` to the placeholder."""
    roots = tuple(
        sorted(
            {r.rstrip("/") for r in policy.path_roots if isinstance(r, str) and len(r.rstrip("/")) > 1},
            key=len,
            reverse=True,
        )
    )
    spans = _root_spans(text, roots) if roots else []
    if not spans:
        return text, 0, frozenset()

    parts: list[str] = []
    ends: set[int] = set()
    cursor = 0
    out_len = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        out_len += start - cursor
        parts.append(WORKSPACE_PLACEHOLDER)
        out_len += len(WORKSPACE_PLACEHOLDER)
        ends.add(out_len)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts), len(spans), frozenset(ends)


# --- Code-dev active directory (CODE_DEV_RUNTIME_PLAN I9) -------------------------------------
#: A path span this pass treats as a plain filesystem path: POSIX-rooted, drive-rooted or UNC. Any
#: other residual shape (``s3://``, ``file://``, ``user@host:/x``, ``~/x``) is not relativized; the
#: older passes handle URIs, and ``~`` cannot be resolved here (this module reads no environment).
_PLAIN_ABS_RE = re.compile(r"(?:[/\\]|[A-Za-z]:[/\\])")


def _path_key(path: str) -> str:
    """A comparison key for the ancestor test: separators unified, trailing ones dropped, casefolded
    (over-matching only ever withholds more)."""
    return re.sub(r"[/\\]+", "/", path).rstrip("/").casefold()


def _outside_form(path: str) -> str:
    base = [part for part in re.split(r"[/\\]", path) if part]
    return f"{OUTSIDE_SHARE_PREFIX}/{base[-1]}" if base else OUTSIDE_SHARE_PREFIX


def _share_form(path: str, root: str, guarded: tuple[str, ...]) -> str:
    """One absolute path as a code-dev share shows it.

    Under ``root``: ``./rel`` (or ``.``) via :func:`relativize_for_share`, the one authored home of the
    rule. Outside: ``<outside>/basename``. Except that a path which IS, or is an ANCESTOR of, a guarded
    root (the active directory or any policy root, e.g. the user's home) becomes the workspace
    placeholder: its basename is typically the user name (``/home/alice`` -> ``<outside>/alice``)."""
    # Only a path THIS platform calls absolute may be compared with the root: ``relativize_for_share``
    # reads a non-absolute path as already relative, so a foreign-platform absolute path (a POSIX path
    # on Windows) would otherwise ship as ``./home/...``.
    if os.path.isabs(path):
        shown = relativize_for_share(path, root)
        if not shown.startswith(OUTSIDE_SHARE_PREFIX):
            return shown
    key = _path_key(path)
    if key and any(g == key or g.startswith(key + "/") for g in guarded):
        return WORKSPACE_PLACEHOLDER
    return _outside_form(path)


def relativize_active_dir_paths(
    text: str, active_dir_root: str, *, path_roots: tuple[str, ...] = ()
) -> tuple[str, int]:
    """Rewrite every plain absolute path in ``text`` for a code-dev share (plan I9, 01 section 3.8).

    Paths under ``active_dir_root`` (the ROOT session's active directory) become ``./rel``; any other
    absolute path becomes ``<outside>/basename`` (or :data:`WORKSPACE_PLACEHOLDER`, see
    :func:`_share_form`). Spans are found with the same root-agnostic shape test as the residual
    backstop, so nothing an export would withhold is missed here, and neither output form is itself an
    absolute-path shape. Returns ``(text, paths_rewritten)``. Pure; never raises for ``str`` input.
    """
    if not text or not isinstance(active_dir_root, str) or not active_dir_root.strip():
        return text, 0
    guarded = tuple(
        k for k in (_path_key(r) for r in (active_dir_root, *path_roots) if isinstance(r, str)) if len(k) > 1
    )
    parts: list[str] = []
    cursor = 0
    count = 0
    for start, end in residual_path_spans(text):
        span = text[start:end]
        if not _PLAIN_ABS_RE.match(span):
            continue
        parts.append(text[cursor:start])
        parts.append(_share_form(span, active_dir_root, guarded))
        cursor = end
        count += 1
    if not count:
        return text, 0
    parts.append(text[cursor:])
    return "".join(parts), count


#: Returned by :func:`_classify_start` for a web URL, whose route is a location on someone
#: else's server rather than on this machine. Masking every link in shared prose would gut
#: the feature; masking every route in prose would too. Only the home-root supplement reaches
#: inside such a token. A sentinel tuple rather than a sentinel object, so the return type
#: stays one shape.
_WEB_URL: tuple[int, int, int] = (-1, -1, -1)


def _looks_like_base64_noise(token: str, start: int, end: int) -> bool:
    """True when ``token[start:end]`` is payload rather than a directory name.

    Cheap and bounded: a fixed-size probe decides, so an 8 MiB run costs the same as a 256
    byte one. Mixed case AND a digit is what separates a base64 blob (essentially certain to
    have all three within 40 characters) from a hex digest or a long human-written name.
    """
    probe = token[start : min(end, start + _BASE64_PROBE)]
    return bool(
        _BASE64_RUN_RE.fullmatch(probe)
        and _HAS_LOWER_RE.search(probe)
        and _HAS_UPPER_RE.search(probe)
        and _HAS_DIGIT_RE.search(probe)
    )


def _base64_noise_segment(token: str, start: int, end: int) -> tuple[int, int] | None:
    """``(offset, segment_index)`` of the first payload-shaped segment in a candidate path."""
    if end - start < _BASE64_MIN_RUN:
        return None
    at = start
    while True:
        match = _BASE64_SEGMENT_RE.search(token, at, end)
        if match is None:
            return None
        if _looks_like_base64_noise(token, match.start(), match.end()):
            return match.start(), token.count("/", start, match.start())
        at = match.end()


def _is_base64_payload_token(text: str, start: int, token: str) -> bool:
    """True for the payload of a ``data:`` URI — ``…;base64,<blob>``.

    ``,`` and ``;`` end a token, so the blob is a token of its own and the lead is verbatim
    in the text before it. Both halves are required: the lead alone would let content smuggle
    a path past the backstop by writing ``base64,`` in front of it.
    """
    lead_at = start - len(_BASE64_LEAD)
    if lead_at < 0 or text[start - 1] != "," or text[lead_at:start].lower() != _BASE64_LEAD:
        return False
    return _looks_like_base64_noise(token, 0, len(token))


def _userinfo_start(token: str, at: int) -> int:
    """Extend a ``host:/path`` match back over ``user@`` so scp-style targets mask whole."""
    if at == 0 or token[at - 1] != "@":
        return at
    start = at - 1
    while start > 0 and token[start - 1] not in "@=|&#?":
        start -= 1
    return start


def _classify_colon(token: str, colon: int) -> tuple[int, int, int] | None:
    """``X:\\…`` or ``scheme:/…``, resolved by reading the name BACKWARDS from the colon."""
    name_start = colon
    while name_start > 0 and token[name_start - 1] in _SCHEME_CHARS:
        name_start -= 1
        if colon - name_start > _SCHEME_MAX:
            return None
    if name_start == colon or not token[name_start].isalpha():
        return None
    if name_start > 0 and token[name_start - 1] not in _SCHEME_LEFT:
        return None
    if colon - name_start == 1:
        # A single letter before the colon is a Windows drive, whichever separator follows.
        end = _WIN_BODY_RE.match(token, colon + 2).end()
        return (name_start, name_start, end) if end > colon + 2 else None
    if token[colon + 1] != "/":
        return None
    doubled = token[colon + 2 : colon + 3] == "/"
    after = colon + 3 if doubled else colon + 2
    if doubled:
        if after < len(token) and token[after] == "/":
            path_start = after  # file:///… — empty authority, so the path is local
        elif token[name_start:colon].lower() in _WEB_SCHEMES:
            return _WEB_URL
        else:
            path_start = after - 1  # keep one slash: the qualifier reads a shape
    else:
        path_start = after - 1
    path = _POSIX_PATH_RE.match(token, path_start)
    if path is None:
        return None
    return _userinfo_start(token, name_start), path_start, path.end()


def _classify_start(token: str, match: re.Match[str], kind: str) -> tuple[int, int, int] | None:
    """``(span_start, path_start, end)`` for one candidate, ``None``, or :data:`_WEB_URL`.

    ``span_start`` is what gets masked (the whole ``s3://…``, the whole ``user@host:/…``);
    ``path_start`` is where the absolute shape begins, which is what the qualifiers read.
    ``end`` is the end of the PATH, never the end of the token.
    """
    start = match.start()
    if kind == "colon":
        return _classify_colon(token, start)
    if kind == "unc":
        end = _WIN_BODY_RE.match(token, match.end()).end()
        return (start, start, end) if _UNC_RE.match(token, start, end) else None
    end = _POSIX_BODY_RE.match(token, match.end()).end()
    return (start, start, end) if _TILDE_RE.match(token, start, end) else None


def _nested_path_starts(token: str, path_start: int, end: int) -> int:
    """How many FURTHER absolute paths begin inside an already-flagged span.

    They are covered by the span that contains them, so they change nothing about what is
    masked — but ``/Users/a/x-/home/b/y`` is two leaked paths, and a report that calls it one
    understates what the person approving egress is approving.
    """
    found = 0
    at = path_start + 1
    while True:
        match = _NESTED_START_RE.search(token, at, end)
        if match is None:
            return found
        if _POSIX_MULTI_SEGMENT_RE.match(token, match.start(), end) is not None:
            found += 1
        at = match.end()


def _scan_token(
    text: str,
    token: str,
    base: int,
    exempt_starts: frozenset[int],
    spans: list[tuple[int, int]],
) -> None:
    """Append every absolute-path span in one token (in text coordinates) to *spans*."""
    length = len(token)
    if length >= _BASE64_MIN_TOKEN and _is_base64_payload_token(text, base, token):
        return
    pos = 0
    claimed: list[tuple[int, int]] = []  # what is reported and masked
    covered: list[tuple[int, int]] = []  # what has been DECIDED, exemptions included
    while pos < length:
        match = _PATH_START_RE.search(token, pos)
        if match is None:
            break
        kind = match.lastgroup
        if kind == "posix":
            # The common case, inlined: qualification and extent come from one match.
            path = _POSIX_PATH_RE.match(token, match.start())
            if path is None:
                pos = match.end()
                continue
            span_start = path_start = match.start()
            end = path.end()
        else:
            found = _classify_start(token, match, kind or "")
            if found is _WEB_URL:
                break
            if found is None:
                pos = max(match.end(), pos + 1)
                continue
            span_start, path_start, end = found
        noise = _base64_noise_segment(token, path_start, end)
        if noise is not None:
            noise_at, segment_index = noise
            if segment_index <= _BASE64_HEAD_SEGMENTS:
                # The candidate IS the payload (`/9j/4AAQ…`), not a path with a payload in it.
                pos = max(match.end(), pos + 1)
                continue
            end = noise_at - 1
            if _POSIX_MULTI_SEGMENT_RE.match(token, path_start, end) is None:
                pos = max(match.end(), pos + 1)
                continue
        # The exemption covers ONLY the path that begins exactly where this pass wrote a
        # placeholder. The scan then resumes at the END of that path: everything after it is
        # a fresh field (`[workspace]/lib:/Users/x`) that the rewrite never cleaned.
        covered.append((base + span_start, base + end))
        if base + span_start not in exempt_starts:
            claimed.append((base + span_start, base + end))
            for _ in range(_nested_path_starts(token, path_start, end)):
                claimed.append((base + path_start, base + end))
        pos = max(end, pos + 1)
    # Home roots are additive: they are found even inside a web URL and even where the generic
    # shape test declined. They are NOT additive over a span already decided above — including
    # one the exemption cleared, or the supplement would hand back the very tail the rewrite
    # just wrote.
    embedded = _URL_EMBEDDED_ROOT_RE.search(token)
    if embedded is None:
        spans.extend(claimed)
        return
    # A BINARY search, not a scan of `covered`. One token can hold tens of thousands of spans
    # (`/Users/a#` repeated is a single token), and testing each home root against every span
    # made the pass quadratic: 0.7 MiB took 93 SECONDS on the egress path.
    covered.sort()
    covered_starts = [span_start for span_start, _ in covered]
    while embedded is not None:
        start = base + _relative_prefix_start(token, embedded.start())
        before = bisect_right(covered_starts, start) - 1
        inside = before >= 0 and covered[before][1] > start
        if not inside and base + embedded.start() not in exempt_starts:
            claimed.append((start, base + embedded.end()))
        embedded = _URL_EMBEDDED_ROOT_RE.search(token, embedded.end())
    spans.extend(claimed)


def _relative_prefix_start(token: str, at: int) -> int:
    """Swallow a leading ``./`` / ``../`` run so a mask cannot leave ``./../..`` behind."""
    while at > 0 and token[at - 1] in "./":
        at -= 1
    return at


def _residual_spans(text: str, exempt_starts: frozenset[int]) -> list[tuple[int, int]]:
    """Every flagged span, sorted, NOT merged — one entry per absolute path found."""
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    for token_match in _TOKEN_RE.finditer(text):
        _scan_token(text, token_match.group(0), token_match.start(), exempt_starts, spans)
    spans.sort()
    return spans


def residual_path_spans(text: str, *, exempt_starts: frozenset[int] = frozenset()) -> list[tuple[int, int]]:
    """Merged, ordered spans of every absolute-path shape still present in *text*.

    PUBLIC AS A TESTED SEAM, and kept in ``__all__`` on purpose: production calls
    :func:`mask_residual_paths` and :func:`redact_text`, which ACT on the residuals, while this
    is the only way to ask WHERE the backstop thinks an absolute path is. That question is what
    ``tests/share/test_share_redaction.py`` asks ~15 times — the false-positive corpus (a git
    SHA, ``a/b/c``, a base64 blob, ``.scigent_v2``) asserts an empty span list, and the exemption
    tests assert exact offsets, neither of which ``(text, count)`` can express. Demoting it to a
    private ``_residual_path_spans`` would only mean every one of those tests reached through the
    underscore, which is a worse statement about the boundary than this one.

    ROOT-AGNOSTIC BY DESIGN. The rewrite in :func:`rewrite_paths` can only know the roots the
    policy enumerated; this backstop must not, or the promise in §1.4.3 ("if an absolute-path
    shape still matches after rewriting, it is not shipped") would only hold for the handful
    of roots someone remembered — and the ones that get forgotten are exactly the interesting
    ones: Unity Catalog volumes, DBFS mounts, ``/Workspace``, ``/opt/<project>``.

    ``exempt_starts`` is the set of offsets at which THIS pass wrote a placeholder, so that
    ``[workspace]/TARASessions/x`` is not withheld as a residual of the rewrite that just
    cleaned it. It is an offset test, not a text test: a placeholder that arrived in the
    content (a model-authored line, a user paste, a prompt injection) is not this pass's work
    and buys the text after it nothing. It exempts one PATH, not the rest of the token.
    """
    return _merge_spans(_residual_spans(text, exempt_starts))


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    merged: list[tuple[int, int]] = [spans[0]]
    for start, end in spans[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def mask_residual_paths(text: str, *, exempt_starts: frozenset[int] = frozenset()) -> tuple[str, int]:
    """Replace every residual absolute path with :data:`PATH_WITHHELD`. Returns (text, count).

    The count is taken BEFORE merging: two paths that abut, or one nested inside another, are
    two leaks in the report even though they share one ``[path withheld]`` in the text.
    """
    spans = _residual_spans(text, exempt_starts)
    if not spans:
        return text, 0
    parts: list[str] = []
    cursor = 0
    for start, end in _merge_spans(spans):
        parts.append(text[cursor:start])
        parts.append(PATH_WITHHELD)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts), len(spans)


def redact_text(text: str, policy: RedactionPolicy, *, identity: _Identity | None = None) -> TextRedaction:
    """Run all three passes over one string. Pure; never raises for any ``str`` input.

    Secrets first, so a credential embedded in a path is masked before the path is rewritten
    and cannot survive as the tail of a ``[workspace]/…`` rewrite.
    """
    if not isinstance(text, str) or not text:
        return TextRedaction(text="")
    cleaned, secrets, failed = redact_secret_values(text, identity=identity)
    identity_hits = _identity_marker_count(cleaned, baseline=_marker_counts(text))
    # Identity first (see rewrite_paths), then the code-dev active-dir pass, then the policy roots.
    cleaned, email_hits = _reduce_identities(cleaned, policy)
    relativized = 0
    if policy.active_dir_root:
        # The root is reduced the same way, so a root that embeds an author's email still matches.
        root, _ = _reduce_identities(policy.active_dir_root, policy)
        cleaned, relativized = relativize_active_dir_paths(cleaned, root, path_roots=policy.path_roots)
    cleaned, paths, placeholder_ends = _rewrite_roots(cleaned, policy)
    cleaned, residual = mask_residual_paths(cleaned, exempt_starts=placeholder_ends)
    return TextRedaction(
        text=cleaned,
        secrets_masked=secrets,
        identity_masked=identity_hits + email_hits,
        paths_rewritten=paths + relativized,
        residual_paths=residual,
        redaction_error=failed,
    )


__all__ = [
    "PATH_WITHHELD",
    "REDACTION_ERROR_MARKER",
    "WORKSPACE_PLACEHOLDER",
    "TextRedaction",
    "mask_residual_paths",
    "redact_secret_values",
    "redact_text",
    "relativize_active_dir_paths",
    "residual_path_spans",
    "rewrite_paths",
]
