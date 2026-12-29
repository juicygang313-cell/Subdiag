"""Заводской протокол Subaru Select Monitor (SSM2) по CAN и по K-line."""

INIT_CAN, INIT_RESP_CAN = 0xAA, 0xEA
INIT_KLINE, INIT_RESP_KLINE = 0xBF, 0xFF
READ, READ_RESP = 0xA8, 0xE8
WRITE, WRITE_RESP = 0xB8, 0xF8
KLINE_DEST = {0x7E0: 0x10, 0x7E1: 0x18}   # двигатель, АКПП


class SSMClient:
    def __init__(self, transport, tx, rx, kline=False):
        self.t, self.tx, self.rx, self.kline = transport, tx, rx, kline
        self.dest = KLINE_DEST.get(tx, 0x10)
        if kline:
            limit = getattr(transport, "kline_max_data", 255)
            self.per_request = max(1, min(30, (limit - 3) // 3))
        else:
            limit = getattr(transport, "max_payload", 4000)
            self.per_request = max(1, min(60, (limit - 2) // 3))
        self.init_data = None
        self.ecu_id = None

    # ---------- транспорт ----------
    def _exchange(self, cmd_payload, timeout=0.6):
        if not self.kline:
            res = self.t.request([(self.tx, self.rx)], self.tx, cmd_payload, timeout)
            return res[0][1] if res else None
        pkt = [0x80, self.dest, 0xF0, len(cmd_payload)] + list(cmd_payload)
        pkt.append(sum(pkt) & 0xFF)
        buf = self.t.kline(pkt, timeout + 0.4)
        # ответ: 80 F0 dest len data... checksum (эхо запроса пропускаем)
        i = 0
        while True:
            i = buf.find(bytes([0x80, 0xF0, self.dest]), i)
            if i < 0 or i + 4 > len(buf):
                return None
            n = buf[i + 3]
            frame = buf[i:i + 5 + n]
            if len(frame) == 5 + n and (sum(frame[:-1]) & 0xFF) == frame[-1]:
                return bytes(frame[4:4 + n])
            i += 1

    # ---------- команды ----------
    def init(self):
        cmd = [INIT_KLINE] if self.kline else [INIT_CAN]
        resp = self._exchange(cmd, 1.0)
        want = INIT_RESP_KLINE if self.kline else INIT_RESP_CAN
        if not resp or resp[0] != want or len(resp) < 9:
            return None
        self.init_data = bytes(resp[1:])
        self.ecu_id = self.init_data[3:8].hex().upper()
        return self.init_data

    def read(self, addresses):
        out = {}
        addresses = list(addresses)
        i = 0
        while i < len(addresses):
            chunk = addresses[i:i + self.per_request]
            payload = [READ, 0x00]
            for a in chunk:
                payload += [(a >> 16) & 0xFF, (a >> 8) & 0xFF, a & 0xFF]
            resp = self._exchange(payload, 0.8)
            if resp and resp[0] == READ_RESP and len(resp) - 1 == len(chunk):
                for a, v in zip(chunk, resp[1:]):
                    out[a] = v
                i += len(chunk)
            elif self.per_request > 1:
                self.per_request = 1   # блок не любит групповые запросы — читаем по одному
            else:
                i += 1                 # этот адрес блок не отдаёт
        return out

    def read_block(self, addr, count, timeout=1.0):
        """Блочное чтение памяти (команда A0): отдаёт настоящие байты памяти блока. -> bytes или None."""
        payload = [0xA0, 0x00, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, (count - 1) & 0xFF]
        resp = self._exchange(payload, timeout)
        if resp and resp[0] == 0xE0 and len(resp) - 1 == count:
            return bytes(resp[1:])
        return None

    def write(self, addr, value):
        payload = [WRITE, (addr >> 16) & 0xFF, (addr >> 8) & 0xFF, addr & 0xFF, value & 0xFF]
        resp = self._exchange(payload, 1.0)
        return bool(resp and resp[0] == WRITE_RESP and len(resp) > 1 and resp[1] == (value & 0xFF))


def read_dtcs(client, defs):
    """Коды Subaru по SSM: tmp = текущие, mem = сохранённые."""
    if not defs.dtcs:
        return []
    addrs = sorted({d["tmp"] for d in defs.dtcs} | {d["mem"] for d in defs.dtcs})
    mem = client.read(addrs)
    if len(mem) < len(addrs) * 0.8:
        return None  # блок не отдал область кодов
    found = {}
    for d in defs.dtcs:
        cur = mem.get(d["tmp"], 0) >> d["bit"] & 1
        stored = mem.get(d["mem"], 0) >> d["bit"] & 1
        if not (cur or stored):
            continue
        kinds = []
        if cur:
            kinds.append("Активная")
        if stored:
            kinds.append("Сохранённая")
        item = found.setdefault(d["code"], {"code": d["code"], "kind": ", ".join(kinds),
                                            "title_en": d["title_en"], "source": "SSM"})
        for k in kinds:
            if k not in item["kind"]:
                item["kind"] += ", " + k
    codes = list(found.values())
    if len(codes) > 40:
        return None  # явно неверная карта памяти для этого ЭБУ — не показываем мусор
    return codes
