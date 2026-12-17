"""Settings from environment variables or a .env file next to the bot."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
#: Your own Telegram user id: unlocks /refresh and /stats. Optional.
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_PATH = os.getenv("DB_PATH", str(Path(__file__).with_name("bot.db")))
#: How often to ask the operator for new schedules, minutes (5 is the polite minimum).
REFRESH_MINUTES = max(5, int(os.getenv("REFRESH_MINUTES", "5") or 5))

# AI assistant: any OpenAI-compatible API with tool calling. Empty key = no AI, buttons only.
# Groq (free tier, default):   LLM_BASE_URL=https://api.groq.com/openai/v1   LLM_MODEL=openai/gpt-oss-120b
# Gemini (free tier):          LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
# Ollama (local, free):        LLM_BASE_URL=http://localhost:11434/v1  LLM_API_KEY=ollama  LLM_MODEL=qwen2.5:7b
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-120b").strip()
