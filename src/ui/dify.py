"""Lightweight Dify client — upload files and run the A6 workflow."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List

import requests


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class DifyClient:
    """Upload files to Dify and run the A6 workflow in blocking mode."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        user: str = "a6-portal",
        timeout_sec: int = 3600,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        if not self.base_url.endswith("/v1"):
            self.base_url += "/v1"
        self.api_key = api_key
        self.user = user
        self.timeout = timeout_sec
        self.session = requests.Session()

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    # -- upload helpers --

    def _file_payload(self, file_id: str) -> dict[str, Any]:
        return {
            "type": "document",
            "transfer_method": "local_file",
            "upload_file_id": file_id,
        }

    def _upload_one(self, data: bytes, filename: str) -> str:
        """Upload *data* and return the Dify file id."""
        resp = self.session.post(
            f"{self.base_url}/files/upload",
            headers=self.headers,
            files={"file": (filename, data, _DOCX_MIME)},
            data={"user": self.user},
            timeout=(30, self.timeout),
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"upload failed for {filename}: "
                f"HTTP {resp.status_code} {resp.text[:500]}"
            )
        payload = resp.json()
        file_id = payload.get("id") or payload.get("file_id")
        if not file_id:
            raise RuntimeError(
                f"upload returned no id for {filename}: "
                f"{str(payload)[:300]}"
            )
        return file_id  # type: ignore[return-value]

    def upload_path(self, path: Path) -> str:
        """Upload a file from disk. Returns file_id."""
        with path.open("rb") as fh:
            return self._upload_one(fh.read(), path.name)

    # -- workflow run --

    def run_blocking(
        self,
        *,
        proposal_paths: list[Path] | None = None,
        report_paths: list[Path] | None = None,
        supporting_paths: list[Path] | None = None,
        history_paths: list[Path] | None = None,
        output_mode: str = "json",
    ) -> dict[str, Any]:
        """Build inputs from *Path* objects and run in blocking mode."""
        inputs: dict[str, Any] = {}

        for var_name, path_list in (
            ("report_proposal", proposal_paths),
            ("report_document", report_paths),
            ("supporting_doc", supporting_paths),
        ):
            if not path_list:
                continue
            if len(path_list) == 1:
                inputs[var_name] = self._file_payload(self.upload_path(path_list[0]))
            else:
                inputs[var_name] = [self._file_payload(self.upload_path(p)) for p in path_list]

        if history_paths:
            inputs["report_history"] = [
                self._file_payload(self.upload_path(p)) for p in history_paths
            ]

        inputs["output_mode"] = output_mode
        return self._call(inputs)

    def run_from_bytes(
        self,
        *,
        proposal_data: list[tuple[bytes, str]] | None = None,
        report_data: list[tuple[bytes, str]] | None = None,
        supporting_data: list[tuple[bytes, str]] | None = None,
        history_data: list[tuple[bytes, str]] | None = None,
        output_mode: str = "json",
    ) -> dict[str, Any]:
        """Build inputs from in-memory bytes and run in blocking mode."""
        inputs: dict[str, Any] = {}

        for var_name, data_list in (
            ("report_proposal", proposal_data),
            ("report_document", report_data),
            ("supporting_doc", supporting_data),
        ):
            if not data_list:
                continue
            if len(data_list) == 1:
                inputs[var_name] = self._file_payload(self._upload_one(*data_list[0]))
            else:
                inputs[var_name] = [self._file_payload(self._upload_one(d, n)) for d, n in data_list]

        if history_data:
            inputs["report_history"] = [
                self._file_payload(self._upload_one(d, n)) for d, n in history_data
            ]

        inputs["output_mode"] = output_mode
        return self._call(inputs)

    def _call(self, inputs: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "inputs": inputs,
            "response_mode": "blocking",
            "user": self.user,
        }
        resp = self.session.post(
            f"{self.base_url}/workflows/run",
            headers={**self.headers, "Content-Type": "application/json"},
            json=payload,
            timeout=(30, self.timeout),
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"workflow run failed: HTTP {resp.status_code} {resp.text[:2000]}"
            )
        return resp.json()

    def close(self) -> None:
        self.session.close()
