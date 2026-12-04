"""Isolated acceptance hooks. Import explicitly only on the test worker."""

import argparse
import os
import signal
from pathlib import Path

from celery.signals import task_postrun

MARKER = Path("/srv/campusrush/work/test-kill-after-commit")


@task_postrun.connect
def kill_after_commit(task=None, args=None, retval=None, **kwargs):
    from app.notification_tasks import TASK_NAME

    if task.name != TASK_NAME or retval != "inserted" or not MARKER.is_file():
        return
    if MARKER.read_text().strip() == args[0]:
        MARKER.unlink()
        print(f"test_post_commit_pre_ack event={args[0]} pid={os.getpid()}", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)


def main():
    from app import outbox_relay as relay

    parser = argparse.ArgumentParser()
    parser.add_argument("fault", choices=["confirmed-crash", "unroutable"])
    args = parser.parse_args()

    def kill_before_mark(db, event_id):
        print(f"test_confirmed_pre_mark event={event_id} pid={os.getpid()}", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)

    publisher = relay.Publisher()
    try:
        with relay.connect() as db:
            if args.fault == "confirmed-crash":
                relay.mark_published = kill_before_mark
                assert relay.dispatch_once(db, publisher)
            else:
                assert relay.dispatch_once(db, publisher, routing_key="acceptance.unbound")
    finally:
        publisher.close()


if __name__ == "__main__":
    main()
