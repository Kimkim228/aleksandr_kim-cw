"""Третье задание: оптимизация и повторное испытание — один запуск, все замеры.

    python load/run_dz3.py              # всё по порядку
    python load/run_dz3.py single       # раздел 2: один вызов сводки, журнал SQL, планы
    python load/run_dz3.py demo         # раздел 3: проверка очереди (с паузами для снимков)
    python load/run_dz3.py intervals    # раздел 3: два интервала до и после подключения очереди
    python load/run_dz3.py k6           # раздел 4: оба сценария k6 на трёх версиях
    python load/run_dz3.py tests        # тесты контракта на трёх версиях

Три версии кода сравниваются на одних данных, одной машине и под одной учётной записью:
  base  — версия второго задания (ed0be83): сводка с запросом к базе в цикле по заявкам;
  sql   — правка SQL (общая часть): сводка одним агрегирующим запросом;
  final — итоговая версия (HEAD): пересчёт сводки фоновым обработчиком очереди RabbitMQ.
Версии base и sql разворачиваются рядом через git worktree (load/.versions/), данные наполняет
одна и та же программа scripts/seed.py. Результаты — в load/results-dz3/.
"""
import gzip
import json
import os
import shutil
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "load"))
import run_all as ra  # noqa: E402  общие части второго задания: k6, наполнение, ресурсы

RES = ROOT / "load" / "results-dz3"
ra.RES = RES                                     # run_k6, seed и состояние пишут сюда
VERS = ROOT / "load" / ".versions"
# версия с правкой SQL — коммит «ДЗ3: сводка одним агрегирующим запросом ...» (ищется по заголовку)
REFS = {"base": "ed0be83", "sql": ":/ДЗ3: сводка одним агрегирующим запросом", "final": "HEAD"}
LABEL = {"base": "до оптимизации (ed0be83)", "sql": "правка SQL", "final": "после оптимизации (итог)"}
ENV = ra.ENV
DB_URL = ra.DB_URL
AMQP_URL = ENV.get("AMQP_URL", "amqp://app:changeme@localhost:5679/%2F?heartbeat=0")
QUEUE = ENV.get("EVENTS_QUEUE", "aleksandr_kim.summary")
AMQP_UI = f"http://localhost:{ENV.get('AMQP_UI_PORT', '15679')}"
MIXED_RATES = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512]
HEAVY_RATES = [0.1, 0.2, 0.4, 1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024]
HEAVY_MIN_STAGES = 3          # ступени 0,1 / 0,2 / 0,4 з/с — общие со вторым заданием
PAUSE_LIMIT = 20 * 60
USER = "user200"              # обычный пользователь рабочего наполнения (первые 150 учётных записей — сотрудники)         # сколько ждать снимков экрана на паузе
say = ra.say


# ---------- служебное: состояние, Windows «Загрузки», паузы ----------

def state():
    p = RES / "state.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def put(key, value):
    st = state()
    st[key] = value
    (RES / "state.json").write_text(json.dumps(st, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


_DL = None


def downloads():
    """Папка «Загрузки» Windows (WSL), чтобы оттуда можно было следить за прогоном."""
    global _DL
    if _DL is None:
        _DL = False
        try:
            win = subprocess.run(["cmd.exe", "/c", "echo %USERPROFILE%"], capture_output=True, text=True,
                                 timeout=10, cwd="/mnt/c").stdout.strip()
            d = Path(subprocess.run(["wslpath", win], capture_output=True, text=True).stdout.strip()) / "Downloads"
            if win and d.is_dir():
                _DL = d
        except Exception:  # noqa: BLE001
            pass
    return _DL or None


def status(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    with open(RES / "status.txt", "a", encoding="utf-8") as f:
        f.write(line + "\n")
    d = downloads()
    if d:
        try:
            shutil.copy(RES / "status.txt", d / "dz3-status.txt")
        except OSError:
            pass


def pause(n, what):
    """Пауза для снимков экрана: продолжение — по файлу dz3-go-<n>.txt в «Загрузках» или в каталоге
    результатов, либо через PAUSE_LIMIT секунд."""
    say(f"\n>>> ПАУЗА {n}: {what}\n    продолжу сам через {PAUSE_LIMIT // 60} мин "
        f"или раньше, когда появится файл dz3-go-{n}.txt в «Загрузках»")
    status(f"ПАУЗА {n}: {what}")
    flags = [RES / f"dz3-go-{n}.txt"] + ([downloads() / f"dz3-go-{n}.txt"] if downloads() else [])
    t = time.time()
    while time.time() - t < PAUSE_LIMIT:
        if any(f.exists() for f in flags):
            break
        time.sleep(2)
    for f in flags:
        try:
            f.unlink()
        except OSError:
            pass
    status(f"пауза {n} завершена")


# ---------- версии кода ----------

def version_dir(ver):
    if ver == "final":
        return ROOT
    d = VERS / ver
    sha = ra.out(["git", "rev-parse", REFS[ver]])
    if (d / ".git").exists():
        subprocess.run(["git", "-C", str(d), "checkout", "-q", "--detach", sha], check=True)
    else:
        VERS.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "worktree", "prune"], cwd=ROOT)
        subprocess.run(["git", "worktree", "add", "-f", "--detach", str(d), sha], cwd=ROOT, check=True,
                       capture_output=True)
    return d


# ---------- брокер ----------

def broker():
    import pika
    conn = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
    ch = conn.channel()
    ch.queue_declare(queue=QUEUE, durable=True)
    return conn, ch


def queue_depth():
    try:
        conn, ch = broker()
        n = ch.queue_declare(queue=QUEUE, durable=True, passive=True).method.message_count
        conn.close()
        return n
    except Exception:  # noqa: BLE001
        return None


def purge():
    conn, ch = broker()
    n = ch.queue_purge(queue=QUEUE).method.message_count
    conn.close()
    return n


def ensure_broker():
    subprocess.run(["docker", "compose", "up", "-d", "broker"], cwd=ROOT, env=ENV, check=True)
    for _ in range(120):
        if queue_depth() is not None:
            return
        time.sleep(1)
    sys.exit("брокер RabbitMQ не ответил за 2 минуты: docker compose logs broker")


# ---------- сервис и обработчик ----------

class Service:
    """uvicorn нужной версии (один процесс, как во втором задании) и, для итоговой, обработчик очереди."""

    def __init__(self):
        self.app = ra.App()
        self.worker = None
        self.wlog = None
        self.ver = None

    def start(self, ver, tag, worker=True):
        self.stop()
        self.ver = ver
        self.app.settings = {}
        cwd = version_dir(ver)
        # ra.App запускает uvicorn из корня репозитория — подменяем каталог версии
        ra.ROOT_SAVED = getattr(ra, "ROOT_SAVED", ra.ROOT)
        ra.ROOT = cwd
        try:
            self.app.start(f"{ver}-{tag}")
        finally:
            ra.ROOT = ra.ROOT_SAVED
        if ver == "final" and worker:
            self.start_worker(tag)

    def start_worker(self, tag):
        self.stop_worker()
        self.wlog = open(RES / f"worker-{tag}.log", "w", encoding="utf-8")
        self.worker = subprocess.Popen([sys.executable, "-m", "app.worker"], cwd=ROOT, env=ENV,
                                       stdout=self.wlog, stderr=subprocess.STDOUT, start_new_session=True)
        t = time.time()
        while time.time() - t < 60:  # готов, когда записал стартовый пересчёт
            if self.worker.poll() is not None:
                sys.exit(f"обработчик очереди не запустился, см. load/results-dz3/worker-{tag}.log")
            if "обработчик запущен" in (RES / f"worker-{tag}.log").read_text(encoding="utf-8", errors="replace"):
                return
            time.sleep(0.2)
        sys.exit("обработчик очереди не начал работу за 60 с")

    def stop_worker(self):
        if self.worker and self.worker.poll() is None:
            self.worker.terminate()
            try:
                self.worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.worker.kill()
        self.worker = None
        if self.wlog:
            self.wlog.close()
            self.wlog = None

    def stop(self):
        self.stop_worker()
        self.app.stop()


def worker_pids(tab=None):
    tab = tab or ra.proc_table()
    return {p for p, (_pp, _c, cmd, _t, _r) in tab.items() if "app.worker" in cmd and "-m" in cmd}


class Monitor(ra.Monitor):
    """Ряд второго задания и ещё два столбца: процессор обработчика очереди и длина очереди."""
    COLS = ra.Monitor.COLS + ["worker_cpu", "queue_ready"]

    def run(self):
        if self.cid:
            threading.Thread(target=self.docker_reader, daemon=True).start()
        new = not self.path.exists()
        holder, prev, prev_t, wprev = {}, {}, time.time(), {}
        qconn = {"c": None}
        with open(self.path, "a", encoding="utf-8") as f:
            if new:
                f.write(",".join(self.COLS) + "\n")
            while not self.stop_flag.wait(self.interval):
                now = time.time()
                tab = ra.proc_table()
                pids = ra.app_pids(tab)
                ticks = {p: tab[p][3] for p in pids}
                cpu = 100.0 * sum(t - prev.get(p, t) for p, t in ticks.items()) / ra.CLK / (now - prev_t)
                wp = worker_pids(tab)
                wt = {p: tab[p][3] for p in wp}
                wcpu = 100.0 * sum(t - wprev.get(p, t) for p, t in wt.items()) / ra.CLK / (now - prev_t)
                rss = sum(tab[p][4] for p in pids) * ra.PAGE / 1048576
                prev, wprev, prev_t = ticks, wt, now
                dcpu, dmem, dts = self.db_stat
                if now - dts > 5:
                    dcpu = dmem = None
                ct, ca, ci = self.conns(holder)
                q = None
                try:
                    if qconn["c"] is None or qconn["c"][0].is_closed:
                        qconn["c"] = broker()
                    q = qconn["c"][1].queue_declare(queue=QUEUE, durable=True, passive=True).method.message_count
                except Exception:  # noqa: BLE001
                    qconn["c"] = None
                row = dict(zip(self.COLS, [round(now, 2), round(cpu, 1), round(rss, 1), len(pids), dcpu,
                                           None if dmem is None else round(dmem, 1), ct, ca, ci,
                                           round(wcpu, 1) if wp else None, q]))
                self.latest = row
                f.write(",".join("" if row[c] is None else str(row[c]) for c in self.COLS) + "\n")
                f.flush()


# ---------- HTTP ----------

def call(method, path, body=None, token=None, timeout=300):
    req = urllib.request.Request(ra.BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    t = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read() or b"null")
        ms = 1000 * (time.perf_counter() - t)
        return data, ms, r.headers          # заголовки без учёта регистра букв


def login(name="staff1"):
    return call("POST", "/api/login", {"login": name, "password": "demo"})[0]["token"]


def admin():
    import psycopg
    return psycopg.connect(DB_URL, autocommit=True, connect_timeout=5)


def fresh_data(svc):
    svc.stop()
    ra.FRESH = False                         # прежние фазы могли писать в базу — наполняем заново
    ra.seed()
    try:
        purge()
    except Exception:  # noqa: BLE001
        pass


# ---------- раздел 1–2: один вызов, журнал SQL, планы ----------

SQL_OLD_REPEAT = ("SELECT min(c.created_at) AS at FROM comments c JOIN users u ON u.id = c.author_id "
                  "WHERE c.ticket_id = 1 AND u.role = 'staff'")
SQL_OLD_CAT = "SELECT id, status, created_at FROM tickets WHERE category_id = 1"


def sql_log(enable):
    name = DB_URL.rsplit("/", 1)[-1].split("?")[0]
    with admin() as c:
        c.execute(f'ALTER DATABASE "{name}" ' + ("SET log_statement = 'all'" if enable else "RESET log_statement"))


def docker_logs(since):
    r = subprocess.run(["docker", "compose", "logs", "--no-log-prefix", "--since", since, "db"], cwd=ROOT,
                       env=ENV, capture_output=True, text=True)
    return (r.stdout + r.stderr).splitlines()


def phase_single(svc):
    say("\n=== Раздел 2: один вызов сводки на одинаковых данных, журнал SQL и планы ===")
    status("раздел 2: один вызов сводки, журнал SQL, планы")
    fresh_data(svc)
    res = {}
    for ver in ("base", "sql"):
        # 1) один вызов с журналом всех запросов
        sql_log(True)
        since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        time.sleep(1.1)
        svc.start(ver, "single-log", worker=False)
        tok = login()
        say(f"\n  {LABEL[ver]}: GET /api/summary с журналом SQL ...")
        mark = datetime.now(timezone.utc)
        body, ms, hdr = call("GET", "/api/summary", token=tok, timeout=600)
        time.sleep(2)
        svc.stop()
        sql_log(False)
        lines = docker_logs(since)
        with gzip.open(RES / f"sqllog-{ver}.txt.gz", "wt", encoding="utf-8") as f:
            f.write("\n".join(lines))
        stmts = [x for x in lines if "LOG:  statement:" in x or "LOG:  execute" in x]
        summ = [x for x in stmts if "tickets" in x or "comments" in x or "categories" in x]
        rep = [x for x in stmts if "min(c.created_at)" in x]
        # фрагмент журнала: начало вызова сводки
        first = next((i for i, x in enumerate(lines) if "FROM categories" in x and ("statement" in x or "execute" in x)), 0)
        head = lines[max(0, first - 1):first + 24]
        (RES / f"sqllog-{ver}-head.txt").write_text("\n".join(head) + "\n", encoding="utf-8")
        # 2) время без журнала: повторы
        svc.start(ver, "single", worker=False)
        tok = login()
        times, dbq, dbt = [], [], []
        for i in range(3 if ver == "base" else 10):
            b2, ms2, h2 = call("GET", "/api/summary", token=tok, timeout=600)
            times.append(round(ms2, 2))
            dbq.append(int(h2.get("X-DB-Queries") or 0))
            dbt.append(float(h2.get("X-DB-Time-Ms") or 0))
            if b2 != body:
                say("    ВНИМАНИЕ: ответ сводки изменился между повторами")
        svc.stop()
        res[ver] = {"first_call_ms_with_log": round(ms, 2), "queries_header": hdr.get("X-DB-Queries"),
                    "log_statements": len(stmts), "log_summary_statements": len(summ),
                    "log_repeated_first_reply": len(rep), "times_ms": times,
                    "median_ms": round(statistics.median(times), 2), "db_queries": dbq, "db_ms": dbt,
                    "median_db_ms": round(statistics.median(dbt), 2), "body": body, "logged_at": mark.isoformat()}
        say(f"    запросов к базе: {hdr.get('X-DB-Queries')} (в журнале {len(stmts)}, из них повторов "
            f"запроса первого ответа {len(rep)}); время: {times} мс, медиана {res[ver]['median_ms']} мс")
    same = res["base"]["body"] == res["sql"]["body"]
    res["same_answer"] = same
    say(f"\n  ответы двух версий совпадают: {'ДА' if same else 'НЕТ'}")
    if not same:
        say(json.dumps({"base": res["base"]["body"], "sql": res["sql"]["body"]}, ensure_ascii=False)[:2000])
    put("single", res)
    # планы
    import app.summary as sm  # итоговая версия содержит тот же агрегирующий запрос, что и sql
    plans = {}
    with admin() as c:
        c.execute("SET search_path = aleksandr_kim")
        agg = sm.SUMMARY_SQL.replace("%(now)s", "now()")
        for key, sql in (("old_repeat", SQL_OLD_REPEAT), ("old_category", SQL_OLD_CAT), ("new_aggregate", agg)):
            for _ in range(2):
                c.execute(sql).fetchall()
            plans[key] = {"sql": " ".join(sql.split()),
                          "plan": [r[0] for r in c.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql).fetchall()]}
    put("plans", plans)
    with open(RES / "explain.txt", "w", encoding="utf-8") as f:
        for k, v in plans.items():
            f.write(f"## {k}\n{v['sql']}\n" + "\n".join(v["plan"]) + "\n\n")
    # показ для снимков экрана
    say("\n" + "=" * 100)
    say("СНИМОК 1. Фрагмент журнала SQL за один вызов GET /api/summary, версия до оптимизации:")
    for x in (RES / "sqllog-base-head.txt").read_text(encoding="utf-8").splitlines()[:18]:
        say("  " + x[:170])
    say(f"  ... всего за вызов: {res['base']['log_statements']} запросов, из них "
        f"{res['base']['log_repeated_first_reply']} — один и тот же запрос первого ответа с разным номером заявки")
    say("\nСНИМОК 2. План повторяющегося запроса (до оптимизации):")
    say("  " + plans["old_repeat"]["sql"])
    for x in plans["old_repeat"]["plan"]:
        say("  " + x)
    say("\nСНИМОК 3. План агрегирующего запроса (после правки SQL):")
    for x in plans["new_aggregate"]["plan"]:
        say("  " + x)
    say(f"\n  после правки: запросов {res['sql']['queries_header']} (в журнале {res['sql']['log_statements']}), "
        f"медиана {res['sql']['median_ms']} мс против {res['base']['median_ms']} мс; ответы совпадают: {same}")
    say("=" * 100)
    pause(1, "снимки журнала SQL и планов в терминале")


# ---------- раздел 3.2: проверка очереди ----------

def journal(tok, tid):
    return call("GET", f"/api/summary/events?ticket_id={tid}", token=tok)[0]["events"]


def phase_demo(svc):
    say("\n=== Раздел 3.2: проверка очереди — обработчик остановлен, событие ждёт в очереди ===")
    status("раздел 3.2: проверка очереди")
    fresh_data(svc)
    svc.start("final", "demo", worker=False)
    staff, user = login("staff1"), login(USER)
    s0 = call("GET", "/api/summary", token=staff)[0]
    log = {"summary_before": {k: s0[k] for k in ("open_total", "total", "computed_at", "events_applied")}}
    created, ms, hdr = call("POST", "/api/tickets", {"title": "Не печатает принтер на 3 этаже",
                                                     "body": "проверка очереди", "category_id": 4}, token=user)
    tid, eid = created["id"], hdr.get("X-Event-Id")
    s1 = call("GET", "/api/summary", token=staff)[0]
    conn, ch = broker()
    depth = ch.queue_declare(queue=QUEUE, durable=True, passive=True).method.message_count
    method, props, body = ch.basic_get(queue=QUEUE, auto_ack=False)   # посмотреть и вернуть в очередь
    ch.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
    conn.close()
    msg = json.loads(body)
    log.update({"ticket_id": tid, "event_id": eid, "response_ms": round(ms, 2), "queue": QUEUE,
                "queue_ready_worker_stopped": depth, "message": msg,
                "summary_worker_stopped": {k: s1[k] for k in ("open_total", "total", "computed_at", "events_applied")},
                "journal_worker_stopped": journal(staff, tid)})
    say(f"  создана заявка №{tid}, ответ за {ms:.1f} мс, событие {eid}")
    say(f"  очередь {QUEUE}: ожидают {depth}; сообщение: {body.decode()}")
    say(f"  сводка: открыто {s1['open_total']} (было {s0['open_total']}) — обработчик остановлен, сводка прежняя")
    say(f"  журнал сводки по заявке №{tid}: {len(log['journal_worker_stopped'])} событий")
    put("demo", log)
    pause(2, f"снимок панели RabbitMQ {AMQP_UI} (очередь {QUEUE}, ожидает {depth}) и сводки в интерфейсе "
             f"сервиса http://localhost:{ra.APP_PORT} (заявка №{tid})")
    # запуск обработчика
    svc.start_worker("demo")
    t = time.time()
    while time.time() - t < 15:
        j = journal(staff, tid)
        if j and j[0]["applied_at"]:
            break
        time.sleep(0.2)
    s2 = call("GET", "/api/summary", token=staff)[0]
    j1 = journal(staff, tid)
    # повтор того же события: те же байты сообщения ещё раз в очередь
    conn, ch = broker()
    import pika
    ch.basic_publish(exchange="", routing_key=QUEUE, body=body,
                     properties=pika.BasicProperties(delivery_mode=2, content_type="application/json",
                                                     message_id=msg["event_id"]))
    conn.close()
    time.sleep(3)
    s3 = call("GET", "/api/summary", token=staff)[0]
    j2 = journal(staff, tid)
    wl = (RES / "worker-demo.log").read_text(encoding="utf-8", errors="replace").splitlines()
    log.update({"summary_after_worker": {k: s2[k] for k in ("open_total", "total", "computed_at", "events_applied")},
                "journal_after_worker": j1,
                "summary_after_repeat": {k: s3[k] for k in ("open_total", "total", "computed_at", "events_applied")},
                "journal_after_repeat": j2, "queue_after": queue_depth(), "worker_log": wl[-6:]})
    put("demo", log)
    say(f"  обработчик запущен: открыто {s2['open_total']}, учтено событий {s2['events_applied']}; "
        f"журнал заявки №{tid}: {len(j1)}")
    say(f"  то же событие передано повторно: открыто {s3['open_total']}, учтено событий {s3['events_applied']}; "
        f"журнал заявки №{tid}: {len(j2)}; очередь: {log['queue_after']}")
    for x in wl[-4:]:
        say("    " + x)
    pause(3, f"снимок интерфейса сервиса http://localhost:{ra.APP_PORT}: сводка и журнал заявки №{tid}")
    svc.stop()


# ---------- раздел 3.2: два интервала ----------

def phase_intervals(svc, n=20):
    say("\n=== Раздел 3.2: создание заявки — время до ответа и до обновления сводки ===")
    status("раздел 3.2: интервалы до и после подключения очереди")
    out = {}
    for ver in ("sql", "final"):
        fresh_data(svc)
        svc.start(ver, "intervals")
        staff, user = login("staff1"), login(USER)
        for _ in range(3):
            call("GET", "/api/summary", token=staff)
        o = call("GET", "/api/summary", token=staff)[0]["open_total"]
        rows = []
        for i in range(n):
            time.sleep(1.0)
            t0 = time.perf_counter()
            created, ms, hdr = call("POST", "/api/tickets", {"title": f"Интервал {i}", "body": "замер",
                                                             "category_id": 1 + i % 10}, token=user)
            polls = 0
            while True:
                s, sms, _ = call("GET", "/api/summary", token=staff)
                polls += 1
                if s["open_total"] >= o + 1:
                    t2 = time.perf_counter()
                    break
                if time.perf_counter() - t0 > 15:
                    t2 = None
                    break
            o = s["open_total"]
            rows.append({"ticket_id": created["id"], "response_ms": round(ms, 2),
                         "update_ms": None if t2 is None else round(1000 * (t2 - t0), 2),
                         "polls": polls, "last_summary_ms": round(sms, 2)})
        if ver == "final":
            ids = [r["ticket_id"] for r in rows]
            with admin() as c:
                lag = c.execute("SELECT ticket_id, 1000 * extract(epoch FROM applied_at - published_at) "
                                "FROM aleksandr_kim.summary_events WHERE ticket_id = ANY(%s)", (ids,)).fetchall()
            lagd = {a: float(b) for a, b in lag}
            for r in rows:
                r["server_lag_ms"] = round(lagd.get(r["ticket_id"], float("nan")), 2)
        svc.stop()
        med = lambda k: round(statistics.median([r[k] for r in rows if r.get(k) is not None]), 2)  # noqa: E731
        out[ver] = {"rows": rows, "response_median_ms": med("response_ms"), "update_median_ms": med("update_ms"),
                    "summary_read_median_ms": med("last_summary_ms")}
        if ver == "final":
            out[ver]["server_lag_median_ms"] = med("server_lag_ms")
        say(f"  {LABEL[ver]}: до ответа {out[ver]['response_median_ms']} мс, до обновления сводки "
            f"{out[ver]['update_median_ms']} мс (медианы из {n}); чтение сводки {out[ver]['summary_read_median_ms']} мс")
        put("intervals", out)


# ---------- раздел 4: k6 ----------

def phase_k6(svc, mon, k6, versions=("base", "final", "sql")):
    for ver in versions:
        for scen in ("mixed", "heavy"):
            key = f"{scen}-{ver}"
            if key in (state().get("k6") or {}):
                say(f"  {key}: уже выполнено, пропускаю")
                continue
            say(f"\n=== k6: {scen}, {LABEL[ver]} ===")
            rows = []
            rates = MIXED_RATES if scen == "mixed" else HEAVY_RATES
            dur = ra.MIXED_DURATION if scen == "mixed" else ra.HEAVY_DURATION
            timeout = 120 if scen == "mixed" else ra.HEAVY_TIMEOUT
            fresh_data(svc)
            svc.start(ver, f"{scen}")
            ra.App.warm(svc.app)
            mon.wait_idle(30)
            for i, rate in enumerate(rates):
                status(f"k6 {scen} {ver}: ступень {rate} з/с")
                if scen == "heavy" and i > 0:            # как во втором задании: сервис заново на каждую ступень
                    svc.start(ver, f"{scen}-{rate}")
                    ra.App.warm(svc.app)
                    mon.wait_idle(30)
                say(f"\n  ступень {rate} з/с ...")
                r = ra.run_k6(k6, scen, rate, dur, f"{scen}-{ver}-{rate}", timeout=timeout)
                r["version"] = ver
                if svc.ver == "final":
                    r["queue_after"] = queue_depth()
                if scen == "mixed":
                    idle = mon.wait_idle()
                    r["restarted_after"] = not idle
                    if not idle:
                        svc.start(ver, f"{scen}-after-{rate}")
                        ra.App.warm(svc.app)
                        mon.wait_idle(30)
                rows.append(r)
                say("  " + ra.stage_line(r))
                st = state()
                k = st.get("k6") or {}
                k[key] = rows
                put("k6", k)
                if (not r["passed"] and len(rows) >= 2 and not rows[-2]["passed"]
                        and (scen == "mixed" or len(rows) >= HEAVY_MIN_STAGES)):
                    break                                   # две ступени подряд за порогом — выше не идём
            svc.stop()
            ra.table(f"{scen}, {LABEL[ver]}:", rows)


# ---------- тесты ----------

def phase_tests(versions=("base", "sql", "final")):
    res = {}
    for ver in versions:
        status(f"тесты контракта: {ver}")
        d = version_dir(ver)
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=d, env=ENV,
                           capture_output=True, text=True)
        txt = (r.stdout + r.stderr).strip()
        (RES / f"tests-{ver}.txt").write_text(f"$ pytest -q   # {LABEL[ver]}\n{txt}\n", encoding="utf-8")
        res[ver] = {"code": r.returncode, "tail": txt.splitlines()[-1] if txt else ""}
        say(f"  тесты, {LABEL[ver]}: {res[ver]['tail']}")
    put("tests", res)
    return res


def env_info(k6):
    info = {"commits": {v: ra.out(["git", "rev-parse", "--short", REFS[v]]) for v in REFS},
            "head_subject": ra.out(["git", "log", "-1", "--format=%s"]),
            "git_dirty": ra.out(["git", "status", "--porcelain", "--untracked-files=no"]),
            "k6": ra.out([k6, "version"]), "python": sys.version.split()[0],
            "docker": ra.out(["docker", "--version"]),
            "rabbitmq": ra.out(["docker", "compose", "exec", "-T", "broker", "rabbitmqctl", "version"]),
            "cpu": ra.out(["sh", "-c", "grep -m1 'model name' /proc/cpuinfo | cut -d: -f2"]).strip(),
            "logical_cpus": os.cpu_count(), "mem": ra.out(["sh", "-c", "free -m | sed -n 2p"]),
            "started": time.strftime("%Y-%m-%d %H:%M:%S %z")}
    try:
        import importlib.metadata as md
        info["packages"] = {p: md.version(p) for p in ("fastapi", "uvicorn", "psycopg", "pika")}
    except Exception:  # noqa: BLE001
        pass
    with admin() as c:
        info["postgres"] = c.execute("SELECT version()").fetchone()[0]
    put("env", info)
    say(f"версии: {info['commits']}; {info['k6']}; RabbitMQ {info['rabbitmq']}")


def pack():
    z = ROOT / "dz3-results.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as f:
        for p in sorted(RES.rglob("*")):
            if p.is_file() and not p.name.startswith("dz3-go"):
                f.write(p, p.relative_to(RES.parent))
    say(f"\nрезультаты упакованы: {z} ({z.stat().st_size // 1024} КБ)")
    d = downloads()
    if d:
        shutil.copy(z, d / z.name)
        say(f"копия в «Загрузках»: {z.name}")


def main():
    what = sys.argv[1:] or ["all"]
    RES.mkdir(parents=True, exist_ok=True)
    say("установка зависимостей (pika для очереди) ...")
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt")], check=True)
    status("начало прогона: " + " ".join(what))
    k6 = ra.find_k6()
    ra.ensure_db()
    ensure_broker()
    svc = Service()
    mon = Monitor(RES / "resources.csv", ra.container_id())
    mon.start()
    t = time.time()
    try:
        if "all" in what:
            ra.seed()
            env_info(k6)
        if "all" in what or "tests" in what:
            say("\n=== Тесты контракта на трёх версиях ===")
            phase_tests()
        if "all" in what or "single" in what:
            phase_single(svc)
        if "all" in what or "demo" in what:
            phase_demo(svc)
        if "all" in what or "intervals" in what:
            phase_intervals(svc)
        if "all" in what or "k6" in what:
            phase_k6(svc, mon, k6)
    except SystemExit as e:
        status(f"ОСТАНОВКА: {e}")
        raise
    except Exception as e:  # noqa: BLE001
        status(f"ОШИБКА: {type(e).__name__}: {e}")
        raise
    finally:
        svc.stop()
        mon.stop()
    say(f"\nвсего времени: {(time.time() - t) / 60:.1f} мин")
    pack()
    status("ГОТОВО")


if __name__ == "__main__":
    main()
