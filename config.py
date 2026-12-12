import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "utility.db")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")
