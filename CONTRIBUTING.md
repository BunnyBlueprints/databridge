# Contributing to DataBridge

Thank you for contributing to DataBridge.

## Development Workflow

1. Follow the branching and commit convention in `GIT_WORKFLOW.md` (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`).
2. Keep pull requests focused, small, and backed by regression tests.
3. Never commit secrets, `.env` files, personal machine paths, database dumps, or build artifacts.

## Running Checks Before Opening a PR

### Backend (`apps/api`)

```bash
cd apps/api
uv sync --dev
uv run ruff format --check src tests
uv run ruff check src tests
uv run pytest -v
```

To include live PostgreSQL 16 and MongoDB 8 integration suites, export `DATABRIDGE_TEST_DATABASE_URL` and `DATABRIDGE_TEST_MONGO_URI`.

### Frontend (`apps/web`)

```bash
cd apps/web
npm run lint
npm run test
npx tsc --noEmit
npm run build
```

### Browser E2E

```bash
bash scripts/run_task12_e2e.sh
```

## Database Migrations

- Add forward-only `.sql` migrations sequentially under `apps/api/migrations/` (currently `0001` through `0012`).
- Never modify an already-shipped migration file; update `MigrationRunner` tests under `apps/api/tests/` when adding a new version.
- Always test concurrent migration safety and `./scripts/backup_metadata.sh` + `./scripts/restore_metadata.sh` compatibility.
