"""Стандарт OBD-II: расшифровка кодов ошибок и датчиков (PID)."""

LETTERS = "PCBU"


def decode_dtc(b0, b1):
    """Два байта -> код вида P0420."""
    letter = LETTERS[(b0 >> 6) & 3]
    return "%s%d%X%02X" % (letter, (b0 >> 4) & 3, b0 & 0x0F, b1)


def encode_dtc(code):
    """Код вида P0420 -> два байта (нужно симулятору)."""
    code = code.upper()
    first = LETTERS.index(code[0]) << 6
    first |= int(code[1]) << 4
    first |= int(code[2], 16)
    return [first, int(code[3:5], 16)]


def parse_obd_dtcs(payload):
    """Ответ на сервисы 03/07/0A -> список кодов."""
    if len(payload) < 2:
        return []
    body = payload[1:]
    # В CAN (ISO 15765-4) первый байт — количество кодов
    if len(body) >= 1 and len(body) - 1 == 2 * body[0]:
        body = body[1:]
    codes = []
    for i in range(0, len(body) - 1, 2):
        b0, b1 = body[i], body[i + 1]
        if b0 == 0 and b1 == 0:
            continue
        code = decode_dtc(b0, b1)
        if code not in codes:
            codes.append(code)
    return codes


def _u16(d):
    return d[0] * 256 + d[1]


def _pct(d):
    return d[0] * 100.0 / 255


def _temp(d):
    return d[0] - 40


def _trim(d):
    return (d[0] - 128) * 100.0 / 128


def _lambda(d):
    return _u16(d) * 2.0 / 65536


# pid: (название, единицы, длина ответа, расшифровка)
PIDS = {
    0x04: ("Нагрузка двигателя", "%", 1, _pct),
    0x05: ("Температура охлаждающей жидкости", "°C", 1, _temp),
    0x06: ("Краткосрочная коррекция топлива, ряд 1", "%", 1, _trim),
    0x07: ("Долгосрочная коррекция топлива, ряд 1", "%", 1, _trim),
    0x08: ("Краткосрочная коррекция топлива, ряд 2", "%", 1, _trim),
    0x09: ("Долгосрочная коррекция топлива, ряд 2", "%", 1, _trim),
    0x0A: ("Давление топлива", "кПа", 1, lambda d: d[0] * 3),
    0x0B: ("Давление во впускном коллекторе", "кПа", 1, lambda d: d[0]),
    0x0C: ("Обороты двигателя", "об/мин", 2, lambda d: _u16(d) / 4.0),
    0x0D: ("Скорость", "км/ч", 1, lambda d: d[0]),
    0x0E: ("Угол опережения зажигания", "°", 1, lambda d: d[0] / 2.0 - 64),
    0x0F: ("Температура воздуха на впуске", "°C", 1, _temp),
    0x10: ("Массовый расход воздуха (MAF)", "г/с", 2, lambda d: _u16(d) / 100.0),
    0x11: ("Положение дросселя", "%", 1, _pct),
    0x1F: ("Время с момента пуска", "с", 2, _u16),
    0x21: ("Пробег с горящим Check Engine", "км", 2, _u16),
    0x22: ("Давление в топливной рампе (отн.)", "кПа", 2, lambda d: _u16(d) * 0.079),
    0x23: ("Давление в топливной рампе", "кПа", 2, lambda d: _u16(d) * 10),
    0x2C: ("Команда клапана EGR", "%", 1, _pct),
    0x2E: ("Продувка адсорбера (EVAP)", "%", 1, _pct),
    0x2F: ("Уровень топлива", "%", 1, _pct),
    0x30: ("Прогревов после сброса ошибок", "", 1, lambda d: d[0]),
    0x31: ("Пробег после сброса ошибок", "км", 2, _u16),
    0x33: ("Атмосферное давление", "кПа", 1, lambda d: d[0]),
    0x3C: ("Температура катализатора, ряд 1 датчик 1", "°C", 2, lambda d: _u16(d) / 10.0 - 40),
    0x3D: ("Температура катализатора, ряд 2 датчик 1", "°C", 2, lambda d: _u16(d) / 10.0 - 40),
    0x3E: ("Температура катализатора, ряд 1 датчик 2", "°C", 2, lambda d: _u16(d) / 10.0 - 40),
    0x3F: ("Температура катализатора, ряд 2 датчик 2", "°C", 2, lambda d: _u16(d) / 10.0 - 40),
    0x42: ("Напряжение бортсети (по ЭБУ)", "В", 2, lambda d: _u16(d) / 1000.0),
    0x43: ("Абсолютная нагрузка", "%", 2, lambda d: _u16(d) * 100.0 / 255),
    0x44: ("Заданная лямбда (смесь)", "λ", 2, _lambda),
    0x45: ("Относительное положение дросселя", "%", 1, _pct),
    0x46: ("Температура окружающего воздуха", "°C", 1, _temp),
    0x47: ("Абсолютное положение дросселя B", "%", 1, _pct),
    0x48: ("Абсолютное положение дросселя C", "%", 1, _pct),
    0x49: ("Положение педали газа D", "%", 1, _pct),
    0x4A: ("Положение педали газа E", "%", 1, _pct),
    0x4B: ("Положение педали газа F", "%", 1, _pct),
    0x4C: ("Заданное положение дросселя", "%", 1, _pct),
    0x4D: ("Время работы с горящим Check Engine", "мин", 2, _u16),
    0x4E: ("Время после сброса ошибок", "мин", 2, _u16),
    0x52: ("Доля этанола в топливе", "%", 1, _pct),
    0x59: ("Давление топлива (абсолютное)", "кПа", 2, lambda d: _u16(d) * 10),
    0x5A: ("Относительное положение педали газа", "%", 1, _pct),
    0x5C: ("Температура масла", "°C", 1, _temp),
    0x5E: ("Расход топлива", "л/ч", 2, lambda d: _u16(d) / 20.0),
}

# Датчики кислорода (узкополосные): напряжение
for _i in range(8):
    _bank, _sensor = (1, _i + 1) if _i < 4 else (2, _i - 3)
    PIDS[0x14 + _i] = ("Датчик кислорода, ряд %d датчик %d" % (_bank, _sensor), "В", 2,
                       lambda d: d[0] / 200.0)
    PIDS[0x24 + _i] = ("Лямбда широкополосного датчика (по напряж.), ряд %d датчик %d" % (_bank, _sensor),
                       "λ", 4, _lambda)
    PIDS[0x34 + _i] = ("Лямбда широкополосного датчика (по току), ряд %d датчик %d" % (_bank, _sensor),
                       "λ", 4, _lambda)

# Шкалы для круглых приборов
GAUGES = {
    0x0C: (0, 8000),
    0x0D: (0, 240),
    0x05: (-40, 130),
    0x42: (0, 16),
    0x04: (0, 100),
    0x11: (0, 100),
}


def decode_pid(pid, raw):
    """-> (название, значение, единицы). Неизвестные PID показываем сырыми байтами."""
    info = PIDS.get(pid)
    if info and len(raw) >= info[2]:
        name, unit, length, fn = info
        try:
            value = fn(bytes(raw[:length]))
            if isinstance(value, float):
                value = round(value, 2)
            return name, value, unit
        except Exception:
            pass
    return "Неизвестный датчик PID 0x%02X" % pid, " ".join("%02X" % b for b in raw), "сырые данные"


def parse_supported(payload, base):
    """Ответ 41 <base> A B C D -> список поддерживаемых PID."""
    if len(payload) < 6 or payload[0] != 0x41 or payload[1] != base:
        return []
    mask = (payload[2] << 24) | (payload[3] << 16) | (payload[4] << 8) | payload[5]
    return [base + i + 1 for i in range(32) if mask & (1 << (31 - i))]


def parse_multi_pid(payload):
    """Ответ 41 pid data pid data ... -> {pid: raw}."""
    out = {}
    if not payload or payload[0] != 0x41:
        return out
    i = 1
    while i < len(payload):
        pid = payload[i]
        info = PIDS.get(pid)
        if not info:
            out[pid] = list(payload[i + 1:])
            break
        length = info[2]
        if i + 1 + length > len(payload):
            break
        out[pid] = list(payload[i + 1:i + 1 + length])
        i += 1 + length
    return out


def parse_vin(payload):
    data = bytes(payload[2:]) if len(payload) > 2 else b""
    text = "".join(chr(b) for b in data if 32 < b < 127)
    return text[-17:] if len(text) >= 17 else (text or None)


# ---------- готовность мониторов (сервис 01, PID 01) ----------
MONITORS_BASE = [(0, "Пропуски зажигания"), (1, "Топливная система"), (2, "Компоненты (датчики и цепи)")]
MONITORS_SPARK = [(0, "Катализатор"), (1, "Подогрев катализатора"), (2, "Улавливание паров топлива (EVAP)"),
                  (3, "Вторичный воздух"), (4, "Кондиционер"), (5, "Датчики кислорода"),
                  (6, "Подогрев датчиков кислорода"), (7, "Система EGR / фазы")]
MONITORS_DIESEL = [(0, "Катализатор (NMHC)"), (1, "Очистка NOx"), (3, "Давление наддува"),
                   (5, "Датчик выхлопных газов"), (6, "Сажевый фильтр"), (7, "Система EGR / фазы")]


def parse_readiness(payload):
    """Ответ 41 01 A B C D -> лампа, число кодов и список мониторов (поддерживается/пройден)."""
    if len(payload) < 6 or payload[0] != 0x41 or payload[1] != 0x01:
        return None
    a, b, c, d = payload[2:6]
    monitors = []
    for bit, name in MONITORS_BASE:
        if b >> bit & 1:
            monitors.append({"name": name, "done": not (b >> (bit + 4) & 1), "continuous": True})
    for bit, name in (MONITORS_DIESEL if b & 0x08 else MONITORS_SPARK):
        if c >> bit & 1:
            monitors.append({"name": name, "done": not (d >> bit & 1), "continuous": False})
    return {"mil": bool(a & 0x80), "count": a & 0x7F, "monitors": monitors,
            "not_ready": sum(1 for m in monitors if not m["done"])}


# ---------- результаты самопроверок блока (сервис 06) ----------
def _mid_names():
    n = {}
    for i in range(16):
        bank, sensor = i // 4 + 1, i % 4 + 1
        n[0x01 + i] = "Датчик кислорода, ряд %d датчик %d" % (bank, sensor)
        n[0x41 + i] = "Подогрев датчика кислорода, ряд %d датчик %d" % (bank, sensor)
    for i in range(4):
        n[0x21 + i] = "Катализатор, ряд %d" % (i + 1)
        n[0x31 + i] = "Система EGR, ряд %d" % (i + 1)
        n[0x35 + i] = "Фазовращатели (VVT), ряд %d" % (i + 1)
        n[0x71 + i] = "Вторичный воздух, ряд %d" % (i + 1)
        n[0x81 + i] = "Топливная система, ряд %d" % (i + 1)
    n.update({0x39: "Пары топлива (EVAP): крышка бака", 0x3A: "Пары топлива (EVAP): утечка 2,3 мм",
              0x3B: "Пары топлива (EVAP): утечка 1 мм", 0x3C: "Пары топлива (EVAP): утечка 0,5 мм",
              0x3D: "Пары топлива (EVAP): продувка", 0xA1: "Пропуски зажигания: все цилиндры"})
    for i in range(12):
        n[0xA2 + i] = "Пропуски зажигания: цилиндр %d" % (i + 1)
    return n


MID_NAMES = _mid_names()
# идентификатор единиц -> (множитель, смещение, единицы); 0x80 и выше — со знаком
UAS = {0x01: (1, 0, ""), 0x02: (0.1, 0, ""), 0x03: (0.01, 0, ""), 0x04: (0.001, 0, ""), 0x05: (0.0000305, 0, ""),
       0x06: (0.000305, 0, ""), 0x07: (0.25, 0, "об/мин"), 0x08: (0.01, 0, "км/ч"), 0x09: (1, 0, "км/ч"),
       0x0A: (0.000122, 0, "В"), 0x0B: (0.001, 0, "В"), 0x0C: (0.01, 0, "В"), 0x0E: (0.001, 0, "А"),
       0x0F: (0.01, 0, "А"), 0x10: (1, 0, "мс"), 0x11: (100, 0, "мс"), 0x12: (1, 0, "с"), 0x14: (1, 0, "Ом"),
       0x16: (0.1, -40, "°C"), 0x17: (0.01, 0, "кПа"), 0x1A: (1, 0, "кПа"), 0x1C: (0.01, 0, "°"),
       0x1E: (0.0000305, 0, "λ"), 0x20: (0.00390625, 0, ""), 0x24: (1, 0, "раз"), 0x25: (1, 0, "км"),
       0x27: (0.01, 0, "г/с"), 0x2B: (1, 0, "раз"), 0x2F: (0.01, 0, "%"), 0x34: (1, 0, "мин"),
       0x81: (1, 0, ""), 0x82: (0.1, 0, ""), 0x83: (0.01, 0, ""), 0x84: (0.001, 0, ""), 0x8B: (0.001, 0, "В"),
       0x8C: (0.01, 0, "В"), 0x8E: (0.001, 0, "А"), 0x90: (1, 0, "мс"), 0x96: (0.1, 0, "°C"),
       0x9C: (0.01, 0, "°"), 0xAF: (0.01, 0, "%"), 0xFC: (0.01, 0, "кПа"), 0xFD: (0.001, 0, "кПа")}


def parse_mode06(payload):
    """Ответ 46 [MID TID UAS знач(2) мин(2) макс(2)]... -> список проверок с запасом до порога."""
    out = []
    if not payload or payload[0] != 0x46:
        return out
    i = 1
    while i + 9 <= len(payload):
        mid, tid, uas = payload[i], payload[i + 1], payload[i + 2]
        raw = [payload[i + 3 + k] * 256 + payload[i + 4 + k] for k in (0, 2, 4)]
        i += 9
        if uas >= 0x80:
            raw = [r - 65536 if r >= 32768 else r for r in raw]
        value, lo, hi = raw
        scale, offset, unit = UAS.get(uas, (1, 0, "сырое"))
        misfire = 0xA1 <= mid <= 0xAD
        ok = lo <= value <= hi
        used = None                     # сколько «запаса» израсходовано, %
        full = 65535 if uas < 0x80 else 32767
        if ok and not misfire and hi > lo:
            parts = []
            if hi < full:
                parts.append((value - lo) / (hi - lo))
            if lo > (0 if uas < 0x80 else -32768):
                parts.append((hi - value) / (hi - lo))
            if len(parts) == 1:
                used = round(parts[0] * 100)
            elif parts:                 # пределы с двух сторон: считаем близость к ближайшему
                used = round((1 - min(value - lo, hi - value) / ((hi - lo) / 2)) * 100)
        if misfire:
            status = "warn" if value > 0 else "ok"
        else:
            status = "bad" if not ok else ("warn" if used is not None and used >= 85 else "ok")
        f = lambda r: round(r * scale + offset, 4)
        out.append({"mid": mid, "tid": tid, "name": MID_NAMES.get(mid, "Проверка 0x%02X" % mid),
                    "value": f(value), "min": f(lo) if lo > (0 if uas < 0x80 else -32768) else None,
                    "max": f(hi) if hi < full else None, "unit": unit, "status": status, "used": used,
                    "misfire": misfire})
    return out
