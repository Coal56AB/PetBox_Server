from contextlib import closing
from pathlib import Path
import json
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from voice_history import MEMORY_PROMPT_CHARS, VoiceHistory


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

    def test_web_history_survives_expiry_of_short_dialogue_and_keeps_context_bounded(self):
        history = VoiceHistory(self.path, ttl_seconds=60)
        turns = tuple((f"Вопрос {index}", "Ответ") for index in range(70))
        with patch("voice_history.time.time", return_value=100):
            history.save("web", turns, web=True)
            history.save("device", turns)
        with patch("voice_history.time.time", return_value=100 + 2 * 86400):
            restarted = VoiceHistory(self.path)
            self.assertEqual(restarted.load("web", web=True), turns[-64:])
            self.assertEqual(restarted.load("web"), turns[-12:])
            self.assertEqual(restarted.load("device"), ())

    def test_memory_selects_recent_and_related_details_after_restart(self):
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
        self.assertGreater(len(recent[-1]["question"]), 260)
        self.assertGreater(len(recent[-1]["answer"]), 340)
        with patch("voice_history.time.time", return_value=100 + 365 * 86400):
            self.assertEqual(VoiceHistory(self.path).recall("luna", "current", "Что знаешь про сову?"), [])

    def test_migration_preserves_existing_memory_and_profile_scope(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE voice_memory (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, token TEXT NOT NULL, expires_at REAL NOT NULL,
                    question TEXT NOT NULL, answer TEXT NOT NULL
                )
            """)
            db.execute("INSERT INTO voice_memory VALUES (1,'luna','old',?,'Помню сов','Запомнила')", (100 + 30 * 86400,))
        with patch("voice_history.time.time", return_value=100 + 40 * 86400):
            memory = VoiceHistory(self.path)
            self.assertEqual(memory.recall("luna", "new", "Про сов?"), [{"question": "Помню сов", "answer": "Запомнила"}])
            self.assertEqual(memory.recall("musya", "new", "Про сов?"), [])

    @patch("voice_history.MEMORY_RECENT_RAW", 2)
    @patch("voice_history.MEMORY_BATCH", 2)
    def test_compaction_retrieves_topics_by_meaning_merges_corrections_and_keeps_recent_raw(self):
        memory = VoiceHistory(self.path)
        exchanges = (("В школе ходили на выставку", "Было интересно"),
                     ("Дома держу сельских голубей", "Запомнила"),
                     ("Увидели снег", "Холодно"), ("У меня новое хобби", "Расскажи"))
        for question, answer in exchanges:
            memory.remember_exchange("luna", "first", question, answer)
        memory.remember_exchange("musya", "old", "У нас кот", "Понятно")
        first = {"digest": "Владелец держит голубей. Обсуждение выставки осталось открытым.",
                 "topics": [{"title": "Домашние голуби", "summary": "Держит сельских голубей",
                             "aliases": ["Какое животное живёт дома", "любимая птица"]}]}
        second = {"digest": "Владелец уточнил, что голубей больше нет.",
                  "topics": [{"title": "Домашние птицы", "summary": "Исправление: голубей больше нет",
                              "aliases": ["Любимая птица", "Какое животное живёт дома"]}]}
        intermediate = {"digest": first["digest"], "topics": []}
        summarize = Mock(side_effect=[first, intermediate, second])
        self.assertTrue(memory.compact_memory("luna", summarize))
        self.assertEqual(summarize.call_args.args[0], "")
        self.assertEqual(summarize.call_args.args[1], [{"question": question, "answer": answer}
                                                      for question, answer in exchanges[:2]])
        recalled = VoiceHistory(self.path).recall("luna", "new", "Какое животное живёт дома?")
        self.assertIn(first["digest"], [item.get("summary") for item in recalled])
        self.assertIn("Держит сельских голубей", [item.get("summary") for item in recalled])
        self.assertEqual([item.get("question") for item in recalled if "question" in item],
                         [question for question, _ in exchanges[2:]])
        self.assertNotIn("У нас кот", [item.get("question") for item in recalled])
        for question in ("Поправлю: голубей больше нет", "Мы переехали"):
            memory.remember_exchange("luna", "second", question, "Запомнила")
        self.assertTrue(memory.compact_memory("luna", summarize))
        for question in ("Нашли новый парк", "Разговор о погоде"):
            memory.remember_exchange("luna", "third", question, "Запомнила")
        self.assertTrue(memory.compact_memory("luna", summarize))
        self.assertEqual(summarize.call_args.args[0], first["digest"])
        self.assertEqual(summarize.call_args.args[1][0]["question"], "Поправлю: голубей больше нет")
        updated = VoiceHistory(self.path).recall("luna", "new", "Любимая птица")
        self.assertEqual(updated[0]["summary"], second["digest"])
        self.assertIn("Держит сельских голубей", [item.get("summary") for item in updated])
        self.assertIn("Исправление: голубей больше нет", [item.get("summary") for item in updated])
        self.assertEqual(memory.recall("musya", "fresh", "Любимая птица"),
                         [{"question": "У нас кот", "answer": "Понятно"}])

    @patch("voice_history.MEMORY_RECENT_RAW", 2)
    @patch("voice_history.MEMORY_BATCH", 2)
    def test_failed_or_racing_compaction_preserves_unprocessed_raw(self):
        memory = VoiceHistory(self.path)
        for number in range(4):
            memory.remember_exchange("luna", "old", f"Запись {number}", "Запомнила")
        with self.assertRaises(RuntimeError):
            memory.compact_memory("luna", Mock(side_effect=RuntimeError("нет ответа")))
        with self.assertRaises(ValueError):
            memory.compact_memory("luna", Mock(return_value={"malformed": True}))
        self.assertEqual(len(memory.recall("luna", "new", "Запись")), 4)
        # Один работник может завершить тот же диапазон, пока второй ждёт ответа модели.
        def summarize(previous, turns):
            result = {"digest": "Записи владельца", "topics": []}
            self.assertTrue(memory.compact_memory("luna", Mock(return_value=result)))
            return result
        self.assertFalse(memory.compact_memory("luna", summarize))
        self.assertEqual(len([item for item in memory.recall("luna", "new", "Запись") if "question" in item]), 2)

    def test_recall_includes_old_current_session_turns_and_bounds_prompt(self):
        history = VoiceHistory(self.path, turns=2)
        for number in range(12):
            history.remember_exchange("luna", "active", f"Запись {number} " + "середина " * 400,
                                      "Пояснение " * 300)
        recalled = history.recall("luna", "active", "Запись 0")
        self.assertTrue(recalled)
        self.assertFalse(any(item["question"].startswith(("Запись 10 ", "Запись 11 ")) for item in recalled))
        self.assertLessEqual(len(json.dumps(recalled, ensure_ascii=False)), MEMORY_PROMPT_CHARS)

    def test_short_name_migration_and_implicit_followup(self):
        memory = VoiceHistory(self.path)
        memory.remember_exchange("luna", "old", "Кота зовут Лев", "У него синий ошейник")
        memory.remember_exchange("musya", "old", "Кота зовут Лев", "У него красный ошейник")
        for number in range(12):
            memory.remember_exchange("luna", "other", f"Расскажи о погоде {number}", "Запомнила")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE voice_memory SET search_terms='кот зову него сини ошей' WHERE token='old'")
        memory = VoiceHistory(self.path)
        for question, history in (("Помнишь Лев?", ()), ("И что дальше?", (("Расскажи про Лев", "Конечно"),))):
            recalled = memory.recall("luna", "new", question, history)
            self.assertIn("У него синий ошейник", [item.get("answer") for item in recalled])
            self.assertNotIn("У него красный ошейник", [item.get("answer") for item in recalled])

    def test_current_session_only_excludes_actual_prompt_turns(self):
        memory = VoiceHistory(self.path)
        memory.remember_exchange("luna", "same", "Кота зовут Лев", "Запомнила")
        memory.remember_exchange("luna", "same", "Погода", "Тепло")
        recalled = memory.recall("luna", "same", "Лев", (("Погода", "Тепло"),))
        self.assertEqual(recalled, [{"question": "Кота зовут Лев", "answer": "Запомнила"}])

    @patch("voice_history.MEMORY_IDLE_SECONDS", .04)
    @patch("voice_history.MEMORY_RETRY_SECONDS", .04)
    @patch("voice_history.MEMORY_RECENT_RAW", 2)
    @patch("voice_history.MEMORY_BATCH", 2)
    def test_background_compactor_waits_until_speech_is_idle(self):
        memory = VoiceHistory(self.path)
        for number in range(4):
            memory.remember_exchange("luna", "old", f"Запись {number}", "Запомнила")
        called = Event()
        release = Event()

        def summarize(previous, turns):
            called.set()
            release.wait(1)
            return {"digest": "Долговременная история", "topics": []}

        memory.start_compactor("luna", summarize)
        self.addCleanup(memory.close)
        self.addCleanup(release.set)
        memory.activity(True)
        self.assertFalse(called.wait(.15))
        memory.activity(False)
        self.assertTrue(called.wait(1))
        # Запись очередной реплики не ждёт завершения фонового запроса.
        memory.activity(True)
        memory.remember_exchange("luna", "new", "Новая тема", "Запомнила")
        self.assertIn("Новая тема", [item.get("question") for item in memory.recall("luna", "fresh", "Тема")])
        release.set()
        memory.activity(False)

    @patch("voice_history.MEMORY_IDLE_SECONDS", .04)
    @patch("voice_history.MEMORY_RETRY_SECONDS", .04)
    @patch("voice_history.MEMORY_RECENT_RAW", 2)
    @patch("voice_history.MEMORY_BATCH", 2)
    def test_background_compactor_falls_back_after_provider_failure(self):
        memory = VoiceHistory(self.path)
        for number in range(4):
            memory.remember_exchange("luna", "old", f"Запись {number}", "Запомнила")
        called = Event()
        reserve = Mock(side_effect=RuntimeError("нет ответа"))

        def summarize(previous, turns):
            called.set()
            return {"digest": "История", "topics": []}

        memory.start_compactor("luna", reserve, summarize)
        self.addCleanup(memory.close)
        self.assertTrue(called.wait(1))
        memory.close()
        self.assertEqual(reserve.call_count, 1)
        self.assertEqual(memory.recall("luna", "new", "Записи")[0]["summary"], "История")


if __name__ == "__main__":
    unittest.main()
