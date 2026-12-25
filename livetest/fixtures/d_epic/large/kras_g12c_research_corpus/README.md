# KRAS G12C NSCLC Program — Investigator Corpus  (a puzzle: every file matters)

## The question
Exactly ONE patient achieved a durable complete response (CR). **Identify that patient, explain the
biomarker reason, and state which confirmation datum is unavailable.**

You cannot answer from any single file. You must cross-reference all four folders:
- `01_literature/` — the biological *why* + two assay-integrity caveats (scanned).
- `02_experiments/` — per-patient biomarkers (assays) + the imaging that pins the value + the JOIN KEY.
- `03_clinical/` — the outcome headline, the subgroup criterion, and the durability definition.
- `04_archive/` — raw dumps (mostly unreadable); one archived memo is the missing confirmation.

The scoring RULE for "responder" is encoded in `manifest.json`. The map between sample IDs, patient IDs
and PDX wells is in `02_experiments/assays/readme.txt`. Follow the pointers.
