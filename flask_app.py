"""
Group translator bot for Telegram.

What it does
  - Translates every Russian message in the group into natural English.
  - Remembers the chat, so you can ask it questions about what was said.
  - Searches the web on command.

Commands
  /help               show the commands
  /search <question>  look something up on the web
  /ask <question>     ask about what was said in this chat
  /summary [number]   summarise the last messages (default 80)
  /tr <text>          translate any text (or reply to a message with /tr)

How it runs
  - On PythonAnywhere: as a web app. Telegram sends each message to /webhook.
  - On your own PC:    py flask_app.py   (it asks Telegram for messages itself)

Secrets live in config.py, next to this file:
  TELEGRAM_TOKEN = "..."
  GROQ_API_KEY = "..."
"""

import hashlib
import html
import os
import re
import sqlite3
import time

import requests
from flask import Flask, request

try:
    import config
except ImportError:
    config = None


def setting(name, default=""):
    value = getattr(config, name, None) if config else None
    return (value or os.environ.get(name) or default).strip()


TELEGRAM_TOKEN = setting("TELEGRAM_TOKEN")
GROQ_API_KEY = setting("GROQ_API_KEY")
TAVILY_API_KEY = setting("TAVILY_API_KEY")  # optional, see the guide

# Tried in this order. Each model has its own free daily allowance,
# so when one runs out the next one takes over.
MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
SEARCH_MODELS = ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]

TG_API = "https://api.telegram.org/bot" + TELEGRAM_TOKEN + "/"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
SECRET = hashlib.sha256(("hook:" + TELEGRAM_TOKEN).encode()).hexdigest()[:40]
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat.db")

KEEP_PER_CHAT = 3000        # messages remembered per chat
CONTEXT_FOR_TRANSLATION = 6  # earlier messages shown to the translator
HISTORY_CHARS = 7000        # how much chat is sent with /ask and /summary

CYRILLIC = re.compile(r"[а-яА-ЯёЁ]")
ONLY_LINK = re.compile(r"^\s*https?://\S+\s*$")
CITATION = re.compile(r"【[^】]*】")

TRANSLATE_PROMPT = (
    "You are the translator in a group chat of friends. Most of them write in Russian; "
    "one friend only speaks English and is slowly learning Russian. "
    "Translate the Russian message into natural, casual English, the way a bilingual friend "
    "would say it. Translate the meaning, tone and attitude, never word for word. "
    "Match slang, swearing, jokes and sarcasm with English of the same strength. "
    "Use the earlier chat lines only to understand context and who is being talked to. "
    "Keep names and emojis as they are. "
    "Output only the translation. "
    "If the message contains a Russian slang word or idiom that a learner could not find in a "
    "dictionary, add one more line starting with 'Note:' that explains it in one short sentence. "
    "Leave the note out when there is nothing worth explaining. "
    "If there is nothing to translate (only emojis, numbers, a link, a single name), "
    "output exactly SKIP."
)

FREE_TRANSLATE_PROMPT = (
    "You are a translator between Russian and English. If the text is Russian, translate it into "
    "natural English. If it is English, translate it into natural Russian. Translate the meaning "
    "and tone, never word for word. Output only the translation."
)

ASK_PROMPT = (
    "You are a helpful member of a group chat. Below is the recent chat log, oldest first, "
    "as 'Name: message'. Answer the question using only what is in the log. "
    "If the log does not contain the answer, say so plainly instead of guessing. "
    "Be short and specific, and name who said what. "
    "Answer in the language the question is written in. Plain text, no markdown."
)

SUMMARY_PROMPT = (
    "Below is a group chat log, oldest first, as 'Name: message'. "
    "Summarise what was discussed in a few short bullet points: topics, decisions, plans, "
    "and anything someone was asked to do. Name who said what when it matters. "
    "Write the summary in English so everyone in the chat can read it. "
    "Plain text, bullets starting with '- ', no markdown."
)

SEARCH_PROMPT = (
    "You answer questions for a group chat by searching the web. "
    "Give a short, direct answer of a few sentences with the key facts and numbers. "
    "Answer in the language the question is written in. Plain text, no markdown, no tables."
)

SEARCH_FROM_RESULTS_PROMPT = (
    "You answer questions for a group chat. Below are web search results. "
    "Answer the question in a few sentences using only these results. "
    "If they do not answer it, say what you found and that it is not enough. "
    "Answer in the language the question is written in. Plain text, no markdown."
)

HELP_TEXT = (
    "I translate every Russian message here into English.\n\n"
    "/search <question> - look something up on the web\n"
    "/ask <question> - ask about what was said in this chat\n"
    "/summary [number] - sum up the last messages (default 80)\n"
    "/tr <text> - translate any text, or reply to a message with /tr\n"
    "/help - this list"
)


# ---------------------------------------------------------------- storage

def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.execute(
        "CREATE TABLE IF NOT EXISTS messages ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, "
        "name TEXT, text TEXT, ts INTEGER)"
    )
    con.execute("CREATE INDEX IF NOT EXISTS by_chat ON messages (chat_id, id)")
    con.execute("CREATE TABLE IF NOT EXISTS seen (update_id INTEGER PRIMARY KEY)")
    return con


def already_seen(update_id):
    """True when Telegram sends the same update twice."""
    if update_id is None:
        return False
    with db() as con:
        try:
            con.execute("INSERT INTO seen (update_id) VALUES (?)", (update_id,))
        except sqlite3.IntegrityError:
            return True
        con.execute("DELETE FROM seen WHERE update_id < ?", (update_id - 5000,))
    return False


def remember(chat_id, name, text):
    with db() as con:
        con.execute(
            "INSERT INTO messages (chat_id, name, text, ts) VALUES (?, ?, ?, ?)",
            (chat_id, name, text[:2000], int(time.time())),
        )
        con.execute(
            "DELETE FROM messages WHERE chat_id = ? AND id <= ("
            "SELECT id FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?)",
            (chat_id, chat_id, KEEP_PER_CHAT),
        )


def recent_lines(chat_id, limit):
    """The last `limit` messages of a chat as 'Name: text', oldest first."""
    with db() as con:
        rows = con.execute(
            "SELECT name, text FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
    return [name + ": " + text for name, text in reversed(rows)]


def history_text(chat_id, limit, max_chars):
    """As much recent chat as fits in max_chars, keeping the newest lines."""
    lines = recent_lines(chat_id, limit)
    kept, size = [], 0
    for line in reversed(lines):
        size += len(line) + 1
        if size > max_chars:
            break
        kept.append(line)
    return "\n".join(reversed(kept))


# ---------------------------------------------------------------- telegram

def tg(method, **params):
    try:
        r = requests.post(TG_API + method, json=params, timeout=30)
        return r.json()
    except Exception as e:
        print("Telegram error in", method, ":", str(e)[:120])
        return {"ok": False, "description": str(e)[:200]}


def send(chat_id, text, reply_to=None):
    text = (text or "").strip()
    if not text:
        return
    for start in range(0, len(text), 4000):
        params = {
            "chat_id": chat_id,
            "text": text[start:start + 4000],
            "disable_web_page_preview": True,
        }
        if reply_to and start == 0:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        tg("sendMessage", **params)


# ---------------------------------------------------------------- the AI model

class GroqError(Exception):
    pass


def groq_call(model, system, user, max_tokens, tools=None):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.3,
        "max_completion_tokens": max_tokens,
    }
    if model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "low"
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "required"
    r = requests.post(
        GROQ_URL,
        headers={"Authorization": "Bearer " + GROQ_API_KEY},
        json=payload,
        timeout=50,
    )
    if r.status_code != 200:
        raise GroqError(str(r.status_code) + " " + r.text[:160].replace("\n", " "))
    content = r.json()["choices"][0]["message"].get("content") or ""
    content = content.strip()
    if not content:
        raise GroqError("empty answer")
    return content


def ask_model(system, user, max_tokens=700, models=MODELS, tools=None):
    """Try each model in turn; return None when every one of them fails."""
    if not GROQ_API_KEY:
        print("GROQ_API_KEY is missing in config.py")
        return None
    for model in models:
        try:
            return groq_call(model, system, user, max_tokens, tools)
        except Exception as e:
            print(model, "failed:", str(e)[:200])
    return None


# ---------------------------------------------------------------- translation

def plain_translate(text, pair="ru|en"):
    """Backup translator (MyMemory). Word for word, used only when the AI is unavailable."""
    try:
        r = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": text[:450], "langpair": pair},
            timeout=20,
        )
        out = r.json()["responseData"]["translatedText"]
        return html.unescape(out).strip() if out else None
    except Exception as e:
        print("Backup translator failed:", str(e)[:120])
        return None


def translate_for_chat(text, context_lines):
    chat = "\n".join(context_lines) or "(no earlier messages)"
    user = "Earlier chat (context only, do not translate):\n" + chat + \
           "\n\nMessage to translate:\n" + text[:3000]
    result = ask_model(TRANSLATE_PROMPT, user, max_tokens=700)
    if result is None:
        result = plain_translate(text)
    if not result or result.strip().upper().rstrip(".") == "SKIP":
        return None
    if result.strip().lower() == text.strip().lower():
        return None
    return result


def translate_any(text):
    result = ask_model(FREE_TRANSLATE_PROMPT, text[:3000], max_tokens=900)
    if result is None:
        pair = "ru|en" if CYRILLIC.search(text) else "en|ru"
        result = plain_translate(text, pair)
    return result


# ---------------------------------------------------------------- web search

def clean_answer(text):
    """Drop the search tool's citation marks and page dumps, keep the answer."""
    text = CITATION.sub("", text or "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def search_builtin(question):
    """The model searches the web itself (Groq browser search)."""
    answer = ask_model(
        SEARCH_PROMPT, question, max_tokens=1500,
        models=SEARCH_MODELS, tools=[{"type": "browser_search"}],
    )
    return clean_answer(answer) if answer else None


def results_tavily(question):
    if not TAVILY_API_KEY:
        return []
    try:
        r = requests.post(
            "https://api.tavily.com/search",
            headers={"Authorization": "Bearer " + TAVILY_API_KEY},
            json={"query": question, "max_results": 5},
            timeout=25,
        )
        items = r.json().get("results", [])
        return [(i.get("title", ""), i.get("content", ""), i.get("url", "")) for i in items]
    except Exception as e:
        print("Tavily failed:", str(e)[:120])
        return []


def results_duckduckgo(question):
    try:
        r = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": question},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=20,
        )
        page = r.text
    except Exception as e:
        print("DuckDuckGo failed:", str(e)[:120])
        return []
    strip = lambda s: html.unescape(re.sub(r"<[^>]+>", "", s)).strip()
    titles = re.findall(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', page, re.S)
    out = []
    for (url, title), snippet in zip(titles, snippets):
        out.append((strip(title), strip(snippet), url))
    return out[:5]


def results_wikipedia(question):
    lang = "ru" if CYRILLIC.search(question) else "en"
    try:
        r = requests.get(
            "https://" + lang + ".wikipedia.org/w/api.php",
            params={
                "action": "query", "format": "json", "generator": "search",
                "gsrsearch": question, "gsrlimit": 3, "prop": "extracts",
                "exintro": 1, "explaintext": 1, "exchars": 700,
            },
            headers={"User-Agent": "group-translator-bot/1.0"},
            timeout=20,
        )
        pages = (r.json().get("query") or {}).get("pages") or {}
    except Exception as e:
        print("Wikipedia failed:", str(e)[:120])
        return []
    out = []
    for page in sorted(pages.values(), key=lambda p: p.get("index", 0)):
        url = "https://" + lang + ".wikipedia.org/?curid=" + str(page.get("pageid", ""))
        out.append((page.get("title", ""), page.get("extract", ""), url))
    return out


def web_search(question):
    """Answer a question from the web. Tries several free routes in turn."""
    answer = search_builtin(question)
    if answer:
        return answer
    for finder in (results_tavily, results_duckduckgo, results_wikipedia):
        results = [r for r in finder(question) if r[1]]
        if not results:
            continue
        block = "\n\n".join(t + "\n" + s[:600] for t, s, _ in results)
        answer = ask_model(
            SEARCH_FROM_RESULTS_PROMPT,
            "Question: " + question + "\n\nSearch results:\n" + block,
            max_tokens=900,
        )
        if answer:
            return answer + "\n\nSource: " + results[0][2]
        # the model is unavailable: show the raw results instead
        return "\n\n".join(t + "\n" + s[:300] + "\n" + u for t, s, u in results[:3])
    return None


# ---------------------------------------------------------------- commands

def split_command(text):
    """'/search@my_bot cats' -> ('search', 'cats')"""
    first, _, rest = text.strip().partition(" ")
    name = first[1:].split("@")[0].lower()
    return name, rest.strip()


def chat_question(chat_id, question):
    for size in (HISTORY_CHARS, HISTORY_CHARS // 2, HISTORY_CHARS // 4):
        log = history_text(chat_id, 400, size)
        if not log:
            return "I have not seen any messages in this chat yet."
        answer = ask_model(ASK_PROMPT, "Chat log:\n" + log + "\n\nQuestion: " + question, 900)
        if answer:
            return answer
    return "The AI is busy right now (free limit reached). Try again in a minute."


def chat_summary(chat_id, count):
    for size in (HISTORY_CHARS, HISTORY_CHARS // 2, HISTORY_CHARS // 4):
        log = history_text(chat_id, count, size)
        if not log:
            return "I have not seen any messages in this chat yet."
        answer = ask_model(SUMMARY_PROMPT, "Chat log:\n" + log, 900)
        if answer:
            return answer
    return "The AI is busy right now (free limit reached). Try again in a minute."


def handle_command(message, name, args):
    chat_id = message["chat"]["id"]
    msg_id = message["message_id"]

    if name in ("start", "help"):
        send(chat_id, HELP_TEXT, msg_id)

    elif name in ("search", "s", "google", "g"):
        if not args:
            send(chat_id, "Write the question after the command: /search weather in Limassol", msg_id)
            return
        tg("sendChatAction", chat_id=chat_id, action="typing")
        answer = web_search(args)
        send(chat_id, answer or "The search did not work this time. Try again in a minute.", msg_id)

    elif name in ("ask", "a"):
        if not args:
            send(chat_id, "Write the question after the command: /ask what did we plan for Friday?", msg_id)
            return
        tg("sendChatAction", chat_id=chat_id, action="typing")
        send(chat_id, chat_question(chat_id, args), msg_id)

    elif name in ("summary", "sum"):
        count = 80
        if args.isdigit():
            count = max(10, min(int(args), 400))
        tg("sendChatAction", chat_id=chat_id, action="typing")
        send(chat_id, chat_summary(chat_id, count), msg_id)

    elif name in ("tr", "translate"):
        source = args
        replied = message.get("reply_to_message") or {}
        if not source:
            source = replied.get("text") or replied.get("caption") or ""
        if not source:
            send(chat_id, "Write the text after the command, or reply to a message with /tr", msg_id)
            return
        send(chat_id, translate_any(source) or "The translation did not work. Try again in a minute.", msg_id)


# ---------------------------------------------------------------- messages

def sender_name(message):
    user = message.get("from") or {}
    return user.get("first_name") or user.get("username") or "Someone"


def handle_update(update):
    message = update.get("message")
    if not message:
        return
    text = message.get("text") or message.get("caption")
    if not text:
        return
    if (message.get("from") or {}).get("is_bot"):
        return
    text = text.strip()
    chat_id = message["chat"]["id"]

    if text.startswith("/"):
        name, args = split_command(text)
        handle_command(message, name, args)
        return

    context_lines = recent_lines(chat_id, CONTEXT_FOR_TRANSLATION)
    remember(chat_id, sender_name(message), text)

    # Only Russian gets translated. English messages are remembered, not answered.
    if not CYRILLIC.search(text) or ONLY_LINK.match(text):
        return
    translation = translate_for_chat(text, context_lines)
    if translation:
        send(chat_id, translation, message["message_id"])


# ---------------------------------------------------------------- web app

app = Flask(__name__)


@app.route("/")
def home():
    return "The bot is alive. Open /setup once to connect it to Telegram."


@app.route("/webhook", methods=["POST"])
def webhook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
        return "forbidden", 403
    update = request.get_json(silent=True) or {}
    try:
        if not already_seen(update.get("update_id")):
            handle_update(update)
    except Exception as e:
        print("Error while handling a message:", repr(e)[:300])
    return "ok"


@app.route("/setup")
def setup():
    """Open this page once in a browser. It connects the bot and checks every part."""
    lines = []

    def check(ok, good, bad):
        lines.append(("OK   " + good) if ok else ("FAIL " + bad))

    check(bool(TELEGRAM_TOKEN), "config.py has TELEGRAM_TOKEN",
          "TELEGRAM_TOKEN is missing in config.py")
    check(bool(GROQ_API_KEY), "config.py has GROQ_API_KEY",
          "GROQ_API_KEY is missing in config.py")

    me = tg("getMe") if TELEGRAM_TOKEN else {}
    bot = me.get("result") or {}
    check(bool(me.get("ok")), "Telegram accepts the token, bot is @" + str(bot.get("username")),
          "Telegram rejects the token: " + str(me.get("description")))
    if me.get("ok"):
        check(bool(bot.get("can_read_all_group_messages")),
              "Group Privacy is off, the bot can read the whole group",
              "Group Privacy is still ON. BotFather: /mybots - your bot - Bot Settings - "
              "Group Privacy - Turn off. Then remove the bot from the group and add it again.")

    if GROQ_API_KEY:
        try:
            r = requests.get("https://api.groq.com/openai/v1/models",
                             headers={"Authorization": "Bearer " + GROQ_API_KEY}, timeout=20)
            check(r.status_code == 200, "Groq accepts the key",
                  "Groq rejects the key (code " + str(r.status_code) + ")")
        except Exception as e:
            check(False, "", "Cannot reach Groq: " + str(e)[:100])

    if me.get("ok"):
        url = "https://" + request.host + "/webhook"
        done = tg("setWebhook", url=url, secret_token=SECRET,
                  allowed_updates=["message"], drop_pending_updates=True)
        check(bool(done.get("ok")), "Telegram now sends messages to " + url,
              "Could not connect to Telegram: " + str(done.get("description")))

    all_ok = all(line.startswith("OK") for line in lines)
    lines.append("")
    lines.append("Everything works. Write something in Russian in the group."
                 if all_ok else "Fix the FAIL lines, press Reload on the Web tab, open this page again.")
    return "<pre>" + html.escape("\n".join(lines)) + "</pre>"


# ---------------------------------------------------------------- run on your own PC

def run_on_this_computer():
    if not TELEGRAM_TOKEN:
        print("Put TELEGRAM_TOKEN into config.py first.")
        return
    tg("deleteWebhook", drop_pending_updates=True)
    print("Bot is running on this computer. Press Ctrl+C to stop.")
    print("The hosted copy is paused until you open its /setup page again.")
    offset = None
    while True:
        try:
            r = requests.get(
                TG_API + "getUpdates",
                params={"timeout": 50, "offset": offset, "allowed_updates": '["message"]'},
                timeout=60,
            )
            for update in r.json().get("result", []):
                offset = update["update_id"] + 1
                try:
                    handle_update(update)
                except Exception as e:
                    print("Error while handling a message:", repr(e)[:300])
        except KeyboardInterrupt:
            print("Stopped.")
            return
        except Exception as e:
            print("Connection problem, retrying:", str(e)[:120])
            time.sleep(5)


if __name__ == "__main__":
    run_on_this_computer()
