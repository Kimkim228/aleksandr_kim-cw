"""Передача событий об изменении заявок в очередь RabbitMQ (третье задание, вариант 2).

Обработчик HTTP-запроса фиксирует изменение в базе, кладёт в очередь короткое событие и сразу
отвечает пользователю. Сводку по событиям пересчитывает фоновый обработчик app/worker.py.
Событие несёт уникальный event_id: повтор того же события обработчик узнаёт и не учитывает.
"""
import json
import logging
import threading
import uuid
from datetime import datetime, timezone

import pika

from .config import AMQP_URL, EVENTS_QUEUE

log = logging.getLogger("events")
_local = threading.local()   # у каждого потока сервиса своё соединение: BlockingConnection не потокобезопасен


def _channel():
    ch = getattr(_local, "ch", None)
    if ch is None or ch.is_closed:
        conn = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
        ch = conn.channel()
        ch.queue_declare(queue=EVENTS_QUEUE, durable=True)
        ch.confirm_delivery()        # basic_publish ждёт подтверждения брокера, что сообщение принято
        _local.conn, _local.ch = conn, ch
    return ch


def _drop():
    try:
        if getattr(_local, "conn", None) is not None and _local.conn.is_open:
            _local.conn.close()
    except Exception:  # noqa: BLE001
        pass
    _local.conn = _local.ch = None


def send(event: dict) -> bool:
    """Положить готовое событие в очередь (сохраняемое сообщение). True — брокер его принял."""
    body = json.dumps(event, ensure_ascii=False).encode()
    props = pika.BasicProperties(delivery_mode=2, content_type="application/json",
                                 message_id=event["event_id"])
    for _ in range(2):           # вторая попытка — с новым соединением, если старое разорвано
        try:
            _channel().basic_publish(exchange="", routing_key=EVENTS_QUEUE, body=body, properties=props)
            return True
        except Exception as e:  # noqa: BLE001
            err = e
            _drop()
    log.warning("событие %s не передано в очередь: %s", event["event_id"], err)
    return False


def publish(kind: str, ticket_id: int) -> dict:
    """Событие об изменении заявки. Вызывается после фиксации транзакции: в очередь не попадает
    событие об изменении, которое потом откатилось. Если брокер недоступен, запрос пользователя
    не отклоняется: сводку догонит периодический пересчёт обработчика."""
    event = {"event_id": str(uuid.uuid4()), "kind": kind, "ticket_id": ticket_id,
             "published_at": datetime.now(timezone.utc).isoformat()}
    event["sent"] = send(event)
    return event
