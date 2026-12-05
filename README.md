# Бот «10 на 10»

Щоранку надсилає 5–10 рандомних мікрозавдань. Виконане тиснеш ✅ — бот
питає, коли нагадати про решту. Невиконане за день стає боргом 🔴 й
переноситься на наступний день.

## Файли
- `bot.py` — сам бот (команди, кнопки, джоби)
- `storage.py` — SQLite: завдання, статуси, борги, налаштування
- `picker.py` — рандом-вибірка з балансом між категоріями
- `tasks_pool.py` — **пул завдань, редагуй тут**
- `requirements.txt`, `ten-by-ten.service`, `.env.example`

## Команди бота
- `/start` — реєстрація + запуск щоденної розсилки
- `/today` — показати завдання зараз
- `/settings` — інтерактивні налаштування (кількість, норма, час, категорії)
- `/add ТЕКСТ` — додати власне завдання (можна `Категорія: Текст` і `{n}`)
- `/mytasks` — список власних завдань
- `/del N` — видалити власне завдання
- `/cats`, `/addcat`, `/delcat` — перегляд, створення та видалення власних категорій
- `/obsyag N` — скільки завдань на день (1–15)
- `/norma N` — «по скільки» кожне завдання (1–20)
- `/time ГГ:ХХ` — час ранкової розсилки
- `/stats` — статистика, серія днів, топ категорій і борги
- `/help` — довідка по командах

## 1. Створити бота
Напиши [@BotFather](https://t.me/BotFather) → `/newbot` → отримай токен.

## 2. Локальний запуск (для перевірки)
```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
BOT_TOKEN=твій_токен python bot.py
```
У Telegram натисни `/start`, потім `/today`.

## 3. Деплой на сервер (Oracle Always Free / Hetzner)
```bash
# на сервері
sudo apt update && sudo apt install -y python3-venv
git clone <repo>  # або scp -r ten-by-ten ubuntu@SERVER:~/
cd ~/ten-by-ten
python3 -m venv venv
venv/bin/pip install -r requirements.txt

cp ..env .env && nano .env   # встав BOT_TOKEN

# автозапуск через systemd
sudo cp ten-by-ten.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ten-by-ten
systemctl status ten-by-ten        # перевірка
journalctl -u ten-by-ten -f        # логи наживо
```
Бот працюватиме 24/7 і сам перезапуститься після падіння/ребуту.
Публічний IP і HTTPS **не потрібні** — це polling.

> Якщо користувач на сервері не `ubuntu`, поправ `User=` і шляхи в
> `ten-by-ten.service` та `.env`.
