# SCIGENT base image (extends the Databricks base with SCIGENT-specific deps).
# The environment SCIGENT runs in when hosted on Databricks compute (CLI and notebooks).
# There is no web app image: the browser UI was removed; the Qt desktop app is the only UI.
FROM 310073513818.dkr.ecr.us-west-2.amazonaws.com/databricks/base:stable

# Cairo/gdk-pixbuf system libs +
# Postgres 17 server software (matches the prod RDS major version). One RUN to keep layers down.
RUN apt-get update && \
    # cairo/gdk-pixbuf + postgresql-common (ships the PGDG apt-repo helper script)
    apt-get install -y --no-install-recommends \
        libcairo2 \
        libgdk-pixbuf-2.0-0 \
        postgresql-common && \
    # add the PGDG apt repo (the script re-runs apt-get update itself) so postgresql-17 is available
    /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y && \
    # SERVER SOFTWARE only — the local-dev cluster is bootstrapped at runtime by `scigent init`.
    # postgresql-17-pgvector: the initial schema migration issues `CREATE EXTENSION vector`
    # (SOFT-1843, semantic recall); without the pgvector extension package, that step fails
    # with "extension vector is not available". Matches the pgvector/pgvector:pg17 image the
    # local-dev flow uses (docker-compose.local.yml) and CI's postgres service.
    apt-get install -y --no-install-recommends postgresql-17 postgresql-17-pgvector && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# Install Python deps into /databricks/python3 from pyproject.toml + uv.lock — the
# SAME source of truth local `uv sync` uses. Fixes SOFT-1829
# (deps silently missing) and SOFT-2367 (pyarrow silently missing)
# by construction: any dep declared in a pyproject extra ships here.
#
# To bump a dep: edit pyproject.toml at the repo root, run `uv lock`, commit both.
# Rebuild this image; no requirements file to keep in sync.
#
# --all-extras pulls every optional group (tools, document, dev,
# observability, otel). docling-ibm-models is git-sourced (a fork), so the build
# uses a GitHub PAT via the standard buildx secret mount.
#
# --no-hashes: uv export emits per-line hashes by default, which puts pip into
# hash-checking mode. That mode rejects VCS sources with "Can't verify hashes for
# these requirements because we don't have a way to hash version control repositories",
# and docling-ibm-models is git-sourced. The prior requirements.lock also shipped without
# hashes, so this is not a verification regression — uv.lock's frozen resolution
# (pinned versions + pinned commit SHA for git deps) is the reproducibility guarantee.
COPY pyproject.toml uv.lock ./
COPY scigent/ ./scigent/
RUN --mount=type=secret,id=github-token,dst=/run/secrets/git_token \
    GIT_ACCESS_TOKEN=$(cat /run/secrets/git_token) && \
    git config --global --add url."https://${GIT_ACCESS_TOKEN}@github.com/".insteadOf "ssh://git@github.com/" && \
    git config --global --add url."https://${GIT_ACCESS_TOKEN}@github.com/".insteadOf "https://github.com/" && \
    uv export --frozen --no-emit-project --all-extras --no-hashes \
        --format requirements-txt -o /tmp/requirements.txt && \
    # --extra-index-url: uv.lock pins torch/torchvision to the PyTorch CPU index
    # (via [tool.uv.sources] on Linux — see pyproject.toml), which uses +cpu local
    # version identifiers not served by PyPI. uv export writes pinned versions only
    # (no index directives), so pip must be told about the extra index or
    # `torch==X.Y.Z+cpu` fails to resolve.
    RPY2_CFFI_MODE=ABI /databricks/python3/bin/python -m pip install --no-cache-dir \
        --extra-index-url https://download.pytorch.org/whl/cpu \
        -r /tmp/requirements.txt && \
    # Also install the scigent package itself into /databricks/python3 so `import scigent`
    # works from the system Python (Databricks notebooks, ad-hoc scripts, anything
    # not going through /root/SCIGENT_v2/.venv). --no-deps because dependencies were
    # already resolved and installed from uv.lock above; letting pip re-resolve
    # against pyproject's version floors would risk downgrading a locked pin.
    # NOTE: this bakes scigent at the image's build-commit. A checkout with its own
    # .venv (`uv run scigent` from that directory) uses the venv's scigent
    # (branch-current), NOT this baked-in copy. The two can drift — the baked-in copy
    # is what Databricks notebooks and other non-venv paths see.
    /databricks/python3/bin/python -m pip install --no-cache-dir --no-deps . && \
    rm -f /tmp/requirements.txt /root/.gitconfig pyproject.toml uv.lock && \
    rm -rf scigent/ && \
    unset GIT_ACCESS_TOKEN
