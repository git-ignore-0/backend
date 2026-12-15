# Django Core instructions

When checked out inside the Natural Farming Vietnam workspace, also follow `../AGENTS.md` and its task-specific rules.

- Run commands from this repository with Python 3.11 or later. Create `.env` from `.env.example`. Replace any configuration inherited from the old Laravel workspace with Django settings.
- Keep HTTP contracts and request validation in views and serializers, business logic and transactions in services, and durable constraints in models and the database. Use the existing lifecycle services and signals for changes to `identity.User`.
- Keep OAuth on Authorization Code with PKCE. `GET /api/v1/me` requires a valid access token with the `profile` and `email` scopes.
- Reuse `config/phones.py` for contact numbers and `identity/phones.py` for login identifiers.
- Compose account pages using Django templates, Cotton, and the existing Tailwind styles. Build the auth stylesheet when its inputs change. The host serves the prebuilt assets. Leave browser-based UI verification to the user unless they explicitly request it.
- Run affected tests with `.venv/bin/pytest` and specify the relevant test files. Use MySQL tests for locking changes.
- After editing translations, run `.venv/bin/python scripts/compile_translations.py`. Include both `.po` and `.mo` in the change.
- Pushing to `dev` starts the [GitHub Actions test deployment](.github/workflows/deploy-test.yml).
- Follow the workspace's `docs/backend-deployment-runbook.md` for Backend production. Open the workspace to access it when handling a standalone checkout.

[Source and API guide](docs/backend.md) · [Development and verification](docs/development.md)
