# Private beta operations runbook

This runbook covers a single backend process using one local SQLite database. It is intended for a local or tightly controlled invite-only beta. Do not run multiple API instances against the same database: SQLite plus the in-process dispatcher is not a multi-instance queue, and this release has no distributed coordination or encryption at rest.

## Before inviting testers

1. Choose a persistent `WORKFLOW_DB` location on a local filesystem. On startup the application sets the database file to owner-only (`0600`) permissions; ensure its containing directory is accessible only to the service account and operators. Backups are also written as owner-only files.
2. On POSIX hosts, keep the Compose `.env` file owner-only (`chmod 600 .env`) because it may contain invite tokens and backend secrets. Configure `WORKFLOW_INVITE_TOKENS` with a distinct high-entropy token per tester. Keep tokens, `GEMINI_API_KEY`, and `HTTP_SECRET_VALUES` in the backend environment or a deployment secret manager; never put them in frontend environment variables or workflow definitions. Set `HTTP_ALLOWED_HOSTS` to exact required hostnames when HTTP nodes are enabled. For non-loopback deployments, startup requires this allowlist whenever `HTTP_SECRET_VALUES` is configured; HTTP nodes also reject secret references over plain HTTP. Do not disable these checks or send a tester secret to an untrusted host.
3. Keep `WORKFLOW_HOST=127.0.0.1` for local use. A remote beta requires a TLS reverse proxy, strict ingress controls, exact `WORKFLOW_ALLOWED_ORIGINS`, and exact `HTTP_ALLOWED_HOSTS` whenever HTTP secrets are configured. Startup rejects non-loopback binds unless invite tokens are configured; keep this guard in place and do not expose unauthenticated local mode to a network.
4. Keep `WORKFLOW_RELOAD=false`. Configure `WORKFLOW_SHUTDOWN_GRACE_SECONDS` to cover the expected 120-second run limit plus a small margin; Uvicorn's shutdown timeout is set to five seconds longer.
5. Start the backend from `backend/` using `python -m app`. Start the frontend separately using the documented Vite command. Confirm `GET /api/health` returns `{"status":"ok"}` and run the mock workflow before inviting testers. Health confirms SQLite connectivity only; it does not test Gemini or external HTTP destinations.

### Containerized single-host startup

The root `docker-compose.yml` is an alternative single-host profile. Copy `.env.example` to `.env`, restrict it to the service operator (`chmod 600 .env` on POSIX), set a distinct high-entropy invite token for every tester, set `WORKFLOW_BACKUP_DIR` to a private directory, and run `docker compose up --build -d`. The API has no published host port; nginx serves the frontend on `127.0.0.1:8080` and proxies API calls and unbuffered run-event streams. The API stores its database in the `workflow-data` named volume; the backup directory is mounted at `/backups`. For scheduled rotation, point `WORKFLOW_BACKUP_DIR` to encrypted or off-host mounted storage and have the host scheduler run `docker compose exec -T api python /app/scripts/db_backup.py rotate --directory /backups --keep-last 14`. The Compose file does not schedule backups. Put a TLS reverse proxy in front before remote use, and retain the single API instance. `docker compose down` preserves the database volume; `docker compose down -v` permanently deletes it. The included health checks cover API and frontend reachability, not provider credentials or external integrations.

For a container restore, stop the API and run the restore command as a one-shot service that reuses the named volumes:

```sh
backup_file="$(docker compose exec -T api python -c 'import glob,os; files=glob.glob("/backups/visual-workflow-*.sqlite"); print(max(files,key=os.path.getmtime))')"
docker compose stop api
docker compose run --rm --no-deps api python /app/scripts/db_backup.py restore "$backup_file" --database /data/workflow.db
docker compose up -d --wait api
```

The restore command checks the file and preserves the previous database as a safety copy in `/data`. Verify API health and a known workflow/run after it restarts.

## Backups and restore drills

The application does not schedule backups. The requested policy is one backup per day with 14 days retained off-site. `scripts/offsite_backup.py` and the systemd templates under `deploy/systemd/` are prepared for this policy but not installed or configured. The wrapper requires an owner-only absolute local staging directory and a configured `rclone crypt` remote, runs verified rotation with a 14-file cap, and syncs only the rotated SQLite files to a non-root remote path. The host scheduler, remote provider, encryption-key handling, upload monitoring and lifecycle are not configured yet. Keep the staging directory on encrypted storage and owner-only (`chmod 700`); the CLI refuses POSIX directories accessible by group/others. Restores refuse archives readable by group/others; application-created archives use mode `0600`. Rotation removes only its own timestamped local files after a new backup verifies successfully. Backups include workflow definitions, inputs, outputs, node records, logs, feedback, and other SQLite state. Application deletion does not remove old backup copies. `rclone sync` deletes remote files absent from the source; use a dedicated prefix, test that destination with `--dry-run` before enabling the unit, and periodically restore a downloaded/decrypted copy to a disposable database.

Create or choose an owner-only backup directory on encrypted off-host storage. From `backend/`, create a unique one-off file (the destination must not already exist):

```sh
python scripts/db_backup.py backup /secure/backups/visual-workflow-manual.sqlite
```

For the requested daily/14-day local rotation policy, a host scheduler can run this one-shot command; add encrypted off-site sync as a separate step and monitor both exit statuses:

```sh
python scripts/db_backup.py rotate --database /var/lib/flowstate/workflow.db --directory /var/lib/flowstate/backup-staging --keep-last 14
```

For example, a daily 02:15 crontab entry can call the command with absolute paths. The app itself does not schedule work. The destination directory must already exist and be private; rotated backup files use owner-only permissions. A failed backup does not prune existing files. Confirm the backup completed and periodically test restore; a successful local command alone does not prove the off-host copy is durable.

A local restore drill has verified the CLI restores a successful workflow/run and node history while preserving the previous target in its safety copy. Repeat this drill periodically against a disposable database path before relying on backups. Stop the backend before restoring its live database. Restore verifies SQLite integrity and the application tables, stages the database atomically, and saves the previous target as a `.pre-restore-<UTC timestamp>.sqlite` safety copy:

```sh
python scripts/db_backup.py restore /secure/backups/visual-workflow-YYYY-MM-DD.sqlite --database /path/to/workflow.db
```

After a live restore, restart the backend, check `/api/health`, sign in as the appropriate owner, and inspect workflow/run history. A restored database can contain queued work, snapshots, and leases; startup applies the documented recovery state policy. Never restore over an actively running backend.

## Restart and recovery procedure

- For planned maintenance, stop the backend normally and allow its graceful shutdown to finish. It waits up to `WORKFLOW_SHUTDOWN_GRACE_SECONDS`; work completed inside that window remains completed. If the deadline expires at a clean node boundary, the run is returned to `queued` and resumes on startup from persisted node records. A persisted in-flight node is marked `interrupted` and is not replayed.
- For a crash or forced termination, restart the backend against the same database. Recovery respects unexpired worker leases (30 seconds, renewed every 5 seconds) and scans for available work every 2 seconds. Do not start another instance against the database.
- Queued runs with a persisted job snapshot resume automatically. Running runs resume only when all persisted nodes are `succeeded` or `skipped`; their outputs are reused.
- A node persisted as `running` when its lease expires makes the run `interrupted`. This includes HTTP requests, Agent model/tool calls, and other external effects. The external operation might have succeeded before the result was saved. Inspect the external system and decide manually whether to create a new run; the application will not retry that node. The editor also asks for confirmation before launching a new run while an interrupted run is selected.
- A user cancellation at a clean node boundary becomes `cancelled`. If cancellation or the workflow timeout reaches a persisted in-flight node, it becomes `interrupted` and retains the job snapshot for manual review. The external effect may have completed even if the client was cancelled or timed out.
- `waiting` and unknown node states become `interrupted` for manual review. A legacy queued run without a snapshot and without an in-flight node becomes `failed`; if any node is persisted as `running` or `cancelled`, both run and node become `interrupted` for manual side-effect review. Other active legacy runs without snapshots become `interrupted`. A stale cancellation becomes `cancelled` only at a clean node boundary; a persisted `running` or `cancelled` node is instead marked `interrupted`, and a persisted failed node makes the run `failed`.
- Most restart tests recreate the FastAPI lifespan against a shared SQLite file. A POSIX test also kills a worker process during a mocked provider call, expires the lease in the test database, and starts a fresh process against the same database; it verifies completed-node preservation and no replay of the in-flight call. Host/storage failure is not simulated. The runner does not provide exactly-once external effects or resume inside a node.

## Incident checks

1. Check `GET /api/health` and backend process logs. Do not copy secrets or raw sensitive workflow data into incident notes.
2. Inspect the affected run and node statuses through the authenticated run API or UI. Preserve the database before manual repair.
3. For `interrupted`, review any external side effect before deciding to start a fresh run. Do not manually change node state to `succeeded` unless the exact output is known and verified.
4. If SQLite reports corruption or data loss, stop the backend, preserve a copy of the current database, and restore the latest verified backup using the restore CLI. Record the restore point and expected lost work.
5. Recheck health and verify representative workflows after recovery. Escalate repeated crashes, database errors, or unexpected duplicate external effects before inviting more testers.

## Reviewing tester feedback

Feedback is stored in the same SQLite database as workflow data and is not sent to an external service. Review it locally with the read-only operator CLI:

```sh
cd backend
python scripts/list_feedback.py --database /path/to/workflow.db --limit 50
```

For the Compose profile, run `docker compose exec -T api python /app/scripts/list_feedback.py --database /data/workflow.db --limit 50`. Filter to one invite user with `--owner USER_ID`. The output is escaped JSON to protect the terminal from submitted control characters. Treat messages as untrusted user content and do not copy sensitive information into broader reports.

## Beta limits

Each authenticated user is limited to 600 API requests per UTC minute (fixed window, persisted in SQLite, with `Retry-After` on 429) and API write bodies are capped at 1 MB. Run and provider-specific quotas also apply. There is no built-in backup scheduler or off-host transfer integration; operators may call the rotation CLI from cron/systemd. The app does not encrypt backups or the database, multi-instance coordination, durable scheduler, or exactly-once side-effect guarantee. Estimated Gemini spend can be capped with an operator-configured shared daily budget and input/output token rates. These are estimates and may differ from the provider invoice; keep rates current, monitor actual provider use, and avoid workflows where automatic repetition would cause unacceptable effects.
