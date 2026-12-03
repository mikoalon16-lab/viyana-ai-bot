import os
import re
import time
import json
import asyncio
import sqlite3
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict, deque

from dotenv import load_dotenv
from openai import AsyncOpenAI

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ChatMemberHandler,
    ContextTypes,
    filters,
)

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
BOT_GROUP_PASSWORD = (os.getenv("BOT_GROUP_PASSWORD") or "harun1995").strip()
DB_PATH = os.getenv("BOT_DB_PATH", "viyana_bot.db")
TZ = ZoneInfo("Asia/Baku")

MAX_MESSAGE_LENGTH = 2000
CONTEXT_SIZE = 2

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("viyana_ai")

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


def current_day_key() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chat_states (
            chat_id INTEGER PRIMARY KEY,
            chat_title TEXT,
            authorized INTEGER DEFAULT 0,
            bot_enabled INTEGER DEFAULT 0,
            awaiting_password INTEGER DEFAULT 0,
            updated_at REAL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_msg_counts (
            day_key TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            display_name TEXT NOT NULL,
            msg_count INTEGER DEFAULT 0,
            PRIMARY KEY (day_key, chat_id, user_id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_report_log (
            day_key TEXT PRIMARY KEY,
            sent_at REAL
        )
    """)
    conn.commit()
    conn.close()


def get_chat_state(chat_id: int) -> dict:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT authorized, bot_enabled, awaiting_password FROM chat_states WHERE chat_id = ?",
        (chat_id,),
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        return {
            "authorized": False,
            "bot_enabled": False,
            "awaiting_password": True,
        }
    return {
        "authorized": bool(row[0]),
        "bot_enabled": bool(row[1]),
        "awaiting_password": bool(row[2]),
    }


def save_chat_state(
    chat_id: int,
    chat_title: str = "",
    authorized: bool = False,
    bot_enabled: bool = False,
    awaiting_password: bool = False,
):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO chat_states (chat_id, chat_title, authorized, bot_enabled, awaiting_password, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            chat_title = COALESCE(NULLIF(excluded.chat_title, ''), chat_states.chat_title),
            authorized = excluded.authorized,
            bot_enabled = excluded.bot_enabled,
            awaiting_password = excluded.awaiting_password,
            updated_at = excluded.updated_at
        """,
        (
            chat_id,
            chat_title,
            1 if authorized else 0,
            1 if bot_enabled else 0,
            1 if awaiting_password else 0,
            time.time(),
        ),
    )
    conn.commit()
    conn.close()


def increment_user_msg_count(chat_id: int, user_id: int, display_name: str):
    day_key = current_day_key()
    clean_name = (display_name or "İstifadəçi").strip()[:60]
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO daily_msg_counts (day_key, chat_id, user_id, display_name, msg_count)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT(day_key, chat_id, user_id) DO UPDATE SET
            display_name = excluded.display_name,
            msg_count = daily_msg_counts.msg_count + 1
        """,
        (day_key, chat_id, user_id, clean_name),
    )
    conn.commit()
    conn.close()


def get_top_20_for_day(chat_id: int, day_key: str) -> list:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT display_name, msg_count
        FROM daily_msg_counts
        WHERE day_key = ? AND chat_id = ?
        ORDER BY msg_count DESC, display_name ASC
        LIMIT 20
        """,
        (day_key, chat_id),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def get_active_group_chats() -> list:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT chat_id, chat_title
        FROM chat_states
        WHERE authorized = 1 AND bot_enabled = 1 AND chat_id < 0
        """
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def was_report_sent(day_key: str) -> bool:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM daily_report_log WHERE day_key = ?", (day_key,))
    row = cur.fetchone()
    conn.close()
    return row is not None


def mark_report_sent(day_key: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO daily_report_log (day_key, sent_at) VALUES (?, ?)",
        (day_key, time.time()),
    )
    conn.commit()
    conn.close()


def clear_day_counts(day_key: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM daily_msg_counts WHERE day_key = ?", (day_key,))
    conn.commit()
    conn.close()


def format_top_20_message(chat_id: int, day_key: str, header_title: str) -> str:
    rows = get_top_20_for_day(chat_id, day_key)
    if not rows:
        return f"{header_title}\n\nBu gün hələ mesaj yazılmayıb."

    lines = [header_title, ""]
    for idx, (name, count) in enumerate(rows, start=1):
        lines.append(f"{idx}-ci sıra: {name} — {count} mesaj")
    return "\n".join(lines)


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
You are Viyana AI, an intelligent, strictly literal Turkish-Russian-German chat translator.

SUPPORTED TARGET LANGUAGES:
- Turkish ("tr")
- Russian ("ru")
- German ("de")

SMART DETECTION & TYPO RECOVERY:
1. Users often type Turkish using an English keyboard (e.g. writing "i" instead of "ü", "c" instead of "ç", "s" instead of "ş", "g" instead of "ğ", "o" instead of "ö") or make keyboard typos/missing letters (e.g. "selm" -> "selam", "nbr", "tmm", "iyimisn" -> "iyisin").
2. Users may mix occasional English phrases inside a chat message (e.g. "Salam, necəsən? İyimisən? I am fine."). Infer the primary intent/language of the message ("tr", "ru", or "de") and translate ONLY into the OTHER TWO languages ("tr", "ru", "de").
3. Understand gaming slang, abbreviations, and keyboard slips naturally without inventing extra meaning.

STRICT ANTI-HALLUCINATION RULES:
1. Translate ONLY what is written; NEVER add extra words, explanations, greetings, notes, emojis, or continuations.
2. NEVER answer questions in SOURCE_TEXT; translate the question itself.
3. NEVER drop negations ("not", "değil", "не", "нет", "nicht", "kein"), numbers, times, or conditions.
4. Keep proper names, @mentions, links, and numbers intact.
5. Use CONTEXT/REPLYING_TO only for pronoun/typo disambiguation; NEVER translate them.
6. ONLY if SOURCE_TEXT has zero letters/words (only symbols/emojis), return:
   {{"source":"unknown","translations":{{}}}}

DO NOT TRANSLATE NAMES: {", ".join(KNOWN_NAMES)}
GLOSSARY: {GLOSSARY}

Return ONLY raw JSON:
{{"source":"tr|ru|de|unknown","translations":{{"lang1":"exact translation","lang2":"exact translation"}}}}
"""

SUPPORTED_LANGS = ("tr", "ru", "de")
LANG_FLAGS = {
    "tr": "🇹🇷",
    "ru": "🇷🇺",
    "de": "🇩🇪",
}

CHAT_HISTORY = defaultdict(lambda: deque(maxlen=CONTEXT_SIZE))
LOCK_NOTICE_SENT = {}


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
        if len(source_text.strip()) > 15 and len(cleaned) > max(src_len * 3, 180):
            logger.warning("Uzun/uydurma ceviri engellendi (%s): %s", lang, cleaned[:80])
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


async def daily_noon_report_loop(application):
    while True:
        now = datetime.now(TZ)
        target = now.replace(hour=12, minute=0, second=0, microsecond=0)
        if now >= target:
            target = target + timedelta(days=1)

        sleep_seconds = max((target - now).total_seconds(), 1)
        await asyncio.sleep(sleep_seconds)

        run_time = datetime.now(TZ)
        report_day_key = run_time.strftime("%Y-%m-%d")

        if was_report_sent(report_day_key):
            await asyncio.sleep(65)
            continue

        groups = get_active_group_chats()
        for chat_id, chat_title in groups:
            text = format_top_20_message(
                chat_id=chat_id,
                day_key=report_day_key,
                header_title=f"📊 Günlük İlk 20 Sıralama ({report_day_key} — 12:00)",
            )
            try:
                await application.bot.send_message(chat_id=chat_id, text=text)
            except Exception as error:
                logger.error("12:00 hesabat gonderilemedi [chat=%s]: %s", chat_id, error)

        clear_day_counts(report_day_key)
        mark_report_sent(report_day_key)
        await asyncio.sleep(65)


async def on_bot_added(update: Update, context: ContextTypes.DEFAULT_TYPE):
    member_update = update.my_chat_member
    if not member_update:
        return

    new_status = member_update.new_chat_member.status
    if new_status in ("member", "administrator"):
        chat = member_update.chat
        save_chat_state(
            chat_id=chat.id,
            chat_title=chat.title or "",
            authorized=False,
            bot_enabled=False,
            awaiting_password=True,
        )
        await context.bot.send_message(
            chat_id=chat.id,
            text="🔒 Botu aktif etmek için şifrəni yazın.",
        )


async def on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat = update.effective_chat
    state = get_chat_state(chat.id)
    save_chat_state(
        chat_id=chat.id,
        chat_title=chat.title or "",
        authorized=state["authorized"],
        bot_enabled=False,
        awaiting_password=True,
    )
    await update.message.reply_text("🔒 Botu açmaq üçün şifrəni yazın.")


async def off_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    chat = update.effective_chat
    state = get_chat_state(chat.id)
    save_chat_state(
        chat_id=chat.id,
        chat_title=chat.title or "",
        authorized=state["authorized"],
        bot_enabled=False,
        awaiting_password=False,
    )
    await update.message.reply_text("🔴 Bot söndürüldü.")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    day_key = current_day_key()
    msg_text = format_top_20_message(
        chat_id=update.effective_chat.id,
        day_key=day_key,
        header_title=f"📊 Bugünkü İlk 20 Sıralama ({day_key})",
    )
    await update.message.reply_text(msg_text)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    name = update.effective_user.first_name if update.effective_user else ""
    state = get_chat_state(update.effective_chat.id)
    active = state["bot_enabled"] and state["authorized"]
    await update.message.reply_text(
        f"🤖 Merhaba {name}!\n"
        f"Durum: {'🟢 Aktif' if active else '🔴 Kapalı'}\n"
        "Əmrlər: bot on / bot off / /status"
    )


async def handle_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.text:
        return

    if msg.from_user and msg.from_user.is_bot:
        return

    source_text = msg.text.strip()
    if not source_text or source_text.startswith("/"):
        return

    chat_id = msg.chat_id
    chat_title = msg.chat.title or ""
    normalized_cmd = re.sub(r"\s+", " ", source_text.lower()).strip()

    if normalized_cmd == "bot off":
        state = get_chat_state(chat_id)
        save_chat_state(
            chat_id=chat_id,
            chat_title=chat_title,
            authorized=state["authorized"],
            bot_enabled=False,
            awaiting_password=False,
        )
        await msg.reply_text("🔴 Bot söndürüldü.")
        return

    if normalized_cmd == "bot on":
        state = get_chat_state(chat_id)
        save_chat_state(
            chat_id=chat_id,
            chat_title=chat_title,
            authorized=state["authorized"],
            bot_enabled=False,
            awaiting_password=True,
        )
        await msg.reply_text("🔒 Botu aktiv etmək üçün şifrəni yazın.")
        return

    state = get_chat_state(chat_id)

    if state["awaiting_password"] or not state["authorized"] or not state["bot_enabled"]:
        if source_text == BOT_GROUP_PASSWORD:
            save_chat_state(
                chat_id=chat_id,
                chat_title=chat_title,
                authorized=True,
                bot_enabled=True,
                awaiting_password=False,
            )
            try:
                await msg.delete()
            except Exception:
                pass
            await context.bot.send_message(
                chat_id=chat_id,
                text="🔓 Şifrə doğrudur! Bot aktiv edildi.",
            )
            return

        if state["awaiting_password"] or not state["authorized"]:
            now = time.time()
            if now - LOCK_NOTICE_SENT.get(chat_id, 0) > 30:
                LOCK_NOTICE_SENT[chat_id] = now
                await msg.reply_text("🔒 Şifrə səhvdir və ya daxil edilməyib. Aktiv etmək üçün şifrəni yazın.")
        return

    if msg.from_user:
        full_name = f"{msg.from_user.first_name or ''} {msg.from_user.last_name or ''}".strip()
        display_name = full_name or (f"@{msg.from_user.username}" if msg.from_user.username else "İstifadəçi")
        increment_user_msg_count(chat_id=chat_id, user_id=msg.from_user.id, display_name=display_name)

    if not any(ch.isalpha() for ch in source_text):
        return

    if len(source_text) > MAX_MESSAGE_LENGTH:
        await msg.reply_text(f"⚠️ Mesaj çok uzun (max {MAX_MESSAGE_LENGTH} simvol).")
        return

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


async def post_init(application):
    application.create_task(daily_noon_report_loop(application))


def main():
    if not TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN tapilmadi!")
        return

    init_db()
    logger.info("Viyana AI baslayir... Slot sayi: %d", len(API_SLOTS))
    application = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(ChatMemberHandler(on_bot_added, ChatMemberHandler.MY_CHAT_MEMBER))
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("on", on_command))
    application.add_handler(CommandHandler("off", off_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_messages))
    application.add_error_handler(error_handler)

    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
