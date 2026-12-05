# -*- coding: utf-8 -*-
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
venv_site = ROOT / ".venv" / "Lib" / "site-packages"
if venv_site.is_dir():
    sys.path.insert(0, str(venv_site))

import bot
import picker
import storage
from tasks_pool import TASKS


def _run_coro(coro):
    """Запускає асинхронну корутину без створення socketpair event loop."""
    try:
        while True:
            coro.send(None)
    except StopIteration as stop:
        return stop.value


class PickerTests(unittest.TestCase):
    def test_avoids_excluded_and_balances_categories(self):
        pool = {
            "A": ["A1", "A2"],
            "B": ["B1", "B2"],
        }
        picked = picker.pick_tasks(pool, 2, exclude_texts={"A1", "B1"})
        texts = {t for _, t in picked}
        self.assertEqual(texts, {"A2", "B2"})

    def test_excludes_rendered_norma_templates(self):
        pool = {
            "Код": ["Написати {n} рядків", "Інше завдання"],
        }
        picked = picker.pick_tasks(
            pool, 1, exclude_texts={"Написати 5 рядків"}, norma=5
        )
        self.assertEqual(picked, [("Код", "Інше завдання")])

    def test_falls_back_to_excluded_if_pool_too_small(self):
        pool = {"A": ["A1", "A2"]}
        picked = picker.pick_tasks(pool, 2, exclude_texts={"A1"})
        self.assertEqual(len(picked), 2)

    def test_respects_disabled_categories(self):
        pool = {"A": ["A1"], "B": ["B1"]}
        picked = picker.pick_tasks(pool, 5, disabled_categories=["A"])
        self.assertEqual(picked, [("B", "B1")])

    def test_format_task_handles_braces_safely(self):
        self.assertEqual(
            picker.format_task("Зробити {n} + {не_плейсхолдер}", 7),
            "Зробити 7 + {не_плейсхолдер}",
        )


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        storage.init_db(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_migration_from_legacy_schema(self):
        legacy = sqlite3.connect(":memory:")
        legacy.row_factory = sqlite3.Row
        legacy.executescript(
            """
            CREATE TABLE users (
                chat_id INTEGER PRIMARY KEY,
                morning_time TEXT NOT NULL DEFAULT '08:00',
                obsyag INTEGER NOT NULL DEFAULT 5
            );
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                category TEXT,
                date_assigned TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                is_debt INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                done_at TEXT
            );
            INSERT INTO users (chat_id) VALUES (42);
            """
        )
        storage.init_db(legacy)
        settings = storage.get_user_settings(legacy, 42)
        self.assertEqual(settings["norma"], 5)
        self.assertEqual(settings["disabled_cats"], [])
        self.assertIsNone(settings["next_reminder_at"])
        legacy.close()

    def test_done_undo_ownership_and_replace(self):
        chat_a, chat_b = 100, 200
        storage.assign_daily(self.conn, chat_a, "2026-12-05", [("Код", "Задача 1")])
        tasks = storage.get_open_tasks(self.conn, chat_a)
        tid = tasks[0]["id"]

        # Інший користувач не може закрити чуже завдання
        self.assertFalse(storage.mark_done(self.conn, tid, chat_id=chat_b))
        self.assertTrue(storage.mark_done(self.conn, tid, chat_id=chat_a))
        self.assertEqual(len(storage.get_open_tasks(self.conn, chat_a)), 0)

        # Скасування повертає завдання назад
        self.assertTrue(storage.mark_undone(self.conn, tid, chat_a))
        self.assertEqual(len(storage.get_open_tasks(self.conn, chat_a)), 1)

        # Заміна оновлює текст і категорію
        self.assertTrue(storage.replace_task(self.conn, tid, chat_a, "Тіло", "Задача 2"))
        updated = storage.get_open_tasks(self.conn, chat_a)[0]
        self.assertEqual((updated["category"], updated["text"]), ("Тіло", "Задача 2"))

    def test_debts_clear_and_stats_streak(self):
        chat_id = 111
        storage.assign_daily(self.conn, chat_id, "2026-12-03", [("Код", "Старе")])
        storage.assign_daily(self.conn, chat_id, "2026-12-04", [("Тіло", "Вчорашнє")])
        storage.assign_daily(self.conn, chat_id, "2026-12-05", [("Побут", "Сьогоднішнє")])

        carried = storage.carry_over_debts(self.conn, chat_id, "2026-12-05")
        self.assertEqual(carried, 2)

        # Імітуємо виконання вчора й сьогодні
        self.conn.execute(
            "UPDATE tasks SET status='done', done_at='2026-12-04T12:00:00+02:00' "
            "WHERE date_assigned='2026-12-04'"
        )
        self.conn.execute(
            "UPDATE tasks SET status='done', done_at='2026-12-05T10:00:00+02:00' "
            "WHERE date_assigned='2026-12-05'"
        )
        self.conn.commit()

        st = storage.stats(self.conn, chat_id, "2026-12-05")
        self.assertEqual(st["done_today"], 1)
        self.assertEqual(st["done_7d"], 2)
        self.assertEqual(st["streak"], 2)
        self.assertEqual(st["debt"], 1)

        cleared = storage.clear_debts(self.conn, chat_id)
        self.assertEqual(cleared, 1)
        self.assertEqual(storage.stats(self.conn, chat_id, "2026-12-05")["debt"], 0)

    def test_user_tasks_categories_and_disabled_cats(self):
        chat_id = 333
        storage.add_user_category(self.conn, chat_id, "Робота", "💼")
        cid = storage.add_user_task(self.conn, chat_id, "Робота", "Рев'ю {n} PR")
        rows = storage.user_task_rows(self.conn, chat_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["category"], rows[0]["text"]), ("Робота", "Рев'ю {n} PR"))

        storage.delete_user_category(self.conn, chat_id, "Робота")
        rows = storage.user_task_rows(self.conn, chat_id)
        self.assertEqual(rows[0]["category"], "Моє")

        storage.set_disabled_cats(self.conn, chat_id, ["Код", "Побут"])
        self.assertEqual(
            storage.get_user_settings(self.conn, chat_id)["disabled_cats"],
            ["Код", "Побут"],
        )

        self.assertTrue(storage.delete_user_task(self.conn, chat_id, cid))
        self.assertEqual(storage.user_task_rows(self.conn, chat_id), [])


class BotHelperTests(unittest.TestCase):
    def test_html_escaping_in_task_list(self):
        tasks = [
            {"id": 1, "text": "A < B & C > D", "category": "Код", "is_debt": 0},
        ]
        text, kb = bot.build_list_message(tasks)
        self.assertIn("A &lt; B &amp; C &gt; D", text)
        self.assertIsNotNone(kb)

    def test_parse_add(self):
        resolver = lambda h: "Тіло" if h.lower() == "тіло" else None
        self.assertEqual(bot.parse_add("тіло: присісти {n}", resolver), ("Тіло", "присісти {n}"))
        self.assertEqual(bot.parse_add("винести сміття", resolver), ("Моє", "винести сміття"))

    def test_ensure_today_tasks_uses_user_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test.db")
            conn = storage.get_conn(db_path)
            try:
                storage.init_db(conn)
                storage.set_obsyag(conn, 555, 1)
                storage.set_norma(conn, 555, 9)
                storage.set_disabled_cats(conn, 555, list(TASKS.keys()))
                storage.add_user_task(conn, 555, "Моє", "Своє завдання на {n}")
                bot.ensure_today_tasks(conn, 555, "2026-12-05")
                open_tasks = storage.get_open_tasks(conn, 555)
                self.assertEqual(len(open_tasks), 1)
                self.assertEqual(open_tasks[0]["text"], "Своє завдання на 9")
            finally:
                conn.close()


class _FakeJobQueue:
    def __init__(self):
        self.daily = []
        self.once = []
        self.removed = []

    def get_jobs_by_name(self, name):
        return [j for j in (self.daily + self.once) if j.name == name]

    def run_daily(self, callback, time, chat_id, name):
        job = SimpleNamespace(
            name=name,
            chat_id=chat_id,
            time=time,
            schedule_removal=lambda: self.removed.append(name),
        )
        self.daily.append(job)
        return job

    def run_once(self, callback, when, chat_id, name):
        job = SimpleNamespace(
            name=name,
            chat_id=chat_id,
            when=when,
            schedule_removal=lambda: self.removed.append(name),
        )
        self.once.append(job)
        return job


class AsyncHandlerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_db = bot.DB
        bot.DB = os.path.join(self.tmp.name, "bot_test.db")
        conn = storage.get_conn(bot.DB)
        storage.init_db(conn)
        conn.close()

    def tearDown(self):
        bot.DB = self.orig_db
        self.tmp.cleanup()

    def test_on_startup_restores_jobs_and_reminders(self):
        now = datetime.now(bot.TZ)
        conn = storage.get_conn(bot.DB)
        storage.ensure_user(conn, 1)
        storage.set_next_reminder(conn, 1, (now + timedelta(minutes=20)).isoformat(timespec="seconds"))
        storage.ensure_user(conn, 2)
        storage.set_next_reminder(conn, 2, (now - timedelta(minutes=10)).isoformat(timespec="seconds"))
        storage.ensure_user(conn, 3)
        storage.set_next_reminder(conn, 3, (now - timedelta(hours=5)).isoformat(timespec="seconds"))
        conn.close()

        jq = _FakeJobQueue()
        fake_bot = SimpleNamespace(set_my_commands=AsyncMock())
        app = SimpleNamespace(job_queue=jq, bot=fake_bot)

        _run_coro(bot.on_startup(app))

        self.assertEqual(len(jq.daily), 3)
        rem_chats = {j.chat_id for j in jq.once}
        self.assertEqual(rem_chats, {1, 2})
        fake_bot.set_my_commands.assert_awaited_once()

        conn = storage.get_conn(bot.DB)
        self.assertIsNone(storage.get_user_settings(conn, 3)["next_reminder_at"])
        conn.close()

    def test_done_undo_and_swap_buttons(self):
        chat_id = 777
        conn = storage.get_conn(bot.DB)
        storage.ensure_user(conn, chat_id)
        storage.assign_daily(
            conn,
            chat_id,
            bot.today_str(),
            [("Код", "Задача A"), ("Тіло", "Задача B")],
        )
        tasks = storage.get_open_tasks(conn, chat_id)
        tid1 = tasks[0]["id"]
        tid2 = tasks[1]["id"]
        conn.close()

        jq = _FakeJobQueue()
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        app = SimpleNamespace(job_queue=jq)
        ctx = SimpleNamespace(bot=fake_bot, application=app)

        # Натискаємо done на першому завданні
        q_done = SimpleNamespace(
            data=f"done:{tid1}",
            message=SimpleNamespace(chat_id=chat_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        _run_coro(bot.on_button(SimpleNamespace(callback_query=q_done), ctx))
        fake_bot.send_message.assert_awaited_once()

        # Натискаємо undo
        q_undo = SimpleNamespace(
            data=f"undo:{tid1}",
            message=SimpleNamespace(chat_id=chat_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        _run_coro(bot.on_button(SimpleNamespace(callback_query=q_undo), ctx))
        conn = storage.get_conn(bot.DB)
        self.assertEqual(len(storage.get_open_tasks(conn, chat_id)), 2)
        conn.close()

        # Натискаємо swap на другому завданні
        q_swap = SimpleNamespace(
            data=f"swap:{tid2}",
            message=SimpleNamespace(chat_id=chat_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        _run_coro(bot.on_button(SimpleNamespace(callback_query=q_swap), ctx))
        conn = storage.get_conn(bot.DB)
        open_texts = {t["text"] for t in storage.get_open_tasks(conn, chat_id)}
        conn.close()
        self.assertIn("Задача A", open_texts)
        self.assertNotIn("Задача B", open_texts)

    def test_debts_clear_and_category_toggle_guard(self):
        chat_id = 888
        conn = storage.get_conn(bot.DB)
        storage.ensure_user(conn, chat_id)
        storage.assign_daily(conn, chat_id, "2026-12-01", [("Код", "Старий борг")])
        storage.carry_over_debts(conn, chat_id, bot.today_str())
        storage.set_disabled_cats(conn, chat_id, [c for c in TASKS if c != "Код"])
        conn.close()

        jq = _FakeJobQueue()
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        ctx = SimpleNamespace(bot=fake_bot, application=SimpleNamespace(job_queue=jq))

        # Спроба вимкнути останню активну категорію ("Код" = index 0) має показати alert
        q_cat = SimpleNamespace(
            data="cat:b:0",
            message=SimpleNamespace(chat_id=chat_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        _run_coro(bot.on_button(SimpleNamespace(callback_query=q_cat), ctx))
        q_cat.answer.assert_awaited_once_with(
            "Має залишатися активною хоча б 1 категорія із завданнями!",
            show_alert=True,
        )

        # Списання боргів
        q_clear = SimpleNamespace(
            data="debts:clear",
            message=SimpleNamespace(chat_id=chat_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        _run_coro(bot.on_button(SimpleNamespace(callback_query=q_clear), ctx))
        conn = storage.get_conn(bot.DB)
        self.assertEqual(storage.get_open_tasks(conn, chat_id), [])
        conn.close()

    def test_reminder_persisted_and_cleared_on_fire(self):
        chat_id = 999
        conn = storage.get_conn(bot.DB)
        storage.ensure_user(conn, chat_id)
        storage.assign_daily(conn, chat_id, bot.today_str(), [("Код", "Тест")])
        conn.close()

        jq = _FakeJobQueue()
        fake_bot = SimpleNamespace(send_message=AsyncMock())
        ctx = SimpleNamespace(bot=fake_bot, application=SimpleNamespace(job_queue=jq))

        q_next = SimpleNamespace(
            data="next:30",
            message=SimpleNamespace(chat_id=chat_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        _run_coro(bot.on_button(SimpleNamespace(callback_query=q_next), ctx))
        conn = storage.get_conn(bot.DB)
        self.assertIsNotNone(storage.get_user_settings(conn, chat_id)["next_reminder_at"])
        conn.close()
        self.assertEqual(len(jq.once), 1)

        rem_ctx = SimpleNamespace(bot=fake_bot, job=SimpleNamespace(chat_id=chat_id))
        _run_coro(bot.reminder_job(rem_ctx))
        conn = storage.get_conn(bot.DB)
        self.assertIsNone(storage.get_user_settings(conn, chat_id)["next_reminder_at"])
        conn.close()
        self.assertEqual(fake_bot.send_message.await_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
