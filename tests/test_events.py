"""Третье задание: события изменения заявок и пересчёт сводки фоновым обработчиком."""
import uuid
from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row


def _db(url):
    from app.db import Db
    conn = psycopg.connect(url, row_factory=dict_row, options="-c search_path=aleksandr_kim")
    return Db(conn)


def _event(ticket_id, kind="ticket_created"):
    return {"event_id": str(uuid.uuid4()), "kind": kind, "ticket_id": ticket_id,
            "published_at": datetime.now(timezone.utc).isoformat()}


def test_repeated_event_is_counted_once(fresh_db):
    from app import summary
    from app.worker import apply_batch
    db = _db(fresh_db)
    before = summary.refresh(db)
    db.commit()
    t = db.one("INSERT INTO tickets (title, body, category_id, author_id, status, created_at) "
               "VALUES ('t', 'b', 1, 10, 'new', now()) RETURNING id")
    db.commit()
    e = _event(t["id"])
    assert apply_batch(db, [e]) == (1, 0)          # новое событие учтено
    assert apply_batch(db, [e, dict(e)]) == (0, 2)  # повтор того же события — нет
    snap = summary.read(db)
    assert snap["open_total"] == before["open_total"] + 1
    assert snap["total"] == before["total"] + 1
    assert snap["events_applied"] == 1
    rows = db.all("SELECT applied_at FROM summary_events WHERE ticket_id = %s", (t["id"],))
    assert len(rows) == 1 and rows[0]["applied_at"] is not None
    db.conn.close()


def test_write_operations_answer_without_waiting_for_summary(client, user_headers, staff_headers):
    """Запись отвечает сразу, не дожидаясь пересчёта сводки, и работает, даже если брокер не запущен
    (тогда X-Event-Id: not-sent); правила смены статуса и проверки прав прежние."""
    r = client.post("/api/tickets", headers=user_headers, json={"title": "Нет сети", "body": "b", "category_id": 3})
    assert r.status_code == 201 and "X-Event-Id" in r.headers
    tid = r.json()["id"]
    url = f"/api/tickets/{tid}/status"
    assert client.post(url, headers=user_headers, json={"status": "in_progress"}).status_code == 403
    assert client.post(url, headers=staff_headers, json={"status": "closed"}).status_code == 409
    assert client.post(url, headers=staff_headers, json={"status": "in_progress"}).status_code == 200


def test_summary_events_journal_is_for_staff(client, user_headers, staff_headers):
    assert client.get("/api/summary/events?ticket_id=1", headers=user_headers).status_code == 403
    r = client.get("/api/summary/events?ticket_id=1", headers=staff_headers)
    assert r.status_code == 200 and r.json()["events"] == []
