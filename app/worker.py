"""Фоновый обработчик очереди: пересчёт сводки по событиям изменения заявок (третье задание).

    python -m app.worker

Читает события из очереди пачками. Каждое событие записывается в журнал summary_events по
event_id; повтор (то же event_id) журнал не принимает, и он не учитывается второй раз. Если в
пачке есть новые события, сводка пересчитывается одним агрегирующим запросом и сохраняется в
summary_snapshot — в той же транзакции. Подтверждение брокеру отправляется только после
фиксации: при сбое обработчика неподтверждённые сообщения брокер доставит снова.
Пересчёт выполняется не чаще раза в MIN_INTERVAL секунд; без событий — раз в REFRESH_SECONDS,
потому что нарушение норматива зависит от текущего времени.
"""
import json
import logging
import os
import signal
import sys
import time
import uuid

import pika
import psycopg
from psycopg.rows import dict_row

from . import summary
from .config import AMQP_URL, DATABASE_URL, EVENTS_QUEUE, SCHEMA
from .db import Db

BATCH_MAX = int(os.environ.get("WORKER_BATCH_MAX", "500"))
GAP = float(os.environ.get("WORKER_GAP", "0.02"))                  # пауза в потоке событий, после которой пачка закрывается
MIN_INTERVAL = float(os.environ.get("WORKER_MIN_INTERVAL", "0.5"))  # не чаще одного пересчёта за это время
REFRESH_SECONDS = float(os.environ.get("WORKER_REFRESH_SECONDS", "30"))
KEYS = ("event_id", "kind", "ticket_id", "published_at")

log = logging.getLogger("worker")


def apply_batch(db: Db, events: list[dict]) -> tuple[int, int]:
    """Учесть пачку событий: (новых, повторов). Фиксирует транзакцию."""
    fresh = 0
    for e in events:
        row = db.one(
            "INSERT INTO summary_events (event_id, kind, ticket_id, published_at) "
            "VALUES (%s::uuid, %s, %s::integer, %s::timestamptz) "
            "ON CONFLICT (event_id) DO NOTHING RETURNING event_id",
            (e["event_id"], e["kind"], e["ticket_id"], e["published_at"]))
        fresh += row is not None
    if fresh:
        summary.refresh(db, applied=fresh)
        db.all("UPDATE summary_events SET applied_at = clock_timestamp() WHERE applied_at IS NULL")
    db.commit()
    return fresh, len(events) - fresh


def parse(body: bytes):
    try:
        e = json.loads(body)
        if all(k in e for k in KEYS):
            uuid.UUID(str(e["event_id"]))
            int(e["ticket_id"])
            return e
    except (ValueError, TypeError):
        pass
    log.warning("сообщение без нужных полей пропущено: %r", body[:200])
    return None


def connect_db() -> Db:
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, options=f"-c search_path={SCHEMA}")
    return Db(conn)


def run():
    db = connect_db()
    broker = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
    ch = broker.channel()
    ch.queue_declare(queue=EVENTS_QUEUE, durable=True)
    ch.basic_qos(prefetch_count=BATCH_MAX)
    t = time.perf_counter()
    snap = summary.refresh(db)
    db.commit()
    log.info("обработчик запущен: очередь %s; стартовый пересчёт %.1f мс, открыто %s",
             EVENTS_QUEUE, 1000 * (time.perf_counter() - t), snap["open_total"])
    last, batch = time.monotonic(), []
    for method, _props, body in ch.consume(EVENTS_QUEUE, inactivity_timeout=GAP):
        if method is not None:
            batch.append((method.delivery_tag, body))
        quiet = method is None
        now = time.monotonic()
        if batch and (quiet or len(batch) >= BATCH_MAX) and now - last >= MIN_INTERVAL:
            events = [e for e in (parse(b) for _, b in batch) if e is not None]
            t = time.perf_counter()
            fresh, dup = apply_batch(db, events)
            ch.basic_ack(delivery_tag=batch[-1][0], multiple=True)
            log.info("пачка: сообщений %d, новых событий %d, повторов %d, пропущено %d; пересчёт и запись %.1f мс",
                     len(batch), fresh, dup, len(batch) - len(events), 1000 * (time.perf_counter() - t))
            batch, last = [], time.monotonic()
        elif not batch and quiet and now - last >= REFRESH_SECONDS:
            summary.refresh(db)
            db.commit()
            last = time.monotonic()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stdout)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
