"""Bounded Russian arrival-time parsing shared by pickup and table requests.

This module parses a time, never decides whether a customer is changing an
order, arriving for a table, or asking a question.  The dialogue owns that choice.
"""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Europe/Moscow")
WINDOW_ERROR = "Укажите будущее время: минимум через 15 минут, в пределах 14 дней."
CLOCK_ERROR = "Укажите время в формате 18:30."
DATE_ERROR = "Укажите существующую дату, например 05.12, и время, например 18:30."


class TimeRequestError(ValueError):
    """Safe customer-facing validation error, with no raw input or internals."""

_NUMBERS = {
    "ноль": 0, "нуль": 0, "один": 1, "одна": 1, "одно": 1, "одну": 1,
    "два": 2, "две": 2, "пару": 2, "три": 3, "четыре": 4, "пять": 5,
    "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
    "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13,
    "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16,
    "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19,
    "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
    "шестьдесят": 60, "семьдесят": 70, "восемьдесят": 80,
    "девяносто": 90, "сто": 100,
    "полтора": 1.5, "полторы": 1.5,
}
_NUMBER_WORD = "(?:" + "|".join(sorted(_NUMBERS, key=len, reverse=True)) + ")"
_VALUE = r"(?:\d+(?:[.,]\d+)?|" + _NUMBER_WORD + r"(?:\s+" + _NUMBER_WORD + r")?)"
_UNIT = r"(?:минут(?:а|у|ы)?|мин\.?|час(?:а|ов)?|день|дня|дней|сутки|суток|недел(?:ю|я|и|ь))"
_PART = re.compile(r"\s*(?:(?P<number>" + _VALUE + r")\s*)?(?P<unit>" + _UNIT + r")\b")
_REL_START = re.compile(r"\bчерез\s+(?:(?:примерно|около)\s+)?")
_SPECIAL = re.compile(r"\s*(?:полчаса|пол\s+часа|четверть\s+часа)\b")
_CLOCK = re.compile(r"(?:(?:\bк|\bв|\bна)\s*)?(?<!\d)(?P<hour>\d{1,2})(?P<separator>[:.])(?P<minute>\d{2})(?!\d)")
_DATE = re.compile(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?(?!\d)")
# "в 9", "к 9 часам", "в 9 вечера" at the end of the phrase.
_BARE_HOUR = re.compile(r"(?<!\d )\b(?:к|в)\s+(\d{1,2})(?:\s*час(?:а|ов|ам)?)?(?:\s+(утра|дня|вечера|ночи))?\s*[.!?]?$")
_PERIOD = re.compile(r"\s*(утра|дня|вечера|ночи)\b")


def _with_period(hour, period):
    if period in ("вечера", "дня") and hour < 12:
        return hour + 12 if period == "вечера" or hour <= 6 else hour
    if period in ("ночи", "утра") and hour == 12:
        return 0
    return hour


def _low(text):
    low = re.sub(r"\s+", " ", text.casefold().replace("ё", "е")).strip()
    # "минут через 20" / "через минут 20" are the same request as "через 20 минут".
    low = re.sub(r"\b(минут\w*|час\w*)\s+через\s+(\d+)(?!\s*(?:минут|мин|час))", r"через \2 \1", low)
    return re.sub(r"\bчерез\s+(минут\w*|час\w*)\s+(\d+)\b", r"через \2 \1", low)


def _number(value):
    if not value:
        return 1
    if re.fullmatch(r"\d+(?:[.,]\d+)?", value):
        return float(value.replace(",", "."))
    words = value.split()
    if len(words) == 1:
        return _NUMBERS[words[0]]
    # Russian compounds are a tens word followed by a unit, not "два три".
    left, right = (_NUMBERS[word] for word in words)
    if left not in {20, 30, 40, 50, 60, 70, 80, 90} or not 1 <= right <= 9:
        raise TimeRequestError("Укажите срок числом или словами, например «через полчаса».")
    return left + right


def _relative(text):
    """Return (minutes, source span), or None when no duration is present."""
    start = _REL_START.search(text)
    if not start:
        return None
    pos = start.end()
    total = 0
    count = 0
    end = pos
    for _ in range(3):
        special = _SPECIAL.match(text, pos)
        part = _PART.match(text, pos)
        if special:
            total += 15 if "четверть" in special[0] else 30
            end = special.end()
        elif part:
            unit = part["unit"]
            multiplier = (1 if unit.startswith("мин") else 60 if unit.startswith("час")
                          else 7 * 24 * 60 if unit.startswith("недел") else 24 * 60)
            total += _number(part["number"]) * multiplier
            end = part.end()
            half = re.match(r"\s+с\s+половиной\b", text[end:])
            if half:
                total += multiplier / 2
                end += half.end()
        else:
            break
        count += 1
        connector = re.match(r"\s*(?:и\s+)?", text[end:])
        pos = end + connector.end()
    return (total, (start.start(), end)) if count else None


def _clock(text):
    for match in _CLOCK.finditer(text):
        prefix = text[max(0, match.start() - 3):match.start()]
        # A dotted date (including its optional year) must not become a clock.
        if match["separator"] == ".":
            if re.match(r"[./]\d{2,4}\b", text[match.end():]):
                continue
            if int(match["minute"]) <= 12 and not re.match(r"в\s*(?=\d)", match[0]):
                continue
        # Clock expressions need a preposition, or to be the complete answer.
        if not re.match(r"(?:к|в|на)\s*(?=\d)", match[0]) and text.strip(" .,!?") != match[0]:
            continue
        if prefix.endswith("/") or prefix.endswith("."):
            continue
        return match
    return None


def has_time_request(text):
    """Whether text supplies a parseable time, not permission to change state."""
    low = _low(text)
    return (_relative(low) is not None or _clock(low) is not None or
            bool(_BARE_HOUR.search(low)))


def strip_time_expressions(text):
    """Remove time quantities before the dialogue counts cups or guests."""
    low = _low(text)
    relative = _relative(low)
    if relative:
        _, (start, end) = relative
        low = low[:start] + " " + low[end:]
    clock = _clock(low)
    if clock:
        low = low[:clock.start()] + " " + low[clock.end():]
    low = _DATE.sub(" ", low)
    return _BARE_HOUR.sub(" ", low)


def pickup_time(text, now=None):
    """Parse an explicit future time within the same 15min–14day policy."""
    now = now or datetime.now(ZONE)
    if now.utcoffset() is None:
        raise TimeRequestError("Для расчёта времени необходим часовой пояс.")
    now = now.astimezone(ZONE)
    low = _low(text)
    relative = _relative(low)
    if relative:
        minutes, _ = relative
        if not 15 <= minutes <= 14 * 24 * 60:
            raise TimeRequestError(WINDOW_ERROR)
        # Preserve precision so the lower boundary is not rounded backwards.
        return (now + timedelta(minutes=minutes)).isoformat()
    match = _clock(low)
    if match:
        hour, minute = int(match["hour"]), int(match["minute"])
        clock_span = (match.start(), match.end())
        after = _PERIOD.match(low, match.end())
        period = after[1] if after else None
    else:
        match = _BARE_HOUR.search(low)
        if not match:
            return None
        hour, minute = int(match[1]), 0
        period = match[2]
        clock_span = (match.start(), match.end())
    if period:
        if hour > 12:
            raise TimeRequestError(CLOCK_ERROR)
        hour = _with_period(hour, period)
    if hour > 23 or minute > 59:
        raise TimeRequestError(CLOCK_ERROR)
    tomorrow = bool(re.search(r"\bзавтра\b", low))
    today = bool(re.search(r"\bсегодня\b", low))
    day = now.date() + timedelta(days=1 if tomorrow else 0)
    date = next((value for value in _DATE.finditer(low)
                 if not (clock_span[0] <= value.start() < clock_span[1])), None)
    if date:
        try:
            day = day.replace(year=int(date[3]) if date[3] else day.year,
                              month=int(date[2]), day=int(date[1]))
        except ValueError:
            raise TimeRequestError(DATE_ERROR) from None
    result = datetime.combine(day, datetime.min.time(), ZONE).replace(hour=hour, minute=minute)
    if not period and not date and not tomorrow and 1 <= hour <= 11 and result <= now:
        # Owner decision 02.12: an ambiguous "в 9" means the nearest future 9 o'clock (21:00 tonight).
        evening = result + timedelta(hours=12)
        if evening > now:
            result = evening
    if result <= now and not date and not today and not tomorrow:
        result += timedelta(days=1)
    if result < now + timedelta(minutes=15) or result > now + timedelta(days=14):
        raise TimeRequestError(WINDOW_ERROR)
    return result.isoformat(timespec="minutes")
