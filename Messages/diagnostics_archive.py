"""Циклический файловый архив журналов по устройствам."""

import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


DIAGNOSTICS_MEDIA = "application/vnd.petbox.diagnostics"
DIAGNOSTICS_BODY_BYTES = 16 * 1024
DIAGNOSTICS_LIMIT_BYTES = 1024 ** 3
SEGMENT_BYTES = 1024 ** 2
HEADER = re.compile(rb"PETBOX-LOG ([0-9a-f]{48})\n")
INDEX_ROW = re.compile(rb"([0-9a-f]{48}) ([0-9]{1,10}) ([0-9]{1,10})\n")
SEGMENT_NAME = re.compile(r"([0-9]{20})\.(log|idx)")
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{1,36}")
HEADER_BYTES = len(b"PETBOX-LOG ") + 48 + 1
RECEIVED_LINE = re.compile(rb"PETBOX-RECEIVED [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z\n")
RECEIVED_BYTES = len(b"PETBOX-RECEIVED 2000-01-01T00:00:00.000Z\n")
RECORD_MAX_BYTES = DIAGNOSTICS_BODY_BYTES + RECEIVED_BYTES + 1
INDEX_ROW_BYTES = 80
MAX_BOOT_RANGES = 16


class InvalidBatch(ValueError):
    pass


def sync_directory(path):
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def private_directory(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if not path.is_dir() or path.is_symlink():
            raise OSError("diagnostics directory unavailable")
    else:
        # После сбоя имя каталога также должно пережить перезапуск.
        sync_directory(path.parent)


def write_record(file, data):
    if file.write(data) != len(data):
        raise OSError("incomplete diagnostics write")
    file.flush()
    os.fsync(file.fileno())


def index_row(batch, offset, length):
    return batch + f" {offset} {length}\n".encode("ascii")


def received_line():
    utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return f"PETBOX-RECEIVED {utc}\n".encode("ascii")


@dataclass
class Segment:
    number: int
    log: Path
    index: Path
    size: int = 0
    index_size: int = 0
    ranges: dict = field(default_factory=dict)
    last_id: bytes = b""

    @property
    def total(self):
        return self.size + self.index_size

    def observe(self, batch):
        self.last_id = batch
        if self.ranges is None:
            return
        boot, seq = batch[:32], int(batch[32:], 16)
        if boot in self.ranges:
            low, high = self.ranges[boot]
            self.ranges[boot] = min(low, seq), max(high, seq)
        elif len(self.ranges) < MAX_BOOT_RANGES:
            self.ranges[boot] = seq, seq
        else:
            # Ограниченный кэш диапазонов не заменяет точную проверку индекса.
            self.ranges = None

    def contains(self, batch):
        if batch == self.last_id:
            return True
        if self.ranges is not None:
            bounds = self.ranges.get(batch[:32])
            if bounds is None or not bounds[0] <= int(batch[32:], 16) <= bounds[1]:
                return False
        with self.index.open("rb") as file:
            return any(row.startswith(batch + b" ") for row in file)

    def recover(self):
        # Индекс содержит только границы, для которых текст уже записан и синхронизирован.
        with self.log.open("r+b") as text, self.index.open("r+b") as entries:
            available = os.fstat(text.fileno()).st_size
            index_available = os.fstat(entries.fileno()).st_size
            while True:
                row = entries.readline(INDEX_ROW_BYTES)
                if not row:
                    break
                match = INDEX_ROW.fullmatch(row)
                valid = False
                if match:
                    batch, offset, length = match.groups()
                    offset, length = int(offset), int(length)
                    if (offset == self.size and HEADER_BYTES + RECEIVED_BYTES < length <= RECORD_MAX_BYTES and
                            offset + length <= available):
                        text.seek(offset)
                        valid = (text.read(HEADER_BYTES) == b"PETBOX-LOG " + batch + b"\n" and
                                 RECEIVED_LINE.fullmatch(text.read(RECEIVED_BYTES)) is not None)
                if not valid:
                    if entries.tell() != index_available:
                        raise OSError("invalid diagnostics index")
                    # Незавершённая последняя запись не подтверждает хвост текста.
                    entries.truncate(self.index_size)
                    break
                self.size += length
                self.index_size += len(row)
                self.observe(batch)
            if available != self.size:
                text.truncate(self.size)
            # После восстановления подтверждения вновь опираются на устойчивое состояние обоих файлов.
            text.flush()
            os.fsync(text.fileno())
            entries.flush()
            os.fsync(entries.fileno())

    def append(self, batch, data, row):
        with self.log.open("ab") as text, self.index.open("ab") as entries:
            write_record(text, data)
            write_record(entries, row)
        self.size += len(data)
        self.index_size += len(row)
        self.observe(batch)


class DeviceArchive:
    def __init__(self, path, limit, segment_bytes):
        self.path = path
        self.limit = limit
        self.segment_bytes = segment_bytes
        self.lock = threading.Lock()
        self.segments = []
        self.ready = False

    def segment(self, number):
        stem = f"{number:020d}"
        return Segment(number, self.path / (stem + ".log"), self.path / (stem + ".idx"))

    def remove(self, segment):
        # После сбоя между удалениями индекс без текста означает вытесненный сегмент.
        segment.log.unlink()
        segment.index.unlink()
        sync_directory(self.path)

    def recover(self):
        private_directory(self.path.parent)
        private_directory(self.path)
        numbers = sorted({int(match[1]) for path in self.path.iterdir()
                          if (match := SEGMENT_NAME.fullmatch(path.name))})
        self.segments = []
        for number in numbers:
            segment = self.segment(number)
            if not segment.log.exists():
                segment.index.unlink()
                sync_directory(self.path)
                continue
            if not segment.index.exists():
                if segment.log.stat().st_size:
                    raise OSError("diagnostics index missing")
                segment.log.unlink()
                sync_directory(self.path)
                continue
            segment.recover()
            self.segments.append(segment)
        total = sum(segment.total for segment in self.segments)
        while total > self.limit and self.segments:
            oldest = self.segments.pop(0)
            total -= oldest.total
            self.remove(oldest)
        sync_directory(self.path)
        self.ready = True

    def create(self, number):
        segment = self.segment(number)
        for path in (segment.log, segment.index):
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
        sync_directory(self.path)
        self.segments.append(segment)
        return segment

    def append(self, batch, data):
        with self.lock:
            try:
                if not self.ready:
                    self.recover()
                if any(segment.contains(batch) for segment in reversed(self.segments)):
                    return
                active = self.segments[-1] if self.segments else None
                size = active.size if active else 0
                row = index_row(batch, size, len(data))
                additional = len(data) + len(row)
                total = sum(segment.total for segment in self.segments)
                # При достижении границы запись начинается в новом файле целиком.
                if active and (active.total + additional > self.segment_bytes or
                               active.total + additional > self.limit):
                    active = None
                if active is None:
                    row = index_row(batch, 0, len(data))
                    additional = len(data) + len(row)
                if additional > self.limit:
                    raise OSError("diagnostics batch exceeds archive limit")
                number = self.segments[-1].number + 1 if self.segments else 1
                while total + additional > self.limit:
                    oldest = self.segments.pop(0)
                    total -= oldest.total
                    self.remove(oldest)
                if active is None:
                    active = self.create(number)
                active.append(batch, data, row)
            except OSError:
                # Следующий запрос проверяет диск, в том числе при неполной записи индекса.
                self.ready = False
                raise


class DiagnosticsArchive:
    def __init__(self, path, limit=DIAGNOSTICS_LIMIT_BYTES, segment_bytes=SEGMENT_BYTES):
        if not 0 < segment_bytes <= limit:
            raise ValueError("invalid diagnostics archive limit")
        self.path = Path(path)
        self.limit = limit
        self.segment_bytes = segment_bytes
        self.devices = {}
        self.lock = threading.Lock()

    def append(self, device, body):
        header = HEADER.match(body)
        if (not DEVICE_ID.fullmatch(device) or len(body) > DIAGNOSTICS_BODY_BYTES or
                not header or header.end() == len(body)):
            raise InvalidBatch("invalid diagnostics batch")
        with self.lock:
            archive = self.devices.get(device)
            if archive is None:
                private_directory(self.path)
                archive = DeviceArchive(self.path / device, self.limit, self.segment_bytes)
                self.devices[device] = archive
        # Серверная UTC-метка доступна даже у записей без синхронизированного RTC колонки.
        data = body[:header.end()] + received_line() + body[header.end():]
        # Дополнительный разделитель сохраняет читаемость между произвольными порциями текста.
        archive.append(header[1], data if data.endswith(b"\n") else data + b"\n")
