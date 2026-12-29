"""Tactrix OpenPort 2.0 через его COM-порт (USB CDC) — без драйвера Tactrix.

Windows 10/11 сама ставит на этот порт свой подписанный драйвер usbser.sys, поэтому
новая политика драйверов Windows ничего не блокирует, а установка не нужна.

Текстовый протокол адаптера описан открытым проектом op2j2534 (CMS DriveTech AB,
Apache-2.0, PROTOCOL.md): команды вида «at<буква><протокол> ... <seq>\\r\\n», ответы
«ar...», принятые кадры приходят двоичными записями «ar<цифра><len>...».
Код здесь написан заново по этому описанию.
"""
import functools
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))

OP2_VID, OP2_PIDS = 0x0403, (0xCC4B, 0xCC4C, 0xCC4D)
ISO9141, CAN, ISO15765 = 3, 5, 6
FRAME_PAD = 0x40
ST_TX_ECHO, ST_FIRST_FRAME, ST_MESSAGE = 0x10, 0x80, 0x40
MAX_FILTERS = 8


class OP2Error(Exception):
    pass


def list_ports():
    """COM-порты, за которыми стоит OpenPort 2.0."""
    out = []
    try:
        from serial.tools import list_ports as lp
        for p in lp.comports():
            if p.vid == OP2_VID and p.pid in OP2_PIDS:
                out.append({"id": "op2:" + p.device,
                            "name": "Tactrix OpenPort 2.0 — %s (без драйвера Tactrix, рекомендуется)" % p.device})
    except Exception:
        pass
    return out


def _guard(fn):
    """Команды к адаптеру идут строго по одной; обрыв связи превращается в понятную ошибку."""
    @functools.wraps(fn)
    def wrapper(self, *a, **kw):
        with self.io_lock:
            try:
                return fn(self, *a, **kw)
            except OP2Error:
                raise
            except Exception as e:
                self.dead = True
                raise OP2Error("Связь с адаптером потеряна (%s). Проверьте кабель USB и подключитесь заново." % e)
    return wrapper


class OP2CdcTransport:
    def __init__(self, dev_id, on_frame=None):
        self.port = dev_id.split(":", 1)[1]
        self.on_frame = on_frame or (lambda *a: None)
        self.ser = None
        self.seq = 0
        self.buf = bytearray()
        self.frames = []
        self.pairs = None
        self.can_open = False
        self.k_open = False
        self.max_payload = 4000
        self.kline_max_data = 255
        self.name = "Tactrix OpenPort 2.0 (%s)" % self.port
        self.firmware = None
        self.io_lock = threading.RLock()

    # ---------- поток ----------
    def _fill(self, deadline):
        n = self.ser.in_waiting
        chunk = self.ser.read(n if n else 1)
        if chunk:
            self.buf += chunk
            return True
        return time.time() < deadline

    def _token(self, deadline):
        """Следующий элемент потока: ('reply', str) | ('frame', proto, status, data) | None."""
        while True:
            i = self.buf.find(b"ar")
            if i < 0:
                if len(self.buf) > 1:
                    del self.buf[:-1]
                if not self._fill(deadline):
                    return None
                continue
            if i:
                del self.buf[:i]
            while len(self.buf) < 3:
                if not self._fill(deadline):
                    return None
            third = self.buf[2]
            if 0x31 <= third <= 0x36:              # двоичная запись принятого кадра
                while len(self.buf) < 4:
                    if not self._fill(deadline):
                        return None
                ln = self.buf[3]
                if ln < 9:
                    del self.buf[:2]               # сбой разбора — ищем следующее «ar»
                    continue
                while len(self.buf) < 4 + ln:
                    if not self._fill(deadline):
                        return None
                rec = bytes(self.buf[4:4 + ln])
                del self.buf[:4 + ln]
                return ("frame", third - 0x30, rec[0], rec[5:])
            j = self.buf.find(b"\n")
            while j < 0:
                if not self._fill(deadline):
                    return None
                j = self.buf.find(b"\n")
            line = bytes(self.buf[:j]).decode("ascii", "replace").strip()
            del self.buf[:j + 1]
            return ("reply", line)

    def _cmd(self, text, payload=b"", timeout=1.5, want_seq=True):
        self.seq = (self.seq % 60000) + 1
        seq = self.seq
        line = ("%s %d\r\n" % (text, seq)) if want_seq else (text + "\r\n")
        self.ser.write(line.encode("ascii") + bytes(payload))
        deadline = time.time() + timeout
        while True:
            tok = self._token(deadline)
            if tok is None:
                raise OP2Error("Адаптер не ответил на «%s»" % text)
            if tok[0] == "frame":
                self.frames.append(tok)
                continue
            reply = tok[1]
            parts = reply.split()
            if not want_seq:
                return reply
            if not parts or not parts[-1].isdigit() or int(parts[-1]) != seq:
                continue                           # ответ на что-то другое
            if reply.startswith("are"):
                code = parts[1] if len(parts) > 2 else "?"
                raise OP2Error("Адаптер вернул ошибку J2534 %s на «%s»" % (code, text))
            return reply

    # ---------- жизненный цикл ----------
    @_guard
    def open(self):
        import serial
        try:
            if "://" in self.port:     # для проверки на эмуляторе: socket://host:port
                self.ser = serial.serial_for_url(self.port, timeout=0.02)
            else:
                self.ser = serial.Serial(self.port, 115200, timeout=0.02, write_timeout=2)
        except Exception as e:
            raise OP2Error("Не удалось открыть %s: %s" % (self.port, e))
        try:
            self.ser.dtr = True
            self.ser.rts = True
        except Exception:
            pass
        self.ser.reset_input_buffer()
        self.ser.write(b"\r\n")
        time.sleep(0.1)
        self.ser.reset_input_buffer()
        info = self._cmd("ati", want_seq=False, timeout=2)
        if not info.startswith("ari"):
            raise OP2Error("На %s отвечает не OpenPort: %s" % (self.port, info))
        self.firmware = info.split(":")[-1].strip() if ":" in info else info
        self.name = "Tactrix OpenPort 2.0 (%s, прошивка %s)" % (self.port, self.firmware)
        self._cmd("ata")
        self._open_can()

    def _open_can(self):
        if self.can_open:
            self._cmd("atc%d" % ISO15765)
        self._cmd("ato%d 0 500000 0" % ISO15765)    # флаги, скорость, канал
        self.can_open = True
        self.pairs = ()

    @_guard
    def close(self):
        if not self.ser:
            return
        try:
            self._cmd("ata", timeout=0.5)
        except Exception:
            pass
        try:
            self.ser.close()
        except Exception:
            pass
        self.ser = None

    def read_voltage(self):
        try:
            with self.io_lock:
                r = self._cmd("atr 16", timeout=0.8).split()
            return round(int(r[2]) / 1000.0, 2)
        except Exception:
            return None

    # ---------- ISO 15765 (CAN) ----------
    def _set_filters(self, pairs):
        if self.pairs == pairs:
            return
        # Снять фильтры на самом адаптере надёжно можно только переоткрытием канала
        self._open_can()
        for tx, rx in pairs:
            data = b"\xff\xff\xff\xff" + rx.to_bytes(4, "big") + tx.to_bytes(4, "big")
            self._cmd("atf%d 3 %d 4" % (ISO15765, FRAME_PAD), data)
        self.pairs = pairs

    @_guard
    def request(self, pairs, tx, data, timeout=0.3, expect=None):
        pairs = tuple(pairs)
        self._set_filters(pairs)
        self.frames = []
        if expect is None and len(pairs) == 1:
            expect = pairs[0][1]
        wanted = {rx for _, rx in pairs}
        body = tx.to_bytes(4, "big") + bytes(data)
        self.on_frame("TX", tx, bytes(data))
        tmo_us = max(100000, int(timeout * 1000000))
        try:
            self._cmd("att%d %d %d %d" % (ISO15765, len(body), FRAME_PAD, tmo_us), body,
                      timeout=timeout + 1.0)
        except OP2Error as e:
            if "ошибку J2534 9" in str(e):
                return []                            # на шине никто не подтвердил кадр
            raise
        results = []
        deadline = time.time() + timeout
        pending = list(self.frames)
        self.frames = []
        while True:
            if pending:
                tok = pending.pop(0)
            else:
                tok = self._token(deadline)
                if tok is None:
                    break
            if tok[0] != "frame" or tok[1] != ISO15765:
                continue
            status, raw = tok[2], tok[3]
            if status & (ST_TX_ECHO | ST_FIRST_FRAME) or not status & ST_MESSAGE or len(raw) < 4:
                continue
            can_id = int.from_bytes(raw[:4], "big")
            payload = bytes(raw[4:])
            self.on_frame("RX", can_id, payload)
            if can_id not in wanted:
                continue
            if len(payload) >= 3 and payload[0] == 0x7F and payload[2] == 0x78:
                deadline = time.time() + 3.0
                continue
            results.append((can_id, payload))
            if expect is not None and can_id == expect:
                break
        return results

    # ---------- K-line (ISO 9141, 4800 бод) для SSM ----------
    def _open_kline(self):
        if self.k_open:
            return
        self._cmd("ato%d %d 4800 1" % (ISO9141, 0x200))   # ISO9141_NO_CHECKSUM, канал 1
        for param, value in ((0x07, 1), (0x0A, 1), (0x0C, 0), (0x03, 1)):
            try:
                self._cmd("ats%d %d %d" % (ISO9141, param, value))
            except OP2Error:
                pass
        self._cmd("atf%d 1 0 1" % ISO9141, b"\x00\x00")    # пропускать всё
        self.k_open = True

    @_guard
    def kline(self, packet, timeout=0.6):
        self._open_kline()
        self.frames = []
        self.on_frame("TXK", 0, bytes(packet))
        self._cmd("att%d %d 0 %d" % (ISO9141, len(packet), max(100000, int(timeout * 1000000))),
                  bytes(packet), timeout=timeout + 1.5)
        out = bytearray()
        deadline = time.time() + timeout
        pending = list(self.frames)
        self.frames = []
        while True:
            tok = pending.pop(0) if pending else self._token(deadline)
            if tok is None:
                break
            if tok[0] == "frame" and tok[1] == ISO9141 and not tok[2] & ST_TX_ECHO:
                out += tok[3]
        if out:
            self.on_frame("RXK", 0, bytes(out))
        return bytes(out)
