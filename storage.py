# -*- coding: utf-8 -*-
"""Збереження стану в SQLite: завдання, статуси, борги, налаштування користувача."""

import json
import sqlite3
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

DB_PATH = "tenbyten.db"
TZ = ZoneInfo("Europe/Kyiv")


def now_iso():
    """Поточний час у часовому поясі Europe/Kyiv у форматі ISO."""
    return datetime.now(TZ).isoformat(timespec="seconds")


def get_conn(path=None):
    conn = sqlite3.connect(path or DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            chat_id          INTEGER PRIMARY KEY,
            morning_time     TEXT    NOT NULL DEFAULT '08:00',
            obsyag           INTEGER NOT NULL DEFAULT 5,   -- скільки завдань на день
            norma            INTEGER NOT NULL DEFAULT 5,   -- "по скільки" (5 по 5 / 10 на 10)
            disabled_cats    TEXT    NOT NULL DEFAULT '[]',
            next_reminder_at TEXT
        );
        CREATE TABLE IF NOT EXISTS tasks (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id       INTEGER NOT NULL,
            text          TEXT    NOT NULL,
            category      TEXT,
            date_assigned TEXT    NOT NULL,
            status        TEXT    NOT NULL DEFAULT 'pending',  -- pending | done | skipped
            is_debt       INTEGER NOT NULL DEFAULT 0,
            created_at    TEXT    NOT NULL,
            done_at       TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_open
            ON tasks (chat_id, status);
        CREATE INDEX IF NOT EXISTS idx_tasks_date
            ON tasks (chat_id, date_assigned);

        CREATE TABLE IF NOT EXISTS user_tasks (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id    INTEGER NOT NULL,
            category   TEXT    NOT NULL DEFAULT 'Моє',
            text       TEXT    NOT NULL,
            created_at TEXT    NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_categories (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            name    TEXT    NOT NULL,
            emoji   TEXT    NOT NULL DEFAULT ''
        );
        """
    )
    # міграції для старих баз
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    if "norma" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN norma INTEGER NOT NULL DEFAULT 5")
    if "disabled_cats" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN disabled_cats TEXT NOT NULL DEFAULT '[]'")
    if "next_reminder_at" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN next_reminder_at TEXT")
    conn.commit()


def _parse_disabled_cats(raw):
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
    except ValueError:
        pass
    return [c.strip() for c in raw.split(",") if c.strip()]


# ---- користувачі / налаштування ----

def ensure_user(conn, chat_id):
    conn.execute(
        "INSERT OR IGNORE INTO users (chat_id) VALUES (?)", (chat_id,)
    )
    conn.commit()


def get_user(conn, chat_id):
    ensure_user(conn, chat_id)
    row = conn.execute(
        "SELECT morning_time, obsyag FROM users WHERE chat_id=?", (chat_id,)
    ).fetchone()
    return row["morning_time"], row["obsyag"]


def get_user_settings(conn, chat_id):
    ensure_user(conn, chat_id)
    row = conn.execute(
        "SELECT morning_time, obsyag, norma, disabled_cats, next_reminder_at "
        "FROM users WHERE chat_id=?",
        (chat_id,),
    ).fetchone()
    return {
        "morning_time": row["morning_time"],
        "obsyag": row["obsyag"],
        "norma": row["norma"],
        "disabled_cats": _parse_disabled_cats(row["disabled_cats"]),
        "next_reminder_at": row["next_reminder_at"],
    }


def set_time(conn, chat_id, hhmm):
    ensure_user(conn, chat_id)
    conn.execute("UPDATE users SET morning_time=? WHERE chat_id=?", (hhmm, chat_id))
    conn.commit()


def set_obsyag(conn, chat_id, n):
    ensure_user(conn, chat_id)
    conn.execute("UPDATE users SET obsyag=? WHERE chat_id=?", (n, chat_id))
    conn.commit()


def get_norma(conn, chat_id):
    ensure_user(conn, chat_id)
    row = conn.execute(
        "SELECT norma FROM users WHERE chat_id=?", (chat_id,)
    ).fetchone()
    return row["norma"]


def set_norma(conn, chat_id, n):
    ensure_user(conn, chat_id)
    conn.execute("UPDATE users SET norma=? WHERE chat_id=?", (n, chat_id))
    conn.commit()


def set_disabled_cats(conn, chat_id, cats):
    ensure_user(conn, chat_id)
    payload = json.dumps(sorted(set(cats)), ensure_ascii=False)
    conn.execute("UPDATE users SET disabled_cats=? WHERE chat_id=?", (payload, chat_id))
    conn.commit()


def set_next_reminder(conn, chat_id, when_iso):
    ensure_user(conn, chat_id)
    conn.execute(
        "UPDATE users SET next_reminder_at=? WHERE chat_id=?", (when_iso, chat_id)
    )
    conn.commit()


def get_pending_reminders(conn):
    rows = conn.execute(
        "SELECT chat_id, next_reminder_at FROM users "
        "WHERE next_reminder_at IS NOT NULL AND next_reminder_at != ''"
    ).fetchall()
    return [(r["chat_id"], r["next_reminder_at"]) for r in rows]


def all_chat_ids(conn):
    return [r["chat_id"] for r in conn.execute("SELECT chat_id FROM users")]


# ---- завдання ----

def carry_over_debts(conn, chat_id, today_str):
    """Усі pending-завдання з минулих днів позначаємо як борг (лишаються open)."""
    cur = conn.execute(
        "UPDATE tasks SET is_debt=1 "
        "WHERE chat_id=? AND status='pending' AND date_assigned < ?",
        (chat_id, today_str),
    )
    conn.commit()
    return cur.rowcount  # скільки завдань стало боргом


def has_tasks_for_day(conn, chat_id, day_str):
    row = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND date_assigned=?",
        (chat_id, day_str),
    ).fetchone()
    return row["c"] > 0


def get_recent_or_open_texts(conn, chat_id, since_date_str):
    """Тексти відкритих завдань і завдань за останні дні (щоб не дублювались)."""
    rows = conn.execute(
        "SELECT DISTINCT text FROM tasks "
        "WHERE chat_id=? AND (status='pending' OR date_assigned >= ?)",
        (chat_id, since_date_str),
    ).fetchall()
    return {r["text"] for r in rows}


def assign_daily(conn, chat_id, day_str, picked):
    """picked = список (категорія, текст). Записує нові завдання на день."""
    now = now_iso()
    conn.executemany(
        "INSERT INTO tasks (chat_id, text, category, date_assigned, created_at) "
        "VALUES (?,?,?,?,?)",
        [(chat_id, text, cat, day_str, now) for cat, text in picked],
    )
    conn.commit()


def get_open_tasks(conn, chat_id):
    """Усі невиконані (сьогоднішні + борги). Борги — першими."""
    return conn.execute(
        "SELECT id, text, category, is_debt FROM tasks "
        "WHERE chat_id=? AND status='pending' "
        "ORDER BY is_debt DESC, id ASC",
        (chat_id,),
    ).fetchall()


def get_task(conn, task_id, chat_id):
    return conn.execute(
        "SELECT id, text, category, status, is_debt FROM tasks "
        "WHERE id=? AND chat_id=?",
        (task_id, chat_id),
    ).fetchone()


def mark_done(conn, task_id, chat_id=None):
    now = now_iso()
    if chat_id is None:
        cur = conn.execute(
            "UPDATE tasks SET status='done', done_at=? WHERE id=? AND status='pending'",
            (now, task_id),
        )
    else:
        cur = conn.execute(
            "UPDATE tasks SET status='done', done_at=? "
            "WHERE id=? AND chat_id=? AND status='pending'",
            (now, task_id, chat_id),
        )
    conn.commit()
    return cur.rowcount == 1  # True якщо справді щойно закрили


def mark_undone(conn, task_id, chat_id):
    cur = conn.execute(
        "UPDATE tasks SET status='pending', done_at=NULL "
        "WHERE id=? AND chat_id=? AND status='done'",
        (task_id, chat_id),
    )
    conn.commit()
    return cur.rowcount == 1


def replace_task(conn, task_id, chat_id, new_category, new_text):
    cur = conn.execute(
        "UPDATE tasks SET category=?, text=? "
        "WHERE id=? AND chat_id=? AND status='pending'",
        (new_category, new_text, task_id, chat_id),
    )
    conn.commit()
    return cur.rowcount == 1


def clear_debts(conn, chat_id):
    """Списує прострочені борги (позначає як skipped)."""
    cur = conn.execute(
        "UPDATE tasks SET status='skipped', done_at=? "
        "WHERE chat_id=? AND status='pending' AND is_debt=1",
        (now_iso(), chat_id),
    )
    conn.commit()
    return cur.rowcount


# ---- власні завдання користувача ----

def add_user_task(conn, chat_id, category, text):
    cur = conn.execute(
        "INSERT INTO user_tasks (chat_id, category, text, created_at) "
        "VALUES (?,?,?,?)",
        (chat_id, category, text, now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def user_task_rows(conn, chat_id):
    """Рядки своїх завдань: id, category, text (id потрібен для /del)."""
    return conn.execute(
        "SELECT id, category, text FROM user_tasks WHERE chat_id=? ORDER BY id",
        (chat_id,),
    ).fetchall()


def delete_user_task(conn, chat_id, task_id):
    cur = conn.execute(
        "DELETE FROM user_tasks WHERE id=? AND chat_id=?", (task_id, chat_id)
    )
    conn.commit()
    return cur.rowcount == 1


# ---- власні категорії користувача ----

def add_user_category(conn, chat_id, name, emoji=""):
    cur = conn.execute(
        "INSERT INTO user_categories (chat_id, name, emoji) VALUES (?,?,?)",
        (chat_id, name, emoji),
    )
    conn.commit()
    return cur.lastrowid


def user_categories(conn, chat_id):
    return conn.execute(
        "SELECT id, name, emoji FROM user_categories WHERE chat_id=? ORDER BY id",
        (chat_id,),
    ).fetchall()


def delete_user_category(conn, chat_id, name):
    # завдання видаленої категорії переносимо в "Моє", щоб не губились
    conn.execute(
        "UPDATE user_tasks SET category='Моє' WHERE chat_id=? AND category=?",
        (chat_id, name),
    )
    cur = conn.execute(
        "DELETE FROM user_categories WHERE chat_id=? AND name=?", (chat_id, name)
    )
    conn.commit()
    return cur.rowcount == 1


def _calc_streak(done_dates, today_str):
    if not done_dates:
        return 0
    today_dt = date.fromisoformat(today_str)
    if today_str in done_dates:
        cursor = today_dt
    elif (today_dt - timedelta(days=1)).isoformat() in done_dates:
        cursor = today_dt - timedelta(days=1)
    else:
        return 0
    streak = 0
    while cursor.isoformat() in done_dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def stats(conn, chat_id, today_str):
    today_dt = date.fromisoformat(today_str)
    week_ago_str = (today_dt - timedelta(days=6)).isoformat()

    done_today = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='done' "
        "AND substr(done_at,1,10)=?",
        (chat_id, today_str),
    ).fetchone()["c"]
    done_7d = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='done' "
        "AND substr(done_at,1,10)>=?",
        (chat_id, week_ago_str),
    ).fetchone()["c"]
    done_total = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='done'",
        (chat_id,),
    ).fetchone()["c"]
    open_cnt = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='pending'",
        (chat_id,),
    ).fetchone()["c"]
    debt_cnt = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='pending' AND is_debt=1",
        (chat_id,),
    ).fetchone()["c"]

    done_dates = {
        r["d"]
        for r in conn.execute(
            "SELECT DISTINCT substr(done_at,1,10) d FROM tasks "
            "WHERE chat_id=? AND status='done' AND done_at IS NOT NULL",
            (chat_id,),
        )
    }
    top_cats = [
        (r["category"] or "Інше", r["c"])
        for r in conn.execute(
            "SELECT category, COUNT(*) c FROM tasks "
            "WHERE chat_id=? AND status='done' "
            "GROUP BY category ORDER BY c DESC LIMIT 3",
            (chat_id,),
        )
    ]
    return {
        "done_today": done_today,
        "done_7d": done_7d,
        "done_total": done_total,
        "open": open_cnt,
        "debt": debt_cnt,
        "streak": _calc_streak(done_dates, today_str),
        "top_categories": top_cats,
    }
