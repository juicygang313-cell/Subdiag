"""Симулятор Subaru ~2010 года: позволяет проверить программу без машины и кабеля."""
import math
import random
import time

from .obd import encode_dtc


def _u16(v):
    v = max(0, min(65535, int(round(v))))
    return [v >> 8, v & 0xFF]


def _pct(v):
    return [max(0, min(255, int(round(v * 255 / 100))))]


def _temp(v):
    return [max(0, min(255, int(round(v + 40))))]


def _trim(v):
    return [max(0, min(255, int(round(v * 128 / 100 + 128))))]


class SimCar:
    def __init__(self):
        self.t0 = time.time()
        self.engine_running = False   # в симуляторе двигатель заглушен, зажигание включено
        self.test_mode = True         # тестовый разъём подключён
        self.cleared = False          # после стирания ошибок мониторы «не готовы»
        self.launch_at = None         # для замера разгона: момент «старта» в симуляторе
        self.rom_a0, self.rom_a8, self.rom_protect_from = True, False, None   # чтение прошивки в симуляторе
        self.ecus = {
            0x7E0: {"rx": 0x7E8, "name": "Двигатель (симулятор)", "obd": True, "proto": "uds",
                    "stored": ["P0420", "P0171"], "pending": ["P0301"], "permanent": ["P0420"],
                    "extra": ["P1491"]},
            0x7E1: {"rx": 0x7E9, "name": "АКПП (симулятор)", "obd": True, "proto": "uds",
                    "stored": ["P0741"], "pending": [], "permanent": [], "extra": []},
            0x7B0: {"rx": 0x7B8, "name": "ABS / VDC (симулятор)", "obd": False, "proto": "uds",
                    "stored": ["C0035"], "pending": [], "permanent": [], "extra": []},
            0x752: {"rx": 0x75A, "name": "Подушки безопасности SRS (симулятор)", "obd": False,
                    "proto": "kwp", "stored": ["B0001"], "pending": [], "permanent": [], "extra": []},
            0x760: {"rx": 0x768, "name": "Кузовной блок (симулятор)", "obd": False, "proto": "uds",
                    "stored": [], "pending": [], "permanent": [], "extra": []},
        }
        self.engine_pids = {
            0x04: lambda t: _pct(20 + 4 * math.sin(t)),
            0x05: lambda t: _temp(min(90, 25 + t * 1.5)),
            0x06: lambda t: _trim(2 * math.sin(t * 3)),
            0x07: lambda t: _trim(9.4),
            0x08: lambda t: _trim(-1 + math.sin(t * 2)),
            0x07 + 2: lambda t: _trim(8.6),
            0x0B: lambda t: [int(32 + 3 * math.sin(t))],
            0x0C: lambda t: _u16(((760 + 25 * math.sin(t * 1.7) + random.uniform(-8, 8))
                                  if self.engine_running else 0) * 4),
            0x0D: lambda t: [self._speed()],
            0x0E: lambda t: [int((12 + math.sin(t)) * 2 + 128)],
            0x0F: lambda t: _temp(18),
            0x10: lambda t: _u16((2.6 + 0.2 * math.sin(t)) * 100),
            0x11: lambda t: _pct(14.5),
            0x15: lambda t: [int((0.65 + 0.1 * math.sin(t * 4)) * 200), 0xFF],
            0x1F: lambda t: _u16(t),
            0x21: lambda t: _u16(312),
            0x30: lambda t: [0 if self.cleared else 37],
            0x31: lambda t: _u16(0 if self.cleared else 2840),
            0x4E: lambda t: _u16(1 if self.cleared else 4300),
            0x2F: lambda t: _pct(63),
            0x33: lambda t: [96],
            0x34: lambda t: _u16(1.0 * 32768) + [0x80, 0x00],
            0x3C: lambda t: _u16((min(650, 100 + t * 8) + 40) * 10),
            0x42: lambda t: _u16((14.1 + 0.05 * math.sin(t)) * 1000),
            0x44: lambda t: _u16(32768),
            0x46: lambda t: _temp(-8),
            0x49: lambda t: _pct(0),
            0x4A: lambda t: _pct(0),
            0x9D: lambda t: [0x12, 0x34, 0x56, 0x78],  # неизвестный датчик — покажем сырыми байтами
        }
        # SSM: память ЭБУ (адрес -> байт), карта кодов и идентификатор блока
        self.ssm_mem = {0x7E0: {}, 0x7E1: {}}
        self.ssm_id = {0x7E0: "1B04400405", 0x7E1: "8B10340007"}
        self.dtc_addrs = set()
        for tx, vals in ((0x7E0, {0x6F: 0, 0x70: 128, 0x71: 128}),
                         (0x7E1, {0x72: 100, 0x79: 100, 0x80: 100, 0x81: 0, 0x82: 100, 0x170: 0, 0x171: 0})):
            self.ssm_mem[tx].update(vals)
        try:
            import os
            from .ssm_defs import SSMDefs
            d = SSMDefs()
            d.load(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "romraider"))
            self.dtc_addrs = {x["tmp"] for x in d.dtcs} | {x["mem"] for x in d.dtcs}
            for dt in d.dtcs:
                if dt["code"] in ("P0420", "P1491"):
                    self.ssm_mem[0x7E0][dt["mem"]] = self.ssm_mem[0x7E0].get(dt["mem"], 0) | (1 << dt["bit"])
                if dt["code"] == "P0301":
                    self.ssm_mem[0x7E0][dt["tmp"]] = self.ssm_mem[0x7E0].get(dt["tmp"], 0) | (1 << dt["bit"])
        except Exception:
            pass
        self.tcm_pids = {
            0x0C: lambda t: _u16((760 if self.engine_running else 0) * 4),
            0x0D: lambda t: [0],
        }

    def rom_image(self):
        """Учебная прошивка для симулятора: 512 КБ, ID E2ZD508C, верная контрольная сумма."""
        if getattr(self, "_rom", None) is None:
            import struct
            rnd = random.Random(1)
            size, at = 0x80000, 0x7FB80
            data = bytearray(rnd.getrandbits(8) for _ in range(size))
            data[0x2000:0x2008] = b"E2ZD508C"
            for i, (s, e) in enumerate([(0, at), (at + 0xC0, size)] + [(0, 0)] * 12):
                v = 0x5AA5A55A if s == e == 0 else \
                    (0x5AA5A55A - sum(struct.unpack(">%dI" % ((e - s) // 4), bytes(data[s:e])))) & 0xFFFFFFFF
                struct.pack_into(">III", data, at + i * 12, s, e, v)
            self._rom = bytes(data)
        return self._rom

    def _speed(self):
        if self.launch_at and time.time() > self.launch_at:
            return min(140, int((time.time() - self.launch_at) * 11.5))
        return 0

    MODE06 = {0x01: [(0x91, 0x10, 120, 0, 400)], 0x21: [(0x80, 0x20, 180, 0, 192)],
              0x3C: [(0x82, 0x17, 30, 0, 200)], 0x41: [(0x81, 0x0E, 900, 400, 2000)],
              0xA2: [(0x0B, 0x24, 14, 0, 65535), (0x0C, 0x24, 2, 0, 65535)], 0xA3: [(0x0B, 0x24, 0, 0, 65535)],
              0xA4: [(0x0B, 0x24, 0, 0, 65535)], 0xA5: [(0x0B, 0x24, 0, 0, 65535)]}

    # ---- служебное ----
    def _supported(self, pids, base):
        mask = 0
        for pid in pids:
            if base < pid <= base + 32:
                mask |= 1 << (32 - (pid - base))
        # бит «есть следующие» — если есть PID выше этого диапазона
        if any(p > base + 32 for p in pids):
            mask |= 1
        return [0x41, base, (mask >> 24) & 0xFF, (mask >> 16) & 0xFF, (mask >> 8) & 0xFF, mask & 0xFF]

    def _obd(self, ecu, data):
        t = time.time() - self.t0
        sid = data[0]
        pids = self.engine_pids if ecu["rx"] == 0x7E8 else self.tcm_pids
        if sid == 0x01:
            out = [0x41]
            for pid in data[1:]:
                if pid % 0x20 == 0:
                    if pid == 0 or any(p > pid for p in pids):
                        out += self._supported(set(pids) | {0x01}, pid)[1:]
                elif pid == 0x01:
                    count = len(ecu["stored"])
                    out += [0x01, (0x80 if count else 0) | count, 0x07, 0x65, 0x65 if self.cleared else 0x00]
                elif pid in pids:
                    out += [pid] + pids[pid](t)
            return out if len(out) > 1 else None
        if sid in (0x03, 0x07, 0x0A):
            key = {0x03: "stored", 0x07: "pending", 0x0A: "permanent"}[sid]
            out = [sid + 0x40, len(ecu[key])]
            for c in ecu[key]:
                out += encode_dtc(c)
            return out
        if sid == 0x04:
            ecu["stored"], ecu["pending"] = [], []
            if ecu["rx"] == 0x7E8:
                self.cleared = True
            return [0x44]
        if sid == 0x06 and len(data) >= 2 and ecu["rx"] == 0x7E8:      # результаты самопроверок
            mid = data[1]
            if mid % 0x20 == 0:
                if mid and not any(m > mid for m in self.MODE06):
                    return None
                return [0x46, mid] + self._supported(set(self.MODE06), mid)[2:]
            if mid not in self.MODE06:
                return None
            out = [0x46]
            for tid, uas, v, lo, hi in self.MODE06[mid]:
                out += [mid, tid, uas] + _u16(v) + _u16(lo) + _u16(hi)
            return out
        if sid == 0x02 and len(data) >= 2 and ecu["rx"] == 0x7E8:      # стоп-кадр
            pid = data[1]
            frame = {0x04: _pct(61), 0x05: _temp(88), 0x06: _trim(3.1), 0x07: _trim(14.8), 0x0B: [58],
                     0x0C: _u16(2650 * 4), 0x0D: [74], 0x0E: [int(21 * 2 + 128)], 0x0F: _temp(24), 0x11: _pct(34)}
            if pid == 0x02:
                return [0x42, 0x02, 0x00] + (encode_dtc(ecu["stored"][0]) if ecu["stored"] else [0, 0])
            if not ecu["stored"]:
                return None
            if pid == 0x00:
                return [0x42, 0x00, 0x00] + self._supported(set(frame) | {0x02}, 0)[2:]
            if pid in frame:
                return [0x42, pid, 0x00] + frame[pid]
            return None
        if sid == 0x09 and len(data) > 1 and data[1] == 0x02 and ecu["rx"] == 0x7E8:
            return [0x49, 0x02, 0x01] + list(b"JF1SH5LS5AG000000")
        return None

    def _ssm(self, tx, data):
        t = time.time() - self.t0
        mem = self.ssm_mem[tx]
        live = {
            0x08: int(min(90, 25 + t * 1.5) + 40),
            0x0E: None, 0x0F: None,
            0x1C: int(14.1 / 0.08),
            0x22: 128 + int(2 * math.sin(t)),
            0x32: 0x40,
            0x10: 0,
            0x61: 0x20 if self.test_mode else 0x00,
        }
        rpm = int((760 + 25 * math.sin(t * 1.7)) * 4) if self.engine_running else 0
        live[0x0E], live[0x0F] = rpm >> 8, rpm & 0xFF
        if data[0] == 0xAA:
            caps = [0xFF] * 40
            return [0xEA, 0xA2, 0x10, 0x11] + list(bytes.fromhex(self.ssm_id[tx])) + caps
        if data[0] == 0xA0 and tx == 0x7E0 and len(data) >= 6:
            if not self.rom_a0:
                return [0x7F, 0xA0, 0x11]
            a, n = (data[2] << 16) | (data[3] << 8) | data[4], data[5] + 1
            rom = self.rom_image()
            if self.rom_protect_from is not None and a + n > self.rom_protect_from:
                return None
            return [0xE0] + list(rom[a:a + n]) if a + n <= len(rom) else None
        if data[0] == 0xA8:
            out = [0xE8]
            for i in range(2, len(data) - 2, 3):
                a = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
                if tx == 0x7E0 and 0x350 <= a < 0x80000 and a not in self.dtc_addrs and a not in mem \
                        and self.rom_a8:
                    out.append(self.rom_image()[a])
                    continue
                v = live.get(a) if tx == 0x7E0 else None
                out.append(v if v is not None else mem.get(a, 0 if a in self.dtc_addrs else 0x80))
            return out
        if data[0] == 0xB8:
            a = (data[1] << 16) | (data[2] << 8) | data[3]
            mem[a] = data[4]
            if a == 0x60 and data[4] == 0x40:
                self.ssm_mem[tx] = {k: v for k, v in mem.items() if 0x6F <= k <= 0x82 or k in (0x170, 0x171)}
                e = self.ecus[tx]
                e["stored"], e["pending"], e["extra"] = [], [], []
            return [0xF8, data[4]]
        return [0x7F, data[0], 0x11]

    def _diag(self, ecu, data):
        sid = data[0]
        if sid == 0x3E:
            return [0x7E, 0x00]
        if ecu["proto"] == "uds":
            if sid == 0x19 and len(data) >= 2 and data[1] == 0x02:
                out = [0x59, 0x02, 0xFF]
                for c in ecu["stored"] + ecu["extra"]:
                    out += encode_dtc(c) + [0x00, 0x09]
                for c in ecu["pending"]:
                    out += encode_dtc(c) + [0x00, 0x04]
                return out
            if sid == 0x14:
                ecu["stored"], ecu["pending"], ecu["extra"] = [], [], []
                return [0x54]
            if sid == 0x22 and data[1:3] == [0xF1, 0x90] and ecu["rx"] in (0x7E8, 0x7E9, 0x7B8):
                return [0x62, 0xF1, 0x90] + list(b"JF1SH5LS5AG000000")
        else:
            if sid == 0x18:
                codes = ecu["stored"]
                out = [0x58, len(codes)]
                for c in codes:
                    out += encode_dtc(c) + [0xE0]
                return out
            if sid == 0x14:
                ecu["stored"] = []
                return [0x54]
        return [0x7F, sid, 0x11]


class SimTransport:
    """Тот же интерфейс, что у J2534Transport, но вместо машины — симулятор."""

    name = "Симулятор"
    max_payload = 4000

    def __init__(self, on_frame=None):
        self.on_frame = on_frame or (lambda *a: None)
        self.car = SimCar()

    def open(self):
        pass

    def close(self):
        pass

    def read_voltage(self):
        return round(12.4 + random.uniform(-0.05, 0.05), 2)

    def request(self, pairs, tx, data, timeout=0.3, expect=None):
        self.on_frame("TX", tx, bytes(data))
        time.sleep(0.005)
        wanted = {rx for _, rx in pairs}
        out = []
        if tx == 0x7DF:
            targets = [e for e in self.car.ecus.values() if e["obd"]]
            for ecu in targets:
                resp = self.car._obd(ecu, list(data))
                if resp and ecu["rx"] in wanted:
                    out.append((ecu["rx"], bytes(resp)))
        elif tx in self.car.ecus:
            ecu = self.car.ecus[tx]
            if data[0] in (0xAA, 0xA8, 0xA0, 0xB8) and tx in self.car.ssm_mem:
                resp = self.car._ssm(tx, list(data))
            elif data[0] in (0x01, 0x02, 0x03, 0x04, 0x06, 0x07, 0x09, 0x0A):
                resp = self.car._obd(ecu, list(data)) if ecu["obd"] else [0x7F, data[0], 0x11]
            else:
                resp = self.car._diag(ecu, list(data))
            if resp and ecu["rx"] in wanted:
                out.append((ecu["rx"], bytes(resp)))
        for rx, payload in out:
            self.on_frame("RX", rx, payload)
        return out

    def kline(self, packet, timeout=0.6):
        return b""

    def known_names(self):
        return {"%03X" % tx: e["name"] for tx, e in self.car.ecus.items()}
