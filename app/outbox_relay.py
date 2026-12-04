"""Run one relay per database. A confirmed send can be repeated after a crash."""

import argparse
import json
import random
import time
import uuid

import psycopg
from kombu import Producer
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from app.config import get_settings
from app.notification_tasks import QUEUE_NAME, TASK_NAME, celery_app, dead_queue, queue

MAX_ATTEMPTS = 5


class UnroutableMessage(Exception):
    pass


class Publisher:
    def __init__(self):
        self.connection = None
        self.producer = None
        self.returned = False

    def returned_message(self, *args):
        self.returned = True

    def publish(self, event_id, routing_key=QUEUE_NAME):
        if self.producer is None:
            self.connection = celery_app.connection_for_write()
            self.connection.connect()
            self.producer = Producer(
                self.connection.default_channel, on_return=self.returned_message
            )
            dead_queue(self.connection.default_channel).declare()
            queue(self.connection.default_channel).declare()
        self.returned = False
        task = celery_app.send_task(
            TASK_NAME,
            args=[str(event_id)],
            producer=self.producer,
            queue=QUEUE_NAME,
            exchange=queue.exchange.name,
            routing_key=routing_key,
            delivery_mode=2,
            mandatory=True,
            retry=False,
            confirm_timeout=5,
        )
        if self.returned:
            raise UnroutableMessage(routing_key)
        return task.id

    def close(self):
        if self.connection is not None:
            self.connection.release()
        self.connection = self.producer = None


def connect():
    url = make_url(get_settings().database_url).set(drivername="postgresql")
    return psycopg.connect(
        url.render_as_string(hide_password=False),
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=5,
        application_name="campusrush-relay",
        options="-c statement_timeout=5000",
    )


def next_event(db):
    return db.execute("""
        SELECT event_id, attempts FROM outbox_events
        WHERE published_at IS NULL AND failed_at IS NULL
          AND next_attempt_at <= now()
        ORDER BY next_attempt_at, event_id LIMIT 1
    """).fetchone()


def mark_published(db, event_id):
    db.execute(
        """
        UPDATE outbox_events
        SET published_at=clock_timestamp(), attempts=attempts+1
        WHERE event_id=%s AND published_at IS NULL AND failed_at IS NULL
    """,
        (event_id,),
    )


def mark_failure(db, event, error):
    attempt = event["attempts"] + 1
    delay = min(60, 5 * 2 ** (attempt - 1)) * (0.5 + 0.5 * random.random())
    failed = attempt >= MAX_ATTEMPTS
    db.execute(
        """
        UPDATE outbox_events
        SET attempts=attempts+1, next_attempt_at=clock_timestamp()+%s*interval '1 second',
            last_error=%s, failed_at=CASE WHEN %s THEN clock_timestamp() END
        WHERE event_id=%s AND published_at IS NULL AND failed_at IS NULL
    """,
        (delay, type(error).__name__, failed, event["event_id"]),
    )
    report(
        "publish_exhausted" if failed else "publish_failed",
        event["event_id"],
        attempt=attempt,
        error=type(error).__name__,
        delay_s=delay,
    )


def report(outcome, event_id=None, **fields):
    print(
        json.dumps({"outcome": outcome, "event_id": str(event_id) if event_id else None, **fields}),
        flush=True,
    )


def dispatch_once(db, publisher, *, routing_key=QUEUE_NAME):
    event = next_event(db)
    if event is None:
        return False
    event_id = event["event_id"]
    # The preceding autocommit SELECT is over before any network call.
    try:
        task_id = publisher.publish(event_id, routing_key)
    except Exception as exc:
        publisher.close()
        mark_failure(db, event, exc)
        return True
    report("broker_confirmed", event_id, task_id=task_id)
    mark_published(db, event_id)
    report("published", event_id, task_id=task_id)
    return True


def status(db):
    return db.execute("""
        SELECT count(*) FILTER (WHERE published_at IS NULL AND failed_at IS NULL) AS pending,
               count(*) FILTER (WHERE published_at IS NOT NULL) AS published,
               count(*) FILTER (WHERE failed_at IS NOT NULL) AS failed,
               max(extract(epoch FROM clock_timestamp()-created_at))
                   FILTER (WHERE published_at IS NULL AND failed_at IS NULL) AS oldest_pending_seconds
        FROM outbox_events
    """).fetchone()


def requeue(db, event_id):
    return db.execute(
        """
        UPDATE outbox_events SET failed_at=NULL, attempts=0, next_attempt_at=clock_timestamp()
        WHERE event_id=%s AND published_at IS NULL AND failed_at IS NOT NULL
        RETURNING event_id
    """,
        (event_id,),
    ).fetchone()


def main():
    parser = argparse.ArgumentParser()
    command = parser.add_mutually_exclusive_group()
    command.add_argument("--status", action="store_true")
    command.add_argument("--retry", type=uuid.UUID)
    args = parser.parse_args()
    if args.status or args.retry:
        with connect() as db:
            if args.status:
                print(json.dumps(status(db), default=float))
            elif not requeue(db, args.retry):
                parser.exit(1, "No failed unpublished event with this ID\n")
            else:
                report("manual_retry", args.retry)
        return
    publisher = Publisher()
    try:
        while True:
            try:
                with connect() as db:
                    while True:
                        if not dispatch_once(db, publisher):
                            time.sleep(0.2)
            except psycopg.Error as exc:
                report("relay_database_error", error=type(exc).__name__)
                time.sleep(1)
    finally:
        publisher.close()


if __name__ == "__main__":
    main()
