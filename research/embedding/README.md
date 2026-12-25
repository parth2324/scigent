# Embedding-space research (knowledge engine)

The experiments behind the knowledge engine's word embedding space. The full write-up, with every number and decision, is in [`docs/knowledge_engine/EMBEDDING_SPACE.md`](../../docs/knowledge_engine/EMBEDDING_SPACE.md).

| Folder | Contents |
|---|---|
| `data/` | Raw inputs: similarity graph with the signed antonym channel (`graph.npz`), vocabulary (`words.jsonl`), translate verb triplets (`constraints.jsonl`), aliases, splits, verb classes and priorities. |
| `v4/` | v4 methodology and the v4.3 report (reference numbers). |
| `v5/` | `run_v5.py` (data loading, top-K score, cone measure: also used by v6), `DESIGN.md`, and its results (`out/`, `out_mini/`). |
| `v6/` | `run_v6.py` (stage A sweep) and `run_v6_full.py` (noun space + verbs), with results `out_a/`, `out_smoke/`, `out_mini4/`. |

Run from the repo root with numpy and scipy installed:

```
python -I research/embedding/v6/run_v6_full.py --final       # weak force, 4 verbs at a time, all data + 70/30 split
python -I research/embedding/v6/run_v6_full.py --mini4       # the four-scenario mini experiment
python -I research/embedding/v6/run_v6.py                    # stage A sweep (inits x densities x seeds)
```

Each writes its own `out_*` folder next to the script, with a `run.log` and a `REPORT.md`.
