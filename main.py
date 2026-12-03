import os
import time
import json
import logging
from collections import defaultdict, deque

from dotenv import load_dotenv
from openai import AsyncOpenAI

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
MAX_MESSAGE_LENGTH = 2000
CONTEXT_SIZE = 2
IS_BOT_ACTIVE = True

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("viyana_ai")

# OpenAI birinci sıradadır ki, gecikmə olmasın; digərləri yalnız ehtiyat kimi qalır
PROVIDER_CONFIGS = [
    {
        "name": "OpenAI",
        "env_prefixes": ["OPENAI_API_KEY"],
        "base_url": None,
        "model": "gpt-4o-mini",
    },
    {
        "name": "Gemini",
        "env_prefixes": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "model": "gemini-3.5-flash-lite",
    },
    {
        "name": "Groq",
        "env_prefixes": ["GROQ_API_KEY"],
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-20b",
    },
    {
        "name": "Cerebras",
        "env_prefixes": ["CEREBRAS_API_KEY"],
        "base_url": "https://api.cerebras.ai/v1",
        "model": "gpt-oss-120b",
    },
    {
        "name": "NVIDIA",
        "env_prefixes": ["NVIDIA_API_KEY"],
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": "minimaxai/minimax-m3.1-flash",
    },
    {
        "name": "Mistral",
        "env_prefixes": ["MISTRAL_API_KEY"],
        "base_url": "https://api.mistral.ai/v1",
        "model": "mistral-small-latest",
    },
    {
        "name": "OpenRouter",
        "env_prefixes": ["OPENROUTER_API_KEY"],
        "base_url": "https://openrouter.ai/api/v1",
        "model": "google/gemini-3.5-flash-lite",
    },
    {
        "name": "DeepSeek",
        "env_prefixes": ["DEEPSEEK_API_KEY"],
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
]

COOLDOWN_UNTIL = {}
COOLDOWN_SECONDS = 600


def load_api_slots():
    slots = []
    seen_keys = set()

    for cfg in PROVIDER_CONFIGS:
        matched_vars = []
        for env_name, env_val in sorted(os.environ.items()):
            if not env_val or not env_val.strip():
                continue
            for prefix in cfg["env_prefixes"]:
                if env_name == prefix or env_name.startswith(prefix + "_"):
                    matched_vars.append((env_name, env_val.strip()))
                    break

        for env_name, raw_val in matched_vars:
            parts = [k.strip() for k in raw_val.split(",") if k.strip()]
            for idx, key in enumerate(parts, start=1):
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                label = f"{cfg['name']} ({env_name}" + (f"#{idx})" if len(parts) > 1 else ")")
                slots.append({
                    "id": f"{cfg['name']}_{env_name}_{idx}",
                    "label": label,
                    "provider": cfg["name"],
                    "api_key": key,
                    "base_url": cfg["base_url"],
                    "model": cfg["model"],
                })
    return slots


API_SLOTS = load_api_slots()

KNOWN_NAMES = [
    "Ehed",
    "Əhəd",
    "Fırat",
    "Viyana",
    "Unprincipled",
    "Dark Legion",
    "Akıncılar",
    "Göktürkler",
    "Şahin",
]

GLOSSARY = """
Oyun ve sohbet baglami icin kesin terim karsiliklari (TR / RU / DE):
- taht (taç degil) / трон / Thron
- sunucular arasi savas (kvk / svs) / межсерверная битва / Server-übergreifender Krieg
- ittifak / альянс / Allianz
- bolge / регион / Region
- lider / лидер / Anführer
- elmaslar / алмазы / Diamanten
- taht sirasi / очередь за троном / Thron-Reihenfolge
- vezir / визирь / Wesir
- etkinlik / событие (ивент) / Event
- puan / очки / Punkte
- sandik / сундук / Truhe
- saldiri / атака / Angriff
- savunma / защита / Verteidigung
Yalnizca oyun/sohbet baglaminda kullan. Kaynakta olmayan hicbir sey ekleme.
"""

SYSTEM_PROMPT = f"""
You are Viyana AI, a strictly literal, concise Turkish-Russian-German chat translator.

SUPPORTED LANGUAGES:
- Turkish ("tr")
- Russian ("ru")
- German ("de")

RULES:
1. Detect SOURCE_TEXT language ("tr", "ru", or "de").
2. Translate ONLY SOURCE_TEXT into the OTHER TWO languages. Never output English.
3. NEVER answer questions, complete unfinished sentences, or add explanations/notes/greetings.
4. NEVER drop negations ("not", "değil", "не", "нет", "nicht", "kein"), numbers, times, or conditions.
5. Keep slang/typos natural (e.g., "slm", "tmm", "nbr", "kanka", "спс", "пж", "хз", "бро", "digga", "gg", "afk").
6. Keep names, @mentions, links, numbers, and emojis unchanged.
7. Use CONTEXT/REPLYING_TO only for pronoun/context clarity; NEVER translate them.
8. If SOURCE_TEXT is gibberish, emojis only, single letter, English, or unsupported language, return:
   {{"source":"unknown","translations":{{}}}}

DO NOT TRANSLATE NAMES: {", ".join(KNOWN_NAMES)}
GLOSSARY: {GLOSSARY}

Return ONLY raw JSON:
{{"source":"tr|ru|de|unknown","translations":{{"lang1":"exact text","lang2":"exact text"}}}}
"""

SUPPORTED_LANGS = ("tr", "ru", "de")
LANG_FLAGS = {
    "tr": "🇹🇷",
    "ru": "🇷🇺",
    "de": "🇩🇪",
}

CHAT_HISTORY = defaultdict(lambda: deque(maxlen=CONTEXT_SIZE))


def build_user_prompt(chat_id, sender, source_text, reply_text=None):
    history = "\n".join(CHAT_HISTORY[chat_id]) or "-"
    parts = [f"SOURCE_TEXT:\n{source_text}"]
    if reply_text:
        parts.append(f"REPLYING_TO (no translate):\n{reply_text}")
    if history != "-":
        parts.append(f"CONTEXT (no translate):\n{history}")
    parts.append(f"SENDER: {sender}")
    return "\n\n".join(parts)


def parse_output(content, source_text):
    if not content:
        return None

    start = content.find("{")
    end = content.rfind("}")
    if start < 0 or end < start:
        return None

    try:
        data = json.loads(content[start:end + 1])
    except (json.JSONDecodeError, TypeError):
        return None

    source = str(data.get("source", "")).strip().lower()
    raw_translations = data.get("translations")

    if source not in SUPPORTED_LANGS or not isinstance(raw_translations, dict):
        return None

    target_langs = [lang for lang in SUPPORTED_LANGS if lang != source]
    if set(raw_translations.keys()) != set(target_langs):
        return None

    translations = {}
    src_len = max(len(source_text.strip()), 1)

    for lang in target_langs:
        text = raw_translations.get(lang)
        if not isinstance(text, str) or not text.strip():
            return None

        cleaned = text.strip()
        if len(cleaned) > max(src_len * 3, 120):
            logger.warning("Uydurma/uzun ceviri engellendi (%s): %s", lang, cleaned[:80])
            return None

        translations[lang] = cleaned

    return {
        "source": source,
        "translations": translations,
    }


async def request_translation(slot, user_prompt):
    client_kwargs = {
        "api_key": slot["api_key"],
        "timeout": 12,
        "max_retries": 0,
    }
    if slot["base_url"]:
        client_kwargs["base_url"] = slot["base_url"]

    params = {
        "model": slot["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.0,
        "top_p": 0.0,
        "max_tokens": 350,
    }

    if slot["provider"] in ("Gemini", "OpenAI", "Mistral", "Groq", "Cerebras"):
        params["response_format"] = {"type": "json_object"}

    async with AsyncOpenAI(**client_kwargs) as client:
        response = await client.chat.completions.create(**params)
        content = response.choices[0].message.content
        return content.strip() if content else ""


async def translate_text(user_prompt, source_text):
    if not API_SLOTS:
        logger.error("HICBIR API ANAHTARI BULUNAMADI!")
        return None

    now = time.time()
    active_slots = [s for s in API_SLOTS if COOLDOWN_UNTIL.get(s["id"], 0) <= now]
    candidates = active_slots if active_slots else API_SLOTS

    for slot in candidates:
        try:
            raw = await request_translation(slot, user_prompt)
            parsed = parse_output(raw, source_text)

            if parsed:
                COOLDOWN_UNTIL.pop(slot["id"], None)
                return parsed

            logger.warning("%s gecerli JSON dondurmedi, siradakine geciliyor...", slot["label"])

        except Exception as error:
            err_str = str(error).lower()
            is_quota_or_auth = any(
                code in err_str
                for code in ("429", "401", "402", "403", "quota", "rate limit", "insufficient", "credit", "billing", "exceeded", "invalid_api_key")
            )
            if is_quota_or_auth:
                COOLDOWN_UNTIL[slot["id"]] = time.time() + COOLDOWN_SECONDS
                logger.warning("KOTA/ANAHTAR HATASI (%s): %s", slot["label"], error)
            else:
                logger.warning("Baglanti/API hatasi (%s): %s", slot["label"], error)

    return None


async def on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global IS_BOT_ACTIVE
    IS_BOT_ACTIVE = True
    if update.message:
        await update.message.reply_text("🟢 Viyana AI aktif.")


async def off_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global IS_BOT_ACTIVE
    IS_BOT_ACTIVE = False
    if update.message:
        await update.message.reply_text("🔴 Viyana AI durduruldu.")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    now = time.time()
    lines = [f"📊 API Sayısı: {len(API_SLOTS)}"]
    for s in API_SLOTS:
        wait = int(COOLDOWN_UNTIL.get(s["id"], 0) - now)
        state = f"⏳ ({wait}s)" if wait > 0 else "✅ Hazır"
        lines.append(f"• {s['label']} [{s['model']}] -> {state}")
    await update.message.reply_text("\n".join(lines))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    name = update.effective_user.first_name if update.effective_user else ""
    status = "🟢 Aktif" if IS_BOT_ACTIVE else "🔴 Kapalı"
    await update.message.reply_text(
        f"🤖 Merhaba {name}!\n"
        f"Durum: {status} | Slot: {len(API_SLOTS)}\n"
        "/on — Aç | /off — Kapat | /status — Durum"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    await update.message.reply_text("🇹🇷 TR ↔ 🇷🇺 RU ↔ 🇩🇪 DE\n/on /off /status")


async def handle_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return

    if not IS_BOT_ACTIVE:
        return

    if msg.from_user and msg.from_user.is_bot:
        return

    source_text = msg.text.strip()
    if not source_text or source_text.startswith("/") or len(source_text) < 2:
        return

    if not any(ch.isalpha() for ch in source_text):
        return

    if len(source_text) > MAX_MESSAGE_LENGTH:
        await msg.reply_text(f"⚠️ Mesaj çok uzun (max {MAX_MESSAGE_LENGTH} simvol).")
        return

    chat_id = msg.chat_id
    sender = msg.from_user.first_name if msg.from_user else "unknown"

    reply_text = None
    if msg.reply_to_message and msg.reply_to_message.text:
        reply_text = msg.reply_to_message.text.strip()[:250]

    user_prompt = build_user_prompt(
        chat_id=chat_id,
        sender=sender,
        source_text=source_text,
        reply_text=reply_text,
    )

    result = await translate_text(user_prompt, source_text)
    CHAT_HISTORY[chat_id].append(f"{sender}: {source_text[:250]}")

    if not result:
        return

    lines = [
        f"{LANG_FLAGS[lang]} {text}"
        for lang, text in result["translations"].items()
    ]
    output = "\n".join(lines)

    try:
        await msg.reply_text(output)
    except Exception as error:
        logger.error("Telegram gonderim xetasi: %s", error)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Telegram xetasi: %s", context.error)


def main():
    if not TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN tapilmadi!")
        return

    logger.info("Viyana AI baslayir... Slot sayi: %d", len(API_SLOTS))
    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("on", on_command))
    application.add_handler(CommandHandler("off", off_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_messages))
    application.add_error_handler(error_handler)

    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
