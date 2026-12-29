"""Общая база (Supabase): отчёты пользователей → разработчику, база знаний → всем.

Настройка программы — data/sync.json: {"url": "https://xxxx.supabase.co", "key": "<anon public key>"}.
Ключ разработчика (service_role) хранится ТОЛЬКО вне папки программы: %APPDATA%\\SubaruDiag\\dev.json,
чтобы не уйти к людям вместе с программой.
"""
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

def _read_version():
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "version.json"), encoding="utf-8") as f:
            return str(json.load(f).get("version", "0"))
    except Exception:
        return "0"


APP_VERSION = _read_version()


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def dev_key_path():
    root = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(root, "SubaruDiag", "dev.json")


class SyncError(Exception):
    pass


class Sync:
    def __init__(self, base, log):
        self.base = base
        self.data = os.path.join(base, "data")
        self.outbox = os.path.join(self.data, "outbox")
        os.makedirs(self.outbox, exist_ok=True)
        self.log = log
        self.lock = threading.Lock()
        self.last_error = None
        self.last_sent = None
        s = self.settings()
        if not s.get("install_id"):
            s["install_id"] = uuid.uuid4().hex
            self.save_settings(s)
        threading.Thread(target=self._loop, daemon=True).start()

    # ---------- настройки ----------
    def config(self):
        return _load(os.path.join(self.data, "sync.json"), {})

    def configured(self):
        c = self.config()
        return bool(c.get("url") and c.get("key"))

    def settings(self):
        return _load(os.path.join(self.data, "settings.json"), {})

    def save_settings(self, s):
        _save(os.path.join(self.data, "settings.json"), s)

    def consent(self):
        return self.settings().get("sync_enabled")   # None = ещё не спрашивали

    def set_consent(self, on):
        s = self.settings()
        s["sync_enabled"] = bool(on)
        self.save_settings(s)

    def set_config(self, url, key):
        url = url.strip().rstrip("/")
        if url and not url.startswith("https://"):
            raise SyncError("Адрес должен начинаться с https://")
        _save(os.path.join(self.data, "sync.json"), {"url": url, "key": key.strip()})

    def dev_key(self):
        return _load(dev_key_path(), {}).get("key")

    def set_dev_key(self, key):
        path = dev_key_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _save(path, {"key": key.strip()})

    def status(self):
        return {"configured": self.configured(), "consent": self.consent(),
                "url": self.config().get("url", ""), "pending": len(self._pending()),
                "last_error": self.last_error, "last_sent": self.last_sent,
                "developer": bool(self.dev_key()), "install_id": self.settings().get("install_id")}

    # ---------- HTTP ----------
    def _http(self, method, path, body=None, key=None, prefer=None, timeout=20):
        c = self.config()
        if not (c.get("url") and c.get("key")):
            raise SyncError("Общая база не настроена")
        key = key or c["key"]
        headers = {"apikey": key, "Content-Type": "application/json",
                   "Accept": "application/json", "User-Agent": "SubaruDiag/" + APP_VERSION}
        if not key.startswith("sb_"):
            # старые ключи (JWT) нужно дублировать в Authorization; новые sb_... — только в apikey
            headers["Authorization"] = "Bearer " + key
        if prefer:
            headers["Prefer"] = prefer
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(c["url"] + "/rest/v1/" + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise SyncError("Сервер ответил %s: %s" % (e.code, detail))
        except Exception as e:
            raise SyncError("Нет связи с базой: %s" % e)

    # ---------- очередь отправки (работает и без интернета) ----------
    def _pending(self):
        try:
            return sorted(f for f in os.listdir(self.outbox) if f.endswith(".json"))
        except OSError:
            return []

    def enqueue(self, table, row):
        name = "%d_%s_%s.json" % (int(time.time() * 1000), table, uuid.uuid4().hex[:6])
        _save(os.path.join(self.outbox, name), {"table": table, "row": row})
        threading.Thread(target=self.flush, daemon=True).start()

    def flush(self):
        if not self.configured():
            return
        with self.lock:
            for name in self._pending():
                path = os.path.join(self.outbox, name)
                item = _load(path, None)
                if not item:
                    os.remove(path)
                    continue
                try:
                    self._http("POST", item["table"], item["row"], prefer="return=minimal")
                except SyncError as e:
                    self.last_error = str(e)
                    if "Сервер ответил 4" in str(e) and "401" not in str(e) and "403" not in str(e):
                        os.replace(path, path + ".rejected")   # плохие данные не блокируют очередь
                        continue
                    return
                os.remove(path)
                self.last_error = None
                self.last_sent = time.strftime("%Y-%m-%d %H:%M:%S")

    def _loop(self):
        while True:
            time.sleep(120)
            if self._pending() and self.consent():
                try:
                    self.flush()
                except Exception:
                    pass

    # ---------- что отправляем ----------
    def scan_row(self, result, adapter):
        vin = result.get("vin") or ""
        modules = []
        for m in result["modules"]:
            modules.append({
                "id": m["id"], "name": m["name"], "protocol": m["protocol"], "ecu_id": m.get("ecu_id"),
                "codes": [{"code": c["code"], "kind": c["kind"], "source": c.get("source"),
                           "known": c.get("known")} for c in m["codes"]],
            })
        return {
            "install_id": self.settings()["install_id"],
            "car_id": hashlib.sha256(("subarudiag:" + vin).encode()).hexdigest()[:32] if vin else None,
            "vin_model": (vin[:11] + "******") if len(vin) == 17 else None,
            "app_version": APP_VERSION,
            "adapter": (adapter or "")[:160],
            "voltage": result.get("voltage"),
            "total_codes": result.get("total_codes"),
            "unknown_codes": sorted({c["code"] for m in result["modules"] for c in m["codes"]
                                     if not c.get("known") or c.get("en_only")}),
            "modules": modules,
        }

    def send_scan(self, result, adapter):
        if self.configured() and self.consent():
            self.enqueue("scans", self.scan_row(result, adapter))

    def send_log(self, log_path, note):
        if not self.configured():
            raise SyncError("Общая база не настроена")
        with open(log_path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if len(text) > 790000:
            text = "...(начало обрезано)...\n" + text[-790000:]
        self.enqueue("logs", {"install_id": self.settings()["install_id"], "note": (note or "")[:2000],
                              "log": text})
        return {"ok": True, "pending": len(self._pending())}

    def send_feedback(self, message, contact):
        if not self.configured():
            raise SyncError("Общая база не настроена")
        if not message.strip():
            raise SyncError("Напишите сообщение")
        self.enqueue("feedback", {"install_id": self.settings()["install_id"],
                                  "message": message.strip()[:4000], "contact": (contact or "")[:200]})
        return {"ok": True}

    def send_fix(self, code, text, model):
        if not self.configured():
            raise SyncError("Общая база не настроена")
        text = " ".join((text or "").split())
        if not 3 <= len(text) <= 200:
            raise SyncError("Опишите коротко, что помогло (от 3 до 200 символов)")
        self.enqueue("fixes", {"install_id": self.settings()["install_id"], "app_version": APP_VERSION,
                               "code": code.upper()[:12], "model": (model or "")[:80], "fix": text})
        return {"ok": True}

    def fixes_for(self, code):
        if getattr(self, "_fixes", None) is None:
            self._fixes = _load(os.path.join(self.data, "kb_fixes.json"), {})
        return self._fixes.get(code.split("-")[0].upper(), [])[:3]

    # ---------- общая база знаний (читают все) ----------
    def pull_kb(self):
        mods = self._http("GET", "kb_modules?select=module_id,name")
        codes = self._http("GET", "kb_codes?select=code,title,severity,checks")
        _save(os.path.join(self.data, "kb_modules.json"), {m["module_id"].upper(): m["name"] for m in mods})
        _save(os.path.join(self.data, "kb_codes.json"),
              {c["code"].upper(): {"title": c["title"], "severity": c["severity"], "checks": c["checks"] or []}
               for c in codes})
        nfix = 0
        try:        # таблицы может ещё не быть в старой базе — это не ошибка
            rows = self._http("GET", "fixes_summary?select=code,fix,votes&order=votes.desc")
            fixes = {}
            for r in rows:
                fixes.setdefault(r["code"].upper(), []).append({"fix": r["fix"], "votes": r["votes"]})
            _save(os.path.join(self.data, "kb_fixes.json"), fixes)
            self._fixes, nfix = fixes, len(rows)
        except Exception:
            pass
        return "Общая база знаний: блоков %d, расшифровок %d, ремонтов %d" % (len(mods), len(codes), nfix)

    # ---------- разработчик ----------
    def _dev(self, method, path, body=None, prefer=None):
        key = self.dev_key()
        if not key:
            raise SyncError("Ключ разработчика не задан")
        return self._http(method, path, body, key=key, prefer=prefer)

    def dev_overview(self):
        return {
            "scans": self._dev("GET", "scans?select=id,created_at,install_id,car_id,vin_model,app_version,adapter,"
                                      "voltage,total_codes,unknown_codes,modules&order=created_at.desc&limit=50"),
            "unknown": self._dev("GET", "unknown_codes_summary?limit=100"),
            "modules": self._dev("GET", "modules_summary?limit=200"),
            "feedback": self._dev("GET", "feedback?select=*&order=created_at.desc&limit=50"),
            "logs": self._dev("GET", "logs?select=id,created_at,install_id,note&order=created_at.desc&limit=50"),
            "stats": {
                "users": len({s["install_id"] for s in self._dev("GET", "scans?select=install_id&limit=10000")}),
            },
        }

    def dev_log(self, log_id):
        rows = self._dev("GET", "logs?select=log&id=eq.%d" % int(log_id))
        if not rows:
            raise SyncError("Журнал не найден")
        return rows[0]["log"]

    def dev_publish_module(self, module_id, name):
        if not name.strip():
            raise SyncError("Пустое название")
        self._dev("POST", "kb_modules", {"module_id": module_id.upper(), "name": name.strip()},
                  prefer="resolution=merge-duplicates,return=minimal")
        return {"ok": True}

    def dev_publish_code(self, code, title, severity, checks):
        if not title.strip():
            raise SyncError("Пустое описание")
        if severity not in ("high", "medium", "low"):
            severity = "medium"
        checks = [c.strip() for c in checks if c.strip()][:10]
        self._dev("POST", "kb_codes", {"code": code.upper(), "title": title.strip(), "severity": severity,
                                       "checks": checks},
                  prefer="resolution=merge-duplicates,return=minimal")
        return {"ok": True}
