"""Contract of the operator panel API: operations, roles, schemas, errors, ids.

No I/O and no state; safe to use from any thread.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
import zlib

API_PREFIX = "/kofe-operator/api/v1/"
UNDO_SECONDS = 30
HUES = ("red", "blue", "violet", "green", "orange", "sky", "teal", "peach")
ROLES = ("operator", "admin")

# code -> (HTTP status, default text shown to the employee, what it means)
ERRORS = {
    "unauthorized": (401, "Войдите с ключом сотрудника.", "нет ключа, ключ неизвестен или отозван"),
    "forbidden": (403, "Это действие доступно только администратору.", "роль ниже требуемой"),
    "not_found": (404, "Не найдено. Обновите список.", "нет такого чата, заявки, сообщения, ключа или операции"),
    "conflict": (409, "Состояние уже изменилось. Обновите список.",
                 "переход невозможен: гость отменил, уже решено, автоответы в чате включены"),
    "too_late": (409, "Время на отмену вышло: решение уже исполнено.", "отмена решения после срока undoUntil"),
    "validation": (422, "Запрос заполнен неверно.", "неизвестное поле, нет обязательного, неверный тип или длина"),
    "rate_limited": (429, "Слишком много запросов. Подождите немного.", "превышена частота для ключа или адреса"),
    "delivery_unknown": (502, "Неизвестно, дошло ли сообщение. Проверьте чат, повтор сам не отправится.",
                         "исход отправки гостю неизвестен; автоматически не повторяется"),
    "channel_unavailable": (503, "Канал сейчас недоступен. Попробуйте позже.", "Telegram или WhatsApp не подключён"),
    "internal": (500, "Ошибка сервера. Попробуйте ещё раз.", "непредвиденный сбой; подробности только в журнале"),
}


class PanelError(Exception):
    """Expected failure: `message` is short Russian text, safe to show."""

    def __init__(self, code, message=None):
        if code not in ERRORS:
            raise ValueError("Unknown panel error code")
        self.code = code
        self.http = ERRORS[code][0]
        self.message = message or ERRORS[code][1]
        super().__init__(self.message)

    def body(self):
        return {"ok": False, "error": {"code": self.code, "message": self.message}}


# --- schemas (the JSON Schema subset implemented by schema_errors) ---------

def _object(required, optional=None):
    return {"type": "object", "properties": {**required, **(optional or {})},
            "required": list(required), "additionalProperties": False}


def _list(items, **limits):
    return {"type": "array", "items": items, **limits}


def _ref(name):
    return {"$ref": "types.json#/$defs/" + name}


def _null(schema):
    return {"anyOf": [schema, {"type": "null"}]}


def _enum(*values):
    return {"type": "string", "enum": list(values)}


TEXT = {"type": "string"}
BOOL = {"type": "boolean"}
COUNT = {"type": "integer", "minimum": 0}
NUMBER_ID = {"type": "integer", "minimum": 1}
ISO = {"type": "string", "pattern": r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$"}
# A WhatsApp guest is a phone number or "lid<digits>" when the number is hidden.
CHAT_ID = {"type": "string", "pattern": r"^(?:tg_[1-9][0-9]{0,17}|wa_[1-9][0-9]{4,14}|wa_lid[0-9]{5,20})$"}
DECISION_ID = {"type": "string", "pattern": r"^(?:order|booking)_[1-9][0-9]{0,9}$"}
ORDER_ID = {"type": "string", "pattern": r"^order_[1-9][0-9]{0,9}$"}
OPAQUE_ID = {"type": "string", "pattern": r"^[A-Za-z0-9_.:-]{1,80}$"}

TYPES = {
    "Channel": _enum("telegram", "whatsapp"),
    "Role": _enum(*ROLES),
    "ChatStatus": _enum("needs_decision", "waiting_client", "in_progress", "error"),
    "Hue": _enum(*HUES),
    "DecisionItem": _object({"name": TEXT, "details": _null(TEXT), "quantity": NUMBER_ID, "sumRub": COUNT}),
    "Decision": _object({
        "id": DECISION_ID, "kind": _enum("order", "booking"), "number": NUMBER_ID, "chatId": CHAT_ID,
        "channel": _ref("Channel"), "clientName": TEXT, "hue": _ref("Hue"), "title": TEXT,
        "amount": _null(COUNT), "items": _null(_list(_ref("DecisionItem"))), "guests": _null(NUMBER_ID),
        "requestedAt": _null(ISO), "notes": _null(TEXT), "createdAt": ISO,
        "status": _enum("pending", "accepted", "preparing", "ready"), "pickupAt": _null(ISO)}),
    "Mood": _object({"label": TEXT, "tone": _enum("positive", "neutral", "doubt")}),
    "Chat": _object({
        "id": CHAT_ID, "channel": _ref("Channel"), "name": TEXT, "phone": _null(TEXT), "hue": _ref("Hue"),
        "lastMessage": TEXT, "lastMessageAt": ISO, "status": _ref("ChatStatus"), "autoreply": BOOL,
        "stage": _null(TEXT), "mood": _null(_ref("Mood")), "summary": _null(TEXT)}),
    "Message": _object({
        "id": OPAQUE_ID, "at": ISO, "from": _enum("guest", "bot", "operator", "system"), "text": TEXT,
        "delivery": _null(_enum("sent", "unknown", "failed"))}, {"operatorName": TEXT}),
    "Counts": _object({"active": COUNT, "waitingClient": COUNT, "needsDecision": COUNT, "errors": COUNT}),
    "Overview": _object({"autoreplies": BOOL, "counts": _ref("Counts"), "decisions": _list(_ref("Decision")),
                         "accepted": _list(_ref("Decision"))}),
    "DecisionReceipt": _object({"receiptId": OPAQUE_ID, "decision": _ref("Decision"), "index": COUNT,
                                "previousStatus": _ref("ChatStatus"), "undoUntil": ISO}),
    "WhatsappStatus": _enum("off", "connected", "connecting", "disconnected", "blocked"),
    "Account": _object({
        "name": TEXT, "role": _ref("Role"), "staffName": TEXT,
        "bot": _object({"status": _enum("connected", "error"), "version": TEXT}),
        "whatsapp": _object({"status": _ref("WhatsappStatus"), "phone": _null(TEXT)})}),
    "Today": _object({
        "repliesSent": COUNT, "newDialogs": COUNT, "decisionsMade": COUNT,
        "avgReplySeconds": _null({"type": "number", "minimum": 0}),
        "hourly": _list(_object({"hour": {"type": "integer", "minimum": 0, "maximum": 23}, "replies": COUNT})),
        "events": _list(_object({"id": OPAQUE_ID, "at": ISO,
                                 "kind": _enum("reply", "decision", "error", "new"), "text": TEXT}))}),
    "MessagePage": _object({"messages": _list(_ref("Message"), maxItems=100), "hasMore": BOOL}),
    "WhatsappQr": _object({"status": _ref("WhatsappStatus"), "qr": _null(TEXT)}),
    "StaffKey": _object({"keyId": NUMBER_ID, "name": TEXT, "role": _ref("Role"), "createdAt": ISO,
                         "lastUsedAt": _null(ISO), "revokedAt": _null(ISO)}),
    "IssuedKey": _object({"key": TEXT, "keyId": NUMBER_ID, "name": TEXT, "role": _ref("Role"), "createdAt": ISO}),
    "AuditPage": _object({
        "entries": _list(_object({"id": NUMBER_ID, "at": ISO, "keyId": _null(NUMBER_ID), "staffName": _null(TEXT),
                                  "action": TEXT, "target": _null(TEXT), "result": TEXT}), maxItems=100),
        "hasMore": BOOL}),
}


def _operation(role, request, response, errors="", *, changes=False):
    return {"role": role, "changes": changes, "request": request, "response": response,
            "errors": ["unauthorized", *(["forbidden"] if role == "admin" else []),
                       "validation", "rate_limited", *errors.split(), "internal"]}


NOTHING = _object({})
PAGE = {"type": "integer", "minimum": 1, "maximum": 100}
OPERATIONS = {
    "getOverview": _operation("operator", NOTHING, _ref("Overview")),
    "setAutoreplies": _operation("admin", _object({"enabled": BOOL}), _ref("Overview"), changes=True),
    "decide": _operation("operator", _object(
        {"id": DECISION_ID, "decision": _enum("approved", "rejected")},
        {"reason": _enum("no_item", "no_time", "other")}), _ref("DecisionReceipt"), "not_found conflict", changes=True),
    "undoDecision": _operation("operator", _object({"receiptId": OPAQUE_ID}), _ref("Overview"),
                               "not_found conflict too_late", changes=True),
    "markReady": _operation("operator", _object({"id": ORDER_ID}), _ref("Overview"), "not_found conflict", changes=True),
    "markIssued": _operation("operator", _object({"id": DECISION_ID}), _ref("Overview"), "not_found conflict", changes=True),
    "getChats": _operation("operator", NOTHING, _list(_ref("Chat"))),
    "getChatMessages": _operation("operator", _object({"chatId": CHAT_ID}, {"before": OPAQUE_ID, "limit": PAGE}),
                                  _ref("MessagePage"), "not_found"),
    "setChatAutoreply": _operation("operator", _object({"chatId": CHAT_ID, "enabled": BOOL}), _ref("Chat"),
                                   "not_found", changes=True),
    "sendOperatorReply": _operation("operator", _object(
        {"chatId": CHAT_ID, "text": {"type": "string", "minLength": 1, "maxLength": 3000},
         "clientMessageId": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{8,64}$"}}), _ref("Message"),
        "not_found conflict delivery_unknown channel_unavailable", changes=True),
    "refreshSummary": _operation("operator", _object({"chatId": CHAT_ID}), _ref("Chat"), "not_found", changes=True),
    "getAccount": _operation("operator", NOTHING, _ref("Account")),
    "reconnect": _operation("admin", NOTHING, _ref("Account"), "conflict channel_unavailable", changes=True),
    "getWhatsappQr": _operation("admin", NOTHING, _ref("WhatsappQr"), "channel_unavailable"),
    "getToday": _operation("operator", NOTHING, _ref("Today")),
    "listKeys": _operation("admin", NOTHING, _list(_ref("StaffKey"))),
    "issueKey": _operation("admin", _object({"name": {"type": "string", "minLength": 1, "maxLength": 60},
                                             "role": _enum(*ROLES)}), _ref("IssuedKey"), changes=True),
    "revokeKey": _operation("admin", _object({"keyId": NUMBER_ID}), _ref("StaffKey"), "not_found conflict", changes=True),
    "getAudit": _operation("admin", _object({}, {"before": NUMBER_ID, "limit": PAGE}), _ref("AuditPage")),
}
DEFAULT_PAGE = {"getChatMessages": 50, "getAudit": 50}

_KINDS = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def schema_errors(schema, value, path="$"):
    """Problems as 'path: reason'; never quotes the value (it may be personal data)."""
    if "$ref" in schema:
        return schema_errors(TYPES[schema["$ref"].rsplit("/", 1)[1]], value, path)
    if "anyOf" in schema:
        found = [schema_errors(option, value, path) for option in schema["anyOf"]]
        return [] if [] in found else found[-1] if value is None else found[0]
    kind = schema["type"]
    if kind == "integer":
        fits = type(value) is int
    elif kind == "number":
        fits = type(value) in (int, float) and value == value and abs(value) != float("inf")
    else:
        fits = isinstance(value, _KINDS[kind])
    if not fits:
        return [f"{path}: нужен тип {kind}"]
    problems = []
    if kind == "string":
        try:
            value.encode("utf-8")
        except UnicodeError:
            return [f"{path}: недопустимые символы"]
        if "\x00" in value:
            problems.append(f"{path}: недопустимые символы")
        if "enum" in schema and value not in schema["enum"]:
            problems.append(f"{path}: неизвестное значение")
        # fullmatch: "$" in Python would also accept a trailing newline.
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value, re.ASCII):
            problems.append(f"{path}: неверный формат")
        if len(value) < schema.get("minLength", 0) or schema.get("minLength") and not value.strip():
            problems.append(f"{path}: пустое значение")
        if len(value) > schema.get("maxLength", len(value)):
            problems.append(f"{path}: слишком длинное значение")
    elif kind in ("integer", "number"):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            problems.append(f"{path}: вне допустимых границ")
    elif kind == "array":
        if len(value) > schema.get("maxItems", len(value)):
            problems.append(f"{path}: слишком много элементов")
        for index, item in enumerate(value):
            problems += schema_errors(schema["items"], item, f"{path}[{index}]")
    elif kind == "object":
        problems += [f"{path}.{key}: нет обязательного поля" for key in schema["required"] if key not in value]
        if any(key not in schema["properties"] for key in value):
            problems.append(f"{path}: неизвестное поле")
        for key, item in schema["properties"].items():
            if key in value:
                problems += schema_errors(item, value[key], f"{path}.{key}")
    return problems


def _known(operation):
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise PanelError("not_found", "Нет такой операции.")
    return OPERATIONS[operation]


def authorize(operation, role):
    """Admin may do everything an operator may."""
    required = _known(operation)["role"]
    if role not in ROLES or (required == "admin" and role != "admin"):
        raise PanelError("forbidden")


def validate(operation, payload):
    """Checked copy of the request; an optional field sent as null counts as absent."""
    schema = _known(operation)["request"]
    if not isinstance(payload, dict):
        raise PanelError("validation")
    clean = {key: value for key, value in payload.items()
             if value is not None or key in schema["required"] or key not in schema["properties"]}
    problems = schema_errors(schema, clean)
    if operation == "decide" and not problems and "reason" in clean and clean["decision"] != "rejected":
        problems = ["$.reason: причина только для отказа"]
    if problems:
        raise PanelError("validation", "Запрос заполнен неверно: " + problems[0].replace("$.", "", 1) + ".")
    if operation in DEFAULT_PAGE:
        clean.setdefault("limit", DEFAULT_PAGE[operation])
    return clean


def response_errors(operation, data):
    """For tests: differences between a response body's `data` and the contract."""
    return schema_errors(_known(operation)["response"], data)


# --- conversions shared by the panel modules -------------------------------

def utc_iso(value):
    """SQLite CURRENT_TIMESTAMP, any aware ISO string, datetime or epoch -> '…T….mmmZ'.

    One fixed-width format: the extension sorts these strings as text.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        value = datetime.fromtimestamp(value, timezone.utc)
    elif isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)  # SQLite CURRENT_TIMESTAMP is UTC.
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (value.microsecond // 1000)


def chat_id(customer_id):
    """'telegram:<bot>:<chat>' / 'whatsapp:<number>' / 'whatsapp:lid<digits>' -> chatId.

    None for test dialogues and foreign keys.
    """
    match = re.fullmatch(r"(?:telegram:[0-9]+|(whatsapp)):([a-z0-9]+)", str(customer_id), re.ASCII)
    value = match and ("wa_" if match[1] else "tg_") + match[2]
    return value if value and not schema_errors(CHAT_ID, value) else None


def customer_id(chat, bot_id=None):
    """chatId -> customer_id. The Telegram key needs the bot's own id."""
    if schema_errors(CHAT_ID, chat):
        raise PanelError("validation", "Неверный номер чата.")
    if chat.startswith("wa_"):
        return "whatsapp:" + chat[3:]
    if bot_id is None:
        raise PanelError("channel_unavailable")
    return f"telegram:{bot_id}:{chat[3:]}"


def channel(customer_id):
    return "whatsapp" if str(customer_id).startswith("whatsapp:") else "telegram"


def decision_id(kind, number):
    if kind not in ("order", "booking") or type(number) is not int or number < 1:
        raise ValueError("Invalid decision reference")
    return f"{kind}_{number}"


def parse_decision_id(value):
    if schema_errors(DECISION_ID, value):
        raise PanelError("validation", "Неверный номер заявки.")
    kind, number = value.split("_")
    return kind, int(number)


def hue(customer_id):
    """The same guest always has the same colour, also after a restart."""
    return HUES[zlib.crc32(str(customer_id).encode("utf-8")) % len(HUES)]


def guest_name(customer_id, name=None):
    """Saved first name on one line, else «Гость 1234»."""
    name = " ".join(name.split())[:60] if isinstance(name, str) else ""
    return name or "Гость " + str(customer_id).rsplit(":", 1)[-1][-4:]


def phone(customer_id):
    """WhatsApp number as '+<digits>'; None for Telegram and for a hidden number (a LID is not a phone)."""
    if channel(customer_id) != "whatsapp" or customer_id.startswith("whatsapp:lid"):
        return None
    return "+" + customer_id.split(":", 1)[1]
