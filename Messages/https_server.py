"""Приём HTTPS-запросов с ограниченным числом обработчиков."""

import threading
from http.server import ThreadingHTTPServer


class BoundedHttpServer(ThreadingHTTPServer):
    max_clients = 32

    def __init__(self, address, handler):
        self.client_slots = threading.BoundedSemaphore(self.max_clients)
        super().__init__(address, handler)

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(8)
        return client, address

    def process_request(self, request, address):
        if not self.client_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.client_slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.client_slots.release()
