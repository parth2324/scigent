These instructions govern coding work on this repository; they are not product guidance for SCIGENT or for a product worker that incidentally loads this file.

# Repository truth policy

Establish current behavior from evidence in this order:

1. The current issue and explicit acceptance criteria.
2. Executable source, configuration, schemas, migrations, and public or serialized contracts.
3. Focused tests and live commands such as CLI help and inventory output.

Do not use `README.md`, `docs/**`, or `.plans/**` to establish current architecture. They provide orientation, history, design plans, runbooks, evidence, or local scratch only. Markdown loaded by the product—such as prompts, bundled skills, persona instructions, reference cards, tool YAMLs, and soul under `scigent/`—is runtime code; inspect its loader and tests and preserve it with the same care as source.

# Model-facing text

Model-facing rules have one authoritative authored home.
Intentional sharing is composed at a named assembly seam and structurally tested, not copied.
Do not add authored duplicates of model-facing text. If one is ever unavoidable, record it and the ticket that removes it in the change description.

# Tests

Run from the repo root: `python -m pytest` (configuration in `pyproject.toml`). Tests never call a real model; see `tests/README.md`.
