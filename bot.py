# -*- coding: utf-8 -*-
"""
Telegram-бот "10 на 10".
Щоранку надсилає рандомний список 5-10 мікрозавдань.
Виконане тиснеш кнопкою -> бот пропонує, коли нагадати про решту.
Невиконане за день переноситься на завтра як "борг".

Запуск:  BOT_TOKEN=xxxx python3 bot.py
"""

import html
import logging
import os
from collections import Counter
from contextlib import closing
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

import picker
import storage
from tasks_pool import CATEGORY_EMOJI, TASKS

TZ = ZoneInfo("Europe/Kyiv")
# База завжди поряд із цим файлом, а не в поточній робочій директорії,
# щоб дані не губились при запуску з іншого місця.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "tenbyten.db"))

KNOWN_CATEGORIES = list(TASKS.keys())

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO
)
log = logging.getLogger("tenbyten")


# ---------- конфіг та хелпери ----------

def load_dotenv_if_present():
    """Підхоплює .env поруч із bot.py або в CWD, якщо змінні ще не задані."""
    candidates = [Path(BASE_DIR) / ".env", Path.cwd() / ".env"]
    seen = set()
    for path in candidates:
        resolved = str(path)
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, val)


def today_str():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def _emoji(cat, emap=None):
    return (emap or CATEGORY_EMOJI).get(cat, "•")


def render(picked, norma):
    """Підставляє норму замість {n}. replace, а не format — безпечно для
    власних завдань користувача з будь-якими символами (дужки тощо)."""
    return [(cat, picker.format_task(tmpl, norma)) for cat, tmpl in picked]


def combined_pool(conn, chat_id):
    """Вбудований пул + власні завдання користувача."""
    pool = {cat: list(items) for cat, items in TASKS.items()}
    for r in storage.user_task_rows(conn, chat_id):
        pool.setdefault(r["category"], []).append(r["text"])
    return pool


def all_categories(conn, chat_id):
    """[(name, emoji), ...] — вбудовані + власні категорії користувача."""
    cats = [(n, CATEGORY_EMOJI[n]) for n in KNOWN_CATEGORIES]
    cats += [(r["name"], r["emoji"]) for r in storage.user_categories(conn, chat_id)]
    return cats


def resolve_category(conn, chat_id, typed):
    """Звести введену назву до канонічної (регістр не важливий) або None."""
    typed_l = typed.strip().lower()
    for name, _ in all_categories(conn, chat_id):
        if name.lower() == typed_l:
            return name
    return None


def emoji_map(conn, chat_id):
    """Емодзі вбудованих + власних категорій."""
    m = dict(CATEGORY_EMOJI)
    for r in storage.user_categories(conn, chat_id):
        if r["emoji"]:
            m[r["name"]] = r["emoji"]
    return m


def parse_add(raw, resolver):
    """'Тіло: присісти 20 раз' -> ('Тіло','присісти 20 раз');
    'прибрати стіл' -> ('Моє','прибрати стіл').
    resolver(head) -> канонічна назва наявної категорії або None."""
    if ":" in raw:
        head, _, rest = raw.partition(":")
        head, rest = head.strip(), rest.strip()
        canon = resolver(head)
        if canon and rest:
            return canon, rest
    return "Моє", raw.strip()


def ensure_today_tasks(conn, chat_id, day):
    """Переносить борги і генерує завдання на день, якщо ще не згенеровані."""
    debts = storage.carry_over_debts(conn, chat_id, day)
    if not storage.has_tasks_for_day(conn, chat_id, day):
        settings = storage.get_user_settings(conn, chat_id)
        pool = combined_pool(conn, chat_id)
        since_day = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
        recent_texts = storage.get_recent_or_open_texts(conn, chat_id, since_day)
        picked = picker.pick_tasks(
            pool,
            settings["obsyag"],
            exclude_texts=recent_texts,
            disabled_categories=settings["disabled_cats"],
            norma=settings["norma"],
        )
        if picked:
            storage.assign_daily(conn, chat_id, day, render(picked, settings["norma"]))
    return debts


def _format_task_lines(open_tasks, emap=None, header="🌅 <b>10 на 10</b> — завдання:\n"):
    lines = [header]
    for i, t in enumerate(open_tasks, start=1):
        mark = "🔴 " if t["is_debt"] else ""
        safe_text = html.escape(t["text"])
        lines.append(f"{i}. {mark}{_emoji(t['category'], emap)} {safe_text}")
    debts = sum(1 for t in open_tasks if t["is_debt"])
    if debts:
        lines.append(f"\n🔴 — борг з минулого ({debts})")
    return "\n".join(lines), debts


def build_list_message(open_tasks, emap=None):
    """Текст + клавіатура зі списку відкритих завдань."""
    if not open_tasks:
        return "🎉 Усе виконано! Красава.", InlineKeyboardMarkup([
            [InlineKeyboardButton("⚙️ Налаштування", callback_data="settings:open")]
        ])

    text, debts = _format_task_lines(open_tasks, emap=emap)
    buttons, row = [], []
    for i, t in enumerate(open_tasks, start=1):
        row.append(InlineKeyboardButton(f"✅ {i}", callback_data=f"done:{t['id']}"))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    controls = [
        InlineKeyboardButton("🔄 Замінити", callback_data="swap:menu"),
        InlineKeyboardButton("⚙️ Налаштування", callback_data="settings:open"),
    ]
    if debts:
        controls.append(InlineKeyboardButton("🧹 Борги", callback_data="debts:menu"))
    buttons.append(controls)
    return text, InlineKeyboardMarkup(buttons)


def build_swap_message(open_tasks, emap=None):
    """Режим вибору завдання для заміни."""
    if not open_tasks:
        return build_list_message(open_tasks, emap=emap)

    text, _ = _format_task_lines(
        open_tasks, emap=emap, header="🔄 <b>Обери завдання для заміни:</b>\n"
    )
    buttons, row = [], []
    for i, t in enumerate(open_tasks, start=1):
        row.append(InlineKeyboardButton(f"🔄 {i}", callback_data=f"swap:{t['id']}"))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("« Назад", callback_data="list:show")])
    return text, InlineKeyboardMarkup(buttons)


def _settings_categories(conn, chat_id):
    """[(name, emoji, cb_token), ...] для налаштувань перемикача категорій."""
    pool = combined_pool(conn, chat_id)
    items = []
    for idx, name in enumerate(KNOWN_CATEGORIES):
        items.append((name, CATEGORY_EMOJI[name], f"cat:b:{idx}"))
    if "Моє" in pool:
        items.append(("Моє", CATEGORY_EMOJI["Моє"], "cat:m:0"))
    for r in storage.user_categories(conn, chat_id):
        if r["name"] in pool:
            items.append((r["name"], r["emoji"] or "•", f"cat:u:{r['id']}"))
    return items, pool


def build_settings_message(conn, chat_id):
    """Текст + інтерактивна клавіатура налаштувань."""
    settings = storage.get_user_settings(conn, chat_id)
    cats, _ = _settings_categories(conn, chat_id)
    disabled = set(settings["disabled_cats"])
    active_cnt = sum(1 for name, _, _ in cats if name not in disabled)

    text = (
        "⚙️ <b>Налаштування</b>\n\n"
        f"• Завдань на день (<code>/obsyag</code>): <b>{settings['obsyag']}</b>\n"
        f"• Норма <code>{{n}}</code> (<code>/norma</code>): <b>{settings['norma']}</b>\n"
        f"• Час розсилки (<code>/time</code>): <b>{html.escape(settings['morning_time'])}</b>\n"
        f"• Активні категорії: <b>{active_cnt}/{len(cats)}</b>\n\n"
        "Тисни кнопки нижче, щоб змінити:"
    )

    def _opt_row(prefix, values, current):
        return [
            InlineKeyboardButton(
                f"• {v} •" if v == current else str(v),
                callback_data=f"{prefix}:{v}",
            )
            for v in values
        ]

    rows = [
        _opt_row("set:obsyag", [3, 5, 7, 10], settings["obsyag"]),
        _opt_row("set:norma", [3, 5, 10, 15], settings["norma"]),
        _opt_row("set:time", ["07:00", "08:00", "09:00", "10:00"], settings["morning_time"]),
    ]

    cat_row = []
    for name, emj, cb in cats:
        mark = "❌" if name in disabled else "✅"
        label = f"{emj or '•'} {name} {mark}"
        cat_row.append(InlineKeyboardButton(label, callback_data=cb))
        if len(cat_row) == 2:
            rows.append(cat_row)
            cat_row = []
    if cat_row:
        rows.append(cat_row)

    rows.append([InlineKeyboardButton("📋 До завдань", callback_data="list:show")])
    return text, InlineKeyboardMarkup(rows)


def next_reminder_keyboard(task_id=None):
    rows = [
        [
            InlineKeyboardButton("⏱ 30 хв", callback_data="next:30"),
            InlineKeyboardButton("1 год", callback_data="next:60"),
            InlineKeyboardButton("2 год", callback_data="next:120"),
        ],
        [
            InlineKeyboardButton("🌆 Сьогодні 18:00", callback_data="next:eve"),
            InlineKeyboardButton("Не треба", callback_data="next:no"),
        ],
    ]
    if task_id is not None:
        rows.append([InlineKeyboardButton("↩️ Скасувати останнє", callback_data=f"undo:{task_id}")])
    return InlineKeyboardMarkup(rows)


async def safe_send(bot, chat_id, text, reply_markup=None, parse_mode=None):
    """Безпечна відправка повідомлення (обробляє блокування бота користувачем)."""
    try:
        return await bot.send_message(
            chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode
        )
    except Forbidden:
        log.warning("Bot was blocked by chat_id=%s", chat_id)
    except TelegramError as exc:
        log.error("Failed to send message to chat_id=%s: %s", chat_id, exc)
    return None


async def send_task_list(context, chat_id):
    with closing(storage.get_conn(DB)) as conn:
        open_tasks = storage.get_open_tasks(conn, chat_id)
        emap = emoji_map(conn, chat_id)
    text, kb = build_list_message(open_tasks, emap)
    await safe_send(context.bot, chat_id, text, reply_markup=kb, parse_mode="HTML")


# ---------- джоби ----------

async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    """Щоденна ранкова розсилка для одного користувача."""
    chat_id = context.job.chat_id
    day = today_str()
    with closing(storage.get_conn(DB)) as conn:
        debts = ensure_today_tasks(conn, chat_id, day)
    if debts:
        await safe_send(
            context.bot,
            chat_id,
            f"↪️ Перенесено з учора: {debts} (тепер борг 🔴)",
        )
    await send_task_list(context, chat_id)


async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    """Відкладене нагадування про решту завдань."""
    chat_id = context.job.chat_id
    with closing(storage.get_conn(DB)) as conn:
        storage.set_next_reminder(conn, chat_id, None)
        open_tasks = storage.get_open_tasks(conn, chat_id)
        emap = emoji_map(conn, chat_id)
    if not open_tasks:
        return
    await safe_send(context.bot, chat_id, "🔔 Нагадування про завдання:")
    text, kb = build_list_message(open_tasks, emap)
    await safe_send(context.bot, chat_id, text, reply_markup=kb, parse_mode="HTML")


def cancel_jobs_by_name(app, name):
    if app.job_queue is None:
        return
    for j in app.job_queue.get_jobs_by_name(name):
        j.schedule_removal()


def schedule_daily(app, chat_id, hhmm):
    """(Пере)планувати ранкову розсилку для користувача."""
    if app.job_queue is None:
        return
    name = f"daily_{chat_id}"
    cancel_jobs_by_name(app, name)
    h, m = map(int, hhmm.split(":"))
    app.job_queue.run_daily(
        daily_job,
        time=dtime(hour=h, minute=m, tzinfo=TZ),
        chat_id=chat_id,
        name=name,
    )


def schedule_reminder(app, chat_id, when):
    """(Пере)планувати одноразове нагадування для користувача."""
    if app.job_queue is None:
        return
    name = f"rem_{chat_id}"
    cancel_jobs_by_name(app, name)
    app.job_queue.run_once(
        reminder_job, when=when, chat_id=chat_id, name=name
    )


# ---------- команди ----------

def _help_text():
    return (
        "Команди:\n"
        "/today — показати завдання зараз\n"
        "/settings — налаштування й категорії кнопками\n"
        "/add — додати своє завдання\n"
        "/mytasks — мої завдання\n"
        "/del N — видалити своє завдання\n"
        "/cats — категорії\n"
        "/addcat — створити категорію\n"
        "/delcat — видалити свою категорію\n"
        "/obsyag N — скільки завдань на день (1–15)\n"
        "/norma N — «по скільки» кожне завдання (1–20)\n"
        "/time ГГ:ХХ — час ранкової розсилки\n"
        "/stats — статистика, серія днів і борги\n"
        "/help — ця довідка"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    with closing(storage.get_conn(DB)) as conn:
        storage.ensure_user(conn, chat_id)
        settings = storage.get_user_settings(conn, chat_id)
    mt = settings["morning_time"]
    ob = settings["obsyag"]
    norma = settings["norma"]
    schedule_daily(context.application, chat_id, mt)
    await update.message.reply_text(
        "Привіт! Я бот «10 на 10» (стартуємо з режиму «5 по 5»).\n\n"
        f"Щодня о {mt} надсилатиму тобі {ob} рандомних мікрозавдань, "
        f"кожне «по {norma}».\n"
        "Виконав — тисни ✅, і я спитаю, коли нагадати про решту.\n"
        "Невиконане за день стане боргом 🔴 й перейде на завтра.\n\n"
        + _help_text()
        + "\n\nСпробуй /today прямо зараз."
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(_help_text())


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    day = today_str()
    with closing(storage.get_conn(DB)) as conn:
        ensure_today_tasks(conn, chat_id, day)
    await send_task_list(context, chat_id)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    with closing(storage.get_conn(DB)) as conn:
        text, kb = build_settings_message(conn, chat_id)
    await update.message.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def cmd_obsyag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    try:
        n = int(context.args[0])
        assert 1 <= n <= 15
    except (IndexError, ValueError, AssertionError):
        await update.message.reply_text("Приклад: /obsyag 7 (від 1 до 15)")
        return
    with closing(storage.get_conn(DB)) as conn:
        storage.set_obsyag(conn, chat_id, n)
    await update.message.reply_text(f"Готово: тепер {n} завдань на день.")


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    # беремо текст після "/add " як є (зберігаємо пробіли й двокрапку)
    raw = update.message.text.partition(" ")[2].strip()
    with closing(storage.get_conn(DB)) as conn:
        if not raw:
            cats = ", ".join(n for n, _ in all_categories(conn, chat_id))
            await update.message.reply_text(
                "Додати завдання:\n"
                "/add прибрати на столі\n"
                "або з категорією: /add Тіло: присісти 20 раз\n\n"
                "Можеш вписати {n}, щоб підставлялася твоя норма: "
                "/add Код: {n} комітів\n\n"
                f"Категорії: {cats}\n"
                "Нову категорію створи через /addcat"
            )
            return
        cat, text = parse_add(raw, lambda h: resolve_category(conn, chat_id, h))
        if len(text) > 200:
            await update.message.reply_text("Занадто довгий текст (максимум 200 символів).")
            return
        storage.add_user_task(conn, chat_id, cat, text)
        total = len(storage.user_task_rows(conn, chat_id))
    await update.message.reply_text(
        f"✅ Додав у «{cat}»: {text}\n"
        f"Своїх завдань усього: {total}. Вони тепер у рандомі.\n"
        "Переглянути — /mytasks"
    )


async def cmd_mytasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    with closing(storage.get_conn(DB)) as conn:
        rows = storage.user_task_rows(conn, chat_id)
        emap = emoji_map(conn, chat_id)
    if not rows:
        await update.message.reply_text(
            "Своїх завдань ще нема. Додай: /add текст завдання"
        )
        return
    lines = ["📋 <b>Твої завдання:</b>\n"]
    for r in rows:
        lines.append(
            f"{r['id']}. {_emoji(r['category'], emap)} {html.escape(r['text'])}"
        )
    lines.append("\nВидалити: /del НОМЕР")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    try:
        task_id = int(context.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text("Приклад: /del 3 (номер бери з /mytasks)")
        return
    with closing(storage.get_conn(DB)) as conn:
        ok = storage.delete_user_task(conn, chat_id, task_id)
    await update.message.reply_text(
        "🗑 Видалив." if ok else "Нема завдання з таким номером. Глянь /mytasks"
    )


async def cmd_addcat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    raw = update.message.text.partition(" ")[2].strip()
    if not raw:
        await update.message.reply_text(
            "Створити категорію:\n"
            "/addcat Робота\n"
            "або з емодзі спереду: /addcat 💼 Робота"
        )
        return
    # якщо перший токен — символ/емодзі (без літер і цифр), беремо його як емодзі
    parts = raw.split()
    emoji = ""
    if parts and not any(ch.isalnum() for ch in parts[0]):
        emoji = parts[0]
        name = " ".join(parts[1:]).strip()
    else:
        name = raw
    if not name:
        await update.message.reply_text("Вкажи назву: /addcat Робота")
        return
    with closing(storage.get_conn(DB)) as conn:
        if resolve_category(conn, chat_id, name):
            await update.message.reply_text(f"Категорія «{name}» вже існує.")
            return
        storage.add_user_category(conn, chat_id, name, emoji)
    shown = f"{emoji} {name}".strip()
    await update.message.reply_text(
        f"✅ Категорія «{shown}» створена.\n"
        f"Додавай у неї: /add {name}: текст завдання"
    )


async def cmd_cats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    with closing(storage.get_conn(DB)) as conn:
        cats = all_categories(conn, chat_id)
        custom = {r["name"] for r in storage.user_categories(conn, chat_id)}
        cnt = Counter(r["category"] for r in storage.user_task_rows(conn, chat_id))
    lines = ["🗂 <b>Категорії:</b>\n"]
    for name, emj in cats:
        tag = " <i>(своя)</i>" if name in custom else ""
        lines.append(f"{emj or '•'} {html.escape(name)} — {cnt.get(name, 0)} завд.{tag}")
    lines.append("\nСтворити: /addcat Назва\nВидалити свою: /delcat Назва")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_delcat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    typed = update.message.text.partition(" ")[2].strip()
    if not typed:
        await update.message.reply_text("Приклад: /delcat Робота (назву бери з /cats)")
        return
    with closing(storage.get_conn(DB)) as conn:
        canon = resolve_category(conn, chat_id, typed)
        custom = {r["name"] for r in storage.user_categories(conn, chat_id)}
        if not canon or canon not in custom:
            await update.message.reply_text(
                "Видаляти можна лише свої категорії. Глянь /cats"
            )
            return
        storage.delete_user_category(conn, chat_id, canon)
    await update.message.reply_text(
        f"🗑 Категорію «{canon}» видалено. Її завдання перенесено в «Моє»."
    )


async def cmd_norma(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    try:
        n = int(context.args[0])
        assert 1 <= n <= 20
    except (IndexError, ValueError, AssertionError):
        await update.message.reply_text("Приклад: /norma 5 (5 по 5) або /norma 10 (10 на 10)")
        return
    with closing(storage.get_conn(DB)) as conn:
        storage.set_norma(conn, chat_id, n)
    await update.message.reply_text(
        f"Готово: тепер кожне завдання «по {n}». "
        "Діє для завдань, які призначу далі (сьогоднішні вже не зміняться)."
    )


async def cmd_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    try:
        hhmm = context.args[0]
        h, m = map(int, hhmm.split(":"))
        assert 0 <= h < 24 and 0 <= m < 60
        hhmm = f"{h:02d}:{m:02d}"
    except (IndexError, ValueError, AssertionError):
        await update.message.reply_text("Приклад: /time 08:00")
        return
    with closing(storage.get_conn(DB)) as conn:
        storage.set_time(conn, chat_id, hhmm)
    schedule_daily(context.application, chat_id, hhmm)
    await update.message.reply_text(f"Готово: ранкова розсилка о {hhmm}.")


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    with closing(storage.get_conn(DB)) as conn:
        st = storage.stats(conn, chat_id, today_str())
        emap = emoji_map(conn, chat_id)
    lines = [
        "📊 <b>Статистика</b>",
        f"Сьогодні виконано: <b>{st['done_today']}</b>",
        f"За останні 7 днів: <b>{st['done_7d']}</b>",
        f"Усього виконано: <b>{st['done_total']}</b>",
        f"Серія днів поспіль 🔥: <b>{st['streak']}</b>",
        f"Відкрито зараз: <b>{st['open']}</b>",
        f"Борг 🔴: <b>{st['debt']}</b>",
    ]
    if st["top_categories"]:
        cats_str = ", ".join(
            f"{_emoji(c, emap)} {html.escape(c)} ({cnt})"
            for c, cnt in st["top_categories"]
        )
        lines.append(f"\nТоп категорій: {cats_str}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ---------- кнопки ----------

def _parse_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _edit_or_ignore(query, text, reply_markup=None, parse_mode=None):
    try:
        await query.edit_message_text(
            text, reply_markup=reply_markup, parse_mode=parse_mode
        )
    except TelegramError:
        pass


def _resolve_cat_token(conn, chat_id, payload):
    kind, _, ident = payload.partition(":")
    if kind == "b":
        idx = _parse_int(ident)
        if idx is not None and 0 <= idx < len(KNOWN_CATEGORIES):
            return KNOWN_CATEGORIES[idx]
    elif kind == "m":
        return "Моє"
    elif kind == "u":
        cid = _parse_int(ident)
        if cid is not None:
            for r in storage.user_categories(conn, chat_id):
                if r["id"] == cid:
                    return r["name"]
    return None


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat_id = q.message.chat_id
    action, _, payload = (q.data or "").partition(":")

    if action == "done":
        await q.answer()
        task_id = _parse_int(payload)
        if task_id is None:
            return
        with closing(storage.get_conn(DB)) as conn:
            ok = storage.mark_done(conn, task_id, chat_id=chat_id)
            open_tasks = storage.get_open_tasks(conn, chat_id)
            emap = emoji_map(conn, chat_id)
        text, kb = build_list_message(open_tasks, emap)
        await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
        if ok and open_tasks:
            await safe_send(
                context.bot,
                chat_id,
                f"🔥 Є! Залишилось {len(open_tasks)}. Коли нагадати про решту?",
                reply_markup=next_reminder_keyboard(task_id=task_id),
            )
        elif ok:
            with closing(storage.get_conn(DB)) as conn:
                storage.set_next_reminder(conn, chat_id, None)
            cancel_jobs_by_name(context.application, f"rem_{chat_id}")
            await safe_send(
                context.bot,
                chat_id,
                "🎉 Усе на сьогодні закрито. Красава!",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("↩️ Скасувати останнє", callback_data=f"undo:{task_id}")]
                ]),
            )
        return

    if action == "undo":
        await q.answer()
        task_id = _parse_int(payload)
        if task_id is None:
            return
        with closing(storage.get_conn(DB)) as conn:
            undone = storage.mark_undone(conn, task_id, chat_id)
        if undone:
            await _edit_or_ignore(q, "↩️ Повернув завдання у список.")
            await send_task_list(context, chat_id)
        else:
            await _edit_or_ignore(q, "Це завдання вже у списку.")
        return

    if action == "list":
        await q.answer()
        with closing(storage.get_conn(DB)) as conn:
            open_tasks = storage.get_open_tasks(conn, chat_id)
            emap = emoji_map(conn, chat_id)
        text, kb = build_list_message(open_tasks, emap)
        await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
        return

    if action == "swap":
        if payload == "menu":
            await q.answer()
            with closing(storage.get_conn(DB)) as conn:
                open_tasks = storage.get_open_tasks(conn, chat_id)
                emap = emoji_map(conn, chat_id)
            text, kb = build_swap_message(open_tasks, emap)
            await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
            return

        task_id = _parse_int(payload)
        if task_id is None:
            await q.answer()
            return
        with closing(storage.get_conn(DB)) as conn:
            current = storage.get_task(conn, task_id, chat_id)
            if not current or current["status"] != "pending":
                await q.answer("Завдання вже недоступне.", show_alert=True)
                return
            settings = storage.get_user_settings(conn, chat_id)
            pool = combined_pool(conn, chat_id)
            since_day = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
            excluded = storage.get_recent_or_open_texts(conn, chat_id, since_day)
            excluded.add(current["text"])
            candidates = picker.pick_tasks(
                pool,
                1,
                exclude_texts=excluded,
                disabled_categories=settings["disabled_cats"],
                norma=settings["norma"],
            )
            if not candidates:
                await q.answer("Немає вільних завдань для заміни.", show_alert=True)
                return
            new_cat, new_tmpl = candidates[0]
            new_text = picker.format_task(new_tmpl, settings["norma"])
            storage.replace_task(conn, task_id, chat_id, new_cat, new_text)
            open_tasks = storage.get_open_tasks(conn, chat_id)
            emap = emoji_map(conn, chat_id)
        await q.answer("🔄 Замінено!")
        text, kb = build_list_message(open_tasks, emap)
        await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
        return

    if action == "debts":
        await q.answer()
        if payload == "menu":
            with closing(storage.get_conn(DB)) as conn:
                open_tasks = storage.get_open_tasks(conn, chat_id)
                emap = emoji_map(conn, chat_id)
            debt_cnt = sum(1 for t in open_tasks if t["is_debt"])
            if not debt_cnt:
                text, kb = build_list_message(open_tasks, emap)
                await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
                return
            await _edit_or_ignore(
                q,
                f"🧹 Списати всі прострочені борги (<b>{debt_cnt}</b> шт.)?\n"
                "Сьогоднішні завдання залишаться у списку.",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("✅ Так, списати", callback_data="debts:clear"),
                        InlineKeyboardButton("« Назад", callback_data="list:show"),
                    ]
                ]),
                parse_mode="HTML",
            )
            return
        if payload == "clear":
            with closing(storage.get_conn(DB)) as conn:
                storage.clear_debts(conn, chat_id)
                open_tasks = storage.get_open_tasks(conn, chat_id)
                emap = emoji_map(conn, chat_id)
            text, kb = build_list_message(open_tasks, emap)
            await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
            return
        return

    if action == "settings":
        await q.answer()
        with closing(storage.get_conn(DB)) as conn:
            text, kb = build_settings_message(conn, chat_id)
        await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
        return

    if action == "set":
        await q.answer()
        key, _, val = payload.partition(":")
        with closing(storage.get_conn(DB)) as conn:
            if key == "obsyag":
                n = _parse_int(val)
                if n and 1 <= n <= 15:
                    storage.set_obsyag(conn, chat_id, n)
            elif key == "norma":
                n = _parse_int(val)
                if n and 1 <= n <= 20:
                    storage.set_norma(conn, chat_id, n)
            elif key == "time" and ":" in val:
                storage.set_time(conn, chat_id, val)
                schedule_daily(context.application, chat_id, val)
            text, kb = build_settings_message(conn, chat_id)
        await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
        return

    if action == "cat":
        with closing(storage.get_conn(DB)) as conn:
            cat_name = _resolve_cat_token(conn, chat_id, payload)
            if not cat_name:
                await q.answer()
                return
            settings = storage.get_user_settings(conn, chat_id)
            pool = combined_pool(conn, chat_id)
            disabled = set(settings["disabled_cats"])
            if cat_name in disabled:
                disabled.remove(cat_name)
            else:
                remaining = [
                    c for c, items in pool.items()
                    if items and c not in disabled and c != cat_name
                ]
                if not remaining:
                    await q.answer(
                        "Має залишатися активною хоча б 1 категорія із завданнями!",
                        show_alert=True,
                    )
                    return
                disabled.add(cat_name)
            storage.set_disabled_cats(conn, chat_id, list(disabled))
            text, kb = build_settings_message(conn, chat_id)
        await q.answer()
        await _edit_or_ignore(q, text, reply_markup=kb, parse_mode="HTML")
        return

    if action == "next":
        await q.answer()
        mapping = {"30": 30, "60": 60, "120": 120}
        now = datetime.now(TZ)
        if payload in mapping:
            delta = timedelta(minutes=mapping[payload])
            target_dt = now + delta
            when = delta
            label = f"через {mapping[payload]} хв"
        elif payload == "eve":
            target_dt = now.replace(hour=18, minute=0, second=0, microsecond=0)
            if target_dt <= now:
                target_dt += timedelta(days=1)
            when = target_dt
            label = "о 18:00"
        else:  # no
            with closing(storage.get_conn(DB)) as conn:
                storage.set_next_reminder(conn, chat_id, None)
            cancel_jobs_by_name(context.application, f"rem_{chat_id}")
            await _edit_or_ignore(q, "Ок, без нагадування. Повернутись — /today")
            return

        with closing(storage.get_conn(DB)) as conn:
            storage.set_next_reminder(
                conn, chat_id, target_dt.isoformat(timespec="seconds")
            )
        schedule_reminder(context.application, chat_id, when)
        await _edit_or_ignore(q, f"⏰ Нагадаю {label}.")
        return

    await q.answer()


# ---------- старт застосунку та помилки ----------

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Unhandled exception while processing update %s", update, exc_info=context.error)


async def on_startup(app: Application):
    """Відновлюємо щоденні джоби та відкладені нагадування після перезапуску."""
    now = datetime.now(TZ)
    with closing(storage.get_conn(DB)) as conn:
        storage.init_db(conn)
        for chat_id in storage.all_chat_ids(conn):
            mt, _ = storage.get_user(conn, chat_id)
            schedule_daily(app, chat_id, mt)
        for chat_id, when_iso in storage.get_pending_reminders(conn):
            try:
                target = datetime.fromisoformat(when_iso)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=TZ)
            except ValueError:
                storage.set_next_reminder(conn, chat_id, None)
                continue
            diff = target - now
            if diff.total_seconds() > 0:
                schedule_reminder(app, chat_id, diff)
            elif diff.total_seconds() >= -7200:
                schedule_reminder(app, chat_id, timedelta(seconds=5))
            else:
                storage.set_next_reminder(conn, chat_id, None)

    try:
        await app.bot.set_my_commands([
            BotCommand("today", "Завдання на сьогодні"),
            BotCommand("stats", "Статистика, серія днів і борги"),
            BotCommand("settings", "Налаштування та категорії"),
            BotCommand("add", "Додати власне завдання"),
            BotCommand("mytasks", "Мої власні завдання"),
            BotCommand("del", "Видалити власне завдання"),
            BotCommand("cats", "Список категорій"),
            BotCommand("addcat", "Створити категорію"),
            BotCommand("delcat", "Видалити свою категорію"),
            BotCommand("obsyag", "Кількість завдань на день"),
            BotCommand("norma", "Норма {n} для завдань"),
            BotCommand("time", "Час ранкової розсилки"),
            BotCommand("help", "Довідка по командах"),
        ])
    except TelegramError as exc:
        log.warning("Could not set bot commands: %s", exc)

    log.info("Daily jobs and reminders restored")


def main():
    load_dotenv_if_present()
    global DB
    DB = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "tenbyten.db"))

    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Немає BOT_TOKEN у змінних оточення")

    # базу створюємо до старту, щоб on_startup мав таблиці
    with closing(storage.get_conn(DB)) as conn:
        storage.init_db(conn)

    app = Application.builder().token(token).post_init(on_startup).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("obsyag", cmd_obsyag))
    app.add_handler(CommandHandler("norma", cmd_norma))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("mytasks", cmd_mytasks))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("addcat", cmd_addcat))
    app.add_handler(CommandHandler("cats", cmd_cats))
    app.add_handler(CommandHandler("delcat", cmd_delcat))
    app.add_handler(CommandHandler("time", cmd_time))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)

    log.info("Bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
