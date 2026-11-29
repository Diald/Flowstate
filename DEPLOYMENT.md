# Deployment preparation (not deployed)

## Recommendation for the first invite-only beta

Use one small Linux virtual machine (a DigitalOcean Droplet is a concrete fit) running the existing Docker Compose stack. The current product is a single FastAPI process, SQLite database, in-process dispatcher, and frontend proxy. A single VM keeps the topology aligned with that design and avoids introducing a database migration, queue, or distributed worker before the product needs one. DigitalOcean describes Droplets as Linux VMs and provides a Docker one-click image with Docker Engine and Compose; its block volumes attach to one Droplet at a time. See [Droplet quickstart](https://docs.digitalocean.com/products/droplets/getting-started/quickstart/), [Docker one-click](https://docs.digitalocean.com/products/marketplace/catalog/docker/), and [volume limits](https://docs.digitalocean.com/products/volumes/details/limits/).

This is a recommendation, not a selected or provisioned target. No account, domain, VM, volume, or paid service has been created. A generic single-VM host can use the same Compose stack.

### Proposed topology

- One API container and one frontend/nginx container from `docker-compose.yml`.
- Keep the Compose frontend bound to host loopback. Put a separately managed TLS reverse proxy on the VM in front of it; expose only HTTPS to testers and restrict SSH to operator access.
- Keep exactly one API instance. SQLite plus the in-process worker is not a multi-instance queue and does not support horizontal scaling.
- Keep `/data/workflow.db` on persistent VM storage. If using a separately attached block volume, mount it on the host and adapt the Compose data mount to that path before deployment; verify SQLite locking and restart behaviour on the chosen filesystem first.
- Configure unique invite tokens, exact browser origins, HTTP destination allowlists, and explicit Gemini rate/budget settings only if live Gemini is enabled. Keep secrets in the host/deployment secret store, not in the frontend image.
- Operate a host scheduler for backups; the Compose stack does not include one.

### Backup design requested for preparation

Target policy: one verified backup per day, retain the most recent 14 daily backups off-site, encrypt client-side, and test restores periodically. This remains unconfigured pending an approved storage provider/account.

The prepared `scripts/offsite_backup.py` wrapper runs the existing verified SQLite rotation with `--keep-last 14`, requires an owner-only absolute host staging directory, and verifies the configured rclone remote is `type=crypt` backed directly by a non-local storage provider before starting. It inspects only rclone's redacted config output, then syncs only the rotated SQLite filenames to a non-root dedicated remote path. `deploy/systemd/visual-workflow-backup.timer` is a daily 02:15 local-time timer with persistent catch-up; the companion service runs the wrapper. Its environment template is `deploy/systemd/offsite-backup.env.example`. The wrapper has automated tests with mocked Docker/rclone executables; it has not been run against a real remote.

Before enabling the timer, configure the existing Compose `WORKFLOW_BACKUP_DIR` to the same absolute private host directory (mounted as `/backups`), install/configure rclone for the host service account, and create a dedicated `type=crypt` remote. Protect the crypt password and rclone config separately from the backup destination. Copy the systemd templates to `/etc/systemd/system/` and the environment example to `/etc/visual-workflow/offsite-backup.env` after updating `/opt/visual-workflow` and all host paths; set the environment file to root-only mode. Run a manual `rclone sync --dry-run` against the chosen destination before enabling the timer. Then review timer/service paths and permissions, reload systemd, and enable the timer. The wrapper itself runs `rclone sync` without `--dry-run` and therefore maintains the destination to match the local 14-file set; use a destination prefix dedicated to this product. Confirm the daily sync exit status and alert on failure. Test downloading/decrypting a remote copy and restoring it with the existing restore CLI against a disposable database before relying on it. Official references: [rclone crypt](https://rclone.org/crypt/) and [rclone sync deletion behavior](https://rclone.org/commands/rclone_sync/).

The local staging directory contains plaintext SQLite archives, so keep it owner-only and on encrypted host storage. The application itself does not encrypt SQLite or backup files. Do not treat a successful local snapshot as proof that off-site upload or restore works.

### Why not start on a free ephemeral web-service plan

The current database must survive restarts and deploys. Render documents that its free web services do not support persistent disks, while paid persistent disks are single-instance and disable zero-downtime deploys. A disk-backed service could be made to work, but it would require adapting the current two-container Compose topology and moving scheduled backups to a separate operator process. See [Render persistent disks](https://render.com/docs/disks) and [free service limitations](https://render.com/docs/free). This adds avoidable changes for the current SQLite beta.

### Release gates before any deployment

1. Select the host, region, domain, TLS termination, firewall and operator access policy.
2. Select and authorize an encrypted off-site storage provider; configure the daily job and 14-day remote retention, then prove upload, download, decrypt and restore with a disposable database.
3. Decide the data/backup retention disclosure for testers and who can access operator-managed backups.
4. Review `.env` and secret configuration, generate per-tester invite tokens, configure cost limits if Gemini is enabled, and complete the release smoke checks.
5. Obtain separate explicit authorization before any GitHub push, paid resource creation, production migration, or deployment.

No production database migration, GitHub push, infrastructure provisioning, external storage configuration, or deployment has been performed.
