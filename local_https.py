"""HTTPS локальной службы с проверкой имени сертификата и подключением к loopback."""

import http.client
import socket


class LoopbackHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, **kwargs):
        super().__init__(host, port, **kwargs)
        self._create_connection = self.connect_loopback

    @staticmethod
    def connect_loopback(address, timeout, source_address):
        return socket.create_connection(("127.0.0.1", address[1]), timeout, source_address)
