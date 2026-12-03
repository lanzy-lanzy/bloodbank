# Deployment

Development defaults to local MySQL/MariaDB and also supports SQLite. Production targets
PostgreSQL behind Gunicorn/Uvicorn + a reverse proxy (HTTPS).

## Keeping records across Railway redeploys

In the Django service's **Variables** tab, set `DATABASE_URL` to
`${{Postgres.DATABASE_URL}}`, substituting the name of your existing PostgreSQL
service for `Postgres`. For an external PostgreSQL provider, use its full
connection URI. Keep the same database and its persistent storage across releases.
Railway deployments and deployments with `DEBUG=False` require a PostgreSQL URI.

If existing records are in another database or in the running container's
SQLite file, back them up **before redeploying**. Transfer them to the target
database and verify record counts before switching traffic. Django's deploy
migrations apply the schema to the selected database. Moving existing records
between databases is a separate operation.

## Seenode deployment

1. **Web Service commands & port:**
   - **Port:** `8000`
   - **Build Command:**
     ```bash
     pip install -r requirements.txt && python manage.py collectstatic --noinput
     ```
   - **Start Command:**
     ```bash
     python manage.py migrate --noinput && python manage.py seed_deploy && python manage.py seed_deploy_users && gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 3
     ```
2. **Persistent storage:**
   - **Database:** Attach your Seenode Managed PostgreSQL via `DATABASE_URL`.
   - **Uploaded files:** Attach a Persistent Storage Volume to the web service
     (for example, mount path `/data`) and set `MEDIA_ROOT=/data/media`.
3. **Semaphore SMS & initial accounts:**
   - Set `SMS_PROVIDER=semaphore`, `SMS_API_KEY`, `SMS_SENDER_NAME`, and
     `SMS_API_URL=https://api.semaphore.co/api/v4/messages`.
   - Set `DEPLOY_ADMIN_USERNAME`, `DEPLOY_ADMIN_PASSWORD`,
     `DEPLOY_STAFF_USERNAME`, and `DEPLOY_STAFF_PASSWORD` so `seed_deploy` /
     `seed_deploy_users` creates the initial `ADMIN` and `STAFF` accounts
     idempotently on first boot.

## Checklist

1. **Separate database.** Create a PostgreSQL role/database; never reuse the
   dev `db.sqlite3`.

   ```sql
   CREATE ROLE bloodbank LOGIN PASSWORD '...';   -- use a secrets manager value
   CREATE DATABASE bloodbank OWNER bloodbank;
   ```

2. **Environment** (all secrets via env / `.env`, never committed):

   ```
   DEBUG=False
   SECRET_KEY=<long random string>            # e.g. django-admin generate-secret-key
   ALLOWED_HOSTS=bloodbank.example.org
   CSRF_TRUSTED_ORIGINS=https://bloodbank.example.org
   DATABASE_URL=postgres://bloodbank:***@db:5432/bloodbank
   TIME_ZONE=Asia/Manila
   SESSION_TIMEOUT_SECONDS=1800
   EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
   EMAIL_HOST=... EMAIL_HOST_USER=... EMAIL_HOST_PASSWORD=... EMAIL_USE_TLS=True
   SMS_PROVIDER=semaphore                     # or "mock" for development only
   SMS_API_KEY=                               # Semaphore key — env only, never commit
   SMS_SENDER_NAME=                           # optional active sender name, blank uses account default
   ```

   (`MEDIA_ROOT` defaults to `<project>/media` and can be overridden via the
   `MEDIA_ROOT` environment variable to point at a mounted persistent volume.)

3. **Static files.** WhiteNoise is wired in; run
   `python manage.py collectstatic` at deploy time.

4. **Migrations & initial accounts.** Run:

   ```
   python manage.py migrate --noinput
   python manage.py seed_deploy_users
   ```

   (`Procfile` runs both automatically in the `release` phase.)
   `seed_deploy_users` is idempotent and insert-only: it creates `admin` (ADMIN)
   and `staff` (STAFF) if they do not exist, using `DEPLOY_SEED_PASSWORD`
   (or `admin123` by default — rotate after first login). Existing accounts are
   never overwritten unless `--update-password` is passed.
   Migrations also install the appointment confirmation and request decision SMS
   templates. These messages go to the donor contact number or the requesting
   user's account phone after the decision commits. Delivery Overview records
   gateway acceptance and failures. A Semaphore acceptance may still be queued.
   **Never** run `migrate` with `--fake`/reset on the production DB; take a
   `pg_dump` before upgrading. This codebase contains no destructive
   migrations by policy.

5. **Application server** (example):

   ```
   gunicorn config.wsgi:application --bind 127.0.0.1:8000 --workers 3
   ```

   nginx/Caddy terminates TLS and proxies; serve `/media/` from the
   protected directory (or via authorized Django views, not static aliasing
   — request documents may contain patient references).

6. **Scheduled jobs** (cron example):

   ```
   0 1 * * *  python manage.py expire_blood_bags          # AVAILABLE→EXPIRED + alerts
   30 1 * * * python manage.py send_expiration_alerts     # near-expiry notifications (MOCK channels in dev)
   0 2 * * *  python manage.py cleanup_old_sessions
   15 2 * * 0 python manage.py recalculate_reward_balances  # ledger↔balance audit
   ```

7. **First production data configuration (REQUIRES CONFIGURATION — do not
   skip):**
   - Log in as `admin`; open **Settings → Blood Bank Configuration**.
   - Review/replace or confirm every seeded demo value: blood types,
     components + shelf lives, required tests, eligibility thresholds,
     reward rules/tiers, low-stock/expiring thresholds.
   - **Approve the compatibility matrix explicitly** (seeded rows are
     `approved_by = NULL` / marked NOT APPROVED). Until approved rules exist,
     allocation stays fail-safe (nothing is considered compatible).
   - Create real staff/donor/requester accounts; rotate or delete the demo
     accounts (`seed_demo` never deletes — do it deliberately in the UI).

8. **Backup/DR:** nightly `pg_dump`, offsite copies, restore drill. Audit
   log is append-only — backups are the recovery mechanism, nothing else.

## Upgrade flow

```
git pull → uv sync --extra deploy → npm ci && npm run build:css → manage.py migrate
→ manage.py collectstatic → restart gunicorn → smoke: login, dashboard,
one request→allocate→issue chain in a staging copy first
```

## Monitoring hooks

- Structured log lines (`bloodbank.*` loggers): LOGIN_SUCCESS/FAILED,
  BAG transitions, notification dispatch failures.
- `/health` style check: `manage.py check` at boot; consider adding a
  lightweight authenticated heartbeat to reports later (API_ROADMAP.md).
