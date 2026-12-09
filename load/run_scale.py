"""Масштабирование: один экземпляр сервиса против двух за балансировщиком nginx.

    python load/run_scale.py

Итоговая версия кода (HEAD), рабочее наполнение, тот же тест k6 (load/test.js, смешанный профиль),
те же ступени по 30 с и тот же порог (p95 < 500 мс и ошибок < 1 %), что во втором и третьем заданиях.
Обе конфигурации идут через один и тот же балансировщик nginx — отличается только число экземпляров за ним:
  1 — экземпляр на порту 8029;
  2 — экземпляры на портах 8029 и 8031 (одна и та же база, один брокер, один обработчик очереди).
Каждый экземпляр — один процесс uvicorn с пулом на 10 соединений, как во всех заданиях.
Перед каждой конфигурацией база наполняется заново, очередь очищается.
Результаты — load/results-scale/, архив scale-results.zip (копия — в «Загрузках» Windows).
"""
import gzip
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "load"))
import run_all as ra  # noqa: E402
import run_dz3 as d3  # noqa: E402

RES = ROOT / "load" / "results-scale"
ra.RES = d3.RES = RES
ENV = ra.ENV
PORTS = [int(ENV.get("APP_PORT", "8029")), int(ENV.get("APP_PORT_2", "8031"))]
LB_PORT = int(ENV.get("LB_PORT", "8095"))
LB_URL = f"http://127.0.0.1:{LB_PORT}"
LB_NAME = "aleksandr-kim-lb"
NGINX_IMAGE = "nginx:1.27-alpine"
RATES = [8, 16, 32, 64, 128, 256, 512]
say = ra.say


def status(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    with open(RES / "status.txt", "a", encoding="utf-8") as f:
        f.write(line + "\n")
    d = d3.downloads()
    if d:
        try:
            shutil.copy(RES / "status.txt", d / "scale-status.txt")
        except OSError:
            pass


# ---------- экземпляры сервиса ----------

class Instance:
    """Один процесс uvicorn итоговой версии на своём порту (слушает все адреса — к нему ходит nginx)."""

    def __init__(self, port):
        self.port, self.proc, self.log = port, None, None

    def start(self, tag):
        self.stop()
        self.log = open(RES / f"app-{self.port}-{tag}.log", "w", encoding="utf-8")
        # keep-alive дольше, чем у nginx (60 с): балансировщик сам закрывает простаивающие соединения,
        # и запрос не попадает в соединение, которое экземпляр уже закрыл (иначе — 502 Bad Gateway)
        cmd = [sys.executable, "-m", "uvicorn", ra.APP_MARK, "--host", "0.0.0.0", "--port", str(self.port),
               "--timeout-keep-alive", "75"]
        self.proc = subprocess.Popen(cmd, cwd=ROOT, env=ENV, stdout=self.log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        for _ in range(120):
            if self.proc.poll() is not None:
                sys.exit(f"экземпляр на порту {self.port} не запустился, см. {self.log.name}")
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=2).read()
                return
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        sys.exit(f"экземпляр на порту {self.port} не ответил за 30 с")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.proc.pid, sig)
                    self.proc.wait(timeout=5)
                    break
                except Exception:  # noqa: BLE001
                    continue
        self.proc = None
        if self.log:
            self.log.close()
            self.log = None


def kill_strays():
    """Остановить сервис, оставшийся от прежних запусков (порты 8029/8031 должны быть свободны)."""
    for p in ra.app_pids():
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.5)


def warm(urls):
    saved = ra.BASE
    try:
        for u in urls:
            ra.BASE = u
            ra.App.warm(None)
    finally:
        ra.BASE = saved


# ---------- балансировщик ----------

class Balancer:
    def __init__(self):
        self.mode = None      # host — сеть хоста; bridge — сеть Docker и адрес host.docker.internal

    def conf(self, n, host):
        servers = "\n".join(f"        server {host}:{p};" for p in PORTS[:n])
        t = (ROOT / "load" / "nginx" / "lb.conf.template").read_text(encoding="utf-8")
        return t.replace("@SERVERS@", servers).replace("@HOST@", host).replace("@PORT@", str(LB_PORT))

    def _run(self, n, mode):
        # в сети Docker экземпляры видны через шлюз хоста; в nginx пишем его IPv4-адрес числом:
        # имя шлюза в Docker Desktop разрешается ещё и в IPv6, недоступный из контейнера (→ 502)
        host = "127.0.0.1" if mode == "host" else self.gateway_v4()
        path = RES / f"nginx-{n}.conf"
        path.write_text(self.conf(n, host), encoding="utf-8")
        shutil.copy(path, RES / "nginx.conf")
        self.stop()
        cmd = ["docker", "run", "-d", "--name", LB_NAME, "-v", f"{path}:/etc/nginx/nginx.conf:ro"]
        cmd += ["--network", "host"] if mode == "host" else \
            ["-p", f"{LB_PORT}:{LB_PORT}", "--add-host", "app-host:host-gateway"]
        r = subprocess.run(cmd + [NGINX_IMAGE], capture_output=True, text=True)
        if r.returncode != 0:
            say("  docker run: " + (r.stderr or r.stdout).strip()[-400:])
            return False
        err = None
        for _ in range(40):
            try:
                urllib.request.urlopen(LB_URL + "/", timeout=2).read()
                req = urllib.request.Request(LB_URL + "/api/login", method="POST",
                                             data=json.dumps({"login": "staff1", "password": "demo"}).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10).read()
                return True
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(0.5)
        say(f"  балансировщик в сети {mode} не отвечает: {err}")
        self.dump(f"nginx-fail-{mode}.log")
        return False

    def dump(self, name):
        r = subprocess.run(["docker", "logs", "--tail", "200", LB_NAME], capture_output=True, text=True)
        txt = f"режим сети: {self.mode}\n--- nginx ---\n" + r.stdout + r.stderr
        conf = RES / "nginx.conf"
        if conf.exists():
            txt += "\n--- nginx.conf ---\n" + conf.read_text(encoding="utf-8")
        for log in sorted(RES.glob("app-*.log"))[-2:]:
            txt += f"\n--- {log.name} (хвост) ---\n" + "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
        (RES / name).write_text(txt, encoding="utf-8")
        d = d3.downloads()
        if d:
            try:
                shutil.copy(RES / name, d / ("scale-" + name))
            except OSError:
                pass

    def gateway_v4(self):
        r = subprocess.run(["docker", "run", "--rm", "--add-host", "app-host:host-gateway", NGINX_IMAGE, "sh", "-c",
                            "grep -w app-host /etc/hosts; getent ahostsv4 host.docker.internal"],
                           capture_output=True, text=True)
        ips = re.findall(r"^(\d+\.\d+\.\d+\.\d+)\s", r.stdout, re.M)
        if not ips:
            sys.exit("не удалось узнать IPv4-адрес шлюза хоста из контейнера:\n" + r.stdout + r.stderr)
        say(f"  адрес экземпляров для nginx: {ips[0]}")
        return ips[0]

    def start(self, n):
        for mode in ([self.mode] if self.mode else ["host", "bridge"]):
            if self._run(n, mode):
                if self.mode != mode:
                    say(f"  балансировщик: nginx в контейнере, сеть {mode}")
                self.mode = mode
                return
        self.stop()
        sys.exit("балансировщик nginx не ответил ни в сети хоста, ни через шлюз хоста (app-host)")

    def stop(self):
        subprocess.run(["docker", "rm", "-f", LB_NAME], capture_output=True)

    def split(self, since, until):
        """Сколько ответов дал каждый экземпляр за окно ступени (по журналу nginx)."""
        r = subprocess.run(["docker", "logs", "--since", str(int(since) - 1), LB_NAME],
                           capture_output=True, text=True)
        by, codes = {}, {}
        for line in r.stdout.splitlines():
            m = re.match(r"^(\d+\.\d+) (\S+) (\d{3}) ", line)
            if not m or not (since <= float(m.group(1)) <= until + 1):
                continue
            port = m.group(2).rsplit(":", 1)[-1]
            by[port] = by.get(port, 0) + 1
            if m.group(3) >= "500":
                codes[port] = codes.get(port, 0) + 1
        return {"by_instance": by, "errors_5xx_by_instance": codes}


# ---------- ресурсы ----------

class Monitor(ra.Monitor):
    """Раз в секунду: процессор каждого экземпляра, обработчика, nginx и базы, соединения с базой."""
    COLS = ["ts", "app_cpu"] + [f"cpu_{p}" for p in PORTS] + ["worker_cpu", "lb_cpu", "db_cpu",
                                                               "conn_total", "conn_active", "conn_idle_tx"]

    def __init__(self, path, cid):
        super().__init__(path, cid)
        self.rows = []
        self.lb_stat = (None, 0.0)

    def lb_reader(self):
        while not self.stop_flag.is_set():
            try:
                p = subprocess.Popen(["docker", "stats", "--format", "{{.CPUPerc}}", LB_NAME],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                for line in p.stdout:
                    m = re.match(r"([\d.]+)%", ra._ANSI.sub("", line).strip())
                    if m:
                        self.lb_stat = (float(m.group(1)), time.time())
                    if self.stop_flag.is_set():
                        p.terminate()
                        break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)

    def run(self):
        if self.cid:
            threading.Thread(target=self.docker_reader, daemon=True).start()
        threading.Thread(target=self.lb_reader, daemon=True).start()
        new = not self.path.exists()
        holder, prev, prev_t = {}, {}, time.time()
        with open(self.path, "a", encoding="utf-8") as f:
            if new:
                f.write(",".join(self.COLS) + "\n")
            while not self.stop_flag.wait(self.interval):
                now = time.time()
                tab = ra.proc_table()
                dt = now - prev_t
                cpu_of = {}
                total = 0.0
                for port in PORTS:      # процесс uvicorn экземпляра по номеру порта в командной строке
                    pids = {p for p, (_pp, _c, cmd, _t, _r) in tab.items()
                            if ra.APP_MARK in cmd and "uvicorn" in cmd and f"--port {port}" in cmd}
                    v = sum(tab[p][3] - prev.get(p, tab[p][3]) for p in pids) * 100.0 / ra.CLK / dt
                    cpu_of[port] = round(v, 1) if pids else None
                    total += v
                wp = d3.worker_pids(tab)
                wv = sum(tab[p][3] - prev.get(p, tab[p][3]) for p in wp) * 100.0 / ra.CLK / dt
                prev = {p: tab[p][3] for p in tab}
                prev_t = now
                dcpu, _dmem, dts = self.db_stat
                lcpu, lts = self.lb_stat
                ct, ca, ci = self.conns(holder)
                row = {"ts": round(now, 2), "app_cpu": round(total, 1), **{f"cpu_{p}": cpu_of[p] for p in PORTS},
                       "worker_cpu": round(wv, 1) if wp else None,
                       "lb_cpu": lcpu if now - lts < 5 else None, "db_cpu": dcpu if now - dts < 5 else None,
                       "conn_total": ct, "conn_active": ca, "conn_idle_tx": ci}
                self.latest = row
                self.rows.append(row)
                f.write(",".join("" if row[c] is None else str(row[c]) for c in self.COLS) + "\n")
                f.flush()

    def window(self, t0, t1):
        rows = [r for r in self.rows if t0 <= r["ts"] <= t1]
        out = {}
        for c in self.COLS[1:]:
            vals = [r[c] for r in rows if r.get(c) is not None]
            if vals:
                out[c] = {"median": round(statistics.median(vals), 1), "max": round(max(vals), 1)}
        return out


# ---------- испытание ----------

def run_config(n, inst, svc, lb, mon, k6):
    key = str(n)
    say(f"\n=== {n} экземпляр(а) за балансировщиком ===")
    status(f"{n} экз.: наполнение базы")
    for i in inst:
        i.stop()
    svc.stop_worker()
    d3.fresh_data(svc)
    for i in inst[:n]:
        i.start(f"n{n}")
    svc.start_worker(f"n{n}")
    lb.start(n)
    warm([f"http://127.0.0.1:{p}" for p in PORTS[:n]] + [LB_URL])
    mon.wait_idle(30)
    rows = []
    for rate in RATES:
        status(f"{n} экз.: ступень {rate} з/с")
        say(f"\n  ступень {rate} з/с ...")
        r = ra.run_k6(k6, "mixed", rate, ra.MIXED_DURATION, f"mixed-n{n}-{rate}", timeout=120)
        r["instances"] = n
        r["resources"] = mon.window(r["t_start"], r["t_end"])
        r.update(lb.split(r["t_start"], r["t_end"]))
        r["queue_after"] = d3.queue_depth()
        idle = mon.wait_idle()
        r["restarted_after"] = not idle
        if not idle:                        # как в третьем задании: зависший сервис — заново
            for i in inst[:n]:
                i.start(f"n{n}-after-{rate}")
            warm([f"http://127.0.0.1:{p}" for p in PORTS[:n]])
            mon.wait_idle(30)
        rows.append(r)
        res = r["resources"]
        say("  " + ra.stage_line(r))
        say("    по экземплярам: " + ", ".join(f"{p}: {c}" for p, c in sorted(r["by_instance"].items())) +
            " | процессор: " + ", ".join(f"{p} {res.get('cpu_' + str(p), {}).get('median', '—')} %" for p in PORTS[:n]) +
            f", база {res.get('db_cpu', {}).get('median', '—')} %, nginx {res.get('lb_cpu', {}).get('median', '—')} %")
        st = d3.state()
        sc = st.get("scale") or {}
        sc[key] = rows
        d3.put("scale", sc)
        if not r["passed"] and len(rows) >= 2 and not rows[-2]["passed"]:
            break                           # две ступени подряд за порогом — выше не идём
    for i in inst:
        i.stop()
    svc.stop_worker()
    ra.table(f"{n} экз.:", rows)
    return rows


def env_info(k6):
    d3.env_info(k6)
    st = d3.state()
    st["env"]["nginx"] = ra.out(["docker", "run", "--rm", NGINX_IMAGE, "nginx", "-v"]) or \
        subprocess.run(["docker", "run", "--rm", NGINX_IMAGE, "nginx", "-v"], capture_output=True, text=True).stderr.strip()
    st["env"]["ports"] = {"instances": PORTS, "lb": LB_PORT}
    d3.put("env", st["env"])


def pack():
    z = ROOT / "scale-results.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as f:
        for p in sorted(RES.rglob("*")):
            if p.is_file():
                f.write(p, p.relative_to(RES.parent))
    say(f"\nрезультаты упакованы: {z} ({z.stat().st_size // 1024} КБ)")
    d = d3.downloads()
    if d:
        shutil.copy(z, d / z.name)
        say(f"копия в «Загрузках»: {z.name}")


def main():
    RES.mkdir(parents=True, exist_ok=True)
    # зависимости уже стоят после третьего задания; без сети установка просто пропускается
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", str(ROOT / "requirements.txt")],
                   capture_output=True, timeout=120)
    status("начало прогона: масштабирование")
    say("образ балансировщика ...")
    have = subprocess.run(["docker", "image", "inspect", NGINX_IMAGE], capture_output=True).returncode == 0
    for _ in range(0 if have else 3):
        if subprocess.run(["docker", "pull", "-q", NGINX_IMAGE]).returncode == 0:
            break
        time.sleep(5)
    k6 = ra.find_k6()
    ra.ensure_db()
    d3.ensure_broker()
    kill_strays()
    inst = [Instance(p) for p in PORTS]
    svc = d3.Service()
    lb = Balancer()
    mon = Monitor(RES / "resources.csv", ra.container_id())
    mon.start()
    t = time.time()
    try:
        ra.seed()
        env_info(k6)
        say("\n=== Тесты контракта (итоговая версия) ===")
        d3.phase_tests(("final",))
        ra.BASE = LB_URL                     # k6 ходит только через балансировщик
        for n in (1, 2):
            if str(n) in (d3.state().get("scale") or {}) and "--again" not in sys.argv:
                say(f"  {n} экз.: уже выполнено, пропускаю")
                continue
            run_config(n, inst, svc, lb, mon, k6)
    except SystemExit as e:
        status(f"ОСТАНОВКА: {e}")
        raise
    except Exception as e:  # noqa: BLE001
        import traceback
        status(f"ОШИБКА: {type(e).__name__}: {e}")
        status(traceback.format_exc().replace("\n", " | ")[-1500:])
        lb.dump("nginx-error.log")
        raise
    finally:
        for i in inst:
            i.stop()
        svc.stop()
        lb.stop()
        mon.stop()
    sc = d3.state().get("scale") or {}
    say("\n=== Итог: последняя ступень, выдержавшая порог ===")
    for n in ("1", "2"):
        ok = [r["rate"] for r in sc.get(n, []) if r["passed"]]
        say(f"  {n} экз.: {max(ok) if ok else '—'} з/с")
    say(f"\nвсего времени: {(time.time() - t) / 60:.1f} мин")
    pack()
    status("ГОТОВО")


if __name__ == "__main__":
    main()
