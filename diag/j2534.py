"""Работа с адаптером через стандарт SAE J2534 (Tactrix OpenPort 2.0, Godiag GD101 и др.)."""
import ctypes
import struct
import time
from ctypes import Structure, byref, c_ubyte, c_ulong, create_string_buffer

ISO9141 = 3
ISO15765 = 6
ISO9141_NO_CHECKSUM = 0x200
PASS_FILTER = 1
SET_CONFIG = 0x02
CFG_LOOPBACK, CFG_P1_MAX, CFG_P3_MIN, CFG_P4_MIN, CFG_PARITY, CFG_DATA_BITS = 0x03, 0x07, 0x0A, 0x0C, 0x16, 0x20
ISO15765_FRAME_PAD = 0x40
FLOW_CONTROL_FILTER = 3
TX_MSG_TYPE = 0x01
START_OF_MESSAGE = 0x02
READ_VBATT = 0x03
CLEAR_RX_BUFFER = 0x08
CLEAR_MSG_FILTERS = 0x0A
ERR_BUFFER_EMPTY = 0x10
ERR_TIMEOUT = 0x09
MAX_FILTERS = 8


class PASSTHRU_MSG(Structure):
    _fields_ = [
        ("ProtocolID", c_ulong),
        ("RxStatus", c_ulong),
        ("TxFlags", c_ulong),
        ("Timestamp", c_ulong),
        ("DataSize", c_ulong),
        ("ExtraDataIndex", c_ulong),
        ("Data", c_ubyte * 4128),
    ]


class SCONFIG(Structure):
    _fields_ = [("Parameter", c_ulong), ("Value", c_ulong)]


class SCONFIG_LIST(Structure):
    _fields_ = [("NumOfParams", c_ulong), ("ConfigPtr", ctypes.POINTER(SCONFIG))]


class J2534Error(Exception):
    pass


def python_bits():
    return struct.calcsize("P") * 8


def list_devices():
    """Ищет установленные драйверы J2534 в реестре Windows."""
    devices = []
    try:
        import winreg
    except ImportError:
        return devices
    seen = set()
    for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\PassThruSupport.04.04",
                                  0, winreg.KEY_READ | view)
        except OSError:
            continue
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                key = winreg.OpenKey(root, sub, 0, winreg.KEY_READ | view)
                lib = winreg.QueryValueEx(key, "FunctionLibrary")[0]
                try:
                    name = winreg.QueryValueEx(key, "Name")[0]
                except OSError:
                    name = sub
            except OSError:
                continue
            if lib.lower() in seen:
                continue
            seen.add(lib.lower())
            bits = 32 if view == winreg.KEY_WOW64_32KEY else 64
            devices.append({"id": lib, "name": "%s (%d-бит драйвер)" % (name, bits), "bits": bits})
    return devices


class J2534Transport:
    """Обмен по ISO 15765 (CAN 500 кбит/с) через J2534."""

    def __init__(self, dll_path, on_frame=None):
        self.dll_path = dll_path
        self.on_frame = on_frame or (lambda *a: None)
        self.dll = None
        self.device = c_ulong(0)
        self.channel = c_ulong(0)
        self.pairs = None
        self.name = dll_path
        self.max_payload = 4000
        self.kchan = None

    # --- служебное ---
    def _err(self, code, where):
        if code == 0:
            return
        text = create_string_buffer(256)
        try:
            self.dll.PassThruGetLastError(text)
            msg = text.value.decode("latin-1", "replace")
        except Exception:
            msg = ""
        raise J2534Error("%s: ошибка J2534 0x%02X %s" % (where, code, msg))

    def open(self):
        try:
            self.dll = ctypes.WinDLL(self.dll_path)
        except OSError as e:
            if getattr(e, "winerror", None) == 193:
                raise J2534Error(
                    "Драйвер адаптера и Python разной разрядности (Python %d-бит). "
                    "Запустите программу через 32-битный Python: см. README, раздел «Разрядность»."
                    % python_bits())
            raise J2534Error("Не удалось загрузить драйвер %s: %s" % (self.dll_path, e))
        self._err(self.dll.PassThruOpen(None, byref(self.device)), "Открытие адаптера")
        self._err(self.dll.PassThruConnect(self.device, ISO15765, 0, 500000, byref(self.channel)),
                  "Подключение к шине CAN")

    def close(self):
        if not self.dll:
            return
        if self.kchan is not None:
            try:
                self.dll.PassThruDisconnect(self.kchan)
            except Exception:
                pass
            self.kchan = None
        try:
            self.dll.PassThruDisconnect(self.channel)
        except Exception:
            pass
        try:
            self.dll.PassThruClose(self.device)
        except Exception:
            pass
        self.dll = None

    def read_voltage(self):
        v = c_ulong(0)
        try:
            if self.dll.PassThruIoctl(self.device, READ_VBATT, None, byref(v)) == 0:
                return round(v.value / 1000.0, 2)
        except Exception:
            pass
        return None

    def _make_msg(self, can_id, data):
        msg = PASSTHRU_MSG()
        msg.ProtocolID = ISO15765
        msg.TxFlags = ISO15765_FRAME_PAD
        raw = list(can_id.to_bytes(4, "big")) + list(data)
        msg.DataSize = len(raw)
        for i, b in enumerate(raw):
            msg.Data[i] = b
        return msg

    def _set_filters(self, pairs):
        if self.pairs == pairs:
            return
        self._err(self.dll.PassThruIoctl(self.channel, CLEAR_MSG_FILTERS, None, None), "Сброс фильтров")
        for tx, rx in pairs:
            mask = self._make_msg(0xFFFFFFFF, [])
            pattern = self._make_msg(rx, [])
            flow = self._make_msg(tx, [])
            fid = c_ulong(0)
            self._err(self.dll.PassThruStartMsgFilter(self.channel, FLOW_CONTROL_FILTER, byref(mask),
                                                      byref(pattern), byref(flow), byref(fid)),
                      "Фильтр 0x%03X/0x%03X" % (tx, rx))
        self.pairs = pairs

    def request(self, pairs, tx, data, timeout=0.3, expect=None):
        """Отправить запрос на CAN ID tx, собрать ответы от блоков из pairs.

        pairs — список (id запроса, id ответа), не больше MAX_FILTERS.
        Возвращает список (id ответа, bytes).
        """
        pairs = tuple(pairs)
        self._set_filters(pairs)
        self.dll.PassThruIoctl(self.channel, CLEAR_RX_BUFFER, None, None)
        msg = self._make_msg(tx, data)
        num = c_ulong(1)
        self.on_frame("TX", tx, bytes(data))
        self._err(self.dll.PassThruWriteMsgs(self.channel, byref(msg), byref(num), 200), "Отправка")
        wanted = {rx for _, rx in pairs}
        if expect is None and len(pairs) == 1:
            expect = pairs[0][1]
        results = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            rmsg = PASSTHRU_MSG()
            n = c_ulong(1)
            code = self.dll.PassThruReadMsgs(self.channel, byref(rmsg), byref(n), 20)
            if code not in (0, ERR_BUFFER_EMPTY, ERR_TIMEOUT) and n.value == 0:
                self._err(code, "Чтение")
            if n.value == 0:
                continue
            if rmsg.RxStatus & (TX_MSG_TYPE | START_OF_MESSAGE) or rmsg.DataSize <= 4:
                continue
            raw = bytes(rmsg.Data[:rmsg.DataSize])
            can_id = int.from_bytes(raw[:4], "big")
            payload = raw[4:]
            self.on_frame("RX", can_id, payload)
            if can_id not in wanted:
                continue
            # 7F xx 78 — блок просит подождать
            if len(payload) >= 3 and payload[0] == 0x7F and payload[2] == 0x78:
                deadline = time.time() + 3.0
                continue
            results.append((can_id, payload))
            if expect is not None and can_id == expect:
                break
        return results

    # ---------- K-line (ISO 9141, 4800 бод) для старых блоков Subaru (SSM) ----------
    def _open_kline(self):
        if self.kchan is not None:
            return
        ch = c_ulong(0)
        self._err(self.dll.PassThruConnect(self.device, ISO9141, ISO9141_NO_CHECKSUM, 4800, byref(ch)),
                  "Подключение K-line")
        items = (SCONFIG * 6)(SCONFIG(CFG_P1_MAX, 1), SCONFIG(CFG_P3_MIN, 1), SCONFIG(CFG_P4_MIN, 0),
                              SCONFIG(CFG_LOOPBACK, 1), SCONFIG(CFG_DATA_BITS, 0), SCONFIG(CFG_PARITY, 0))
        lst = SCONFIG_LIST(6, ctypes.cast(items, ctypes.POINTER(SCONFIG)))
        self._err(self.dll.PassThruIoctl(ch, SET_CONFIG, byref(lst), None), "Настройка K-line")
        mask, pattern, fid = PASSTHRU_MSG(), PASSTHRU_MSG(), c_ulong(0)
        for m in (mask, pattern):
            m.ProtocolID, m.DataSize, m.Data[0] = ISO9141, 1, 0
        self._err(self.dll.PassThruStartMsgFilter(ch, PASS_FILTER, byref(mask), byref(pattern), None,
                                                  byref(fid)), "Фильтр K-line")
        self.kchan = ch

    def kline(self, packet, timeout=0.6):
        """Отправить готовый пакет SSM по K-line, вернуть все принятые байты (с эхом запроса)."""
        self._open_kline()
        self.dll.PassThruIoctl(self.kchan, CLEAR_RX_BUFFER, None, None)
        msg = PASSTHRU_MSG()
        msg.ProtocolID = ISO9141
        msg.DataSize = len(packet)
        for i, b in enumerate(packet):
            msg.Data[i] = b
        num = c_ulong(1)
        self.on_frame("TXK", 0, bytes(packet))
        self._err(self.dll.PassThruWriteMsgs(self.kchan, byref(msg), byref(num), 500), "Отправка K-line")
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = PASSTHRU_MSG()
            n = c_ulong(1)
            self.dll.PassThruReadMsgs(self.kchan, byref(r), byref(n), 30)
            if n.value and r.DataSize:
                buf += bytes(r.Data[:r.DataSize])
        if buf:
            self.on_frame("RXK", 0, bytes(buf))
        return bytes(buf)
