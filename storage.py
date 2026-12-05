# -*- coding: utf-8 -*-
"""Збереження стану в SQLite: завдання, статуси, борги, налаштування користувача."""

import sqlite3
from datetime import datetime, date

DB_PATH = "tenbyten.db"


def get_conn(path=None):
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            chat_id      INTEGER PRIMARY KEY,
            morning_time TEXT    NOT NULL DEFAULT '08:00',
            obsyag       INTEGER NOT NULL DEFAULT 5,   -- скільки завдань на день
            norma        INTEGER NOT NULL DEFAULT 5    -- "по скільки" (5 по 5 / 10 на 10)
        );
        CREATE TABLE IF NOT EXISTS tasks (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id       INTEGER NOT NULL,
            text          TEXT    NOT NULL,
            category      TEXT,
            date_assigned TEXT    NOT NULL,
            status        TEXT    NOT NULL DEFAULT 'pending',  -- pending | done
            is_debt       INTEGER NOT NULL DEFAULT 0,
            created_at    TEXT    NOT NULL,
            done_at       TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_open
            ON tasks (chat_id, status);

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
    # міграція для старих баз: додати колонку norma, якщо її ще нема
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)")]
    if "norma" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN norma INTEGER NOT NULL DEFAULT 5")
    conn.commit()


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


def assign_daily(conn, chat_id, day_str, picked):
    """picked = список (категорія, текст). Записує нові завдання на день."""
    now = datetime.now().isoformat(timespec="seconds")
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


def mark_done(conn, task_id):
    now = datetime.now().isoformat(timespec="seconds")
    cur = conn.execute(
        "UPDATE tasks SET status='done', done_at=? WHERE id=? AND status='pending'",
        (now, task_id),
    )
    conn.commit()
    return cur.rowcount == 1  # True якщо справді щойно закрили


# ---- власні завдання користувача ----

def add_user_task(conn, chat_id, category, text):
    now = datetime.now().isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO user_tasks (chat_id, category, text, created_at) "
        "VALUES (?,?,?,?)",
        (chat_id, category, text, now),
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
        "SELECT name, emoji FROM user_categories WHERE chat_id=? ORDER BY id",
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


def stats(conn, chat_id, today_str):
    done_today = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='done' "
        "AND substr(done_at,1,10)=?",
        (chat_id, today_str),
    ).fetchone()["c"]
    open_cnt = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='pending'",
        (chat_id,),
    ).fetchone()["c"]
    debt_cnt = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE chat_id=? AND status='pending' AND is_debt=1",
        (chat_id,),
    ).fetchone()["c"]
    return {"done_today": done_today, "open": open_cnt, "debt": debt_cnt}
