"""WhatsApp channel of the Paradnaya bot (optional, KOFE_WHATSAPP=on).

The channel reuses the Telegram Adapter itself: consent visibility, receipts,
unknown deliveries, the operator's pause, the journal and dialogue_audit are
the same code, not a copy.  Only three things differ and live here:

* BridgeTransport answers the adapter's Telegram-shaped calls through the local
  WhatsApp bridge (127.0.0.1) and maps WhatsApp string IDs to integers;
* an inbound bridge message is stored first and only then becomes an update;
* WhatsAppOperator rewrites button/command wording, because there are no
  buttons: what a button did is named as an ordinary text.  The closed consent
  lexicon, prices and the reply checker are untouched.

Inbound only: the bridge and this module never start a chat.  A send whose
outcome is unknown is never repeated and never counts as shown.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import socketserver
import threading
import time
import urllib.error
import urllib.request
import uuid

from . import paradnaya_reply_check as reply_check
from .factory import catalog_kind, operator_state_filename
from .panel_db import connect, transaction, utc_now
from .paradnaya import Operator
from .provider import Provider
from .telegram import Adapter, TelegramError, _NoRedirect, diagnostic

INBOUND_PORT = 18932
BRIDGE_PORT = 18933
SECRET_HEADER = "X-Kofe-Bridge-Secret"
STATE_FILENAME = "whatsapp.sqlite3"
MAX_INBOUND_BYTES = 512 * 1024
MAX_BRIDGE_BYTES = 1_000_000
# The bridge itself waits: its rate limit, 1-3 s of "human pace", the upload and the receipt.
SEND_TIMEOUT = 90
TYPING_TIMEOUT = 3
CONTROL_TIMEOUT = 4
# Telegram drops updates after 24 h; Operator trusts message times no older than
# that, so an older WhatsApp text must not reach the consent rules at all.
MAX_MESSAGE_AGE = 24 * 3600
# 12: a message older than this (a lost session, a stopped bot) is kept for the barista and for the bot's
# memory, but the bot does not answer it: a burst of late answers confuses guests and may get the number
# blocked.
STALE_AGE = 15 * 60
# The bridge allows 12 messages a minute in one chat.
MAX_PHOTOS = 4
PHONE_NO_TEXT = "Ответ с телефона, текст недоступен"
HANDLE_ATTEMPTS = 3
# The bridge proves that nothing was sent (a short loss of the session): the same
# clientId may go again. Any doubtful outcome is never repeated.
RETRY_REASONS = frozenset({"not_connected", "upload_failed"})
RETRY_DELAYS = (3, 6)
# The shared journal keeps a chat as a 64-bit integer. A phone is that number. An
# internal WhatsApp "lid" has up to 20 digits and does not fit, so such a guest gets
# the next number from here (wa_contacts holds the pair); no phone is that long.
HIDDEN_BASE = 9_000_000_000_000_000_000
STOP_SECONDS = 75
# Marks "our own message" in reply_to; never a real WhatsApp number.
SELF_ID = 1
STATUSES = frozenset({"connected", "connecting", "disconnected", "blocked"})


def _phone(value):
    """International number as digits, or None."""
    if not isinstance(value, str):
        return None
    value = value.strip().lstrip("+")
    return value if re.fullmatch(r"[1-9][0-9]{6,14}", value) else None


def _chat_key(key, phone):
    """The bridge's permanent chatKey (phone digits or lid<digits>), else the phone; or None.

    customer_id is 'whatsapp:' + this key."""
    if key is None:
        return phone
    return key if isinstance(key, str) and re.fullmatch(r"[1-9][0-9]{6,14}|lid[0-9]{5,20}", key) else None


def _seconds(value):
    """WhatsApp time as whole epoch seconds (milliseconds are accepted)."""
    if type(value) is not int or value <= 0:
        return None
    return value // 1000 if value > 100_000_000_000 else value


def _now():
    return int(datetime.now(timezone.utc).timestamp())


# ------------------------------------------------------------------ wording

WORDS = {"/menu": "меню", "/cart": "корзина", "/orders": "мои заказы", "/bookings": "мои заявки",
         "/book_table": "нужен столик", "/checkout": "сводка заказа", "/start": "здравствуйте",
         "/help": "меню", "/clear": "очистить корзину", "/reset": "очистить корзину"}
# A whole message equal to one of these is the view/navigation command that the
# Telegram button or «/команда» runs.  Nothing here confirms, sends or cancels.
ALIASES = {"меню": "/menu", "корзина": "/cart", "мои заказы": "/orders", "мои заявки": "/bookings",
           "сводка заказа": "/checkout", "очистить корзину": "/clear",
           "скрыть ии вкл": "/hide_ai on", "скрыть ии выкл": "/hide_ai off"}

ORDER_BACK = ("Заказ ещё не отправлен. Чтобы отправить его в этом составе, напишите «оформите заказ» — "
              "покажу сводку и спрошу подтверждение.")
TABLE_BACK = ("Заявка ещё не отправлена. Чтобы отправить её именно такой, напишите «отправьте заявку» — "
              "покажу её и спрошу подтверждение.")
CANCEL_BACK = "Заказ не отменён. Если всё же отменяете — напишите «отмените заказ»."
CANCEL_TABLE_BACK = "Заявка не отменена. Если всё же отменяете — напишите «отмените заявку»."
ANSWER_OFFER = " Ответьте сначала на предложение выше: «да» или «нет» — и сразу вернусь к этому."
TWO_STEPS = "Ответьте «да, заказ», «да, столик» или «оба»."

# Exact phrases of code (source -> WhatsApp).  tests/test_whatsapp.py walks every
# string of core/paradnaya*.py and fails when a new button/command phrase is missed.
PHRASES = (
    ("Подтвердите заказ: «да» или кнопкой.", "Чтобы отправить заказ, ответьте «да»."),
    ("Подтвердите отмену заказа: «да» или кнопкой.", "Чтобы отменить заказ, ответьте «да»."),
    ("Подтвердите заявку на столик: «да» или кнопкой.", "Чтобы отправить заявку на столик, ответьте «да»."),
    ("Подтвердите отмену заявки: «да» или кнопкой.", "Чтобы отменить заявку, ответьте «да»."),
    ("Изменить рецепт по показанному варианту? Подтвердите «да» или кнопкой.",
     "Изменить рецепт по показанному варианту? Ответьте «да» или «нет»."),
    ("Заказ ещё не отправлен. Отправить его в этом составе можно кнопкой ниже.", ORDER_BACK),
    ("Заявка ещё не отправлена. Отправить её именно такой можно кнопкой ниже.", TABLE_BACK),
    ("Заказ не отменён. Если всё же отменяете — нажмите кнопку ниже.", CANCEL_BACK),
    ("Заявка не отменена. Если всё же отменяете — нажмите кнопку ниже.", CANCEL_TABLE_BACK),
    ("Заказ ещё не отправлен. Проверить и отправить его без этого предложения можно кнопкой ниже.",
     "Заказ ещё не отправлен." + ANSWER_OFFER),
    ("Это изменение пока не внесено, ничего не отправлено. Отправить прежний вариант можно кнопкой ниже.",
     "Это изменение пока не внесено, ничего не отправлено. Напишите «да» — покажу сводку ещё раз."),
    ("Напитки пока в корзине — отправить их можно кнопкой «Оформить заказ».",
     "Напитки пока в корзине — чтобы отправить их, потом напишите «оформите заказ»."),
    (" тоже ждёт подтверждения — у каждого своя кнопка.", " тоже ждёт подтверждения. " + TWO_STEPS),
    ("подтвердите, пожалуйста, ещё раз — кнопкой или словом «да».", "подтвердите, пожалуйста, ещё раз словом «да»."),
    ("Чтобы подтвердить, напишите «Да» сами или нажмите кнопку.", "Чтобы подтвердить, напишите «Да» сами."),
    ("Можно выбрать напиток кнопками или повторить вопрос.", "Можно повторить вопрос или написать «меню»."),
    ("откройте корзину и нажмите «Оформить заказ».", "напишите «оформите заказ»."),
    ("Проверьте корзину и нажмите «Оформить заказ» заново:", "Проверьте корзину и напишите «оформите заказ» ещё раз:"),
    ("отдельным сообщением или кнопкой меню.", "отдельным сообщением."),
    ("отдельной репликой или добавьте их кнопками меню.", "отдельным сообщением."),
    ("Кнопка больше не поддерживается. Откройте меню заново.", "Это действие больше не поддерживается. Напишите «меню»."),
    ("Неизвестная кнопка", "Неизвестное действие"),
    ("Эта кнопка устарела.", "Это подтверждение устарело."),
    ("Меню — /menu, корзина — /cart, столик — /book_table.", "Можно написать «меню», «корзина» или «нужен столик»."),
    ("Меню — /menu, корзина — /cart.", "Можно написать «меню» или «корзина»."),
    ("Меню — /menu.", "Чтобы увидеть меню, напишите «меню»."),
    ("Можно продолжить с напитками: /menu.", "Можно продолжить с напитками: напишите «меню»."),
    ("Статус можно проверить в /orders.", "Статус покажу, если напишете «мои заказы»."),
    ("Ваши заявки — /bookings.", "Список заявок — напишите «мои заявки»."),
    ("Проверьте корзину: /cart.", "Проверьте корзину: напишите «корзина»."),
    ("Проверьте корзину — /cart или заказы — /orders.", "Чтобы проверить, напишите «корзина» или «мои заказы»."),
    ("корзина — /cart.", "корзину покажу по слову «корзина»."),
    ("Зарегистрированные заказы — /orders; текущая корзина — /cart.",
     "Зарегистрированные заказы покажу по словам «мои заказы», текущую корзину — «корзина»."),
    ("Проверьте /orders.", "Статус покажу, если напишете «мои заказы»."),
    ("Начните заново: /book_table.", "Напишите ещё раз, на сколько гостей и к какому времени нужен столик."),
    ("Выберите режим через /hide_ai.", "Напишите «скрыть ИИ вкл» или «скрыть ИИ выкл»."),
    ("Доступ сотрудника не настроен для вашего ID. Команда /id покажет его для владельца.",
     "Команды сотрудника в WhatsApp не работают."),
    ("Доступ сотрудника не настроен для вашего ID.", "Команды сотрудника в WhatsApp не работают."),
    ("Числовой ID доступен в Telegram: отправьте /id боту.", "Эта команда в WhatsApp не используется."),
)
_COMMAND = re.compile(r"(?<![\w/.:«])/([a-z_]{2,})\b(?!/)")
# Whatever is left, for example in a sentence of the model; it can only lose the
# word "button", never gain a promise.
_GENERIC = (
    (re.compile(r"«да»\s+или\s+кнопк\w+(?:\s+ниже)?", re.I), "словом «да»"),
    (re.compile(r"кнопк\w+(?:\s+ниже)?\s+или\s+словом\s+«да»", re.I), "словом «да»"),
    (re.compile(r"\s+или\s+(?:нажмите|жмите|нажать)\s+(?:на\s+)?кнопк\w+(?:\s+[«\"][^»\"\n]{1,60}[»\"])?(?:\s+ниже)?", re.I), ""),
    (re.compile(r"(нажмите|жмите)\s+(?:на\s+)?(?:кнопк\w+\s+)?(?=[«\"])", re.I),
     lambda m: "Напишите " if m[1][0].isupper() else "напишите "),
    (re.compile(r"(нажмите|жмите)\s+(?:на\s+)?(?:\w+\s+)?кнопк\w+(?:\s+ниже)?", re.I),
     lambda m: "Напишите сообщением" if m[1][0].isupper() else "напишите сообщением"),
    (re.compile(r"кнопк(?:ой|ами)(?:\s+ниже)?", re.I), "сообщением"),
    (re.compile(r"\bв\s+Telegram\b", re.I), "в WhatsApp"),
    (re.compile(r"\bTelegram\b", re.I), "WhatsApp"),
)
_BOOKING_ROW = re.compile(
    r"(№\d+: [^,\n]{1,20}), (\d{4}-\d\d-\d\dT[0-9:.+Z-]+), (pending|accepted|issued|cancelled)")
_BOOKING_STATUS = {"pending": "ожидает подтверждения кофейней", "accepted": "подтверждена кофейней",
                   "issued": "завершена", "cancelled": "отменена"}


def _booking_row(match):
    from zoneinfo import ZoneInfo
    try:
        when = datetime.fromisoformat(match[2].replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Moscow"))
    except ValueError:
        return match[0]
    return f"{match[1]}, {when.strftime('%d.%m в %H:%M')}, {_BOOKING_STATUS[match[3]]}"


def neutral(text, *, offer=False):
    """The same words without buttons, slash commands and Telegram. Idempotent.

    offer: an add/recipe offer is the open question; the step that waits beside
    it has no button to reach it, it comes back right after «да»/«нет»."""
    if offer:
        for phrase in ("Отправить его в этом составе можно кнопкой ниже.", "Отправить её именно такой можно кнопкой ниже.",
                       "Если всё же отменяете — нажмите кнопку ниже."):
            text = text.replace(" " + phrase, ANSWER_OFFER)
    for source, target in PHRASES:
        text = text.replace(source, target)
    text = _BOOKING_ROW.sub(_booking_row, text)
    text = _COMMAND.sub(lambda m: "«" + WORDS["/" + m[1]] + "»" if "/" + m[1] in WORDS else m[0], text)
    for pattern, target in _GENERIC:
        text = pattern.sub(target, text)
    return text


def hint(text, markup):
    """One line that names the words a button stood for, when the text has none."""
    datas = [str(button.get("callback_data", "")) for row in (markup or {}).get("inline_keyboard", []) for button in row]
    has = lambda *prefixes: any(data.startswith(prefixes) for data in datas)
    low = text.casefold()
    order, table, side = has("p:confirm:"), has("p:bookconfirm:"), has("p:bookside:")
    told = re.search(r"«(?:да|оформите заказ|отправьте заявку|отмените заказ|отмените заявку)»", low) is not None
    if has("p:offer:", "p:recipe:"):
        return "" if re.search(r"«да»\s+или\s+«нет»", low) else "Ответьте «да» или «нет»."
    if order and (side or table):
        return "" if "«оба»" in low else TWO_STEPS
    if table and has("p:checkout"):
        return "Ответьте «да, заявку» — передам заявку, или напишите «сводка заказа» — покажу заказ напитков."
    if order or table or side or has("p:cancel:", "p:bookcancel:"):
        if told:
            return ""
        return ("Ответьте «да» — отправлю заказ в кофейню, или «нет»." if order else
                "Ответьте «да» — передам заявку в кофейню, или «нет»." if table or side else
                "Ответьте «да» — отменю, или «нет».")
    if has("p:checkout"):
        return "" if "«оформите" in low or "«оформить" in low else "Чтобы проверить и отправить заказ, напишите «оформите заказ»."
    if has("p:identity:"):
        return "Напишите «скрыть ИИ вкл» или «скрыть ИИ выкл»."
    if has("p:booking:", "p:order:"):
        # A finished order or request has no status to wait for; a list shows it already.
        if text.startswith("Ваши за") or re.search(r"Статус: (?:Отмен|Выдан|Завершен)", text):
            return ""
        words = [word for prefix, word in (("p:order:", "«мои заказы»"), ("p:booking:", "«мои заявки»")) if has(prefix)]
        return "" if any(word in low for word in words) else "Узнать статус — напишите " + " или ".join(words) + "."
    if has("p:catalog:"):
        return "" if "«меню»" in low else "Чтобы увидеть меню, напишите «меню»."
    return ""


class WhatsAppOperator(Operator):
    """The same operator; its finished reply is reworded for a channel without buttons."""

    _left_out = ()

    def handle(self, customer, text):
        key = " ".join(text.casefold().split()).strip(" .!") if isinstance(text, str) else None
        self._left_out = ()
        result = super().handle(customer, ALIASES.get(key, text))
        if self._left_out:
            # These photos were planned but will not go: the next «что ещё есть?» shows them.
            state = self.store.get_session(customer)
            for key in ("shown_photo_codes", "presented_codes"):
                if isinstance(state.get(key), list):
                    state[key] = [code for code in state[key] if code not in self._left_out]
            self.store.save_session(customer, state, expected_version=state["version"])
        return result

    def _limit_photos(self, result):
        """At most MAX_PHOTOS; the others are named in the caption's «есть ещё»."""
        photos = result.get("photo_ids") or []
        if len(photos) <= MAX_PHOTOS:
            return
        result["photo_ids"], self._left_out = photos[:MAX_PHOTOS], tuple(photos[MAX_PHOTOS:])
        names = [self.catalog.items[code]["name"] for code in self._left_out if code in self.catalog.items]
        result["album_more"] = names + [name for name in result.get("album_more") or [] if name not in names]
        # The adapter adds the «есть ещё» line again from album_more.
        result["album_caption"] = "\n".join(
            line for line in (result.get("album_caption") or "").split("\n")
            if not line.startswith(("есть ещё", *(name + " — " for name in names))))

    def _memory_project(self, result):
        self._limit_photos(result)
        # The single exit of every reply: the code has already bound the pending
        # step to its button, the memory labels are already made from code
        # blocks, and nothing has been stored or sent yet.
        view = super()._memory_project(result)
        if not isinstance(view, dict):
            return view
        offer = str((self._trace or {}).get("step")) == "parked"
        markup = result.pop("reply_markup", None)
        text = neutral(result["text"], offer=offer)
        tail = hint(text, markup)
        tail = "\n" + tail if tail else ""
        result["text"] = view["text"] = text + tail
        for key in ("content", "without_photos"):
            if isinstance(view.get(key), str):
                view[key] = neutral(view[key], offer=offer) + tail
        return view


class _OwnModel:
    """Delegates to a shared model object, but keeps per-thread patches
    (the typing indicator wraps ``complete``) off the Telegram thread."""

    def __init__(self, model):
        self._model = model

    def complete(self, *args, **kwargs):
        return self._model.complete(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._model, name)


def _own_llm(llm):
    if isinstance(llm, Provider):
        return Provider.from_env()
    return _OwnModel(llm) if callable(getattr(llm, "complete", None)) else False


# ------------------------------------------------------------------ storage


class Store:
    """Inbox, contacts and message numbers in whatsapp.sqlite3 (beside Journal's
    tables).  One instance per thread."""

    def __init__(self, path):
        self.db = connect(path)
        with transaction(self.db):
            for statement in (
                    "CREATE TABLE IF NOT EXISTS wa_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS wa_contacts (chat_id INTEGER PRIMARY KEY, "
                    "chat_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS wa_inbound (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, "
                    "wa_id TEXT NOT NULL, sent_at INTEGER NOT NULL, received_at INTEGER NOT NULL, payload TEXT, "
                    "update_id INTEGER UNIQUE, attempts INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0, "
                    "UNIQUE(chat_id, wa_id))",
                    "CREATE INDEX IF NOT EXISTS wa_inbound_waiting ON wa_inbound(done, sent_at, id)",
                    "CREATE TABLE IF NOT EXISTS wa_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, "
                    "wa_id TEXT NOT NULL, from_me INTEGER NOT NULL, UNIQUE(chat_id, wa_id))"):
                self.db.execute(statement)
            # Part of every clientId: a recreated file must never meet the
            # bridge's memory of another file's sends.
            self.db.execute("INSERT OR IGNORE INTO wa_meta VALUES ('instance', ?)", (uuid.uuid4().hex[:12],))
        self.instance = self.db.execute("SELECT value FROM wa_meta WHERE key='instance'").fetchone()[0]

    def close(self):
        self.db.close()

    def receive(self, item):
        """Durably store one inbound message. -> False for a repeated WhatsApp ID."""
        now = _now()
        with transaction(self.db):
            chat_id = self._chat_id(item["chat_key"])
            cur = self.db.execute(
                "INSERT OR IGNORE INTO wa_inbound(chat_id,wa_id,sent_at,received_at,payload) VALUES(?,?,?,?,?)",
                (chat_id, item["id"], min(item["timestamp"], now), now, json.dumps(item, ensure_ascii=False)))
            if cur.rowcount == 1:
                self.db.execute("INSERT OR IGNORE INTO wa_contacts VALUES(?,?,?)", (chat_id, item["chat_key"], utc_now()))
            return cur.rowcount == 1

    def _chat_id(self, key):
        """Journal number of a chat, inside the caller's transaction."""
        if not key.startswith("lid"):
            return int(key)
        row = self.db.execute("SELECT chat_id FROM wa_contacts WHERE chat_key=?", (key,)).fetchone()
        return row[0] if row else self.db.execute(
            "SELECT 1 + COALESCE(MAX(chat_id), ?) FROM wa_contacts WHERE chat_id>?", (HIDDEN_BASE, HIDDEN_BASE)).fetchone()[0]

    def next(self):
        """The earliest waiting message by WhatsApp time, with its update number.

        Update numbers follow the order of handling, not of arrival: the consent
        rule looks for the summary in updates with a smaller number."""
        with transaction(self.db):
            row = self.db.execute("SELECT * FROM wa_inbound WHERE done=0 ORDER BY sent_at, id LIMIT 1").fetchone()
            if row is None:
                return None
            row = dict(row)
            if row["update_id"] is None:
                row["update_id"] = self.db.execute(
                    "SELECT 1 + MAX(COALESCE((SELECT MAX(update_id) FROM wa_inbound), 0), "
                    "COALESCE((SELECT MAX(update_id) FROM updates), 0))").fetchone()[0]
            row["attempts"] += 1
            self.db.execute("UPDATE wa_inbound SET update_id=?, attempts=? WHERE id=?",
                            (row["update_id"], row["attempts"], row["id"]))
        return row

    def done(self, row_id):
        # The text stays only in dialogue_audit (30 days); the ID stays for dedup.
        self.db.execute("UPDATE wa_inbound SET done=1, payload=NULL WHERE id=?", (row_id,))

    def waiting(self):
        return self.db.execute("SELECT COUNT(*) FROM wa_inbound WHERE done=0").fetchone()[0]

    def contact(self, key):
        """Row of a guest who has written, or None."""
        return self.db.execute("SELECT * FROM wa_contacts WHERE chat_key=?", (key,)).fetchone()

    def key(self, chat_id):
        return self.db.execute("SELECT chat_key FROM wa_contacts WHERE chat_id=?", (chat_id,)).fetchone()[0]

    def number(self, chat_id, wa_id, from_me):
        """A stable positive integer for a WhatsApp message ID."""
        self.db.execute("INSERT OR IGNORE INTO wa_messages(chat_id,wa_id,from_me) VALUES(?,?,?)",
                        (chat_id, wa_id, int(from_me)))
        return self.db.execute("SELECT id FROM wa_messages WHERE chat_id=? AND wa_id=?", (chat_id, wa_id)).fetchone()[0]

    def known(self, chat_id, wa_id):
        return self.db.execute("SELECT id, from_me FROM wa_messages WHERE chat_id=? AND wa_id=?",
                               (chat_id, wa_id)).fetchone()


def parse_inbound(value):
    """Validate one bridge message. ValueError = it will never be acceptable.

    event (POST /event): 'own_message' = somebody of the cafe wrote to this guest
    from the phone itself; 'stale_inbound' = a guest message that waited too
    long for an answer (STALE_AGE)."""
    if not isinstance(value, dict):
        raise ValueError("object")
    phone, jid, wa_id, stamp = _phone(value.get("phone")), value.get("jid"), value.get("id"), _seconds(value.get("timestamp"))
    text, name, quoted, caption = (value.get(key) for key in ("text", "name", "quotedId", "caption"))
    key = _chat_key(value.get("chatKey"), phone)
    if key is None or stamp is None or not isinstance(wa_id, str) or not 1 <= len(wa_id) <= 200:
        raise ValueError("identity")
    if not isinstance(jid, str) or not re.fullmatch(r"[0-9:.]{5,40}@(?:s\.whatsapp\.net|c\.us|lid)", jid):
        raise ValueError("private chats only")  # groups, statuses, channels, broadcasts
    if value.get("type") not in {"text", "other"} or not all(
            part is None or isinstance(part, str) for part in (text, caption)):
        raise ValueError("content")
    if not (quoted is None or (isinstance(quoted, str) and 1 <= len(quoted) <= 200)):
        raise ValueError("quote")
    if (type(value.get("forwarded", False)) is not bool or value.get("quotedFromMe") not in {None, True, False}
            or value.get("event") not in {None, "own_message", "stale_inbound"}):
        raise ValueError("flags")
    ((text or "") + (caption or "")).encode("utf-8")
    return {"chat_key": key, "phone": phone, "id": wa_id, "timestamp": stamp,
            "own": value.get("event") == "own_message", "stale": value.get("event") == "stale_inbound",
            "name": " ".join(name.split())[:80] or None if isinstance(name, str) else None,
            "text": text[:20000] if value["type"] == "text" and isinstance(text, str) else None,
            # Only for a reply of the cafe: a guest's «да» under a picture is not an answer.
            "caption": (caption or "").strip()[:20000] or None if value.get("event") == "own_message" else None,
            "quoted": quoted, "quoted_from_me": value.get("quotedFromMe"), "forwarded": value.get("forwarded", False)}


def to_update(store, row, item):
    """The Telegram-shaped update the shared adapter understands."""
    chat_id = row["chat_id"]
    sender = {"id": chat_id, "is_bot": False}
    for key, field in (("first_name", "name"), ("phone", "phone")):
        if item[field]:
            sender[key] = item[field]
    message = {"message_id": store.number(chat_id, item["id"], False), "date": row["sent_at"],
               "chat": {"id": chat_id, "type": "private"}, "from": sender}
    if item["text"] is not None:
        message["text"] = item["text"]
    if item["forwarded"]:
        message["forward_origin"] = {"type": "whatsapp"}
    if item["quoted"] is not None:
        known = store.known(chat_id, item["quoted"])
        ours = bool(known["from_me"]) if known else item["quoted_from_me"] is True
        if known or ours:
            # Our message this bot does not know (typed on the phone, unknown
            # delivery) gets a number too: it is not the live step's message.
            number = known["id"] if known else store.number(chat_id, item["quoted"], True)
            message["reply_to_message"] = {"message_id": number,
                                           "from": {"id": SELF_ID if ours else chat_id, "is_bot": ours}}
        else:
            # A quote of something never seen in this chat (a group, a status).
            message["external_reply"] = {"type": "whatsapp"}
    return {"update_id": row["update_id"], "message": message}


# ------------------------------------------------------------------ bridge


class Bridge:
    """Local HTTP client of the WhatsApp bridge."""

    def __init__(self, url, secret):
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", url):
            raise ValueError("The WhatsApp bridge must be local")
        self._url, self._secret = url, secret
        self.pause = time.sleep
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def call(self, path, body=None, *, timeout=CONTROL_TIMEOUT):
        """-> (HTTP status, dict or None). ConnectionRefusedError: surely not sent."""
        request = urllib.request.Request(
            self._url + path, data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={SECRET_HEADER: self._secret, "Content-Type": "application/json"},
            method="GET" if body is None else "POST")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                status, raw = response.status, response.read(MAX_BRIDGE_BYTES)
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read(MAX_BRIDGE_BYTES)
        except urllib.error.URLError as error:
            if isinstance(error.reason, ConnectionRefusedError):
                raise ConnectionRefusedError() from None
            raise
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
        return status, value if isinstance(value, dict) else None

    def send(self, path, body, timeout):
        """-> {'status': 'sent'|'failed'|'unknown', 'id': str|None, 'date': int|None}."""
        for delay in RETRY_DELAYS:
            result, again = self._send(path, body, timeout)
            if not again:
                return result
            self.pause(delay)
        return self._send(path, body, timeout)[0]

    def _send(self, path, body, timeout):
        failed, unknown = ({"status": name, "id": None, "date": None} for name in ("failed", "unknown"))
        try:
            status, value = self.call(path, body, timeout=timeout)
        except ConnectionRefusedError:
            return failed, False
        except Exception:
            return unknown, False
        outcome = value.get("status") if value else None
        if outcome == "sent":
            wa_id = value.get("messageId")
            if not isinstance(wa_id, str) or not 1 <= len(wa_id) <= 200:
                return unknown, False
            return {"status": "sent", "id": wa_id, "date": _seconds(value.get("timestamp"))}, False
        if outcome == "failed" or (outcome is None and 400 <= status < 500 and status != 408):
            return failed, bool(value and value.get("retryable") is True and value.get("reason") in RETRY_REASONS)
        return unknown, False


def photo_captions(caption, names):
    """Split «Название — цена ₽» lines between the photos; extra lines go last.
    Anything that does not match exactly stays whole under the first photo."""
    lines = [line for line in (caption or "").split("\n") if line.strip()]
    rows = [next((line for line in lines if name and line.startswith(name + " — ")), None) for name in names]
    if not lines or None in rows or len(set(rows)) != len(rows):
        return [caption] + [None] * (len(names) - 1)
    rest = [line for line in lines if line not in rows]
    rows[-1] = "\n".join([rows[-1], *rest])
    return rows


class BridgeTransport:
    """Telegram-shaped calls of the shared adapter -> the WhatsApp bridge."""

    METHODS = frozenset({"sendMessage", "sendPhoto", "sendMediaGroup", "sendChatAction"})

    def __init__(self, bridge, store):
        self.bridge, self.store = bridge, store
        self.names = {}
        self.begin(0, None, None)

    def begin(self, update_id, chat_id, chat_key):
        """Bind one turn. The typing thread reads only these values, never SQLite."""
        self.turn, self.chat_id, self.chat_key = update_id, chat_id, chat_key
        self._texts, self._photos = 0, {}

    def _client(self, kind, value):
        return f"{self.store.instance}-{self.turn}-{kind}-{value}"

    def _receipt(self, method, outcome):
        if outcome["status"] != "sent":
            raise TelegramError(method, uncertain=outcome["status"] == "unknown")
        receipt = {"message_id": self.store.number(self.chat_id, outcome["id"], True)}
        if outcome["date"]:
            receipt["date"] = outcome["date"]
        return receipt

    def _photo(self, method, photo, caption):
        _, filename, data, media_type = photo
        # The same photo of one turn is one message: when a later photo of the
        # set is refused, the adapter falls back to the first one, which is
        # already in the chat and must not be sent twice.
        if filename not in self._photos:
            body = {"chatKey": self.chat_key, "base64": base64.b64encode(data).decode("ascii"), "mime": media_type,
                    "caption": caption or "", "clientId": self._client("photo", hashlib.sha1(filename.encode()).hexdigest()[:12])}
            outcome = self.bridge.send("/send/photo", body, SEND_TIMEOUT)
            if outcome["status"] == "failed":
                raise TelegramError(method)
            self._photos[filename] = outcome
        return self._receipt(method, self._photos[filename])

    def request(self, method, params, files=None):
        if method not in self.METHODS:
            raise ValueError("Unsupported WhatsApp method")
        if params.get("chat_id") != self.chat_id or not self.chat_key:
            raise ValueError("Only the chat that wrote first can be answered")
        if method == "sendChatAction":
            status, _ = self.bridge.call("/typing", {"chatKey": self.chat_key, "on": True}, timeout=TYPING_TIMEOUT)
            if status != 200:
                raise TelegramError(method, status)
            return True
        if method == "sendMessage":
            self._texts += 1
            # neutral() again: the adapter has its own notices besides the operator's.
            body = {"chatKey": self.chat_key, "text": neutral(params["text"]), "clientId": self._client("text", self._texts)}
            return self._receipt(method, self.bridge.send("/send/text", body, SEND_TIMEOUT))
        if method == "sendPhoto":
            return self._photo(method, files[0], params.get("caption"))
        captions = photo_captions(json.loads(params["media"])[0].get("caption"),
                                  [self.names.get(photo[1]) for photo in files])
        return [self._photo(method, photo, caption) for photo, caption in zip(files, captions)]


class WhatsAppAdapter(Adapter):
    """Adapter with WhatsApp identity; process() is inherited as is."""

    relayed_notice_text = ("Пересланное сообщение не считается ответом. Чтобы подтвердить, напишите «Да» сами.")

    def __init__(self, operator, transport, state_path, project_root):
        super().__init__(operator, transport, state_path, project_root)
        self.journal.bind_bot("whatsapp")  # this file can never be a Telegram journal
        self.bot_id = SELF_ID

    def customer_scope(self, chat_id):
        return "whatsapp:" + self.transport.store.key(chat_id)

    def _photo(self, photo_id):
        photo = super()._photo(photo_id)
        item = self.operator.catalog.items.get(photo_id) or {}
        self.transport.names[photo[1]] = item.get("name")
        return photo


class WhatsAppSender:
    """ChannelSender for the operator panel: verbatim text, any thread."""

    def __init__(self, bridge, path):
        self._bridge, self._path = bridge, path
        self.closed = False

    def send_text(self, customer_id, text, client_message_id=None):
        result = lambda status, number=None: {"status": status, "message_id": number}
        match = re.fullmatch(r"whatsapp:([1-9][0-9]{6,14}|lid[0-9]{5,20})", str(customer_id))
        if self.closed or not match or not isinstance(text, str) or not text.strip() or len(text) > 4000:
            return result("failed")
        store = None
        try:
            store = Store(self._path)
            contact = store.contact(match[1])
            if contact is None:
                store.close()
                return result("failed")  # the guest has never written: no cold messages
            key = hashlib.sha256(str(client_message_id or uuid.uuid4().hex).encode()).hexdigest()[:24]
            body = {"chatKey": contact["chat_key"], "text": text, "clientId": f"{store.instance}-panel-{key}"}
        except Exception:
            if store is not None:
                store.close()
            return result("failed")
        try:
            outcome = self._bridge.send("/send/text", body, SEND_TIMEOUT)
            if outcome["status"] != "sent":
                return result(outcome["status"])
            try:
                return result("sent", store.number(contact["chat_id"], outcome["id"], True))
            except Exception:
                return result("sent")
        finally:
            store.close()


# ------------------------------------------------------------------ inbound HTTP


class _Inbound(BaseHTTPRequestHandler):
    server_version = "kofe"
    sys_version = ""
    timeout = 10

    def log_message(self, *args):
        pass  # request lines and addresses never reach the journal

    def _answer(self, status, **value):
        body = json.dumps(value).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        given = self.headers.get(SECRET_HEADER, "")
        if not hmac.compare_digest(given.encode("utf-8", "replace"), self.server.secret.encode("utf-8")):
            return self._answer(401, ok=False, error="unauthorized")
        if self.path not in {"/inbound", "/event"}:
            return self._answer(404, ok=False, error="not_found")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._answer(411, ok=False, error="length")
        if not 0 < length <= MAX_INBOUND_BYTES:
            return self._answer(413, ok=False, error="size")
        try:
            item = parse_inbound(json.loads(self.rfile.read(length)))
        except (ValueError, RecursionError):
            return self._answer(400, ok=False, error="invalid")  # permanent: do not repeat
        try:
            fresh = self.server.accept(item)
        except Exception as error:
            diagnostic("failure", "whatsapp", error)
            return self._answer(503, ok=False, error="not_stored")  # repeat the same id later
        self._answer(200, ok=True, duplicate=not fresh)


class _Server(socketserver.TCPServer):
    """One message at a time; SQLite belongs to the serving thread."""

    allow_reuse_address = os.name != "nt"
    request_queue_size = 64
    store = None

    def __init__(self, port, secret, path, wake):
        super().__init__(("127.0.0.1", port), _Inbound)
        self.secret, self.path, self.wake = secret, path, wake

    def accept(self, item):
        if self.store is None:
            self.store = Store(self.path)
        fresh = self.store.receive(item)
        self.wake.set()
        return fresh

    def handle_error(self, request, client_address):
        pass  # a broken local connection; the bridge repeats the message

    def run(self):
        try:
            self.serve_forever(poll_interval=0.1)
        finally:
            if self.store is not None:
                self.store.close()


# ------------------------------------------------------------------ service


class WhatsAppChannel:
    def __init__(self, adapter, operator, state_dir, catalog_path, *, secret, port, bridge_port):
        catalog_path = Path(catalog_path)
        if catalog_kind(catalog_path) != "paradnaya":
            raise ValueError("WhatsApp works only with the Paradnaya catalog")
        self._main = adapter
        self._model = _own_llm(operator.llm)
        self._catalog, self._state_dir = catalog_path, Path(state_dir)
        self._path = self._state_dir / STATE_FILENAME
        self._bridge = Bridge(f"http://127.0.0.1:{bridge_port}", secret)
        self._stop, self._wake, self._ready = threading.Event(), threading.Event(), threading.Event()
        self._failure = None
        self.sender = WhatsAppSender(self._bridge, self._path)
        self._server = _Server(port, secret, self._path, self._wake)  # binds: a busy port fails the start
        self.port = self._server.server_address[1]
        self._worker = threading.Thread(target=self._work, name="kofe-whatsapp", daemon=True)
        self._http = threading.Thread(target=self._server.run, name="kofe-whatsapp-inbound", daemon=True)
        self._worker.start()
        self._ready.wait(30)
        if self._failure is not None or not self._ready.is_set():
            self._stop.set()
            self._wake.set()
            self._server.server_close()
            raise self._failure or TimeoutError()
        self._http.start()

    # The worker owns its Operator, Journal and Store connections.
    def _work(self):
        operator = store = adapter = None
        try:
            operator = WhatsAppOperator(self._catalog, self._state_dir / operator_state_filename(self._catalog),
                                        llm=self._model, staff_ids=[])
            store = Store(self._path)
            adapter = WhatsAppAdapter(operator, BridgeTransport(self._bridge, store), self._path,
                                      self._catalog.parent.parent)
            self._ready.set()
            while not self._stopping():
                self._wake.clear()
                try:
                    worked = self._step(adapter, store)
                except Exception as error:
                    diagnostic("failure", "whatsapp", error)
                    worked = False
                if not worked:
                    self._wake.wait(1)
        except Exception as error:
            self._failure = error
            self._ready.set()
        finally:
            for resource in (store, adapter and adapter.journal, adapter and adapter.handoff, operator):
                if resource is not None:
                    try:
                        resource.close()
                    except Exception:
                        pass

    def _stopping(self):
        # SIGTERM marks the Telegram adapter first; both finish the claimed turn.
        return self._stop.is_set() or bool(getattr(self._main, "stopping", False))

    @staticmethod
    def _keep(adapter, customer, entry):
        """Without the panel (or when its database fails): put one message straight into
        the bot's history and withdraw every waiting «да». The cart stays as it is."""
        from .panel_handoff import withdraw_consent
        from .paradnaya_understanding import remember
        operator = adapter.operator
        state = withdraw_consent(operator, customer)
        history = state.get("history") or []
        if not any(x.get("turn") == entry["turn"] for x in history if isinstance(x, dict)):
            state["history"], boundary = remember(history, state.get("conversation_boundary"), [entry])
            if boundary is not None:
                state["conversation_boundary"] = boundary
        operator.store.save_session(customer, state, expected_version=state["version"])

    def _own_message(self, adapter, item, chat_id, update_id):
        """The cafe answered this guest from the phone: the same as a reply from the panel.

        The next turn takes it from the panel's database and withdraws the old summary."""
        customer = adapter.customer_scope(chat_id)
        text = item["text"] or item["caption"] or PHONE_NO_TEXT
        try:
            if adapter.handoff is None:
                raise LookupError("no panel")
            adapter.handoff.record_phone_reply(customer, text, item["timestamp"], update_id)
        except Exception as error:
            if adapter.handoff is not None:
                diagnostic("extension_failure", "panel_handoff", error)
            from .panel_handoff import OPERATOR_MARK
            from .paradnaya_understanding import history_entry
            words = OPERATOR_MARK + "\n" + text.replace("[", "(").replace("]", ")")
            self._keep(adapter, customer, history_entry("assistant", words, update_id, "operator"))
        if adapter.journal.claim(update_id, chat_id):
            # The row in handoff_messages has the same number (ref): statistics count it once.
            adapter.journal.finish(update_id, "ignored", {"reason": "written_from_the_phone"})

    def _stale(self, adapter, store, row, item):
        """Kept like a message of a paused chat: no model, no answer, the same cart.
        The next fresh message takes it into the history and withdraws consent."""
        chat_id, update_id, text = row["chat_id"], row["update_id"], item["text"]
        customer, journal = adapter.customer_scope(chat_id), adapter.journal
        if journal.claim(update_id, chat_id) and text:
            journal.audit.begin(update_id, chat_id, text, message_id=store.number(chat_id, item["id"], False))
        if text:
            try:
                if adapter.handoff is None:
                    raise LookupError("no panel")
                adapter.handoff.save_contact(customer, item["name"], None, item["phone"])
                adapter.handoff.record_paused_inbound(customer, text, row["sent_at"], update_id)
            except Exception as error:
                if adapter.handoff is not None:
                    diagnostic("extension_failure", "panel_handoff", error)
                from .paradnaya_understanding import history_entry
                self._keep(adapter, customer, history_entry("user", text, update_id))
        journal.finish(update_id, "ignored", {"reason": "stale_not_answered"})

    def _step(self, adapter, store):
        row = store.next()
        if row is None:
            return False
        item = json.loads(row["payload"])
        chat_id, update_id = row["chat_id"], row["update_id"]
        journal = adapter.journal
        age = _now() - row["sent_at"]
        if age > MAX_MESSAGE_AGE:
            if journal.claim(update_id, chat_id):
                journal.finish(update_id, "ignored", {"reason": "older_than_24_hours"})
            store.done(row["id"])
            return True
        try:
            if item["own"]:
                self._own_message(adapter, item, chat_id, update_id)
            elif item["stale"] or age > STALE_AGE:
                self._stale(adapter, store, row, item)
            else:
                adapter.transport.begin(update_id, chat_id, item["chat_key"])
                adapter.process(to_update(store, row, item))
        except Exception as error:
            diagnostic("failure", "whatsapp", error)
            state = journal.db.execute("SELECT state FROM updates WHERE update_id=?", (update_id,)).fetchone()
            if state is None and row["attempts"] < HANDLE_ATTEMPTS:
                return False  # nothing was started (a busy database): the message still waits
            if state is None:
                journal.claim(update_id, chat_id)
            if state is None or state[0] == "processing":
                journal.finish(update_id, "uncertain", {"reason": "interrupted_processing_no_automatic_retry"})
        store.done(row["id"])
        return True

    # ---- for the operator panel (any thread)

    def status(self):
        """{'status': 'connected'|'connecting'|'disconnected'|'blocked', 'phone', 'reason'}"""
        result = {"status": "disconnected", "phone": None, "reason": None}
        if not self._worker.is_alive() or not self._http.is_alive():
            return {**result, "reason": "channel_stopped"}
        try:
            code, value = self._bridge.call("/status")
        except Exception:
            return {**result, "reason": "bridge_unavailable"}
        if code != 200 or not value or value.get("status") not in STATUSES:
            return {**result, "reason": "bridge_error"}
        reason = value.get("reason")
        return {"status": value["status"], "phone": _phone(value.get("phone")),
                "reason": reason[:100] if isinstance(reason, str) else None}

    def qr(self):
        """{'status', 'qr': str|None}; only for an admin, never logged."""
        status = self.status()["status"]
        code = None
        if status not in {"connected", "blocked"}:
            try:
                http, value = self._bridge.call("/qr")
                code = value.get("qr") if http == 200 and value else None
            except Exception:
                pass
        return {"status": status, "qr": code if isinstance(code, str) and code else None}

    def reconnect(self):
        """Ask the bridge to connect once; a blocked number stays blocked."""
        if self.status()["status"] != "blocked":
            try:
                self._bridge.call("/connect", {})
            except Exception:
                pass
        return self.status()

    def stop(self):
        """Take no new messages, finish the claimed turn."""
        self._stop.set()
        self._wake.set()
        if self._http.is_alive():
            self._server.shutdown()
            self._http.join(5)
        self._server.server_close()
        self._worker.join(STOP_SECONDS)
        self.sender.closed = True


def _port(name, default):
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    if not value.isdecimal() or int(value) > 65535:
        raise ValueError("Invalid WhatsApp port")
    return int(value)


def start_whatsapp(adapter, operator, state_dir, catalog_path, services=()):
    """Called by core.telegram.start_extensions; a failure never stops Telegram."""
    secret = os.environ.get("KOFE_BRIDGE_SECRET", "").strip()
    if len(secret) < 32:
        raise ValueError("KOFE_BRIDGE_SECRET is missing or too short")
    # These caches of the reply checker are cleared and filled without a lock. Filled
    # here, before either channel answers, they are only read by both threads.
    reply_check._approved_patterns()
    reply_check._prompt_shingles()
    return WhatsAppChannel(adapter, operator, state_dir, catalog_path, secret=secret,
                           port=_port("KOFE_BRIDGE_BOT_PORT", INBOUND_PORT),
                           bridge_port=_port("KOFE_BRIDGE_PORT", BRIDGE_PORT))
