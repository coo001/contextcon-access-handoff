"""Check the headline results of a newly generated build_v5 shift."""
import json
import sys
from pathlib import Path

output = Path(sys.argv[1])
summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
report = summary["report"]
if (summary["counts"] != {"APPROVED": 5, "HELD": 4, "REJECTED": 3}
        or summary["document_count"] != 10
        or report["conversation_reads"] != 28
        or report["missing"]):
    raise SystemExit("Unexpected shift results. Inspect summary.json and audit-generation.json.")
events = summary["d07"]["resume"]
if ([entry["event"] for entry in events] != [
        "injected_failure", "checkpoint_read", "resumed", "checkpoint_read", "already_complete"]
        or events[2]["document_hashes"] != events[4]["document_hashes"]):
    raise SystemExit("D-07 recovery did not preserve both document hashes.")
if summary["d10"]["after"]["outcome"] != "APPROVED":
    raise SystemExit("D-10 model-on case did not approve the route.")
print("Verified 12 decisions, 10 drafts, 28 Meko conversations read, and zero missing traces.")
