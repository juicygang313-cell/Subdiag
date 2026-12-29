"""Чтение прошивки из блока двигателя обычными диагностическими командами SSM (только чтение).

Блок не переводится в режим программирования, в память ничего не пишется — это те же команды,
которыми читаются датчики. Поэтому при любом сбое достаточно выключить и включить зажигание.

Не каждый блок разрешает читать всю память таким способом. Поэтому копия считается проверенной
только если сошлась контрольная сумма Subaru и повторное чтение случайных участков совпало.
"""
import random
import struct
import time

from .rom import CHECK_TOTAL

SIZES = {"SH7055": 0x80000, "SH7058": 0x100000, "SH7058S": 0x140000}
TABLES = ((0x100000, 0xFFB80), (0x80000, 0x7FB80), (0x140000, 0x13F500))
VIRTUAL_END = 0x350        # ниже этого адреса команда A8 отдаёт датчики, а не байты прошивки


class ReadError(Exception):
    pass


class RomReader:
    def __init__(self, client, lock, on_progress, should_stop):
        self.c, self.lock = client, lock
        self.on_progress, self.should_stop = on_progress, should_stop
        self.method, self.block = None, 128

    def _a0(self, addr, n):
        with self.lock:
            return self.c.read_block(addr, n)

    def _a8(self, addr, n):
        addrs = list(range(addr, addr + n))
        with self.lock:
            got = self.c.read(addrs)
        return bytes(got[a] for a in addrs) if len(got) == n else None

    def detect(self):
        for size in (128, 64, 32, 16):
            if self._a0(0x2000, size):
                self.method, self.block = "A0", size
                return
        if self._a8(0x2000, 8):
            self.method, self.block = "A8", max(1, self.c.per_request)
            return
        raise ReadError("Блок двигателя не отдаёт память по адресу 0x2000: чтение прошивки этим способом он не разрешает.")

    def read(self, addr, n):
        """Один участок с повторами; None — блок его не отдаёт."""
        for attempt in range(4):
            if self.should_stop():
                raise ReadError("Чтение остановлено.")
            data = self._a0(addr, n) if self.method == "A0" else self._a8(addr, n)
            if data is not None:
                return data
            time.sleep(0.15 * (attempt + 1))
        return None

    def read_range(self, start, total):
        out = bytearray()
        addr, end = start, start + total
        while addr < end:
            n = min(self.block, end - addr)
            data = self.read(addr, n)
            if data is None:
                return None, addr
            out += data
            addr += n
        return bytes(out), None

    def find_size(self, lib, ecu_id):
        for e in lib.index.values():
            if (e["info"].get("ecuid") or "").upper() == (ecu_id or "").upper():
                size = SIZES.get(e["info"].get("memmodel", ""))
                if size:
                    return size, "по ID блока (%s)" % e["info"].get("xmlid")
        for size, at in TABLES:
            raw, _ = self.read_range(at, 24)
            if not raw:
                continue
            ent = [struct.unpack(">III", raw[i:i + 12]) for i in (0, 12)]
            ok = all((s == 0 and e == 0 and v == CHECK_TOTAL) or (s % 4 == 0 and e % 4 == 0 and s < e <= size)
                     for s, e, v in ent) and any(e for _, e, _ in ent)
            if ok:
                return size, "по таблице контрольных сумм"
        raise ReadError("Не удалось определить размер прошивки: блок не отдал таблицу контрольных сумм. "
                        "Скорее всего, он не разрешает читать эту область без EcuFlash.")

    def dump(self, lib, ecu_id):
        self.on_progress("Проверяю, каким способом блок отдаёт память", 0)
        self.detect()
        size, how = self.find_size(lib, ecu_id)
        per_sec = None
        data = bytearray()
        t0 = time.time()
        addr = 0
        while addr < size:
            n = min(self.block, size - addr)
            chunk = self.read(addr, n)
            if chunk is None:
                raise ReadError("Блок не отдал участок с адреса 0x%X. Он не разрешает читать эту область обычными "
                                "командами — для этой машины нужен EcuFlash." % addr)
            data += chunk
            addr += n
            el = time.time() - t0
            if el > 1:
                per_sec = addr / el
            left = (size - addr) / per_sec if per_sec else None
            self.on_progress("Чтение: %d из %d КБ%s" % (addr // 1024, size // 1024,
                                                         (", осталось ~%d мин" % (left // 60 + 1)) if left else ""),
                             2 + 93 * addr / size)
        self.on_progress("Перепроверяю случайные участки", 96)
        rnd = random.Random(1234)
        mismatches = 0
        for _ in range(12):
            a = rnd.randrange(VIRTUAL_END, size - self.block)
            again = self.read(a, self.block)
            if again is None or again != bytes(data[a:a + self.block]):
                mismatches += 1
        return bytes(data), {"method": self.method, "size": size, "size_how": how, "mismatches": mismatches,
                             "seconds": round(time.time() - t0), "virtual_low": self.method == "A8"}
