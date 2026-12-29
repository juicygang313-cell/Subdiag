"""Адаптеры ELM327 / vLinker / OBDLink: USB, Bluetooth (COM-порт) и Wi-Fi (TCP).

* Обычный ELM327: запрос до 7 байт (один CAN-кадр), ответы любой длины собираем сами.
* OBDLink / адаптеры на чипе STN: длинные запросы через STPX — так же быстро, как J2534.
* K-line Subaru (SSM, 4800 бод) — через ATIB48 + ATBI, если адаптер это умеет (ELM327 v1.4+;
  многие дешёвые клоны не умеют — программа это проверит и скажет).
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))


class ELMError(Exception):
    pass


def list_ports():
    out = []
    try:
        from serial.tools import list_ports as lp
        for p in lp.comports():
            if p.vid == 0x0403 and p.pid in (0xCC4B, 0xCC4C, 0xCC4D):
                continue          # это OpenPort 2.0 — у него свой режим, см. op2cdc.py
            desc = p.description or ""
            out.append({"id": "com:" + p.device, "name": "%s — %s (OpenPort 2.0 / ELM327 / vLinker / OBDLink)" % (p.device, desc)})
    except Exception:
        pass
    out.append({"id": "tcp:192.168.0.10:35000", "name": "Wi-Fi ELM327 (192.168.0.10:35000)"})
    return out


class _Serial:
    def __init__(self, port):
        import serial
        self.s = None
        last = None
        for baud in (38400, 115200, 500000, 9600, 230400, 2000000):
            try:
                s = serial.Serial(port, baud, timeout=0.05)
                s.reset_input_buffer()
                s.write(b"\r\rATI\r")
                time.sleep(0.4)
                answer = s.read(256).upper()
                if b"ELM" in answer or b"OBD" in answer or b"STN" in answer:
                    self.s = s
                    return
                s.close()
            except Exception as e:
                last = e
        raise ELMError("Адаптер на %s не ответил (%s)" % (port, last or "нет ответа ELM"))

    def write(self, data):
        self.s.write(data)

    def read(self):
        return self.s.read(4096)

    def close(self):
        self.s.close()


class _Tcp:
    def __init__(self, host, port):
        self.s = socket.create_connection((host, int(port)), timeout=3)
        self.s.settimeout(0.05)

    def write(self, data):
        self.s.sendall(data)

    def read(self):
        try:
            return self.s.recv(4096)
        except socket.timeout:
            return b""

    def close(self):
        self.s.close()


def _hexbytes(text):
    text = text.replace(" ", "")
    if len(text) % 2 or any(c not in "0123456789ABCDEFabcdef" for c in text):
        return None
    return [int(text[i:i + 2], 16) for i in range(0, len(text), 2)]


class ELMTransport:
    name = "ELM327"

    def __init__(self, dev_id, on_frame=None):
        self.dev_id = dev_id
        self.on_frame = on_frame or (lambda *a: None)
        self.io = None
        self.max_payload = 7
        self.stn = False
        self.version = ""
        self.mode = None
        self._reset_cache()

    def _reset_cache(self):
        self.header = None
        self.filter = None
        self.st = None
        self.fc_for = None

    # ---------- низкий уровень ----------
    def _cmd(self, cmd, timeout=1.5):
        self.io.write((cmd + "\r").encode("ascii"))
        buf = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = self.io.read()
            if chunk:
                buf += chunk
                if b">" in buf:
                    break
        text = buf.decode("ascii", "replace").replace(">", "")
        lines = [l.strip() for l in text.replace("\r", "\n").split("\n")]
        return [l for l in lines if l and l.replace(" ", "") != cmd.replace(" ", "")]

    def _ok(self, cmd):
        r = " ".join(self._cmd(cmd)).upper()
        return "?" not in r and "ERROR" not in r

    def open(self):
        kind, _, rest = self.dev_id.partition(":")
        if kind == "com":
            self.io = _Serial(rest)
        elif kind == "tcp":
            host, _, port = rest.rpartition(":")
            self.io = _Tcp(host, port)
        else:
            raise ELMError("Неизвестный адаптер")
        self._cmd("ATZ", 2.5)
        self.version = " ".join(self._cmd("ATI"))
        sti = " ".join(self._cmd("STI")).upper()
        self.stn = bool(sti) and "?" not in sti and ("STN" in sti or "OBDLINK" in sti)
        if self.stn:
            self.max_payload = 4000
            self.version += " / " + sti
        self.name = self.version if "ELM" in self.version.upper() else "ELM327 %s" % self.version
        self._can_mode()
        resp = " ".join(self._cmd("0100", 5))
        if "UNABLE" in resp or "ERROR" in resp:
            raise ELMError("Адаптер подключён, но машина не ответила по CAN 500 кбит/с: %s" % resp)

    def _can_mode(self):
        for c in ("ATE0", "ATL0", "ATS0", "ATH1", "ATCAF1", "ATAT1", "ATSP6", "ATCFC1", "ATAL"):
            self._cmd(c)
        self._reset_cache()
        self.mode = "can"

    def close(self):
        if self.io:
            try:
                self._cmd("ATPC", 0.5)
            except Exception:
                pass
            self.io.close()
            self.io = None

    def read_voltage(self):
        try:
            v = " ".join(self._cmd("ATRV", 0.8)).upper().replace("V", "")
            return round(float(v), 2)
        except Exception:
            return None

    def _set_st(self, timeout):
        st = max(1, min(255, int(timeout * 1000 / 4)))
        if self.st != st:
            self._cmd("ATST%02X" % st)
            self.st = st

    def _setup(self, tx, rx_set, need_fc=True):
        if self.mode != "can":
            self._can_mode()
        if self.header != tx:
            self._cmd("ATSH%03X" % tx)
            self.header = tx
        if need_fc and self.fc_for != tx:
            if tx != 0x7DF:
                self._cmd("ATFCSH%03X" % tx)
                self._cmd("ATFCSD300000")
                self._cmd("ATFCSM1")
            else:
                self._cmd("ATFCSM0")
            self.fc_for = tx
        filt = list(rx_set)[0] if len(rx_set) == 1 else None
        if self.filter != filt:
            self._cmd("ATCRA%03X" % filt if filt is not None else "ATAR")
            self.filter = filt

    @staticmethod
    def _parse(lines):
        frames = {}
        for line in lines:
            t = line.replace(" ", "")
            if len(t) < 5 or not all(c in "0123456789ABCDEFabcdef" for c in t):
                continue
            can_id = int(t[:3], 16)
            body = _hexbytes(t[3:])
            if body is None:
                continue
            frames.setdefault(can_id, []).append(body)
        return frames

    # ---------- CAN ----------
    def request(self, pairs, tx, data, timeout=0.3, expect=None):
        if len(data) > self.max_payload:
            raise ELMError("Запрос длиннее 7 байт — этот ELM327 так не умеет, нужен OBDLink (STN) или J2534")
        wanted = {rx for _, rx in pairs}
        self._setup(tx, wanted)
        self._set_st(timeout)
        self.on_frame("TX", tx, bytes(data))
        hexdata = "".join("%02X" % b for b in data)
        if len(data) > 7 and self.stn:
            lines = self._cmd("STPX H:%03X,D:%s,R:1" % (tx, hexdata), timeout + 3)
        else:
            lines = self._cmd(hexdata, timeout + 2.5)
        results = []
        for can_id, fl in self._parse(lines).items():
            payload = self._isotp(fl)
            if payload is None:
                continue
            self.on_frame("RX", can_id, bytes(payload))
            if can_id in wanted:
                if len(payload) >= 3 and payload[0] == 0x7F and payload[2] == 0x78:
                    continue
                results.append((can_id, bytes(payload)))
        return results

    def probe(self, candidates, data=(0x3E, 0x00), timeout=0.04, progress=None):
        """Быстрый поиск блоков: без настройки управления потоком, приём всех ответов 7xx."""
        if self.mode != "can":
            self._can_mode()
        self._cmd("ATAR")
        self._cmd("ATCF700")
        self._cmd("ATCM700")
        self.filter = "mask"
        self._set_st(timeout)
        found = []
        hexdata = "".join("%02X" % b for b in data)
        for n, (tx, rx) in enumerate(candidates):
            if progress and n % 8 == 0:
                progress(n / float(len(candidates)))
            if self.header != tx:
                self._cmd("ATSH%03X" % tx)
                self.header = tx
            lines = self._cmd(hexdata, timeout + 0.5)
            if rx in self._parse(lines):
                found.append((tx, rx))
                self.on_frame("RX", rx, b"\x7E")
        self._cmd("ATAR")
        self.filter = None
        return found

    @staticmethod
    def _isotp(frames):
        out, total = [], None
        for f in frames:
            if not f:
                continue
            kind = f[0] >> 4
            if kind == 0:
                n = f[0] & 0x0F
                return f[1:1 + n]
            if kind == 1 and len(f) > 2:
                total = ((f[0] & 0x0F) << 8) | f[1]
                out = list(f[2:])
            elif kind == 2:
                out += f[1:]
        if total is None:
            return None
        return out[:total]

    # ---------- K-line SSM (4800 бод) ----------
    def _kline_mode(self):
        if self.mode == "kline":
            return
        for c in ("ATSP3", "ATH1", "ATAL", "ATTAF0"):
            self._cmd(c)
        if not self._ok("ATIB48"):
            self._can_mode()
            raise ELMError("Адаптер не умеет K-line на 4800 бод (нужен ELM327 v1.4+ или J2534)")
        self._cmd("ATBI")
        self._reset_cache()
        self.mode = "kline"

    @property
    def kline_max_data(self):
        return 7

    def kline(self, packet, timeout=0.6):
        """packet = [0x80, dest, 0xF0, len, data..., checksum] — заголовок и сумму ставит сам ELM."""
        self._kline_mode()
        hdr = "%02X%02X%02X" % (packet[0], packet[1], packet[2])
        if self.header != hdr:
            self._cmd("ATSH" + hdr)
            self._cmd("ATSR%02X" % packet[2])
            self.header = hdr
        self._set_st(timeout)
        body = packet[3:-1]
        if len(body) > 7:
            raise ELMError("Пакет K-line длиннее 7 байт — ELM327 так не умеет")
        self.on_frame("TXK", 0, bytes(packet))
        lines = self._cmd("".join("%02X" % b for b in body), timeout + 2)
        out = bytearray()
        for line in lines:
            b = _hexbytes(line)
            if not b or len(b) < 4 or b[0] != 0x80:
                continue
            n = b[3]
            if len(b) == 4 + n:          # ELM убрал контрольную сумму — вернём её
                b = b + [sum(b) & 0xFF]
            out += bytes(b)
        if out:
            self.on_frame("RXK", 0, bytes(out))
        return bytes(out)
