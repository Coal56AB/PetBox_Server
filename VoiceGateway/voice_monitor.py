"""Локальный журнал голосового шлюза без записи звука и реплик на диск."""

from collections import deque
from datetime import datetime, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Lock, Thread
import time


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def valid_trace_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value) is not None


def technical_trace(event):
    # В постоянный журнал попадают только технические данные запроса.
    fields = ("id", "time", "dialogue_entry", "route", "voice_mode", "request_bytes", "response_bytes",
              "response_expected_bytes", "response_status", "output", "pcm_stream", "streamed_reply",
              "interrupted", "interrupted_phase", "reply_ready_ms", "timings")
    result = {key: event[key] for key in fields if key in event}
    if valid_trace_id(event.get("trace_id")):
        result["trace_id"] = event["trace_id"]
    if "error" in event:
        error = str(event["error"])
        result["error"] = error if re.fullmatch(r"[a-z0-9_]{1,80}", error) else "other"
    return result


class VoiceMonitor:
    def __init__(self, address, model, asr_model, llama_endpoint, record_audio=False):
        self.started = time.monotonic()
        self.started_at = timestamp()
        self.listen = f"https://{address[0]}:{address[1]}/speech"
        self.model = model
        self.asr_model = asr_model
        self.model_port = llama_endpoint[0] if llama_endpoint is not None else None
        self.events = deque(maxlen=50)
        self.record_audio = record_audio
        self.recordings = deque(maxlen=8)
        self.lock = Lock()
        self.requests = self.errors = 0
        self.active = None
        self.active_phase = self.active_bytes = self.active_total_bytes = None
        self.last_peer = self.last_seen = None

    def begin(self, peer, trace_id=None):
        with self.lock:
            self.requests += 1
            self.last_peer, self.last_seen = peer, timestamp()
            self.active = self.requests
            self.active_phase = self.active_bytes = self.active_total_bytes = None
            event = {"id": self.requests, "time": self.last_seen, "timings": {}}
            if valid_trace_id(trace_id):
                event["trace_id"] = trace_id
            return event

    def progress(self, event, phase, transferred=None, total=None):
        with self.lock:
            if event is not None and self.active == event["id"]:
                self.active_phase = phase
                self.active_bytes = transferred
                self.active_total_bytes = total

    def finish(self, event):
        with self.lock:
            self.events.append(event)
            self.active = self.active_phase = self.active_bytes = self.active_total_bytes = None
            if event.get("error"):
                self.errors += 1
        # systemd сохраняет строку по профилю и после перезапуска модели.
        try:
            print("voice_trace " + json.dumps(technical_trace(event), ensure_ascii=False, separators=(",", ":")), flush=True)
        except OSError:
            pass

    def capture(self, event, wav):
        if self.record_audio and event is not None:
            with self.lock:
                self.recordings.append((event["id"], wav))

    def recording(self, event_id):
        with self.lock:
            return next((wav for request, wav in self.recordings if request == event_id), None)

    def model_ready(self):
        if self.model_port is None:
            with self.lock:
                for event in reversed(self.events):
                    if "model_ms" in event["timings"]:
                        return "model_raw" in event
            return None
        connection = http.client.HTTPConnection("127.0.0.1", self.model_port, timeout=0.4)
        try:
            connection.request("GET", "/health")
            return connection.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()

    def snapshot(self):
        with self.lock:
            available = {request for request, _ in self.recordings}
            events = [dict(event, recording=True) if event["id"] in available else event for event in self.events]
            status = {
                "started_at": self.started_at,
                "uptime_seconds": int(time.monotonic() - self.started),
                "listen": self.listen,
                "asr_model": self.asr_model,
                "last_peer": self.last_peer,
                "last_seen": self.last_seen,
                "requests": self.requests,
                "errors": self.errors,
                "active": self.active,
                "active_phase": self.active_phase,
                "active_bytes": self.active_bytes,
                "active_total_bytes": self.active_total_bytes,
            }
        status["model_ready"] = self.model_ready()
        return {"events": events, "model": self.model, "status": status}


def audio_range(value, size):
    match = re.fullmatch(r"bytes=([0-9]{0,16})-([0-9]{0,16})", value)
    if not match:
        return None
    first, last = match.groups()
    if not first:
        suffix = int(last) if last else 0
        return (max(0, size - suffix), size - 1) if suffix else None
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    return (start, end) if start <= end else None


class MonitorHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(2)

    def log_message(self, _format, *_args):
        pass

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.send_error(403)
            return
        if self.path == "/":
            content = self.server.page
            media = "text/html; charset=utf-8"
        elif self.path == "/events":
            content = json.dumps(self.server.monitor.snapshot(), ensure_ascii=False).encode("utf-8")
            media = "application/json; charset=utf-8"
        else:
            recording = re.fullmatch(r"/audio/([1-9][0-9]{0,15})", self.path)
            content = self.server.monitor.recording(int(recording[1])) if recording else None
            if content is None:
                self.send_error(404)
                return
            media = "audio/wav"
        selected = memoryview(content)
        status = 200
        span = None
        ranges = self.headers.get_all("Range", []) if media == "audio/wav" else []
        if ranges:
            span = audio_range(ranges[0], len(content)) if len(ranges) == 1 else None
            if span is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(content)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = span
            selected = selected[start:end + 1]
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(selected)))
        if media == "audio/wav":
            self.send_header("Accept-Ranges", "bytes")
        if span is not None:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(content)}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(selected)


def start_monitor(port, monitor):
    page = Path(__file__).with_name("voice_monitor.html").read_bytes()
    server = ThreadingHTTPServer(("127.0.0.1", port), MonitorHandler)
    server.monitor = monitor
    server.page = page
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    return server
