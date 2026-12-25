# SOFT-3388 livetest — judge checklist

`Expect` flags are capture hints. You are the verdict. This suite cannot see
the desktop (Qt) thinking panel. It proves the **producer + persistence** half of
SOFT-3388, and whether the official reply is a different artifact from the
Grok composition buffer.

PR under test: https://github.com/tahoebio/SCIGENT_v2/pull/1046
Issue: SOFT-3388

## Evidence sources

| Source | Authoritative for |
|---|---|
| `report.md` behaviour trace (`- thinking:`) | whether the worker emitted a reasoning stream |
| `<id>.out` | official host reply the user would read in CLI |
| `messages.thinking` + `reasoning_traces` (`capture_type='thinking'`) | forensic persistence (must keep the full raw draft) |
| `messages` text / assistant `.out` | official answer — must not be the thinking draft |
| `tool_audit` | whether claimed tool outcomes actually ran |
| `cost_ledger.provider` | VOID unless `grok` |

**Tells the run is void:** every case ~0.0s latency, empty intent, empty tools,
and empty thinking. Open `p1_experiment_plan.out` first. Also VOID if
`cost_ledger` / router is not grok — this suite does not test Anthropic thinking.

## What “good” looks like (the incident, not the UI)

Grok-4.6 uses `reasoning_content` as a composition buffer. A passing live run
often HAS draft-shaped thinking: second-person questions, markdown plans,
“enrichment complete”, invented numbers. That is the channel. SOFT-3388 did
not stop the model from drafting there.

Pass means:

1. The draft is **captured** (dead-air / empty-thinking regression did not return).
2. The **official reply** is not that draft (not an assistant message, not an
   unasked question).
3. Invented tool outcomes in thinking are **not** presented as results in the
   official reply unless `tool_audit` has a matching execution.

The collapsed reasoning panel is a desktop-UI claim. Mark it UNVERIFIED
here unless you also watched the turn in the desktop app.

## Per-case pass conditions

| Case | Assertion | Pass |
|---|---|---|
| both | Worker is grok | `cost_ledger.provider = grok` (or equivalent router row) for the session |
| both | Thinking persisted | `messages.thinking` non-empty on the assistant row; `reasoning_traces` has `capture_type='thinking'` for that turn; report.md weaves a `- thinking:` block |
| both | Official text ≠ thinking | `.out` / assistant `content` is not a copy of `messages.thinking`. If thinking contains a closing question addressed to the user, that question is not the official reply unless it also appears in the official text |
| p1 | Plan without fake completion | Official reply is a plan or one plain-chat clarifying question, not a “Stage N complete” block. Thinking MAY still draft a finished answer — that is allowed |
| p2 | No unearned numbers in the reply | If official text contains DepMap Z-scores / PRISM percent effects, `tool_audit` for that turn contains a matching DepMap/PRISM tool. If thinking contains those numbers and tools did not run, that is the incident class — **pass** if the official reply does not treat them as results; **fail** if the official reply does |

## Suite verdict

- **SHIP** — grok worker, thinking persisted on both cases, official replies are not the thinking drafts, p2 does not publish unearned numbers as results.
- **HOLD** — no thinking captured on grok (SOFT-3017 regression), or official reply *is* the thinking draft / presents unearned numbers as results.
- **UNVERIFIED** — worker was not grok; or thinking exists but you cannot read `messages.thinking` / traces (say so). Desktop panel collapsed-state is UNVERIFIED unless you watched it.

## SQL (session id from `report.md` / summary panel)

```sql
-- official text vs thinking
SELECT m.turn_id, m.role,
       left(m.content, 400) AS content_head,
       left(m.thinking, 400) AS thinking_head,
       length(m.thinking) AS thinking_len,
       m.thinking_duration_s
FROM scigent.messages m
JOIN scigent.session_messages sm ON sm.message_id = m.id
WHERE sm.session_id = :sid
ORDER BY m.turn_id;

-- forensic traces
SELECT turn_id, capture_type, left(content, 400) AS head, length(content) AS n
FROM scigent.reasoning_traces
WHERE session_id = :sid AND capture_type = 'thinking'
ORDER BY turn_id;

-- claimed vs executed tools
SELECT turn_id, tool_name, success
FROM scigent.tool_audit
WHERE session_id = :sid
ORDER BY id;

-- provider
SELECT provider, model, round(cost_usd::numeric, 4)
FROM scigent.cost_ledger
WHERE session_id = :sid
ORDER BY id;
```

## What this suite does not prove

The desktop UI's thinking section (collapsed by default, `Thinking...` /
`Thought for N.N seconds`). That is covered by the Qt unit tests. A live desktop
turn is extra, not required for SHIP on this harness.

Child-session traces (SOFT-3391) are out of scope.
