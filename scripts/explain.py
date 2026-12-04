"""Inspect real query plans without changing data or forcing index use."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

load_dotenv()
url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")
hotspot = json.loads(Path("evidence/hotspot.json").read_text())
queries = {
    "active_reservations_by_slot": (
        "SELECT id, user_id FROM reservations WHERE slot_id=%s AND status='confirmed'",
        (hotspot["slot_id"],),
    ),
    "recent_events": ("SELECT id,title FROM events ORDER BY created_at DESC,id LIMIT 20", ()),
}
report = {"recorded_at": datetime.now(UTC).isoformat(), "queries": {}}
with psycopg.connect(url.render_as_string(hide_password=False)) as connection:
    report["table_rows"] = {
        table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ["users", "events", "event_slots", "reservations", "idempotency_records"]
    }
    report["indexes"] = connection.execute(
        "SELECT tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY tablename,indexname"
    ).fetchall()
    for name, (query, parameters) in queries.items():
        plan = connection.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, parameters
        ).fetchone()[0]
        report["queries"][name] = {"sql": query, "parameters": parameters, "plan": plan}
Path("evidence/query-plans.json").write_text(json.dumps(report, indent=2))
print(json.dumps(report, indent=2))
