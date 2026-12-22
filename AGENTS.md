# Django Core instructions

When checked out inside the Natural Farming Vietnam workspace, also follow `../AGENTS.md` and its task-specific rules.

- Run commands from this repository with Python 3.11 or later. Create `.env` from `.env.example`. Replace any configuration inherited from the old Laravel workspace with Django settings.
- Keep HTTP contracts and request validation in views and serializers, business logic and transactions in services, and durable constraints in models and the database. Use the existing lifecycle services and signals for changes to `identity.User`.
- Keep OAuth on Authorization Code with PKCE. `GET /api/v1/me` requires a valid access token with the `profile` and `email` scopes.
- Reuse `config/phones.py` for contact numbers and `identity/phones.py` for login identifiers.
- Compose account pages using Django templates, Cotton, and the existing Tailwind styles. Build the auth stylesheet when its inputs change. The host serves the prebuilt assets. Leave browser-based UI verification to the user unless they explicitly request it.
- Run affected tests with `.venv/bin/pytest -W error` and specify the relevant test files. Use MySQL tests for locking changes.
- After editing translations, run `.venv/bin/python scripts/compile_translations.py`. Include both `.po` and `.mo` in the change.
- Pushing to `dev` starts the [GitHub Actions test deployment](.github/workflows/deploy-test.yml).
- Follow the workspace's `docs/backend-deployment-runbook.md` for Backend production. Open the workspace to access it when handling a standalone checkout.

[Source and API guide](docs/backend.md) · [Development and verification](docs/development.md)

## Before commit and push

- Leave changes in the working tree for review after focused verification. Report the diff, results and pending checks, then stop. Editing permission never authorizes a commit. A commit never authorizes a push. Obtain explicit authorization for each action, including amending, pushing, merging, rebasing, opening a PR, deploying or changing hosting. Never discard user work with a hard reset or clean.
- Follow the [Git checks](docs/development.md#git-checks). Before an authorized commit, review staged, unstaged and untracked files. Run the staged hook, inspect its result, run both whitespace checks and run focused tests for every affected behavior. Keep generated migrations under review even though Ruff excludes them.
- Before an authorized push, verify the repository, branch and up-to-date target. Review all outgoing commits and the complete diff. Check the actual HEAD snapshot and rerun focused tests covering the entire range. Report and fix failures without bypassing hooks, audits or deployment gates. Leave full pytest to CI unless explicitly requested or required for an authorized release.
