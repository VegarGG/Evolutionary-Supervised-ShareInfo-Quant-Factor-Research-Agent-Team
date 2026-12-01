set shell := ["bash", "-eu", "-o", "pipefail", "-c"]

# Harness checks are offline; provider experiments have separate explicit commands.
harness-check:
    uv run --project harness --locked ruff check harness
    uv run --project harness --locked ruff format --check harness
    node --check harness/dsh-plugin/index.js
    node --check harness/dsh-plugin/client.js
    node --check harness/dsh-plugin/native-models.js
    node --check harness/dsh-plugin/evo.js
    uv run --project harness --locked python scripts/check_licenses.py

harness-test:
    PYTHONPATH=harness/src uv run --project harness --locked pytest -c harness/pyproject.toml harness/tests -q

# Stage A campaign, paired: starts the evaluator daemon, waits until it reports ready, runs the
# research generations, then stops the daemon and runs the final drain. Use this for a campaign.
# Example: just harness-evo-paired --dataset csi300_s2 --campaign-id my-run --generations 2
harness-evo-paired *args:
    PYTHONPATH=harness/src uv run --project harness --locked python harness/scripts/run_evo_with_eval_daemon.py {{args}}

# The plain name runs the paired launch too, so a campaign never starts without its evaluator.
alias harness-evo := harness-evo-paired

# Research runner alone, with no evaluator. Publications stay pending until an evaluator
# processes them (harness-evo-eval --once). For debugging the research side only.
harness-evo-research-only *args:
    PYTHONPATH=harness/src uv run --project harness --locked python -m qfh_evo.runner {{args}}

# Evaluator alone: --once, --daemon, --owner-unlock <record> or --accept-binding "<reason>".
harness-evo-eval *args:
    PYTHONPATH=harness/src uv run --project harness --locked python -m qfh_evo.evaluator {{args}}

# Offline end-to-end smoke: real DSH binary, scripted models, synthetic data, no spend.
harness-evo-smoke:
    PYTHONPATH=harness/src uv run --project harness --locked python harness/scripts/evo_offline_smoke.py

# Stage A spend controls on an explicit --ledger path: `status` is read-only, and
# `authorize-stage-a` is the owner action that records provider and sublimit authority.
harness-evo-spend *args:
    PYTHONPATH=harness/src uv run --project harness --locked python -m qfh_evo.guard {{args}}

harness-ui:
    PYTHONPATH=harness/src uv run --project harness --locked python harness/scripts/start_ui.py --install-plugin

# Interactive W0 research with its supervised evaluator; --no-evaluator uses an external one.
harness-research-ui *args:
    PYTHONPATH=harness/src uv run --project harness --locked python -m qfh_evo.ui {{args}}

harness-data-plan *args:
    PYTHONPATH=harness/src uv run --project harness --locked python harness/scripts/data_pilot.py {{args}}

check:
    uv run --locked ruff check .
    uv run --locked ruff format --check .
    uv run --locked mypy
    uv run --locked lint-imports
    uv run --locked python scripts/generate_schemas.py
    uv run --locked python scripts/build_public_cards.py
    git diff --exit-code -- schemas configs/public_cards.json
    uv run --locked python scripts/check_licenses.py

test:
    uv run --locked pytest

test-db:
    uv run --locked python scripts/test_database.py

build:
    uv run --locked python scripts/generate_schemas.py
    uv run --locked python scripts/build_public_cards.py
    docker compose --env-file .env -f infra/docker-compose.yml build

up:
    docker compose --env-file .env -f infra/docker-compose.yml up -d

down:
    docker compose --env-file .env -f infra/docker-compose.yml down

init-secrets:
    uv run --locked python scripts/ops.py init-secrets

setup:
    uv run --locked qfr setup

doctor:
    uv run --locked python scripts/doctor.py

data-build *args:
    docker compose --env-file .env -f infra/docker-compose.yml run --rm data-ingest qfr data build {{args}}

logs *args:
    docker compose --env-file .env -f infra/docker-compose.yml exec -T qfr-mcp qfr logs {{args}}

mcp-config:
    uv run --locked python scripts/ops.py mcp-config

backup:
    uv run --locked python scripts/ops.py deferred backup Phase7

bench:
    uv run --locked python scripts/ops.py deferred bench Phase5
