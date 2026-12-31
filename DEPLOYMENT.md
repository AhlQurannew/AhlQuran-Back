# Deployment Runbook

## Configuration

Provide `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `DATABASE_URL`, `SECRET_KEY`, `APP_ENV=production`, `INITIAL_ADMIN_USERNAME`, and `INITIAL_ADMIN_PASSWORD` through the deployment secret manager. Use unique random secrets, URL-encode the database password in `DATABASE_URL`, and set `CORS_ORIGINS` to exact frontend origins. Keep `DEBUG=false` in every shared environment. Production bootstrap passwords must be at least 12 characters; `admin123` is rejected in production.

Administrator contact emails can be saved after confirming the current password. Email changes are not verified and no email is sent in this release; the UI labels saved addresses as unverified. This address is separate from the administrator's username/login.

The `.env` file and SQL backups are intentionally excluded from Git and Docker build context. Store backups outside the source tree, encrypt them, restrict access, and define retention and restore drills.

## Release

1. Build and publish one immutable backend image for the release.
2. Back up the target database and verify the backup can be read.
3. Run the `migrate` job for that image and wait for exit status zero. Revision `010` adds the administrator contact-email and verification-status fields; its token table is retained for possible future verification support but is not used to send email in this release.
4. Start or roll out the backend only after migration success.
5. Verify `/health/ready`, authentication, and tenant-scoped read/write flows; monitor application and database errors.

Compose encodes this dependency: PostgreSQL health precedes the one-shot `migrate` service, `seed-admin` runs only after migrations, and the backend waits for the seed job to complete. The seed is idempotent and does not reset an existing administrator password. In orchestrated production environments, run migrations as a serialized release job, then run the seed job before starting application replicas.

## Migration Rules

- Treat applied migrations as immutable. Add a new revision for every later schema change.
- The initial revision `000` is a fixed schema snapshot; do not modify it after deployment.
- Test upgrades against an empty PostgreSQL database and a recent copy of existing production schema/data.
- Review data migrations for row loss, tenant reassignment, lock duration, and rollback behavior.
- Before the first release of this migration chain, audit attendance duplicates: revision `002` deletes older duplicate rows before adding its unique index. Also review orphan supervisor users and their tenant assignments: revision `003` assigns them to the first available president. Back up affected rows and confirm intended ownership before running these revisions against any database containing data.
- Do not stamp a database or restore a full SQL dump to bypass migration errors. Inspect its schema and Alembic revision first; only stamp after proving they match.
- Prefer forward corrective migrations in production. Do not automatically downgrade or delete the PostgreSQL volume as a rollback strategy.

## Administrator Provisioning

The one-shot seed job provisions the configured administrator after migrations. For manual provisioning or rotation, create an administrator interactively:

```sh
docker compose run --rm backend python -m app.cli.admin create
```

The command prompts for a username and password without placing the password in shell history. Existing legacy plaintext admin passwords are upgraded to hashes after a successful login; rotate them and confirm all admin rows use hashes as part of production cutover.

### Main administrator forgot the password

No shell is needed (works on the Render free tier):

1. On the host (Render → Environment), add `RESET_MAIN_ADMIN_PASSWORD` with the new password (12 to 72 characters). Saving restarts the service.
2. At startup the main administrator (the account no other admin created) gets that password, is reactivated, and every open session is signed out. The log shows `Main administrator recovery: password of '<user>' was reset`.
3. Sign in, then **delete `RESET_MAIN_ADMIN_PASSWORD`**. While it is set, restarts change nothing (the log says the password already matches), but the password stays readable in the host settings.

If several main administrator accounts exist, the one named by `INITIAL_ADMIN_USERNAME` is reset; otherwise nothing changes and the log lists the accounts. An invalid value is ignored with a log line and never prevents the API from starting. Locally: `docker compose exec -e RESET_MAIN_ADMIN_PASSWORD=... backend python -m app.cli.admin seed`.

## Operations

```sh
docker compose ps
docker compose logs --tail=200 migrate backend
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

The database has no host-published port in this Compose configuration. Expose it only through an explicitly secured private network when operational access is required.

## Hosting on Render (free tier, for testing)

`render.yaml` describes the API as a Render Blueprint; the database is a free Neon Postgres.

1. **Neon**: create a project and copy the **direct** connection string (not the `-pooler` one) exactly as Neon shows it. The app and Alembic both normalize `sslmode`/`ssl`, `channel_binding` and the driver prefix (`app/core/db_url.py`), so no editing is needed.
2. **Render**: New → Blueprint → select this repo. Fill in `DATABASE_URL`, `CORS_ORIGINS` (e.g. `["https://your-app.vercel.app"]`), `INITIAL_ADMIN_USERNAME` and `INITIAL_ADMIN_PASSWORD` (12+ characters). `SECRET_KEY` is generated for you.
3. Each deploy runs `alembic upgrade head`, the idempotent admin seed, then starts the server on Render's `$PORT`. Health check: `/health/ready`.
4. **Frontend (Vercel)**: set `NEXT_PUBLIC_API_BASE_URL=https://<service>.onrender.com/api/v1`, then add the Vercel URL to `CORS_ORIGINS`.

Demo data (optional): add `SEED_DEMO=1` and `SEED_DEMO_PASSWORD` (8+ characters, shared by every demo account) in Render → Environment. On the next start the API creates, in the background, three small « الزاوية البلقايدية » schools (Oran, Alger, Annaba): 1 supervisor, 3 teachers and circles, 12 students each, 3 months of activity, specialities and a few exams. Logins: `chef.oran@demo.ahlquran.dz`, `superviseur1.alger@demo.ahlquran.dz`, `enseignant1.annaba@demo.ahlquran.dz`, etc. Staff carry generic names (المدير, المشرف 1, المعلم 1 + the city). Once the schools exist, each start only renames the staff accounts and resets every demo account to `SEED_DEMO_PASSWORD`: remove `SEED_DEMO` afterwards so a password changed in the app is not reset on the next restart. To remove the demo: `python -m app.cli.seed_demo --purge`.

Free-tier limits: the service sleeps after ~15 minutes without traffic (first request takes 30–60 s; ping `/health/live` every 10 minutes to keep it awake), and local files under `UPLOAD_DIR` (profile photos, chat attachments, login slides) are lost on every restart or redeploy because there is no persistent disk.
