"""Сводка по заявкам: открытые заявки по категориям и нарушения норматива реакции.

Третье задание, общая часть: раньше обработчик сводки делал запрос к базе в цикле по каждой
заявке (75 011 запросов на рабочем наполнении). Теперь первый ответ сотрудника, нарушение
норматива и число открытых заявок считаются одним агрегирующим запросом. Правило нарушения
то же, что в rules.norm_violated: срок от создания заявки до первого ответа сотрудника, а если
ответа нет — до текущего момента, больше норматива категории. Момент «сейчас» передаётся
параметром, поэтому результат совпадает с прежним построчным подсчётом.

Приём по варианту: сводку пересчитывает фоновый обработчик очереди (app/worker.py) по событиям
изменения заявок и сохраняет в summary_snapshot; запрос GET /api/summary читает сохранённое.
"""
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

SUMMARY_SQL = """
WITH first_reply AS (
    SELECT c.ticket_id, min(c.created_at) AS at
    FROM comments c JOIN users u ON u.id = c.author_id
    WHERE u.role = 'staff'
    GROUP BY c.ticket_id)
SELECT cat.id, cat.name,
       count(t.id) AS total,
       count(t.id) FILTER (WHERE t.status <> 'closed') AS open,
       count(t.id) FILTER (WHERE coalesce(f.at, %(now)s) - t.created_at
                                 > make_interval(mins => cat.reaction_norm_minutes)) AS violated
FROM categories cat
LEFT JOIN tickets t ON t.category_id = cat.id
LEFT JOIN first_reply f ON f.ticket_id = t.id
GROUP BY cat.id, cat.name
ORDER BY cat.id
"""


def compute(db, now: datetime | None = None) -> dict:
    """Сводка одним запросом; формат ответа прежний."""
    now = now or datetime.now(timezone.utc)
    rows = db.all(SUMMARY_SQL, {"now": now})
    result = [{"category": r["name"], "open": r["open"]} for r in rows]
    total = sum(r["total"] for r in rows)
    violated = sum(r["violated"] for r in rows)
    share = round(violated / total, 4) if total else 0.0
    return {"open_by_category": result, "open_total": sum(r["open"] for r in rows),
            "violated": violated, "total": total, "violated_share": share}


def _out(row) -> dict:
    data = dict(row["data"])
    data["computed_at"] = row["computed_at"].isoformat()
    data["events_applied"] = row["events_applied"]
    return data


def refresh(db, applied: int = 0) -> dict:
    """Пересчитать сводку и сохранить; applied — сколько новых событий учтено этим пересчётом.
    Фиксацию транзакции выполняет вызывающий."""
    now = datetime.now(timezone.utc)
    data = compute(db, now)
    row = db.one(
        "INSERT INTO summary_snapshot (id, data, computed_at, events_applied) VALUES (1, %s, %s, %s) "
        "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data, computed_at = EXCLUDED.computed_at, "
        "events_applied = summary_snapshot.events_applied + EXCLUDED.events_applied "
        "RETURNING data, computed_at, events_applied", (Jsonb(data), now, applied))
    return _out(row)


def read(db) -> dict | None:
    """Сохранённая сводка или None, если её ещё нет (сразу после наполнения базы)."""
    row = db.one("SELECT data, computed_at, events_applied FROM summary_snapshot WHERE id = 1")
    return _out(row) if row else None
