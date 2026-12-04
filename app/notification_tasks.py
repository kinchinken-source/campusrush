"""Celery transport and the idempotent notification consumer."""

import asyncio
import json
import os
import random
import uuid

from celery import Celery
from celery.exceptions import Reject
from celery.signals import worker_process_shutdown
from celery.utils.log import get_task_logger
from kombu import Exchange, Queue
from sqlalchemy.exc import DBAPIError, TimeoutError

TASK_NAME = "campusrush.generate_reservation_notification"
QUEUE_NAME = "campusrush.notifications"
DEAD_QUEUE_NAME = "campusrush.notifications.dead"
exchange = Exchange("campusrush.events", type="direct", durable=True)
dead_queue = Queue(DEAD_QUEUE_NAME, exchange, routing_key=DEAD_QUEUE_NAME, durable=True)
queue = Queue(
    QUEUE_NAME,
    exchange,
    routing_key=QUEUE_NAME,
    durable=True,
    queue_arguments={
        "x-queue-type": "quorum",
        "x-delivery-limit": 5,
        "x-dead-letter-exchange": exchange.name,
        "x-dead-letter-routing-key": DEAD_QUEUE_NAME,
    },
)

celery_app = Celery("campusrush", broker=os.environ["BROKER_URL"])
celery_app.conf.update(
    task_default_queue=QUEUE_NAME,
    task_queues=(queue,),
    task_create_missing_queues=False,
    task_default_delivery_mode="persistent",
    task_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_detect_quorum_queues=True,
    worker_cancel_long_running_tasks_on_connection_loss=True,
    broker_connection_timeout=3,
    broker_transport_options={
        "confirm_publish": True,
        "read_timeout": 5,
        "write_timeout": 5,
    },
)
log = get_task_logger(__name__)
runner = None


async def persist(event_id):
    from app.db import session_factory
    from app.services.notifications import generate_notification

    async with session_factory() as session:
        return await generate_notification(session, event_id)


@worker_process_shutdown.connect
def close_worker_pool(**kwargs):
    if runner is not None:
        from app.db import engine

        runner.run(engine.dispose())
        runner.close()


@celery_app.task(bind=True, name=TASK_NAME, max_retries=3)
def generate_reservation_notification(self, event_id):
    global runner
    if runner is None:
        runner = asyncio.Runner()
    delivery = {
        "event_id": event_id,
        "task_id": self.request.id,
        "redelivered": bool(self.request.delivery_info.get("redelivered")),
        "retries": self.request.retries,
    }
    try:
        inserted = runner.run(persist(uuid.UUID(event_id)))
    except (DBAPIError, TimeoutError) as exc:
        if self.request.retries >= self.max_retries:
            log.error(
                json.dumps(
                    {**delivery, "outcome": "consumer_exhausted", "error": type(exc).__name__}
                )
            )
            raise Reject("Notification database retry budget exhausted", requeue=False) from None
        delay = 2**self.request.retries + random.random()
        log.warning(json.dumps({**delivery, "outcome": "consumer_retry", "countdown_s": delay}))
        raise self.retry(countdown=delay) from None
    except (ValueError, KeyError, TypeError):
        log.error(json.dumps({**delivery, "outcome": "invalid_event"}))
        raise Reject("Invalid notification event", requeue=False) from None
    log.info(json.dumps({**delivery, "outcome": "inserted" if inserted else "duplicate"}))
    return "inserted" if inserted else "duplicate"
