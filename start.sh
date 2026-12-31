#!/bin/sh
# Single-container start for hosts without separate migrate/seed jobs (e.g. Render free tier).
# Stops at the first failure so a broken migration never starts the server.
set -e

alembic upgrade head
python -m app.cli.admin seed
# Optional demo schools: set SEED_DEMO=1 and SEED_DEMO_PASSWORD on the host. Runs in the background
# so the server starts right away and never blocks startup. Once the demo schools exist it only renames
# their staff and resets the demo accounts to SEED_DEMO_PASSWORD.
if [ "${SEED_DEMO:-}" = "1" ]; then
  python -m app.cli.seed_demo || echo "Demo seed skipped or failed" &
fi
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
