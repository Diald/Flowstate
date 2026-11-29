# Flowstate — Visual AI Workflow Studio

A local developer tool for authoring a workflow graph, running it, and inspecting node results. Providers run on the backend; the browser only stores workflow configuration, never provider credentials.

The static product site is in [`docs/`](docs/). To publish it after review, configure GitHub Pages in repository Settings to deploy from the `main` branch and `/docs` folder. Pages has not been enabled or published for this repository.

## Quick start

Requirements: Python 3.11+ and a maintained Node.js LTS release (22.12+, 24, or 26). `frontend/.nvmrc` recommends Node.js 26; the package engine declaration accepts those supported lines. The CI matrix checks Python 3.11–3.15 and Node.js 22, 24, and 26.

```sh
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m app
```

To run a real Gemini node, set `GEMINI_API_KEY` in the backend terminal before starting the API:

```sh
export GEMINI_API_KEY="your-key"
python -m app
```

Keep the key out of workflow definitions and frontend environment variables. Mock LLM workflows work without a key.

### Private beta operations

The backend listener is configured with `WORKFLOW_HOST` and `WORKFLOW_PORT`; defaults are loopback (`127.0.0.1:8000`) and reload is off unless `WORKFLOW_RELOAD=true`. For a remote frontend, set exact comma-separated browser origins in `WORKFLOW_ALLOWED_ORIGINS` and set `VITE_API_BASE_URL` in `frontend/.env.local` to the API URL reachable by users' browsers, then rebuild the frontend. Keep invite-only tokens and provider/HTTP secrets in the backend process environment or a deployment secret manager. Before allowing remote access, put the API behind a TLS reverse proxy, configure exact `HTTP_ALLOWED_HOSTS`, use unique long invite tokens per tester, and set a persistent `WORKFLOW_DB` path with restrictive filesystem permissions. Back up the database regularly to encrypted off-host storage, and periodically test restore using the documented CLI. There is no automated scheduler, encryption layer, or multi-instance coordination in this local SQLite release.

See [OPERATIONS.md](OPERATIONS.md) for the private-beta launch checklist, backup/restore drill, restart recovery procedure, and incident checks.
See [DEPLOYMENT.md](DEPLOYMENT.md) for the recommended single-VM topology and the proposed daily encrypted off-site backup design (not configured or deployed).

### Single-host container profile

The optional Compose profile builds a locked, digest-pinned API image and frontend image. It keeps the SQLite database in a named volume, requires invite tokens and a host backup directory, runs containers without Linux capabilities and with read-only root filesystems, exposes only the frontend on host loopback, and disables nginx buffering for live run events. It is for a single host behind a TLS reverse proxy when used remotely; it does not add encryption at rest, a scheduler, or multi-instance coordination.

```sh
cp .env.example .env
chmod 600 .env  # POSIX: keep invite tokens and backend secrets owner-readable only
# Edit .env and set WORKFLOW_INVITE_TOKENS to a JSON object with unique tokens.
docker compose up --build -d
```

Open `http://127.0.0.1:8080`. `WORKFLOW_BACKUP_DIR` from `.env` is mounted at `/backups`; the example `./backups` path is local-only and is not encrypted or off-host. For a beta host, set it to a private path on encrypted storage or a mounted off-host destination. For the prepared daily encrypted off-site flow, see [DEPLOYMENT.md](DEPLOYMENT.md) and `deploy/systemd/`; the wrapper uses a 14-file rotation and requires an rclone crypt remote, but neither the remote nor timer is configured by this repository. `docker compose down` stops services and preserves the database volume. `docker compose down -v` deletes that volume and all persisted workflow data.

### Invite-only access

The local server binds to `127.0.0.1` and runs in local mode when `WORKFLOW_INVITE_TOKENS` is unset. Startup refuses any non-loopback `WORKFLOW_HOST` unless invite authentication is configured, as a guard against accidentally exposing unauthenticated local mode. For a private beta, set a JSON object mapping each invited user ID to a unique random token before starting the backend:

```sh
export WORKFLOW_INVITE_TOKENS="{\"local\":\"$(openssl rand -hex 32)\"}"
python -m app
```

For multiple testers, add one stable user ID and a separately generated token for each person. Tokens stay in the backend environment; the browser keeps the entered token only in the current tab's `sessionStorage` and sends it as a bearer token. Every workflow, run, run history, and cancellation request is scoped to that user. Existing databases are migrated with owner ID `local`; configure an invite with ID `local` to retain access to those workflows. Use an empty new database if existing data should not be available to the beta account.

In another terminal:

```sh
cd frontend
npm ci
npm run dev
```

Open http://127.0.0.1:5173. The API is at http://127.0.0.1:8000 and its OpenAPI page is `/docs`. SQLite data is stored in `backend/workflow.db`; set `WORKFLOW_DB` to use another local path. On startup the application creates/tightens the database file to owner-only (`0600`) permissions. Backups also use owner-only permissions.

To verify backend setup without changing the configured database or making provider calls, run `cd backend && python scripts/smoke_test.py`. The command uses a temporary SQLite database, loads `examples/sample-workflow.json`, runs its mock graph, and removes the temporary data when it exits.

## Available nodes

- **Input:** declares named fields with labels, types, required flags, descriptions, and optional defaults. The starter declares required text field `text`. The run panel renders controls from this schema; the backend validates required values and types and applies defaults. Values are available as `{{nodes.input.value.<field>}}`; an advanced JSON editor is also available.
- **Mock LLM:** deterministic, no key required; resolves `{{nodes.<id>.<field>}}` prompt references and prefixes the text with `Mock response:`.
- **LLM:** provider-neutral runtime contract, initially with the Gemini Interactions API adapter. The local test mode permits at most one live LLM node in a run (one call from that node); the separate Agent node can make up to three calls, the `gemini-3.8-flash` model, 2,000 prompt characters, 500 system-instruction characters, and 256 output tokens. Gemini usage is capped at five attempted calls per user and ten across the workspace per UTC day. The editor asks for confirmation before starting a workflow that can make live Gemini calls. No automatic retries are made. The call budget is reserved before sending the request so timeouts count too.
- **Agent:** executes at most three Gemini turns with per-node tool allowlists: safe arithmetic calculator, bounded text transforms, and optional HTTP GET/POST restricted to exact per-node hosts. HTTP calls reuse public-IP pinning, redirect refusal, timeouts, and response caps; the agent cannot choose secret headers or access shell/filesystem tools. Each model turn reserves against the per-user and shared daily caps and records its tool trace.
- **Condition:** supports safe `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `truthy`, `falsy`, and `exists` comparisons. Optional dot-path lookup reads into connected JSON. Connect the `true` and `false` handles to the corresponding paths. Only the selected path runs; nodes on the other path are marked skipped.
- **Python ops:** predefined transformations only: uppercase, lowercase, trim, word count, length, JSON path lookup, sum, join, and split. It never accepts or executes user-supplied Python. Set an input path (such as `text`) when the connected input is a JSON object. Split Gemini text into lines before connecting it to Loop; Loop consumes a list from its connected input when its collection template is blank.
- **HTTP request:** GET, POST, PUT, PATCH, and DELETE to public HTTP/HTTPS destinations on ports 80/443. DNS results are checked and the validated IP is pinned to the socket; private, loopback, link-local, reserved, and metadata addresses are rejected. Redirects are not followed. Each request has a 1–10 second timeout and a 64 KB response cap. Set `HTTP_ALLOWED_HOSTS` to a comma-separated exact-host allowlist for beta deployments. On non-loopback binds, startup refuses configured `HTTP_SECRET_VALUES` unless this allowlist is non-empty, preventing a workflow owner from sending their configured secret to an arbitrary public host. Custom and sensitive headers must use a per-user backend secret reference such as `{{secrets.API_TOKEN}}`; secret-bearing requests require HTTPS. On non-loopback binds, configure `HTTP_ALLOWED_HOSTS` as a comma-separated exact-host allowlist whenever `HTTP_SECRET_VALUES` is set; the server refuses startup otherwise. `HTTP_SECRET_VALUES` is a JSON map keyed by invite user ID. Secret values stay server-side and are redacted from recorded headers and matching response text. URL credentials and credential-like query parameters are rejected.
- **Loop:** maps a collection through an item template. Use `{{item}}` and `{{index}}`. Server-side limit is 20 iterations; the default is 3. Each iteration’s input/output is stored in the node execution log. This loop is an explicit bounded collection map; it does not execute a cyclic subgraph.
- **Output:** resolves a configured template or passes through the connected input when the value field is blank.

Graph validation reports disconnected nodes as non-blocking warnings. Before running, the editor asks whether to continue and explains that unreachable nodes will be skipped. The executor records each such node as `skipped`; a detached HTTP or Agent node is never started as an independent root, so an incomplete graph cannot trigger its external side effect.

Arbitrary Python source remains unavailable. The HTTP Request node uses the bounded public-destination policy above; it does not follow redirects or permit non-standard ports. We do not claim to sandbox user code.

## Provider extension point

`backend/app/providers/base.py` defines the provider-neutral protocol and result contract. `backend/app/providers/registry.py` registers adapters by name; `backend/app/providers/gemini.py` implements the first adapter. Add another vendor by implementing `LLMProvider` and registering it, without changing graph traversal or the editor’s execution engine. Provider secrets stay in backend environment variables.

## Demo

Create a workflow, select the Input node to edit its field schema, then connect Input → Mock LLM → Output and run. The run panel shows a generated text field for the starter schema; enter a value such as `workflow orchestration`. Select **Run inspector** to view the node timeline and final output. To use Gemini, set the backend `GEMINI_API_KEY`, remove the Mock LLM node, add an **LLM · Gemini** node, connect Input → LLM → Output, leave the Output value blank for pass-through, then run and confirm the test call. The included sample graph is in `examples/sample-workflow.json`.

## API

- `GET /api/health`, `GET /api/session`, `GET /api/node-types`, `GET /api/usage` (authenticated per-user provider-reported token totals and per-user/shared Gemini daily call caps)
- `GET`, `POST /api/feedback` and `DELETE /api/feedback/{id}` (owner-scoped submissions, maximum 20 new messages per UTC day; delete your own submissions in the dialog)
- Workflow CRUD at `/api/workflows`; `POST /{id}/duplicate`
- `POST /api/workflows/{id}/validate`
- `POST /api/workflows/{id}/runs` (returns `202` with a queued/running run)
- `GET /api/workflows/{id}/runs?limit=20&offset=0` (newest-first run history; `limit` 1–100, `offset` 0–10,000)
- `DELETE /api/workflows/{id}/runs` (permanently delete saved run inputs, outputs, and node records; active runs must first be cancelled)
- `GET /api/runs/{id}` (read persisted state and node results)
- `GET /api/runs/{id}/events` (authenticated server-sent events for live run/node state; terminal runs close the stream; up to 5 concurrent streams per user and 100 per process)
- `POST /api/runs/{id}/cancel`

## Database backup and restore

From `backend/`, create a verified, permission-restricted one-off backup with `python scripts/db_backup.py backup /path/to/workflow-backup.sqlite`, or create a timestamped backup and prune rotated backups with `python scripts/db_backup.py rotate --directory /secure/backups/flowstate --keep-last 14`. On POSIX, backup creation rejects destination directories unless they are owner-only (`0700`), and restore rejects archives readable by group or others (backup files are written `0600`). Rotation requires an explicit retention count and only prunes files it generated. Schedule the command with the host scheduler you operate; the app does not run a scheduler. Stop the backend before restoring. Restore with `python scripts/db_backup.py restore /path/to/workflow-backup.sqlite --database workflow.db` (or set `WORKFLOW_DB` to the configured database path). Restore checks SQLite integrity and the required workflow tables, stages the new file atomically, and preserves the current database as a `.pre-restore-<UTC timestamp>.sqlite` safety copy. Store backups securely: they contain workflow definitions, run inputs, outputs, and execution history. This tool does not encrypt backups or schedule them automatically.

In the Compose profile, `WORKFLOW_BACKUP_DIR` is mounted at `/backups`. Run rotation inside the API container with `docker compose exec -T api python /app/scripts/db_backup.py rotate --directory /backups --keep-last 14`; configure the host scheduler to run it. The mounted destination must already be owner-only and encrypted/off-host when the recovery plan requires that protection.

Operators can review local feedback with `python scripts/list_feedback.py --database /path/to/workflow.db --limit 50`, or in Compose with `docker compose exec -T api python /app/scripts/list_feedback.py --database /data/workflow.db --limit 50`. The command is read-only, supports `--owner USER_ID`, caps output at 500 rows, and emits escaped JSON so submitted terminal control characters cannot alter the operator's terminal. Feedback is still user content; do not copy it into incident reports if it contains sensitive data.

## Tests and build

```sh
cd backend
pip install -r requirements.txt
pytest
```

Frontend: `cd frontend && npm ci && npm audit --audit-level=moderate && npm test && npm run build`. Run the local container lifecycle smoke with `bash scripts/container_smoke_test.sh`. GitHub Actions runs the backend suite and setup smoke across Python 3.11–3.15, frontend dependency audits/tests/build across Node.js 22, 24, and 26, a separate audit of the locked production Python dependencies, and the same container smoke. That smoke builds and starts an isolated Compose profile, then verifies authenticated mock execution, SSE, operator feedback review, backup rotation, restore, and persistence after restart; it removes temporary containers, volume, and backup. The Vitest acceptance flow covers create, configure, connect, delete, save/reopen, validation feedback, mock execution, inspection, feedback, and usage display without provider credentials or paid calls.

## Runtime limits and trade-offs

The server rejects graph cycles, graphs above 50 nodes, invalid condition ports, unsupported comparisons, loop limits outside 1–20, and more than one live LLM node in a run. Gemini test-mode limits are enforced server-side as described above. Final run output is capped at 256 KB. Runs execute as in-process asynchronous tasks; the editor streams run and node updates with persisted-state polling as a disconnect fallback, and users can cancel active runs. The editor provides saved run history and reopens prior node-level inspection details, including the inputs and error for a failed node. `/api/usage` reports per-user/shared call caps, provider-reported token totals, configured estimated costs, and remaining shared cost budget. Cost controls are optional for loopback development. When binding the API to a non-loopback interface with a Gemini key configured, startup requires positive values for `GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS`, `GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS`, and `GEMINI_DAILY_BUDGET_USD`; otherwise startup fails closed. This enforces an operator-configured shared UTC-day budget before live Gemini access is exposed remotely. The app reserves an estimated upper bound before each call and reconciles provider-reported usage afterward; when usage is missing it keeps the reservation. These figures depend on operator-supplied rates and are estimates, not a provider invoice. Review [current Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing) and update configured rates when pricing changes; the service refuses a budget configured without both rates.

API write bodies are limited to 1,000,000 bytes, including streamed requests without a `Content-Length` header. Oversized requests receive HTTP 413 before workflow parsing or validation.

### Restart recovery and execution states

The backend persists an immutable graph/input/owner snapshot for each queued run, node execution records, and a worker lease. A worker renews its 30-second lease every 5 seconds; the dispatcher checks for abandoned work every 2 seconds. A second process leaves work with an unexpired lease alone. After a crash, recovery waits until that lease expires.

- **Queued with a valid snapshot:** dispatched automatically after startup or lease expiry.
- **Running with only succeeded/skipped node records:** resumes at the next node. Successful outputs are reused from SQLite and completed nodes are not executed again. This also finalizes a run if every node completed before the crash.
- **Any node persisted as running when its lease expires:** run and node become `interrupted`; no automatic retry occurs. The side effect may have succeeded before the process died but before its result was persisted. Review the external system before starting a fresh run. The editor requires an explicit confirmation when launching a new run while an interrupted run is selected. This applies to HTTP operations, Agent tool calls, and other external effects.
- **Waiting:** not supported by the current runner; marked `interrupted` for manual intervention.
- **Unknown node state:** marked `interrupted` for manual intervention.
- **Legacy run without a snapshot:** an untouched queued run becomes `failed`; if any persisted node is `running` or `cancelled`, the run and that node become `interrupted` for manual side-effect review. Running, waiting, or cancelling runs become `interrupted`.
- **Cancellation and timeout:** a user cancellation at a clean node boundary becomes `cancelled`. If cancellation or timeout occurs while a node is persisted as running/cancelled, the run and node become `interrupted`, and the job snapshot remains available. External effects may already have happened; review them before starting another run. They are never retried automatically. A stale `cancelling` run with no uncertain node record becomes `cancelled`; a persisted failed node finalizes the stale cancellation as `failed`.
- **Graceful shutdown:** waits up to `WORKFLOW_SHUTDOWN_GRACE_SECONDS` (default 122 seconds). If the deadline expires at a clean node boundary, the run is returned to `queued`; the next startup resumes it from persisted node records. If a node is persisted as running, the run/node become `interrupted` and are never retried. This is separate from a user cancellation, which is cancelled only when no node is in flight.

Most restart tests recreate the FastAPI lifespan against a shared SQLite file. A POSIX integration test also kills a worker process with SIGKILL during a mocked provider call, expires its lease in the test database, and starts a fresh process against that database. It verifies the earlier completed node is preserved, the in-flight node becomes interrupted, and the provider call is not replayed. Host/storage failure is not simulated. Schedule triggers are deferred: this local in-process runner has no durable scheduler. SQLite and the in-process task runner are suitable only for local use and a tightly controlled private beta. Invite-token authentication and per-user workflow/run ownership are available when `WORKFLOW_INVITE_TOKENS` is configured. Local mode has no authentication and must remain loopback-only. Each user is limited to 600 authenticated API requests per UTC minute and 3 concurrent runs, 100 run attempts per UTC day, 5 Gemini calls per UTC day, and 120 seconds per run. The Gemini call cap is also shared globally at 10 per UTC day. Public beta still requires an operator-configured provider cost budget, scheduled/off-host backup procedures, deployment hardening, and operational procedures. PostgreSQL migrations, secret-store references, and isolated Python remain future work.

### Workflow versions

Each saved graph revision is immutable. Creating a workflow starts at version 1; changing its graph creates the next version, while editing only its name or description does not. Every run stores a reference to the immutable version matching its job snapshot, and run history exposes that version number. The editor shows the current version and lets an owner load an earlier definition as a draft; saving the draft creates a new version and preserves the intervening history. Owners can inspect version metadata and definitions through `GET /api/workflows/{id}/versions` and `GET /api/workflows/{id}/versions/{version_id}`. Existing SQLite workflows and run snapshots are migrated on startup.

Provider exception details and unexpected run-level exception strings are not returned to users or stored in run errors. Unexpected failures log only the run ID and exception type; provider failures use generic guidance so credentials or request details are not exposed. Ordinary node validation errors remain visible to help diagnose configuration problems.

### Data retention

SQLite stores workflow definitions, run inputs and outputs, node inputs and outputs, logs, provider metadata, error messages, run job snapshots for nonterminal/recoverable runs, daily provider call usage, and feedback a user explicitly submits. Workflow and run content remains until the owner deletes a workflow or clears its run history using `DELETE /api/workflows/{id}/runs`; there is no automatic retention period. Deleting run history removes saved run inputs, outputs, logs, and node results, and the application enables SQLite `secure_delete` on each connection to overwrite deleted row content in the active database. This is not a guarantee of forensic erasure: it does not cover backups, filesystem snapshots, device wear-leveling copies, or other system-level copies. Provider quota usage rows are retained separately and are not removed by run-history deletion. Feedback is visible to its submitting user in the app and can be deleted there; the local operator can review submissions with the read-only CLI. No message is sent to an external service. Do not include credentials or sensitive personal data in feedback. Backups are separate copies and are not changed by an API deletion; expire or securely remove backup copies under the operator's retention policy. Backups are not encrypted by this application and may contain sensitive workflow data.

## Backend execution architecture

The workflow runtime is separated from its HTTP routes under `backend/app/workflow/`:

- `validator.py` (`WorkflowValidator`) checks graph/node configuration and supplied input.
- `compiler.py` (`WorkflowCompiler`) normalizes the graph into an `ExecutionPlan` with a deterministic topological order and indexed edges.
- `executor.py` (`WorkflowExecutor`, `NodeExecutor`) coordinates a run and invokes one implementation at a time.
- `registry.py` (`NodeRegistry`) maps node type IDs to implementations and publishes each node's title, input/output handles, and JSON-schema-style configuration contract. `/api/node-types` exposes this catalogue for UI-driven forms and validation.
- `context.py` defines the typed node implementation protocol, execution context, and node result contract.
- `expressions.py` resolves safe templates and condition comparisons; `graph.py` normalizes legacy graph shapes.

`main.py` remains the FastAPI and persistence adapter. It starts a run, supplies the provider-budget callback and node-progress persistence callback, and exposes persisted run state through detail and event-stream endpoints. Tasks execute in process, while persisted node boundaries, immutable job snapshots, and worker leases let startup safely resume only work whose prior nodes are complete. An interrupted node is never replayed automatically.

Node definitions are the shared contract for execution and graph editing. `WorkflowValidator` checks edge handles and supported configuration types, enum values, and numeric bounds from the registered definitions, alongside node-specific constraints. The catalogue is also available to clients through `GET /api/node-types`.
