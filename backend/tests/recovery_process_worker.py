"""Helper process for the abrupt-crash recovery integration test."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
from app.main import app
from app.providers.base import ProviderResult
from app.providers.registry import providers


class MarkerProvider:
    name = "gemini"

    def __init__(self, marker: Path, mode: str) -> None:
        self.marker = marker
        self.mode = mode

    def _record(self) -> None:
        with self.marker.open("a", encoding="utf-8") as stream:
            stream.write(f"{self.mode}\n")
            stream.flush()
            import os
            os.fsync(stream.fileno())

    async def generate(self, **kwargs) -> ProviderResult:
        self._record()
        if self.mode == "original":
            await asyncio.Event().wait()
        return ProviderResult("replayed", "gemini", kwargs["model"], 1, 1, 1)


def definition() -> dict:
    return {
        "schema_version": "1.0",
        "nodes": [
            {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {}}},
            {"id": "llm", "type": "llm", "position": {"x": 180, "y": 0}, "data": {"label": "External call", "kind": "llm", "config": {"provider": "gemini", "prompt": "send {{nodes.input.value.text}}", "system_prompt": "", "max_output_tokens": 32}}},
            {"id": "output", "type": "output", "position": {"x": 360, "y": 0}, "data": {"label": "Output", "kind": "output", "config": {"value": "{{nodes.llm.text}}"}}},
        ],
        "edges": [
            {"id": "a", "source": "input", "sourceHandle": "value", "target": "llm", "targetHandle": "input"},
            {"id": "b", "source": "llm", "sourceHandle": "text", "target": "output", "targetHandle": "input"},
        ],
    }


def main() -> None:
    mode = sys.argv[1]
    marker = Path(sys.argv[2])
    providers.register(MarkerProvider(marker, mode))
    with TestClient(app) as client:
        if mode == "original":
            created = client.post("/api/workflows", json={
                "name": "Abrupt restart integration", "description": "", "definition": definition(),
            })
            if created.status_code != 200:
                raise RuntimeError(created.text)
            started = client.post(f"/api/workflows/{created.json()['id']}/runs", json={"input": {"text": "once"}})
            if started.status_code != 202:
                raise RuntimeError(started.text)
            Path(sys.argv[3]).write_text(started.json()["id"], encoding="utf-8")
            while True:
                time.sleep(1)
        run_id = sys.argv[3]
        run = client.get(f"/api/runs/{run_id}")
        if run.status_code != 200:
            raise RuntimeError(run.text)
        Path(sys.argv[4]).write_text(json.dumps(run.json()), encoding="utf-8")


if __name__ == "__main__":
    main()
