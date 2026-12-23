"""Проверки файлового архива и отдельного HTTP-маршрута журналов."""

import base64
import concurrent.futures
import http.client
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from . import diagnostics_archive as diagnostics
from .message_server import Archive, Handler, BoundedHttpServer


BOOT = "1234567890abcdef" * 2
STAMP = b"PETBOX-RECEIVED 2026-01-01T00:00:00.000Z\n"


def batch(seq, text=b"log\n"):
    return f"PETBOX-LOG {BOOT}{seq:016x}\n".encode("ascii") + text


def stored(body, stamp=STAMP):
    return body[:diagnostics.HEADER_BYTES] + stamp + body[diagnostics.HEADER_BYTES:] + (b"" if body.endswith(b"\n") else b"\n")


class ArchiveCheck(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.path = Path(data.name) / "diagnostics"
        time_patch = patch.object(diagnostics, "received_line", return_value=STAMP)
        time_patch.start()
        self.addCleanup(time_patch.stop)

    def archive(self, limit=4096, segment=1024):
        return diagnostics.DiagnosticsArchive(self.path, limit, segment)

    def files(self, device="a"):
        return sorted((self.path / device).glob("*.log"))

    def content(self, device="a"):
        return b"".join(path.read_bytes() for path in self.files(device))

    def size(self, device="a"):
        return sum(path.stat().st_size for path in (self.path / device).iterdir())

    def test_exact_duplicate_and_independent_devices(self):
        archive = self.archive()
        first = batch(1, b"\xff\x00log")
        archive.append("a", first)
        archive.append("a", first)
        archive = self.archive()
        archive.append("a", batch(1, b"different bytes"))
        archive.append("b", first)
        second = batch(2, b"new header-like text\n" + batch(88))
        archive.append("a", second)
        self.assertEqual(self.content(), stored(first) + stored(second))
        self.assertEqual(self.content("b"), stored(first))

    def test_receipt_timestamp_is_utc_and_not_replaced_by_retry(self):
        data = batch(1)
        self.archive().append("a", data)
        later = b"PETBOX-RECEIVED 2026-01-01T00:02:00.123Z\n"
        with patch.object(diagnostics, "received_line", return_value=later):
            restarted = self.archive()
            restarted.append("a", data)
            restarted.append("a", batch(2))
        self.assertEqual(self.content(), stored(data) + stored(batch(2), later))
        self.assertTrue(diagnostics.RECEIVED_LINE.fullmatch(later))

    def test_rotation_retains_newest_complete_batches_with_index_under_limit(self):
        archive = self.archive(limit=480, segment=220)
        rows = [batch(seq, b"x" * 32 + b"\n") for seq in range(1, 7)]
        for row in rows:
            archive.append("a", row)
            self.assertLessEqual(self.size(), 480)
        self.assertEqual(self.content(), b"".join(stored(row) for row in rows[-2:]))
        archive = self.archive(limit=480, segment=220)
        archive.append("a", rows[-2])
        self.assertEqual(self.content(), b"".join(stored(row) for row in rows[-2:]))
        later = batch(7)
        archive.append("a", later)
        self.assertLessEqual(self.size(), 480)
        self.assertTrue(self.content().endswith(stored(later)))

    def test_partial_text_and_index_recovery(self):
        archive = self.archive()
        first, second = batch(1), batch(2)
        archive.append("a", first)
        log = self.files()[0]
        index = log.with_suffix(".idx")
        original_index = index.read_bytes()
        with log.open("ab") as file:
            file.write(second[:65])
        with index.open("ab") as file:
            file.write(b"1234567890abcdef")
        archive = self.archive()
        archive.append("a", first)
        self.assertEqual(log.read_bytes(), stored(first))
        self.assertEqual(index.read_bytes(), original_index)
        archive.append("a", second)
        self.assertEqual(log.read_bytes(), stored(first) + stored(second))

    def test_retry_after_index_write_failure(self):
        archive = self.archive()
        first, second = batch(1), batch(2)
        archive.append("a", first)
        actual_write = diagnostics.write_record
        calls = 0

        def broken_write(file, data):
            nonlocal calls
            calls += 1
            if calls == 2:
                file.write(data[:12])
                file.flush()
                raise OSError("disk full")
            actual_write(file, data)

        with patch.object(diagnostics, "write_record", broken_write):
            with self.assertRaises(OSError):
                archive.append("a", second)
        archive.append("a", second)
        archive.append("a", second)
        self.assertEqual(self.content(), stored(first) + stored(second))

    def test_retry_after_committed_index_but_lost_response(self):
        archive = self.archive()
        first = batch(1)
        actual_write = diagnostics.write_record
        calls = 0

        def interrupted_confirmation(file, data):
            nonlocal calls
            calls += 1
            actual_write(file, data)
            if calls == 2:
                raise OSError("confirmation lost")

        with patch.object(diagnostics, "write_record", interrupted_confirmation):
            with self.assertRaises(OSError):
                archive.append("a", first)
        self.archive().append("a", first)
        self.assertEqual(self.content(), stored(first))

    def test_concurrent_retries_and_out_of_order_ids(self):
        archive = self.archive()
        first, second = batch(1), batch(2)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda _: archive.append("a", second), range(32)))
        archive.append("a", first)
        archive.append("a", second)
        self.assertEqual(self.content(), stored(second) + stored(first))

    def test_orphan_files_from_creation_or_eviction(self):
        archive = self.archive()
        archive.append("a", batch(1))
        directory = self.path / "a"
        (directory / "00000000000000000002.log").touch()
        (directory / "00000000000000000003.idx").touch()
        archive = self.archive()
        archive.append("a", batch(1))
        self.assertEqual(len(list(directory.iterdir())), 2)
        self.assertEqual(self.content(), stored(batch(1)))


class RouteCheck(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.path = Path(data.name)
        time_patch = patch.object(diagnostics, "received_line", return_value=STAMP)
        time_patch.start()
        self.addCleanup(time_patch.stop)
        self.server = BoundedHttpServer(("127.0.0.1", 0), Handler)
        self.server.archive = Archive(self.path)
        self.server.devices = {
            "a": {"token": "token-a", "peer": "b", "inbox": "test/a"},
            "b": {"token": "token-b", "peer": "a", "inbox": "test/b"},
        }
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method="POST", path="/diagnostics", body=None, token="token-a", media=diagnostics.DIAGNOSTICS_MEDIA):
        auth = base64.b64encode(("a:" + token).encode()).decode()
        headers = {"Authorization": "Basic " + auth, "Content-Type": media}
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()

    def test_route_authorization_and_no_read_or_pair_dependency(self):
        data = batch(1)
        self.assertEqual(self.request(body=data, token="invalid"), 401)
        self.assertFalse((self.path / "diagnostics").exists())
        self.assertEqual(self.request(body=data), 200)
        self.assertEqual(self.request(body=data), 200)
        self.assertEqual(self.request(method="GET"), 404)
        self.assertEqual(self.request(path="/diagnostics?device=b", body=data), 404)
        log = next((self.path / "diagnostics" / "a").glob("*.log"))
        self.assertEqual(log.read_bytes(), stored(data))
        self.assertFalse((self.path / "diagnostics" / "b").exists())

    def test_validation_and_storage_failure(self):
        self.assertEqual(self.request(body=b"invalid"), 400)
        self.assertEqual(self.request(body=batch(1).upper()), 400)
        self.assertEqual(self.request(body=batch(1, b"")), 400)
        self.assertEqual(self.request(body=batch(1, b"x" * diagnostics.DIAGNOSTICS_BODY_BYTES)), 413)
        self.assertEqual(self.request(body=batch(1), media="text/plain"), 415)
        with patch.object(self.server.archive.diagnostics, "append", side_effect=OSError("disk full")):
            self.assertEqual(self.request(body=batch(1)), 503)
        self.assertEqual(self.request(body=batch(1)), 200)


if __name__ == "__main__":
    unittest.main()
