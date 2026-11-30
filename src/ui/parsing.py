"""Parse Dify workflow output — ported from ``run_eval_cases.py``.

The same sequence of fallbacks is applied:
    1. inline ``json`` block
    2. fenced code-block
    3. substring (first ``{`` to last ``}``)
"""

from __future__ import annotations

import json
import re

_FENCE_RE = re.compile(
    r"```[ \t]*(?:json|JSON)?[ \t]*\r?\n?(.*?)```",
    re.DOTALL,
)


def _json_object(text: str):
    """Return ``(value, error)``."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        return (
            None,
            f"{exc.msg} (line {exc.lineno}, column {exc.colno})",
        )
    if isinstance(value, dict):
        return value, None
    return None, f"JSON root is {type(value).__name__}, expected an object"


def _fenced_blocks(text: str) -> list[str]:
    return [m.group(1).strip() for m in _FENCE_RE.finditer(text)]


def _substring_object(text: str):
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    return text[start : end + 1]


def extract_output(body: dict):
    """Return ``(final, raw_text, note)``.

    ``final`` is the parsed dict (or ``None``), ``raw_text`` is the
    workflow output verbatim (never truncated), and ``note`` records how
    (or whether) parsing succeeded.
    """
    data = (body or {}).get("data") or {}
    outputs = data.get("outputs") or {}
    raw = outputs.get("text")
    if raw is None:
        raw = outputs.get("final_json")

    note = {
        "parsed": False,
        "parser": "none",
        "error": None,
        "chars": 0,
        "output_keys": sorted(str(k) for k in outputs),
        "attempts": [],
    }

    # --- dict already parsed ---
    if isinstance(raw, dict):
        raw_text = json.dumps(raw, ensure_ascii=False, indent=2)
        note.update(parsed=True, parser="dict", chars=len(raw_text))
        return raw, raw_text, note

    # --- nothing to parse ---
    if raw is None:
        note["error"] = (
            "workflow returned no text output: status={!r} error={!r} "
            "output_keys={}".format(
                data.get("status"),
                data.get("error"),
                note["output_keys"],
            )
        )
        return None, None, note

    # --- string path ---
    if not isinstance(raw, str):
        raw = json.dumps(raw, ensure_ascii=False, indent=2)
    text = raw
    note["chars"] = len(text)

    candidates: list[tuple[str, str]] = [("json", text)]
    for block in _fenced_blocks(text):
        if block:
            candidates.append(("fenced", block))
    sliced = _substring_object(text)
    if sliced:
        candidates.append(("substring", sliced))

    errors: list[str] = []
    for label, candidate in candidates:
        value, error = _json_object(candidate)
        if value is not None:
            note.update(parsed=True, parser=label)
            note["attempts"] = errors
            return value, text, note
        errors.append(f"{label}: {error}")

    note["attempts"] = errors
    err_str = "; ".join(errors[:3])
    if len(errors) > 3:
        err_str += "; ..."
    note["error"] = err_str
    return None, text, note
