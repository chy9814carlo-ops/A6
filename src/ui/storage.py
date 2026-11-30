"""Run storage — JSON index + per-run sub-directories on disk."""

from __future__ import annotations

import json
import time
from pathlib import Path


class RunStorage:
    def __init__(self, runs_dir: Path) -> None:
        self.base = runs_dir
        self.base.mkdir(parents=True, exist_ok=True)
        self._idx_path = self.base / "_runs.json"
        if not self._idx_path.exists():
            self._idx_path.write_text("[]", encoding="utf-8")

    # -- helpers --

    def _index(self) -> list:
        return json.loads(self._idx_path.read_text())

    def _save_index(self, idx: list) -> None:
        self._idx_path.write_text(
            json.dumps(idx, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _run_dir(self, run_id: str) -> Path:
        return self.base / run_id

    # -- public API --

    def create_run(self, run_id: str) -> str:
        """Create a run directory and index entry.  Returns *run_id*."""
        self._run_dir(run_id).mkdir(parents=True, exist_ok=True)
        idx = self._index()
        entry = {
            "run_id": run_id,
            "created_at": time.time(),
            "status": "pending",
            "elapsed_ms": 0,
            "files": [],
            "output_mode": None,
            "finding_count": 0,
            "parse_error": "",
            "detail": {},
        }
        idx.append(entry)
        self._save_index(idx)
        return run_id

    def update(self, run_id: str, **fields: object) -> None:
        """Update index entry for *run_id*."""
        idx = self._index()
        for e in idx:
            if e.get("run_id") == run_id:
                e.update(fields)  # type: ignore[arg-type]
                break
        self._save_index(idx)

    def get(self, run_id: str) -> dict:
        """Return index entry (empty dict if missing)."""
        for e in self._index():
            if e.get("run_id") == run_id:
                return dict(e)
        return {}

    def list_runs(self, limit: int = 100) -> list:
        """Most recent first."""
        idx = sorted(
            self._index(),
            key=lambda e: e.get("created_at", 0),
            reverse=True,
        )
        return list(idx[:limit])

    # -- per-run artifacts --

    def save_files_meta(self, run_id: str, files: list[str]) -> None:
        for e in self._index():
            if e.get("run_id") == run_id:
                e["files"] = files  # type: ignore[assignment]
                break
        self._save_index(self._index())

    def save_response(self, run_id: str, body: dict) -> None:
        """Persist full Dify response to *response.json*."""
        p = self._run_dir(run_id) / "response.json"
        p.write_text(json.dumps(body, indent=2, ensure_ascii=False))

    def save_output(self, run_id: str, text: str | None) -> None:
        if text is not None:
            (self._run_dir(run_id) / "output.txt").write_text(text)

    def save_meta(self, run_id: str, meta: dict) -> None:
        (self._run_dir(run_id) / "output_meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False),
        )

    def save_result(self, run_id: str, result: dict) -> None:
        (self._run_dir(run_id) / "result.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False),
        )

    def get_artifact_path(self, run_id: str, name: str) -> Path | None:
        p = self._run_dir(run_id) / name
        return p if p.exists() else None
