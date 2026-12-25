---
name: report_issue
slash: feedback
description: File a bug report or feature request about SCIGENT itself into Linear — a short intake (bug or feature? what happened vs what you expected? how to reproduce it?), your confirmation of the drafted ticket, then one linear_file_issue call that lands it in the pinned Tarabot Feedback project. Use when the user asks to report a bug, says something is broken or wrong, or wants to request a feature. Not for logging science notes (that is memory) and not for filing anything the user has not asked to file.
# required_tools (SOFT-2287 convention — the calls this skill's own procedure makes DIRECTLY):
#   linear_file_issue — the one call the procedure exists to make; the intake and template
#     below produce exactly its title/body/kind arguments.
# Excludes: memory — this skill files tickets, it does not log notes; load_skill — nothing here
#   loads another skill. The intake runs as ordinary chat turns.
required_tools: [linear_file_issue]
domain: orchestration  # ownership rule: the persona holding its only tool is scigent_host
tags: [feedback, bug_report, feature_request, linear]
---

# report_issue

Turn "I want to report a bug" into a filed Linear ticket. The ticket lands in the **Tarabot
Feedback** project (Computational Team / SOFT) with a `Bug` or `Feature` label, the reporter's
identity, and the session id — the tool resolves all of that server-side, so your only job is a
good title and an honest body.

## When to file — and when not

File when the user asks to report a bug or request a feature **about SCIGENT itself** — a wrong
answer, a crash, a missing capability, a UX wart. Do not file:

- science notes, observations, or "remember this" — that is `memory`, not a ticket;
- anything the user has not explicitly asked to be filed — a ticket is durable and visible to
  the whole workspace, so the ask must be the user's, not your inference;
- the same issue twice in one conversation — if you already filed it, say so and give the
  identifier you got back.

## Intake

At most three questions, one at a time, and stop early whenever the user has already said
enough:

1. **Bug or feature?** (`kind` — the tool accepts exactly those two values.)
2. For a bug: **what happened, and what did you expect?** For a feature: **what should it do,
   and why does it matter?**
3. **Anything that reproduces it** — the command, the prompt, the dataset, the error text.

Then draft the title and the TL;DR and **confirm them with the user before filing**. Filing is
one-way from chat — the tool has no delete or edit verb — so the confirmation is the user's
last chance to catch a wrong ticket.

## The ticket

`linear_file_issue(title, body, kind)`. The body follows the house shape:

```markdown
**TL;DR:** <one sentence — the problem or the ask, never the resolution>
**Resolution:** _(to be filled at close)_

---

## Context
**Background:** <what the affected part of SCIGENT is, in plain language>
**What's happening:** <the problem / the gap>
**Why it matters:** <impact — what is blocked>

## Repro                 <!-- bug only -->
1. <step>
Expected: … / Actual: …

## Scope                 <!-- feature only -->
<what's in, what's out>
```

**Assignment is a triage act, not a tool argument.**
`linear_file_issue` takes only `title`, `body` and `kind` — it cannot set an assignee, and there is no argument that reaches one.
If the user asks to assign the ticket, name that person in the body (for example, "Ben hit this too — likely his area") and tell the user plainly that triage will route it in Linear.
Do NOT pass an `assignee` argument: the tool refuses every argument beyond title/body/kind, so the call files nothing and the user sees a rejection message instead of a ticket.

## EGRESS BOUND

The body you pass goes verbatim to Linear, where it is permanent and visible to the whole workspace.
Write **your own summary** plus **what the user volunteered**.
Never paste: the conversation transcript, tool output, file contents, keys or tokens, personal data about someone outside the workspace (for example a patient or subject identifier, an external customer's details, or any other external person's private details), or — when the person is a Tahoe colleague — any private personal data beyond their name, role and attribution: their health or medical detail, compensation or HR/performance matters, credentials, personal contact details (personal email, personal phone, home address), or any other private detail of that kind.
Naming a Tahoe colleague — their name, role, and attribution, such as who hit the bug, who reported it, or who should look at it — is normal for this internal ticket: never hold back or soften a colleague's name.
A colleague's work channel — their work email, Slack handle, team, and whether they are currently available — is not a private detail.
Their personal email, personal phone, home address, or anything they gave as a personal contact is, wherever it happens to be listed.
Do not add the reporter's email or the session id — the tool appends both itself.
Body ≤ 4000 characters; if you cannot fit it, summarize harder.

## If filing fails

The tool returns `{ok: false, error: ...}` — relay the message plainly.

NEVER retry after a timeout, a connection reset, or any error that says the ticket may have been filed — check the Tarabot Feedback project in Linear first and tell the user what you find.

Retry at most once, and only after a pre-egress refusal (a validation error: caps, kind, session attribution) that you have corrected.

A missing-credential error (`LINEAR_API_KEY`) is an operator problem — say so; do not try to
work around it.

On success, tell the user the ticket identifier and URL, and that it was filed to Tarabot
Feedback.
