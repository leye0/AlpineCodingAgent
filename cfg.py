import os

API_KEY = os.getenv("OPENROUTER_API_KEY", "")
MODEL = os.getenv("OPENROUTER_MODEL", "meta/muse-ember-1.1")
URL = "https://openrouter.ai/api/v1/chat/completions"
AUTO_RUN = os.getenv("AGENT_AUTO_RUN", "1") == "1"

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "HTTP-Referer": "http://localhost",
    "X-Title": "iSH Modular Agent",
}

SYSTEM_MSG = {
    "role": "system",
    "content": "Concise iSH assistant. Use sh tool when commands are needed.",
}
