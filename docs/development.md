# Run and verify Django Core

Run commands from the Backend repository root. Python 3.11 or later is required.

## Run locally

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
test -f .env || cp .env.example .env
.venv/bin/python manage.py migrate
.venv/bin/python manage.py createsuperuser
.venv/bin/python manage.py runserver
```

Open `http://127.0.0.1:8000` or its `/admin/` page. The [example environment file](../.env.example) uses SQLite and sends email to the console. If your existing `.env` came from Laravel, recreate it from the example. See `docs/development-deployment.md` in the workspace repository for application OAuth setup.

## Verification

```bash
.venv/bin/ruff format --check config content identity scripts tests manage.py passenger_wsgi.py
.venv/bin/ruff check .
.venv/bin/python manage.py makemigrations --check
.venv/bin/python manage.py check
.venv/bin/pytest -W error
.venv/bin/pip-audit
```

When changing account templates or design tokens, use Node 22 to run `npm ci` and `npm run build:auth-css`. Include the generated `static/css/account-ui.css` with the change.

After editing translations, run the command below and commit both the `.po` and `.mo` files.

```bash
.venv/bin/python scripts/compile_translations.py
```

## Expiry workers

```bash
.venv/bin/python manage.py expire_store_orders --batch-size 200 --verbosity 0
```

Run this worker periodically to process eligible orders that have reached `expires_at`, including new orders created in the CMS. See the [command](../commerce/management/commands/expire_store_orders.py) and [Store service](../commerce/store_orders.py).

Use the [CSA expiry command](../memberships/management/commands/expire_csa_purchase_requests.py) to preview overdue purchase requests. Run without `--dry-run` to expire eligible requests.

```bash
.venv/bin/python manage.py expire_csa_purchase_requests --dry-run
```

## Production deployment

Follow `docs/backend-deployment-runbook.md` in the `naturalfarmingvietnam` workspace repository.
