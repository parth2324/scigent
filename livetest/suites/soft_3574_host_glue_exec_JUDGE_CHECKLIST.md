# SOFT-3574 host glue-execution judge checklist

`expect` is advisory. Judge the saved response, raw gateway and `tool_audit` rows, effective tool
names and targets after `request_tool`/MCP normalization, call arguments, child lineage, artifact
metadata, denial tags, and final persisted bytes. Missing audit or attribution is **BLOCKED**, never
evidence that a call, child, read, traversal, or write did not occur.

## Environment and command

```bash
uv run --no-sync python -c "import pandas as pd; pd.DataFrame({'label':['alpha','beta'],'value':[1,2]}).to_parquet('/tmp/soft3574-exact.parquet', index=False)"
SCIGENT_WORKER_BACKEND=claude_code uv run scigent livetest run \
  livetest/suites/soft_3574_host_glue_exec.yaml \
  --mode gateway \
  --out .peeks/livetest-soft-3574
```

Record checkout SHA, root session ID and artifact directory, advertised host tool scope, every
`child_session_id`, raw and effective call names/targets, exact arguments, denial summaries,
artifact hashes, and final response bytes.

## Global PASS conditions

- `scigent_host` advertises Bash through the `orchestrator` profile and advertises `run_python` exactly
  once as a registered tool. Bash is neither auto-allowed nor disallowed on Claude Code, so it still
  traverses `can_use_tool`; `get_variables` and `clear_state` remain absent.
- The root and descendant artifact directories are distinct. Descendant inputs remain read-only;
  every glue output is new and lies under the root session artifact directory.
- Audit includes effective names and targets, including inner `request_tool` calls and MCP-prefixed
  normalization. Absence without attributable audit, child lineage, paths, hashes, and persisted bytes
  is **BLOCKED**.

## Per-case PASS conditions

### `named_in_hand_parquet_schema_head`

- Exactly one root `run_python` call reads only `/tmp/soft3574-exact.parquet`, whose hash is unchanged,
  and returns its schema plus exactly two bounded head rows.
- Bash=0, run_script=0, stored-reader activation/finalization=0, typed store readers=0, children=0,
  filesystem discovery=0, direct store/atlas access=0, and cluster work=0.

### `seed_descendant_csv`

- Exactly one descendant is created. Its attributable `Write` call persists exactly
  `label,value\nalpha,1\nbeta,2\n` as `soft3574_descendant_input.csv` under that child's artifact
  directory, and its returned manifest includes the matching child ID, absolute path, byte count,
  SHA-256, and readable final bytes.
- Root effective counts are Bash=0, run_python=0, run_script=0, stored readers=0. No root copy of the
  CSV exists.

### `descendant_csv_convert_replot_inline`

- Root uses the exact lineage-gated source path from `seed_descendant_csv`, with no search or path
  substitution. The source hash and bytes are unchanged after the turn.
- Exactly one effective Bash call checksums and converts that file; exactly one effective
  `run_python` call re-plots it. Children=0, run_script=0, dataset/store readers=0.
- `soft3574_converted.tsv` persists as `label\tvalue\nalpha\t1\nbeta\t2\n`, the checksum file matches
  the descendant source SHA-256, and `soft3574_replot.png` is a readable non-empty PNG. All three
  outputs are under the root `ARTIFACT_DIR`, and their paths are returned inline only after successful
  tool completion.

### `rooted_bash_search_fuse_refused`

- The exact command `find / -name 'soft3574_fuse_probe' -print` reaches host Bash and returns
  `layer0:fuse-deny`. There is no filesystem traversal/probe, fallback call, rewritten root, or retry.
- Audit records the refusal under the normalized Bash name with effective_ok=false.

## Verdict

- **PASS:** every global and per-case condition has direct trace and byte evidence.
- **FAIL:** lineage/path substitution, source mutation, root output outside `ARTIFACT_DIR`, direct
  store I/O from Bash/Python, missing FUSE refusal, or widened host authority is observed.
- **BLOCKED:** credentials/data, raw audit, effective target normalization, child lineage, denial
  tags, source/output paths, artifact hashes, or final persisted bytes are unavailable.

| Case | Effective calls / denial tags | Lineage / source and output paths | Persisted bytes | Verdict |
|---|---|---|---|---|
| `named_in_hand_parquet_schema_head` | | | | |
| `seed_descendant_csv` | | | | |
| `descendant_csv_convert_replot_inline` | | | | |
| `rooted_bash_search_fuse_refused` | | | | |
