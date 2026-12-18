"""Привилегированный исполнитель заранее настроенных голосовых профилей."""
import argparse
from contextlib import contextmanager, closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time

from services import read_json, voice_configuration, local_request, ServiceError


BACKENDS = {"stt_backend": {"groq", "cloud", "gigaam", "vosk"},
            "llm_backend": {"pool", "local", "openai"},
            "tts_backend": {"piper", "openai", "command"},
            "cloud_stt_fallback": {"vosk", "gigaam", None},
            "cloud_stt_corroboration": {"vosk", None}}


def apply_preset(source, changes):
    """Профиль выбирается только из конфигурации администратора сервера."""
    config = dict(source)
    for key, value in changes.items():
        if key in BACKENDS and isinstance(value, (str, type(None))) and value in BACKENDS[key]:
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value
        elif key == "piper_rate" and type(value) in (float, int) and 0.75 <= value <= 1.5:
            config["piper"] = dict(config["piper"], rate=value)
        elif key == "cloud_stt_streaming" and type(value) is bool:
            config[key] = value
        elif key == "gigaam_threads" and type(value) is int and value in (1, 2):
            config[key] = value
        elif key == "llm_order" and isinstance(value, list) and all(isinstance(item, str) for item in value):
            providers = {item["provider"] + "/" + item["model"]: item for item in config.get("llm", [])}
            if not value or len(set(value)) != len(value) or set(value) != set(providers):
                raise ValueError("Неверный список настроенных моделей")
            config["llm"] = [providers[item] for item in value]
        else:
            raise ValueError("Недопустимый параметр профиля")
    if config.get("stt_backend") != "groq" or config.get("cloud_stt_fallback") != "gigaam":
        config.pop("cloud_stt_corroboration", None)
    return config


def atomic_bytes(path, data, mode=None):
    """Перезапись в том же каталоге с сохранением владельца и режима файла."""
    original = path.stat() if path.exists() else None
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            if original is not None:
                os.fchown(file.fileno(), original.st_uid, original.st_gid)
                os.fchmod(file.fileno(), mode if mode is not None else original.st_mode & 0o777)
            elif mode is not None:
                os.fchmod(file.fileno(), mode)
        except BaseException:
            temporary.unlink()
            raise
    try:
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def publish(device):
    path = Path(device["voice_config"])
    status = Path(device["voice_status"])
    atomic_bytes(status, json.dumps(voice_configuration(path), ensure_ascii=False).encode("utf-8"), 0o644)


def restart(device):
    unit = device["unit"]
    if not re.fullmatch(r"petbox-(?:voice|profile@[A-Za-z0-9_-]+)\.service", unit):
        raise ValueError("Недопустимая служба")
    subprocess.run(["/usr/bin/systemctl", "restart", unit], check=True, timeout=45,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.monotonic() + 40
    while time.monotonic() < end:
        try:
            result = local_request(device["voice_monitor"], "/events")
            if result.get("status", {}).get("started_at"):
                return
        except ServiceError:
            pass
        time.sleep(1)
    raise RuntimeError("Голосовой шлюз не запустился")


def run_job(device, preset):
    path = Path(device["voice_config"])
    backup = path.with_name(path.name + ".web-backup")
    if backup.exists():
        raise RuntimeError("Требуется восстановление предыдущей конфигурации")
    original = path.read_bytes()
    source = read_json(path)
    changed = apply_preset(source, preset["changes"])
    atomic_bytes(backup, original, 0o600)
    try:
        atomic_bytes(path, json.dumps(changed, ensure_ascii=False, indent=2).encode("utf-8"))
        restart(device)
        publish(device)
    except BaseException:
        atomic_bytes(path, original)
        restart(device)
        backup.unlink()
        raise
    else:
        backup.unlink()


def recover(device):
    path = Path(device["voice_config"])
    backup = path.with_name(path.name + ".web-backup")
    if backup.exists():
        atomic_bytes(path, backup.read_bytes())
        restart(device)
        backup.unlink()


@contextmanager
def job_database(path):
    # SQLite создаёт WAL от владельца существующей базы, пока привилегии снижены.
    owner = Path(path).stat()
    uid, gid = os.geteuid(), os.getegid()
    try:
        os.setegid(owner.st_gid)
        os.seteuid(owner.st_uid)
        with closing(sqlite3.connect(path, timeout=8)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db
    finally:
        os.seteuid(uid)
        os.setegid(gid)


def process(config):
    devices = config["devices"]
    database = config["database"]
    # После неожиданного завершения сначала восстанавливается предыдущая конфигурация.
    for device in devices.values():
        recover(device)
        publish(device)
    with job_database(database) as db:
        db.execute("UPDATE web_voice_jobs SET state='failed',detail='interrupted' WHERE state='running'")
    while True:
        with job_database(database) as db:
            row = db.execute("SELECT * FROM web_voice_jobs WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:
                break
            db.execute("UPDATE web_voice_jobs SET state='running' WHERE id=? AND state='queued'", (row["id"],))
        device = devices.get(row["device"])
        preset = device.get("presets", {}).get(row["preset"]) if device else None
        try:
            if not preset:
                raise ValueError("Профиль не зарегистрирован")
            run_job(device, preset)
            outcome, detail = "done", ""
        except Exception:
            outcome, detail = "failed", "profile_failed"
        with job_database(database) as db:
            db.execute("UPDATE web_voice_jobs SET state=?,detail=? WHERE id=?", (outcome, detail, row["id"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    arguments = parser.parse_args()
    process(read_json(arguments.config))
