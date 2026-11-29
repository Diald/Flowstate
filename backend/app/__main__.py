"""Run the API locally; keep the loopback default unless behind a trusted proxy."""
import os

import uvicorn


uvicorn.run(
    "app.main:app",
    host=os.getenv("WORKFLOW_HOST", "127.0.0.1"),
    port=int(os.getenv("WORKFLOW_PORT", "8000")),
    reload=os.getenv("WORKFLOW_RELOAD", "false").strip().lower() in {"1", "true", "yes"},
    timeout_graceful_shutdown=int(os.getenv("WORKFLOW_SHUTDOWN_GRACE_SECONDS", "125")) + 5,
)
