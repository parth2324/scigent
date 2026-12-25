---
name: rds_split_check
slash: rds_split_check
description: Run one host-assigned RDS free-set check with one already-owned specialist tool and return only a three-way status plus the source-grained fact.
required_tools: []
domain: orchestration
tags: [rds, falsification, split_check, specialist_return]
---

# RDS split check

## Assigned check only

Run exactly the assigned tool for the host-supplied H number, split, discriminator, entity,
dataset, grain, and killing condition. The host brief supplies the one tool already owned by this
persona; this card grants no universal tool call. Do not broaden the entity set, dataset, grain,
discriminator, or assigned free-set row, and do not select another check.

## Three-way return

Return exactly these two fields and no surrounding interpretation:

```text
status: killed | survived-this-check | inconclusive
fact: <the result for the assigned discriminator, with source/version and grain>
```

- `killed`: the assigned falsifier, out-group, or surrogate contradicted the live split.
- `survived-this-check`: this check did not kill the split; it is not confirmation or promotion.
- `inconclusive`: coverage, resolution, or the result cannot decide the assigned discriminator; it does not kill.

## Hard boundaries

Do not keep a ledger, propose Hn+1, select another check, interpret the spend gate, or ask for a new
experiment. Do not broaden the assignment or turn `survived-this-check` into confirmation. If the
assigned tool is unavailable, errors, lacks coverage, or cannot resolve the discriminator, return
`inconclusive` and put that source-grained limitation in the fact.
