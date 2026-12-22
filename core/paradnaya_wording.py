"""Shared wording for «Парадная».

One place for: explicit takeaway words of the guest, Russian plurals, the
ready/address lines that say «самовывоз» only for an explicit takeaway,
deterministic phrase variants (data/phrase_variants.ru.json) and the
«ты бот?» answer pool (data/identity_pool.ru.json).

Texts only: nothing here commits a cart, an order, a booking or consent.
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / 'data'
VARIANTS_PATH = DATA / 'phrase_variants.ru.json'
IDENTITY_PATH = DATA / 'identity_pool.ru.json'

IDENTITY_KINDS = ('is_bot', 'is_human', 'who_made', 'which_model', 'name', 'memory')

# First variant of each key: what prod says if the data file is missing or broken.
_FALLBACK = {
    'not_registered': 'Заказ ещё не оформлен — напитки пока в корзине.',
    'offer_add_q': 'Добавить в корзину?',
    'send_order_q': 'Отправить заказ?',
    'table_request_q': 'Отправить заявку на столик?',
    'start_cart_notice': 'В корзине остались напитки. Можно уточнить состав или перейти к оформлению.',
    'added_to_cart': 'Добавлено. Текущая корзина:',
    'ready_time_note': 'Желаемое время — {stamp} по Петербургу; подтверждает кофейня.',
    'double_send': 'Вижу, сообщение пришло дважды — ответила выше 🙂',
}

# ---------------------------------------------------------------------------
# explicit takeaway words of the guest.
# ---------------------------------------------------------------------------
_W = r'[^\W\d_]'
_B, _E = r'(?<!' + _W + r')', r'(?!' + _W + r')'
TAKEAWAY_RE = re.compile(
    _B + r'(?:с\s+собой|на\s*вынос|заберу|заберём|заберем|забрать|забегу|забежим|самовывоз' + _W + r'*)' + _E,
    re.IGNORECASE)
# Anywhere in the message: the guest wants to sit -> never takeaway.
_DINE_IN = re.compile(_B + r'(?:посид' + _W + r'*|столик' + _W + r'*|за\s+стол(?:ом)?|в\s+зале)' + _E)
# Quoted text (often the bot's own words) is not the guest's choice.
_QUOTED = re.compile(r'«[^»]*»?|"[^"]*"?|“[^”]*”?|„[^“”]*[“”]?')
_SENTENCE_END = re.compile(r'[.!?\n…]')
_CLAUSE_END = re.compile(r'[,.;:!?\n()…—–]|\s-\s|\s(?:а|но|или|либо)\s')
_NEG = re.compile(_B + r'(?:не|нет|без|ни|никак)' + _E)
_ASK = re.compile(_B + r'(?:есть\s+ли|можно\s+ли|бывает\s+ли|делаете\s+ли|что\s+значит|что\s+такое|что\s+за|'
                  r'как\s+работает|у\s+вас\s+есть|есть\s+у\s+вас)' + _E)
# What may follow «заберу/забрать»: nothing, time/manner, a pronoun or a drink/order word.
_PICK_UP = re.compile(_B + r'(?:заберу|заберем|забрать)' + _E)
_FOLLOW_OK = frozenset(('через', 'в', 'во', 'к', 'ко', 'около', 'часам', 'часов', 'сразу', 'сам', 'сама', 'сами',
                        'сейчас', 'потом', 'позже', 'скоро', 'сегодня', 'завтра', 'утром', 'днем', 'вечером',
                        'по', 'на', 'и', 'пожалуйста', 'тогда', 'уже', 'лично', 'его', 'ее', 'их', 'все', 'оба',
                        'обе', 'минут', 'минуты', 'час', 'часа', 'полчаса'))
_DRINK = re.compile(r'^(?:заказ|напит|кофе|ча[йяюеи]|латте|капуч|раф|американо|эспрессо|какао|флэт|флет|матч|'
                    r'стакан|чашк|порци|позици|выпечк|круассан|десерт|лимонад|тоник|колд|айс|мокк|кортадо|'
                    r'глинтвейн|сироп|корзин|один|одну|два|две|три|четыре|пять)')


def _bounds(low, pos, rx):
    start = 0
    for c in rx.finditer(low, 0, pos):
        start = c.end()
    nxt = rx.search(low, pos)
    return start, (nxt.end() if nxt else len(low))


def _object_ok(low, end, clause_end):
    words = re.findall(_W + r'+|\d+', low[end:clause_end])
    if not words:
        return True
    first = words[0]
    if first == 'с':
        return len(words) > 1 and words[1] == 'собой'
    if first in _FOLLOW_OK or first.isdigit():
        return True
    return any(_DRINK.match(x) for x in words[:3])


def takeaway_words(text):
    """True only if the guest himself chose «с собой / на вынос / заберу / забегу / самовывоз».

    Not takeaway: a question about it («самовывоз?», «а можно с собой?», «что значит самовывоз»), a
    negation anywhere in the clause («не с собой», «с собой не надо», «забрать не получится»), quoted
    bot words, «заберу ребёнка/подругу» (an object that is not a drink or the order), and any message
    that also says «посидеть / столик / за столом / в зале»."""
    if not isinstance(text, str) or not text:
        return False
    low = _QUOTED.sub(' ', text.casefold().replace('ё', 'е'))
    if _DINE_IN.search(low):
        return False
    for m in TAKEAWAY_RE.finditer(low):
        s_start, s_end = _bounds(low, m.start(), _SENTENCE_END)
        sentence = low[s_start:s_end]
        if sentence.rstrip().endswith('?') or _ASK.search(sentence):
            continue
        c_start, c_end = _bounds(low, m.start(), _CLAUSE_END)
        if _NEG.search(low[c_start:c_end]):
            continue
        if _PICK_UP.fullmatch(m[0]) and not _object_ok(low, m.end(), c_end):
            continue
        return True
    return False


# ---------------------------------------------------------------------------
# plurals.
# ---------------------------------------------------------------------------
NOUN_FORMS = {
    'гость': ('гость', 'гостя', 'гостей'),
    'напиток': ('напиток', 'напитка', 'напитков'),
    'позиция': ('позиция', 'позиции', 'позиций'),
    'порция': ('порция', 'порции', 'порций'),
    'человек': ('человек', 'человека', 'человек'),
}


def _form(n, forms):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


def plural_ru(n, forms):
    """plural_ru(5, ('гость','гостя','гостей')) -> '5 гостей'."""
    return f'{int(n)} {_form(n, forms)}'


def count_ru(n, noun):
    """count_ru(2, 'напиток') -> '2 напитка'. noun in NOUN_FORMS."""
    forms = NOUN_FORMS.get(noun)
    if forms is None:
        if _strict():
            raise KeyError(noun)
        return f'{int(n)} {noun}'
    return plural_ru(n, forms)


# ---------------------------------------------------------------------------
# ready/address lines. Takeaway lines are byte-identical to the earlier templates (core/paradnaya.py,
# paradnaya_executor.py, paradnaya_render.py).
# ---------------------------------------------------------------------------
def _takeaway(visit_mode):
    return visit_mode == 'takeaway'


def ready_line(visit_mode, stamp):
    if _takeaway(visit_mode):
        return 'Желаемое время самовывоза: ' + stamp + ' по Петербургу; подтверждает кофейня.'
    return 'Приготовим к ' + stamp + ' по Петербургу; время подтверждает кофейня.'


def address_line(visit_mode, address):
    if _takeaway(visit_mode):
        return 'Самовывоз: ' + address + '.'
    return 'Адрес: ' + address + '.'


# ---------------------------------------------------------------------------
# phrase variants.
# ---------------------------------------------------------------------------
def _strict():
    """Missing keys raise in tests; prod falls back to the canonical first line."""
    flag = os.environ.get('KOFE_WORDING_STRICT', '').strip().lower()
    if flag in {'1', 'on', 'true', 'yes'}:
        return True
    if flag in {'0', 'off', 'false', 'no'}:
        return False
    return 'unittest' in sys.modules


_CACHE = {}


def _load(path):
    key = str(path)
    if key not in _CACHE:
        try:
            _CACHE[key] = json.loads(Path(path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            if _strict():
                raise
            _CACHE[key] = {}
    return _CACHE[key]


def reload():
    """Drop cached data files (tests, hot reload)."""
    _CACHE.clear()


def variants(key):
    """All variants of a key, the canonical one first."""
    data = _load(VARIANTS_PATH)
    lines = (data.get('variants') or {}).get(key) if isinstance(data, dict) else None
    if not lines:
        if key in _FALLBACK and not _strict():
            return (_FALLBACK[key],)
        raise KeyError(key)
    return tuple(lines)


def _index(seed, n):
    return int(hashlib.sha256(str(seed).encode('utf-8')).hexdigest(), 16) % n


def pick(key, *, seed, avoid=None, **fmt):
    """Deterministic variant: sha256(seed) % n; if it equals avoid (template or
    formatted text of the previous pick for this key) - the next one round-robin."""
    try:
        lines = variants(key)
    except KeyError:
        if _strict():
            raise
        return ''
    n = len(lines)
    i = _index(seed, n)
    # avoid may be several recent picks; never all of the variants.
    avoided = [avoid] if isinstance(avoid, str) else [x for x in (avoid or ()) if isinstance(x, str)]
    while len(set(avoided)) >= n and avoided:
        avoided = avoided[1:]
    if avoided and n > 1:
        for _ in range(n):
            if not set(avoided) & {lines[i], _format(lines[i], fmt, strict=False)}:
                break
            i = (i + 1) % n
    try:
        return _format(lines[i], fmt, strict=True)
    except (KeyError, IndexError, ValueError):
        if _strict():
            raise
        return _format(lines[0], fmt, strict=False)


class _Blank(dict):
    def __missing__(self, key):
        return ''


def _format(template, fmt, *, strict):
    if strict:
        return template.format(**fmt)
    try:
        return template.format_map(_Blank(fmt))
    except (IndexError, ValueError):
        return template


# ---------------------------------------------------------------------------
# «ты бот?» answers. "approved": true in the data file turns the pool on without any environment
# change; an unapproved file is shown only with an explicit KOFE_IDENTITY_POOL=on (tests, sandbox).
# ---------------------------------------------------------------------------
def _identity():
    data = _load(IDENTITY_PATH)
    return data if isinstance(data, dict) else {}


def identity_pool_enabled():
    if _identity().get('approved') is True:
        return True
    return os.environ.get('KOFE_IDENTITY_POOL', '').strip().lower() == 'on'


def identity_answer(kind, *, seed, used):
    """A pool answer for kind not in used; None if kind is unknown or the pool is exhausted."""
    if kind not in IDENTITY_KINDS:
        return None
    pool = (_identity().get('answers') or {}).get(kind) or []
    spent = set(used or ())
    left = [x for x in pool if isinstance(x, str) and x not in spent]
    if not left:
        return None
    return left[_index(seed, len(left))]


# ---------------------------------------------------------------------------
# the guest's question about the assistant and the joining of a pool answer with the rest of the
# reply. Pure text helpers; the renderer calls them in the verified mode only.
# ---------------------------------------------------------------------------
_YOU = r'(?:ты|вы)'
_ID_FILL = (r'(?:(?:а|не|же|ж|ли|или|точно|правда|реально|вообще|случайно|случаем|часом|там|тут|здесь|сам|сама|сами|что|чо|че|'
            r'это|типа|настоящ\w+|реальн\w+|жив\w+|прям|все|таки|ну|просто|какой|какая|то|хоть|разве|действительно|уверен\w*|обычн\w+) )'
            r'{0,4}')
_ID_BOT = (r'(?:(?:чат ?)?бот(?:ик|яра|ом)?|робот(?:ом)?|робат|нейросет(?:ь|ка|ью)|нейронк(?:а|ой)|автоответчик(?:ом)?|'
           r'програм(?:а|ой|ка)|искус\w+ интелект(?:ом)?)')
_ID_PERSON = r'(?:(?:чел[ао]век|чилавек|человк|чел)(?:ом)?|люди|людьми)'
_ID_ALIVE = r'жив(?:ой|ая|ые)(?= (?:и|или|а|там|тут|вообще|ли) |(?: ли)? ?\?|$)'
_ID_GPT = (r'(?:(?:чат|chat) ?)?(?:гпт|gpt|джипити|жпт)\w*|клод|claude|гемини|джемини|gemini|дипсик|deepseek|гигачат|gigachat|алиса')
_ID_TALK = r'(?:обща|говор|перепис|разговар|болта)\w+'
_ID_ME = r'(?:тебя|тя|вас|(?:этого |такого |вашего )?бота)'
_ID_MAKE = r'(?:с?дела[лн]|созда[лнт]|разраб|написа[лн]|придума[лн]|запил|програм)\w*'


def _kinds_re(*patterns):
    return re.compile('|'.join(_B + '(?:' + p + ')' + _E for p in patterns))


_ID_PATTERNS = (
    ('which_model', _kinds_re(
        r'(?:как(?:ая|ую|ой)|что за|чья) (?:(?:ты|вы|это|там|тут|у тебя|у вас|языков\w+) ){0,2}(?:модел\w*|нейросет\w*|нейронк\w*)'
        r'(?! (?:кофе|машин|апарат|у кофе)\w*)',
        _YOU + ' ' + _ID_FILL + '(?:' + _ID_GPT + ')', r'это ' + _ID_FILL + '(?:' + _ID_GPT + ')',
        r'на (?:чем|базе чего) ты (?:работа|сдела|постро|основа)\w*')),
    ('who_made', _kinds_re(
        r'кто (?:же |вообще |это )?' + _ID_ME + r' (?:вообще |так )?' + _ID_MAKE,
        r'кто (?:же |вообще )?' + _ID_MAKE + ' ' + _ID_ME,
        r'кто (?:твой|ваш|твои|ваши|у тебя) (?:созда|разраб|програм|автор)\w*', r'кто (?:создатель|разработчик)(?: бота)?',
        r'кем ' + _YOU + ' ' + _ID_MAKE, r'чья ты (?:разработка|програма)')),
    ('name', _kinds_re(
        r'как (?:же )?(?:тебя|тя|вас) (?:там |хоть |вообще )?(?:з[оа]вут|зват\w?|величать|кличут)',
        r'(?:тебя|вас) как (?:з[оа]вут|звать)', r'(?:твое|ваше) имя', r'имя (?:твое|ваше|у тебя)',
        r'у (?:тебя|вас) есть имя', r'как к (?:тебе|вам) обра[щш]аться')),
    ('memory', _kinds_re(
        r'(?:по|запо)мн(?:ишь|ите|ил|ила|и) (?:ли )?(?:ты |вы )?(?:хоть |вообще |еще )?(?:меня|наш разговор|нашу переписку)',
        r'меня (?:(?:ты|вы|хоть|вообще|еще|ли|не|потом|завтра) ){0,3}(?:(?:по|запо)мн(?:ишь|ите|ил|ила)|запоминае(?:шь|те)|забуде(?:шь|те))',
        r'у (?:тебя|вас) есть память')),
    ('is_human', _kinds_re(
        _YOU + ' ' + _ID_FILL + _ID_PERSON, _YOU + ' ' + _ID_FILL + _ID_ALIVE,
        _YOU + ' ' + _ID_FILL + _ID_BOT + ' или ' + _ID_FILL + _ID_PERSON,
        _ID_PERSON + r' (?:ли |что ли |чтоли )?' + _YOU + r'(?= ?\?|$| (?:и|или|а) )', r'жив(?:ой|ая) (?:ли )?' + _YOU + r'(?= ?\?|$)',
        r'(?:это|тут|здесь|мне) (?:отвечает |пишет |говорит )?(?:(?:жив|настоящ|реальн)\w+ )' + _ID_PERSON,
        r'(?:это|тут|здесь|мне) (?:отвечает|пишет|говорит) ' + _ID_PERSON,
        r'с (?:(?:жив|настоящ|реальн)\w+ )?' + _ID_PERSON + r' (?:ли )?(?:я )?(?:сейчас )?' + _ID_TALK,
        _ID_TALK + r' (?:я )?(?:сейчас )?с (?:(?:жив|настоящ|реальн)\w+ )?' + _ID_PERSON)),
    ('is_bot', _kinds_re(
        _YOU + ' ' + _ID_FILL + _ID_BOT, _ID_BOT + r' (?:ли |что ли |чтоли )?' + _YOU + r'(?= ?\?|$| (?:и|или|а) )',
        r'(?:это|тут|здесь|мне) ' + _ID_FILL + r'(?:отвечает |пишет |говорит )?' + _ID_BOT + r'(?= ?\?|$| (?:и|или|а|что|отвечает|пишет) | (?:отвечает|пишет) ?\?)',
        r'с ' + _ID_BOT + r' (?:ли )?(?:я )?(?:сейчас )?' + _ID_TALK, _ID_TALK + r' (?:я )?(?:сейчас )?с ' + _ID_BOT)),
)
# «бот?», «бот чтоли» — only as the message's own first question.
_ID_BARE = re.compile(r'^(?:(?:а|и|э|это|или|ало|погоди|стой|так|ой|слушай) )*(?:((?:(?:живой|настоящий) )?' + _ID_PERSON + r'|живой|живая)|(' + _ID_BOT + r'))'
                      r'(?: (?:что ли|чтоли|чтоль|штоли|да|ли))? ?(?:\?|$)')
_ID_WHO = _kinds_re(r'кто ' + _YOU + r'(?: (?:так(?:ой|ая|ие)|вообще))*(?= ?\?|$| (?:и|или|а) )', _YOU + r' (?:вообще |вобще )?кто(?= ?\?|$| так)',
                    r'с кем (?:это )?(?:я |мы )?(?:сейчас |вообще )?' + _ID_TALK)


def _guest_words(text):
    """Lower case, ё→е, «боооот» → «бот», punctuation → space («?» stays)."""
    low = str(text if isinstance(text, str) else '').casefold().replace('ё', 'е')
    low = re.sub(_B + r'(?:ии|ai)' + _E, 'нейросеть', low)
    low = re.sub(r'([^\W\d_])\1+', r'\1', low)
    return ' '.join(re.sub(r'[^\w?]+', ' ', low).replace('?', ' ? ').split()).replace(' ?', '?')


def identity_kind(text):
    """The kind of the guest's question about the assistant, None if there is none.

    A net for a turn where the model did not set about_bot. It reads only the
    guest's words and decides only which honest phrase is shown."""
    low = _guest_words(text)
    found = [(m.start(), n, kind) for n, (kind, rx) in enumerate(_ID_PATTERNS) for m in (rx.search(low),) if m]
    if found:
        kind = min(found)[2]
        # «ты бот или человек?»: «Нет, я не человек» answers both halves.
        return 'is_human' if kind == 'is_bot' and any(x[2] == 'is_human' for x in found) else kind
    bare = _ID_BARE.search(low)
    return None if bare is None else 'is_human' if bare[1] else 'is_bot'


def about_self(text):
    """The guest asks who or what answers here (wider than identity_kind: «кто ты?»)."""
    return identity_kind(text) is not None or bool(_ID_WHO.search(_guest_words(text)))


# A sentence of the reply about the assistant itself. Words that also serve an
# order («человек», «имя», «сделала», «помню») count only with the assistant as
# their subject: «Столик на двух человек», «Сделала латте» are not about it.
_SELF_TALK = re.compile(_B + r'(?:(?:чат-?)?бот(?:ом|а)?|ии|нейросет\w*|нейронк\w*|искусственн\w*\s+интеллект\w*|робот\w*|'
                        r'помощни(?:к|ком|ца|цей)|ассистент\w*|языков\w+\s+модел\w*|gpt|гпт|chatgpt|openai|claude|anthropic|gemini|llm|'
                        r'разработ(?:чик\w*|ал\w*|ан\w*)|живой\s+человек|(?:не|я)\s+(?:\w+\s+)?(?:человек|живой|живая)|'
                        r'(?:меня|бота)\s+(?:\w+\s+)?(?:с?делал\w*|создал\w*|запустил\w*)|(?:с?делал\w*|создал\w*)\s+меня|'
                        r'меня\s+(?:\w+\s+)?зовут|(?:зовут|звать)\s+меня|(?:мо[её]|собственного|личного)\s+(?:имя|имени)|'
                        r'имени\s+(?:у\s+меня\s+)?нет|о\s+себе|технически\w*\s+подробност\w*)' + _E, re.I)
_SELF_MEMORY = re.compile(_B + r'(?:помню|помнить|запомн\w*|запомина\w*)' + _E + r'|' + _B + r'(?:со)?храни\w*\s+(?:их|его|истори|переписк|разговор|сообщен)|'
                          + _B + r'(?:разговор|переписк|диалог)(?:а|е|у|ом|и|ой)?' + _E, re.I)
# Facts of the order inside such a sentence: it stays whole rather than lose them.
_ORDER_FACT = re.compile(r'\d|₽|' + _B + r'(?:добавил\w*|убрал\w*|заменил\w*|записал\w*|корзин\w*|столик\w*|на\s+(?:двоих|троих|четверых)|'
                         r'есть|нет\s+в\s+меню|стоит)' + _E, re.I)
_SENTENCES = re.compile(r'(?<=[.!?…🙂])\s+')


def _split(text):
    return [x for x in _SENTENCES.split((text or '').strip()) if x]


def is_self_talk(sentence, kind=None):
    """The sentence is about the assistant (kind='memory': also about its memory)."""
    return bool(_SELF_TALK.search(sentence) or kind == 'memory' and _SELF_MEMORY.search(sentence))


def without_self_talk(text, kind=None):
    """The reply without its own sentences about the assistant; order facts stay."""
    lines = []
    for line in (text or '').strip().split('\n'):
        kept = [x for x in _split(line) if not is_self_talk(x, kind) or _ORDER_FACT.search(x)]
        if kept or not line.strip():
            lines.append(' '.join(kept))
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def without_used(text, used):
    """The reply without pool sentences already said in this conversation
    (a model copying its own history after the pool is exhausted)."""
    spent = {s.casefold() for phrase in used or () if isinstance(phrase, str) for s in _split(phrase) if not s.endswith('?')}
    return ' '.join(x for x in _split(text) if x.casefold() not in spent) if spent else (text or '').strip()


def identity_join(answer, rest, *, ask=True):
    """Pool answer + the rest of the reply with one question in all: the pool's
    closing question goes last, and gives way to the reply's own question or
    to an open step (ask=False), so that «да» has one question to answer."""
    head = _split(answer)
    rest = (rest or '').strip()
    closing = []
    while len(head) > 1 and head[-1].endswith('?'):
        closing.insert(0, head.pop())
    if not ask or '?' in rest:
        closing = []
    return ' '.join(x for x in [' '.join(head), rest, ' '.join(closing)] if x)


__all__ = ['TAKEAWAY_RE', 'takeaway_words', 'plural_ru', 'count_ru', 'ready_line', 'address_line', 'pick',
           'variants', 'identity_answer', 'identity_pool_enabled', 'IDENTITY_KINDS', 'NOUN_FORMS', 'reload',
           'identity_kind', 'about_self', 'is_self_talk', 'without_self_talk', 'without_used', 'identity_join']
