"""SubaruDiag — запуск. Открывает окно программы: http://127.0.0.1:8750

  python main.py          — открыть в браузере
  pythonw main.py --app   — как приложение: отдельное окно, закрывается вместе с окном
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "lib"))

# pythonw.exe не имеет консоли — пишем вывод в файл, чтобы print не ломал программу
if sys.stdout is None or sys.stderr is None:
    os.makedirs(os.path.join(BASE, "logs"), exist_ok=True)
    sys.stdout = sys.stderr = open(os.path.join(BASE, "logs", "console.txt"), "a", encoding="utf-8")

from diag.app import App  # noqa: E402

app = App(BASE)
PORT = 8750


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def _trusted(self):
        """Команды принимаются только от окна самой программы: чужой сайт в браузере
        не должен иметь возможности стереть ошибки, включить механизм или подменить обновление."""
        ok_hosts = ("127.0.0.1", "localhost")
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        origin = self.headers.get("Origin")
        if host not in ok_hosts or (origin and urlparse(origin).hostname not in ok_hosts):
            self._send(403, {"error": "Запрос отклонён: он пришёл не из окна программы"})
            return False
        return True

    def _run(self, fn):
        try:
            self._send(200, fn())
        except Exception as e:
            app.log.log("ERR", str(e))
            self._send(400, {"error": str(e)})

    def do_GET(self):
        if not self._trusted():
            return
        url = urlparse(self.path)
        q = parse_qs(url.query)
        app.last_ping = time.time()
        if url.path in ("/", "/index.html"):
            with open(os.path.join(BASE, "web", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/icon.png":
            with open(os.path.join(BASE, "web", "icon.png"), "rb") as f:
                return self._send(200, f.read(), "image/png")
        routes = {
            "/api/ping": lambda: {"ok": True},
            "/api/devices": app.devices,
            "/api/status": app.status,
            "/api/scan": lambda: app.scan_state,
            "/api/live": lambda: app.live(q.get("ssm", ["1"])[0] == "1"),
            "/api/update/info": app.update_info,
            "/api/update/check": lambda: app.update_check(q.get("force", ["0"])[0] == "1"),
            "/api/service": lambda: app.service_info(q.get("module", ["7E0"])[0]),
            "/api/service/status": app.actuator_status,
            "/api/sync": app.sync_status,
            "/api/dev": app.sync.dev_overview,
            "/api/rom": app.rom_state,
            "/api/history": app.history,
            "/api/health": app.health,
            "/api/accel": app.accel_status,
            "/api/history/get": lambda: app.history_get(q.get("file", [""])[0]),
            "/api/rom/read": app.rom_read_status,
            "/api/rom/table": lambda: app.rom_table(q.get("name", [""])[0]),
            "/api/log": lambda: {"lines": app.log.tail(int(q.get("tail", ["300"])[0])),
                                 "file": os.path.basename(app.log.path)},
        }
        if url.path in routes:
            return self._run(routes[url.path])
        if url.path == "/api/dev/log":
            try:
                text = app.sync.dev_log(int(q.get("id", ["0"])[0]))
            except Exception as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8",
                              {"Content-Disposition": "attachment; filename=log_%s.txt" % q.get("id", ["0"])[0]})
        if url.path == "/api/rom/read/file":
            try:
                data, name = app.rom_read_file()
            except Exception as e:
                return self._send(400, {"error": str(e)})
            from urllib.parse import quote
            return self._send(200, data, "application/octet-stream",
                              {"Content-Disposition": "attachment; filename*=UTF-8''%s" % quote(name),
                               "X-Rom-Name": quote(name)})
        if url.path == "/api/rom/save":
            try:
                data, name = app.rom_build()
            except Exception as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, data, "application/octet-stream",
                              {"Content-Disposition": "attachment; filename=%s" % name, "X-Rom-Name": name})
        if url.path == "/api/log/download":
            with open(app.log.path, "rb") as f:
                return self._send(200, f.read(), "text/plain; charset=utf-8",
                                  {"Content-Disposition": "attachment; filename=%s" %
                                   os.path.basename(app.log.path)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._trusted():
            return
        url = urlparse(self.path)
        try:
            body = self._body()
        except Exception:
            return self._send(400, {"error": "Неверный запрос"})
        app.last_ping = time.time()
        routes = {
            "/api/connect": lambda: app.connect(body.get("device", "sim")),
            "/api/disconnect": lambda: (app.disconnect(), app.status())[1],
            "/api/scan": app.start_scan,
            "/api/clear": lambda: app.clear(body["module"]),
            "/api/ssm_clear": lambda: app.ssm_clear_memory(body["module"]),
            "/api/name": lambda: app.set_name(body["module"], body["name"]),
            "/api/update/defs": app.update_defs,
            "/api/update/app": app.update_app,
            "/api/update/source": lambda: app.set_app_source(body.get("url", "")),
            "/api/update/repo": lambda: app.set_repo(body.get("repo", ""), body.get("branch", "main")),
            "/api/restart": schedule_restart,
            "/api/closing": lambda: CLOSING.update(at=time.time()) or {"ok": True},
            "/api/service/adjust": lambda: app.adjustment_set(body["module"], body["index"], body["raw"]),
            "/api/service/restore": lambda: app.adjustment_restore(body["module"], body["index"]),
            "/api/service/start": lambda: app.actuator_start(body["module"], body["index"], body.get("seconds", 10)),
            "/api/service/stop": app.actuator_stop,
            "/api/sim": lambda: app.sim_set(body.get("engine"), body.get("test_mode")),
            "/api/sync/consent": lambda: app.sync_consent(bool(body.get("on"))),
            "/api/sync/config": lambda: app.sync_config(body.get("url"), body.get("key"), body.get("dev_key")),
            "/api/sync/log": lambda: app.sync_send_log(body.get("note", "")),
            "/api/sync/feedback": lambda: app.sync.send_feedback(body.get("message", ""), body.get("contact", "")),
            "/api/dev/module": lambda: app.sync.dev_publish_module(body["module"], body.get("name", "")),
            "/api/dev/code": lambda: app.sync.dev_publish_code(body["code"], body.get("title", ""),
                                                               body.get("severity", "medium"),
                                                               body.get("checks", [])),
            "/api/share": app.make_share_zip,
            "/api/accel/start": app.accel_start,
            "/api/accel/stop": app.accel_stop,
            "/api/fix": lambda: app.send_fix(body["code"], body.get("text", "")),
            "/api/rom/open": lambda: app.rom_open(body.get("name", ""), body.get("data", "")),
            "/api/rom/compare": lambda: app.rom_compare(body.get("name", ""), body.get("data")),
            "/api/rom/read/start": app.rom_read_start,
            "/api/rom/read/stop": app.rom_read_stop,
            "/api/rom/def": lambda: app.rom_use_def(body["xmlid"]),
            "/api/rom/reload": app.rom_reload_defs,
            "/api/rom/set": lambda: app.rom_set(body["name"], body.get("target", "data"), body.get("cells", []),
                                                body.get("op", "set"), body.get("value")),
            "/api/rom/revert": lambda: app.rom_revert(body.get("name")),
        }
        if url.path in routes:
            return self._run(routes[url.path])
        self._send(404, {"error": "not found"})


RESTART = {"wanted": False}
SERVER = {}


def schedule_restart():
    """Перезапуск после обновления: новый процесс займёт тот же порт, окно просто обновит страницу."""
    RESTART["wanted"] = True
    threading.Timer(0.5, lambda: SERVER["s"].shutdown()).start()
    return {"ok": True}


def find_app_browser():
    """Edge или Chrome в режиме приложения (окно без вкладок и адресной строки)."""
    cands = []
    for env in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        root = os.environ.get(env)
        if root:
            cands += [os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                      os.path.join(root, "Google", "Chrome", "Application", "chrome.exe")]
    for c in cands:
        if os.path.exists(c):
            return c
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("google-chrome")


def open_window(url, app_mode):
    if app_mode:
        exe = find_app_browser()
        if exe:
            # профиль окна — отдельно от папки программы, чтобы не попадал в архивы и обновления
            profile = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.dirname(BASE), "SubaruDiag-window")
            os.makedirs(profile, exist_ok=True)
            # флаги экономят память и процессор на слабых компьютерах
            subprocess.Popen([exe, "--app=" + url, "--user-data-dir=" + profile,
                              "--window-size=1280,820", "--no-first-run", "--no-default-browser-check",
                              "--disable-extensions", "--disable-sync", "--disable-background-networking",
                              "--disable-component-update", "--disable-default-apps", "--no-pings",
                              "--renderer-process-limit=1", "--disk-cache-size=10000000",
                              "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                              "--disable-backgrounding-occluded-windows"])
            return
    webbrowser.open(url)


CLOSING = {"at": None}


def watchdog(server):
    """В режиме приложения выключаемся, когда окно закрыто.

    Окно при закрытии само сообщает об этом (/api/closing). Свёрнутое окно браузер «усыпляет»
    и опрашивает редко, поэтому без такого сигнала ждём долго — 15 минут, а не секунды.
    """
    started = time.time()
    while True:
        time.sleep(2)
        now = time.time()
        last = app.last_ping
        busy = app.scan_state.get("running")
        closing = CLOSING["at"]
        if closing and now - closing > 6 and (last is None or last <= closing) and not busy:
            break            # окно закрыли и не открыли заново (обновление страницы сразу пингует)
        if last is None and now - started > 300:
            break
        if last is not None and now - last > 900 and not busy:
            break
    app.disconnect()
    server.shutdown()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--app", action="store_true", help="отдельное окно; программа закрывается вместе с ним")
    ap.add_argument("--restarted", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    url = "http://127.0.0.1:%d" % args.port
    server = None
    for _ in range(40 if args.restarted else 1):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
            break
        except OSError:
            time.sleep(0.25)
    if server is None:
        # программа уже запущена — просто показываем окно
        if not args.restarted:
            open_window(url, args.app)
        return
    SERVER["s"] = server
    print("SubaruDiag запущен: %s" % url)
    if not args.no_browser and not args.restarted:
        threading.Timer(0.5, lambda: open_window(url, args.app)).start()
    if args.app:
        threading.Thread(target=watchdog, args=(server,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.disconnect()
        server.server_close()
        if RESTART["wanted"]:
            argv = [sys.executable, os.path.abspath(__file__), "--port", str(args.port), "--restarted"]
            if args.app:
                argv.append("--app")
            subprocess.Popen(argv, cwd=BASE)


if __name__ == "__main__":
    main()
