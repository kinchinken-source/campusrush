"""Cross-check reported results using saved raw artifacts, without new traffic."""

import json
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

result = {"checks": []}
suites = list(ET.parse("evidence/pytest.xml").getroot().iter("testsuite"))
totals = {
    key: sum(int(suite.get(key, "0")) for suite in suites)
    for key in ["tests", "failures", "errors", "skipped"]
}
assert totals == {"tests": 22, "failures": 0, "errors": 0, "skipped": 0}
result["checks"].append({"pytest": totals})
hot = json.loads(Path("evidence/hotspot.json").read_text())
counts = Counter(str(row["status"]) for row in hot["responses"])
assert dict(counts) == hot["status_counts"] == {"201": 100, "409": 900}
assert len(hot["responses"]) == len({row["user_id"] for row in hot["responses"]}) == 1000
assert hot["passed"] and hot["server_5xx"] == hot["timeouts"] == hot["duplicate_active_pairs"] == 0
assert hot["inventory"] == {"capacity": 100, "remaining": 0, "active": 100}
result["checks"].append(
    {"hotspot": {"requests": 1000, "status_counts": dict(counts), "passed": True}}
)
for scenario in ["ReadHeavy", "Hotspot", "Mixed"]:
    directory = Path("evidence/locust/phase1-verified", scenario)
    summary = json.loads((directory / "summary.json").read_text())
    final = json.loads((directory / "final-stats.json").read_text())
    outcomes = json.loads((directory / "business-statuses.json").read_text())
    assert summary["final_stats"] == final
    assert summary["passed"] and final["failures"] == 0
    assert final["requests"] == sum(outcomes["status_counts"].values())
    assert not (set(outcomes["status_counts"]) - {"200", "201", "409"})
    assert summary["duplicate_active_pairs"] == 0
    assert all(
        slot["remaining"] >= 0 and slot["remaining"] + slot["active"] == slot["capacity"]
        for slot in summary["inventory"]
    )
    result["checks"].append(
        {scenario: {"requests": final["requests"], "failures": 0, "passed": True}}
    )
compose = json.loads(Path("evidence/compose-validation.json").read_text())
assert all(command["exit_code"] == 0 for command in compose["commands"])
result["checks"].append({"compose_config": "passed", "docker_runtime": "not available; not tested"})
result["passed"] = True
Path("evidence/delivery-check.json").write_text(json.dumps(result, indent=2))
print(json.dumps(result, indent=2))
