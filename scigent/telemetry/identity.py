"""Identity-based secret denylist for verbose telemetry redaction (obs5, SOFT-1836).

The shape-catalog in :mod:`scigent.telemetry.redact` is a RECALL-oriented backstop: it matches
credentials by their *shape* (``sk-ant-…``, ``dapi…``, a PEM block). But a shape catalog is
inherently leaky — a new vendor prefix, a token with NO distinctive shape (the Claude Code
worker OAuth token has none), or a secret that appears base64'd inside a captured JSON body
all slip through. This module closes that gap from the other direction: SCIGENT knows its OWN
live secrets (it holds them to do its job), so it can build an EXHAUSTIVE denylist of the
exact literal values it possesses and scrub those regardless of vendor or shape.

The two layers are complementary. The shape catalog catches *other people's* secrets that
pass through a captured body (a key a model pasted into a prompt); this identity layer
guarantees SCIGENT's OWN live secrets never egress, even in an encoded form the shape catalog
can't recognise.

Blast-radius container (mirrors :mod:`scigent.state.credentials`):
    :mod:`scigent.telemetry.redact` is deliberately PURE — no I/O, no ``scigent.config`` import,
    never raises — because it runs on the egress hot path and a redactor that can crash is a
    redactor that can be bypassed. This module is the opposite: it is *allowed* to read
    ``os.environ``, import :mod:`scigent.config`, and call the credential resolvers, and it
    contains ALL of that config-reading blast radius. It produces a plain, config-free
    :class:`SecretIdentity` value object that the pure consumer accepts via
    ``redact_secrets(text, *, identity=...)`` — exactly the precedent of
    :mod:`scigent.state.credentials` feeding the engine factory.

Consumer contract:
    :class:`SecretIdentity` carries ``entries``: a tuple of ``(secret_value, finding_id)``
    pairs, deduped and PRE-SORTED longest-value-first. The consumer walks them in that order
    and masks every literal occurrence, labelling each ``[REDACTED:<finding_id>]``. Longest-
    first matters because the consumer merges overlapping spans first-writer-wins: if one
    secret is a substring of another (e.g. a raw value vs. its base64 form, or a DB password
    embedded in a DSN), the longer value must be offered first so it claims its full span
    before the shorter substring can nibble at it.

Safety:
    - ``build_identity_denylist`` MUST NEVER RAISE. Every secret source is wrapped in its own
      try/except; a missing/unset/erroring source simply contributes no entry. Worst case is
      an empty denylist, never a crash on the egress path.
    - A secret VALUE is never logged or exposed here. The ``finding_id`` labels are provider
      names (``identity_anthropic_key`` etc.) — safe to log; the value is not.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.parse
from dataclasses import dataclass

from scigent.config import ScigentConfig

# Minimum length for a secret value to be included. Live credentials are long (the shortest
# real key shapes are >=20 chars); anything under this threshold is far more likely to be a
# coincidental short string (a truncated/blank env var, a placeholder) whose literal masking
# would corrupt unrelated debug text far more often than it protects a real secret. 6 is a
# conservative floor: below it we skip the value AND all of its encoded forms.
_MIN_SECRET_LEN = 6


@dataclass(frozen=True, slots=True)
class SecretIdentity:
    """SCIGENT's own live secret values, ready for literal-match redaction.

    ``entries`` is a tuple of ``(secret_value, finding_id)`` pairs, deduped and sorted by
    DESCENDING ``len(secret_value)`` (longest first) so the consumer's first-writer-wins
    overlap merge masks a substring-of-another secret correctly. Each raw secret may
    contribute several entries sharing one ``finding_id`` (its raw value plus encoded forms).
    """

    entries: tuple[tuple[str, str], ...] = ()

    @property
    def is_empty(self) -> bool:
        """True when there are no secrets to redact (nothing held, or all sources failed)."""
        return not self.entries


def _encoded_forms(value: str) -> list[str]:
    """Return the distinct textual forms *value* may appear as in a captured body.

    A live secret can land in a telemetry body verbatim, but also base64-encoded (an HTTP
    Basic auth header, a serialized credential blob — with OR without ``=`` padding), hex-
    encoded (HMAC-ish payloads, config blobs, some serializers — lower or upper case), url-
    encoded (a query string / form body), or JSON-escaped (embedded inside a JSON string with
    escaped quotes/backslashes/control chars). Each form is masked under the SAME finding_id as
    the raw value. Covering hex and unpadded-base64 here (not leaving them to the shape layer)
    is what makes SOFT-1836's "exact + encoded, no dependence on shape patterns" guarantee hold —
    a hex/base64 blob has no vendor shape and no adjacent secret-keyword, so no other layer would
    catch it (post-SOFT-2091 there is no standalone entropy backstop either); the identity layer
    is the only thing that can. Forms equal to the raw value, and duplicates
    among the forms themselves, are dropped so the denylist stays tight. The raw value is
    intentionally NOT included here — the caller adds it — so an encoder that happens to be an
    identity transform doesn't produce a duplicate.
    """
    forms: list[str] = []
    seen: set[str] = {value}
    raw_bytes = value.encode("utf-8", "surrogatepass")

    def _add(candidate: str) -> None:
        if candidate and candidate not in seen:
            seen.add(candidate)
            forms.append(candidate)

    # base64 standard + urlsafe, PADDED and UNPADDED. strip() removes any trailing newline the
    # encoder could add; rstrip("=") yields the unpadded form some encoders/JWT-style contexts
    # emit. When the value's length makes padding absent, the unpadded form equals the padded
    # one and _add dedupes it away.
    b64_std = base64.b64encode(raw_bytes).decode("ascii").strip()
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii").strip()
    _add(b64_std)
    _add(b64_url)
    _add(b64_std.rstrip("="))
    _add(b64_url.rstrip("="))
    # hex, lower and upper. A hex-encoded secret has no vendor shape and no adjacent secret-keyword,
    # so no shape/keyword-anchored rule catches it (and post-SOFT-2091 there is no standalone entropy
    # backstop) — the identity layer is the only thing that can catch it.
    hex_lower = raw_bytes.hex()
    _add(hex_lower)
    _add(hex_lower.upper())
    # url-encoded (percent-encode everything non-alnum; safe="" so even "/" and "+" encode).
    _add(urllib.parse.quote(value, safe=""))
    # form-encoded (application/x-www-form-urlencoded): quote_plus emits "+" for a space where
    # quote emits "%20", so a form body carrying a secret with a space leaks past the quote
    # form. For a space-free value this equals the quote form and _add dedupes it away.
    _add(urllib.parse.quote_plus(value))
    # JSON-escaped: the value as it appears INSIDE a JSON string. json.dumps wraps it in
    # quotes and escapes interior quotes/backslashes/control chars; [1:-1] drops the wrapping
    # quotes, leaving the escaped body that would sit inside a captured JSON string literal.
    _add(json.dumps(value)[1:-1])
    return forms


def _password_from_database_url() -> str | None:
    """Extract the password from ``SCIGENT_DATABASE_URL`` if it embeds ``user:password@host``.

    ``config.database_url`` reflects this env var verbatim when set (its explicit-DSN escape
    hatch), and the assembled PG URL deliberately OMITS the password — so the only case where
    a password literal actually lives in the URL is a user-supplied DSN in this env var.
    Parsed directly from the env (not via ``config.database_url``) so the PG-assembly branch,
    which imports SQLAlchemy and requires a valid dialect, is never triggered here. Returns
    the URL-decoded password, or None if there is none.
    """
    raw = os.environ.get("SCIGENT_DATABASE_URL", "").strip()
    if not raw or "://" not in raw:
        return None
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.password:
        return None
    # urlsplit leaves the password percent-encoded; decode so the literal on the wire is what
    # we mask (psycopg receives the decoded value). Both raw + decoded get encoded-form
    # treatment downstream, so masking the decoded value also covers common re-encodings.
    return urllib.parse.unquote(parsed.password)


# Each source is a (finding_id, thunk) pair; the thunk returns the secret string or None.
# Every thunk is invoked inside its own try/except in build_identity_denylist, so a raising
# resolver (e.g. a Secrets Manager timeout) is skipped, never fatal.
def _collect_raw_secrets(config: ScigentConfig) -> list[tuple[str, str]]:
    """Return ``(secret_value, finding_id)`` for every live secret SCIGENT currently holds.

    Each source is gathered under its own try/except: an unset env var contributes nothing, a
    raising resolver is skipped. Values are read from ``os.environ`` / the resolvers (the
    config only holds env-var NAMES, not the secret values themselves). Returns raw values
    only; encoding + sorting happens in :func:`build_identity_denylist`.
    """
    raw: list[tuple[str, str]] = []

    def _add_env(env_name: str, finding_id: str) -> None:
        try:
            val = os.environ.get(env_name, "")
            if val and val.strip():
                raw.append((val, finding_id))
        except Exception:
            # Reading os.environ shouldn't raise, but the whole point of this module is that
            # NOTHING here can crash the egress path — so guard even the trivial reads.
            pass

    # API keys whose env-var NAMES are config attributes (verified against scigent/config.py:
    # anthropic_key_env / openai_key_env / xai_key_env / tavily_key_env / paperclip_key_env
    # all exist on ScigentConfig).
    _add_env(config.anthropic_key_env, "identity_anthropic_key")
    _add_env(config.openai_key_env, "identity_openai_key")
    # xAI belongs here for the same reason as the OAuth token below, not merely for symmetry:
    # redact.py has NO shape pattern for an ``xai-`` literal (its ``openai_key`` rule requires a
    # literal ``sk-`` prefix) and the entropy backstop was retired in SOFT-2091. Without this line
    # the xAI key is the one credential SCIGENT holds that nothing masks — an ``sk-ant-…`` pasted into
    # a verbose-telemetry body is caught by shape, an ``xai-…`` egresses raw.
    _add_env(config.xai_key_env, "identity_xai_key")
    # The opt-in DeepSeek provider (text roles only) reads its optional key from this env var; like the
    # xAI key it has no redact.py shape pattern, so value-based masking is the only protection.
    _add_env("SCIGENT_DEEPSEEK_API_KEY", "identity_deepseek_key")
    _add_env(config.tavily_key_env, "identity_tavily_key")
    _add_env(config.paperclip_key_env, "identity_paperclip_key")

    # Claude Code worker OAuth token is env-only (not modelled on config).
    # The OAuth token is the strongest reason this layer exists: it reaches the worker and has
    # NO shape pattern in redact.py, so the shape catalog can never catch it.
    _add_env("CLAUDE_CODE_OAUTH_TOKEN", "identity_oauth_token")

    # bio_tools live credentials, env-only (not modelled on config). The IBM RXN retrosynthesis
    # key is sent as an Authorization header.
    # SOFT-3143 removed the retired literature-metadata provider along with its two env aliases,
    # which were the only reason this block ever mapped two env names onto one finding_id.
    _add_env("IBM_RXN_API_KEY", "identity_ibm_rxn_key")

    # DB password via the state.credentials resolver (env SCIGENT_DB_PASSWORD or AWS Secrets
    # Manager via SCIGENT_DB_SECRET_ARN — the resolver itself already fails soft to None, but we
    # still wrap it: boto import / network are its I/O surface).
    try:
        from scigent.state.credentials import resolve_db_password

        pw = resolve_db_password(config)
        if pw and pw.strip():
            raw.append((pw, "identity_db_password"))
    except Exception:
        pass

    # DB password embedded in an explicit SCIGENT_DATABASE_URL DSN (user:password@host).
    try:
        url_pw = _password_from_database_url()
        if url_pw and url_pw.strip():
            raw.append((url_pw, "identity_db_password"))
    except Exception:
        pass

    return raw


def build_identity_denylist(config: ScigentConfig | None = None) -> SecretIdentity:
    """Build the identity denylist of SCIGENT's own live secret values.

    Gathers every live secret SCIGENT holds (see :func:`_collect_raw_secrets`), computes the
    encoded forms of each (:func:`_encoded_forms`), assembles ``(value, finding_id)`` entries,
    dedupes them, and returns a :class:`SecretIdentity` sorted longest-value-first.

    NEVER RAISES. Each secret source is guarded individually inside
    :func:`_collect_raw_secrets`; the outer body is additionally wrapped so a failure in
    config construction, encoding, or sorting yields an empty denylist rather than an
    exception on the egress path. Called once at router construction, so it stays fast.
    """
    try:
        config = config or ScigentConfig.from_env()
    except Exception:
        return SecretIdentity(entries=())

    try:
        raw_secrets = _collect_raw_secrets(config)
    except Exception:  # pragma: no cover - _collect_raw_secrets is itself fully guarded
        return SecretIdentity(entries=())

    # Assemble (value, finding_id) entries: raw value + its encoded forms, all under the same
    # finding_id. Dedup on the VALUE (first finding_id wins for a colliding value) and skip
    # anything below the length floor — including short encoded forms.
    entries: list[tuple[str, str]] = []
    seen_values: set[str] = set()

    def _emit(value: str, finding_id: str) -> None:
        if len(value) < _MIN_SECRET_LEN:
            return
        if value in seen_values:
            return
        seen_values.add(value)
        entries.append((value, finding_id))

    try:
        for value, finding_id in raw_secrets:
            _emit(value, finding_id)
            for form in _encoded_forms(value):
                _emit(form, finding_id)
    except Exception:  # pragma: no cover - defensive; encoding of a str shouldn't raise
        return SecretIdentity(entries=())

    # Longest value first so the consumer's first-writer-wins overlap merge masks a
    # substring-of-another secret correctly. Secondary key (the value) makes the order
    # deterministic for equal-length values.
    entries.sort(key=lambda e: (-len(e[0]), e[0]))
    return SecretIdentity(entries=tuple(entries))
