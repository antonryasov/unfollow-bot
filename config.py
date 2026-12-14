"""Конфигурация: переменные окружения и пути."""
import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ALLOWED_TELEGRAM_ID = int(os.environ.get("ALLOWED_TELEGRAM_ID", "0") or 0)
DATA_DIR = os.environ.get("DATA_DIR", "data")
PORT = int(os.environ.get("PORT", "10000"))

os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "bot.db")
SESSION_PATH = os.path.join(DATA_DIR, "instagram_session.json")

if not BOT_TOKEN:
    raise RuntimeError(
        "Не задан BOT_TOKEN. Получите его у @BotFather и укажите в переменных окружения "
        "(или в файле .env)."
    )
