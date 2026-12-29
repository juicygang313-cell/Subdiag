"""Логика программы: подключение, сканирование блоков, ошибки, датчики, обучение, обновления."""
import json
import os
import threading
import time

import base64

import re

from . import dtc_db, obd, service, updater, vin as vin_db
from .rom import DefLibrary, Rom, RomError
from .romread import RomReader
from .elm327 import ELMTransport, list_ports
from .op2cdc import OP2CdcTransport, list_ports as op2_ports
from .j2534 import MAX_FILTERS, J2534Transport, list_devices, python_bits
from .logger import SessionLog
from .simulator import SimTransport
from .ssm import SSMClient, read_dtcs
from .ssm_defs import SSMDefs
from .ssm_names_ru import UNITS_RU
from .sync import Sync, SyncError

OBD_PAIRS = [(0x7E0 + i, 0x7E8 + i) for i in range(8)]
FUNCTIONAL = 0x7DF
SSM_UNITS = {0x7E0: "Двигатель", 0x7E1: "АКПП"}


def scan_candidates():
    """Все 11-битные адреса диагностики 0x700–0x7F7 (ответ = запрос + 8)."""
    out = []
    for tx in range(0x700, 0x7F8):
        if 0x7D8 <= tx <= 0x7DF or 0x7E8 <= tx <= 0x7EF:
            continue
        out.append((tx, tx + 8))
    return out


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


class App:
    def __init__(self, base_dir):
        self.base = base_dir
        self.data = os.path.join(base_dir, "data")
        self.lock = threading.RLock()
        self.log = SessionLog(os.path.join(base_dir, "logs"))
        self.reports = os.path.join(base_dir, "reports")
        os.makedirs(self.reports, exist_ok=True)
        from .logger import cleanup
        cleanup(self.reports, "scan_", 200)
        dtc_db.load_custom(os.path.join(self.data, "dtc_custom.json"))
        dtc_db.load_kb(os.path.join(self.data, "kb_codes.json"))
        self.sync = Sync(base_dir, self.log)
        self.defs = SSMDefs()
        self.reload_defs()
        self.t = None
        self.device_name = None
        self.ecu_pids = {}
        self.single_only = set()
        self.ssm = {}           # tx -> {client, params, switches, kline}
        self.last_scan = None
        self.scan_state = {"running": False, "step": "", "progress": 0, "result": None, "error": None}
        self.vin = None
        self.last_ping = None
        self.act = None          # активный тест механизма: {tx, item, stop, thread, until}

    def reload_defs(self):
        try:
            ok = self.defs.load(os.path.join(self.data, "romraider"))
            self.log.log("INFO", "База RomRaider: %s" % (self.defs.file if ok else "не найдена"))
        except Exception as e:
            self.log.log("ERR", "База RomRaider не читается: %s" % e)

    # ---------- имена блоков ----------
    def module_names(self):
        names = {k.upper(): v for k, v in _load_json(os.path.join(self.data, "kb_modules.json"), {}).items()}
        names.update({k.upper(): v for k, v in _load_json(os.path.join(self.data, "modules.json"), {}).items()
                      if not k.startswith("_")})
        if isinstance(self.t, SimTransport):
            for k, v in self.t.known_names().items():
                names.setdefault(k, v)
        return names

    def name_of(self, tx):
        return self.module_names().get("%03X" % tx, "Блок 0x%03X (имя не задано)" % tx)

    def set_name(self, module_id, name):
        path = os.path.join(self.data, "modules.json")
        d = _load_json(path, {})
        d[module_id.upper()] = name.strip()
        _save_json(path, d)
        return {"ok": True}

    # ---------- подключение ----------
    def devices(self):
        devs = [{"id": "sim", "name": "Симулятор (без машины)"}]
        devs += op2_ports()
        devs += list_devices()
        devs += list_ports()
        return {"devices": devs, "python_bits": python_bits()}

    def connect(self, dev_id):
        with self.lock:
            self.disconnect()
            opened = False
            if dev_id == "sim":
                t = SimTransport(on_frame=self.log.frame)
            elif dev_id.startswith("op2:"):
                t = OP2CdcTransport(dev_id, on_frame=self.log.frame)
            elif dev_id.startswith("com:"):
                # Любой COM-порт сначала пробуем как OpenPort 2.0 (клоны бывают с другим кодом
                # устройства), если не отозвался — как ELM327.
                t = OP2CdcTransport("op2:" + dev_id.split(":", 1)[1], on_frame=self.log.frame)
                try:
                    t.open()
                except Exception as e:
                    self.log.log("INFO", "%s не OpenPort (%s), пробую ELM327" % (dev_id, e))
                    try:
                        t.close()
                    except Exception:
                        pass
                    t = ELMTransport(dev_id, on_frame=self.log.frame)
                    t.open()
                opened = True
            elif dev_id.startswith("tcp:"):
                t = ELMTransport(dev_id, on_frame=self.log.frame)
            else:
                t = J2534Transport(dev_id, on_frame=self.log.frame)
            self.log.log("INFO", "Подключение: %s" % dev_id)
            if not opened:
                t.open()
            self.t = t
            self.last_dev, self.lost = dev_id, False
            self.device_name = getattr(t, "name", dev_id)
            self.ecu_pids, self.single_only, self.vin, self.ssm = {}, set(), None, {}
            return self.status()

    def disconnect(self):
        self.actuator_stop()
        self.lost = False
        with self.lock:
            if self.t:
                try:
                    self.t.close()
                finally:
                    self.log.log("INFO", "Отключено")
            self.t = None

    def status(self):
        with self.lock:
            if self.t and getattr(self.t, "dead", False):      # кабель вынули — честно показываем «не подключён»
                try:
                    self.t.close()
                except Exception:
                    pass
                self.t = None
                self.lost = True
                self.log.log("INFO", "Связь с адаптером потеряна, отключено")
            volt = self.t.read_voltage() if self.t else None
        return {"connected": self.t is not None, "device": self.device_name, "voltage": volt,
                "lost": bool(getattr(self, "lost", False)), "last_device": getattr(self, "last_dev", None),
                "vin_info": vin_db.decode(self.vin),
                "vin": self.vin, "log": os.path.basename(self.log.path),
                "slow": bool(self.t and getattr(self.t, "max_payload", 4000) < 8),
                "defs": self.defs.file, "defs_version": self.defs.version}

    def _need(self):
        if not self.t:
            raise RuntimeError("Адаптер не подключён")

    def _req(self, pairs, tx, data, timeout=0.3):
        try:
            return self.t.request(pairs, tx, data, timeout)
        except Exception as e:
            if isinstance(e, OSError) or "Serial" in type(e).__name__:
                self.t.dead = True          # кабель вынули: статус покажет «не подключён»
            raise

    # ---------- OBD ----------
    def read_vin(self):
        for _, p in self._req(OBD_PAIRS, FUNCTIONAL, [0x09, 0x02], 0.6):
            if p and p[0] == 0x49:
                self.vin = obd.parse_vin(p)
                return self.vin
        return None

    def read_obd_codes(self):
        out = {}
        for sid, kind in ((0x03, "Сохранённая"), (0x07, "Ожидающая"), (0x0A, "Постоянная")):
            for rx, p in self._req(OBD_PAIRS, FUNCTIONAL, [sid], 0.5):
                if p and p[0] == sid + 0x40:
                    for code in obd.parse_obd_dtcs(p):
                        out.setdefault(rx, []).append({"code": code, "kind": kind, "source": "OBD"})
        return out

    def read_mil(self):
        info = {}
        for rx, p in self._req(OBD_PAIRS, FUNCTIONAL, [0x01, 0x01], 0.4):
            if len(p) >= 3 and p[0] == 0x41 and p[1] == 0x01:
                info[rx] = {"mil": bool(p[2] & 0x80), "count": p[2] & 0x7F}
        return info

    def read_readiness(self):
        """Готовность мониторов и счётчики «после сброса ошибок» (блок двигателя)."""
        pair, tx = [(0x7E0, 0x7E8)], 0x7E0
        res = self._req(pair, tx, [0x01, 0x01], 0.4)
        info = obd.parse_readiness(res[0][1]) if res else None
        if not info:
            return None
        extra = {}
        for pid, key in ((0x31, "km_since_clear"), (0x30, "warmups_since_clear"), (0x4E, "min_since_clear"),
                         (0x21, "km_with_mil")):
            r = self._req(pair, tx, [0x01, pid], 0.25)
            if r and len(r[0][1]) > 2 and r[0][1][0] == 0x41 and r[0][1][1] == pid:
                extra[key] = obd.decode_pid(pid, list(r[0][1][2:]))[1]
        info.update(extra)
        km, warm = extra.get("km_since_clear"), extra.get("warmups_since_clear")
        recent = (isinstance(km, (int, float)) and km < 100) or (isinstance(warm, (int, float)) and warm < 5)
        info["recently_cleared"] = bool(recent or (info["not_ready"] >= 2 and km is None and warm is None))
        return info

    def read_freeze(self):
        """Стоп-кадр: что показывали датчики в момент, когда блок записал ошибку."""
        pair, tx = [(0x7E0, 0x7E8)], 0x7E0
        res = self._req(pair, tx, [0x02, 0x02, 0x00], 0.4)
        if not res:
            return None
        p = res[0][1]
        if len(p) < 5 or p[0] != 0x42 or p[1] != 0x02 or (p[3] == 0 and p[4] == 0):
            return None
        code = obd.decode_dtc(p[3], p[4])
        pids = []
        for base in (0x00, 0x20, 0x40):
            r = self._req(pair, tx, [0x02, base, 0x00], 0.3)
            if not r or len(r[0][1]) < 7 or r[0][1][0] != 0x42:
                break
            got = obd.parse_supported([0x41, base] + list(r[0][1][3:7]), base)
            pids += got
            if base + 0x20 not in got:
                break
        items = []
        for pid in pids:
            if pid in (0x02,) or pid % 0x20 == 0 or pid not in obd.PIDS:
                continue
            r = self._req(pair, tx, [0x02, pid, 0x00], 0.3)
            if r and len(r[0][1]) > 3 and r[0][1][0] == 0x42 and r[0][1][1] == pid:
                name, value, unit = obd.decode_pid(pid, list(r[0][1][3:]))
                items.append({"name": name, "value": value, "unit": unit})
        return {"code": code, "title": dtc_db.lookup(code).get("title", ""), "items": items}

    def read_mode06(self):
        """Результаты самопроверок блока двигателя с запасом до порога (сервис 06)."""
        pair, tx = [(0x7E0, 0x7E8)], 0x7E0
        mids = []
        for base in (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0):
            r = self._req(pair, tx, [0x06, base], 0.4)
            if not r or len(r[0][1]) < 6 or r[0][1][0] != 0x46:
                break
            got = obd.parse_supported([0x41, base] + list(r[0][1][2:6]), base)
            mids += [m for m in got if m % 0x20]
            if base + 0x20 not in got:
                break
        tests = []
        for mid in mids[:40]:
            r = self._req(pair, tx, [0x06, mid], 0.4)
            if r:
                tests += obd.parse_mode06(r[0][1])
        if not tests:
            return None
        return {"tests": tests, "bad": sum(t["status"] == "bad" for t in tests),
                "warn": sum(t["status"] == "warn" for t in tests)}

    def read_module_vin(self, tx, rx):
        """VIN, записанный в самом блоке (UDS 22 F190) — чтобы заметить блок от другой машины."""
        try:
            r = self._req([(tx, rx)], tx, [0x22, 0xF1, 0x90], 0.4)
        except Exception:
            return None
        if r and len(r[0][1]) >= 20 and r[0][1][0] == 0x62:
            raw = bytes(r[0][1][3:20])
            if all(48 <= b < 91 for b in raw):
                return raw.decode("ascii")
        return None

    def _checkup(self, result):
        """Короткий вывод по машине — удобно при покупке."""
        items = []
        add = lambda level, text: items.append({"level": level, "text": text})
        mods = result["modules"]
        if any(m.get("mil") for m in mods):
            add("bad", "Горит лампа Check Engine.")
        safety = [m for m in mods if m["codes"] and re.search(r"подушк|srs|airbag|abs|vdc", m["name"], re.I)]
        for m in safety:
            add("bad", "Ошибки в системе безопасности: %s (%d)." % (m["name"], len(m["codes"])))
        power = sum(len(m["codes"]) for m in mods if m not in safety)
        if power:
            add("warn", "Ошибок в остальных блоках: %d — смотрите список ниже." % power)
        if any("Постоянная" in c.get("kind", "") for m in mods for c in m["codes"]):
            add("warn", "Есть «постоянные» коды: сканером их не стереть, блок уберёт их сам только после исправной поездки. "
                        "Значит, неисправность была недавно.")
        rd = result.get("readiness")
        if rd:
            if rd.get("recently_cleared"):
                add("bad", "Ошибки недавно стирали (или снимали аккумулятор): блок ещё не перепроверил системы.")
            elif rd.get("not_ready"):
                add("warn", "Не пройдено самопроверок: %d." % rd["not_ready"])
            else:
                add("ok", "Все самопроверки двигателя пройдены, ошибки давно не стирали.")
            km = rd.get("km_with_mil")
            if isinstance(km, (int, float)) and km > 0:
                add("warn", "С горящим Check Engine машина проехала %d км." % km)
        m6 = result.get("mode06")
        if m6:
            if m6["bad"]:
                add("bad", "Самопроверки (Mode 06): не пройдено %d." % m6["bad"])
            near = [t["name"] for t in m6["tests"] if t["status"] == "warn" and not t["misfire"]]
            if near:
                add("warn", "На грани порога: %s." % ", ".join(dict.fromkeys(near)))
            mis = [t["name"].split(": ")[-1] for t in m6["tests"] if t["misfire"] and t["status"] == "warn"]
            if mis:
                add("warn", "Блок считал пропуски зажигания: %s." % ", ".join(dict.fromkeys(mis)))
        vins = {m["id"]: m["vin"] for m in mods if m.get("vin")}
        other = sorted({v for v in vins.values() if result.get("vin") and v != result["vin"]})
        if other:
            add("bad", "VIN в блоках не совпадает с VIN двигателя (%s) — какой-то блок стоит от другой машины." % ", ".join(other))
        elif len(vins) >= 2:
            add("ok", "VIN совпадает в %d блоках." % len(vins))
        v = result.get("voltage")
        if isinstance(v, (int, float)) and 5 < v < 11.8:
            add("warn", "Низкое напряжение аккумулятора: %.1f В." % v)
        if not any(i["level"] != "ok" for i in items):
            add("ok", "Блоки не сообщают о неисправностях.")
        level = "bad" if any(i["level"] == "bad" for i in items) else \
            "warn" if any(i["level"] == "warn" for i in items) else "ok"
        order = {"bad": 0, "warn": 1, "ok": 2}
        return {"level": level, "items": sorted(items, key=lambda i: order[i["level"]])}

    # ---------- замер разгона ----------
    def accel_start(self):
        with self.lock:
            self._need()
            if self.scan_state["running"]:
                raise RuntimeError("Идёт сканирование")
            if getattr(self, "accel", None) and self.accel["state"] in ("wait_stop", "armed", "running"):
                return self.accel
            self.accel = {"state": "wait_stop", "speed": 0, "t60": None, "t100": None, "elapsed": 0.0, "error": None}
            if isinstance(self.t, SimTransport):
                self.t.car.launch_at = None
        threading.Thread(target=self._accel_loop, daemon=True).start()
        return self.accel

    def accel_stop(self):
        a = getattr(self, "accel", None)
        if a and a["state"] in ("wait_stop", "armed", "running"):
            a["state"] = "stopped"
        return a or {"state": "idle"}

    def accel_status(self):
        return getattr(self, "accel", None) or {"state": "idle"}

    def _accel_loop(self):
        a, pair = self.accel, [(0x7E0, 0x7E8)]
        start, prev, limit = None, None, time.time() + 180
        try:
            while a["state"] in ("wait_stop", "armed", "running"):
                if time.time() > limit or time.time() - self.last_ping > 8:
                    a["state"] = "stopped"
                    break
                with self.lock:
                    r = self._req(pair, 0x7E0, [0x01, 0x0D], 0.2)
                now = time.time()
                if not r or len(r[0][1]) < 3 or r[0][1][1] != 0x0D:
                    continue
                v = r[0][1][2]
                a["speed"] = v
                if a["state"] == "wait_stop":
                    if v == 0:
                        a["state"] = "armed"
                        if isinstance(self.t, SimTransport):
                            self.t.car.launch_at = now + 2
                elif a["state"] == "armed":
                    if v > 0:
                        start = (prev[0] + now) / 2 if prev else now
                        a["state"] = "running"
                if a["state"] == "running":
                    a["elapsed"] = round(now - start, 1)
                    for key, mark in (("t60", 60), ("t100", 100)):
                        if a[key] is None and v >= mark:
                            t = now
                            if prev and v > prev[1]:
                                t = prev[0] + (now - prev[0]) * (mark - prev[1]) / (v - prev[1])
                            a[key] = round(t - start, 1)
                    if a["t100"] is not None:
                        a["state"] = "done"
                    elif now - start > 60 or (v == 0 and now - start > 3):
                        a["state"] = "done" if a["t60"] else "stopped"
                prev = (now, v)
        except Exception as e:
            a["error"], a["state"] = str(e), "stopped"
        finally:
            if isinstance(self.t, SimTransport):
                self.t.car.launch_at = None

    # ---------- «здоровье» Subaru: главное на одном экране ----------
    HEALTH = [
        # (блок, pid, название, единицы, [(порог, уровень, пояснение)] по возрастанию, проверяются сверху вниз)
        ("7E0", "05", "Температура двигателя", [(108, "bad", "Перегрев! Остановитесь и проверьте охлаждение."),
                                                (104, "warn", "Выше нормы — следите за температурой."),
                                                (75, "ok", "Норма."), (-99, "info", "Двигатель ещё прогревается.")]),
        ("7E1-SSM", "P104", "Температура масла АКПП", [(125, "bad", "Перегрев коробки — остановитесь, дайте остыть."),
                                                        (110, "warn", "Горячо: не нагружайте коробку."),
                                                        (-99, "ok", "Норма.")]),
        ("7E0-SSM", "P122", "Температура масла двигателя", [(135, "bad", "Перегрев масла."), (125, "warn", "Высокая."),
                                                             (-99, "ok", "Норма.")]),
        ("7E0-SSM", "P23", "Коррекция зажигания по детонации", [(-2, "ok", "Детонации нет."),
                                                                (-5, "warn", "Блок убирает угол: возможна детонация, проверьте топливо и свечи."),
                                                                (-99, "bad", "Сильная детонация: плохое топливо, перегрев или неисправность.")]),
        ("7E0", "07", "Долгосрочная коррекция топлива, ряд 1", "trim"),
        ("7E0", "09", "Долгосрочная коррекция топлива, ряд 2", "trim"),
        ("7E0-SSM", "P17", "Напряжение бортсети", "volt"),
        ("7E1-SSM", "P97", "Включение полного привода (муфта)", "info"),
        ("7E1-SSM", "P96", "Блокировка гидротрансформатора", "info"),
    ]

    def health(self):
        data = self.live(True)
        vals = {(e["id"], v["pid"]): v for e in data["ecus"] for v in e["values"]}
        rpm = vals.get(("7E0", "0C"), {}).get("value")
        running = isinstance(rpm, (int, float)) and rpm > 400
        out = []
        for ecu, pid, name, rule in self.HEALTH:
            v = vals.get((ecu, pid))
            if not v or not isinstance(v["value"], (int, float)):
                continue
            x, level, hint = v["value"], "info", ""
            if rule == "trim":
                level, hint = ("ok", "Норма.") if abs(x) <= 8 else \
                    ("warn", "Смесь заметно корректируется: подсос воздуха, ДМРВ или топливо.") if abs(x) <= 15 else \
                    ("bad", "Коррекция на пределе: ищите подсос воздуха, проверяйте ДМРВ и давление топлива.")
            elif rule == "volt":
                if running:
                    level, hint = ("ok", "Зарядка в норме.") if 13.2 <= x <= 14.9 else \
                        ("warn", "Зарядка вне нормы (13,2–14,9 В): проверьте генератор и ремень.")
                else:
                    level, hint = ("ok", "Аккумулятор в норме.") if x >= 12.2 else \
                        ("warn", "Аккумулятор разряжен (ниже 12,2 В при заглушенном двигателе).")
            elif rule != "info":
                for limit, lv, text in rule:
                    if x >= limit:
                        level, hint = lv, text
                        break
            out.append({"name": name, "value": x, "unit": v["unit"], "level": level, "hint": hint})
        return {"items": out, "running": running, "time": data["time"]}

    # ---------- что помогло от ошибки (общая статистика ремонтов) ----------
    def send_fix(self, code, text):
        info = vin_db.decode(self.vin) or {}
        return self.sync.send_fix(code, text, info.get("model") or "")

    # ---------- UDS / KWP ----------
    def discover_modules(self, progress=None):
        cands = scan_candidates()
        if hasattr(self.t, "probe"):
            return self.t.probe(cands, progress=progress)
        found = []
        slow = getattr(self.t, "max_payload", 4000) < 8
        tmo = 0.1 if slow else 0.06
        batches = [cands[i:i + MAX_FILTERS] for i in range(0, len(cands), MAX_FILTERS)]
        for n, batch in enumerate(batches):
            if progress:
                progress(n / float(len(batches)))
            for tx, rx in batch:
                pairs = [(tx, rx)] if slow else batch
                res = self.t.request(pairs, tx, [0x3E, 0x00], tmo, expect=rx)
                if any(r == rx for r, _ in res):
                    found.append((tx, rx))
        return found

    def read_module_codes(self, tx, rx):
        pair = [(tx, rx)]
        res = self._req(pair, tx, [0x19, 0x02, 0xFF], 1.0)
        if res and res[0][1][:1] == b"\x59":
            p = res[0][1]
            codes = []
            for i in range(3, len(p) - 3, 4):
                status = p[i + 3]
                if not status & 0x0F:
                    continue
                code = obd.decode_dtc(p[i], p[i + 1])
                if p[i + 2]:
                    code += "-%02X" % p[i + 2]
                kind = "Активная" if status & 0x01 else "Сохранённая" if status & 0x08 else "Ожидающая"
                codes.append({"code": code, "kind": kind, "status": "0x%02X" % status, "source": "UDS"})
            return "UDS", codes
        res = self._req(pair, tx, [0x18, 0x00, 0xFF, 0x00], 1.0)
        if res and res[0][1][:1] == b"\x58":
            p = res[0][1]
            codes = []
            for i in range(2, len(p) - 2, 3):
                code = obd.decode_dtc(p[i], p[i + 1])
                if code != "P0000":
                    codes.append({"code": code, "kind": "Сохранённая", "status": "0x%02X" % p[i + 2],
                                  "source": "KWP"})
            return "KWP2000", codes
        res = self._req(pair, tx, [0x17, 0xFF, 0x00], 1.0)   # KWP «прочитать статус» — запасной вариант
        if res and res[0][1][:1] == b"\x57":
            p = res[0][1]
            codes = []
            for i in range(2, len(p) - 2, 3):
                code = obd.decode_dtc(p[i], p[i + 1])
                if code != "P0000":
                    codes.append({"code": code, "kind": "Сохранённая", "source": "KWP"})
            return "KWP2000", codes
        return "только OBD / не ответил", []

    # ---------- SSM ----------
    def ssm_connect(self, tx, kline=False):
        c = SSMClient(self.t, tx, tx + 8, kline=kline)
        try:
            if not c.init():
                return None
        except Exception as e:
            self.log.log("SSM", "Блок 0x%03X: %s" % (tx, e))
            return None
        params, switches = self.defs.supported(c.init_data, c.ecu_id, tx == 0x7E1)
        self.ssm[tx] = {"client": c, "params": params, "switches": switches, "kline": kline}
        self.log.log("SSM", "%s: ECU ID %s, датчиков %d, переключателей %d%s" % (
            SSM_UNITS.get(tx, hex(tx)), c.ecu_id, len(params), len(switches), " (K-line)" if kline else ""))
        return self.ssm[tx]

    # ---------- полное сканирование ----------
    def start_scan(self):
        with self.lock:
            self._need()
            if self.scan_state["running"]:
                return self.scan_state
            self.scan_state = {"running": True, "step": "Начинаю", "progress": 0, "result": None, "error": None}
        threading.Thread(target=self._scan_worker, daemon=True).start()
        return self.scan_state

    def _step(self, text, progress):
        self.scan_state["step"] = text
        self.scan_state["progress"] = int(progress)
        self.log.log("SCAN", text)

    def _scan_worker(self):
        try:
            with self.lock:
                self._step("Напряжение и VIN", 2)
                voltage = self.t.read_voltage()
                vin = self.read_vin()
                self._step("Ошибки по OBD-II", 6)
                obd_codes = self.read_obd_codes()
                mil = self.read_mil()
                modules = {}
                for rx, codes in obd_codes.items():
                    modules[rx - 8] = {"tx": rx - 8, "rx": rx, "protocol": ["OBD-II"], "codes": list(codes)}
                for rx in mil:
                    modules.setdefault(rx - 8, {"tx": rx - 8, "rx": rx, "protocol": ["OBD-II"], "codes": []})
                self._step("Стоп-кадр и готовность мониторов", 8)
                self.scan_extra = {}
                for key, fn in (("readiness", self.read_readiness), ("freeze", self.read_freeze),
                                ("mode06", self.read_mode06)):
                    try:
                        self.scan_extra[key] = fn()
                    except Exception as e:
                        if getattr(self.t, "dead", False):
                            raise
                        self.log.log("SCAN", "%s: не прочитано (%s)" % (key, e))

                self._step("Заводской протокол Subaru (SSM)", 10)
                self.ssm = {}
                for tx in (0x7E0, 0x7E1):
                    s = self.ssm_connect(tx)
                    if not s and hasattr(self.t, "kline") and not isinstance(self.t, SimTransport):
                        try:
                            s = self.ssm_connect(tx, kline=True)
                        except Exception as e:
                            self.log.log("SSM", "K-line недоступна: %s" % e)
                    if not s:
                        continue
                    m = modules.setdefault(tx, {"tx": tx, "rx": tx + 8, "protocol": [], "codes": []})
                    m["protocol"].append("SSM (K-line)" if s["kline"] else "SSM")
                    m["ecu_id"] = s["client"].ecu_id
                    if tx == 0x7E0:
                        self._step("Заводские коды двигателя (SSM)", 14)
                        codes = read_dtcs(s["client"], self.defs)
                        if codes is None:
                            m["note"] = "Карта заводских кодов для этого ЭБУ не подошла — показаны коды OBD/UDS"
                        else:
                            m["codes"] += codes

                self._step("Поиск всех блоков на шине CAN", 18)
                found = self.discover_modules(lambda f: self._step("Поиск блоков на шине CAN", 18 + f * 57))
                total = max(1, len(found))
                for n, (tx, rx) in enumerate(found):
                    self._step("Чтение ошибок блока 0x%03X" % tx, 75 + 23 * n / total)
                    proto, codes = self.read_module_codes(tx, rx)
                    m = modules.setdefault(tx, {"tx": tx, "rx": rx, "protocol": [], "codes": []})
                    if codes or not m["protocol"]:
                        m["protocol"].append(proto)
                    m["codes"] += codes
                    if proto.startswith("UDS") or tx in (0x7E0, 0x7E1):
                        m["vin"] = self.read_module_vin(tx, rx)
                result = self._finish(modules, voltage, vin, mil)
            self.scan_state.update({"running": False, "step": "Готово", "progress": 100, "result": result})
        except Exception as e:
            self.log.log("ERR", "Сканирование: %s" % e)
            self.scan_state.update({"running": False, "error": str(e)})

    def _describe(self, c):
        c.update(dtc_db.lookup(c["code"]))
        c["fixes"] = self.sync.fixes_for(c["code"])
        if not c["known"]:
            en = c.get("title_en") or self.defs.title_en(c["code"].split("-")[0])
            if en:
                c["title"] = "%s (описание Subaru, англ.)" % en.capitalize()
                c["known"] = True
                c["en_only"] = True
        return c

    def _finish(self, modules, voltage, vin, mil):
        out = []
        for tx in sorted(modules):
            m = modules[tx]
            m["name"] = self.name_of(tx)
            m["id"] = "%03X" % tx
            m["mil"] = mil.get(m["rx"], {}).get("mil")
            m["protocol"] = " + ".join(dict.fromkeys(m["protocol"])) or "—"
            m["ssm"] = tx in self.ssm
            merged = {}
            for c in m["codes"]:
                key = c["code"]
                if key in merged:
                    old = merged[key]
                    for k in c["kind"].split(", "):
                        if k not in old["kind"]:
                            old["kind"] += ", " + k
                    if c.get("source") and c["source"] not in old.get("source", ""):
                        old["source"] = old.get("source", "") + "+" + c["source"]
                    if c.get("title_en") and not old.get("title_en"):
                        old["title_en"] = c["title_en"]
                else:
                    merged[key] = dict(c)
            m["codes"] = [self._describe(c) for c in merged.values()]
            out.append(m)
        result = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "voltage": voltage, "vin": vin,
                  "modules": out, "total_codes": sum(len(m["codes"]) for m in out)}
        result["vin_info"] = vin_db.decode(vin)
        result.update(getattr(self, "scan_extra", None) or {})
        try:
            result["checkup"] = self._checkup(result)
        except Exception as e:
            self.log.log("SCAN", "Вывод по машине не составлен: %s" % e)
        try:
            result["diff"] = self._diff_with_previous(result)
        except Exception as e:
            self.log.log("SCAN", "Сравнение с прошлым сканом не удалось: %s" % e)
        self._learn(result)
        try:
            self.sync.send_scan(result, self.device_name)
        except Exception as e:
            self.log.log("SYNC", "Отчёт не поставлен в очередь: %s" % e)
        result["ask_consent"] = self.sync.configured() and self.sync.consent() is None
        self.last_scan = result
        path = os.path.join(self.reports, time.strftime("scan_%Y%m%d_%H%M%S.json"))
        _save_json(path, result)
        result["report"] = os.path.basename(path)
        return result

    # ---------- история сканов ----------
    def _report_files(self):
        names = [n for n in os.listdir(self.reports) if re.match(r"^scan_\d{8}_\d{6}\.json$", n)]
        return sorted(names, reverse=True)

    def _load_report(self, name):
        if not re.match(r"^scan_\d{8}_\d{6}\.json$", name or ""):
            raise RuntimeError("Неверное имя отчёта")
        with open(os.path.join(self.reports, name), encoding="utf-8") as f:
            return json.load(f)

    def _diff_with_previous(self, result):
        """Что появилось и что ушло по сравнению с прошлым сканом этой же машины (по VIN)."""
        if not result.get("vin"):
            return None
        prev = None
        for name in self._report_files()[:60]:
            try:
                r = self._load_report(name)
            except Exception:
                continue
            if r.get("vin") == result["vin"]:
                prev = r
                break
        if not prev:
            return None

        def codes(r):
            return {(m["id"], c["code"]): {"module": m["name"], "code": c["code"], "title": c.get("title", "")}
                    for m in r.get("modules", []) for c in m.get("codes", [])}
        now, old = codes(result), codes(prev)
        return {"prev_time": prev.get("time"), "new": [now[k] for k in now if k not in old],
                "gone": [old[k] for k in old if k not in now], "same": len([k for k in now if k in old])}

    def history(self):
        out = []
        for name in self._report_files()[:100]:
            try:
                r = self._load_report(name)
            except Exception:
                continue
            out.append({"file": name, "time": r.get("time"), "vin": r.get("vin"),
                        "total_codes": r.get("total_codes", 0), "modules": len(r.get("modules", []))})
        return {"scans": out}

    def history_get(self, name):
        r = self._load_report(name)
        r["report"] = name
        r["archived"] = True
        r["ask_consent"] = False
        return r

    # ---------- обучение: запоминаем всё, что нашли на машинах ----------
    def _learn(self, result):
        path = os.path.join(self.data, "learned.json")
        db = _load_json(path, {"cars": {}, "unknown_codes": {}})
        car = db["cars"].setdefault(result["vin"] or "VIN не прочитан", {"modules": {}, "scans": 0})
        car["scans"] += 1
        car["last_scan"] = result["time"]
        for m in result["modules"]:
            rec = car["modules"].get(m["id"])
            m["new"] = rec is None
            if rec is None:
                rec = car["modules"][m["id"]] = {"first_seen": result["time"]}
            rec.update({"last_seen": result["time"], "protocol": m["protocol"], "name": m["name"]})
            if m.get("ecu_id"):
                rec["ecu_id"] = m["ecu_id"]
            for c in m["codes"]:
                if not c["known"]:
                    u = db["unknown_codes"].setdefault(c["code"], {"count": 0, "modules": []})
                    u["count"] += 1
                    if m["id"] not in u["modules"]:
                        u["modules"].append(m["id"])
        _save_json(path, db)

    def learned(self):
        db = _load_json(os.path.join(self.data, "learned.json"), {"cars": {}, "unknown_codes": {}})
        return db

    # ---------- стирание ----------
    def clear(self, module_id):
        with self.lock:
            self._need()
            tx = int(module_id, 16)
            rx = tx + 8
            before = self._codes_of(tx, rx)
            backup = os.path.join(self.reports,
                                  time.strftime("before_clear_%03X_%%Y%%m%%d_%%H%%M%%S.json" % tx))
            _save_json(backup, {"module": "%03X" % tx, "name": self.name_of(tx), "codes": before})
            self.log.log("CLR", "Стирание ошибок блока 0x%03X, копия: %s" % (tx, backup))
            if 0x7E0 <= tx <= 0x7E7:
                self._req([(tx, rx)], tx, [0x04], 2.0)
            if getattr(self.t, "max_payload", 4000) >= 4:
                res = self._req([(tx, rx)], tx, [0x14, 0xFF, 0xFF, 0xFF], 2.0)
                if not res or res[0][1][:1] != b"\x54":
                    self._req([(tx, rx)], tx, [0x14, 0xFF, 0x00], 2.0)
            time.sleep(0.5)
            after = [self._describe(c) for c in self._codes_of(tx, rx)]
            return {"module": "%03X" % tx, "cleared": max(0, len(before) - len(after)),
                    "remaining": after, "backup": os.path.basename(backup)}

    def ssm_clear_memory(self, module_id):
        """Полный сброс памяти ЭБУ по SSM: ошибки + обученные значения (адаптации)."""
        with self.lock:
            self._need()
            tx = int(module_id, 16)
            s = self.ssm.get(tx) or self.ssm_connect(tx)
            if not s:
                raise RuntimeError("Блок не отвечает по SSM")
            before = self._codes_of(tx, tx + 8)
            backup = os.path.join(self.reports,
                                  time.strftime("before_reset_%03X_%%Y%%m%%d_%%H%%M%%S.json" % tx))
            _save_json(backup, {"module": "%03X" % tx, "codes": before})
            ok = s["client"].write(0x000060, 0x40)
            self.log.log("CLR", "SSM сброс памяти 0x%03X: %s" % (tx, "успешно" if ok else "блок не подтвердил"))
            if not ok:
                raise RuntimeError("Блок не подтвердил сброс памяти")
            time.sleep(0.5)
            after = [self._describe(c) for c in self._codes_of(tx, tx + 8)]
            return {"module": "%03X" % tx, "cleared": max(0, len(before) - len(after)),
                    "remaining": after, "backup": os.path.basename(backup)}

    def _codes_of(self, tx, rx):
        codes = []
        if 0x7E0 <= tx <= 0x7E7:
            for sid, kind in ((0x03, "Сохранённая"), (0x07, "Ожидающая"), (0x0A, "Постоянная")):
                for _, p in self._req([(tx, rx)], tx, [sid], 0.5):
                    if p and p[0] == sid + 0x40:
                        codes += [{"code": c, "kind": kind, "source": "OBD"} for c in obd.parse_obd_dtcs(p)]
        if tx == 0x7E0 and tx in self.ssm:
            extra = read_dtcs(self.ssm[tx]["client"], self.defs) or []
            codes += extra
        _, extra = self.read_module_codes(tx, rx)
        codes += extra
        merged = {}
        for c in codes:
            if c["code"] in merged:
                if c["kind"] not in merged[c["code"]]["kind"]:
                    merged[c["code"]]["kind"] += ", " + c["kind"]
            else:
                merged[c["code"]] = c
        return list(merged.values())

    # ---------- датчики ----------
    def _discover_pids(self):
        self.ecu_pids = {}
        for rx, p in self._req(OBD_PAIRS, FUNCTIONAL, [0x01, 0x00], 0.5):
            pids = obd.parse_supported(p, 0x00)
            base = 0x00
            while pids and (base + 0x20) in pids and base < 0xE0:
                base += 0x20
                tx = rx - 8
                res = self._req([(tx, rx)], tx, [0x01, base], 0.3)
                more = obd.parse_supported(res[0][1], base) if res else []
                if not more:
                    break
                pids += more
            self.ecu_pids[rx] = sorted(p for p in pids if p % 0x20 != 0 and p not in (0x01, 0x03, 0x1C))

    def live(self, with_ssm=True):
        with self.lock:
            self._need()
            if not self.ecu_pids:
                self._discover_pids()
            ecus = []
            for rx, pids in sorted(self.ecu_pids.items()):
                tx = rx - 8
                pair = [(tx, rx)]
                raw = {}
                per = 6 if getattr(self.t, "max_payload", 4000) >= 7 else 1
                known = [p for p in pids if p in obd.PIDS and (rx, p) not in self.single_only]
                for i in range(0, len(known), per):
                    chunk = known[i:i + per]
                    res = self._req(pair, tx, [0x01] + chunk, 0.3)
                    got = obd.parse_multi_pid(res[0][1]) if res else {}
                    raw.update(got)
                    for p in chunk:
                        if p not in got and len(chunk) > 1:
                            self.single_only.add((rx, p))
                for p in pids:
                    if p in raw:
                        continue
                    res = self._req(pair, tx, [0x01, p], 0.25)
                    if res and len(res[0][1]) > 2 and res[0][1][0] == 0x41:
                        raw[p] = list(res[0][1][2:])
                values = []
                for p in pids:
                    if p not in raw:
                        continue
                    name, value, unit = obd.decode_pid(p, raw[p])
                    item = {"pid": "%02X" % p, "name": name, "value": value, "unit": unit}
                    if p in obd.GAUGES:
                        item["range"] = obd.GAUGES[p]
                    values.append(item)
                ecus.append({"id": "%03X" % tx, "name": self.name_of(tx) + " — OBD-II", "values": values})

            if with_ssm:
                if not self.ssm:
                    for tx in (0x7E0, 0x7E1):
                        self.ssm_connect(tx)
                for tx, s in sorted(self.ssm.items()):
                    addrs = SSMDefs.addresses(s["params"], s["switches"])
                    mem = s["client"].read(addrs)
                    cache, values = {}, []
                    for p in s["params"]:
                        v = self.defs.evaluate(p, mem, cache)
                        if v is None:
                            continue
                        c = p.conv()
                        if isinstance(v, float):
                            v = round(v, 3 if abs(v) < 10 else 1)
                        values.append({"pid": p.id, "name": p.name_ru, "value": v,
                                       "unit": UNITS_RU.get(c.units, c.units) if c else ""})
                    for sw in s["switches"]:
                        b = mem.get(sw["addr"])
                        if b is None:
                            continue
                        values.append({"pid": sw["id"], "name": sw["name_ru"],
                                       "value": "Вкл" if b >> sw["bit"] & 1 else "Выкл", "unit": "", "switch": True})
                    ecus.append({"id": "%03X-SSM" % tx, "name": "%s — заводские датчики Subaru (ECU ID %s)" % (
                        SSM_UNITS.get(tx, hex(tx)), s["client"].ecu_id), "values": values})
            return {"ecus": ecus, "time": time.time()}

    # ---------- обновления ----------
    def update_defs(self):
        report = updater.update_defs(self.base, self.defs.version)
        if self.sync.configured():
            try:
                report.append(self.sync.pull_kb())
                dtc_db.load_kb(os.path.join(self.data, "kb_codes.json"))
            except SyncError as e:
                report.append("Общая база знаний: %s" % e)
        self.reload_defs()
        self.ssm = {}
        return {"report": report, "defs": self.defs.file, "defs_version": self.defs.version}

    def update_app(self):
        report = updater.update_app(self.base)
        return {"report": report, "restart": any(r.startswith("Обновлено") for r in report)}

    def update_check(self, force=False):
        now = time.time()
        cached = getattr(self, "_upd_cache", None)
        if cached and not force and now - cached[0] < 6 * 3600:
            return cached[1]
        try:
            res = updater.check_app(self.base)
        except Exception as e:
            res = {"available": False, "configured": True, "error": str(e),
                   "current": updater.local_version(self.base).get("version")}
        self._upd_cache = (now, res)
        return res

    def set_repo(self, repo, branch="main"):
        src = updater.sources(self.base)
        src["repo"] = repo.strip()
        src["branch"] = (branch or "main").strip()
        _save_json(os.path.join(self.data, "update_sources.json"), src)
        self._upd_cache = None
        return self.update_check(force=True)

    def update_info(self):
        src = updater.sources(self.base)
        db = self.learned()
        return {"defs": self.defs.file, "defs_version": self.defs.version,
                "params": len(self.defs.params) + len(self.defs.ecuparams),
                "ssm_codes": len(self.defs.dtcs), "app_zip": src.get("app_zip", ""),
                "repo": src.get("repo", ""), "branch": src.get("branch", "main"),
                "version": updater.local_version(self.base).get("version"),
                "cars": len(db.get("cars", {})), "unknown_codes": db.get("unknown_codes", {}),
                "learned": db.get("cars", {})}

    def set_app_source(self, url):
        path = os.path.join(self.data, "update_sources.json")
        src = updater.sources(self.base)
        src["app_zip"] = url.strip()
        _save_json(path, src)
        return {"ok": True}

    # ======================= СЕРВИСНЫЕ ФУНКЦИИ (SSM) =======================
    def _svc_unit(self, tx):
        s = self.ssm.get(tx) or self.ssm_connect(tx)
        if not s:
            raise RuntimeError("Блок %s не отвечает по заводскому протоколу SSM" % SSM_UNITS.get(tx, hex(tx)))
        return s

    def _conditions(self, tx, need_test_mode=False):
        """Проверка условий безопасности по живым данным блока. -> (ok, [пункты])."""
        s = self._svc_unit(tx)
        c = s["client"]
        items = []
        eng = self.ssm.get(0x7E0)
        src = eng["client"] if eng else c
        mem = src.read([service.ADDR_RPM_HI, service.ADDR_RPM_LO, service.ADDR_SPEED, service.ADDR_BATT,
                        service.ADDR_TESTMODE])
        hi, lo = mem.get(service.ADDR_RPM_HI), mem.get(service.ADDR_RPM_LO)
        if hi is None or lo is None:
            items.append({"ok": False, "text": "Не удалось прочитать обороты двигателя"})
        else:
            rpm = ((hi << 8) | lo) / 4.0
            items.append({"ok": rpm <= 100, "text": "Двигатель заглушен (%d об/мин)" % rpm})
        spd = mem.get(service.ADDR_SPEED)
        items.append({"ok": spd == 0, "text": "Машина стоит (%s км/ч)" % ("?" if spd is None else spd)})
        volt = self.t.read_voltage()
        if volt is None and mem.get(service.ADDR_BATT) is not None:
            volt = round(mem[service.ADDR_BATT] * 0.08, 1)
        items.append({"ok": volt is not None and volt >= 12.0,
                      "text": "Аккумулятор не ниже 12 В (%s В)" % (volt if volt is not None else "?")})
        if need_test_mode:
            if service.has_test_mode(src.init_data, True):
                tm = mem.get(service.ADDR_TESTMODE)
                on = tm is not None and bool(tm >> service.TESTMODE_BIT & 1)
                items.append({"ok": on, "text": "Тестовый разъём подключён (зелёный разъём под рулём)"})
            else:
                items.append({"ok": False, "text": "Блок не сообщает о тестовом режиме — тесты недоступны"})
        return all(i["ok"] for i in items), items

    def service_info(self, module_id):
        with self.lock:
            self._need()
            tx = int(module_id, 16)
            s = self._svc_unit(tx)
            init = s["client"].init_data
            is_engine = tx == 0x7E0
            acts = service.actuators_for(init, is_engine)
            adjs = service.adjustments_for(init, is_engine)
            addrs = sorted({a["lo"] for a in adjs} | {a["hi"] for a in adjs if a["hi"]})
            mem = s["client"].read(addrs) if addrs else {}
            backup = self._svc_backup().get(s["client"].ecu_id, {})
            for a in adjs:
                raw = self._adj_raw(a, mem)
                a["raw"] = raw
                a["value"] = service.raw2scaled(raw, a["formula"], a["precision"]) if raw is not None else None
                a["default_value"] = service.raw2scaled(a["default"], a["formula"], a["precision"])
                a["options"] = [[r, service.raw2scaled(r, a["formula"], a["precision"])]
                                for r in service.raw_range(a)]
                a["original"] = backup.get(str(a["index"]))
            ok, cond = self._conditions(tx, need_test_mode=bool(acts))
            return {"module": module_id, "ecu_id": s["client"].ecu_id, "actuators": acts, "adjustments": adjs,
                    "conditions": cond, "ready": ok, "active": self._act_state(),
                    "max_seconds": service.MAX_TEST_SECONDS}

    @staticmethod
    def _adj_raw(a, mem):
        lo = mem.get(a["lo"])
        if lo is None:
            return None
        if a["hi"]:
            hi = mem.get(a["hi"])
            if hi is None:
                return None
            return (hi << 8) | lo
        return lo

    def _svc_backup(self):
        return _load_json(os.path.join(self.data, "service_backup.json"), {})

    # ---------- регулировки ----------
    def adjustment_set(self, module_id, index, raw, reason="изменение"):
        with self.lock:
            self._need()
            if self.act:
                raise RuntimeError("Сначала остановите тест исполнительного механизма")
            tx = int(module_id, 16)
            s = self._svc_unit(tx)
            adjs = {a["index"]: a for a in service.adjustments_for(s["client"].init_data, tx == 0x7E0)}
            a = adjs.get(int(index))
            if not a:
                raise RuntimeError("Эта регулировка не поддерживается блоком")
            raw = int(raw)
            if not service.in_range(a, raw):
                raise RuntimeError("Значение вне заводских пределов — запись отменена")
            ok, cond = self._conditions(tx)
            if not ok:
                raise RuntimeError("Условия безопасности не выполнены: " +
                                   "; ".join(i["text"] for i in cond if not i["ok"]))
            addrs = [a["lo"]] + ([a["hi"]] if a["hi"] else [])
            before = self._adj_raw(a, s["client"].read(addrs))
            if before is None:
                raise RuntimeError("Не удалось прочитать текущее значение — запись отменена")
            # сохраняем самое первое (исходное) значение навсегда
            path = os.path.join(self.data, "service_backup.json")
            bk = self._svc_backup()
            unit = bk.setdefault(s["client"].ecu_id, {})
            unit.setdefault(str(a["index"]), before)
            _save_json(path, bk)
            self.log.log("SVC", "%s: %s %s -> %s (raw %d -> %d)" % (
                reason, a["title"], service.raw2scaled(before, a["formula"], a["precision"]),
                service.raw2scaled(raw, a["formula"], a["precision"]), before, raw))
            ok = s["client"].write(a["lo"], raw & 0xFF)
            if ok and a["hi"]:
                ok = s["client"].write(a["hi"], (raw >> 8) & 0xFF)
            after = self._adj_raw(a, s["client"].read(addrs))
            if not ok or after != raw:
                # не сошлось — возвращаем как было
                s["client"].write(a["lo"], before & 0xFF)
                if a["hi"]:
                    s["client"].write(a["hi"], (before >> 8) & 0xFF)
                self.log.log("SVC", "Проверка не прошла (прочитано %s), значение возвращено" % after)
                raise RuntimeError("Блок не принял значение — исходное значение возвращено")
            return {"ok": True, "value": service.raw2scaled(after, a["formula"], a["precision"]), "raw": after}

    def adjustment_restore(self, module_id, index):
        tx = int(module_id, 16)
        s = self._svc_unit(tx)
        orig = self._svc_backup().get(s["client"].ecu_id, {}).get(str(int(index)))
        if orig is None:
            raise RuntimeError("Исходное значение не сохранялось — регулировку не меняли")
        return self.adjustment_set(module_id, index, orig, "возврат исходного")

    # ---------- тесты исполнительных механизмов ----------
    def _act_state(self):
        a = self.act
        if not a:
            return None
        return {"module": "%03X" % a["tx"], "index": a["item"]["index"], "title": a["item"]["title"],
                "left": max(0, round(a["until"] - time.time(), 1)), "reason": a.get("reason")}

    def actuator_start(self, module_id, index, seconds):
        self.actuator_stop()
        with self.lock:
            self._need()
            tx = int(module_id, 16)
            s = self._svc_unit(tx)
            items = {a["index"]: a for a in service.actuators_for(s["client"].init_data, tx == 0x7E0)}
            item = items.get(int(index))
            if not item:
                raise RuntimeError("Этот тест не поддерживается блоком")
            ok, cond = self._conditions(tx, need_test_mode=True)
            if not ok:
                raise RuntimeError("Условия безопасности не выполнены: " +
                                   "; ".join(i["text"] for i in cond if not i["ok"]))
            all_addrs = sorted({a["addr"] for a in items.values()})
            for addr in all_addrs:              # сначала гасим все механизмы
                if not s["client"].write(addr, 0x00):
                    raise RuntimeError("Блок не принял команду остановки — тест не запущен")
            seconds = max(1, min(service.MAX_TEST_SECONDS, int(seconds)))
            stop = threading.Event()
            self.act = {"tx": tx, "item": item, "stop": stop, "until": time.time() + seconds,
                        "addrs": all_addrs, "client": s["client"]}
            self.log.log("SVC", "Тест «%s» запущен на %d с" % (item["title"], seconds))
            th = threading.Thread(target=self._actuator_loop, args=(self.act,), daemon=True)
            self.act["thread"] = th
            th.start()
            return {"ok": True, "active": self._act_state()}

    def _actuator_loop(self, act):
        c, item = act["client"], act["item"]
        reason = "время вышло"
        last_check = 0
        fails = 0
        try:
            while not act["stop"].is_set():
                if time.time() >= act["until"]:
                    break
                if self.last_ping and time.time() - self.last_ping > 6:
                    reason = "окно программы не отвечает"
                    break
                with self.lock:
                    if not self.t:
                        reason = "адаптер отключён"
                        break
                    ok = c.write(item["addr"], item["mask"])
                    if time.time() - last_check > 1.0:   # раз в секунду — снова проверяем условия
                        last_check = time.time()
                        good, cond = self._conditions(act["tx"], need_test_mode=True)
                        if not good:
                            reason = "нарушено условие: " + "; ".join(i["text"] for i in cond if not i["ok"])
                            break
                fails = 0 if ok else fails + 1
                if fails >= 3:
                    reason = "блок перестал отвечать"
                    break
                time.sleep(0.1)
            else:
                reason = "остановлен"
        except Exception as e:
            reason = "ошибка: %s" % e
        finally:
            self._actuator_all_off(act)
            act["reason"] = reason
            self.log.log("SVC", "Тест «%s» остановлен: %s" % (item["title"], reason))
            if self.act is act:
                self.act = None
                self.last_act_reason = "«%s» — %s" % (item["title"], reason)

    def _actuator_all_off(self, act):
        for _ in range(3):
            try:
                with self.lock:
                    if not self.t:
                        return
                    if all(act["client"].write(a, 0x00) for a in act["addrs"]):
                        return
            except Exception:
                pass
            time.sleep(0.2)
        self.log.log("ERR", "Не удалось подтвердить остановку механизмов! Выключите зажигание.")

    def actuator_stop(self):
        a = self.act
        if a:
            a["stop"].set()
            th = a.get("thread")
            if th and th is not threading.current_thread():
                th.join(timeout=3)
        return {"ok": True, "last": getattr(self, "last_act_reason", None)}

    def actuator_status(self):
        return {"active": self._act_state(), "last": getattr(self, "last_act_reason", None)}

    # ---------- симулятор: управление состоянием машины ----------
    def sim_set(self, engine=None, test_mode=None):
        if not isinstance(self.t, SimTransport):
            raise RuntimeError("Только для симулятора")
        if engine is not None:
            self.t.car.engine_running = bool(engine)
        if test_mode is not None:
            self.t.car.test_mode = bool(test_mode)
        return {"engine": self.t.car.engine_running, "test_mode": self.t.car.test_mode}

    # ======================= ОБЩАЯ БАЗА =======================
    def sync_status(self):
        return self.sync.status()

    def sync_consent(self, on):
        self.sync.set_consent(on)
        if on and self.last_scan:
            self.sync.send_scan(self.last_scan, self.device_name)
        return self.sync.status()

    def sync_config(self, url, key, dev_key=None):
        if url is not None:
            self.sync.set_config(url, key or "")
        if dev_key:
            self.sync.set_dev_key(dev_key)
        return self.sync.status()

    def sync_send_log(self, note):
        return self.sync.send_log(self.log.path, note)

    # ---------- редактор прошивки ----------
    def _rom_dirs(self):
        dirs = [os.path.join(self.base, "data", "romdefs_custom"), os.path.join(self.base, "romdefs.zip"),
                os.path.join(self.base, "romdefs")]
        for env in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
            root = os.environ.get(env)
            if root:
                dirs.append(os.path.join(root, "OpenECU", "EcuFlash", "rommetadata"))
        return dirs

    def _rom_library(self):
        if getattr(self, "rom_lib", None) is None:
            self.rom_lib = DefLibrary(self._rom_dirs())
        return self.rom_lib

    def _rom_need(self):
        if not getattr(self, "rom", None):
            raise RomError("Сначала откройте файл прошивки")
        return self.rom

    def rom_state(self):
        r = getattr(self, "rom", None)
        lib = self._rom_library()
        res = {"open": bool(r), "defs_count": len(lib.index),
               "defs_sources": [{"path": d, "count": len(lib.by_source.get(d, {}))} for d in lib.dirs]}
        if r:
            res["info"] = r.info()
            res["tables"] = r.table_list()
            res["compare"] = r.compare()
        return res

    def rom_open(self, filename, b64):
        data = base64.b64decode(b64)
        self.rom = Rom(data, filename or "rom.bin", self._rom_library(),
                       os.path.join(self.base, "data", "roms", "originals"))
        self.log.log("ROM", "Открыт файл %s (%d байт), описание: %s" %
                     (filename, len(data), self.rom.xmlid or "не найдено"))
        return self.rom_state()

    def rom_use_def(self, xmlid):
        r = self._rom_need()
        r.use_def(xmlid)
        r._find_checksum()
        return self.rom_state()

    def rom_reload_defs(self):
        self.rom_lib = None
        lib = self._rom_library()
        r = getattr(self, "rom", None)
        if r:
            r.lib = lib
            r.hits = lib.identify(r.original)
            if r.xmlid in lib.index:
                r.use_def(r.xmlid)
            elif r.hits:
                r.use_def(r.hits[0])
        return self.rom_state()

    # ---------- чтение прошивки из блока ----------
    def rom_read_status(self):
        return getattr(self, "rom_read", None) or {"running": False, "step": "", "progress": 0,
                                                   "error": None, "result": None}

    def rom_read_start(self):
        with self.lock:
            self._need()
            if self.scan_state["running"]:
                raise RuntimeError("Идёт сканирование — дождитесь окончания")
            if self.rom_read_status()["running"]:
                return self.rom_read
            if getattr(self.t, "max_payload", 4000) < 8:
                raise RuntimeError("Через простой ELM327 чтение прошивки заняло бы много часов. "
                                   "Нужен OpenPort 2.0 или адаптер на чипе STN (OBDLink, vLinker FS).")
            self.rom_read = {"running": True, "step": "Подключаюсь к блоку двигателя", "progress": 0,
                             "error": None, "result": None, "stop": False}
        threading.Thread(target=self._rom_read_worker, daemon=True).start()
        return self.rom_read

    def rom_read_stop(self):
        st = self.rom_read_status()
        st["stop"] = True
        return st

    def _rom_read_worker(self):
        st = self.rom_read

        def progress(text, pct):
            st["step"], st["progress"] = text, round(pct, 1)

        try:
            with self.lock:
                s = self.ssm.get(0x7E0) or self.ssm_connect(0x7E0)
            if not s:
                raise RuntimeError("Блок двигателя не ответил по заводскому протоколу Subaru (SSM).")
            if s["kline"]:
                raise RuntimeError("Этот блок отвечает только по K-line — чтение прошивки по K-line пока не поддерживается.")
            client = s["client"]
            self.log.log("ROM", "Чтение прошивки: ECU ID %s" % client.ecu_id)
            reader = RomReader(client, self.lock, progress,
                               lambda: st["stop"] or time.time() - self.last_ping > 20 or self.t is None)
            lib = self._rom_library()
            data, meta = reader.dump(lib, client.ecu_id)
            progress("Проверяю копию", 98)
            rom = Rom(data, "read.bin", lib)
            problems = []
            if meta["mismatches"]:
                problems.append("повторное чтение не совпало в %d участках из 12" % meta["mismatches"])
            if not rom.checksum_ok_at_open:
                problems.append("контрольная сумма не сошлась" if rom.checksum_at is not None
                                else "таблица контрольных сумм не найдена")
            if meta["virtual_low"]:
                problems.append("первые 848 байт блок отдаёт не из прошивки (ограничение способа чтения)")
            verified = not problems
            ident = rom.xmlid or rom.guess or client.ecu_id
            folder = os.path.join(self.base, "data", "roms", "read")
            os.makedirs(folder, exist_ok=True)
            name = "%s_%s%s.bin" % (ident, time.strftime("%Y%m%d_%H%M"), "" if verified else "_НЕ_ПРОВЕРЕНО")
            with open(os.path.join(folder, name), "wb") as f:
                f.write(data)
            rom.filename = name
            if verified:
                rom.archived = rom._archive(os.path.join(self.base, "data", "roms", "originals"))
            self.rom = rom
            st["result"] = {"file": name, "verified": verified, "problems": problems, "id": ident,
                            "known": bool(rom.xmlid), "size_kb": len(data) // 1024, "method": meta["method"],
                            "seconds": meta["seconds"], "ecu_id": client.ecu_id}
            self.log.log("ROM", "Прошивка прочитана: %s, %d КБ, способ %s, %d с, проверена: %s%s" % (
                name, len(data) // 1024, meta["method"], meta["seconds"], "да" if verified else "нет",
                (" (" + "; ".join(problems) + ")") if problems else ""))
            progress("Готово", 100)
        except Exception as e:
            self.log.log("ERR", "Чтение прошивки: %s" % e)
            st["error"] = str(e)
        finally:
            st["running"] = False

    def rom_read_file(self):
        res = self.rom_read_status().get("result")
        if not res:
            raise RomError("Прошивка ещё не прочитана")
        with open(os.path.join(self.base, "data", "roms", "read", res["file"]), "rb") as f:
            return f.read(), res["file"]

    def rom_compare(self, filename, b64):
        r = self._rom_need()
        return r.set_compare(base64.b64decode(b64) if b64 else None, filename)

    def rom_table(self, name):
        return self._rom_need().table(name)

    def rom_set(self, name, target, cells, op, value):
        r = self._rom_need()
        table, warnings = r.set_cells(name, target, cells, op, value)
        return {"table": table, "warnings": warnings, "changes": r.changes(), "info": r.info()}

    def rom_revert(self, name=None):
        r = self._rom_need()
        r.revert(name)
        return {"changes": r.changes(), "info": r.info(), "table": r.table(name) if name else None}

    def rom_build(self):
        r = self._rom_need()
        data, name = r.build_file()
        folder = os.path.join(self.base, "data", "roms", "saved")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "wb") as f:
            f.write(data)
        self.log.log("ROM", "Сохранена изменённая прошивка %s (%d таблиц)" % (name, len(r.changes()["tables"])))
        return data, name

    def make_share_zip(self):
        """Архив для передачи людям: без личных данных, журналов, ключа разработчика."""
        import zipfile
        personal = {"data/learned.json", "data/service_backup.json", "data/settings.json",
                    "data/kb_modules.json", "data/kb_codes.json"}
        skip_dirs = ("logs", "reports", "backup", "outbox", "share", "python", "window", "roms", "__pycache__")
        out_dir = os.path.join(self.base, "share")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "SubaruDiag.zip")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for root, dirs, files in os.walk(self.base):
                rel_root = os.path.relpath(root, self.base).replace("\\", "/")
                dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
                for f in files:
                    rel = (f if rel_root == "." else rel_root + "/" + f).replace("\\", "/")
                    if rel in personal or f.endswith((".tmp", ".rejected", ".pyc")):
                        continue
                    try:
                        z.write(os.path.join(root, f), "SubaruDiag/" + rel)
                    except OSError:
                        pass   # занятый или недоступный служебный файл — пропускаем
        try:
            if os.name == "nt":
                os.startfile(out_dir)
        except Exception:
            pass
        return {"path": path}
