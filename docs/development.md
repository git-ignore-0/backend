# Run and verify Django Core

Run commands from the Backend repository root. Use Python 3.11 to match the interpreter series used by CI and Passenger. The project metadata allows newer Python versions.

## Run locally

The Git hook and snapshot script use `.venv`. Before running setup, check any existing environment with `.venv/bin/python -V`. Never create a new environment over an old one. For a Python 3.12 migration, deactivate it, stop processes using it and preserve the original directory with `mv -T .venv .venv-py312-backup` only if the backup path is unused. To restore it, move the replacement aside and return the backup to its original path before activating it. Scripts in a virtualenv may contain absolute paths.

For a new install with no existing `.venv`, run the following commands. If you already have a clean Python 3.11 environment at `.venv`, skip the creation command.

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade -c scripts/constraints.txt pip setuptools
.venv/bin/python -m pip install --build-constraint scripts/constraints.txt -c scripts/constraints.txt -e '.[dev,mysql]'
.venv/bin/python -m pip check
.venv/bin/python scripts/check_constraints.py
test -f .env || cp .env.example .env
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createsuperuser
.venv/bin/python manage.py runserver
```

Open `http://127.0.0.1:8000` or its `/admin/` page. The [example environment file](../.env.example) uses SQLite and sends email to the console. If your existing `.env` came from Laravel, recreate it from the example. See `docs/development-deployment.md` in the workspace repository for application OAuth setup.

## Dependency updates

[pyproject.toml](../pyproject.toml) declares the packages and compatible ranges. [scripts/constraints.txt](../scripts/constraints.txt) pins the versions selected for Python 3.11 on Linux, including transitive dependencies. The extras requested at install time determine which packages are installed. The current hosting deployment commands still resolve the MySQL extra independently.

The bootstrap step installs the pinned pip and setuptools. Use both `-c` for application dependencies and `--build-constraint` for the isolated editable build. The latter requires a recent pip, so run the bootstrap step first.

After changing dependencies, regenerate the pins from the repository root in a separate tools environment. Keep pip-tools out of the application environment.

```bash
tools=$(mktemp -d)
.venv/bin/python -m venv "$tools"
"$tools/bin/python" -m pip install -c scripts/constraints.txt --upgrade pip setuptools 'pip-tools==7.7.0'
"$tools/bin/pip-compile" --extra dev --extra mysql --strip-extras \
    --build-deps-for editable --allow-unsafe --no-build-isolation \
    --no-header --no-annotate --no-emit-index-url --no-emit-trusted-host \
    --output-file scripts/constraints.txt pyproject.toml
git diff -- scripts/constraints.txt
```

The compiler reuses compatible pins. Add `--upgrade-package Django` to the compile command for a targeted Django update. Review all changed pins and repeat the clean install and checks above. Run affected tests and the dependency audit. The compiler uses the tools environment to discover editable build requirements. Keep `--allow-unsafe` so pip-tools includes pip and setuptools. When upgrading either tool, recreate the tools environment with the new pins and verify that compiling again produces the same file.

CI installs the project with both extras in a fresh environment. Pip rejects conflicting constraints, `pip check` verifies installed requirements, and `scripts/check_constraints.py` rejects missing, unused or mismatched pins. A compatible range change can leave the pins unchanged.

## Git checks

Use Python 3.11 for parity with Actions and Passenger. The connector is required by some tests even on SQLite. Ruff is pinned in [pyproject.toml](../pyproject.toml).

Check `git config --show-origin --get core.hooksPath` and existing `.git/hooks` first. In a clone with no custom hooks, install once with `git config --local core.hooksPath .githooks`. If you have custom hooks, integrate [pre-commit](../.githooks/pre-commit) into them instead.

Before an authorized commit, review and stage only the intended files. Run from the repository root.

```bash
git status --short
git diff
git hook run pre-commit
git diff --cached
git diff --check
git diff --cached --check
```

The hook runs Ruff on staged Python and verifies that the index matches the formatted result. It stops if a staged Python file has `assume-unchanged` or `skip-worktree` set. Review those flags with `git ls-files -v`. If a file needs formatting and has unstaged edits, a deletion or a rename, reconcile the changes and stage the intended hunks again. The hook checks staged whitespace for all file types. Run the affected tests separately with `.venv/bin/pytest -W error <test paths>`.

Before an authorized push, refresh the target and review the entire outgoing range. For `dev` tracking `origin/dev`, run the following commands.

```bash
git fetch origin
git status -sb
git log --oneline origin/dev..HEAD
git diff origin/dev...HEAD
bash scripts/check-commit.sh origin/dev
```

The [snapshot check](../scripts/check-commit.sh) defaults to the upstream branch. It checks whitespace across the outgoing diff and runs Ruff, migration detection and Django checks on a temporary checkout of HEAD using the installed virtual environment and SQLite. Local edits and the untracked `.env` stay outside the snapshot. Keep dependencies in sync with that commit. Rerun focused tests for the entire range from a clean checkout. A push to `dev` can deploy, so obtain separate approval to push.

## Verification

Run the checks relevant to your change. The full pytest suite runs in CI.

```bash
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/python manage.py makemigrations --check
.venv/bin/python manage.py check
bash tests/git-checks.test.sh
bash tests/deploy-test-ftps.test.sh
.venv/bin/pip-audit
```

When changing account templates or design tokens, use Node 22 to run `npm ci` and `npm run build:auth-css`. Include the generated `static/css/account-ui.css` with the change.

After editing translations, run the command below and commit both the `.po` and `.mo` files.

```bash
.venv/bin/python scripts/compile_translations.py
```

## Test deployment checks on dev

The [workflow](../.github/workflows/deploy-test.yml) starts the dependency audit alongside Ruff, Django and FTPS script checks. Django checks and each of the six pytest jobs use separate MySQL 8.0.46 services on dynamically assigned ports. Only pytest jobs grant the CI user access to create and drop `test_nfv_ci`. These credentials belong only to disposable CI services. Deployment requires all checks, the audit and every pytest shard to pass, followed by verification of the combined test results.

Local development defaults to SQLite. The workflow requires an authenticated `SELECT 1` on the CI database before running jobs that use MySQL. Both MySQL collection and execution load the [MySQL pytest plugin](../scripts/ci_mysql.py). It checks the engine, host, port, user and resolved test database name before database setup and checks the migrated test schema before test bodies run. It requires Connector/Python 9.7.0, InnoDB, utf8mb4 with utf8mb4_0900_ai_ci, READ COMMITTED, STRICT_TRANS_TABLES, autocommit and row locking with NOWAIT. Review the image digest and plugin expectations together when upgrading.

CI accepts only the three SQLite-specific skips for the schema race, shipping write contention and collation simulation. These skips happen before fixture setup. The plugin checks the phase, node ID and reason. Any other skip during collection or execution fails the job. Inspect the skip summary and JUnit report before changing the exceptions.

The [planner](../scripts/ci_pytest.py) discovers the full suite and assigns whole files to the lightest shard, longest estimated runtime first. Change `--shards 6` in the planning step to adjust the matrix size. Each runner starts pytest once. The CI commands discard inherited `PYTEST_ADDOPTS` so local filters cannot hide tests. The planner reserves enough files using the default database for every shard and fails if there are too few. When upgrading pytest-django, verify that its internal `_get_databases_for_test` helper still matches database setup. Before the matrix starts, CI collects each shard separately and checks that every discovered node ID occurs exactly once.

The planner reads `pytest-timings/timings.json` from the latest successful dev workflow. Missing or invalid weights fall back to the [seed](../.github/pytest-times-69.json) from [CI #69](https://github.com/git-ignore-0/backend/actions/runs/51228180343). The seed sums JUnit seconds per file across three jobs, subtracting initial setup of 69.56, 64.93 and 52.02 seconds respectively for migrations-a, migrations-b and business. New files use their test count times the median seconds per test across known files, or just the count when no timings exist.

The [report plugin](../scripts/ci_reports.py) checks collection again and records executed node IDs, including allowed setup skips. It sums setup, call and teardown time per file, excluding creation of the Django test database. The verify job compares each shard's `results.json` with `pytest-plan/plan.json` and rejects malformed data, missing, extra or duplicate results before deployment. Each report must list node IDs and one positive duration in seconds per assigned file, capped at 86,400 seconds. Plans and shard reports expire after seven days. Merged timings expire after 30 days.

Each pytest job logs test IDs and reports setup, call and teardown phases taking at least five seconds as they finish. If a test takes over 120 seconds including fixtures, pytest dumps thread stacks without stopping the run. Look for migration executor calls in the stack and check the last test ID if the 40-minute step timeout interrupts JUnit generation. Each job also summarizes the 30 slowest phases taking at least one second and uploads its JUnit XML for seven days when available, including on test failures.

To preview the matrix locally on SQLite without executing tests, run the following commands. The second command lists the files for shard zero. To replay recent weights, add `--history /path/to/timings.json` to the plan command.

```bash
plan=$(mktemp)
DB_ENGINE=sqlite .venv/bin/python -m scripts.ci_pytest plan --shards 6 --output "$plan"
jq -r '.[0][] | split("::")[0]' "$plan" | sort -u
```

Collection includes skipped tests. Only an isolated MySQL run can verify row locks and races. Never supply hosting credentials or a shared database for tests. Preserve real migrations, transaction boundaries and the configured password hasher. The `active_user` fixture reuses only the encoded test password per session and creates a new account, activation event, audit record and verified email per test.

## Scheduled workers

Store orders never expire, so no worker processes them.

```bash
.venv/bin/python manage.py close_stock_batches --batch-size 500 --verbosity 0
```

Run this worker once a day shortly after midnight Vietnam time. It writes off the stock left in expired, cancelled, and retired Farm stock batches as `FarmStockWriteOff` rows, so every unit that leaves a batch has a record. It is safe to rerun. Stock still in a batch on the day it closed is written off on that day; stock that a cancelled order returns after the batch closed is written off on the day a run finds it, so the closing day never goes below zero. The first run after deploying also backfills older batches. Deactivating a Farm does not close its batches, because the Farm can be reactivated; they still close when they expire or are cancelled. See the [command](../farms/management/commands/close_stock_batches.py) and [write-off service](../farms/write_offs.py).

Use the [CSA expiry command](../memberships/management/commands/expire_csa_purchase_requests.py) to preview overdue purchase requests. Run without `--dry-run` to expire eligible requests.

```bash
.venv/bin/python manage.py expire_csa_purchase_requests --dry-run
```

Run the [CSA quota command](../memberships/management/commands/expire_csa_quota.py) once a day. It moves the unused points of every membership whose term is over to `expired_units`, unless a renewal approved before the term ended continues it. Points still held by a waiting Store order or an open CSA selection stay until that order or selection ends. Without it, points expire only when something touches the membership. It is safe to rerun, and `--dry-run` rolls its changes back.

```bash
.venv/bin/python manage.py expire_csa_quota --dry-run
```

## Production deployment

Follow `docs/backend-deployment-runbook.md` in the `naturalfarmingvietnam` workspace repository.
