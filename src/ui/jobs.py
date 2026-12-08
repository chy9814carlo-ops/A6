"""Background job manager — threads that call Dify and persist results."""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Tuple

from ui import documents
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
        run_id: str,
        files: List[Tuple[bytes, str]],
        roles: List[str],
        output_mode: str = "json",
    ) -> str:
        """Start a background Dify run for an already-created *run_id*."""
        self.storage.update(run_id, status="pending", output_mode=output_mode)
        t = threading.Thread(
            target=self._worker,
            args=(run_id, files, roles, output_mode),
            daemon=True,
        )
        t.start()
        return run_id

    def poll(self, run_id: str) -> Dict[str, Any]:
        info = self.storage.get(run_id)
        if not info:
            return {}
        out = dict(info)
        ct = out.get("created_at", 0)
        if ct:
            out["elapsed_sec"] = round(time.time() - ct, 1)
        return out

    def cancel(self, run_id: str) -> None:
        status = self.poll(run_id).get("status")
        if status in ("pending", "uploading", "running"):
            self.storage.update(run_id, status="cancelled")

    def active_count(self) -> int:
        active_statuses = {"pending", "running", "uploading", "parsing"}
        return sum(
            1
            for entry in self.storage.list_runs()
            if entry.get("status") in active_statuses
        )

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
            if self.storage.get(run_id).get("status") == "cancelled":
                return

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
            self.storage.update(
                run_id,
                dify_run_id=body.get("workflow_run_id"),
                dify_task_id=body.get("task_id"),
            )
            workflow_data = (body or {}).get("data") or {}
            workflow_status = str(workflow_data.get("status") or "")
            workflow_error = str(
                workflow_data.get("error") or (body or {}).get("error") or ""
            )
            self.storage.update(
                run_id,
                workflow_status=workflow_status or None,
                workflow_error=workflow_error or None,
            )

            if self.storage.get(run_id).get("status") == "cancelled":
                self.storage.save_response(run_id, body)
                self.storage.update(
                    run_id,
                    detail="Cancelled; the workflow finished in the background.",
                )
                return

            self.storage.update(run_id, status="parsing")

            final, raw_text, meta = extract_output(body)
            self.storage.save_response(run_id, body)
            if raw_text is not None:
                self.storage.save_output(run_id, raw_text)
            self.storage.save_meta(run_id, meta)

            finding_count = 0
            run_dir = self.storage.base / run_id
            docs = documents.list_documents(run_dir)

            if final is None:
                failure_detail = (
                    workflow_error
                    or meta.get("error")
                    or "The workflow returned no usable result."
                )
                result: Dict[str, Any] = {
                    "parsed": False,
                    "parse_error": meta.get("error", ""),
                    "workflow_status": workflow_status or "failed",
                    "workflow_error": workflow_error,
                }
                self.storage.save_result(run_id, result)
                self.storage.update(
                    run_id,
                    status="failed",
                    finding_count=0,
                    error_count=0,
                    warning_count=0,
                    parse_error=meta.get("error", ""),
                    doc_count=len(docs),
                    files=[d.get("filename") for d in docs],
                    detail=failure_detail[:2000],
                    workflow_status=workflow_status or "failed",
                    workflow_error=workflow_error or failure_detail,
                )
                return

            self.storage.save_final(run_id, final)
            findings = [
                item for item in (final.get("findings") or []) if isinstance(item, dict)
            ]
            finding_count = len(findings)
            errors = sum(1 for f in findings if f.get("severity") == "error")
            warnings = sum(1 for f in findings if f.get("severity") == "warning")
            result = {
                "parsed": True,
                "output_type": type(final).__name__,
                "findings": len(findings),
                "errors": errors,
                "warnings": warnings,
                "overall": final.get("overall", {}),
                "workflow_status": workflow_status or None,
            }
            cov = final.get("coverage") or {}
            if cov:
                result["not_verified"] = cov.get("not_verified", [])

            self.storage.save_result(run_id, result)

            self.storage.update(
                run_id,
                status="completed",
                finding_count=finding_count,
                error_count=errors,
                warning_count=warnings,
                doc_count=len(docs),
                files=[d.get("filename") for d in docs],
                detail=f"parsed OK — {result.get('findings', 0)} findings",
            )
            threading.Thread(
                target=documents.warm_run,
                args=(self.storage, run_id, "workflow", None),
                daemon=True,
            ).start()

        except Exception as exc:
            err_str = f"{type(exc).__name__}: {str(exc)[:4000]}"
            self.storage.save_response(run_id, {"error": err_str})
            self.storage.update(
                run_id,
                status="failed",
                detail=err_str[:2000],
                parse_error=err_str,
                workflow_status="failed",
                workflow_error=err_str,
            )
