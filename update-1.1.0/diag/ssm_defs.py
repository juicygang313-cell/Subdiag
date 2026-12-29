"""Загрузка описаний заводских датчиков и кодов Subaru из файлов RomRaider (logger*.xml).

Файлы лежат в data/romraider/. Берётся самый свежий; кнопка «Обновить базы» скачивает новые.
"""
import glob
import os
import re
import struct
import xml.etree.ElementTree as ET

from .ssm_names_ru import NAMES_RU, SWITCHES_RU, translate

_NUM_SAFE = re.compile(r"^[0-9eE\.\+\-\*/\(\) ]+$")


def _int(s):
    return int(s, 16) if s.lower().startswith("0x") else int(s)


class Conversion:
    def __init__(self, el):
        self.units = el.get("units", "")
        self.expr = el.get("expr", "x")
        self.fmt = el.get("format", "0.00")
        self.storage = (el.get("storagetype") or "").lower()
        try:
            self.gmin = float(el.get("gauge_min")) if el.get("gauge_min") else None
            self.gmax = float(el.get("gauge_max")) if el.get("gauge_max") else None
        except ValueError:
            self.gmin = self.gmax = None


class Param:
    def __init__(self, pid, name, target, convs, addr=None, length=1, bit=None,
                 byteidx=None, ecubit=None, depends=None, ecus=None):
        self.id, self.name, self.target, self.convs = pid, name, target, convs
        self.addr, self.length, self.bit = addr, length, bit
        self.byteidx, self.ecubit = byteidx, ecubit
        self.depends = depends or []
        self.ecus = ecus or {}  # для ecuparam: ecu_id -> (addr, length, bit)
        self.name_ru = NAMES_RU.get(pid) or translate(name or pid)

    def conv(self):
        return self.convs[0] if self.convs else None


class SSMDefs:
    def __init__(self):
        self.params, self.ecuparams, self.switches, self.dtcs = {}, {}, {}, []
        self.file = None
        self.version = None

    # ---------- загрузка ----------
    @staticmethod
    def find_file(folder):
        files = glob.glob(os.path.join(folder, "*.xml"))
        if not files:
            return None

        def ver(path):
            m = re.search(r"v(\d+)", os.path.basename(path))
            metric = "METRIC" in os.path.basename(path).upper()
            return (int(m.group(1)) if m else 0, metric, os.path.getmtime(path))
        return max(files, key=ver)

    def load(self, folder):
        path = self.find_file(folder)
        if not path:
            return False
        root = ET.parse(path).getroot()
        proto = None
        for p in root.iter("protocol"):
            if p.get("id") == "SSM":
                proto = p
        if proto is None:
            return False
        self.file = os.path.basename(path)
        m = re.search(r"v(\d+)", self.file)
        self.version = int(m.group(1)) if m else 0
        self.params, self.ecuparams, self.switches, self.dtcs = {}, {}, {}, []

        for el in proto.iter("parameter"):
            convs = [Conversion(c) for c in el.iter("conversion")]
            addr_el = el.find("address")
            dep = [r.get("parameter") for r in el.iter("ref")]
            p = Param(el.get("id"), el.get("name"), el.get("target", "1"), convs,
                      byteidx=int(el.get("ecubyteindex")) if el.get("ecubyteindex") else None,
                      ecubit=int(el.get("ecubit")) if el.get("ecubit") else None, depends=dep)
            if addr_el is not None:
                p.addr = _int(addr_el.text.strip())
                p.length = int(addr_el.get("length", "1"))
                p.bit = int(addr_el.get("bit")) if addr_el.get("bit") else None
            self.params[p.id] = p

        for el in proto.iter("ecuparam"):
            convs = [Conversion(c) for c in el.iter("conversion")]
            ecus = {}
            for e in el.iter("ecu"):
                a = e.find("address")
                if a is None:
                    continue
                spec = (_int(a.text.strip()), int(a.get("length", "1")),
                        int(a.get("bit")) if a.get("bit") else None)
                for eid in e.get("id", "").split(","):
                    ecus[eid.strip().upper()] = spec
            self.ecuparams[el.get("id")] = Param(el.get("id"), el.get("name"), el.get("target", "1"),
                                                 convs, ecus=ecus)

        for el in proto.iter("switch"):
            self.switches[el.get("id")] = {
                "id": el.get("id"), "name": el.get("name"),
                "name_ru": SWITCHES_RU.get(el.get("name"), el.get("name")),
                "target": el.get("target", "1"),
                "addr": _int(el.get("byte")), "bit": int(el.get("bit")),
                "byteidx": int(el.get("ecubyteindex")) if el.get("ecubyteindex") else None,
                "ecubit": int(el.get("ecubit")) if el.get("ecubit") else None,
            }

        for el in proto.iter("dtcode"):
            name = el.get("name", "")
            m = re.match(r"^([PCBU][0-9A-F]{4})\s*(.*)$", name.strip())
            code, title = (m.group(1), m.group(2)) if m else (name.split(" ")[0], name)
            self.dtcs.append({"code": code, "title_en": title.strip(),
                              "tmp": _int(el.get("tmpaddr")), "mem": _int(el.get("memaddr")),
                              "bit": int(el.get("bit"))})
        return True

    def title_en(self, code):
        for d in self.dtcs:
            if d["code"] == code:
                return d["title_en"]
        return None

    # ---------- выбор параметров под конкретный блок ----------
    @staticmethod
    def _cap(init_data, byteidx, bit):
        if byteidx is None or bit is None:
            return True
        return byteidx < len(init_data) and bool(init_data[byteidx] & (1 << bit))

    def supported(self, init_data, ecu_id, is_tcu):
        want = ("2", "3") if is_tcu else ("1", "3")
        out = []
        for p in self.params.values():
            if p.target not in want or p.addr is None:
                continue
            if self._cap(init_data, p.byteidx, p.ecubit):
                out.append(p)
        ids = {p.id for p in out}
        for p in self.params.values():  # вычисляемые
            if p.target in want and p.addr is None and p.depends and all(d in ids for d in p.depends):
                out.append(p)
        ecu_id = (ecu_id or "").upper()
        for p in self.ecuparams.values():
            if p.target in want and ecu_id in p.ecus:
                a, ln, bit = p.ecus[ecu_id]
                q = Param(p.id, p.name, p.target, p.convs, addr=a, length=ln, bit=bit)
                q.name_ru = p.name_ru
                out.append(q)
        sws = [s for s in self.switches.values()
               if s["target"] in want and self._cap(init_data, s["byteidx"], s["ecubit"])]
        return out, sws

    # ---------- расчёт значения ----------
    @staticmethod
    def raw_value(p, mem):
        if p.addr is None:
            return None
        data = [mem.get(p.addr + i) for i in range(p.length)]
        if any(b is None for b in data):
            return None
        c = p.conv()
        if c and c.storage == "float" and len(data) == 4:
            return struct.unpack(">f", bytes(data))[0]
        x = 0
        for b in data:
            x = (x << 8) | b
        if p.bit is not None:
            x = (x >> p.bit) & 1
        return x

    def evaluate(self, p, mem, cache=None, units=None):
        cache = {} if cache is None else cache
        key = (p.id, units)
        if key in cache:
            return cache[key]
        conv = p.conv()
        if units:
            conv = next((c for c in p.convs if c.units == units), conv)
        if conv is None:
            return None
        expr = conv.expr
        try:
            def ref_unit(m):
                q = self.params.get(m.group(1))
                v = self.evaluate(q, mem, cache, m.group(2)) if q else None
                if v is None:
                    raise ValueError
                return "(%r)" % float(v)

            def ref(m):
                q = self.params.get(m.group(0))
                v = self.evaluate(q, mem, cache) if q else None
                if v is None:
                    raise ValueError
                return "(%r)" % float(v)

            expr = re.sub(r"\[(P\d+):([^\]]+)\]", ref_unit, expr)
            expr = re.sub(r"P\d+", ref, expr)
            if p.addr is not None:
                x = self.raw_value(p, mem)
                if x is None:
                    return None
                expr = re.sub(r"\bx\b", "(%r)" % float(x), expr)
            if not _NUM_SAFE.match(expr):
                return None
            val = eval(expr, {"__builtins__": {}}, {})
        except (ValueError, ZeroDivisionError, SyntaxError, TypeError, OverflowError):
            return None
        cache[key] = val
        return val

    @staticmethod
    def addresses(params, switches=()):
        out = set()
        for p in params:
            if p.addr is not None:
                out.update(p.addr + i for i in range(p.length))
        for s in switches:
            out.add(s["addr"])
        return sorted(out)
