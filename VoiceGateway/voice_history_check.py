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


if __name__ == "__main__":
    unittest.main()
