"""Background job manager — threads that call Dify and persist results."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ui.config import BASE_URL, API_KEY, DIFY_USER, TIMEOUT_SEC
from ui.dify import DifyClient
from ui.parsing import extract_output
from ui.storage import RunStorage


class JobManager:
    def __init__(self, storage: RunStorage) -> None:
        self.storage = storage
        self.client = DifyClient(BASE_URL, API_KEY, DIFY_USER, TIMEOUT_SEC)

    # -- public API --

    def submit(
        self,
        files: List[Tuple[bytes, str]],  # [(content_bytes, filename), ...]
        roles: List[str],                # "report"|"proposal"|"supporting"|"history"
        output_mode: str = "json",
    ) -> str:
        """Start a background Dify run; returns *run_id* immediately."""
        import uuid

        run_id = f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
        self.storage.create_run(run_id)
        self.storage.update(
            run_id, status="pending", output_mode=output_mode
        )

        t = threading.Thread(
            target=self._worker,
            args=(run_id, files, roles, output_mode),
            daemon=True,
        )
        t.start()
        return run_id

    def poll(self, run_id: str) -> Dict[str, Any]:
        """Return the latest index entry for *run_id*."""
        info = self.storage.get(run_id)
        if not info:
            return {}
        out = dict(info)
        # attach elapsed based on creation time
        ct = out.get("created_at", 0)
        if ct:
            out["elapsed_sec"] = round(time.time() - ct, 1)
        return out

    def cancel(self, run_id: str) -> None:
        """Mark a pending / uploading run as cancelled.
        Cannot abort a running Dify workflow that is mid-request."""
        status = self.poll(run_id).get("status")
        if status in ("pending", "uploading"):
            self.storage.update(run_id, status="cancelled")

    def active_count(self) -> int:
        """Runs currently executing (not pending/cancelled)."""
        active_statuses = {"running", "uploading", "parsing"}
        count = 0
        for entry in self.storage.list_runs():
            s = entry.get("status", "")
            if s in active_statuses:
                count += 1
        return count

    # -- worker thread --

    def _worker(
        self,
        run_id: str,
        files: List[Tuple[bytes, str]],
        roles: List[str],
        output_mode: str,
    ) -> None:
        try:
            self.storage.update(run_id, status="uploading")

            # Group by role → dict of role_name → [(bytes, filename), ...]
            by_role: Dict[str, List[Tuple[bytes, str]]] = {}
            for i, (bts, fn) in enumerate(files):
                if i < len(roles):
                    by_role.setdefault(roles[i], []).append((bts, fn))

            body = self.client.run_from_bytes(
                proposal_data=by_role.get("proposal"),
                report_data=by_role.get("report"),
                supporting_data=by_role.get("supporting"),
                history_data=by_role.get("history"),
                output_mode=output_mode,
            )

            self.storage.update(run_id, status="parsing")

            final, raw_text, meta = extract_output(body)

            # Persist every artifact  
            self.storage.save_response(run_id, body)
            if raw_text is not None:
                self.storage.save_output(run_id, raw_text)
            self.storage.save_meta(run_id, meta)

            # Build a compact result summary
            if final is not None:
                result: Dict[str, Any] = {
                    "parsed": True,
                    "output_type": type(final).__name__,
                    "findings": len(final.get("findings", [])),
                    "overall": final.get("overall", {}),
                }
                cov = final.get("coverage") or {}
                if cov:
                    result["not_verified"] = cov.get("not_verified", [])
            else:
                result = {
                    "parsed": False,
                    "parse_error": meta.get("error", ""),
                }

            self.storage.save_result(run_id, result)
            n_findings = result.get("findings", 0)
            self.storage.update(
                run_id,
                status="completed",
                detail=f"parsed OK · {n_findings} findings",
            )

        except Exception as exc:
            err_str = f"{type(exc).__name__}: {str(exc)[:800]}"
            self.storage.save_response(run_id, {"error": err_str})
            self.storage.update(
                run_id,
                status="failed",
                detail=err_str,
            )
