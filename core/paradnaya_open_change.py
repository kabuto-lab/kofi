"""the guest's edit of a live summary that the model left without an operation.

«Лучше на 19:00» → the model answers in words → «Да» must never send 18:00. Code
reads the edit itself. ``read`` is closed-lexicon: an edit is exact only when every
word of its clause is understood; anything else is either one precise question
(a vague edit: «попозже») or nothing at all (ordinary talk). Nothing here registers:
an exact edit only prepares a NEW summary, which needs its own later consent.

The open change lives in session['open_change'] under the key of the live step, so
it ends with that step. Used in verified mode only (Operator hooks).
"""
import copy
import re
from datetime import date as _date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .paradnaya_dialogue import (_COUNT_WORDS, _FACT_WORDS, _MONTHS, _ORDER_WORDS, _PEOPLE_WORDS, _QUESTION_MARKS,
                                 _TABLE_WORDS, norm)
from .paradnaya_language import drink_spans
from .paradnaya_time import TimeRequestError, _low, _relative, _with_period
from .paradnaya_wording import count_ru

ZONE = ZoneInfo('Europe/Moscow')
_HOURS = {w: n for n, ws in enumerate(('час часу', 'два двум двух', 'три трем трех', 'четыре четырем четырех', 'пять пяти', 'шесть шести', 'семь семи',
    'восемь восьми', 'девять девяти', 'десять десяти', 'одиннадцать одиннадцати', 'двенадцать двенадцати'), 1) for w in ws.split()}
_HALF = {w: n for n, w in enumerate('первого второго третьего четвертого пятого шестого седьмого восьмого девятого десятого одиннадцатого двенадцатого'.split())}
_DAYS = {'сегодня': 0, 'завтра': 1, 'послезавтра': 2}
_NUM = {**_COUNT_WORDS, 'одного': 1, 'двух': 2, 'трех': 3}
_ALT = lambda words: '(?:' + '|'.join(sorted(words, key=len, reverse=True)) + ')'
_HOUR = r'(?P<hour>\d{1,2}|' + _ALT(_HOURS) + ')'
_PERIOD = r'(?:\s+(?P<period>утра|дня|вечера|ночи))'
_PRE = r'(?:(?:примерно|около|часов|часам|где-то)\s+)?'
_SPAN = r'(?P<span>полчаса|пол\s+часа|полтора\s+часа|час|(?P<n>\d{1,3}|' + _ALT(_NUM) + r')\s*(?P<unit>минут\w*|мин|час\w*))'
_LATER, _EARLIER = r'(?:поз(?:же|днее)|попозже)', r'(?:раньше|пораньше)'
# One left-to-right pass; the first rule that matches at a position wins.
_TIME_RULES = tuple((kind, re.compile(rule)) for kind, rule in (
    ('shift', r'\bна\s+' + _SPAN + r'\s+(?P<dir>' + _LATER + '|' + _EARLIER + r')\b'),
    ('shift', r'\b(?P<dir>' + _LATER + '|' + _EARLIER + r')\s+на\s+' + _SPAN + r'(?!\w)'),
    ('shift', r'\b(?P<dir>опозда\w*|задерж\w*)\s+(?:минут\s+)?на\s+' + _SPAN + r'(?!\w)'),
    ('date', r'(?:\bна\s+)?(?<!\d)(?P<day>\d{1,2})\s+(?P<word>' + '|'.join(_MONTHS) + r')\b'),
    ('date', r'(?<!\bв )(?<!\bк )(?:\bна\s+)?(?<![\d:.])(?P<day>[0-3]?\d)\.(?P<month>0?[1-9]|1[0-2])(?:\.(?P<year>\d{4}))?(?![\d:])'),
    ('clock', r'(?:\b(?:к|ко|в|во|на|до)\s+)?' + _PRE + r'(?<![\d:.])(?P<hour>\d{1,2})[:.](?P<minute>[0-5]\d)(?![\d:])' + _PERIOD + '?'),
    ('half', r'\b(?:к|ко|в|на)?\s*(?:пол\s*|половин[еу]\s+)(?P<half>' + '|'.join(_HALF) + r')\b' + _PERIOD + '?'),
    ('hour', r'\b(?:к|ко|в|во)\s+' + _PRE + _HOUR + r'(?![\w:.]*\d)(?!\w)(?:\s+час(?:а|ов|ам|у)?\b)?' + _PERIOD + r'?(?!\s+(?:раза?|человек|гост\w*|персон\w*|чашк\w*|стакан\w*)\b)'),
    ('hour', r'\bна\s+' + _PRE + _HOUR + r'(?:\s+час(?:а|ов)?\b' + _PERIOD + r'?|\s+(?P<period2>утра|дня|вечера|ночи)\b)'),
    ('hour', r'\bна\s+(?P<hour>1[3-9]|2[0-3])(?![\w:.])(?!\s+(?:человек|гост\w*|персон\w*))'),
    ('day', r'(?:\bна\s+)?\b(?P<word>' + '|'.join(_DAYS) + r')\b'),
))
_WEEKDAY = r'(?:понедельник\w*|вторник\w*|сред[уеы]|четверг\w*|пятниц\w*|суббот\w*|воскресень\w*|выходн\w*)'
_PEOPLE = tuple(re.compile(x) for x in (
    r'\b(?P<plus>плюс|еще)\s+(?P<n>один|одна|одного|' + _ALT([*_PEOPLE_WORDS, 'два', 'две', 'три']) + r'|\d{1,2})\s+(?:человек\w*|гост\w*|персон\w*)',
    r'\b(?P<plus>плюс|еще)\s+(?P<n>' + _ALT(_PEOPLE_WORDS) + r')\b',
    r'\b(?:(?:на|для|нас|будет|будем)\s+){0,3}(?P<n>' + _ALT(_PEOPLE_WORDS) + r')\b(?:\s+(?:человек\w*|гост\w*|персон\w*))?',
    r'\b(?:(?:на|для|нас|будет|будем)\s+){0,3}(?P<n>\d{1,2}|' + _ALT(_NUM) + r')\s+(?:человек\w*|гост\w*|персон\w*)',
    r'\b(?:нас\s+(?:будет\s+)?|для\s+|на\s+)(?P<n>\d{1,2}|' + _ALT(_NUM) + r')(?!\w)',
))
_FLAVORS = (('syrup:salted_caramel', r'солен\w*\s+карамел\w*'), ('syrup:vanilla', r'ванил\w*'), ('syrup:caramel', r'карамел\w*'), ('syrup:hazelnut', r'(?:лесн\w*\s+)?орех\w*'),
            ('syrup:coconut', r'кокос\w*(?!\s+(?:молок|напит))'), ('syrup:chocolate', r'шоколад\w*'))
_OFF = r'(?P<off>(?:без|вместо|не\s+с|не|убер\w*|убра\w*|удал\w*)\s+)?'
_RECIPE = (
    ('oat', re.compile(r'\b' + _OFF + r'(?:(?:на|с|со)\s+)?овсян\w*(?:\s+(?:молок\w*|напит\w*))?')),
    ('milk', re.compile(r'\b(?:(?:на|с)\s+)?(?:обычн\w*|коров\w*|прост\w*)(?:\s+молок\w*)')),
    ('milk', re.compile(r'\b(?:на|с)\s+(?:обычном|обычным|коровьем|коровьим)\b')),
    ('no_syrup', re.compile(r'\b(?:без|убер\w*|убра\w*)\s+(?:дополнительн\w*\s+)?сироп\w*')),
    ('no_sugar', re.compile(r'\bбез\s+(?:добавл?ен\w*\s+)?сахар\w*')),
    ('shot', re.compile(r'\b(?:с\s+|со\s+)?(?:дополнительн\w*|лишн\w*|вторым)\s+(?:эспрессо|шот\w*)')),
    ('warm', re.compile(r'\b(?:не\s+(?:очень\s+|слишком\s+|сильно\s+)?горяч\w*|потеплее|тепл(?:ым|ый|ого|ую|ая|ой))\b')),
    ('cold', re.compile(r'\b(?:холодн(?:ым|ый|ого|ую)|похолоднее|со\s+льдом)\b')),
) + tuple((code, re.compile(r'\b' + _OFF + r'(?:(?:на|с|со)\s+)?' + rule + r'(?:\s+сироп\w*)?')) for code, rule in _FLAVORS)
_ICED = {'D05': 'D16', 'D11': 'D17'}

_STRONG = re.compile(r'\b(?:лучше|давай(?:те)?|нет|перенес\w*|перенести|помен\w*|измен\w*|замен\w*|исправ\w*|сдвин\w*|пусть|пускай|хочу|хотим|хотел\w*|нужн\w*|надо|'
    r'сдела\w*|передумал\w*|ошиб\w*|добав\w*|убер\w*|убра\w*|удал\w*|вместо|хватит|достаточно|хотя|можно|успее\w*|оставь?т?е?)\b')
_ADD = re.compile(r'\b(?:добав\w*|еще|плюс)\b')
_REMOVE = re.compile(r'\b(?:убер\w*|убра\w*|удал\w*|без|минус)\b|\bне\s+(?:надо|нужн\w*|буд\w*|хоч\w*)\b')
_KNOWN = re.compile(r'(?:лучше|давай(?:те)?|нет|перенес\w*|помен\w*|измен\w*|замен\w*|исправ\w*|сдвин\w*|пусть|пускай|хочу|хотим|хотел\w*|нужн\w*|надо|сдела\w*|'
    r'передумал\w*|ошиб\w*|добав\w*|убер\w*|убра\w*|удал\w*|вместо|хватит|достаточно|хотя|можно|можем|успе\w*|остав\w*|минус|плюс|без|не|'
    r'а|и|но|да|ой|ох|ну|же|то|тогда|все|всё|таки|пожалуйста|спасибо|извините|простите|будьте|добры|бы|мне|нам|я|мы|нас|меня|мой|наш|буду|будем|будет|быть|'
    r'заберу|забрать|заберем|забираем|подойд\w*|подойти|прид\w*|прийти|зайд\w*|зайти|подъед\w*|задерж\w*|опозда\w*|опазды\w*|если|в|во|на|к|ко|с|со|для|до|только|просто|ровно|'
    r'столик\w*|стол|бронь|заявк\w*|заказ\w*|напит\w*|кофе|врем\w*|час\w*|примерно|около|где|получится|ок|окей|хорошо|ладно|итого|всего|вообще|сейчас|штук\w*|чашк\w*|порци\w*|стакан\w*|'
    r'тоже|еще|постав\w*|запиш\w*|посад\w*|забронир\w*|готов\w*|приготов\w*|прошу|возьм\w*|беру|берем|дайте|из|них|ли|это|его|их|по|будто|оба|обе|обоих|каждый|каждом|чуть|немного|так|уж|бронируйте|оформ\w*|отправ\w*|людей|'
    r'собой|вынос|навынос|здесь|zt|zp|zr|zc|zn|zd)')
# «Второй на овсяном», «вторую уберите»: a cup named by its place in the summary.
_PLACE = re.compile(r'\b(?P<i>перв|втор|трет)(?:ый|ий|ой|ую|ью|ому|ьему|ое|ье|ого|ьего|ом|ьем|ая|ья)\b(?!\s+(?:раз\w*|этаж\w*|зал\w*|столик\w*|стол\w*|гост\w*))')
_ALSO = {'и', 'а', 'тоже', 'также', 'на', 'то', 'же', 'это', 'самое', 'время', 'заказ', 'напитки', 'столик', 'стол', 'заявку', 'заявка', 'бронь', 'кофе'}
_SCOPE_ALL = re.compile(r'\b(?:все|оба|обе|обоих|каждый|каждом)\b')
_KEEP = re.compile(r'\b(?:остав\w*|как\s+(?:было|есть)|ничего\s+не\s+(?:меня\w*|надо|нужно)|не\s+(?:меня\w*|надо|нужно|стоит|перенос\w*)|все\s+(?:нормально|верно|правильно|хорошо))\b|^нет$|^нет\s+спасибо$')
_VAGUE = (
    ('syrup', re.compile(r'\bсироп\w*')), ('milk', re.compile(r'(?<!без )\bмолок\w*')),
    ('day', re.compile(r'\b(?:во?\s+)?' + _WEEKDAY + r'\b|\b(?:друг\w*\s+)?(?:день|дат[уаые])\b')),
    ('time', re.compile(r'\b(?:друг\w*\s+)?врем\w*\b|\b(?:' + _LATER[3:-1] + '|' + _EARLIER[3:-1] + r'|вечером|утром|днем|ночью|вечерком|опозда\w*|опазды\w*|задерж\w*)\b')),
    ('quantity', re.compile(r'\b(?:друг\w*\s+)?количеств\w*\b|\bпару\b|\bнесколько\b|\b(?:побольше|поменьше|больше|меньше)\b')),
)
_VAGUE_PEOPLE = re.compile(r'\b(?:нас|гостей|людей|человек)\b.*\b(?:больше|меньше|несколько)\b|\b(?:больше|меньше|несколько)\b.*\b(?:нас|гостей|людей|человек)\b|'
    r'\b(?:с\s+нами|со\s+мной|приду\s+с|придем\s+с|буду\s+с|будем\s+с)\b(?:\s+(?:будет|будут|еще|придет|придут|и))*\s+(?:ребен\w*|дет\w*|друг\w*|друз\w*|подруг\w*|муж\w*|жен\w*|мам\w*|пап\w*|коллег\w*)')


def _clock_text(value):
    return value.astimezone(ZONE).strftime('%H:%M')


def _stamp(value):
    return value.astimezone(ZONE).strftime('%d.%m в %H:%M')


def _dt(value):
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) and value else None
    except ValueError:
        return None


# ---------------------------------------------------------------- reading time
def _spec(kind, m):
    g = m.groupdict()
    if kind == 'shift':
        span = re.sub(r'\s+', ' ', g['span'])
        if g.get('n'):
            n = int(g['n']) if g['n'].isdigit() else _NUM[g['n']]
            minutes = n * (60 if g['unit'].startswith('час') else 1)
        else:
            minutes = {'полчаса': 30, 'пол часа': 30, 'полтора часа': 90, 'час': 60}[span]
        return {'shift': -minutes if re.fullmatch(_EARLIER, g['dir']) else minutes}
    if kind == 'day':
        return {'day': _DAYS[g['word']]}
    if kind == 'date':
        return {'date': [int(g['day']), _MONTHS.get(g.get('word')) or int(g['month']), int(g['year']) if g.get('year') else None]}
    period = g.get('period') or g.get('period2')
    if kind == 'half':
        hour, minute, literal = _HALF[g['half']] or 12, 30, False
    else:
        raw = g['hour']
        hour = int(raw) if raw.isdigit() else _HOURS[raw]
        minute = int(g.get('minute') or 0)
        literal = kind == 'clock' and len(raw) == 2
    return {'hour': hour, 'minute': minute, 'period': period, 'literal': literal}


def _take_times(low):
    """(clause with placeholders, [(spec, negated)])."""
    found = []
    relative = _relative_span(low)
    if relative:
        minutes, (start, end) = relative
        found.append(({'in': minutes}, False))
        low = low[:start] + ' zt ' + low[end:]
    pos = 0
    out = ''
    while pos < len(low):
        hit = None
        for kind, rule in _TIME_RULES:
            m = rule.match(low, pos)
            if m and m.end() > pos:
                hit = kind, m
                break
        if hit is None:
            out += low[pos]
            pos += 1
            continue
        kind, m = hit
        found.append((_spec(kind, m), bool(re.search(r'\bне\s*$', out))))
        out += ' zt '
        pos = m.end()
    part = re.search(r'\b(утром|днем|вечером|ночью)\b', out)
    if part and len(found) >= 1 and any('hour' in s and not s['period'] and s['hour'] <= 12 for s, _ in found):
        # «завтра утром в 9»
        for s, _ in found:
            if 'hour' in s and not s['period'] and 1 <= s['hour'] <= 12:
                s['period'] = {'утром': 'утра', 'днем': 'дня', 'вечером': 'вечера', 'ночью': 'ночи'}[part[1]]
        out = out[:part.start()] + ' ' + out[part.end():]
    return out, found


def _relative_span(low):
    try:
        return _relative(low)
    except TimeRequestError:
        return None


def _resolve(specs, base, now):
    """Final moment of one step from the guest's own words, else None.

    A clock alone keeps the day of the current summary; «к семи» beside 18:00 is
    19:00. Two readings that are about equally near are not guessed."""
    now = now.astimezone(ZONE)
    base = base.astimezone(ZONE) if base else None
    inside = lambda x: now < x <= now + timedelta(days=14)
    if len(specs) == 1 and 'in' in specs[0]:
        when = now + timedelta(minutes=specs[0]['in'])
        # «Да, через час» said again a minute later repeats the shown time.
        if base and timedelta(0) <= when - base <= timedelta(minutes=5 if specs[0]['in'] >= 30 else 3):
            return base
        return when if inside(when) else None
    if len(specs) == 1 and 'shift' in specs[0]:
        when = base + timedelta(minutes=specs[0]['shift']) if base else None
        return when if when and inside(when) else None
    clocks = [s for s in specs if 'hour' in s]
    days = [s for s in specs if 'day' in s or 'date' in s]
    if len(clocks) + len(days) != len(specs) or len(clocks) > 1 or len(days) > 1:
        return None
    day = base.date() if base else now.date()
    if days:
        try:
            if 'day' in days[0]:
                day = now.date() + timedelta(days=days[0]['day'])
            else:
                d, month, year = days[0]['date']
                day = _date(year or now.year, month, d)
                if year is None and day < now.date():
                    day = _date(now.year + 1, month, d)
        except ValueError:
            return None
    if not clocks:
        if base is None:
            return None
        hours, minute = [base.hour], base.minute
    else:
        c = clocks[0]
        hour, minute = c['hour'], c['minute']
        if c['period']:
            if not 1 <= hour <= 12:
                return None
            hours = [_with_period(hour, c['period'])]
        else:
            hours = [hour] if c['literal'] or hour >= 12 or hour == 0 else [hour, hour + 12]
        if hours[0] > 23:
            return None
    options = [datetime(day.year, day.month, day.day, h, minute, tzinfo=ZONE) for h in hours]
    options = [x for x in options if inside(x)]
    if not options:
        return None
    if len(options) > 1:
        if base is None:
            return options[0]
        goal = datetime(day.year, day.month, day.day, base.hour, base.minute, tzinfo=ZONE)
        options.sort(key=lambda x: abs((x - goal).total_seconds()))
    if len(hours) > 1 and base is not None:
        # «в 11» beside 18:00: morning or late evening? A far reading is asked about.
        goal = datetime(day.year, day.month, day.day, base.hour, base.minute, tzinfo=ZONE)
        if abs((options[0] - goal).total_seconds()) > 3 * 3600:
            return None
    return options[0]


# --------------------------------------------------------------- reading items
_SWAPPED = re.compile(r'\b(?:замен\w*|помен\w*|смен\w*)\s+((?:солен\w*\s+)?карамел\w*|ванил\w*|(?:лесн\w*\s+)?орех\w*|кокос\w*|шоколад\w*|овсян\w*)'
                      r'(\s+(?:сироп\w*|молок\w*))?\s+на\s+')
_PLAIN_MILK = re.compile(r'\b(?:вместо|замен\w*|помен\w*|смен\w*)\s+(?:обычн\w*|коров\w*|прост\w*)(?:\s+молок\w*)?(?:\s+на)?\s+(?=овсян)')


def _recipe(text):
    found = []
    text = _PLAIN_MILK.sub('на ', _SWAPPED.sub(lambda m: 'вместо ' + m[1] + (m[2] or '') + ' на ', text))
    for kind, rule in _RECIPE:
        def take(m, kind=kind):
            off = (m.groupdict().get('off') or '').strip()
            found.append((kind, bool(off)))
            return (' вместо zr ' if off == 'вместо' else ' zr ')
        text = rule.sub(take, text)
    return text, found


def _apply_recipe(catalog, line, recipe, *, replace):
    """The line with the named recipe, or None when the menu has no such recipe."""
    code, mods = line['code'], list(line['modifiers'])
    syrups = [k for k, off in recipe if k.startswith('syrup:') and not off]
    for kind, off in recipe:
        if kind == 'cold':
            if code not in _ICED:
                return None
            code = _ICED[code]
        elif kind == 'oat':
            mods = [m for m in mods if m != 'oat_milk'] + ([] if off else ['oat_milk'])
        elif kind == 'milk':
            mods = [m for m in mods if m != 'oat_milk']
        elif kind == 'no_syrup':
            had = any(m.startswith('syrup:') for m in mods)
            mods = [m for m in mods if not m.startswith('syrup:')]
            if not had and 'no_syrup' in catalog.items[code]['allowed_modifiers']:
                mods.append('no_syrup')
        elif kind == 'no_sugar':
            mods = [m for m in mods if m != 'no_added_sugar'] + ['no_added_sugar']
        elif kind in {'shot', 'warm'}:
            name = {'shot': 'extra_espresso', 'warm': 'warm'}[kind]
            mods = [m for m in mods if m != name] + [name]
        elif off:
            mods = [m for m in mods if m != kind]
    if syrups:
        if replace:
            mods = [m for m in mods if not m.startswith('syrup:')]
        mods = [m for m in mods if m not in {'no_syrup', *syrups}] + syrups
    allowed = catalog.items[code]['allowed_modifiers']
    if line['code'] != code:
        mods = [m for m in mods if m in allowed]
    try:
        return catalog.price_line(code, line['quantity'], sorted(set(mods)))
    except ValueError:
        return None


def _numbers(low):
    out = []

    def take(m):
        out.append((int(m[1]) if m[1].isdigit() else _NUM[m[1]], bool(re.match(r'не\s|вместо\s', m[0]))))
        return ' zn '
    return re.sub(r'\b(?:не\s+|вместо\s+(?=\w+(?!\s+zc)(?:\s|$)))?(\d{1,2}|' + _ALT(_NUM) + r')\b', take, low), out


class _Order:
    """One working copy of the cart; every method changes it or sets .slot."""

    def __init__(self, catalog, cart):
        self.catalog = catalog
        self.rows = [catalog.price_line(x['code'], x['quantity'], x['modifiers']) for x in cart]
        self.slot = None
        self.bad = False
        self.before = self.key()

    def key(self):
        rows = {}
        for x in self.rows:
            k = (x['code'], tuple(x['modifiers']))
            rows[k] = rows.get(k, 0) + x['quantity']
        return rows

    def cart(self):
        """Plain rows; equal drinks become one line."""
        return [{'code': code, 'quantity': n, 'modifiers': list(mods)} for (code, mods), n in self.key().items()]

    def lines(self, code):
        return [i for i, x in enumerate(self.rows) if x['code'] == code]

    def price(self, code, quantity, mods):
        try:
            return self.catalog.price_line(code, quantity, mods)
        except ValueError:
            self.bad = True
            return None

    def change(self, i, op):
        """op: {'how': add|remove|set|recipe, 'n': int|None, 'recipe': [...], 'replace': bool}."""
        line = self.rows[i]
        how, n, recipe = op['how'], op.get('n'), op.get('recipe') or []
        if recipe and how != 'remove':
            made = _apply_recipe(self.catalog, line, recipe, replace=op.get('replace', True))
            if made is None:
                self.bad = True
                return
            if how == 'add' or (n and n < line['quantity']):
                # «Один латте на овсяном» of two: one cup gets the new recipe.
                if how != 'add':
                    self.rows[i] = self.price(line['code'], line['quantity'] - n, line['modifiers'])
                self.rows.append(self.price(made['code'], n or 1, made['modifiers']))
                return
            self.rows[i] = self.price(made['code'], n or line['quantity'], made['modifiers'])
            return
        total = {'add': line['quantity'] + (n or 1), 'remove': line['quantity'] - (n or line['quantity']), 'set': n}[how]
        if total is None:
            return
        if total < 0:
            self.bad = True
        elif total == 0:
            self.rows.pop(i)
            if not self.rows:
                self.slot = 'empty'
        else:
            self.rows[i] = self.price(line['code'], total, line['modifiers'])

    def spread(self, op, all_lines=False):
        """An edit that names no drink: the only line, every line, or a question."""
        if all_lines and op['how'] in {'set', 'recipe'} and op.get('recipe'):
            made = [_apply_recipe(self.catalog, x, op['recipe'], replace=op.get('replace', True)) for x in self.rows]
            # «Всё на овсяном»: lines whose recipe cannot change stay as they are.
            if any(made):
                self.rows = [m or x for m, x in zip(made, self.rows)]
            else:
                self.bad = True
        elif len(self.rows) == 1:
            self.change(0, op)
        else:
            self.slot = 'which'
            self.op = op


def _items(order, clause, text, recipe, prior):
    """Cart edits of one clause. clause: normalized, with placeholders for time,
    people and recipe already taken. -> residual words."""
    place = _PLACE.search(text)
    if place:
        text = text[:place.start()] + ' ' + text[place.end():]
    text = ' '.join(text.split())       # spans are offsets in single-spaced text
    spans = drink_spans(text)
    codes = []
    pieces, last = [], 0
    for start, end, code in spans:
        pieces += [text[last:start], ' zc ']
        codes.append(code)
        last = end
    marked, numbers = _numbers(''.join(pieces) + text[last:])
    if place:
        i = ('перв', 'втор', 'трет').index(place['i'])
        if numbers or not (recipe or codes or _REMOVE.search(marked)):
            return marked + ' zunknown'
        _by_place(order, i, codes, recipe, bool(_REMOVE.search(marked)) and not codes)
        return marked
    if not codes and not numbers and not recipe:
        return marked
    strong = bool(_STRONG.search(clause))
    named = bool(_ADD.search(marked))
    adding = named or bool(re.match(r'\s*и\s+(?:zn\s+)?zc\b', marked))
    removing = bool(_REMOVE.search(marked))
    swap_word = bool(re.search(r'\b(?:вместо|замен\w*|помен\w*)\b', marked))
    values = [n for n, negative in numbers if not negative]
    if len(values) > max(1, len(codes)):
        order.bad = True
        return marked
    how = 'remove' if removing else 'add' if adding else 'set'
    replace = not (adding and re.search(r'\bеще\b|\bплюс\b', marked))
    if not codes:
        if not values and not recipe:
            return marked
        if recipe:
            off = all(o for _, o in recipe)
            order.spread({'how': 'set' if values and not adding else 'recipe' if not values else 'set', 'n': values[0] if values else None,
                          'recipe': recipe, 'replace': replace and not off}, bool(_SCOPE_ALL.search(marked)))
        else:
            order.spread({'how': how, 'n': values[0]})
        return marked
    if len(codes) == 2 and swap_word:
        old_first = bool(re.search(r'\bвместо\s+(?:zn\s+)?zc\b.*\bzc\b|\b(?:замен\w*|помен\w*)\b.*\bzc\b.*\bzc\b', marked)) and not re.search(r'\bzc\b.*\bвместо\b', marked)
        old, new = codes if old_first else codes[::-1]
        _swap(order, old, new, values[0] if values else None, recipe)
        return marked
    owner = _owners(marked, values, numbers, len(codes))
    if owner is None:
        order.bad = True
        return marked
    for code, n in zip(codes, owner):
        here = order.lines(code)
        if len(here) > 1:
            order.slot, order.op = 'which', {'how': how, 'n': n, 'recipe': recipe, 'replace': replace}
            return marked
        if here:
            if how == 'set' and n is None and not recipe:
                continue
            # «И два латте» without «ещё»: the number of the drink that is already there.
            mine = 'set' if how == 'add' and not named and n is not None else how
            order.change(here[0], {'how': mine if n is not None or mine != 'set' else 'recipe', 'n': n, 'recipe': recipe, 'replace': replace})
            if order.slot:
                return marked
        elif how == 'add':
            order.rows.append(order.price(code, n or 1, []))
            if recipe and order.rows[-1]:
                order.rows[-1] = _apply_recipe(order.catalog, order.rows[-1], recipe, replace=True)
            if order.rows[-1] is None:
                order.bad = True
                order.rows.pop()
        elif how == 'remove':
            if len(codes) == 1 and not recipe:
                order.bad = True
        elif len(codes) == 1 and len(order.rows) == 1 and re.search(r'\b(?:лучше|нет|передумал\w*|вместо)\b', marked):
            _swap(order, order.rows[0]['code'], code, n, recipe)
        elif strong or n:
            # A drink that is not in the order: added or instead? Not guessed.
            order.slot = 'order'
            return marked
        else:
            order.bad = True
    return marked


def _by_place(order, i, codes, recipe, removing):
    """One cup by its number: the line when every line is one cup, a cup of the only
    line; «второй» of «два латте и капучино» may be either, so it is asked."""
    op = {'how': 'remove' if removing else 'recipe', 'n': 1, 'recipe': [] if removing else recipe, 'replace': True}
    rows = order.rows
    at = i if i < len(rows) and all(x['quantity'] == 1 for x in rows) else 0 if len(rows) == 1 and rows[0]['quantity'] > i else None
    if at is None or len(codes) > 1:
        order.slot, order.op = ('which' if len(rows) > 1 and not codes else 'order'), op
    elif codes:
        if len(order.lines(rows[at]['code'])) > 1:
            order.slot = 'order'
        else:
            _swap(order, rows[at]['code'], codes[0], 1, recipe)
    else:
        order.change(at, op)


def _owners(marked, values, numbers, count):
    """The number that belongs to each named drink («два латте», «латте два»)."""
    tokens = re.findall(r'\bz[cn]\b', marked)
    out, kept, k = [None] * count, [], 0
    for tok in tokens:
        if tok == 'zn':
            kept.append(None if numbers[k][1] else numbers[k][0])
            k += 1
        else:
            kept.append('drink')
    kept = [x for x in kept if x is not None]
    where = [i for i, x in enumerate(kept) if x == 'drink']
    used = set()
    for side in (-1, 1):
        for j, i in enumerate(where):
            t = i + side
            if out[j] is None and 0 <= t < len(kept) and kept[t] != 'drink' and t not in used:
                out[j] = kept[t]
                used.add(t)
    return out if len(used) == len(values) else None


def _swap(order, old, new, n, recipe):
    here = order.lines(old)
    if len(here) != 1:
        order.bad = True
        return
    line = order.rows[here[0]]
    mods = [m for m in line['modifiers'] if m in order.catalog.items[new]['allowed_modifiers'] and not m.startswith('no_')]
    if n and n < line['quantity']:
        order.rows[here[0]] = order.price(old, line['quantity'] - n, line['modifiers'])
        made = order.price(new, n, mods)
        order.rows.append(made)
        at = len(order.rows) - 1
    else:
        made = order.price(new, n or line['quantity'], mods)
        order.rows[here[0]] = made
        at = here[0]
    if made and recipe:
        order.rows[at] = _apply_recipe(order.catalog, made, recipe, replace=True)
    if order.rows[at] is None:
        order.bad = True
        order.rows.pop(at)


# ------------------------------------------------------------------- one text
def read(text, view, prior=None):
    """What the guest's text changes in the live step(s).

    view: {'catalog', 'now', 'order': {'cart','pickup'}|None, 'table': {'guests','starts_at'}|None}.
    prior: the open change this text may answer.
    -> {'set': {...}} exact new values; {'slot': name, ...} one open point;
       {'keep': True} the guest keeps the shown version; None: not an edit."""
    if not isinstance(text, str) or not text.strip() or len(text) > 400:
        return None
    order_view, table = view.get('order'), view.get('table')
    if not order_view and not table:
        return None
    slot = (prior or {}).get('slot')
    question = any(m in text for m in _QUESTION_MARKS)
    facts = question and bool(_FACT_WORDS.search(norm(text)))
    # «минут на 10 позже» is «на 10 минут позже».
    plain = re.sub(r'\b(минут\w*)\s+на\s+(\d{1,3}|' + _ALT(_NUM) + r')\b', r'на \2 \1', _low(text))
    # «Через 10» is ten minutes (the usual form); «через 2» may be hours: asked.
    plain = re.sub(r'\bчерез\s+(\d{1,3}|' + _ALT(_NUM) + r')\b(?!\s*(?:минут|мин\b|час|ден|дн|сут|недел|[:.]\d))',
                   lambda m: ('через ' + m[1] + ' минут') if (int(m[1]) if m[1].isdigit() else _NUM[m[1]]) >= 5 else 'время', plain)
    if slot in {'time', 'target'} and re.fullmatch(r'(?:лучше|давайте|пусть)?\s*(?:\d{1,2}|' + _ALT(_HOURS) + r')(?:\s+час\w*)?(?:\s+(?:утра|дня|вечера|ночи))?\s*[.!]*', plain):
        plain = 'в ' + re.sub(r'^(?:лучше|давайте|пусть)\s*', '', plain)
    order = _Order(view['catalog'], order_view['cart']) if order_view else None
    times = {'order': [], 'table': [], None: []}
    guests, plus, slots, answered = [], 0, [], False
    also = set()
    weak = []          # clauses with an edit word and something this code cannot read
    if slot == 'target':
        chosen = _target_answer(norm(text))
        if chosen:
            return _target_set(prior, chosen)
    if slot == 'which' and order:
        chosen = _which_answer(norm(text), order)
        if chosen is not None:
            order.slot = None
            for i in sorted(chosen, reverse=True):
                order.change(i, prior['op'])
            answered = True
            plain = ''
    scope = None
    for clause in re.split(r'[.!?;,…]+(?=\s|$)|\n|\s[—–-]\s|(?=\s+а\s+(?:столик|стол|заказ|напитки)\b)', plain):
        clause = clause.strip()
        if not clause:
            continue
        marked, found = _take_times(clause)
        marked = re.sub(r'[^\w]+', ' ', marked).strip()
        words = set(marked.split())
        here = 'table' if words & _TABLE_WORDS or 'заявки' in words else 'order' if words & (_ORDER_WORDS | {'заказ', 'напиток'}) else scope
        if order and here is None and drink_spans(marked):
            here = 'order'
        scope = here
        if here and not found and set(marked.split()) <= _ALSO:
            also.add(here)          # «столик на 19:00, заказ тоже», «и заказ, и столик на 19:00»
            continue
        party = None
        if table:
            marked, party = _take_people(marked)
        if order and table and found:
            marked = _PLACE.sub(' ', marked)        # «второе на 19:00»: asked which step
        marked, recipe = _recipe(marked) if order else (marked, [])
        before = (copy.deepcopy(order.rows), order.slot, order.bad) if order else None
        vague_people = bool(table and (_VAGUE_PEOPLE.search(marked) or (party and re.search(r'\b(?:ребен|дет[ьия])', marked))))
        if vague_people:
            party = None
        residual = marked
        if order and here != 'table':
            residual = _items(order, marked, marked, recipe, prior)
            if not table and slot == 'guests':
                residual = marked
        elif table:
            residual, numbers = _numbers(marked)
            free = [n for n, neg in numbers if not neg]
            if free and not party:
                party = [(free[0], False)] if len(free) == 1 and (slot == 'guests' or _STRONG.search(marked)) else None
                if party is None:
                    residual += ' zunknown'
        unknown = [w for w in residual.split() if not _KNOWN.fullmatch(w)]
        vague = [name for name, rule in _VAGUE if rule.search(residual)]
        vague_words = re.sub('|'.join('(?:' + rule.pattern + ')' for _, rule in _VAGUE), ' ', residual) if vague else residual
        unknown = [w for w in vague_words.split() if not _KNOWN.fullmatch(w) and not re.fullmatch(r'друг\w*|какой\w*', w)]
        strong = bool(_STRONG.search(residual))
        if vague_people:
            slots.append('guests')
            continue
        read_any = bool([1 for _, neg in found if not neg] or party or (order and before and (before[0] != order.rows or before[1] != order.slot)))
        if unknown or (facts and not strong) or (order and order.bad and not before[2]):
            if order:
                order.rows, order.slot, order.bad = before
            if read_any and strong and not question:
                weak.append((found, party))
            continue
        for spec, negative in found:
            if not negative:
                times[here].append(spec)
        for n, add in party or []:
            if add:
                plus += n
            else:
                guests.append(n)
        if not read_any and vague and (strong or not question or 'zt' not in residual):
            names = [v for v in vague if (v not in {'syrup', 'milk', 'quantity'} or order)]
            if table and not order and 'quantity' in vague:
                names = ['guests']
            slots += names[:1]
        elif not read_any and re.search(r'\b(?:помен\w*|измен\w*|исправ\w*|замен\w*)\b', residual) and words & (_TABLE_WORDS | _ORDER_WORDS | {'заказ'}):
            slots.append('table' if here == 'table' else 'order')
    if len(also) == 1 and not times[next(iter(also))]:
        goal = next(iter(also))
        times[goal] = list(times['table' if goal == 'order' else 'order'])
    out = {}
    unsure = False
    if weak and not any(times.values()) and not guests and not plus and not slots and (order is None or order.key() == order.before):
        # A clear edit word beside words this code does not know: ask about the value.
        unsure = True
        for found, party in weak:
            times[None] += [s for s, neg in found if not neg]
            guests += [n for n, add in party or [] if not add]
    now = view['now']
    steps = {'order': _dt(order_view['pickup']) if order_view else None, 'table': _dt(table['starts_at']) if table else None}
    live = [k for k in ('order', 'table') if (order_view if k == 'order' else table)]
    for target in ('order', 'table', None):
        specs = times[target]
        if not specs:
            continue
        if target and target not in live:
            continue
        goals = [target] if target else live
        if not target and len(live) == 2 and times['order'] and not times['table']:
            goals = ['table']
        elif not target and len(live) == 2 and times['table'] and not times['order']:
            goals = ['order']
        values = {}
        for goal in goals:
            kept = [s for s in specs if not _same(_resolve([s], steps[goal], now), steps[goal])] if len(specs) > 1 else specs
            when = _resolve(kept, steps[goal], now) if kept else steps[goal]
            values[goal] = when
        if any(v is None for v in values.values()):
            slots.insert(0, 'time')
            continue
        values = {k: v for k, v in values.items() if not _same(v, steps[k])}
        if not values:
            answered = True
            continue
        if len(goals) == 2:
            return {'slot': 'target', 'times': {k: v.isoformat() for k, v in values.items()}}
        goal, when = next(iter(values.items()))
        out['pickup' if goal == 'order' else 'starts_at'] = when.isoformat()
    if table:
        if len(set(guests)) > 1 and table['guests'] in guests:
            guests = [g for g in guests if g != table['guests']]
        if len(set(guests)) > 1:
            slots.insert(0, 'guests')
        elif guests or plus:
            total = (guests[0] if guests else table['guests']) + plus
            if not 1 <= total <= 20:
                slots.insert(0, 'guests')
            elif total != table['guests']:
                out['guests'] = total
            else:
                answered = True
    if order:
        if order.slot:
            slots.insert(0, order.slot)
        elif order.key() != order.before:
            if sum(x['quantity'] for x in order.rows) > 40 or len(order.rows) > 20:
                slots.insert(0, 'quantity')
            else:
                out['cart'] = order.cart()
    done = {'time' if k in {'pickup', 'starts_at'} else 'guests' if k == 'guests' else 'cart' for k in out}
    slots = [s for s in slots if not (s in {'time', 'day'} and 'time' in done) and not (s == 'guests' and 'guests' in done)
             and not (s in {'quantity', 'syrup', 'milk'} and 'cart' in done)]
    if out and not slots:
        return {'set': out, 'unsure': True} if unsure else {'set': out}
    if slots:
        value = {'slot': slots[0]}
        if out:
            value['set'] = out
        if slots[0] == 'which':
            value['op'] = order.op
        return value
    if _KEEP.search(norm(text)) or (answered and slot != 'which'):
        return {'keep': True}
    return None


def _same(a, b):
    return a is not None and b is not None and a.replace(second=0, microsecond=0) == b.replace(second=0, microsecond=0)


def _take_people(marked):
    found = []

    def take(m):
        g = m.groupdict()
        word = g['n']
        n = _PEOPLE_WORDS.get(word) or _NUM.get(word) or (int(word) if word.isdigit() else None)
        before = marked[:m.start()]
        if not re.search(r'\bне\s*$', before):
            found.append((n, bool(g.get('plus'))))
        return ' zp '
    for rule in _PEOPLE:
        marked = rule.sub(take, marked)
    return marked, found or None


def _target_answer(low):
    words = set(low.split())
    if words & {'оба', 'обе', 'все', 'вместе', 'обоих'} or {'то', 'другое'} <= words or (words & _TABLE_WORDS and words & _ORDER_WORDS):
        return ('order', 'table')
    if words & _TABLE_WORDS:
        return ('table',)
    if words & (_ORDER_WORDS | {'кофе', 'напиток'}):
        return ('order',)
    return None


def _target_set(prior, chosen):
    times = prior.get('times') or {}
    out = {'pickup' if k == 'order' else 'starts_at': times[k] for k in chosen if k in times}
    return {'set': out} if out else None


def answer_target(change, text):
    """«Оба», «столик» to «заказ, столик или и то и другое?» -> the exact change."""
    chosen = _target_answer(norm(text)) if change.get('slot') == 'target' else None
    return _target_set(change, chosen) if chosen else None


def _which_answer(low, order):
    words = low.split()
    if len(words) > 8:
        return None
    if _SCOPE_ALL.search(low):
        return list(range(len(order.rows)))
    codes = {c for _, _, c in drink_spans(low)}
    here = [i for i, x in enumerate(order.rows) if x['code'] in codes]
    if codes and len(here) == len(codes):
        return here
    for i, stem in enumerate(('перв', 'втор', 'трет')):
        if any(w.startswith(stem) for w in words) and i < len(order.rows):
            return [i]
    return None


# ------------------------------------------------------------- words to guests
def _names(op, rows):
    from .paradnaya import MOD_NAMES
    out = []
    for x in rows:
        mods = [MOD_NAMES.get(m, m) for m in x.get('modifiers') or []]
        name = op.catalog.items[x['code']]['name'].lower()
        out.append(name + (' (' + ', '.join(mods) + ')' if mods else '') + (' × ' + str(x['quantity']) if x['quantity'] > 1 else ''))
    return ', '.join(out)


def described(op, view, change):
    """«время 19:00 вместо 18:00, 3 гостя вместо 2» from stored values only."""
    parts = []
    values = change.get('set') or {}
    for field, step, label in (('pickup', 'order', 'время заказа'), ('starts_at', 'table', 'время столика')):
        if field not in values or not view.get(step):
            continue
        new, old = _dt(values[field]), _dt(view[step]['pickup' if step == 'order' else 'starts_at'])
        both = view.get('order') and view.get('table')
        day = old is None or new.astimezone(ZONE).date() != old.astimezone(ZONE).date()
        show = _stamp if day else _clock_text
        parts.append((label if both else 'время') + ' ' + show(new) + (' вместо ' + show(old) if old else ''))
    if 'guests' in values and view.get('table'):
        parts.append(count_ru(values['guests'], 'гость') + ' вместо ' + str(view['table']['guests']))
    if 'cart' in values:
        parts.append('состав — ' + _names(op, values['cart']))
    return ', '.join(parts)


def question(op, view, change, again=False):
    """The one precise question of a vague edit. No old summary, no button."""
    slot = change['slot']
    order, table = view.get('order'), view.get('table')
    step = order if order and not (table and slot in {'guests', 'day', 'table'}) else None
    none = ' Пока ничего не отправляла.' if not again else ' Если менять не нужно, напишите «оставьте как есть».'
    if slot in {'time', 'day'}:
        old = _dt(order['pickup']) if step else _dt(table['starts_at'])
        what = 'заказ' if step else 'столик'
        now = (' Сейчас стоит ' + _stamp(old) + '.') if old else ''
        if slot == 'day':
            return 'На какую дату перенести ' + what + '?' + now + none
        return ('На какое время перенести ' + what + '?' if old else 'К какому времени приготовить заказ?') + now + none
    if slot == 'guests':
        return 'Сколько вас будет всего?' + ' Сейчас в заявке ' + count_ru(table['guests'], 'гость') + '.' + none
    if slot == 'target':
        when = _dt(next(iter(change['times'].values())))
        return 'Перенести на ' + _clock_text(when) + ' заказ, столик или и то и другое?' + none
    if slot == 'table':
        return 'Что поменять в заявке на столик: дату, время или число гостей?' + none
    cart = _names(op, order['cart'])
    if slot == 'quantity':
        return 'Сколько напитков сделать?' + ' Сейчас: ' + cart + '.' + none
    if slot == 'which':
        return 'К какому напитку это относится? В заказе: ' + cart + '.' + none
    if slot == 'syrup':
        from .paradnaya import MOD_NAMES
        names = [MOD_NAMES.get(m, m) for m in op.catalog.items[order['cart'][0]['code']]['allowed_modifiers'] if m.startswith('syrup:')]
        return ('Какой сироп добавить? Есть: ' + ', '.join(names) + '.' if names else 'Что изменить в рецепте?') + none
    if slot == 'milk':
        return 'На каком молоке приготовить — обычном или овсяном?' + none
    if slot == 'empty':
        return 'Кроме этого, в заказе ничего нет. Не отправлять его?'
    return 'Что именно изменить в заказе? Сейчас: ' + cart + '.' + none


# ------------------------------------------------------------------ the state
def view_of(op, customer, state=None):
    """The live order and/or table step as plain values, from stored records."""
    state = state if state is not None else op.store.get_session(customer)
    step = op._live_step(state)
    if step is None or step[0] not in {'checkout_quote', 'booking_quote'}:
        return None
    order = {'cart': [{'code': x['code'], 'quantity': x['quantity'], 'modifiers': list(x['modifiers'])} for x in state['cart']],
             'pickup': state.get('requested_pickup_at')} if step[0] == 'checkout_quote' else None
    table = None
    if step[0] == 'booking_quote' or op.dialogue.side_booking(customer, state):
        row = op.dialogue._booking_row(customer, state['booking_key'])
        if row is not None:
            table = {'guests': row['guests'], 'starts_at': row['starts_at']}
    if not order and not table:
        return None
    return {'catalog': op.catalog, 'now': datetime.fromtimestamp(op._written_at(), timezone.utc), 'key': step[1], 'order': order, 'table': table}


def current(op, state):
    """The open change of the live step; it ends together with that step."""
    step, value = op._live_step(state), state.get('open_change')
    return value if step and isinstance(value, dict) and value.get('key') == step[1] else None


def store(op, customer, value):
    state = op.store.get_session(customer)
    if state.get('open_change') == value:
        return
    if value is None:
        state.pop('open_change', None)
    else:
        state['open_change'] = value
    op.store.save_session(customer, state, expected_version=state['version'])


_FIELDS = {'time': {'pickup', 'starts_at'}, 'day': {'pickup', 'starts_at'}, 'target': {'pickup', 'starts_at'}, 'guests': {'guests'},
           'table': {'guests', 'starts_at'}, 'order': {'cart', 'pickup'}}


def merge(old, new):
    """A later edit completes the earlier one: the same field is replaced, a question
    that the new words do not answer stays open."""
    if not old:
        return new
    values = {**(old.get('set') or {}), **(new.get('set') or {})}
    value = {**new, 'set': values} if values else dict(new)
    slot = old.get('slot')
    if slot and not new.get('slot') and not _FIELDS.get(slot, {'cart'}) & set(new.get('set') or {}):
        value.update({k: old[k] for k in ('slot', 'op', 'times') if k in old})
    return value


_REFUSED = re.compile(r'\bне\s+(?:могу|можем|смогу|сможем|успе\w*|получится|выйдет|подойдет)\b|\b(?:нельзя|невозможно|к\s+сожалению)\b|\bнет\s+в\s+меню\b')


def refused(reply):
    """The reply itself says that the wish cannot be met («за 5 минут обещать не могу»):
    code does not overrule it."""
    return bool(_REFUSED.search(norm(reply)))


def missed(op, view, before, text, prior=None):
    """The part of the guest's edit that this turn left undone, else None.

    before: the view when the guest wrote the text. A field the model changed is
    the model's; a step that appeared in this very turn is not compared."""
    found = read(text, before, prior)
    if not found or found.get('keep'):
        return found
    same = {'pickup': view['order'] and before['order'] and view['order']['pickup'] == before['order']['pickup'],
            'cart': view['order'] and before['order'] and _cart_key(view['order']['cart']) == _cart_key(before['order']['cart']),
            'starts_at': view['table'] and before['table'] and view['table']['starts_at'] == before['table']['starts_at'],
            'guests': view['table'] and before['table'] and view['table']['guests'] == before['table']['guests']}
    untouched = all(v for k, v in same.items() if (before['order'] if k in {'pickup', 'cart'} else before['table'])) and bool(view['table']) == bool(before['table'])
    found = dict(found)
    if found.get('set'):
        found['set'] = {k: v for k, v in found['set'].items() if same[k]}
        if not found['set']:
            found.pop('set')
    if found.get('slot') and not untouched:
        found.pop('slot')
    return found if found.get('set') or found.get('slot') else None


def _cart_key(cart):
    return sorted((x['code'], x['quantity'], sorted(x['modifiers'])) for x in cart)


def apply(op, customer, change, view=None):
    """Prepare the summary with the guest's change. Registers nothing; the old
    summary and its button stop working. -> True when the steps were renewed.
    view: the step of the guest's text when a refused plan has already ended it."""
    from .paradnaya_state import propose_side, sync_cart
    values = change.get('set') or {}
    state = op.store.get_session(customer)
    view = view or view_of(op, customer, state)
    if view is None or not values:
        return False
    if view['order'] and {'cart', 'pickup'} & set(values):
        proposed = copy.deepcopy(state)
        if 'cart' in values:
            proposed['cart'] = op._validated_cart([op.catalog.price_line(x['code'], x['quantity'], x['modifiers']) for x in values['cart']])
            proposed = sync_cart(proposed)
            op._trace['effects'].append('cart:modify')
        if 'pickup' in values:
            when = op.store._requested_pickup(values['pickup'])
            proposed['requested_pickup_at'] = when
            proposed['pickup_provenance'] = {'value': when, 'generation': state.get('conversation_generation', 0),
                'source_turn': str(getattr(op, 'current_turn_id', None) or state.get('dialogue_state', {}).get('current_turn') or 'current')}
            op._trace['effects'].append('pickup:set')
        proposed.pop('open_change', None)
        op.store.save_plan_with_quote(customer, proposed, state['version'], None, force_new=True)
        op._trace['effects'].append('quote:prepare')
    if view['table'] and {'guests', 'starts_at'} & set(values):
        state = op.store.get_session(customer)
        form = dict(state.get('booking_form') or {})
        form['guests'] = values.get('guests', view['table']['guests'])
        form['starts_at'] = values.get('starts_at', view['table']['starts_at'])
        key = op.store.prepare_booking(customer, form['guests'], form['starts_at'], form.get('notes', ''), force_new=True)
        state = op.store.get_session(customer)
        state['booking_form'], state['booking_key'] = form, key
        state.pop('open_change', None)
        if view['order']:
            state = propose_side(state, 'booking_quote', {'booking_key': key})
        else:
            state['last_action'] = 'booking_quote'
        op.store.save_session(customer, state, expected_version=state['version'])
        if not view['order']:
            op.store.propose_pending_action(customer, 'booking_quote', {'booking_key': key},
                prepared_receipt={'turn_id': str(getattr(op, 'current_turn_id', None) or 'current')})
        op._trace['effects'].append('booking:prepare')
    op._trace['open_change'] = {'applied': sorted(values)}
    return True
