"""Журнал сеанса: каждый кадр обмена с машиной пишется в файл logs/."""
import collections
import os
import threading
import time


def cleanup(folder, prefix, keep):
    """Оставляем только последние файлы, чтобы папка не разрасталась на слабых ноутбуках."""
    try:
        files = sorted(f for f in os.listdir(folder) if f.startswith(prefix))
        for f in files[:-keep]:
            os.remove(os.path.join(folder, f))
    except OSError:
        pass


class SessionLog:
    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        cleanup(folder, "session_", 40)
        self.path = os.path.join(folder, time.strftime("session_%Y%m%d_%H%M%S.txt"))
        self.lines = collections.deque(maxlen=3000)
        self.lock = threading.Lock()

    def log(self, kind, text):
        now = time.time()
        line = "%s.%03d %-4s %s" % (time.strftime("%H:%M:%S", time.localtime(now)),
                                     int((now % 1) * 1000), kind, text)
        with self.lock:
            self.lines.append(line)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    def frame(self, direction, can_id, data):
        self.log(direction, "%03X  %s" % (can_id, " ".join("%02X" % b for b in data)))

    def tail(self, n=300):
        with self.lock:
            return list(self.lines)[-n:]
