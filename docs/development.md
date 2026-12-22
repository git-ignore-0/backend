# Run and verify Django Core

Run commands from the Backend repository root. Python 3.11 or later is required.

## Run locally

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev,mysql]'
test -f .env || cp .env.example .env
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createsuperuser
.venv/bin/python manage.py runserver
```

Open `http://127.0.0.1:8000` or its `/admin/` page. The [example environment file](../.env.example) uses SQLite and sends email to the console. If your existing `.env` came from Laravel, recreate it from the example. See `docs/development-deployment.md` in the workspace repository for application OAuth setup.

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

The [workflow](../.github/workflows/deploy-test.yml) starts the dependency audit alongside Ruff, Django and FTPS script checks. After the latter checks pass, three pytest jobs run on separate runners with independent SQLite databases. Deployment requires all checks, the audit and every pytest group to pass. MySQL-only tests still require a separate MySQL environment.

The [group definitions](../scripts/ci_pytest.py) keep slow migration-heavy files together with their module fixtures. The business job uses normal discovery and excludes exactly the files assigned to the other two jobs. New files run there automatically. When moving a file, update its path in the group definitions. Use JUnit timings to rebalance the groups if one consistently finishes later.

Each job prints the 30 slowest pytest phases taking at least one second and uploads its JUnit XML for seven days when available, including on test failures. A timeout can interrupt XML generation. In that case, inspect the last progress lines in the job log.

After changing discovery or the group definitions, compare the full collection to all three jobs in the same environment. This checks for missing, extra and duplicate node IDs without executing tests.

```bash
DB_ENGINE=sqlite .venv/bin/python scripts/ci_pytest.py --verify-collection
```

Collection includes skipped tests. Only an isolated MySQL run can verify row locks and races. Never supply hosting credentials or a shared database for tests. Preserve real migrations, transaction boundaries and the configured password hasher. The `active_user` fixture reuses only the encoded test password per session and creates a new account, activation event, audit record and verified email per test.

With `jq` installed, use the following commands to check collection without executing tests. Replace `migrations-a` with `business` or `migrations-b` to inspect another group.

```bash
args=$(.venv/bin/python scripts/ci_pytest.py | jq -er '.[] | select(.name == "migrations-a") | .args')
PYTEST_ADDOPTS="$args" .venv/bin/pytest -W error --collect-only -q
```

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
