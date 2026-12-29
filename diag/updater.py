"""Самообновление: свежие базы датчиков Subaru и новая версия самой программы."""
import io
import json
import os
import shutil
import time
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

DEFAULT_SOURCES = {
    "_как_заполнять": "logger — ссылки на файлы описаний RomRaider (logger*.xml или .zip). "
                      "app_zip — ссылка на zip новой версии программы (например, архив вашего репозитория на GitHub).",
    "logger": [
        "https://raw.githubusercontent.com/Merp/SubaruDefs/Alpha/RomRaider/logger/logger_METRIC_EN_v290.xml",
    ],
    "app_zip": "",
    "repo": "",
    "branch": "main",
}

KEEP = {".gitignore", "data/modules.json", "data/dtc_custom.json", "data/learned.json", "data/update_sources.json",
        "data/settings.json", "data/sync.json", "data/service_backup.json", "data/kb_modules.json",
        "data/kb_codes.json", "data/kb_fixes.json"}


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "SubaruDiag"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def sources(base):
    path = os.path.join(base, "data", "update_sources.json")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_SOURCES, f, ensure_ascii=False, indent=2)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _logger_version(data):
    import re
    m = re.search(rb"VERSION\s+v?(\d+)", data[:2000]) or re.search(rb"_v(\d+)", data[:2000])
    return int(m.group(1)) if m else 0


def update_defs(base, current_version):
    """Скачивает описания RomRaider; оставляет только если они новее текущих и читаются."""
    folder = os.path.join(base, "data", "romraider")
    os.makedirs(folder, exist_ok=True)
    report = []
    best = current_version or 0
    for url in sources(base).get("logger", []):
        try:
            raw = _get(url)
            files = []
            if raw[:2] == b"PK":
                z = zipfile.ZipFile(io.BytesIO(raw))
                files = [(os.path.basename(n), z.read(n)) for n in z.namelist()
                         if n.lower().endswith(".xml") and "logger" in n.lower() and "metric" in n.lower()]
            else:
                files = [(os.path.basename(url.split("?")[0]), raw)]
            for name, data in files:
                ET.fromstring(data)  # проверка, что файл целый
                ver = _logger_version(data)
                if ver > best or not os.path.exists(os.path.join(folder, name)):
                    with open(os.path.join(folder, name), "wb") as f:
                        f.write(data)
                    report.append("Загружено: %s (версия %s)" % (name, ver))
                    best = max(best, ver)
                else:
                    report.append("Уже актуально: %s (версия %s)" % (name, ver))
        except Exception as e:
            report.append("Не удалось: %s — %s" % (url, e))
    return report


def _vtuple(v):
    out = []
    for part in str(v).split("."):
        try:
            out.append(int("".join(ch for ch in part if ch.isdigit()) or 0))
        except ValueError:
            out.append(0)
    return tuple(out)


def local_version(base):
    try:
        with open(os.path.join(base, "version.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"version": "0"}


def _repo(base):
    src = sources(base)
    repo = (src.get("repo") or "").strip().strip("/")
    if repo.startswith("https://github.com/"):
        repo = repo[len("https://github.com/"):].strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    return repo, (src.get("branch") or "main").strip()


def check_app(base):
    """Есть ли на GitHub версия новее. -> {available, version, notes, current}."""
    cur = local_version(base)
    repo, branch = _repo(base)
    if not repo:
        return {"available": False, "configured": False, "current": cur.get("version")}
    raw = _get("https://raw.githubusercontent.com/%s/%s/version.json?t=%d" % (repo, branch, int(time.time())), 15)
    remote = json.loads(raw.decode("utf-8"))
    return {"available": _vtuple(remote.get("version")) > _vtuple(cur.get("version")), "configured": True,
            "current": cur.get("version"), "version": remote.get("version"), "notes": remote.get("notes", ""),
            "repo": repo}


def update_app(base):
    src = sources(base)
    repo, branch = _repo(base)
    url = src.get("app_zip", "").strip()
    if repo:
        url = "https://github.com/%s/archive/refs/heads/%s.zip" % (repo, branch)
    if not url:
        return ["Репозиторий для обновлений не задан."]
    raw = _get(url, 120)
    z = zipfile.ZipFile(io.BytesIO(raw))
    names = [n for n in z.namelist() if n.endswith("main.py")]
    if not names:
        return ["В архиве нет main.py — это не SubaruDiag."]
    root = names[0][:-len("main.py")]
    backup = os.path.join(base, "backup", time.strftime("%Y%m%d_%H%M%S"))
    changed = 0
    for n in z.namelist():
        if not n.startswith(root) or n.endswith("/"):
            continue
        rel = n[len(root):].replace("\\", "/")
        if rel in KEEP or rel.startswith(("logs/", "reports/", "backup/", "data/outbox/", "data/roms/", "python/", "share/", "window/")):
            continue
        dst = os.path.join(base, rel)
        if os.path.exists(dst):
            os.makedirs(os.path.dirname(os.path.join(backup, rel)), exist_ok=True)
            shutil.copy2(dst, os.path.join(backup, rel))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(z.read(n))
        changed += 1
    return ["Обновлено файлов: %d. Старая версия сохранена в %s." % (changed, backup)]
