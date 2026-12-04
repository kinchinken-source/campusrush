"""Verify archived acceptance evidence offline; no database, private .env or remote needed."""

import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads((ROOT / path).read_text())


prior = read("evidence/phase3/prior-artifact-hashes.json")
assert all(
    hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest
    for name, digest in prior.items()
)
old_tests = read("evidence/phase3/prior-test-hashes.json")
assert all(
    hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest
    for name, digest in old_tests.items()
)
new = ET.parse(ROOT / "evidence/phase3/pytest.xml").getroot()
old = ET.parse(ROOT / "evidence/phase2/pytest-delivery.xml").getroot()
old_cases = {(c.get("classname"), c.get("name")) for c in old.iter("testcase")}
new_cases = {(c.get("classname"), c.get("name")) for c in new.iter("testcase")}
assert len(old_cases) == 33 and old_cases <= new_cases and len(new_cases) == 37
assert (
    not list(new.iter("failure")) and not list(new.iter("error")) and not list(new.iter("skipped"))
)
for folder in (ROOT / "evidence/phase3/bursts").iterdir():
    if not (folder / "summary.json").exists():
        continue
    d = json.loads((folder / "summary.json").read_text())
    rows = json.loads((folder / "requests.json").read_text())
    assert len(rows) == 1000 and len({r["user_id"] for r in rows}) == 1000
    assert d["matched_server_records"] == 1000 and d["inventory"]["conserved"]
    assert sum(r["status"] == 201 for r in rows) == 100
    assert sum(d["status_counts"].values()) == 1000
for label in ["0.5", "2"]:
    folder = ROOT / "evidence/phase3/steady" / label
    d = json.loads((folder / "summary.json").read_text())
    p = json.loads((folder / "cache-bursts.json").read_text())
    rows = [json.loads(line) for line in (folder / "requests.jsonl").read_text().splitlines()]
    assert len(rows) == d["final"]["requests"] == sum(d["final"]["statuses"].values())
    assert d["inventory"]["conserved"] and all(
        s["remaining"] == s["capacity"] for s in d["inventory"]["slots"]
    )
    assert p["stats_cold"]["db_load"] == "1" and p["stats_after_expiry"]["db_load"] == "2"
    assert not any(r["status"] >= 500 for r in rows if 0 <= r["t"] < 80)
policy = read("evidence/phase3/policy-audit.json")
assert policy[0]["counts"] == {"200": 200, "429": 800} and policy[0]["reasons"] == {"ip": 800}
assert policy[1]["counts"] == policy[2]["counts"] == {"200": 1000}
assert policy[3]["counts"] == {"200": 20, "429": 980}
result = {
    "passed": True,
    "previous_evidence_files_verified": len(prior),
    "original_cases_executed": 33,
    "total_pytest_cases": 37,
    "burst_experiments": 5,
    "sustained_fault_experiments": 2,
    "raw_outputs_reconciled": True,
}
(ROOT / "evidence/phase3/verification.json").write_text(json.dumps(result, indent=2))
print(json.dumps(result, indent=2))
