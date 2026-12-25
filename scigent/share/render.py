"""Render an already-redacted :class:`SharePayload` to ONE self-contained document (SOFT-3072).

ONE CALLER, ONE PATH: the static ``.html`` EXPORT (:func:`scigent.share.export.export_session_share_html`,
behind the desktop's "Export Share…" action). There are no hosted share links; the file this
module produces is the only way a session leaves the machine, and a file handed to a colleague is
egress.

Self-contained means literally that: inline CSS, no CDN, no font fetch, no script.
An export is opened from ``file://`` where **response headers do not exist**, so the
security boundary has to travel inside the bytes: an inline CSP ``<meta>`` (:data:`SHARE_CSP`)
— ``default-src 'none'`` denies every fetch and every script; ``style-src 'unsafe-inline'`` is
the one grant, because this document's stylesheet is an inline ``<style>`` block and there is no
origin to serve one from; ``img-src data:`` admits inline ``data:`` images and nothing else (a
remote ``<img>`` is the SSRF/pixel-tracker shape this closes).

This module NEVER redacts. Redaction happened at freeze, in ``build_share_snapshot`` (the
transcript) and ``redact_ledger_snapshot`` (the ledger); a ``SharePayload`` and a
``RedactedLedger`` are by construction post-boundary. What this module does owe is ESCAPING:
the payload is redacted, not HTML-safe, so every text field is ``html.escape``d on the way
in. No field ever carries markup.

THAT SENTENCE IS TRUE OF A ``SharePayload`` AND WAS FALSE OF THIS MODULE, which is a distinction
this file used not to make and a reviewer did. :class:`ChildSession` is assembled by the EXPORT, not
by the boundary, and its fields do not all descend from a payload: ``blocks`` and ``title`` do,
``label`` comes from the pin's pseudonym vocabulary — and ``persona`` was ``sessions.active_agent_id``
copied off the pin verbatim. Escaped, never redacted, and an org name, an absolute path, a real
session id and an API key rode it into an exported file. The repair is not a stricter docstring: a
persona now has to arrive as a :class:`~scigent.share.contract.SharePersona`, which only
``scigent/share/snapshot.py::safe_persona`` mints, and anything else is REFUSED here (see
:func:`_member_name`). Refusing is not redacting — this module still transforms nothing; it
declines to render a string whose provenance it cannot see.

**What it looks like** is not "the app" in general — it was designed against the former web share
VIEWER (``SharedSessionView.tsx``, removed with the web platform), and the comparisons below are
to that design. That was the right reference and not an arbitrary one: the viewer and this file render THE SAME CONTENT — one session, its delegates,
its ledger — and a recipient reaches one by following a link and
the other by opening an attachment. Two renderings of one thing should read as one product done
twice, so the arrangement is taken from there wholesale: a header bar with the title, a
``Read-only snapshot`` lock badge and a ``Shared by … · as of …`` byline; a left member tree
listing the host and its delegates, each with its handle under its title; the transcript centred
in a ``max-w-3xl`` column with the app's bubble treatment; the ledger as a static tree above the
transcript. Inside that arrangement the turns are the chat surface's own: user turns as
bubbles, the assistant's prose unboxed beside them, tool calls as collapsed tool cards, thinking
behind a shut ``<details>``, and — as in the viewer — ONE member's transcript on screen at a
time, chosen from the rail (:func:`_member_section`, and the CSS that selects it).

WHERE THE TWO MUST DIFFER, THE DIFFERENCE IS KEPT AND SAID — the point is a document that is
honest about being a document, not one wearing the viewer's clothes:

* the viewer serves LIVE, UNREDACTED rows to a signed-in colleague and says so in its own copy;
  this is the sanitised projection, so :func:`_footer`'s redaction accounting stays. It has no
  counterpart in the viewer and it is not going anywhere.
* the viewer's member tree is a ROUTER — pressing a delegate refetches that member's transcript
  and shows it ALONE. Every member is already in this one file, so the rail is in-page anchors
  (:func:`_member_tree`) and the routing is ``:target``: the members are sibling sections and CSS
  shows the one the fragment names. What the rail cannot be is a jump into a document that holds
  every transcript at once, which is what it was — pressing ``specialist-2`` scrolled the reader
  into the middle of ``specialist-1``'s work and left them to figure out where they had landed.
  The mechanism and, more importantly, how it fails are argued in :data:`_CSS`.
* the viewer's ledger is an interactive tree whose groups expand on click and whose nodes scroll
  the transcript. Here a folded group is a ``<details>`` element (the parser does the expanding)
  and a node links to its message with an in-page ``#m<message_id>`` fragment — no script.
* the viewer hides the tree below ``md`` behind a header toggle. A toggle is script. Rather than
  fake one, the narrow layout STACKS that panel instead of hiding it — a document may not have
  content a reader cannot reach.

DOWN TO THE ICONS, which is the part this file used to approximate and now reproduces. A
thinking disclosure was a bare ``<summary>Thinking</summary>`` — no glyph, no chevron, none of
the chrome the real component gives it — and a reader who knows the product could tell at a
glance they were looking at a dump of a session rather than a copy of one. The rows are now
built against the components themselves (``ai-elements/reasoning.tsx``, ``blocks/ToolCard.tsx``,
``blocks/DelegateCard.tsx``, ``ai-elements/message.tsx``): the same 14px lucide glyph, the same
``text-xs`` muted trigger row, the same chevron that turns a quarter-turn on open, the same
``border-l`` indent under it. See :data:`_ICONS` for where the geometry comes from and
:func:`_tool_icon` for the name→glyph rules, both copied rather than redrawn.

What could NOT be copied is stated where it is decided rather than papered over, because a
static file is genuinely less than a live surface and pretending otherwise is the same class of
lie as a truncated export:

* the app's ``Thought for 12.4 seconds`` needs a span this payload does not carry, so the
  disclosure renders the component's OWN no-duration branch (:func:`_item_html`);
* the app's tool title is ``formatToolTitle(name, args)`` — a verb plus its arguments — and a
  share deliberately carries no arguments at all, so the row shows the gated tool name that is
  the component's fallback shape (:func:`_tool_card`);
* the running spinner, the ``Copy`` button, the ``Expand`` control on a long output and the
  syntax highlighting are all script, and there is none here (:data:`_CSS`).

A child is another section of the host's document, because an exported file is one file. The
``children`` argument's production caller is ``scigent/share/export.py``: it freezes a pin,
redacts every member through ``build_share_snapshot`` with one shared ``aliases`` map, and anchors
each child to the block its spawning turn produced (``ShareBlock.source_index`` is the provenance
that join needs).

The ledger (:func:`_ledger_section`) is the session's top-level summary, folded exactly as the
app shows it: top-level nodes first, each folded group a closed ``<details>`` whose members are
listed in seq order with their own subtrees. Files the session wrote are not carried — an export
is one ``.html`` — so an artifact node is its title and its workspace path as text.

The colours and the type scale were LIFTED from the former web SPA's stylesheet
(``frontend/src/index.css``, removed with the web platform) rather than invented — see :data:`_CSS` for
the token-by-token provenance. They are inlined as literal values because this file has no
build step, no stylesheet to import and no font to fetch; ``Inter Tight`` / ``IBM Plex Mono``
are *named* first in the stacks so a recipient who has them sees the real faces, and everyone
else falls through to the system stack. Naming a family is not a fetch.

Every disclosure is a ``<details>`` element. That is not a stylistic preference: this document
is defined by "no script runs", so collapse/expand has to be something the HTML parser already
does. A single line of JavaScript here would contradict the CSP the document ships with.

Every icon is an inline ``<svg>``, for the same reason and one more. An icon font is a fetch, an
external sprite is a fetch, and ``img-src data:`` would admit a base64 raster but not a crisp
one at two densities — all three are refused by ``default-src 'none'`` before taste enters into
it. The one remaining option is the geometry itself, in the document, which is also the only
option that survives the recipient having no network at all. The open/closed state of the
chevron is CSS (``details[open] > summary .chev``), so the affordance the app animates with a
class toggle is animated here by the parser flipping one attribute.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from html import escape

from scigent.share.contract import (
    SHARE_HTML_MAX_BYTES,
    RedactedLedger,
    RedactedLedgerNode,
    ShareBlock,
    SharePayload,
    SharePersona,
)
from scigent.state.session_ledger import fold_display_order

#: The document's own policy, carried inline because an export has no response headers.
#:
#: ``default-src 'none'`` is the whole point: no script (inline or otherwise), no fetch, no
#: frame from the network, no font, no connect. The two carve-outs are exactly what a frozen
#: document needs to LOOK like itself offline:
#:
#: * ``style-src 'unsafe-inline'`` — the stylesheet is one inline ``<style>`` block and there is
#:   no origin to serve an external sheet from. A hash/nonce allowlist is not usable either: the
#:   recipient's copy is a file, and a nonce would have to be static, which is no nonce.
#: * ``img-src data:`` — inline images only. Notably this does NOT include ``https:``, so a
#:   remote ``<img>`` cannot phone home from the recipient's browser.
#:
#: ``scripts/verify_share_export.py`` checks a real export's bytes: this exact CSP meta, no inline
#: handlers, no reference that leaves the document. Re-run it after touching this.
SHARE_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"

_ROLE_LABELS = {"user": "User", "assistant": "Scigent"}

#: The glyphs, COPIED rather than drawn. Every string below is the ``__iconNode`` geometry from
#: the removed SPA's icon package — ``lucide-react/dist/esm/icons/<name>.mjs``,
#: lucide-react v1.21.0, ISC — transcribed to markup with no other change, so a row in an export
#: and the same row in the app are the same shape and not a similar one. Re-copy from there if a
#: glyph ever looks wrong (from the published lucide-react package); do not adjust a path by eye.
#:
#: The wrapper attributes in :func:`_icon` are lucide's ``defaultAttributes``, minus ``width`` /
#: ``height`` (CSS sizes them, matching the components' ``size-3.5``) and minus ``xmlns``. Dropping
#: the namespace is deliberate twice over: the HTML parser puts an inline ``<svg>`` in the SVG
#: namespace on its own, so the attribute buys nothing — and it is the only ``http://`` that would
#: otherwise appear in this document, which is a property worth being able to grep for in a file
#: whose whole promise is that it fetches nothing.
#:
#: They are inlined at every use rather than declared once in a ``<defs>`` and referenced with
#: ``<use href="#…">``. The sprite would be smaller, and it would put a reference into a document
#: whose entire security argument is "there is nothing to resolve here" — a same-document fragment
#: is not a fetch, but that is a sentence somebody would have to re-derive against every future
#: CSP. Duplication costs a few hundred bytes per row against an 8 MiB cap; the argument costs
#: more.
_ICONS = {
    # ai-elements/reasoning.tsx — SparklesIcon, the thinking disclosure's mark.
    "sparkles": (
        '<path d="M11.017 2.814a1 1 0 0 1 1.966 0l1.051 5.558a2 2 0 0 0 1.594 1.594l5.558 1.051a1 1 0 0 1 0 '
        "1.966l-5.558 1.051a2 2 0 0 0-1.594 1.594l-1.051 5.558a1 1 0 0 1-1.966 0l-1.051-5.558a2 2 0 0 "
        '0-1.594-1.594l-5.558-1.051a1 1 0 0 1 0-1.966l5.558-1.051a2 2 0 0 0 1.594-1.594z"/>'
        '<path d="M20 2v4"/><path d="M22 4h-4"/><circle cx="4" cy="20" r="2"/>'
    ),
    # Every collapsible trigger in the app: rotated 90° when open.
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    # blocks/DelegateCard.tsx — the glyph that marks a delegation hand-off.
    "corner-down-right": '<path d="m15 10 5 5-5 5"/><path d="M4 4v7a4 4 0 0 0 4 4h12"/>',
    # pages/share/SharedSessionView.tsx — the header bar's "Back to the spawning turn" button,
    # which is the same journey back up the tree that _member_section offers.
    "corner-left-up": '<path d="M14 9 9 4 4 9"/><path d="M20 20h-7a4 4 0 0 1-4-4V4"/>',
    # pages/share/SharedSessionView.tsx — the "Read-only snapshot" badge in the header bar.
    "lock": '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    # pages/share/SharedLedger.tsx — "there are bytes behind this row".
    "download": ('<path d="M12 15V3"/><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/>'),
    # lib/toolIcon.ts, the category set — see _tool_icon for which name picks which.
    "wrench": (
        '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.106-3.105c.32-.322.863-.22.983.218a6 6 0 '
        '0 1-8.259 7.057l-7.91 7.91a1 1 0 0 1-2.999-3l7.91-7.91a6 6 0 0 1 7.057-8.259c.438.12.54.662.219.984z"/>'
    ),
    "terminal": '<path d="M12 19h8"/><path d="m4 17 6-6-6-6"/>',
    "file-text": (
        '<path d="M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 '
        '8v12a2 2 0 0 1-2 2z"/><path d="M14 2v5a1 1 0 0 0 1 1h5"/><path d="M10 9H8"/><path d="M16 13H8"/>'
        '<path d="M16 17H8"/>'
    ),
    "globe": (
        '<circle cx="12" cy="12" r="10"/>'
        '<path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/>'
    ),
    "bot": (
        '<path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M2 14h2"/>'
        '<path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/>'
    ),
    "ban": '<circle cx="12" cy="12" r="10"/><path d="M4.929 4.929 19.07 19.071"/>',
    "send": (
        '<path d="M14.536 21.686a.5.5 0 0 0 .937-.024l6.5-19a.496.496 0 0 0-.635-.635l-19 6.5a.5.5 0 0 0-.024.937l7.93 '
        '3.18a2 2 0 0 1 1.112 1.11z"/><path d="m21.854 2.147-10.94 10.939"/>'
    ),
    "inbox": (
        '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/>'
        '<path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 '
        '0-1.79 1.11z"/>'
    ),
    "list-todo": (
        '<path d="M13 5h8"/><path d="M13 12h8"/><path d="M13 19h8"/><path d="m3 17 2 2 4-4"/>'
        '<rect x="3" y="4" width="6" height="6" rx="1"/>'
    ),
    "timer": (
        '<line x1="10" x2="14" y1="2" y2="2"/><line x1="12" x2="15" y1="14" y2="11"/><circle cx="12" cy="14" r="8"/>'
    ),
}


def _icon(name: str, *, extra: str = "") -> str:
    """One inline lucide glyph, sized by CSS and hidden from assistive tech.

    ``aria-hidden`` because every icon here sits beside a text label that already says the same
    thing — the sparkle does not mean anything the word ``Thought`` next to it does not.
    """
    classes = f"i {extra}".strip()
    return (
        f'<svg class="{classes}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f"{_ICONS[name]}</svg>"
    )


#: The chevron, in the one shape every trigger row uses it.
_CHEVRON = _icon("chevron-right", extra="chev")


def _tool_icon(name: str) -> str:
    """Pick a tool's category glyph, PORTING ``frontend/src/lib/toolIcon.ts`` rule for rule.

    Order matters here exactly as it does there: the specific names (``sys_terminal_close``,
    ``sys_session_close``) have to match before the broader category prefix, or every closing tool
    gets the category's own glyph instead of the ban.

    Two branches of the original are deliberately absent, and neither is a simplification:

    * the STATE icons (spinner, error cross, cancelled slash) are decided in ``ToolCard.tsx`` and
      not here, because a state is a live fact. A frozen export has exactly one state — over — and
      the component's own rule for that state is to fall through to the category icon, which is
      what this function returns.
    * ``NATIVE_ICONS`` keys off ``nativeToolType``, a field a ``ShareBlock`` does not carry. A
      provider-managed call therefore lands on the same ``wrench`` fallback the component uses for
      an unrecognised native type, which is a worse icon than the app would show and an honest one.
    """
    if name == "sys_os_shell":
        return "terminal"
    if name in ("sys_os_read", "sys_os_write", "sys_os_edit"):
        return "file-text"
    if name == "sys_terminal_close":
        return "ban"
    if name.startswith("sys_terminal_"):
        return "terminal"
    if name == "sys_session_close":
        return "ban"
    if name.startswith("sys_session_"):
        return "bot"
    if name == "sys_call_async":
        return "send"
    if name == "sys_read_inbox":
        return "inbox"
    if name == "list_tasks":
        return "list-todo"
    if name.startswith("sys_cancel_"):
        return "ban"
    if name == "sys_timer_set":
        return "timer"
    if name == "sys_timer_cancel":
        return "ban"
    if name in ("web_search", "web_fetch"):
        return "globe"
    return "wrench"


#: Chat-surface stylesheet, inlined. Every value below is copied from the SPA rather than
#: chosen here, so an export reads as the same product as the session it came from:
#:
#: | token | light | dark | source in ``frontend/src/index.css`` |
#: |---|---|---|---|
#: | ``--bg`` | ``#F8FAFB`` | ``#061726`` | ``--background`` / ``.app-shell`` canvas |
#: | ``--fg`` | ``#082846`` | ``#EAF1F8`` | ``--foreground`` |
#: | ``--card`` | ``#fff`` | ``#0C2C49`` | ``--card`` |
#: | ``--muted`` | ``#0000000f`` | ``#24425F`` | ``--muted`` (dark = the ``color-mix`` of
#:   ``--muted-foreground`` 15% over ``#0C2C49``, precomputed so the file needs no
#:   ``color-mix`` support) |
#: | ``--muted-fg`` | ``#6f6f6f`` | ``#A9C2DA`` | ``--muted-foreground`` |
#: | ``--line`` | ``#D9D9D9`` | ``rgba(255,255,255,.09)`` | ``--border``; the dark value is the
#:   glass-card border from the ``.dark .bg-card`` rule, because every surface here IS a card
#:   (``--border``'s neutral ``oklch(0.28 …)`` reads as a grey seam on the navy canvas) |
#: | ``--accent`` | ``#DCE8F7`` | ``#04355d`` | ``--accent`` |
#: | ``--radius`` | ``.5rem`` | — | ``--radius``; bubbles use ``rounded-2xl``
#:   (``calc(var(--radius) * 1.8)``) and cards ``rounded-md`` (``* 0.8``), per ``@theme inline`` |
#:
#: Type scale, from the same file: message prose is ``text-[0.9375rem] leading-6
#: tracking-[-0.01em]`` (``ai-elements/message.tsx``, MessageContent — user and assistant share
#: one wrapper, so they stay in lockstep here too); tool/thinking chrome is ``text-xs`` in
#: ``--muted-foreground`` (``blocks/ToolCard.tsx``); the heading step is ``--text-3xl``
#: (32px/36px). Font families are NAMED, never fetched: ``@import`` of the Google font is the
#: one thing from ``index.css`` deliberately left behind (§1.4.5 — no external fetch of any
#: kind), so the stacks fall through to the system faces offline.
#:
#: The trigger rows below are the components' utility strings, translated one-for-one rather than
#: eyeballed, because "close enough" is what made the old document read as a transcript dump:
#:
#: | rule here | the class it comes from |
#: |---|---|
#: | ``summary`` | ``flex w-full items-center gap-1.5 py-0.5 text-muted-foreground text-xs`` +
#:   ``transition-colors hover:text-foreground`` — shared VERBATIM by ``ReasoningTrigger``,
#:   ``ToolTriggerRow`` and ``ToolGroupSummary``, which is why it is one rule here too |
#: | ``.i`` | ``size-3.5 shrink-0`` — every glyph in the chat surface is 14px |
#: | ``.chev`` | ``transition-transform`` + ``rotate-90`` on open. The app toggles a class; here
#:   ``details[open]`` does it, which is the same rotation with no script behind it |
#: | ``.body`` | ``mt-1 ml-2 border-l pl-3 py-1`` — the indent under an open trigger, identical in
#:   ``ReasoningContent``, ``ToolCard``'s ``CollapsibleContent`` and ``DelegateCard``'s inert row |
#: | ``.panel`` / ``.panel-head`` | ``CodeBlock``'s ``rounded-md border bg-background`` and
#:   ``CodeBlockHeader``'s ``border-b bg-muted/80 px-3 py-2 text-xs`` with ``CodeBlockTitle``'s
#:   ``font-medium uppercase tracking-wide`` |
#:
#: THE CHEVRON'S POSITION IS NOT UNIFORM, and that asymmetry is copied on purpose.
#: ``ToolTriggerRow`` gives its title ``flex-1`` so the chevron sits at the row's right edge;
#: ``ReasoningTrigger`` explicitly does NOT (there is a comment there about the affordance ending
#: up "yards from the text it discloses"), so its chevron follows the label. Normalising the two
#: here would silently overrule a decision somebody already argued out in the app.
#:
#: What the stylesheet cannot carry, and does not pretend to: ``ToolCard``'s ``Loader2Icon``
#: spinner (a live tool call), its copy button and its Expand/Collapse control on a long output,
#: and shiki's syntax highlighting — all four are script. The output panel keeps the component's
#: ``max-h-[36rem] overflow-auto``, so a long result scrolls inside its own box exactly as it does
#: in the app; it simply cannot offer to un-truncate itself.
_CSS = """
:root {
  color-scheme: light dark;
  --bg: #F8FAFB; --fg: #082846; --card: #fff;
  --muted: #0000000f; --muted-fg: #6f6f6f; --line: #D9D9D9; --accent: #DCE8F7;
  --radius: .5rem;
  --sans: "Inter Tight", ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  --mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #061726; --fg: #EAF1F8; --card: #0C2C49;
    --muted: #24425F; --muted-fg: #A9C2DA; --line: rgba(255, 255, 255, .09); --accent: #04355d;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 0;
  font-family: var(--sans);
  font-size: .9375rem; line-height: 1.5rem; letter-spacing: -.01em;
  color: var(--fg); background: var(--bg);
}

/* --- the header bar (SharedSessionView's <header>) --------------------------- */
/* `flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b px-4 py-2`, and the title is
   `truncate text-sm font-medium` — NOT the 32px display heading this document used to open
   with. The viewer's title bar is a strip of chrome above the reading column, and an export
   that opens on a poster-sized heading is the single loudest way it stops looking like the
   link it came from. */
.topbar {
  display: flex; flex-wrap: wrap; align-items: center; column-gap: .75rem; row-gap: .25rem;
  border-bottom: 1px solid var(--line); padding: .5rem 1rem;
}
.topbar h1 { font-size: .875rem; line-height: 1.25rem; font-weight: 500; margin: 0; min-width: 0; }
/* `rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground` with a size-3 lock. */
.badge {
  display: inline-flex; align-items: center; gap: .25rem; border-radius: 9999px;
  background: var(--muted); padding: .125rem .5rem;
  font-size: .6875rem; line-height: 1rem; color: var(--muted-fg);
}
.badge .i { width: .75rem; height: .75rem; }
.byline { font-size: .6875rem; line-height: 1rem; color: var(--muted-fg); margin: 0; }

/* --- the three-panel shell -------------------------------------------------- */
/* The viewer is `flex h-dvh flex-col` with a `flex min-h-0 flex-1` row under the header. A file
   is not an app shell: it scrolls as one page and it prints, so the row is `flex-wrap` and the
   side panels are sticky columns rather than children of a full-height flexbox. `align-items:
   flex-start` is what makes `position: sticky` work on them at all. */
.shell { display: flex; flex-wrap: wrap; align-items: flex-start; }
.main { flex: 1 1 100%; min-width: 0; }
/* `mx-auto w-full max-w-3xl gap-4 pt-6 pb-6`, from ConversationContent. */
.doc { max-width: 48rem; margin: 0 auto; padding: 1.5rem 1rem 3rem; }

/* The member tree: `hidden w-56 shrink-0 flex-col gap-0.5 overflow-y-auto border-r p-2 md:flex`.
   Hidden below `md` exactly as the viewer hides it, and the justification had to be re-argued
   when the rail became the switch rather than a scroll: nothing is UNREACHABLE without it. Every
   delegate is a link at the call that spawned it (`.delegate`), and every member section carries
   a link back up (`.member-up`), so the tree is navigable in both directions on a phone. What is
   lost below `md` is jumping between cousins in one press, which is a convenience; content a
   reader cannot reach at all is the thing this document may not have. */
.tree { display: none; }
.tree-head {
  font-size: .6875rem; line-height: 1rem; font-weight: 500; text-transform: uppercase;
  letter-spacing: .05em; color: var(--muted-fg); margin: 0 0 .25rem; padding: 0 .5rem .25rem;
}
.tree-row {
  display: block; border-radius: calc(var(--radius) * .8); padding: .375rem .5rem .375rem 0;
  font-size: .75rem; line-height: 1.125rem; color: var(--fg); text-decoration: none;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.tree-row:hover { background: var(--accent); }
.tree-row span { display: block; overflow: hidden; text-overflow: ellipsis; }
.tree-label { font-size: .625rem; line-height: .875rem; color: var(--muted-fg); }

/* --- turns ------------------------------------------------------------------ */
.thread { display: flex; flex-direction: column; gap: 1rem; }
.msg { display: flex; flex-direction: column; gap: .375rem; max-width: 95%; }
.msg--user { margin-left: auto; align-items: flex-end; }
.who {
  font-size: .6875rem; line-height: 1rem; letter-spacing: .08em; text-transform: uppercase;
  color: var(--muted-fg); margin: 0;
}
.bubble { display: flex; flex-direction: column; gap: .375rem; min-width: 0; max-width: 100%; }
.msg--user .bubble {
  width: fit-content; background: var(--muted); border: 1px solid var(--line);
  border-radius: calc(var(--radius) * 1.8); padding: .75rem 1rem;
}
.prose { white-space: pre-wrap; overflow-wrap: anywhere; margin: 0; }

/* --- disclosures: tool cards, thinking, child sessions ---------------------- */
details { min-width: 0; }
/* The one trigger row, because the app has one: reasoning, tool and step-group triggers all
   carry the same utility string. `list-style: none` + the webkit rule remove the UA's own
   marker — the chevron below is the affordance, and two of them is a broken-looking row. */
summary {
  cursor: pointer; list-style: none; display: flex; align-items: center; gap: .375rem;
  padding: .125rem 0; font-size: .75rem; line-height: 1.25rem; color: var(--muted-fg);
  transition: color .15s;
}
summary::-webkit-details-marker { display: none; }
summary:hover { color: var(--fg); }
/* size-3.5, and `flex: none` so a long label never squeezes the glyph out of shape. */
.i { width: .875rem; height: .875rem; flex: none; }
.chev { transition: transform .15s; }
details[open] > summary .chev { transform: rotate(90deg); }
/* Right-edge on a tool card, beside the label on a thought — see the asymmetry argued in this
   constant's docstring; it is the components' own split. */
.tool > summary > .chev { margin-left: auto; }
.tool, .think { margin: 0; }
/* The trigger row's title, `ToolTriggerRow`'s own split: the verb `font-semibold text-foreground`
   so the action stands out, the body left in the row's muted colour. */
.verb { font-weight: 600; color: var(--fg); }
.tool-body { min-width: 0; overflow-wrap: anywhere; }
/* Mono only where the title IS the bare tool name — `sys_os_read` set in the prose face reads as
   a typo, and `Read dose_response.csv` set in mono reads as code. The app only ever has the
   second case, so this is one rule it does not need. */
.tool-name { font-family: var(--mono); font-weight: 500; color: var(--fg); min-width: 0; overflow-wrap: anywhere; }
/* `space-y-2` between the Parameters and Output panels. */
.panel + .panel { margin-top: .5rem; }
/* A tool whose result the sharer did not carry: the same row, minus the affordance. Copied from
   `ReasoningTrigger`'s non-expandable branch, which is a flat div with no chevron and no
   pointer — the app's own answer to "there is nothing behind this". */
.flat {
  display: flex; align-items: center; gap: .375rem; padding: .125rem 0;
  font-size: .75rem; line-height: 1.25rem; color: var(--muted-fg);
}
.body { margin: .25rem 0 0 .5rem; border-left: 1px solid var(--line); padding: .25rem 0 .25rem .75rem; }
.panel {
  border: 1px solid var(--line); border-radius: calc(var(--radius) * .8);
  background: var(--bg); overflow: hidden;
}
.panel-head {
  border-bottom: 1px solid var(--line); background: var(--muted);
  padding: .375rem .75rem; font-size: .6875rem; line-height: 1rem; font-weight: 500;
  text-transform: uppercase; letter-spacing: .05em; color: var(--muted-fg);
}
.out {
  white-space: pre-wrap; overflow-wrap: anywhere; font-family: var(--mono);
  font-size: .75rem; line-height: 1.125rem; color: var(--fg);
  padding: .5rem .75rem; margin: 0; max-height: 36rem; overflow: auto;
}
/* text-xs muted, and NOT italic. `ReasoningContent` renders ordinary prose one step down the
   type scale; the italic here was this file's own invention and it made a long thought read as
   a pull quote. */
.think .body { font-size: .75rem; line-height: 1.125rem; color: var(--muted-fg); }

/* --- ONE MEMBER AT A TIME, AND NOT ONE LINE OF SCRIPT TO DO IT --------------- */
/* The viewer's rail is a router: press a delegate and you get THAT session's transcript, by
   itself. This document did the opposite — every delegate's transcript was nested inline at the
   call that spawned it — so the same press was a jump into the middle of a long page, and a
   reader who asked for `specialist-2` landed somewhere inside `specialist-1`'s work with no way
   to tell whose transcript they were reading. Rendering those sections OPEN (so the jump at
   least landed on content) made the page longer and the problem worse.

   Every member is a sibling section now and `:target` chooses the one on screen. A fragment is
   the only piece of navigation state a browser keeps for a document with no script, and
   `<details>` — this file's answer to every other fold — cannot do it: nothing in HTML shuts one
   disclosure when another opens.

   HOW IT FAILS IS WHY IT IS SHAPED THIS WAY. `:has()` is the one modern selector in this file
   (Chrome 105, Safari 15.4, Firefox 121 — and a `file://` export can be opened by anything), and
   a browser that does not know a selector DROPS THE WHOLE RULE. So the rule that needs `:has()`
   is deliberately the one that HIDES, never one that shows: lose it and the host's transcript
   simply stays on the page above the selected delegate, which is this document as it shipped
   last month. There is no combination of unsupported selectors that renders nothing: the root
   carries no other display rule, and `:target` has been in Selectors 3 since IE9.

   THE COST, STATED: a member that is not on screen is `display: none`, so the reader's own Cmd-F
   does not reach it. The viewer has the same hole for a better reason (it has not fetched the
   other members), the rail says what else is here, and printing puts the whole tree back — see
   the `@media print` block. */
.member--child { display: none; }
.member--child:target { display: block; }
/* …or holding what was targeted, which is the way back IN. `.member-up` links to the marker at
   the spawn point, and for a delegate of a delegate that marker lives inside another member's
   section — so returning to it has to bring that section with it, exactly as the viewer's
   `Back to the spawning turn` routes to the parent member AND scrolls to the message. A separate
   rule rather than a second selector on the one above, because a browser drops a whole rule it
   cannot parse and the `:target` half must survive that. */
.member--child:has(:target) { display: block; }
body:has(.member--child:target) .member--root { display: none; }
body:has(.member--child :target) .member--root { display: none; }

/* A member section's own header, which the viewer has no counterpart for because it does not
   need one: there, "which session am I reading" is in the title bar (`· viewing scout-1`), the
   highlighted rail row and the `Back to the spawning turn` button. A file's chrome cannot change
   with the fragment, so the answer travels with the section instead. */
.member-head {
  display: flex; align-items: center; flex-wrap: wrap; gap: .375rem;
  border-bottom: 1px solid var(--line); padding-bottom: .5rem; margin-bottom: 1rem;
  font-size: .75rem; line-height: 1.25rem; color: var(--muted-fg);
}
/* `CornerLeftUpIcon` + the viewer's own two labels, from SharedSessionView's header button. */
.member-up { display: inline-flex; align-items: center; gap: .25rem; margin-left: auto; color: var(--muted-fg); }
.member-up:hover { color: var(--fg); }
/* The delegation MARKER, left exactly where the nested transcript used to be. Parth's reason for
   keeping it is the reason it cannot be dropped when the transcript moves out: it is the only
   thing in the document that records WHEN the host handed this work over. `DelegateCard`'s inert
   row is its shape (`mt-1 ml-2 border-l pl-3 py-1 text-xs text-muted-foreground` + the corner
   glyph); it is an `<a>` and not a `<div>` because here there is somewhere to go. */
.delegate {
  display: flex; align-items: center; gap: .375rem; text-decoration: none;
  margin: .25rem 0 .25rem .5rem; border-left: 1px solid var(--line);
  padding: .25rem .5rem .25rem .75rem; border-radius: calc(var(--radius) * .8);
  font-size: .75rem; line-height: 1.25rem; color: var(--muted-fg);
}
.delegate:hover { background: var(--accent); color: var(--fg); }
.go { margin-left: auto; }
.child-label {
  font-family: var(--mono); font-size: .75rem; color: var(--fg);
  background: var(--accent); border-radius: calc(var(--radius) * .8); padding: .05rem .375rem;
}

/* --- the ledger: a static top-down tree above the transcript ---------------- */
/* Full width under the header bar, because it is the session's own summary and the first thing a
   reader is owed. Groups are `<details>` (the parser expands them), so no script is involved. */
.ledger { padding: .75rem 1rem; border-bottom: 1px solid var(--line); }
.panel-title {
  font-size: .6875rem; line-height: 1rem; font-weight: 500; text-transform: uppercase;
  letter-spacing: .05em; color: var(--muted-fg); margin: 0;
}
.ledger-head { display: flex; align-items: baseline; gap: .5rem; }
.ledger-head .panel-title { flex: 1 1 auto; }
.meta { font-size: .6875rem; line-height: 1rem; color: var(--muted-fg); margin: 0; }
.lt { list-style: none; margin: .25rem 0 0; padding: 0; }
.lt .lt { margin: 0 0 0 .5rem; padding-left: .75rem; border-left: 1px solid var(--line); }
.lt li { font-size: .8125rem; line-height: 1.25rem; padding: .125rem 0; overflow-wrap: anywhere; }
.lt a { color: var(--fg); }
.lt summary { cursor: pointer; }
.kind {
  border-radius: calc(var(--radius) * .5); background: var(--muted); padding: 0 .25rem;
  font-size: .625rem; line-height: 1rem; text-transform: uppercase; letter-spacing: .05em;
  color: var(--muted-fg);
}
.path { font-family: var(--mono); font-size: .6875rem; color: var(--muted-fg); }
/* The "auto-checked" verdict mark (export only; the app's graph shows none). Calm: theme
   colours only, the state carried by the word, unmet set apart by weight and an outline. */
.verdict {
  border-radius: calc(var(--radius) * .5); padding: 0 .25rem; white-space: nowrap;
  font-size: .625rem; line-height: 1rem; letter-spacing: .02em; color: var(--muted-fg);
  border: 1px solid var(--line);
}
.verdict-met { background: var(--accent); color: var(--fg); border-color: transparent; }
.verdict-unmet { color: var(--fg); border-color: var(--fg); font-weight: 600; }
.st { font-size: .6875rem; color: var(--muted-fg); }
.empty { color: var(--muted-fg); font-style: italic; }
/* No counterpart in the viewer, and it stays: that surface serves live UNREDACTED rows to a
   signed-in colleague, and this file is the sanitised projection. Full width under the shell,
   because it is a statement about the whole document rather than about one panel. */
.foot {
  padding: 1rem; border-top: 1px solid var(--line);
  font-size: .75rem; line-height: 1.125rem; color: var(--muted-fg);
}
.foot p { margin: 0 0 .4rem; }
.foot ul { margin: .2rem 0 .6rem; padding-left: 1.1rem; }

/* --- the viewer's own breakpoints ------------------------------------------- */
/* `md` (48rem) brings in the member tree — the viewer's own breakpoint, so a reader with both
   surfaces open at one window size sees one layout. */
@media (min-width: 48rem) {
  /* `height`, NOT `max-height`. `.shell` is `align-items: flex-start`, so the rail is only as tall as its two or three rows, and `border-right` is a
     column divider that stopped a couple of inches down the page with a mile of transcript
     beside it. Pinned to the viewport instead: sticky at 100vh, the rule spans the window at
     every scroll position, which is the line the reader is being shown in the first place. */
  .tree {
    display: flex; flex-direction: column; gap: .125rem;
    flex: 0 0 14rem; border-right: 1px solid var(--line); padding: .5rem;
    position: sticky; top: 0; height: 100vh; overflow-y: auto;
  }
  .main { flex: 1 1 24rem; }
}
@media (min-width: 90rem) {
  .shell { flex-wrap: nowrap; }
  .main { flex: 1 1 0%; }
}
@media print {
  body { background: #fff; }
  /* Every column becomes a section of one page: sticky, viewport heights and a hidden tree are
     all statements about a window, and a printed export has none. */
  .shell { display: block; }
  .tree { display: none; }
  details { display: block; }
  /* PRINT IS THE WHOLE TREE, ON PURPOSE, and it is the one place the one-at-a-time rule above is
     deliberately overruled. On screen a fragment is state a reader can change; paper has no
     fragment and no rail, so printing a targeted export would silently produce ONE member's
     transcript — a document that looks complete and is not, which is the same class of lie as a
     truncated export. Both selectors mirror the screen rules exactly (same specificity), so
     source order decides and no `!important` is needed: this block must stay BELOW the
     one-at-a-time rules above. (`_rail_css` appends after it and is free to, being about the
     rail's colour rather than about what is displayed.) */
  .member--child { display: block; }
  body:has(.member--child:target) .member--root { display: block; }
  body:has(.member--child :target) .member--root { display: block; }
}
"""


@dataclass(frozen=True)
class ChildSession:
    """One delegate's already-redacted transcript, to nest under the turn that spawned it.

    A session is a tree, so an export of one has to be a tree — an exported host whose delegates
    are missing is a document that cannot explain its own conclusions.
    This lives here rather than in ``scigent/share/contract.py`` on purpose: it is a *rendering*
    shape — where a section hangs and what it is called.

    IT IS ASSEMBLED BY THE EXPORT, NOT BY THE BOUNDARY, and this docstring used to claim the
    opposite ("it holds no bytes that did not already come out of ``build_share_snapshot``"). It
    does not, it never did, and the one field where that mattered is :attr:`persona` — see below.
    What each field's provenance actually is, stated per field rather than as one sentence about
    all of them, because they differ:

    Attributes:
        label: The pseudonym (``specialist-1``, ``specialist-1.1``). Never a real session id —
            the identity pass upstream owns that substitution. Not free text either, but not
            payload-derived: it is minted by ``identity_map.assign_labels`` from tree position
            plus a normalised, bounded persona stem, and it is the vocabulary the ledger section uses
            for the same session, so it cannot be re-decided here without the two disagreeing.
        blocks: The delegate's redacted transcript, same shape as ``SharePayload.blocks``. Came
            out of ``build_share_snapshot``.
        persona: The delegate's persona, and the ONLY field here whose type is doing work.
            ``SharePersona`` is minted exclusively by ``scigent/share/snapshot.py::safe_persona``; a
            plain ``str`` is what the route used to pass (``sessions.active_agent_id``, raw) and is
            now refused outright by :func:`_member_name` rather than escaped and shipped.
            ``None``, or a refusal, renders a section with no persona line — which is already what
            a delegate with no recorded persona produces, so the failure mode is a document that
            says less rather than one that says something untrue.
        title: The delegate's session title, out of its own ``SharePayload``.
        children: That delegate's own delegates. Nesting is unbounded and mirrors the tree.
        spawn_block: Index into the PARENT's block tuple — the ``tool_name`` block whose call
            spawned this session. The MARKER (:func:`_delegate_marker`) is emitted immediately
            after the card built from that block, which is what "spawned by that turn" means in
            markup now that the transcript itself is a member section of its own.
            ``None`` (or an index no item claims) falls back to a marker at the end of the
            parent's transcript rather than dropping the child: a delegate that silently vanished
            from an export would be the same class of lie as a truncated one.
    """

    label: str
    blocks: tuple[ShareBlock, ...] = ()
    children: tuple[ChildSession, ...] = ()
    title: str = ""
    #: Typed, not annotated ``str``: see the class docstring. A dataclass does not validate, so
    #: the refusal lives at the render seam where it can be tested.
    persona: SharePersona | None = None
    spawn_block: int | None = None


@dataclass(frozen=True)
class _Item:
    """One rendered unit of a turn, and the block indices it consumed.

    The indices are what child sections anchor to, so a card built from two blocks (a
    ``tool_name`` and its ``tool_result``) claims both.
    """

    role: str
    kind: str
    text: str = ""
    name: str = ""
    args: str | None = None
    output: str | None = None
    indices: tuple[int, ...] = field(default_factory=tuple)


class ShareTooLargeError(ValueError):
    """The rendered document exceeds :data:`SHARE_HTML_MAX_BYTES`.

    Raised instead of truncating: a silently-truncated share is a lie about what was shared
    (§7.5 of the design). The caller turns this into a 413 with the real numbers, so the
    sharer learns the document is too big rather than receiving a plausible-looking half.

    WHAT TOOL ARGUMENTS DID TO THIS, measured rather than guessed, because they are the one thing
    recently added that a transcript can have a great many of. ``snapshot.py`` bounds each call's
    serialised arguments at ``TOOL_ARGS_MAX_CHARS`` (4 KiB), and a card at that ceiling renders to
    roughly 4.9 KB — so the 8 MiB cap is reached at about 1,700 MAXIMUM-SIZE calls in one document.
    A real transcript is nowhere near that: ordinary arguments are tens of bytes (a path, a query),
    and a session with 1,700 calls each writing a 4 KiB file is a session whose transcript was
    always going to be the problem. The per-call bound is what keeps this a document-level question
    at all — without it a single ``sys_os_write`` of a large file could trip the cap on its own,
    turning "one enormous call" into "no export".
    """


def render_share_html(
    payload: SharePayload,
    *,
    children: Sequence[ChildSession] = (),
    ledger: RedactedLedger | None = None,
    message_ids: Sequence[int | None] = (),
) -> str:
    """Return the complete, self-contained HTML document for ``payload``.

    Args:
        payload: An already-redacted snapshot. Its text fields are escaped here.
        children: The host's delegate sessions, already redacted and pseudonymised, each
            anchored to the host block that spawned it. Defaults to none, so a caller that
            has no tree renders exactly what it did before.
        ledger: The ROOT session's ledger, already through
            ``scigent.share.snapshot.redact_ledger_snapshot``. ``None`` renders a "no ledger" line
            rather than omitting the section, because "this export carries no ledger" is a fact.
        message_ids: ``session_messages.message_id`` of each host ``ShareSource.messages`` entry,
            by index (``ShareBlock.source_index`` is that index). Used ONLY to drop an
            ``id="m<message_id>"`` anchor at the first rendered block of each host message, so a
            ledger node can link to its message. Empty means no anchors and no ledger links.

    Returns:
        A full ``<!doctype html>`` document carrying :data:`SHARE_CSP` inline.

    Raises:
        ShareTooLargeError: When the UTF-8 encoding of the document exceeds
            :data:`SHARE_HTML_MAX_BYTES`. Never truncates.
    """
    title = payload.title.strip() or "Shared from SCIGENT"
    rows, anchors = _member_rows(payload, children)
    rendered = _rendered_message_ids(payload.blocks, message_ids)
    main = _thread_section(payload.blocks, children, anchors, anchor=rows[0].anchor, message_ids=message_ids)
    # Every delegate's transcript is a SIBLING of the host's, never nested inside it: an
    # ancestor that is `display: none` takes its descendants with it, so a tree of sections
    # cannot show one member at a time no matter what the CSS says. The nesting that is worth
    # keeping — which call spawned whom — is kept by the marker at the spawn point and by the
    # rail's indent, both of which say it without making one member's transcript live inside
    # another's.
    main += _member_sections(children, anchors, parent_blocks=payload.blocks, parent_name=rows[0].title)
    doc = (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n'
        '<meta charset="utf-8">\n'
        # quote=False on purpose: CSP source expressions are single-quoted ('none',
        # 'unsafe-inline'), and escaping those to &#x27; renders a policy that only parses
        # correctly by accident of entity decoding. The constant is ours and contains no
        # double quote, so the attribute cannot be closed early.
        f'<meta http-equiv="Content-Security-Policy" content="{escape(SHARE_CSP, quote=False)}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="referrer" content="no-referrer">\n'
        f"<title>{escape(title)}</title>\n"
        f"<style>{_CSS}{_rail_css(rows)}</style>\n"
        "</head>\n<body>\n"
        f"{_topbar(payload, title)}"
        f"{_ledger_section(ledger, rendered)}"
        '<div class="shell">\n'
        f"{_member_tree(rows)}"
        f'<main class="main">\n<div class="doc">\n{main}</div>\n</main>\n'
        "</div>\n"
        f"{_footer(payload)}"
        "</body>\n</html>\n"
    )
    size = len(doc.encode("utf-8"))
    if size > SHARE_HTML_MAX_BYTES:
        raise ShareTooLargeError(
            f"rendered share document is {size} bytes, over the {SHARE_HTML_MAX_BYTES}-byte cap; "
            "refusing rather than truncating"
        )
    return doc


def _rendered_message_ids(blocks: Sequence[ShareBlock], message_ids: Sequence[int | None]) -> frozenset[int]:
    """The host message ids that have at least one rendered block — the anchors that will exist.

    Every block is rendered (``_items`` consumes the whole stream), so "has a block" is "has an
    anchor". A message redaction emptied has no block and therefore no anchor, and a ledger node
    anchored to it renders without a link rather than with a dead one.
    """
    out: set[int] = set()
    for block in blocks:
        index = block.source_index
        if index is not None and 0 <= index < len(message_ids) and message_ids[index] is not None:
            out.add(int(message_ids[index]))  # type: ignore[arg-type]
    return frozenset(out)


def _topbar(payload: SharePayload, title: str) -> str:
    """The viewer's header bar: title, ``Read-only snapshot`` badge, byline.

    THREE PARTS, IN THE VIEWER'S ORDER, because a recipient who has seen the link should
    recognise the file on sight. The title is ``text-sm font-medium`` — the display heading this
    document used to open with belongs to a report, not to a session, and it was the single
    loudest thing making the export read as a different artefact from the link.

    The badge is rendered verbatim and a SECOND one saying "Redacted" is deliberately not added,
    even though it would be true and is arguably the more important fact about this file. The
    accounting a reader needs is not a word — it is the counters, and those are in
    :func:`_footer`, which has no counterpart in the viewer precisely because the viewer is the
    unredacted surface. One place, with numbers, beats two places where one is a mood.

    The byline opens exactly as the viewer's does (``Shared by … · as of …``) and then carries two
    facts the viewer has no need of. The viewer states the session in its own chrome — the tree
    highlights the member you are on, and the title bar appends ``· viewing <label>`` — whereas a
    file has no chrome and outlives its context, so the handle it can be correlated with (and the
    ledger revision it froze) ride in the byline or nowhere.
    """
    bits = [f"Shared by {payload.author}"]
    if payload.created_at:
        bits.append(f"as of {payload.created_at}")
    bits.append(f"session {payload.session_id}")
    # " · " literally, the way the viewer concatenates it, rather than the ::before separator this
    # used to synthesise: one string is one string in the DOM, so a reader copying the byline gets
    # the dots too and a text extractor does not silently run the fields together.
    return (
        '<header class="topbar">\n'
        f"<h1>{escape(title)}</h1>\n"
        f'<span class="badge">{_icon("lock")}Read-only snapshot</span>\n'
        f'<p class="byline">{escape(" · ".join(bits))}</p>\n'
        "</header>\n"
    )


@dataclass(frozen=True)
class _MemberRow:
    """One line of the member tree: what it is called, one line under that, and where it lands.

    ``caption`` is not always the handle — see :func:`_member_caption`. For the root it is the
    handle (``host``); for the ordinary untitled delegate the handle has been promoted to
    ``title`` and the caption carries the persona instead. It is whatever the second line should
    say, and may be empty, in which case no second line is drawn.
    """

    title: str
    caption: str
    depth: int
    anchor: str


def _anchor(label: str, seen: dict[str, int]) -> str:
    """A fragment id for a member, derived from its handle so the link means something.

    ``session.html#m-specialist-1`` is a thing a reader can send to a colleague, which an
    ordinal (``#m-3``) would not be. The label is not trusted to be id-shaped, though —
    ``ChildSession.label`` is minted by ``identity_map.assign_labels`` on the production path but
    the type does not enforce it, and this attribute ends up in an ``href`` — so it is reduced to
    ASCII word characters and bounded. Collisions after that reduction (or two members that really
    do share a handle) get a numeric suffix rather than two elements with one id.
    """
    stem = "".join(c if (c.isascii() and c.isalnum()) or c in "._-" else "-" for c in label)
    stem = stem.strip("-")[:48].strip("-") or "session"
    seen[stem] = seen.get(stem, 0) + 1
    return f"m-{stem}" if seen[stem] == 1 else f"m-{stem}-{seen[stem]}"


def _member_rows(payload: SharePayload, children: Sequence[ChildSession]) -> tuple[list[_MemberRow], dict[int, str]]:
    """Walk the tree once, in tree order, minting one anchor per member.

    Returns the nav's rows AND the map the renderer looks its own anchor up in, because the two
    walks do not visit in the same order: the nav is depth-first over the tree, while
    :func:`_thread` emits a delegate where its spawning call sits and sweeps the unanchored ones to
    the end. Deriving the anchor twice would let the two disagree the moment a spawn block did not
    survive redaction, and a nav whose links land on the wrong section is worse than no nav.

    The map is keyed by ``id(child)`` — the objects are reachable from ``children`` for the whole
    of the render call that owns both, so no address can be recycled underneath it. A caller that
    aliased ONE ``ChildSession`` into two places in the tree would get one anchor for both, which
    is a duplicate transcript before it is a duplicate id.
    """
    seen: dict[str, int] = {}
    rows = [
        _MemberRow(
            title=payload.title.strip() or payload.session_id,
            caption=payload.session_id,
            depth=0,
            anchor=_anchor(payload.session_id, seen),
        )
    ]
    anchors: dict[int, str] = {}

    def walk(nodes: Sequence[ChildSession], depth: int) -> None:
        for child in nodes:
            anchor = _anchor(child.label, seen)
            anchors[id(child)] = anchor
            # THE LABEL IS THE DELEGATE'S NAME, not a subtitle under one. A delegate is spawned by
            # a host and nothing ever titles it, so its row read "Untitled session" over
            # "lit-search-1" — a placeholder given the emphasis, and the only identifying word
            # in the row demoted to the caption beneath it. `lit-search-1` IS what that session
            # is called here, so it is the title; the persona (`lit_search` — what kind of
            # specialist it is) takes the second line, where it adds something the label does not.
            # A delegate that DOES carry a title keeps it: the label is then still shown, in the
            # caption, so a row is never nameless in the share's own vocabulary.
            rows.append(_MemberRow(child.title or child.label, _member_caption(child), depth, anchor))
            walk(child.children, depth + 1)

    walk(children, 1)
    return rows, anchors


def _member_caption(child: ChildSession) -> str:
    """The second line of a delegate's row: what KIND of specialist, or its handle.

    Never a repeat of the line above it. When the label is the title (the ordinary delegate,
    which nothing titles) the caption is the persona — ``lit_search`` under
    ``lit-search-1`` — because that is the one thing the label does not already say. When
    the delegate does carry a title, the caption is the label, so the share's own vocabulary
    for that session is still on screen and the reader can match it to the section below.

    Same type gate as :func:`_member_name`: the persona is deployment-authored free text and
    is only trusted when it arrives as a vouched-for :class:`SharePersona`.
    """
    if child.title:
        return child.label
    if isinstance(child.persona, SharePersona) and child.persona.value:
        return child.persona.value
    return ""


def _rail_css(rows: Sequence[_MemberRow]) -> str:
    """The rail's ``current`` highlight, which can only be written once the anchors are known.

    ``MemberTree`` marks the member you are reading (``bg-accent font-medium``); with no script the
    only thing that knows which member that is, is the fragment — and no selector relates "this
    section is targeted" to "that link points at it" in the general case. So the relation is
    spelled out per member, which is a handful of rules in a document that already inlines its
    whole stylesheet. The alternative was to leave the rail unmarked, i.e. to ship a router with no
    indication of where it had taken you.

    ``[id="…"]`` rather than ``#…`` deliberately: a handle may legally contain a ``.``
    (``specialist-1.1``), which an id selector would read as a class and silently never match.

    The root's rule is the negative one — it is current whenever no delegate is, which is the same
    condition that keeps it on screen. Written as ONE selector list with one declaration, so a
    browser without ``:has()`` drops all of it and the rail is merely unmarked: the highlight is
    the one thing here that may degrade to nothing, because nothing is unreachable without it.
    """
    if len(rows) <= 1:
        return ""
    # Two conditions per member, the same two that decide whether its section is on screen: it is
    # what the fragment names, or it CONTAINS what the fragment names (a reader who came back to a
    # spawn marker inside it). The root's is the negative of both.
    selectors = [
        f'body:not(:has(.member--child:target)):not(:has(.member--child :target)) .tree-row[href="#{rows[0].anchor}"]'
    ]
    for row in rows:
        selectors.append(f'body:has([id="{row.anchor}"]:target) .tree-row[href="#{row.anchor}"]')
        selectors.append(f'body:has([id="{row.anchor}"] :target) .tree-row[href="#{row.anchor}"]')
    return ",\n".join(selectors) + " { background: var(--accent); font-weight: 500; }\n"


def _member_tree(rows: Sequence[_MemberRow]) -> str:
    """The viewer's left rail, as in-page anchors.

    ``MemberTree`` returns null at one row and so does this: a session with no delegates has no
    tree, and a rail listing one thing is chrome that explains nothing.

    IT IS A ROUTE AFTER ALL, which is the change this rail was missing. The viewer's press
    refetches a member and shows it alone; this one moves the fragment, and the CSS in
    :data:`_CSS` shows that member alone. What it used to be — a jump into a document holding every
    transcript at once — answered a reader's "show me this specialist" by scrolling them into the
    middle of a different one.
    """
    if len(rows) <= 1:
        return ""
    out = ['<nav class="tree" aria-label="Sessions in this share">\n<p class="tree-head">Sessions</p>\n']
    for row in rows:
        # `paddingLeft: 8 + depth * 12` in the viewer, in px; .5rem + depth * .75rem here.
        pad = 0.5 + row.depth * 0.75
        # No empty second line: a delegate with neither a title nor a persona has one thing to
        # say about itself, and a blank line under it is a gap the reader tries to read.
        caption = f'<span class="tree-label">{escape(row.caption)}</span>' if row.caption else ""
        out.append(
            f'<a class="tree-row" style="padding-left: {pad}rem" href="#{escape(row.anchor, quote=True)}">'
            f"<span>{escape(row.title)}</span>{caption}</a>\n"
        )
    out.append("</nav>\n")
    return "".join(out)


def _items(blocks: Sequence[ShareBlock]) -> list[_Item]:
    """Fold the flat block stream into the units the chat surface actually shows.

    Two foldings happen here, both of which the old flat rendering got wrong:

    * **A tool call and its result are ONE card.** They arrive as separate blocks — and, in the
      Anthropic content shape, in separate MESSAGES: ``tool_use`` in the assistant's turn,
      ``tool_result`` in the next *user* turn. Rendered literally that produced a user bubble
      full of tool output, which is not what the session looked like.
    * **Parallel calls pair by position.** A run of ``n`` calls followed by ``n`` results pairs
      index-for-index rather than by adjacency, so two tools fired in one turn do not swap
      their outputs. Where the counts disagree, the surplus renders on its own — a card with no
      output, or an output with no name — because guessing would misattribute it.
    """
    items: list[_Item] = []
    i = 0
    while i < len(blocks):
        block = blocks[i]
        if block.kind not in ("tool_name", "tool_result"):
            items.append(_Item(role=block.role, kind=block.kind, text=block.text, indices=(i,)))
            i += 1
            continue
        names: list[tuple[int, ShareBlock]] = []
        results: list[tuple[int, ShareBlock]] = []
        while i < len(blocks) and blocks[i].kind in ("tool_name", "tool_result"):
            (names if blocks[i].kind == "tool_name" else results).append((i, blocks[i]))
            i += 1
        for pos in range(max(len(names), len(results))):
            name = names[pos] if pos < len(names) else None
            result = results[pos] if pos < len(results) else None
            pair = [entry for entry in (name, result) if entry is not None]
            items.append(
                _Item(
                    # Deliberately blank: a tool item has no role of its own. Which turn it
                    # belongs to is decided in _thread, and reading a role off these blocks is
                    # exactly the mistake that put tool output in a user bubble.
                    role="",
                    kind="tool",
                    name=name[1].text if name else "",
                    args=name[1].tool_args if name else None,
                    output=result[1].text if result else None,
                    indices=tuple(idx for idx, _block in pair),
                )
            )
    return items


def _thread_section(
    blocks: Sequence[ShareBlock],
    children: Sequence[ChildSession],
    anchors: dict[int, str],
    *,
    anchor: str,
    message_ids: Sequence[int | None] = (),
) -> str:
    # The host's own anchor rides on the transcript section: the member tree's first row is the
    # host, and it has to land somewhere even when the reader is already looking at it.
    #
    # ``member--root`` is what the one-at-a-time CSS keys off, and the root is the LANDING view:
    # a file opened by double-clicking it has no fragment, so the rule that hides this section
    # cannot match and the host's transcript is what a reader sees first. That is the viewer's
    # behaviour too (``/s/:shareId`` opens on ``rootLabel``), and it is the safe default in the
    # weaker sense as well — every way the mechanism can fail leaves this section showing.
    ident = escape(anchor, quote=True)
    if not blocks and not children:
        return f'<p class="empty member member--root" id="{ident}">This share carries no transcript blocks.</p>\n'
    return (
        f'<section class="thread member member--root" id="{ident}">\n'
        f"{_thread(blocks, children, anchors, message_ids=message_ids)}</section>\n"
    )


def _claimed(blocks: Sequence[ShareBlock]) -> set[int]:
    """Block indices some rendered item owns — i.e. the ones a delegate can anchor to.

    Shared by :func:`_thread` (which places the marker) and :func:`_member_sections` (which words
    the link back up), because the two must agree about whether a spawn point exists: a section
    promising a return to "the spawning turn" that the parent never drew is a dead link.
    """
    return {idx for item in _items(blocks) for idx in item.indices}


def _thread(
    blocks: Sequence[ShareBlock],
    children: Sequence[ChildSession],
    anchors: dict[int, str],
    *,
    message_ids: Sequence[int | None] = (),
) -> str:
    """Render one session's turns, with a marker where each delegate was spawned.

    Role headings are emitted on CHANGE rather than per block, so a turn that mixes text, tool
    cards and (opt-in) tool results reads as one turn instead of three labelled fragments. Tool
    activity never opens a turn of its own: it belongs to the assistant turn it was part of,
    which is what keeps a ``tool_result``'s ``user`` role from painting a user bubble.

    ``message_ids`` (host only) drops an empty ``<span id="m<message_id>">`` before the first item
    that renders a block of that message — the target a ledger node links to.
    """
    emitted: set[int] = set()

    def message_anchors(item: _Item) -> str:
        spans: list[str] = []
        for idx in item.indices:
            index = blocks[idx].source_index
            if index is None or not 0 <= index < len(message_ids):
                continue
            mid = message_ids[index]
            if mid is None or mid in emitted:
                continue
            emitted.add(mid)
            spans.append(f'<span class="msg-anchor" id="m{int(mid)}"></span>')
        return "".join(spans)

    items = _items(blocks)
    anchored: dict[int, list[ChildSession]] = {}
    unanchored: list[ChildSession] = []
    claimed = _claimed(blocks)
    for child in children:
        if child.spawn_block is not None and child.spawn_block in claimed:
            anchored.setdefault(child.spawn_block, []).append(child)
        else:
            unanchored.append(child)

    out: list[str] = []
    current_role: str | None = None
    for item in items:
        # Tool activity joins the turn that made the call and never opens one of its own — and
        # when nothing is open (redaction withheld the assistant's text) it is still the
        # agent's work, not the human's.
        role = (current_role or "assistant") if item.kind == "tool" else item.role
        if role != current_role:
            if current_role is not None:
                out.append("</div>\n</article>\n")
            label = _ROLE_LABELS.get(role or "", role or "")
            out.append(
                f'<article class="msg msg--{escape(role or "")}">\n'
                f'<p class="who">{escape(label)}</p>\n<div class="bubble">\n'
            )
            current_role = role
        if message_ids:
            out.append(message_anchors(item))
        out.append(_item_html(item))
        for idx in item.indices:
            for child in anchored.get(idx, ()):
                out.append(_delegate_marker(child, anchors))
    if current_role is not None:
        out.append("</div>\n</article>\n")
    # A delegate whose spawning call did not survive redaction still happened. Mark it at the
    # end rather than dropping it: an export that quietly loses a whole child session is the
    # same lie as a truncated one, and a member whose only way in was the rail would be invisible
    # to a reader on a narrow window where the rail is not drawn.
    out.extend(_delegate_marker(child, anchors) for child in unanchored)
    return "".join(out)


def _item_html(item: _Item) -> str:
    if item.kind == "tool":
        return _tool_card(item)
    if item.kind == "thinking":
        # Reached from a persisted ``thinking`` content block, which ``ALLOWED_BLOCK_TYPES``
        # admits and ``build_share_snapshot`` redacts into a ``kind="thinking"`` ShareBlock.
        # Never ``open``. Thinking is the agent's scratch reasoning: available to a reader who
        # asks for it, never the first thing the document says.
        #
        # THE ROW IS ``ReasoningTrigger``: sparkle, label, chevron, in that order, at 14px in
        # muted text (``ai-elements/reasoning.tsx``). It used to be the word "Thinking" and
        # nothing else, which is the gap that started this — a reader who knows the product saw
        # a bare disclosure where the app shows a component.
        #
        # "Thought", not "Thought for 12.4 seconds" and not "Thinking...". Both of the others
        # would be inventions: the shimmering present tense is the component's STREAMING branch
        # and nothing in a frozen file is in flight, and the duration is a span
        # (``RedactionReport`` carries a count of thinking sections, ``ShareBlock`` carries no
        # timing at all) that this payload has never held. The component itself has a branch for
        # exactly this — no duration recorded — and its label there is the single word below.
        # Rendering that branch is not an approximation of the app; it IS the app's answer.
        return (
            '<details class="think">\n'
            f"<summary>{_icon('sparkles')}<span>Thought</span>{_CHEVRON}</summary>\n"
            f'<div class="body"><p class="prose">{escape(item.text)}</p></div>\n</details>\n'
        )
    return f'<p class="prose">{escape(item.text)}</p>\n'


def _arg(args: dict, key: str) -> str | None:
    """``asString`` from ``toolTitle.ts``: a non-empty string, or nothing."""
    value = args.get(key)
    return value if isinstance(value, str) and value else None


def _terminal_id(args: dict) -> str | None:
    terminal, session = _arg(args, "terminal"), _arg(args, "session")
    return f"{terminal}:{session}" if terminal and session else None


def _session_title(verb: str, args: dict) -> tuple[str, str] | None:
    tool, session = _arg(args, "tool"), _arg(args, "session")
    return (verb, f"'{tool} - {session}'") if tool and session else None


def _terminal_title(verb: str, args: dict) -> tuple[str, str] | None:
    handle = _terminal_id(args)
    return (verb, f"'{handle}'") if handle else None


def _with_path(verb: str, args: dict, key: str = "path") -> tuple[str, str] | None:
    path = _arg(args, key)
    return (verb, path) if path else None


def _id_title(verb: str, args: dict, key: str) -> tuple[str, str]:
    found = _arg(args, key)
    return (f"{verb}:", found) if found else (verb, "")


#: ``FORMATTERS`` from ``frontend/src/lib/toolTitle.ts``, ported entry for entry.
#:
#: A port and not a re-design: the app turns ``sys_os_shell({"command": "ls -la"})`` into ``ls -la``
#: and ``sys_session_send`` into ``Start child session: 'scout - dose'``, and an export that
#: invented its own phrasing for the same calls would be two products again. Each returns
#: ``(verb, body)`` — the verb is set in the foreground and the body stays muted, which is
#: ``ToolTriggerRow``'s own split — or ``None`` to fall through, exactly as the TS returns null.
_TOOL_TITLES: dict[str, object] = {
    "sys_os_shell": lambda a: ("", _arg(a, "command")) if _arg(a, "command") else None,
    "sys_os_read": lambda a: _with_path("Read", a),
    "sys_os_write": lambda a: _with_path("Write", a),
    "sys_os_edit": lambda a: _with_path("Edit", a),
    "sys_session_send": lambda a: (
        ("Send to session:", _arg(a, "session_id"))
        if _arg(a, "session_id")
        else _session_title("Start child session:", a)
    ),
    "sys_session_create": lambda a: _id_title("Create session", a, "agent_id"),
    "sys_session_get_history": lambda a: _id_title("Get session history", a, "conversation_id"),
    "sys_session_close": lambda a: _session_title("Close child session:", a),
    "sys_session_list": lambda _a: ("List child sessions", ""),
    "sys_session_get_info": lambda a: _id_title("Get session info", a, "session_id"),
    "sys_agent_get": lambda a: _id_title("Get agent", a, "session_id"),
    "sys_agent_download": lambda a: _id_title("Download agent", a, "session_id"),
    "sys_agent_list": lambda _a: ("List agents", ""),
    "sys_call_async": lambda a: _id_title("Dispatch async", a, "tool"),
    "sys_read_inbox": lambda _a: ("Read inbox", ""),
    "list_tasks": lambda _a: ("List tasks", ""),
    "sys_cancel_async": lambda a: _id_title("Cancel async", a, "handle_id"),
    "sys_cancel_task": lambda a: _id_title("Cancel task", a, "task_id"),
    "sys_timer_set": lambda a: (
        ("Set timer:", f"{a['seconds']}s{' (repeat)' if a.get('repeat') is True else ''}")
        # `isinstance(x, bool)` guard: in Python `True` IS an int, so a `seconds: true` would
        # otherwise render "Set timer: Trues". The TS `typeof v === "number"` excludes booleans.
        if isinstance(a.get("seconds"), (int, float)) and not isinstance(a.get("seconds"), bool)
        else None
    ),
    "sys_timer_cancel": lambda a: _id_title("Cancel timer", a, "timer_id"),
    "sys_terminal_launch": lambda a: _terminal_title("Launch terminal", a),
    "sys_terminal_read": lambda a: _terminal_title("Read terminal", a),
    "sys_terminal_close": lambda a: _terminal_title("Close terminal", a),
    "sys_terminal_list": lambda _a: ("List terminals", ""),
    "sys_terminal_send": lambda a: (
        None
        if _terminal_id(a) is None
        else (
            (f"Send to '{_terminal_id(a)}':", _arg(a, "text") or _arg(a, "keys"))
            if (_arg(a, "text") or _arg(a, "keys"))
            else ("Send to", f"'{_terminal_id(a)}'")
        )
    ),
    "web_search": lambda a: ("Web search:", f'"{_arg(a, "query")}"') if _arg(a, "query") else None,
    "web_fetch": lambda a: (
        ("Web fetch:", f'"{_arg(a, "query")}"')
        if _arg(a, "query")
        else (("Web fetch:", _arg(a, "url")) if _arg(a, "url") else None)
    ),
}


def _tool_title(name: str, args_json: str | None) -> tuple[str, str]:
    """``formatToolTitle``: ``(verb, body)`` for a call's trigger row.

    THE FALLBACK IS THE NAME ALONE, and that is the component's own output rather than a
    simplification of it. ``formatToolTitle`` falls back to ``name(argsSummary)`` — but
    ``argsSummary`` is a field of the live execution record (``blockStream.ts`` computes it as
    events arrive) and a frozen transcript has no such field, so the TS's own
    ``argsSummary === undefined`` branch applies, and its answer there is the bare name. Nothing is
    lost by it: the full arguments are one press away in the panel below, which is where a reader
    goes to find out what the call actually did.

    The JSON is parsed back to pick the title, which is a round trip the boundary imposed: the
    payload carries arguments as a redacted STRING (see ``ShareBlock.tool_args``), so anything that
    wants their structure has to re-read it here. A truncated or unparseable value falls through to
    the name — a title guessed from half a JSON document would be worse than no title.
    """
    if not args_json:
        return "", name
    try:
        args = json.loads(args_json)
    except ValueError:
        return "", name
    if not isinstance(args, dict):
        return "", name
    formatter = _TOOL_TITLES.get(name)
    if formatter is not None:
        title = formatter(args)  # type: ignore[operator]
        # The TS keeps a title only when it says something: `title.verb !== null || title.body`.
        if title is not None and (title[0] or title[1]):
            return title[0], title[1] or ""
    return "", name


def _panel(title: str, body: str) -> str:
    """``CodeBlock`` + ``CodeBlockHeader``: a titled, bordered box rather than a loose ``<pre>``."""
    return f'<div class="panel"><div class="panel-head">{title}</div><pre class="out">{escape(body)}</pre></div>'


def _tool_card(item: _Item) -> str:
    """A tool call — ``blocks/ToolCard.tsx``: trigger row, then Parameters and Output panels.

    The row is category glyph, title, chevron at the right edge, all at ``text-xs`` in muted text
    with the verb in the foreground — ``ToolTriggerRow``'s own split, and :func:`_tool_title` is
    the port of what fills it.

    ARGUMENTS ARE HERE NOW, and their absence used to be the biggest single way this document was
    less than the link it came from: an exported step said ``sys_os_read`` where the share viewer,
    rendering the same session off live rows, says ``Read dose_response.csv`` and shows the whole
    input dict on expand. They arrive already redacted — ``snapshot.py::_redact_tool_args`` walks
    the JSON and puts every string through the same secret, identity and path passes as message
    text, so what lands here is post-boundary like everything else this module touches, and is
    escaped on the way in like everything else too.

    Which makes the flat row RARER but not gone. It is what is left when there is nothing at all to
    disclose: no arguments (a zero-argument tool, or a call whose input did not survive) and no
    output (results are opt-in per share, §1.4.4). Note what it still does not do: the app has a
    real ``no-output`` state drawn with ``CircleSlashIcon``, and borrowing it here would tell the
    reader the tool produced nothing when the truth is that the sharer did not carry it.

    The NAME keeps the mono face when it is standing in as the whole title, and loses it when a
    verb was derived: ``sys_os_read`` is an identifier and reads as a typo in the prose face, while
    ``Read dose_response.csv`` is a phrase and reads as code in the mono one. The app has only the
    second case, so this is the one place the export needs a rule the component does not.
    """
    verb, body = _tool_title(item.name, item.args)
    glyph = _icon(_tool_icon(item.name))
    if verb:
        title = f'<span class="verb">{escape(verb)}</span> <span class="tool-body">{escape(body)}</span>'
    else:
        title = f'<span class="tool-name">{escape(body or "tool")}</span>'
    if item.args is None and item.output is None:
        return f'<div class="flat">{glyph}{title}</div>\n'
    panels = ""
    if item.args is not None:
        panels += _panel("Parameters", item.args)
    if item.output is not None:
        panels += _panel("Output", item.output)
    return (
        f'<details class="tool">\n<summary>{glyph}{title}{_CHEVRON}</summary>\n'
        f'<div class="body">{panels}</div>\n</details>\n'
    )


def _member_name(child: ChildSession) -> str:
    """The three things a delegate can say about itself, in the rail's own order.

    THE PERSONA IS TYPE-GATED, and the ``isinstance`` is the fix rather than a belt-and-braces
    check. Escaping answers "can this string become markup"; it says nothing about "should this
    string be in a file that is leaving the building", and the persona is the one field here that
    is deployment-authored free text rather than payload-derived. A raw ``str`` — which is exactly
    what the route passed while three docstrings said it could not — is dropped, so the failure
    mode of an un-migrated caller is a missing pill and not a leaked one. ``escape`` still runs on
    the accepted value: ``safe_persona`` vouches for the CONTENT, this function owns the MARKUP,
    and neither is allowed to assume the other did its job.
    """
    bits = [f'<span class="child-label">{escape(child.label)}</span>']
    if isinstance(child.persona, SharePersona) and child.persona.value:
        bits.append(f"<span>{escape(child.persona.value)}</span>")
    # Only a title that says something. Nothing in the product titles a delegate, so this used
    # to print the placeholder — "lit-search-1 · lit_search · Untitled session", where the
    # third word was the absence of a fact dressed as one.
    if child.title:
        bits.append(f"<span>{escape(child.title)}</span>")
    return "".join(bits)


def _spawn_anchor(anchor: str) -> str:
    """The id of the marker for the member at ``anchor``, so the section can link back to it.

    Prefixed rather than suffixed because :func:`_anchor` owns the ``m-`` namespace and settles
    collisions inside it; nothing it can mint starts with ``spawn-``.
    """
    return f"spawn-{anchor}"


def _delegate_marker(child: ChildSession, anchors: dict[int, str]) -> str:
    """WHEN the host handed this work over, and a link to what came back.

    The transcript that used to hang here has moved to its own section (:func:`_member_section`),
    because a document cannot show one member at a time while one member's transcript lives inside
    another's. The marker stays, and it stays for the reason Parth gave for liking it: the spawning
    call is the only thing in the document that records where in the host's own work the delegation
    happened. A rail row cannot say that, and neither can a section at the bottom of the page.

    ``CornerDownRightIcon``, the glyph ``blocks/DelegateCard.tsx`` puts on a hand-off, for the same
    reason it is there: this row is not another step in the turn, it is the work the turn handed to
    somebody else.
    """
    anchor = anchors.get(id(child), "")
    return (
        f'<a class="delegate" id="{escape(_spawn_anchor(anchor), quote=True)}" '
        f'href="#{escape(anchor, quote=True)}">'
        f"{_icon('corner-down-right')}{_member_name(child)}"
        f'<span class="go">Open transcript{_icon("chevron-right")}</span></a>\n'
    )


def _member_section(child: ChildSession, anchors: dict[int, str], *, anchored: bool, parent_name: str) -> str:
    """One delegate's transcript, as its own member of the document.

    A section rather than a nested ``<details>``, and that is the whole of the fix: ``display:
    none`` on an ancestor takes every descendant with it, so members have to be siblings before CSS
    can show one of them. It carries the rail's anchor and it is what ``:target`` selects.

    THE HEADER IS THE VIEWER'S HEADER BAR, minus what a file cannot have. When you are reading a
    delegate at ``/s/:shareId`` three things tell you so — the title bar's ``· viewing scout-1``,
    the highlighted rail row, and a ``Back to the spawning turn`` button. The rail highlight is
    reproduced (:func:`_rail_css`); the other two cannot live in chrome that never changes, so they
    live on the section. The back link's two labels are the viewer's own two labels, chosen the
    same way: it says ``the spawning turn`` only when there IS one to return to, and names the
    parent otherwise — a delegate whose spawning call did not survive redaction is marked at the
    end of its parent's transcript, which is where this link goes, and calling that "the spawning
    turn" would be a small lie in a document whose whole argument is that it does not tell them.
    """
    anchor = anchors.get(id(child), "")
    inner = _thread(child.blocks, child.children, anchors) or '<p class="empty">No transcript.</p>\n'
    back = "Back to the spawning turn" if anchored else f"Back to {parent_name}"
    return (
        f'<section class="member member--child" id="{escape(anchor, quote=True)}">\n'
        f'<header class="member-head">{_icon("corner-down-right")}{_member_name(child)}'
        f'<a class="member-up" href="#{escape(_spawn_anchor(anchor), quote=True)}">'
        f"{_icon('corner-left-up')}{escape(back)}</a></header>\n"
        f'<div class="thread">\n{inner}</div>\n</section>\n'
    )


def _member_sections(
    children: Sequence[ChildSession],
    anchors: dict[int, str],
    *,
    parent_blocks: Sequence[ShareBlock],
    parent_name: str,
) -> str:
    """Every delegate in the tree, flattened to siblings in the rail's own order.

    Depth-first, so the sections come out in the order the rail lists them — a reader who scrolls
    a printed copy (where they are all shown) meets them in the order the tree implies.

    The recursion is where a member's parentage is known, which is why the back link is worded
    here: ``parent_blocks`` is what says whether this child's spawn point survived, and
    ``parent_name`` is what the reader would be going back TO.
    """
    claimed = _claimed(parent_blocks)
    out: list[str] = []
    for child in children:
        anchored = child.spawn_block is not None and child.spawn_block in claimed
        out.append(_member_section(child, anchors, anchored=anchored, parent_name=parent_name))
        out.append(
            _member_sections(
                child.children,
                anchors,
                parent_blocks=child.blocks,
                parent_name=child.title or child.label,
            )
        )
    return "".join(out)


def _display_children(
    nodes: Sequence[RedactedLedgerNode],
) -> tuple[list[RedactedLedgerNode], dict[str, list[RedactedLedgerNode]]]:
    """The FOLDED display tree: a node hangs under its fold group if it has one, else its parent.

    That one rule is the whole of the folded view (``state.session_ledger.top_level_nodes`` /
    ``fold_members`` state it as sets): a member is shown under its group, in seq order, and its
    own subtree travels with it because its children still name it as their parent. A node whose
    display parent is not in the snapshot (truncation) is shown at the top level rather than lost.

    Superseded nodes are omitted, and their display children are lifted to the superseded node's
    own place — a replaced goal does not take the work done under it out of the document.

    Sibling order is seq order with every fold group at its FIRST MEMBER's position
    (``state.session_ledger.fold_display_order``, shared with the Qt drawer), so the folded older
    work reads before the newer unfolded steps, as it does in the app.
    """
    by_id = {n.node_id: n for n in nodes}
    # A group sorts at its first member's seq (the store mints it after them), as in the app.
    ordered = fold_display_order(sorted(nodes, key=lambda n: n.seq))

    def display_parent(node: RedactedLedgerNode) -> str | None:
        seen: set[str] = set()
        parent = node.folded_into or node.parent_id
        while parent is not None and parent in by_id and parent not in seen:
            seen.add(parent)
            candidate = by_id[parent]
            if candidate.status != "superseded":
                return parent
            parent = candidate.folded_into or candidate.parent_id
        return None

    top: list[RedactedLedgerNode] = []
    kids: dict[str, list[RedactedLedgerNode]] = {}
    for node in ordered:
        if node.status == "superseded":
            continue
        parent = display_parent(node)
        if parent is None:
            top.append(node)
        else:
            kids.setdefault(parent, []).append(node)
    return top, kids


def _ledger_item(
    node: RedactedLedgerNode,
    kids: dict[str, list[RedactedLedgerNode]],
    rendered: frozenset[int],
    path: frozenset[str],
) -> str:
    """One ``<li>``: kind badge, title (linked to its message when that message is in the
    document), ``(resolved)``, and its display children as a nested ``<ol>``.

    A ``group`` is a closed ``<details>``: its summary is the group title plus how many steps it
    folds, and opening it lists the members in seq order, each with its own subtree.
    """
    if node.node_id in path:  # pragma: no cover - parents are insert-only, so no cycle exists
        return ""
    path = path | {node.node_id}
    children = kids.get(node.node_id, [])
    inner = "".join(_ledger_item(child, kids, rendered, path) for child in children)
    nested = f'<ol class="lt">\n{inner}</ol>\n' if inner else ""
    kind = f'<span class="kind">{escape(node.kind)}</span> '
    if node.kind == "group":
        folded = _subtree_count(node.node_id, kids)
        return (
            f"<li><details><summary>{kind}{escape(node.title)} "
            f'<span class="st">({folded} folded)</span></summary>\n{nested}</details></li>\n'
        )
    title = escape(node.title)
    if node.anchor_message_id is not None and node.anchor_message_id in rendered:
        title = f'<a href="#m{int(node.anchor_message_id)}">{title}</a>'
    status = ' <span class="st">(resolved)</span>' if node.status == "resolved" else ""
    path_line = ""
    if node.kind == "artifact":
        # D15: files do not travel with an export, so an artifact node is its title and its
        # workspace path as TEXT. Line 1 of a file node's detail is its relpath.
        first = node.detail.splitlines()[0].strip() if node.detail else ""
        if first and first != node.title:
            path_line = f' <span class="path">{escape(first)}</span>'
    return f"<li>{kind}{title}{status}{_verdict_mark(node.verdict)}{path_line}\n{nested}</li>\n"


#: The export's verdict mark: the word shown per state. ``pending`` (no verdict yet: an open unit
#: or a check still to run) reads as ``unknown`` with the reason, so the marks stay the three the
#: owner chose (met / unmet / unknown) and an unchecked criterion is never shown as decided.
_VERDICT_MARKS = {
    "met": ("met", "met"),
    "unmet": ("unmet", "unmet"),
    "unknown": ("unknown", "unknown"),
    "pending": ("unknown", "unknown, not checked yet"),
}
_VERDICT_TITLE = "Checked automatically against the acceptance criteria, not reviewed by a person."
_VERDICT_LEGEND = 'Marks labelled "auto-checked" come from an automatic check, not a person\'s review.'


def _verdict_mark(verdict: str | None) -> str:
    """The ``auto-checked`` mark of a criterion, unit or open contract; empty for any other node."""
    if verdict not in _VERDICT_MARKS:
        return ""
    css, words = _VERDICT_MARKS[verdict]
    return f' <span class="verdict verdict-{css}" title="{escape(_VERDICT_TITLE)}">auto-checked: {escape(words)}</span>'


def _subtree_count(node_id: str, kids: dict[str, list[RedactedLedgerNode]]) -> int:
    total = 0
    stack = list(kids.get(node_id, []))
    seen: set[str] = set()
    while stack:
        node = stack.pop()
        if node.node_id in seen:  # pragma: no cover - defensive
            continue
        seen.add(node.node_id)
        total += 1
        stack.extend(kids.get(node.node_id, []))
    return total


def _ledger_section(ledger: RedactedLedger | None, rendered: frozenset[int] = frozenset()) -> str:
    """The session's ledger: a static top-down tree, folded as the app folds it.

    ``rendered`` is the set of host message ids that have an anchor in this document; a node
    anchored anywhere else carries no link (a dead fragment is worse than none).
    """
    head = '<section class="ledger" aria-label="Session ledger">\n<div class="ledger-head"><p class="panel-title">Ledger</p>'
    if ledger is None:
        return f'{head}</div>\n<p class="empty">This export carries no ledger.</p>\n</section>\n'
    top, kids = _display_children(ledger.nodes)
    shown = sum(1 for n in ledger.nodes if n.status != "superseded")
    head += (
        f'<span class="meta">{shown} node{"" if shown == 1 else "s"} · revision {int(ledger.revision)}</span></div>\n'
    )
    if not top:
        return f'{head}<p class="empty">The ledger is empty.</p>\n</section>\n'
    note = ""
    if ledger.truncated:
        note = (
            f'<p class="meta">Showing the newest {len(ledger.nodes)} of {int(ledger.total)} nodes '
            "(and what they hang under).</p>\n"
        )
    if any(n.verdict is not None and n.status != "superseded" for n in ledger.nodes):
        note += f'<p class="meta">{escape(_VERDICT_LEGEND)}</p>\n'
    items = "".join(_ledger_item(node, kids, rendered, frozenset()) for node in top)
    return f'{head}{note}<ol class="lt">\n{items}</ol>\n</section>\n'


def _footer(payload: SharePayload) -> str:
    """The honest part: what was removed, in the document itself.

    The fact rides in the exported bytes rather than only in the publish dialog, because the
    file outlives the dialog — a recipient (or the sharer, six months later) can see that this
    is a redacted projection and roughly how much was taken out of it.

    WRITTEN FOR THE RECIPIENT, which is what makes it shorter than the dialog's. Two audiences
    read this report and they need different things. The SHARER, deciding whether to publish at
    all, reads :meth:`RedactionReport.summary` and every :attr:`notes` line in ``ShareDialog`` —
    including the zeroes, because "0 secrets masked" is the reassurance they are looking for,
    and including the per-member notes, because they are the ones who know whether a rewritten
    path mattered. The RECIPIENT has already been handed the file and cannot act on any of it;
    for them the six-counter dump and the notes list are noise around the one thing they need to
    know, which is that this is redacted and frozen. So this line names only the counters that
    ACTUALLY FIRED, and the full report stays where the person who can act on it reads it.
    """
    counted = [
        (payload.redaction.secrets_masked, "secret masked", "secrets masked"),
        (payload.redaction.identity_masked, "identity reference masked", "identity references masked"),
        (payload.redaction.paths_rewritten, "path rewritten", "paths rewritten"),
        (payload.redaction.spans_masked_in_place, "span masked in place", "spans masked in place"),
        (sum(payload.redaction.blocks_dropped.values()), "block dropped", "blocks dropped"),
        (payload.redaction.blocks_withheld, "block withheld", "blocks withheld"),
    ]
    fired = [f"{count} {singular if count == 1 else plural}" for count, singular, plural in counted if count]
    # "Nothing was removed" is a CLAIM, and it is the one this document is least entitled to
    # make: the counters describe the passes that ran, not every way a byte could be sensitive.
    # An all-zero report says the passes found nothing, which is what this says.
    removed = (
        f"Redacted before export: {escape(_join(fired))}." if fired else "Nothing was flagged by the redaction passes."
    )
    # Kept from the long form because it is the one line a reader cannot infer: thinking is the
    # model's private reasoning, and a reader who does not know it is in here may forward the
    # file believing it holds only what was said out loud. Silent at zero — "0 thinking sections
    # included" reads as a claim that reasoning existed and was held back.
    inventory = payload.redaction.inventory()
    included = f"<p>{escape(inventory)}, redacted the same way as everything else here.</p>\n" if inventory else ""
    return (
        '<footer class="foot">\n'
        f"<p>{removed}</p>\n"
        f"{included}"
        "<p>Frozen snapshot exported from SCIGENT. It is not live and will not update.</p>\n"
        "</footer>\n"
    )


def _join(parts: Sequence[str]) -> str:
    """``a``, ``a and b``, ``a, b and c`` — a list a person reads rather than a machine dump."""
    if len(parts) <= 1:
        return "".join(parts)
    return f"{', '.join(parts[:-1])} and {parts[-1]}"


__all__ = ["SHARE_CSP", "ChildSession", "ShareTooLargeError", "render_share_html"]
