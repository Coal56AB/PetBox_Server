"""Сигналы об изменениях удалённых настроек через действующий брокер."""

import logging
import os
from pathlib import Path
import sys
from threading import Condition, Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Messages.message_server import Mosquitto


class SettingsNotifier:
    def __init__(self, config, base):
        topics = config["topics"]
        if not isinstance(topics, dict) or not topics or any(
                not isinstance(device, str) or not isinstance(topic, str) or not topic or
                len(topic.encode("utf-8")) >= 96 or any(char.isspace() or char in "#+" for char in topic)
                for device, topic in topics.items()):
            raise ValueError("Неверные темы уведомлений настроек")
        self.topics = dict(topics)
        options = dict(config)
        options["password"] = os.environ[config["password_env"]]
        self.publisher = Mosquitto(options, base / options["ca"])
        self.pending = set()
        self.condition = Condition()
        Thread(target=self.run, name="settings-mqtt", daemon=True).start()

    def notify(self, device):
        if device in self.topics:
            with self.condition:
                self.pending.add(device)
                self.condition.notify()

    def run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending)
                device = self.pending.pop()
            try:
                sent = self.publisher.publish(self.topics[device], b'{"event":"settings_changed"}')
            except (OSError, RuntimeError):
                sent = False
            if not sent:
                logging.warning("Не удалось оповестить колонку об изменении настроек")
