# -*- coding: utf-8 -*-
"""
Telegram-бот "10 на 10".
Щоранку надсилає рандомний список 5-10 мікрозавдань.
Виконане тиснеш кнопкою -> бот пропонує, коли нагадати про решту.
Невиконане за день переноситься на завтра як "борг".

Запуск:  BOT_TOKEN=xxxx python3 bot.py
"""

import os
import logging
from collections import Counter
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes,
)

import storage
import picker
from tasks_pool import TASKS, CATEGORY_EMOJI

TZ = ZoneInfo("Europe/Kyiv")
# База завжди поряд із цим файлом, а не в поточній робочій директорії,
# щоб дані не губились при запуску з іншого місця.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "tenbyten.db"))

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO
)
log = logging.getLogger("tenbyten")


# ---------- хелпери ----------

def today_str():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def _emoji(cat, emap=None):
    return (emap or CATEGORY_EMOJI).get(cat, "•")


def render(picked, norma):
    """Підставляє норму замість {n}. replace, а не format — безпечно для
    власних завдань користувача з будь-якими символами (дужки тощо)."""
    return [(cat, tmpl.replace("{n}", str(norma))) for cat, tmpl in picked]


def combined_pool(conn, chat_id):
    """Вбудований пул + власні завдання користувача."""
    pool = {cat: list(items) for cat, items in TASKS.items()}
    for r in storage.user_task_rows(conn, chat_id):
        pool.setdefault(r["category"], []).append(r["text"])
    return pool


KNOWN_CATEGORIES = list(TASKS.keys())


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


def build_list_message(open_tasks, emap=None):
    """Текст + клавіатура зі списку відкритих завдань."""
    if not open_tasks:
        return "🎉 Усе виконано! Красава.", None

    lines = ["🌅 <b>10 на 10</b> — завдання:\n"]
    buttons, row = [], []
    for i, t in enumerate(open_tasks, start=1):
        mark = "🔴 " if t["is_debt"] else ""
        lines.append(f"{i}. {mark}{_emoji(t['category'], emap)} {t['text']}")
        row.append(InlineKeyboardButton(f"✅ {i}", callback_data=f"done:{t['id']}"))
        if len(row) == 3:
            buttons.append(row); row = []
    if row:
        buttons.append(row)

    debts = sum(1 for t in open_tasks if t["is_debt"])
    if debts:
        lines.append(f"\n🔴 — борг з минулого ({debts})")
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def next_reminder_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏱ 30 хв", callback_data="next:30"),
            InlineKeyboardButton("1 год", callback_data="next:60"),
            InlineKeyboardButton("2 год", callback_data="next:120"),
        ],
        [
            InlineKeyboardButton("🌆 Сьогодні 18:00", callback_data="next:eve"),
            InlineKeyboardButton("Не треба", callback_data="next:no"),
        ],
    ])


async def send_task_list(context, chat_id):
    conn = storage.get_conn(DB)
    open_tasks = storage.get_open_tasks(conn, chat_id)
    emap = emoji_map(conn, chat_id)
    conn.close()
    text, kb = build_list_message(open_tasks, emap)
    await context.bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")


# ---------- джоби ----------

async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    """Щоденна ранкова розсилка для одного користувача."""
    chat_id = context.job.chat_id
    conn = storage.get_conn(DB)
    day = today_str()
    debts = storage.carry_over_debts(conn, chat_id, day)
    if not storage.has_tasks_for_day(conn, chat_id, day):
        _, obsyag = storage.get_user(conn, chat_id)
        norma = storage.get_norma(conn, chat_id)
        pool = combined_pool(conn, chat_id)
        picked = render(picker.pick_tasks(pool, obsyag), norma)
        storage.assign_daily(conn, chat_id, day, picked)
    conn.close()
    if debts:
        await context.bot.send_message(
            chat_id, f"↪️ Перенесено з учора: {debts} (тепер борг 🔴)"
        )
    await send_task_list(context, chat_id)


async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    """Відкладене нагадування про решту завдань."""
    chat_id = context.job.chat_id
    await context.bot.send_message(chat_id, "🔔 Нагадування про завдання:")
    await send_task_list(context, chat_id)


def schedule_daily(app, chat_id, hhmm):
    """(Пере)планувати ранкову розсилку для користувача."""
    name = f"daily_{chat_id}"
    for j in app.job_queue.get_jobs_by_name(name):
        j.schedule_removal()
    h, m = map(int, hhmm.split(":"))
    app.job_queue.run_daily(
        daily_job, time=dtime(hour=h, minute=m, tzinfo=TZ),
        chat_id=chat_id, name=name,
    )


# ---------- команди ----------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    conn = storage.get_conn(DB)
    storage.ensure_user(conn, chat_id)
    mt, ob = storage.get_user(conn, chat_id)
    norma = storage.get_norma(conn, chat_id)
    conn.close()
    schedule_daily(context.application, chat_id, mt)
    await update.message.reply_text(
        "Привіт! Я бот «10 на 10» (стартуємо з режиму «5 по 5»).\n\n"
        f"Щодня о {mt} надсилатиму тобі {ob} рандомних мікрозавдань, "
        f"кожне «по {norma}».\n"
        "Виконав — тисни ✅, і я спитаю, коли нагадати про решту.\n"
        "Невиконане за день стане боргом 🔴 й перейде на завтра.\n\n"
        "Команди:\n"
        "/today — показати завдання зараз\n"
        "/add — додати своє завдання\n"
        "/mytasks — мої завдання\n"
        "/del N — видалити своє завдання\n"
        "/cats — категорії\n"
        "/addcat — створити категорію\n"
        "/delcat — видалити свою категорію\n"
        "/obsyag N — скільки завдань на день (1–15)\n"
        "/norma N — «по скільки» кожне завдання (5 по 5 / 10 на 10)\n"
        "/time ГГ:ХХ — час ранкової розсилки\n"
        "/stats — статистика й борги\n\n"
        "Спробуй /today прямо зараз."
    )


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    conn = storage.get_conn(DB)
    day = today_str()
    storage.carry_over_debts(conn, chat_id, day)
    if not storage.has_tasks_for_day(conn, chat_id, day):
        _, obsyag = storage.get_user(conn, chat_id)
        norma = storage.get_norma(conn, chat_id)
        pool = combined_pool(conn, chat_id)
        storage.assign_daily(
            conn, chat_id, day, render(picker.pick_tasks(pool, obsyag), norma)
        )
    conn.close()
    await send_task_list(context, chat_id)


async def cmd_obsyag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    try:
        n = int(context.args[0])
        assert 1 <= n <= 15
    except (IndexError, ValueError, AssertionError):
        await update.message.reply_text("Приклад: /obsyag 7 (від 1 до 15)")
        return
    conn = storage.get_conn(DB)
    storage.set_obsyag(conn, chat_id, n)
    conn.close()
    await update.message.reply_text(f"Готово: тепер {n} завдань на день.")


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    # беремо текст після "/add " як є (зберігаємо пробіли й двокрапку)
    raw = update.message.text.partition(" ")[2].strip()
    conn = storage.get_conn(DB)
    if not raw:
        cats = ", ".join(n for n, _ in all_categories(conn, chat_id))
        conn.close()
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
    storage.add_user_task(conn, chat_id, cat, text)
    total = len(storage.user_task_rows(conn, chat_id))
    conn.close()
    await update.message.reply_text(
        f"✅ Додав у «{cat}»: {text}\n"
        f"Своїх завдань усього: {total}. Вони тепер у рандомі.\n"
        "Переглянути — /mytasks"
    )


async def cmd_mytasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    conn = storage.get_conn(DB)
    rows = storage.user_task_rows(conn, chat_id)
    emap = emoji_map(conn, chat_id)
    conn.close()
    if not rows:
        await update.message.reply_text(
            "Своїх завдань ще нема. Додай: /add текст завдання"
        )
        return
    lines = ["📋 <b>Твої завдання:</b>\n"]
    for r in rows:
        lines.append(f"{r['id']}. {_emoji(r['category'], emap)} {r['text']}")
    lines.append("\nВидалити: /del НОМЕР")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    try:
        task_id = int(context.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text("Приклад: /del 3 (номер бери з /mytasks)")
        return
    conn = storage.get_conn(DB)
    ok = storage.delete_user_task(conn, chat_id, task_id)
    conn.close()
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
    conn = storage.get_conn(DB)
    if resolve_category(conn, chat_id, name):
        conn.close()
        await update.message.reply_text(f"Категорія «{name}» вже існує.")
        return
    storage.add_user_category(conn, chat_id, name, emoji)
    conn.close()
    shown = f"{emoji} {name}".strip()
    await update.message.reply_text(
        f"✅ Категорія «{shown}» створена.\n"
        f"Додавай у неї: /add {name}: текст завдання"
    )


async def cmd_cats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    conn = storage.get_conn(DB)
    cats = all_categories(conn, chat_id)
    custom = {r["name"] for r in storage.user_categories(conn, chat_id)}
    cnt = Counter(r["category"] for r in storage.user_task_rows(conn, chat_id))
    conn.close()
    lines = ["🗂 <b>Категорії:</b>\n"]
    for name, emj in cats:
        tag = " <i>(своя)</i>" if name in custom else ""
        lines.append(f"{emj or '•'} {name} — {cnt.get(name, 0)} завд.{tag}")
    lines.append("\nСтворити: /addcat Назва\nВидалити свою: /delcat Назва")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_delcat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    typed = update.message.text.partition(" ")[2].strip()
    if not typed:
        await update.message.reply_text("Приклад: /delcat Робота (назву бери з /cats)")
        return
    conn = storage.get_conn(DB)
    canon = resolve_category(conn, chat_id, typed)
    custom = {r["name"] for r in storage.user_categories(conn, chat_id)}
    if not canon or canon not in custom:
        conn.close()
        await update.message.reply_text(
            "Видаляти можна лише свої категорії. Глянь /cats"
        )
        return
    storage.delete_user_category(conn, chat_id, canon)
    conn.close()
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
    conn = storage.get_conn(DB)
    storage.set_norma(conn, chat_id, n)
    conn.close()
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
    conn = storage.get_conn(DB)
    storage.set_time(conn, chat_id, hhmm)
    conn.close()
    schedule_daily(context.application, chat_id, hhmm)
    await update.message.reply_text(f"Готово: ранкова розсилка о {hhmm}.")


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    conn = storage.get_conn(DB)
    st = storage.stats(conn, chat_id, today_str())
    conn.close()
    await update.message.reply_text(
        f"📊 Сьогодні виконано: {st['done_today']}\n"
        f"Відкрито зараз: {st['open']}\n"
        f"Борг 🔴: {st['debt']}"
    )


# ---------- кнопки ----------

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chat_id = q.message.chat_id
    action, _, payload = q.data.partition(":")

    if action == "done":
        conn = storage.get_conn(DB)
        ok = storage.mark_done(conn, int(payload))
        open_tasks = storage.get_open_tasks(conn, chat_id)
        emap = emoji_map(conn, chat_id)
        conn.close()
        # оновлюємо список у тому ж повідомленні
        text, kb = build_list_message(open_tasks, emap)
        try:
            await q.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass
        if ok and open_tasks:
            await context.bot.send_message(
                chat_id,
                f"🔥 Є! Залишилось {len(open_tasks)}. Коли нагадати про решту?",
                reply_markup=next_reminder_keyboard(),
            )
        elif ok:
            await context.bot.send_message(chat_id, "🎉 Усе на сьогодні закрито. Красава!")

    elif action == "next":
        mapping = {"30": 30, "60": 60, "120": 120}
        if payload in mapping:
            when = timedelta(minutes=mapping[payload])
            label = f"через {mapping[payload]} хв"
        elif payload == "eve":
            now = datetime.now(TZ)
            when = now.replace(hour=18, minute=0, second=0, microsecond=0)
            if when <= now:
                when += timedelta(days=1)
            label = "о 18:00"
        else:  # no
            await q.edit_message_text("Ок, без нагадування. Повернутись — /today")
            return
        context.job_queue.run_once(
            reminder_job, when=when, chat_id=chat_id, name=f"rem_{chat_id}"
        )
        await q.edit_message_text(f"⏰ Нагадаю {label}.")


# ---------- старт застосунку ----------

async def on_startup(app: Application):
    """Відновлюємо щоденні джоби для всіх користувачів після перезапуску."""
    conn = storage.get_conn(DB)
    storage.init_db(conn)
    for chat_id in storage.all_chat_ids(conn):
        mt, _ = storage.get_user(conn, chat_id)
        schedule_daily(app, chat_id, mt)
    conn.close()
    log.info("Daily jobs restored")


def main():
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Немає BOT_TOKEN у змінних оточення")

    # базу створюємо до старту, щоб on_startup мав таблиці
    conn = storage.get_conn(DB)
    storage.init_db(conn)
    conn.close()

    app = Application.builder().token(token).post_init(on_startup).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("today", cmd_today))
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

    log.info("Bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
