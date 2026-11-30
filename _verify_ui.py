import json
import time

import requests

BASE = "http://127.0.0.1:8000"
REPORT = r"C:\Users\User1\Desktop\project\dev\eval_cases\E1\3. Project E_ Operational Report_final.docx"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# Submit ONLY the report document — no proposal, no supporting, no history.
with open(REPORT, "rb") as fh:
    r = requests.post(
        f"{BASE}/api/runs",
        data={"output_mode": "json"},
        files={"report_document": ("report.docx", fh, DOCX)},
        timeout=60,
    )
print("submit:", r.status_code, r.text[:300])
r.raise_for_status()
run_id = r.json()["run_id"]

status = None
for i in range(40):
    time.sleep(5)
    d = requests.get(f"{BASE}/api/runs/{run_id}", timeout=30).json()
    status = d.get("status")
    print(f"poll {i + 1}: {status}  {d.get('elapsed_sec')}s")
    if status in ("completed", "failed", "cancelled"):
        break

print("\nfinal status:", status)
print("result:", json.dumps(d.get("result"), indent=2, ensure_ascii=False)[:800])
print("workflow:", json.dumps(d.get("_workflow"), indent=2, ensure_ascii=False))
