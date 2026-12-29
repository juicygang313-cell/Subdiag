"""Редактор прошивки Subaru (как EcuFlash, но только работа с файлом — без записи в блок).

Описания таблиц — XML в формате EcuFlash (проект SubaruDefs, RomRaider; входят в программу)
и, если установлен EcuFlash, его собственные описания из папки rommetadata.

Безопасность:
  * исходный файл никогда не меняется: правки живут в памяти, сохраняется новая копия;
  * при открытии оригинал автоматически копируется в data/roms/originals;
  * сохранить можно только прошивку с поддерживаемой контрольной суммой (Subaru 32 бита),
    у которой исходная сумма была верной; после пересчёта сумма проверяется ещё раз;
  * значения за пределами разрядности ячейки не записываются, выход за рекомендуемые
    пределы описания отмечается предупреждением.
"""
import ast
import glob
import hashlib
import os
import struct
import time
import xml.etree.ElementTree as ET
import zipfile

CHECK_TOTAL = 0x5AA5A55A
STORAGE = {"uint8": (">B", 1, 0, 0xFF), "uint16": (">H", 2, 0, 0xFFFF), "uint32": (">I", 4, 0, 0xFFFFFFFF),
           "int8": (">b", 1, -0x80, 0x7F), "int16": (">h", 2, -0x8000, 0x7FFF),
           "int32": (">i", 4, -0x80000000, 0x7FFFFFFF), "float": (">f", 4, None, None)}
CHECKSUM_SPOTS = {0x80000: [0x7FB80], 0x100000: [0xFFB80], 0x140000: [0x13F500, 0x13FEFC]}
CATEGORY_RU = {
    "Fueling": "Топливо", "Ignition Timing": "Угол зажигания", "Boost Control": "Наддув",
    "Idle": "Холостой ход", "Limiters": "Ограничители", "Knock": "Детонация", "Sensor": "Датчики",
    "Throttle": "Дроссель", "Mass Airflow": "ДМРВ (расход воздуха)", "Closed Loop": "Замкнутый контур (лямбда)",
    "Open Loop": "Открытый контур (обогащение)", "Engine Load": "Нагрузка двигателя", "Cooling": "Охлаждение",
    "Injector": "Форсунки", "CEL": "Лампа «Check Engine»", "Checksum": "Контрольная сумма",
    "AVCS": "Фазовращатели AVCS", "Miscellaneous": "Разное", "Tip-in": "Ускорительный насос (Tip-in)",
    "Speed Density": "Speed Density", "Transmission": "Трансмиссия", "Rev Limit": "Отсечка",
    "Speed Limiting": "Ограничение скорости", "Fan": "Вентилятор", "Warm Up": "Прогрев",
    "Diagnostics": "Диагностика", "Dwell": "Время накопления катушки", "Cranking": "Пуск",
}


class RomError(Exception):
    pass


# ---------- безопасный расчёт формул (только x, числа и + - * /) ----------
_ALLOWED = tuple(getattr(ast, n) for n in ("Expression", "BinOp", "UnaryOp", "Add", "Sub", "Mult", "Div",
                                            "USub", "UAdd", "Name", "Load", "Constant", "Num", "Pow")
                 if hasattr(ast, n))
_EXPR_CACHE = {}


def make_expr(text):
    text = (text or "x").strip() or "x"
    if text in _EXPR_CACHE:
        return _EXPR_CACHE[text]
    tree = ast.parse(text.replace("^", "**"), mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED) or (isinstance(node, ast.Name) and node.id != "x"):
            raise RomError("Неподдерживаемая формула в описании: %s" % text)
    code = compile(tree, "<expr>", "eval")

    def fn(x, _c=code):
        try:
            v = eval(_c, {"__builtins__": {}}, {"x": x})
        except (ZeroDivisionError, OverflowError):
            return None
        return v if isinstance(v, (int, float)) and v == v and abs(v) != float("inf") else None
    _EXPR_CACHE[text] = fn
    return fn


def _hex(s):
    s = (s or "").strip().lower()
    return int(s[2:] if s.startswith("0x") else s, 16) if s else None


def _num(s, default=None):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


# ---------- библиотека описаний ----------
class DefLibrary:
    def __init__(self, dirs):
        self.dirs = [d for d in dirs if d and (os.path.isdir(d) or (d.lower().endswith(".zip") and os.path.isfile(d)))]
        self.index = {}          # xmlid -> {path, idaddr, idstr, info}
        self.by_source = {}      # папка -> {xmlid -> запись}: include ищется сначала в той же папке
        self._cache = {}
        self.scan()

    def scan(self):
        self.index, self.by_source, self._cache = {}, {}, {}
        for d in self.dirs:
            own = self.by_source.setdefault(d, {})
            for path in _list_xml(d):
                try:
                    root = _parse(path).getroot()
                except Exception:
                    continue
                if root.tag != "rom":
                    continue
                rid = root.find("romid")
                if rid is None:
                    continue
                info = {c.tag: (c.text or "").strip() for c in rid}
                xmlid = info.get("xmlid")
                if not xmlid or xmlid in own:
                    continue
                entry = {"path": path, "idaddr": _hex(info.get("internalidaddress")),
                         "idstr": info.get("internalidstring", ""), "info": info, "source": d}
                own[xmlid] = entry
                self.index.setdefault(xmlid, entry)      # первое найденное описание главнее

    def identify(self, data):
        hits = []
        for xmlid, e in self.index.items():
            a, s = e["idaddr"], e["idstr"]
            if a is None or not s or a + len(s) > len(data):
                continue
            if data[a:a + len(s)] == s.encode("ascii", "replace"):
                hits.append(xmlid)
        # чем длиннее совпавшая строка, тем точнее описание
        hits.sort(key=lambda k: -len(self.index[k]["idstr"]))
        return hits

    def guess_id(self, data):
        for a in (0x2000, 0x200, 0x4000):
            raw = data[a:a + 8]
            if len(raw) == 8 and all(48 <= b < 91 for b in raw):
                return raw.decode("ascii")
        return None

    def resolve(self, xmlid, source=None, _depth=0):
        entry = self.by_source.get(source, {}).get(xmlid) or self.index.get(xmlid)
        if entry is None:
            raise RomError("Нет описания %s (оно указано в include)" % xmlid)
        key = entry["path"]
        if key in self._cache:
            return self._cache[key]
        if _depth > 10:
            raise RomError("Слишком глубокая цепочка описаний у %s" % xmlid)
        root = _parse(entry["path"]).getroot()
        scalings, tables, order = {}, {}, []
        for inc in root.findall("include"):
            base = self.resolve((inc.text or "").strip(), entry["source"], _depth + 1)
            scalings.update(base["scalings"])
            for name in base["order"]:
                if name not in tables:
                    order.append(name)
                tables[name] = _copy_table(base["tables"][name])
        for sc in root.findall("scaling"):
            d = dict(sc.attrib)
            d["blobs"] = [(x.get("name"), x.get("value", "")) for x in sc.findall("data")]
            scalings[d.get("name")] = d
        for t in root.findall("table"):
            name = t.get("name")
            if not name:
                continue
            if name in tables:
                _merge_table(tables[name], t)
            else:
                tables[name] = _table_from_xml(t)
                order.append(name)
        res = {"scalings": scalings, "tables": tables, "order": order,
               "info": entry["info"], "xmlid": xmlid, "source": entry["source"]}
        self._cache[key] = res
        return res


def _list_xml(src):
    """XML-файлы из папки или из zip-архива (в архиве путь вида «архив.zip::внутри/файл.xml»)."""
    if src.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(src) as z:
                return [src + "::" + n for n in z.namelist() if n.lower().endswith(".xml")]
        except Exception:
            return []
    return glob.glob(os.path.join(src, "**", "*.xml"), recursive=True)


def _parse(path):
    if "::" in path:
        zpath, inner = path.split("::", 1)
        with zipfile.ZipFile(zpath) as z:
            return ET.ElementTree(ET.fromstring(z.read(inner)))
    return ET.parse(path)


def _table_from_xml(t):
    d = dict(t.attrib)
    if "storageaddress" in d and "address" not in d:
        d["address"] = d.pop("storageaddress")
    desc = t.find("description")
    d["description"] = (desc.text or "").strip() if desc is not None else d.get("description", "")
    d["axes"] = []
    for sub in t.findall("table"):
        a = dict(sub.attrib)
        if "storageaddress" in a and "address" not in a:
            a["address"] = a.pop("storageaddress")
        a["data"] = [(x.text or "").strip() for x in sub.findall("data")]
        d["axes"].append(a)
    return d


def _copy_table(t):
    c = dict(t)
    c["axes"] = [dict(a) for a in t.get("axes", [])]
    return c


def _merge_table(base, t):
    over = _table_from_xml(t)
    for k, v in over.items():
        if k in ("axes",) or (k == "description" and not v):
            continue
        base[k] = v
    for sub in over["axes"]:
        target = None
        nm = sub.get("name", "")
        for a in base["axes"]:
            if a.get("name") == nm:
                target = a
                break
        if target is None and nm in ("X", "Y"):
            want = "X Axis" if nm == "X" else "Y Axis"
            for a in base["axes"]:
                if a.get("type") == want or (nm == "Y" and a.get("type") == "Static Y Axis"):
                    target = a
                    break
            if target is None and nm == "Y":
                for a in base["axes"]:
                    if "Axis" in (a.get("type") or ""):
                        target = a
                        break
        if target is None:
            base["axes"].append(sub)
            continue
        for k, v in sub.items():
            if k == "name" and v in ("X", "Y"):
                continue
            if k == "data" and not v:
                continue
            target[k] = v


# ---------- открытая прошивка ----------
class Rom:
    def __init__(self, data, filename, lib, archive_dir=None):
        if len(data) < 0x8000:
            raise RomError("Файл слишком маленький для прошивки блока двигателя (%d байт)" % len(data))
        self.original = bytes(data)
        self.data = bytearray(data)
        self.filename = filename
        self.lib = lib
        self.sha = hashlib.sha256(self.original).hexdigest()
        self.hits = lib.identify(self.original)
        self.guess = lib.guess_id(self.original)
        self.defs = None
        self.xmlid = None
        self.checksum_at = None
        self.checksum_ok_at_open = None
        self.other, self.other_name, self.other_id = None, None, None
        if self.hits:
            self.use_def(self.hits[0])
        self._find_checksum()
        self.archived = self._archive(archive_dir) if archive_dir else None

    # --- описание ---
    def use_def(self, xmlid):
        self.defs = self.lib.resolve(xmlid)
        self.xmlid = xmlid

    def _archive(self, folder):
        try:
            os.makedirs(folder, exist_ok=True)
            name = "%s_%s.bin" % (self.xmlid or self.guess or "rom", self.sha[:10])
            path = os.path.join(folder, name)
            if not os.path.exists(path):
                with open(path, "wb") as f:
                    f.write(self.original)
            return name
        except Exception:
            return None

    # --- контрольная сумма Subaru 32 бита ---
    def _cs_mod(self):
        return (self.defs or {}).get("info", {}).get("checksummodule", "")

    def _entries(self, buf, at, count=14):
        out = []
        for i in range(count):
            p = at + i * 12
            if p + 12 > len(buf):
                return None
            out.append(struct.unpack(">III", bytes(buf[p:p + 12])))
        return out

    def _entry_ok(self, buf, start, end, value):
        if start == 0 and end == 0:
            return value == CHECK_TOTAL
        if start % 4 or end % 4 or not start < end <= len(buf):
            return False
        return (sum(struct.unpack(">%dI" % ((end - start) // 4), bytes(buf[start:end]))) + value) \
            & 0xFFFFFFFF == CHECK_TOTAL

    def _find_checksum(self):
        mod = self._cs_mod()
        if mod and mod != "subarudbw":
            return
        spots = list(CHECKSUM_SPOTS.get(len(self.original), [])) + [len(self.original) - 0x480]
        for at in spots:
            ent = self._entries(self.original, at)
            if not ent:
                continue
            real = [e for e in ent if not (e[0] == 0 and e[1] == 0)]
            plausible = all((e[0] == 0 and e[1] == 0 and e[2] == CHECK_TOTAL) or
                            (e[0] % 4 == 0 and e[1] % 4 == 0 and e[0] < e[1] <= len(self.original))
                            for e in ent)
            if not plausible or not real:
                continue
            self.checksum_at = at
            self.checksum_ok_at_open = all(self._entry_ok(self.original, *e) for e in ent)
            return

    def checksum_state(self, buf=None):
        buf = self.data if buf is None else buf
        if self.checksum_at is None:
            return None
        return all(self._entry_ok(buf, *e) for e in self._entries(buf, self.checksum_at))

    def fix_checksum(self, buf):
        for i, (start, end, _) in enumerate(self._entries(buf, self.checksum_at)):
            p = self.checksum_at + i * 12 + 8
            if start == 0 and end == 0:
                value = CHECK_TOTAL
            else:
                s = sum(struct.unpack(">%dI" % ((end - start) // 4), bytes(buf[start:end])))
                value = (CHECK_TOTAL - s) & 0xFFFFFFFF
            buf[p:p + 4] = struct.pack(">I", value)

    def can_save(self):
        if self.checksum_at is None:
            return False, "Не найдена таблица контрольных сумм Subaru — сохранять такую прошивку небезопасно."
        if not self.checksum_ok_at_open:
            return False, "Контрольная сумма исходного файла неверная: файл повреждён или уже изменён другой программой."
        return True, ""

    # --- описание таблиц ---
    def info(self):
        inf = (self.defs or {}).get("info", {})
        ok, why = self.can_save()
        return {
            "file": self.filename, "size": len(self.original), "sha": self.sha[:16],
            "xmlid": self.xmlid, "guess": self.guess, "candidates": self.hits,
            "model": " ".join(x for x in (inf.get("make"), inf.get("model"), inf.get("submodel")) if x),
            "year": inf.get("year", ""), "market": inf.get("market", ""),
            "transmission": inf.get("transmission", ""), "ecuid": inf.get("ecuid", ""),
            "memmodel": inf.get("memmodel", ""), "flashmethod": inf.get("flashmethod", ""),
            "checksum": {"found": self.checksum_at is not None,
                         "address": ("%X" % self.checksum_at) if self.checksum_at is not None else None,
                         "ok_at_open": self.checksum_ok_at_open, "ok_now": self.checksum_state()},
            "can_save": ok, "why_not": why, "archived": self.archived,
            "changed_bytes": sum(1 for a, b in zip(self.original, self.data) if a != b),
        }

    def table_list(self):
        if not self.defs:
            return []
        out = []
        for name in self.defs["order"]:
            t = self.defs["tables"][name]
            if not t.get("address"):
                continue                           # таблица есть в базе, но не в этой прошивке
            cat = t.get("category", "") or "Без категории"
            out.append({"name": name, "category": cat, "category_ru": _cat_ru(cat),
                        "type": t.get("type", "1D"), "level": int(_num(t.get("level"), 1) or 1),
                        "changed": self._table_changed(t)})
        return out

    def _scaling(self, name):
        sc = self.defs["scalings"].get(name or "")
        if sc is None:
            return {"storagetype": "uint8", "toexpr": "x", "frexpr": "x", "format": "%.0f", "units": "",
                    "blobs": []}
        return sc

    def _table(self, name):
        if not self.defs or name not in self.defs["tables"]:
            raise RomError("Нет таблицы «%s»" % name)
        t = self.defs["tables"][name]
        if not t.get("address"):
            raise RomError("Таблица «%s» не найдена в этой прошивке" % name)
        return t

    # --- чтение/запись ячеек ---
    def _cells(self, address, count, sc):
        st = sc.get("storagetype", "uint8")
        if st == "bloblist":
            return []
        fmt, size, _, _ = STORAGE.get(st, STORAGE["uint8"])
        return [address + i * size for i in range(count)], fmt, size

    def _read(self, buf, addr, fmt, size):
        return struct.unpack(fmt, bytes(buf[addr:addr + size]))[0]

    def _block(self, address, count, sc):
        if address is None or count <= 0:
            return None
        st = sc.get("storagetype", "uint8")
        fmt, size, _, _ = STORAGE.get(st, STORAGE["uint8"])
        if address + count * size > len(self.data):
            raise RomError("Адрес таблицы за пределами файла — описание не подходит к этой прошивке")
        to = make_expr(sc.get("toexpr"))
        vals, orig = [], []
        for i in range(count):
            a = address + i * size
            vals.append(to(self._read(self.data, a, fmt, size)))
            orig.append(to(self._read(self.original, a, fmt, size)))
        return vals, orig, [address + i * size for i in range(count)], size

    def _axis(self, t, kind):
        for a in t["axes"]:
            ty = a.get("type", "")
            if (kind == "x" and ty == "X Axis") or (kind == "y" and ty in ("Y Axis", "Static Y Axis")):
                return a
        return None

    def _axis_values(self, a):
        if a is None:
            return None
        n = int(_num(a.get("elements"), 0) or 0)
        if a.get("type") == "Static Y Axis" or a.get("data"):
            return {"name": a.get("name", ""), "units": "", "values": a.get("data") or [], "static": True}
        sc = self._scaling(a.get("scaling"))
        blk = self._block(_hex(a.get("address")), n, sc)
        if not blk:
            return {"name": a.get("name", ""), "units": sc.get("units", ""), "values": [], "static": True}
        vals, orig, _, _ = blk
        return {"name": a.get("name", ""), "units": sc.get("units", ""), "values": vals, "orig": orig,
                "format": sc.get("format", "%.2f"), "static": False}

    def table(self, name):
        t = self._table(name)
        sc = self._scaling(t.get("scaling"))
        addr = _hex(t.get("address"))
        res = {"name": name, "category": t.get("category", ""), "category_ru": _cat_ru(t.get("category", "")),
               "type": t.get("type", "1D"), "description": t.get("description", ""),
               "units": sc.get("units", ""), "format": sc.get("format", "%.2f"),
               "min": _num(sc.get("min")), "max": _num(sc.get("max")), "inc": _num(sc.get("inc")),
               "storagetype": sc.get("storagetype"), "address": "%X" % addr}
        if sc.get("storagetype") == "bloblist":
            states = sc.get("blobs") or []
            length = max((len(v) // 2 for _, v in states), default=0)
            cur = bytes(self.data[addr:addr + length]).hex().upper()
            org = bytes(self.original[addr:addr + length]).hex().upper()
            res["states"] = [n for n, _ in states]
            res["state"] = next((n for n, v in states if v.upper() == cur), None)
            res["state_orig"] = next((n for n, v in states if v.upper() == org), None)
            res["raw"] = cur
            return res
        x = self._axis_values(self._axis(t, "x"))
        y = self._axis_values(self._axis(t, "y"))
        ty = t.get("type", "1D")
        nx = len(x["values"]) if x else 0
        ny = len(y["values"]) if y else 0
        if ty == "3D":
            nx, ny = max(nx, 1), max(ny, 1)
        elif ty == "2D":
            nx, ny = 1, max(ny, 1) if y else int(_num(t.get("elements"), 1) or 1)
        else:
            nx, ny = 1, 1
        count = nx * ny
        vals, orig, _, _ = self._block(addr, count, sc)
        swap = (t.get("swapxy") or "").lower() == "true"
        grid, ogrid = [], []
        for r in range(ny):
            row, orow = [], []
            for c in range(nx):
                i = (c * ny + r) if swap else (r * nx + c)
                row.append(vals[i])
                orow.append(orig[i])
            grid.append(row)
            ogrid.append(orow)
        res.update({"x": x, "y": y, "values": grid, "orig": ogrid, "rows": ny, "cols": nx})
        if self.other is not None:
            fmt, size, _, _ = STORAGE.get(sc.get("storagetype", "uint8"), STORAGE["uint8"])
            to = make_expr(sc.get("toexpr"))
            ov = [to(self._read(self.other, addr + i * size, fmt, size)) for i in range(count)]
            res["other"] = [[ov[(c * ny + r) if swap else (r * nx + c)] for c in range(nx)] for r in range(ny)]
        return res

    # --- сравнение с другой прошивкой ---
    def set_compare(self, data, filename):
        if data is None:
            self.other, self.other_name, self.other_id = None, None, None
            return self.compare()
        if len(data) != len(self.original):
            raise RomError("Файлы разного размера (%d и %d КБ) — это прошивки для разных блоков, сравнивать нельзя"
                           % (len(self.original) // 1024, len(data) // 1024))
        hits = self.lib.identify(data)
        self.other, self.other_name = bytes(data), filename
        self.other_id = hits[0] if hits else self.lib.guess_id(data)
        return self.compare()

    def compare(self):
        if self.other is None:
            return {"active": False, "tables": []}
        tables, known = [], set()
        if self.defs:
            for name in self.defs["order"]:
                t = self.defs["tables"][name]
                if not t.get("address"):
                    continue
                try:
                    regions = self._regions(t)
                except Exception:
                    continue
                diff = 0
                for a, n, _ in regions:
                    if a is None:
                        continue
                    known.update(range(a, a + n))
                    diff += sum(1 for i in range(a, min(a + n, len(self.data))) if self.data[i] != self.other[i])
                if diff:
                    tables.append(name)
        if self.checksum_at is not None:
            known.update(range(self.checksum_at, self.checksum_at + 14 * 12))
        total = [i for i in range(len(self.data)) if self.data[i] != self.other[i]]
        return {"active": True, "file": self.other_name, "id": self.other_id,
                "same_id": self.other_id == (self.xmlid or self.guess), "tables": tables,
                "bytes": len(total), "outside": sum(1 for i in total if i not in known)}

    def _index(self, t, r, c, nx, ny):
        swap = (t.get("swapxy") or "").lower() == "true"
        return (c * ny + r) if swap else (r * nx + c)

    def _write_value(self, addr, sc, value):
        st = sc.get("storagetype", "uint8")
        fmt, size, lo, hi = STORAGE.get(st, STORAGE["uint8"])
        raw = make_expr(sc.get("frexpr"))(float(value))
        if raw is None:
            raise RomError("Значение %s нельзя перевести в формат ячейки" % value)
        if st != "float":
            raw = int(round(raw))
            if raw < lo or raw > hi:
                raise RomError("Значение %s не помещается в ячейку (%s, допустимо %d…%d в «сырых» единицах)"
                               % (value, st, lo, hi))
        self.data[addr:addr + size] = struct.pack(fmt, raw)

    def set_cells(self, name, target, cells, op, value):
        """target: 'data' | 'x' | 'y'; cells: [[row, col], ...]; op: set|add|pct."""
        t = self._table(name)
        if target == "data":
            sc = self._scaling(t.get("scaling"))
            if sc.get("storagetype") == "bloblist":
                states = dict(sc.get("blobs") or [])
                if value not in states:
                    raise RomError("Нет состояния «%s»" % value)
                blob = bytes.fromhex(states[value])
                addr = _hex(t.get("address"))
                self.data[addr:addr + len(blob)] = blob
                return self.table(name), []
            cur = self.table(name)
            nx, ny, addr = cur["cols"], cur["rows"], _hex(t.get("address"))
            grid = cur["values"]
        else:
            a = self._axis(t, target)
            if a is None or a.get("type") == "Static Y Axis":
                raise RomError("Эту ось менять нельзя")
            sc = self._scaling(a.get("scaling"))
            ax = self._axis_values(a)
            grid = [[v] for v in ax["values"]] if target == "y" else [ax["values"]]
            nx, ny = (1, len(ax["values"])) if target == "y" else (len(ax["values"]), 1)
            addr = _hex(a.get("address"))
        size = STORAGE.get(sc.get("storagetype", "uint8"), STORAGE["uint8"])[1]
        lo, hi = _num(sc.get("min")), _num(sc.get("max"))
        warnings = []
        backup = bytes(self.data)
        try:
            for r, c in cells:
                if not (0 <= r < ny and 0 <= c < nx):
                    continue
                old = grid[r][c]
                v = float(value)
                if old is None and op != "set":
                    continue
                new = v if op == "set" else old + v if op == "add" else old * (1 + v / 100.0)
                if lo is not None and hi is not None and lo < hi and not (lo <= new <= hi):
                    warnings.append("%.4g вне рекомендуемых пределов %.4g…%.4g" % (new, lo, hi))
                if target == "data":
                    i = self._index(t, r, c, nx, ny)
                else:
                    i = r if target == "y" else c
                self._write_value(addr + i * size, sc, new)
        except Exception:
            self.data[:] = backup
            raise
        return self.table(name), sorted(set(warnings))[:5]

    def revert(self, name=None):
        if name is None:
            self.data[:] = self.original
            return
        t = self._table(name)
        for a, n, sc in self._regions(t):
            self.data[a:a + n] = self.original[a:a + n]

    def _regions(self, t):
        out = []
        sc = self._scaling(t.get("scaling"))
        addr = _hex(t.get("address"))
        if sc.get("storagetype") == "bloblist":
            n = max((len(v) // 2 for _, v in sc.get("blobs") or []), default=0)
            return [(addr, n, sc)]
        size = STORAGE.get(sc.get("storagetype", "uint8"), STORAGE["uint8"])[1]
        cnt = 1
        ns = {}
        for kind in ("x", "y"):
            a = self._axis(t, kind)
            if a is None:
                continue
            n = int(_num(a.get("elements"), 0) or len(a.get("data") or []))
            ns[kind] = n
            if a.get("address") and a.get("type") != "Static Y Axis":
                asc = self._scaling(a.get("scaling"))
                out.append((_hex(a.get("address")), n * STORAGE.get(asc.get("storagetype", "uint8"),
                                                                    STORAGE["uint8"])[1], asc))
        ty = t.get("type", "1D")
        if ty == "3D":
            cnt = max(ns.get("x", 1), 1) * max(ns.get("y", 1), 1)
        elif ty == "2D":
            cnt = max(ns.get("y", 0) or int(_num(t.get("elements"), 1) or 1), 1)
        out.append((addr, cnt * size, sc))
        return out

    def _table_changed(self, t):
        try:
            for a, n, _ in self._regions(t):
                if a is not None and self.data[a:a + n] != self.original[a:a + n]:
                    return True
        except Exception:
            return False
        return False

    def changes(self):
        out = []
        if self.defs:
            for name in self.defs["order"]:
                t = self.defs["tables"][name]
                if t.get("address") and self._table_changed(t):
                    out.append(name)
        return {"tables": out, "bytes": sum(1 for a, b in zip(self.original, self.data) if a != b)}

    def build_file(self):
        ok, why = self.can_save()
        if not ok:
            raise RomError(why)
        buf = bytearray(self.data)
        self.fix_checksum(buf)
        if not self.checksum_state(buf):
            raise RomError("После пересчёта контрольная сумма не сошлась — файл не сохранён.")
        # изменения вне известных таблиц и таблицы сумм — повод остановиться
        known = set()
        if self.defs:
            for name in self.defs["order"]:
                t = self.defs["tables"][name]
                if t.get("address"):
                    for a, n, _ in self._regions(t):
                        if a is not None:
                            known.update(range(a, a + n))
        known.update(range(self.checksum_at, self.checksum_at + 14 * 12))
        stray = [i for i, (p, q) in enumerate(zip(self.original, buf)) if p != q and i not in known]
        if stray:
            raise RomError("Изменены байты вне известных таблиц (%X…) — файл не сохранён." % stray[0])
        name = "%s_izm_%s.bin" % (self.xmlid or self.guess or "rom", time.strftime("%Y%m%d_%H%M"))
        return bytes(buf), name


def _cat_ru(cat):
    for en, ru in CATEGORY_RU.items():
        if cat.startswith(en):
            rest = cat[len(en):].strip(" -")
            return ru + (" — " + rest if rest else "")
    return cat
