from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from voice_history import VoiceHistory


class VoiceHistoryCheck(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "dialog.sqlite3"

    def test_restart_recovers_last_twelve_turns_for_same_token(self):
        history = VoiceHistory(self.path)
        turns = tuple((f"Включи трек {index}", "Включаю") for index in range(16))
        history.save("first", turns)
        restarted = VoiceHistory(self.path)
        self.assertEqual(restarted.load("first"), turns[-12:])
        self.assertEqual(restarted.load("second"), ())
        restarted.delete("first")
        self.assertEqual(history.load("first"), ())

    def test_turn_refreshes_expiry_and_limit_keeps_recent_conversations(self):
        history = VoiceHistory(self.path, ttl_seconds=60, limit=2)
        turns = (("Привет", "Привет"),)
        with patch("voice_history.time.time", return_value=100):
            history.save("first", turns)
            history.save("second", turns)
        with patch("voice_history.time.time", return_value=120):
            history.save("first", turns)
            history.save("third", turns)
            self.assertEqual(history.load("second"), ())
        with patch("voice_history.time.time", return_value=160):
            self.assertEqual(history.load("first"), turns)
        with patch("voice_history.time.time", return_value=180):
            self.assertEqual(VoiceHistory(self.path).load("first"), ())

    def test_memory_selects_recent_and_related_excerpts_after_restart(self):
        memory = VoiceHistory(self.path)
        with patch("voice_history.time.time", return_value=100):
            memory.remember_exchange("luna", "old", "На выходных наблюдали сову", "Запомнила.")
            for index in range(5):
                memory.remember_exchange("luna", "other", f"Обсудили погоду {index}", "Было солнечно.")
            memory.remember_exchange("luna", "current", "Разговор о снегопаде", "Сегодня холодно.")
            memory.remember_exchange("musya", "old", "Мы наблюдали сову в парке", "Запомнила.")
            memory.remember_exchange("luna", "shorten", "начало " + "середина " * 85 + "важный конец",
                                      "голова " + "слово " * 90 + "заметка после")
        with patch("voice_history.time.time", return_value=100 + 2 * 86400):
            recent = VoiceHistory(self.path).recall("luna", "current", "Что знаешь про сову?")
        self.assertIn("На выходных наблюдали сову", [item["question"] for item in recent])
        self.assertNotIn("Мы наблюдали сову в парке", [item["question"] for item in recent])
        self.assertNotIn("Разговор о снегопаде", [item["question"] for item in recent])
        self.assertTrue(recent[-1]["question"].endswith("важный конец"))
        self.assertTrue(recent[-1]["answer"].endswith("заметка после"))
        self.assertLessEqual(len(recent[-1]["question"]), 260)
        self.assertLessEqual(len(recent[-1]["answer"]), 340)
        with patch("voice_history.time.time", return_value=100 + 30 * 86400):
            self.assertEqual(VoiceHistory(self.path).recall("luna", "current", "Что знаешь про сову?"), [])


if __name__ == "__main__":
    unittest.main()
