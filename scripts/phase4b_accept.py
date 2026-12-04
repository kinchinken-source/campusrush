"""Isolated real-broker acceptance. Controls only the Phase 4B Compose project."""

import argparse
import json
import time
from pathlib import Path

import httpx

from scripts.phase4_tools import Stack, save, wait_for

BOOK = "/api/v1/reservations"
INBOX = "/api/v1/notifications"


class Experiment:
    def __init__(self, out):
        self.stack = Stack("b")
        self.out = out
        self.data = self.stack.provision(3, 20, slots=12)
        self.client = httpx.Client(base_url=self.stack.url, timeout=8, trust_env=False)
        self.cases = {}
        self.services = {s: self.stack.container(s) for s in ("relay", "broker", "worker")}

    def control(self, operation, service):
        args = ("-t", "2") if operation == "stop" else ()
        self.stack.run(operation, *args, self.services[service])

    def book(self, i, *, expected=201, key=None):
        slot = self.data["slot_ids"][i]
        headers = self.auth()
        headers["Idempotency-Key"] = key or f"test-{self.data['run_id']}-{i}"
        req = self.client.post(BOOK, json={"slot_id": slot}, headers=headers)
        assert req.status_code == expected, (i, req.status_code, req.text)
        return req

    def auth(self, i=0):
        return {"Authorization": "Bearer " + self.data["users"][i]["token"]}

    def event(self, reservation):
        return json.loads(
            self.stack.sql(f"""
            SELECT coalesce(json_agg(e),'[]') FROM outbox_events e
            WHERE reservation_id='{reservation}'
        """)
        )[0]

    def current(self, event_id):
        return json.loads(
            self.stack.sql(
                f"SELECT row_to_json(o) FROM outbox_events o WHERE event_id='{event_id}'"
            )
        )

    def note_count(self, event_id):
        return int(
            self.stack.sql(f"SELECT count(*) FROM notifications WHERE event_id='{event_id}'")
        )

    def delivered(self, event_id):
        def committed():
            o = self.current(event_id)
            assert o["failed_at"] is None, o
            return o if o["published_at"] and self.note_count(event_id) == 1 else None

        return wait_for(committed, timeout=100)

    def worker_log(self):
        r = self.stack.run("logs", self.services["worker"])
        return r.stdout + r.stderr

    def task_outcome(self, event_id, outcome, redelivered=None):
        def find():
            for line in self.worker_log().splitlines():
                if event_id not in line or '"outcome"' not in line:
                    continue
                row = json.loads(line[line.index("{") :])
                if row["event_id"] == event_id and row["outcome"] == outcome:
                    if redelivered is None or row["redelivered"] is redelivered:
                        return row
            return None

        return wait_for(find, timeout=45)

    def injector(self, mode):
        r = self.stack.run(
            "exec",
            self.services["worker"],
            "python",
            "-m",
            "scripts.phase4_faults",
            mode,
            check=False,
        )
        (self.out / (mode + ".log")).write_text(r.stdout + r.stderr)
        return r

    def record(self, case, **fields):
        self.cases[case] = fields
        save(self.out / "cases.json", self.cases)

    def execute(self):
        r = self.book(0)
        ev = self.event(r.json()["id"])
        eid = ev["event_id"]
        settled = self.delivered(eid)
        inserted = self.task_outcome(eid, "inserted")
        self.record(
            "A_normal",
            published=settled,
            consumed=inserted,
            status=201,
            api_seconds=r.elapsed.total_seconds(),
        )
        for _ in range(3):
            replay = self.book(0)
            assert replay.headers["Idempotency-Replayed"] == "true"
            assert replay.json() == r.json()
        assert self.event(r.json()["id"])["event_id"] == eid and self.note_count(eid) == 1
        self.record(
            "B_same_key", total_http_201=4, created_reservations=1, events=1, notifications=1
        )

        duplicates = self.stack.exec(
            "worker",
            "python",
            "-c",
            "from app.outbox_relay import Publisher; p=Publisher(); "
            f"print([p.publish('{eid}') for _ in range(3)]); p.close()",
        )
        self.task_outcome(eid, "duplicate")

        def duplicate_delivery_count():
            return sum(
                eid in s and '"outcome": "duplicate"' in s for s in self.worker_log().splitlines()
            )

        assert wait_for(lambda: duplicate_delivery_count() == 3)
        assert self.note_count(eid) == 1
        self.record(
            "C_duplicate_messages",
            task_ids=duplicates.strip(),
            duplicate_deliveries=3,
            notifications=1,
        )

        slot = self.data["slot_ids"][1]
        key = f"rollback-{self.data['run_id']}"
        self.stack.sql(f"""
            CREATE OR REPLACE FUNCTION phase4_fail_reservation_commit() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN
              IF NEW.slot_id = '{slot}' THEN
                RAISE EXCEPTION 'phase4 acceptance rollback' USING ERRCODE='40001';
              END IF; RETURN NEW; END $$;
            CREATE CONSTRAINT TRIGGER phase4_fail_reservation_commit
            AFTER INSERT ON reservations DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION phase4_fail_reservation_commit();
        """)
        try:
            counts_before = int(self.stack.sql("SELECT count(*) FROM outbox_events"))
            bad = self.book(1, expected=503, key=key)
            assert bad.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
            stock = self.stack.inventory(slot)
            idem = int(
                self.stack.sql(f"SELECT count(*) FROM idempotency_records WHERE key='{key}'")
            )
            reservations = int(
                self.stack.sql(f"SELECT count(*) FROM reservations WHERE slot_id='{slot}'")
            )
            events = int(self.stack.sql("SELECT count(*) FROM outbox_events")) - counts_before
            assert stock["remaining"] == 20 and idem == reservations == events == 0
            self.record(
                "D_commit_rollback",
                status=bad.status_code,
                stock=stock,
                idempotency_rows=idem,
                reservations=reservations,
                new_outbox_rows=events,
            )
        finally:
            self.stack.sql(
                "DROP TRIGGER phase4_fail_reservation_commit ON reservations; DROP FUNCTION phase4_fail_reservation_commit()"
            )

        self.control("stop", "relay")
        eid_e = self.event(self.book(2).json()["id"])["event_id"]
        pending = self.current(eid_e)
        assert (
            pending["published_at"] is None
            and pending["attempts"] == 0
            and self.note_count(eid_e) == 0
        )
        self.control("start", "relay")
        self.record("E_relay_before_publish", before=pending, after=self.delivered(eid_e))

        self.control("stop", "broker")
        eid_f = self.event(self.book(3).json()["id"])["event_id"]
        failed_once = wait_for(lambda: self.snapshot_failure(eid_f))
        assert failed_once["published_at"] is None and self.note_count(eid_f) == 0
        self.control("start", "broker")
        self.record("F_broker_unavailable", during=failed_once, after=self.delivered(eid_f))

        self.control("stop", "relay")
        eid_g = self.event(self.book(4).json()["id"])["event_id"]
        first = self.injector("confirmed-crash")
        assert (
            first.returncode in (137, -9)
            and f"test_confirmed_pre_mark event={eid_g}" in first.stdout
        )
        before = self.current(eid_g)
        assert before["published_at"] is None and before["attempts"] == 0
        inserted_g = self.task_outcome(eid_g, "inserted")
        self.control("start", "relay")
        self.delivered(eid_g)
        dup = self.task_outcome(eid_g, "duplicate")
        assert inserted_g["task_id"] != dup["task_id"] and self.note_count(eid_g) == 1
        self.record(
            "G_confirmed_before_mark_crash",
            exit=first.returncode,
            before=before,
            initial=inserted_g,
            repeated=dup,
            notifications=1,
        )

        self.control("stop", "relay")
        eid_h = self.event(self.book(5).json()["id"])["event_id"]
        self.stack.exec(
            "worker",
            "python",
            "-c",
            f"from pathlib import Path; Path('work/test-kill-after-commit').write_text('{eid_h}')",
        )
        self.control("start", "relay")
        self.delivered(eid_h)
        inserted_h = self.task_outcome(eid_h, "inserted", False)
        retried = self.task_outcome(eid_h, "duplicate", True)
        assert retried["task_id"] == inserted_h["task_id"]
        assert f"test_post_commit_pre_ack event={eid_h}" in self.worker_log()
        assert "WorkerLostError" in self.worker_log() and self.note_count(eid_h) == 1
        self.record(
            "H_worker_commit_before_ack", initial=inserted_h, redelivery=retried, notifications=1
        )

        mine = self.client.get(INBOX, headers=self.auth())
        other = self.client.get(INBOX, headers=self.auth(1))
        anonymous = self.client.get(INBOX)
        assert mine.status_code == 200 and eid in {n["event_id"] for n in mine.json()}
        assert other.status_code == 200 and other.json() == [] and anonymous.status_code == 401
        cancel = self.client.post(
            f"{BOOK}/{r.json()['id']}/cancel",
            headers={**self.auth(), "Idempotency-Key": f"p4-cancel-{self.data['run_id']}"},
        )
        assert cancel.status_code == 200 and cancel.json()["status"] == "cancelled"
        assert eid in {n["event_id"] for n in self.client.get(INBOX, headers=self.auth()).json()}
        self.record(
            "I_inbox_ownership_and_history",
            own_status=200,
            other_status=200,
            other_notifications=0,
            anonymous_status=401,
            after_cancel="reservation.confirmed.v1",
        )

        # RabbitMQ returns unroutable mandatory messages even if the exchange acked them.
        self.control("stop", "relay")
        eid_u = self.event(self.book(6).json()["id"])["event_id"]
        for i in range(1, 6):
            if i > 1:
                # Accelerate only this synthetic routing-failure loop after recording the real schedule.
                self.stack.sql(
                    f"UPDATE outbox_events SET next_attempt_at=clock_timestamp() WHERE event_id='{eid_u}'"
                )
            wait_for(lambda: self.due(eid_u))
            outcome = self.injector("unroutable")
            assert outcome.returncode == 0
            current = self.current(eid_u)
            assert current["attempts"] == i and current["published_at"] is None
            assert current["last_error"] == "UnroutableMessage"
            (self.out / f"unroutable-attempt-{i}.log").write_text(outcome.stdout + outcome.stderr)
        assert current["failed_at"] and self.note_count(eid_u) == 0
        reset = self.stack.exec("worker", "python", "-m", "app.outbox_relay", "--retry", eid_u)
        self.control("start", "relay")
        self.record(
            "extra_mandatory_and_exhaustion",
            final_failed=current,
            manual_retry=json.loads(reset),
            recovered=self.delivered(eid_u),
        )

        # Worker offline: acknowledged publication remains in the broker over restart.
        self.control("stop", "worker")
        eid_p = self.event(self.book(7).json()["id"])["event_id"]
        assert wait_for(lambda: self.current(eid_p)["published_at"])
        assert self.note_count(eid_p) == 0
        queue_samples = []

        def persisted_message():
            listing = self.broker_queues()
            if not listing:
                return None
            row = next(
                line.split()
                for line in listing.splitlines()
                if line.startswith("campusrush.notifications\t")
            )
            queue_samples.append({"monotonic_s": time.monotonic(), "queue": row})
            save(self.out / "broker-persistence-samples.json", queue_samples)
            return listing if row[1:] == ["quorum", "true", "1", "0"] else None

        queue_before = wait_for(persisted_message, timeout=45)
        self.control("stop", "broker")
        self.control("start", "broker")
        queue_after = wait_for(persisted_message, timeout=60)
        self.control("start", "worker")
        self.delivered(eid_p)
        self.record(
            "extra_persistent_broker_restart",
            event_id=eid_p,
            before=queue_before,
            after=queue_after,
            consumed=self.task_outcome(eid_p, "inserted"),
        )

        self.control("stop", "relay")
        eid_retry = self.event(self.book(8).json()["id"])["event_id"]
        self.stack.sql(f"""
            CREATE FUNCTION phase4_fail_notification_insert() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN
              IF NEW.event_id = '{eid_retry}' THEN
                RAISE EXCEPTION 'phase4 consumer retry' USING ERRCODE='40001';
              END IF; RETURN NEW; END $$;
            CREATE TRIGGER phase4_fail_notification_insert BEFORE INSERT ON notifications
            FOR EACH ROW EXECUTE FUNCTION phase4_fail_notification_insert();
        """)
        try:
            self.control("start", "relay")
            transient = self.task_outcome(eid_retry, "consumer_retry")
            assert self.note_count(eid_retry) == 0
        finally:
            self.stack.sql(
                "DROP TRIGGER phase4_fail_notification_insert ON notifications; DROP FUNCTION phase4_fail_notification_insert()"
            )
        self.delivered(eid_retry)
        completed = self.task_outcome(eid_retry, "inserted")
        assert completed["retries"] >= 1 and completed["task_id"] == transient["task_id"]
        self.record("extra_consumer_retry", failure=transient, recovered=completed)

    def snapshot_failure(self, eid):
        row = self.current(eid)
        return row if row["attempts"] >= 1 else None

    def due(self, event_id):
        return (
            self.stack.sql(
                f"SELECT next_attempt_at<=now() FROM outbox_events WHERE event_id='{event_id}'"
            )
            == "t"
        )

    def broker_queues(self):
        check = self.stack.run(
            "exec",
            "--user",
            "rabbitmq",
            self.services["broker"],
            "rabbitmqctl",
            "-q",
            "list_queues",
            "name",
            "type",
            "durable",
            "messages_ready",
            "messages_unacknowledged",
            check=False,
        )
        return (
            check.stdout
            if check.returncode == 0 and "campusrush.notifications" in check.stdout
            else None
        )

    def capture(self):
        for s in self.services:
            r = self.stack.run("logs", self.services[s], check=False)
            (self.out / f"{s}.log").write_text(r.stdout + r.stderr)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    test = Experiment(args.out)
    try:
        test.execute()
    finally:
        test.capture()
        test.client.close()


if __name__ == "__main__":
    main()
