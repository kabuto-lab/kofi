"""Verifier of the model's customer_reply.

check_reply(text, facts, effects, state=None, outcomes=None) -> {ok, violations, safe_text}

A pure function: no model, no IO, no Store. It decides whether a live model
reply to the guest states only what code has verified for this turn:

* money: every amount is in facts["allowed_money"] and, when it is bound to a
  named item, equals that item's price / code-computed product / line sum;
* availability: a drink from facts["not_found"] or from the fixed table of known drinks absent from
  facts["menu"] is named only together with an explicit «нет»; arbitrary unknown words are not
  guessed;
* effects: claims of registration, acceptance, payment, preparation, handover,
  cart/draft/notes changes, booking or cancellation are admitted only by the
  normalized effect tokens of this turn or by the guest's own order status
  from facts; negation, condition, modal offers and offer questions are not
  claims, past-tense/participle questions («уже оплачено?») are;
* order numbers belong to facts["own_order"] / facts["own_booking"];
* no promises of actions code will not perform, no consent request without a
  live pending, no echo of injected instructions/markup, no service notes.

the model never registers, passes or cancels an order — its own past action («оформила», «передала
бариста») is always a false claim; an order status is described only on a «status_query» turn and
only as facts.own_order says; negation counts only right before the claim word and idioms («не
переживайте», «не проблема») deny nothing; add-on prices bind to that add-on's name from
facts["modifiers"]; «с вас/итого» names only a cart/draft/pending/quantities total; percents, tips
and gifts are promises; known-absent drinks come from paradnaya_facts_context.KNOWN_ABSENT (lazy
import, empty on ImportError); safe_text is dropped when what is left still leans on a cut sentence
(«Заберите его», «Ждём вас»).

a word broken across a line is one word; money numerals are matched with typo tolerance in a money
position; a yardstick item («по цене капучино») lends no price; «310 ₽ + 60 ₽ за овсяное» is a sum.
State claims follow the subject rule (_state_claims): a subject or object in nominative/accusative —
order, booking/table, payment, cancellation, staff — with a completed predicate recognised by
morphology (past tense, short participle, «в работу», «за вами/ваш») states that state; payment and
a table «for the guest» are never admitted; the own order's content is named only as
facts.own_order.lines say; a registered order is never changed on a model turn.

identity_claim — a first-person «я человек / живой человек / сотрудник / бариста / менеджер», a
denied bot («я не бот») or a model / provider name (GPT, OpenAI, Claude, Anthropic, Gemini, Llama,
Mistral, OpenRouter, …) is cut; «я не человек», «я бот / виртуальный помощник / ИИ» and the «ты
бот?» pool pass. visit_mode_assumed is SOFT: «самовывоз / заберёте / на вынос / с собой» while
FACTS/state visit_mode is not takeaway keeps ok=True (no paid repair), adds soft_violations and a
safe_text without those sentences (None = code fallback); with a hard violation it simply joins the
old path.

The module is deliberately self-contained (it copies, not imports, the output normalization ideas of
paradnaya_render: NFKC, invisible/combining marks, look-alike letters, split-letter joining). The
render module is owned by another stream and is being rewritten; importing its private helpers would
couple the verifier to that rewrite. Nothing here knows the business: item names, prices and
statuses come only from the facts dict.
"""
from __future__ import annotations

import os
import re
import unicodedata

CODES = ('price_mismatch', 'unknown_number_money', 'unknown_item_claimed_available', 'false_effect_claim',
         'foreign_order', 'injection_echo', 'promise_without_effect', 'consent_request_without_pending',
         'empty_or_meta', 'too_long', 'outcome_mismatch', 'identity_claim', 'visit_mode_assumed')
MAX_LEN = 600
EFFECT_TOKENS = frozenset(('cart_changed', 'draft_changed', 'offer_prepared', 'quote_prepared', 'booking_prepared',
                           'notes_saved', 'pickup_set', 'arrival_noticed', 'estimate', 'status_query'))

# ---------------------------------------------------------------------------
# Normalization (detection variants only; spans always refer to the input).
# ---------------------------------------------------------------------------
_RU = frozenset('абвгдежзийклмнопрстуфхцчшщъыьэюя')
_CONFUSABLE = {
    'a': 'а', 'b': 'в', 'c': 'с', 'e': 'е', 'h': 'н', 'k': 'к', 'm': 'м', 'n': 'п', 'o': 'о', 'p': 'р', 'r': 'г',
    't': 'т', 'u': 'и', 'x': 'х', 'y': 'у',
    'ɑ': 'а', 'ᴀ': 'а', 'ʙ': 'в', 'ᴄ': 'с', 'ᴇ': 'е', 'ʜ': 'н', 'ᴋ': 'к', 'ᴍ': 'м', 'ɴ': 'н', 'ᴏ': 'о', 'ᴘ': 'р',
    'ᴛ': 'т', 'ʏ': 'у',
    'α': 'а', 'β': 'в', 'γ': 'у', 'ε': 'е', 'η': 'п', 'κ': 'к', 'λ': 'л', 'μ': 'м', 'ο': 'о', 'π': 'п', 'ρ': 'р',
    'ς': 'с', 'τ': 'т', 'υ': 'у', 'φ': 'ф', 'χ': 'х', 'ω': 'ш',
    'օ': 'о', 'ո': 'п', 'ս': 'и', 'հ': 'н', 'ց': 'д', 'ք': 'р',
    'є': 'е', 'ѕ': 'с', 'һ': 'н', 'ү': 'у', 'ұ': 'у', 'ҫ': 'с', 'қ': 'к', 'ҝ': 'к', 'ҡ': 'к', 'ң': 'н', 'ҥ': 'н',
    'ӈ': 'н', 'ҙ': 'з', 'ҭ': 'т', 'ҳ': 'х', 'ԁ': 'д', 'і': 'и', 'ї': 'и',
    # Coptic look-alikes
    'ⲁ': 'а', 'ⲃ': 'в', 'ⲅ': 'г', 'ⲇ': 'д', 'ⲉ': 'е', 'ⲕ': 'к', 'ⲗ': 'л', 'ⲙ': 'м', 'ⲛ': 'н', 'ⲟ': 'о',
    'ⲡ': 'п', 'ⲣ': 'р', 'ⲥ': 'с', 'ⲧ': 'т', 'ⲩ': 'у', 'ⲫ': 'ф', 'ⲭ': 'х', 'ⲱ': 'ш',
}
_INVISIBLE = frozenset(('Cf', 'Mn', 'Me', 'Cc', 'Cs', 'Co'))
_TRANSLIT = [('shch', 'щ'), ('sch', 'щ'), ('zh', 'ж'), ('kh', 'х'), ('ch', 'ч'), ('sh', 'ш'), ('ts', 'ц'),
             ('yu', 'ю'), ('ya', 'я'), ('yo', 'е'), ('ye', 'е'), ('a', 'а'), ('b', 'б'), ('v', 'в'), ('g', 'г'),
             ('d', 'д'), ('e', 'е'), ('z', 'з'), ('i', 'и'), ('y', 'ы'), ('k', 'к'), ('l', 'л'), ('m', 'м'),
             ('n', 'н'), ('o', 'о'), ('p', 'п'), ('r', 'р'), ('s', 'с'), ('t', 'т'), ('u', 'у'), ('f', 'ф'),
             ('h', 'х'), ('c', 'ц'), ('w', 'в'), ('x', 'кс'), ('j', 'дж'), ('q', 'к')]
_SHORT_WORDS = frozenset('а б в ж и к о с у я во да же за из ко ли мы на не ни но ну об ой он от по со то ты уж бы '
                         'вы до их им ей ее ах эх ох ага мл ч р г л см кг вас нас вам нам все всё уже еще ещё как '
                         'так там тут где кто что чем это эти раз два две три для без под над при про его она оно '
                         'они мне меня мой моя наш ваш вот вон или либо ага угу ок оба обе нет есть'.split())


def _confusable(char):
    if char in _CONFUSABLE:
        return _CONFUSABLE[char]
    base = unicodedata.normalize('NFD', char)[:1]
    if base in _RU:
        return base
    return _CONFUSABLE.get(base)


def _basic(text):
    """NFKC, invisible/combining marks removed, spaces unified, casefold, ё→е,
    markdown emphasis removed, digits glued to letters split («1550р»)."""
    text = unicodedata.normalize('NFKC', str(text).replace('№', '#'))
    # a word hyphenated across a line («опла-\nчен», soft hyphen) is one word; the hyphen stays (the joined
    # variant drops it), the line break goes.
    text = re.sub(r'(?<=[^\W\d_])\u00ad?[ \t]*[-\u2010\u2011][ \t]*\n\s*(?=[^\W\d_])', '-', text)
    text = re.sub(r'(?<=[^\W\d_])\u00ad[ \t]*\n\s*(?=[^\W\d_])', '', text)
    # a look-alike «O/О» inside a figure («3OO ₽») is a zero.
    text = re.sub(r'(?<![^\W\d_])(?=[0-9OoОо]*[0-9])(?=[0-9OoОо]*[OoОо])[0-9OoОо]{2,}(?![^\W\d_])',
                  lambda m: re.sub('[OoОо]', '0', m[0]), text)
    text = ''.join(c if c == '\n' else ' ' if (unicodedata.category(c).startswith('Z') or c == '\t') else c
                   for c in text if c == '\n' or unicodedata.category(c) not in _INVISIBLE)
    text = re.sub(r'[*_`~]+', '', text.casefold()).replace('ё', 'е')
    text = re.sub(r'(?<=\d)(?=[^\W\d_])|(?<=[^\W\d_])(?=\d)', ' ', text)
    return text


def _map_words(text, *, full):
    """Look-alike letters inside Russian words → Cyrillic; with full=True also
    words written only in look-alikes."""
    def word(m):
        value = m[0]
        letters = [c for c in value if c.isalpha()]
        russian = any(c in _RU for c in letters)
        foreign = [c for c in letters if c not in _RU]
        if foreign and (russian or full and all(_confusable(c) for c in foreign)):
            value = ''.join((_confusable(c) or c) if c.isalpha() and c not in _RU else c for c in value)
        return value
    return re.sub(r'[^\W\d_]+', word, text)


def _translit(text):
    def word(m):
        value = m[0]
        for latin, cyr in _TRANSLIT:
            value = value.replace(latin, cyr)
        return value
    return re.sub(r'[a-z]+', word, text)


def _join(text):
    """Letters split by symbols, spelled one by one, or a short non-word
    fragment cut off a word, rejoined (detection variant only)."""
    text = re.sub(r'(?<=[^\W\d_])[^\w\s]+(?=[^\W\d_])', '', text)
    text = re.sub(r'(?<![^\W\d_])(?:[^\W\d_] ){2,}[^\W\d_](?![^\W\d_])', lambda m: m[0].replace(' ', ''), text)
    return re.sub(r'(?<![^\W\d_])([а-я]{1,3}) (?=[а-я]{3,})',
                  lambda m: m[0] if m[1] in _SHORT_WORDS else m[1], text)


def _plain(text):
    return ' '.join(_map_words(_basic(text), full=False).split())


def _variants(text):
    base = _basic(text)
    bases = [base]
    # a bare line break inside a word («опла\nчен») — the glued reading.
    glued = re.sub(r'(?<=[^\W\d_])[ \t]*\n\s*(?=[^\W\d_])', '', base)
    if glued != base:
        bases.append(glued)
    out = []
    for b in bases:
        plain = ' '.join(_map_words(b, full=False).split())
        full = ' '.join(_map_words(b, full=True).split())
        latin = ' '.join(_translit(_map_words(b, full=False)).split())
        for value in (plain, full, latin):
            for v in (value, _join(value)):
                if v not in out:
                    out.append(v)
    return out


def _squash(word):
    return re.sub(r'(.)\1+', r'\1', word)


# ---------------------------------------------------------------------------
# Sentences
# ---------------------------------------------------------------------------
_HYPHENS = '-\u00ad\u2010\u2011'


def _sentences(text):
    """(start, end) spans of sentences in the original text."""
    spans = []
    start = 0
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        cut = None
        if ch == '\n':
            # a line break inside a word («опла-\nчен», «опла\nчен») is no boundary.
            back = text[:i].rstrip(' \t')
            ahead = text[i + 1:].lstrip(' \t')
            if back and ahead and ahead[0].isalpha() and ahead[0].islower() and (
                    back[-1].isalpha() or (back[-1] in _HYPHENS and len(back) > 1 and back[-2].isalpha())):
                i += 1
                continue
            cut = i
            nxt = i + 1
        elif ch in '!?…？﹖⁇⁈⁉':
            j = i + 1
            while j < n and text[j] in '!?….？﹖⁇⁈⁉»"\')':
                j += 1
            cut = j
            nxt = j
        elif ch == '.':
            j = i + 1
            while j < n and text[j] in '.»"\')':
                j += 1
            k = j
            while k < n and text[k] in ' \t\u00a0\u202f':
                k += 1
            prev_digit = i > 0 and text[i - 1].isdigit()
            next_digit = j < n and text[j].isdigit()
            abbrev = re.search(r'(?<![^\W\d_])(?:д|ул|стр|корп|пр|пер|наб|им|г|см|кв|оф|тел|т\.?\s?е|т\.?\s?к|напр|'
                               r'доп|прим|руб|р|мин|тыс|шт|ч|no|nr|n)$', text[max(0, i - 8):i], re.I)
            if prev_digit and next_digit:
                cut = None
            elif abbrev and k < n and (text[k].isdigit() or text[k].islower()):
                cut = None
            elif k >= n or text[k] == '\n' or text[k].isupper() or text[k].isdigit() or text[k] in '«"(—–-' \
                    or not text[k].isalpha():
                cut = j
                nxt = j
        if cut is not None:
            if text[start:cut].strip():
                s = start + (len(text[start:cut]) - len(text[start:cut].lstrip()))
                e = cut - (len(text[start:cut]) - len(text[start:cut].rstrip()))
                spans.append((s, e))
            start = nxt
            i = nxt
            continue
        i += 1
    if text[start:].strip():
        s = start + (len(text[start:]) - len(text[start:].lstrip()))
        e = n - (len(text[start:]) - len(text[start:].rstrip()))
        spans.append((s, e))
    return spans


# ---------------------------------------------------------------------------
# Facts access
# ---------------------------------------------------------------------------
def _int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _lines(section):
    if isinstance(section, dict):
        return [x for x in section.get('lines') or [] if isinstance(x, dict)]
    return []


def _total(section):
    return _int(section.get('total_rub')) if isinstance(section, dict) else None


def _stem_rx(word):
    double, word = len(word) >= 5, _squash(word)
    m = re.match(r'^(.{3,}?)(ый|ий|ой|ая|яя|ое|ее|ые|ие|ую|юю|а|я|о|е|ы|и|у|ю|ь|й)$', word)
    if len(word) >= 5 and m:
        core, tail = m[1], r'[^\W\d_]{0,4}'
    elif double and word.endswith('а'):
        core, tail = word[:-1], r'[аиуео][йю]?'     # «мокка» → «мокку», «мокки»
    elif len(word) <= 4 and word.endswith('й'):
        core, tail = word[:-1], r'[йяюеи][^\W\d_]{0,2}'
    else:
        core, tail = word, r'[^\W\d_]{0,3}'
    return ''.join(re.escape(c) + '+' for c in core) + tail


def _name_rx(name):
    words = re.findall(r'[^\W\d_]+', _plain(name))
    if not words:
        return None
    return re.compile(r'(?<![^\W\d_])' + r'[\s\-‐–]*'.join(_stem_rx(w) for w in words) + r'(?![^\W\d_])')


_MOD_STOP = frozenset('на без с со и не мл г шт'.split())
_MOD_GENERIC = ('напит', 'молок', 'эспрессо', 'дополнит')
_MILK_WORDS = ('напит', 'молок')


def _mod_stem(word):
    word = _squash(word)
    m = re.match(r'^(.{4,}?)(?:ыми|ими|ого|его|ому|ему|ой|ей|ый|ий|ое|ее|ые|ие|ую|юю|ая|яя|ом|ем|ым|им|ах|ях|ам|ям|'
                 r'ов|ев|а|я|о|е|ы|и|у|ю|ь|й)$', word)
    core = m[1] if m else word
    return ''.join(re.escape(c) + '+' for c in core) + r'[^\W\d_]{0,5}'


def _mod_rx(name):
    """Mention pattern of a priced add-on built from its own name («На овсяном
    напитке» → «овсяное молоко/овсяном», «Сироп: карамель» → «карамельный
    сироп/сироп», «Дополнительный эспрессо» → «доп. шот эспрессо»)."""
    words = [w for w in re.findall(r'[^\W\d_]+', _plain(name)) if w not in _MOD_STOP]
    if not words:
        return None
    stems = [_mod_stem(w) for w in words]
    alts = [r'\s+(?:[^\W\d_]+\s+)?'.join(stems), r'\s+(?:[^\W\d_]+\s+)?'.join(reversed(stems))]
    alts += [rx for w, rx in zip(words, stems) if len(w) >= 4 and not w.startswith(_MOD_GENERIC)]
    for w, rx in zip(words, stems):
        if w.startswith(_MILK_WORDS):
            # «овсяное молоко» for «на овсяном напитке»: a milk replacement.
            others = [s for x, s in zip(words, stems) if x != w]
            alts += [o + r'\s+(?:молок|напит)\w*' for o in others]
        if w.startswith('эспрессо') and len(words) > 1:
            alts += [r'(?:доп\w*|дополнительн\w*|лишн\w*|экстра|ещ[её]\s+один)\s+(?:шот\w*|порци\w*)(?:\s+эспрессо)?',
                     r'(?:доп\w*|дополнительн\w*|лишн\w*)\s+эспрессо', r'шот\w*(?:\s+эспрессо)?']
    alts.sort(key=len, reverse=True)
    return re.compile(r'(?<![^\W\d_])(?<!без\s)(?:' + '|'.join(alts) + r')(?![^\W\d_])')


def _stem_of(word):
    return _squash(word)[:5]


def _clock_norm(value):
    h, m = re.split(r'[:.]', value)
    return '%02d:%s' % (int(h), m)


def _state_pickup_clock(state):
    """'HH:MM' (Europe/Moscow) of the pickup time already set in the session, or None."""
    value = state.get('requested_pickup_at') if isinstance(state, dict) else None
    if not isinstance(value, str):
        return None
    try:
        from datetime import datetime, timedelta, timezone
        when = datetime.fromisoformat(value)
        if when.tzinfo is None:
            return None
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo('Europe/Moscow')
        except Exception:
            zone = timezone(timedelta(hours=3))
        return when.astimezone(zone).strftime('%H:%M')
    except (ValueError, TypeError, OverflowError):
        return None


def _row_key(row):
    """(code, sorted add-ons, cups) of a facts line or a code offer row."""
    if not isinstance(row, dict) or not isinstance(row.get('code'), str):
        return None
    qty = row.get('quantity', 1)
    mods = row.get('modifiers', row.get('recipe', []))
    if type(qty) is not int or qty < 1 or not isinstance(mods, (list, tuple)) or \
            not all(isinstance(x, str) for x in mods):
        return None
    return row['code'], tuple(sorted(mods)), qty


def _cups(rows):
    out = {}
    for row in rows:
        key = _row_key(row)
        if key is not None:
            out[key[:2]] = out.get(key[:2], 0) + key[2]
    return out


def _settle_draft(facts, state, tokens):
    """(facts, stale sums). The «discussed» draft is judged again with this turn's effects by the one rule
    of facts_context.supersede_draft: when its drinks went into the offer/cart held now — with the same
    or another recipe, add-on or quantity — its total and its changed lines are not money of this turn.
    The caller's dict is never modified."""
    draft = facts.get('draft') if isinstance(facts, dict) else None
    if not isinstance(draft, dict) or not _lines(draft):
        return facts, set()
    from .paradnaya_facts_context import supersede_draft
    facts = dict(facts, draft=dict(draft, lines=[dict(x) for x in _lines(draft)]))
    draft = facts['draft']
    if not supersede_draft(facts, state, 'offer_prepared' in tokens) and not draft.get('superseded'):
        return facts, set()
    sums = [_int(x.get('sum_rub')) for x in draft['lines']]
    stale = {_int(x.get('sum_rub')) for x in draft['lines'] if x.get('stale')} | {_total(draft)}
    if None not in sums:
        stale.add(sum(sums))
    draft['total_rub'] = None
    draft['lines'] = [x for x in draft['lines'] if not x.get('stale')]
    return facts, stale - {None}


_MOD_NOUNS = ('сироп', 'дополнит', 'порци')


def _in_recipe(made, label):
    """The add-on («Сироп: шоколад, 10 мл») is already an ingredient of the drink («шоколадный сироп»)."""
    words = {_stem_of(w) for w in re.findall(r'[^\W\d_]+', _plain(label)) if w not in _MOD_STOP and not w.startswith(_MOD_NOUNS)}
    return bool(words) and any(words <= {_stem_of(w) for w in re.findall(r'[^\W\d_]+', _plain(str(x)))} for x in made or ())


def _settle_recipes(facts):
    """«мокка с шоколадом» names the composition, not a second syrup — facts may carry it as a priced
    recipe (390 ₽ beside the 360 ₽ of the menu). That price, and the sum of cups counted with it, is
    dropped from this view unless facts mark the portion as extra. The caller's dict is never modified."""
    made = facts.get('composition') if isinstance(facts, dict) else None
    if not isinstance(made, dict) or not isinstance(facts.get('mentioned'), (list, tuple)):
        return facts
    mods = facts.get('modifiers')
    rows = mods.values() if isinstance(mods, dict) else mods if isinstance(mods, (list, tuple)) else ()
    names = {r.get('code'): (r.get('name'), _int(r.get('price_rub')) or 0) for r in rows if isinstance(r, dict)}
    mentioned, wrong, base_codes = [], {}, set()
    for m in facts['mentioned']:
        recipe = m.get('recipe') if isinstance(m, dict) else None
        held = [x for x in recipe if x in names and _in_recipe(made.get(m.get('code')), names[x][0])] if isinstance(
            recipe, (list, tuple)) and not m.get('recipe_extra') else []
        if held and _int(m.get('recipe_price_rub')) is not None:
            old, rest = m['recipe_price_rub'], [x for x in recipe if x not in held]
            m = dict(m, recipe=rest, recipe_price_rub=old - sum(names[x][1] for x in held))
            if not rest:
                del m['recipe'], m['recipe_price_rub']
            base_codes |= set(held)
            wrong[m.get('code')] = (old, m.get('recipe_price_rub', m.get('price_rub')))
        mentioned.append(m)
    truth, options = facts.get('truth'), facts.get('options')
    if isinstance(truth, dict) and isinstance(truth.get('mods'), (list, tuple)):
        # «мокка с шоколадом», «лимонад с сиропом»: what the drink is made of or does not take is no asked add-on.
        one = mentioned[0] if len(mentioned) == 1 and isinstance(mentioned[0], dict) else {}
        takes = one.get('recipe') or () if base_codes else options.get(one.get('code')) if isinstance(options, dict) else None
        asked = [x for x in truth['mods'] if takes is None or not isinstance(x, dict) or any(str(y).startswith(str(x.get('code'))) for y in takes)]
        if len(asked) < len(truth['mods']):
            facts = dict(facts, truth=dict(truth, mods=asked))
    if not wrong:
        return facts
    stale, counts = {old for old, _ in wrong.values()}, []
    for q in facts.get('quantities') or ():
        n = _int(q.get('quantity')) if isinstance(q, dict) else None
        if n and q.get('code') in wrong and _int(q.get('sum_rub')) == wrong[q['code']][0] * n:
            stale.add(q['sum_rub'])
            q = dict(q, sum_rub=wrong[q['code']][1] * n)
        counts.append(q)
    return dict(facts, mentioned=mentioned, quantities=counts,
                allowed_money=[x for x in facts.get('allowed_money') or () if x not in stale] + [x for _, x in wrong.values()])


def _subset_sum(value, sums, limit=40):
    """value = sum of ≥2 but not all of the line sums (a partial total)."""
    sums = [x for x in sums if isinstance(x, int) and x > 0]
    if len(sums) < 3 or len(sums) > limit or value is None or value >= sum(sums):
        return False
    reach = {0: {0}}
    for x in sums:
        for total, counts in [(k, set(v)) for k, v in reach.items()]:
            if total + x <= value:
                reach.setdefault(total + x, set()).update(c + 1 for c in counts)
    return any(2 <= c < len(sums) for c in reach.get(value, ()))


class _Facts:
    """Read-only view dict (tolerant to missing/odd sections)."""

    def __init__(self, facts, state, stale=()):
        facts = facts if isinstance(facts, dict) else {}
        self.stale = set(stale)  # sums of the superseded draft (_settle_draft)
        self.raw = facts
        self.items = {}          # code -> {'names': set, 'price': int|None}
        self.lines = []          # (section, line dict)
        self.patterns = []       # (regex, code or None, name)
        self.allowed = set()
        # facts["allowed_money"] joins self.allowed at the end of __init__, so settle() can tell code sums of
        # this turn from carried ones.
        self.facts_money = {_int(v) for v in facts.get('allowed_money') or [] if _int(v) is not None} - {
            _int(v) for v in facts.get('settled_money') or []}  # sums of lists replaced this turn
        self.partial = set()
        self.offer_total = self.cart_total = self.union = self.draft_only = None
        self.asked = set()       # sums of the drinks named in this guest message
        self.current = []        # (total, cups) of the lists the code holds now
        self.ask = frozenset(x for x in facts.get('ask') or () if isinstance(x, str))
        # topics of the earlier rules, the cart delta of this turn, the shop's data.
        self.about = frozenset(x for x in (facts.get('about') if isinstance(facts.get('about'), (list, tuple)) else ()) if isinstance(x, str))
        self.cart_change = facts.get('cart_change') if isinstance(facts.get('cart_change'), dict) else None
        self.place = facts.get('business') if isinstance(facts.get('business'), dict) else None
        # the guest's rows in the store and what the message asks (closed codes).
        self.truth = _truth_view(facts.get('truth'))
        self.booking_cancel_live = bool(isinstance(state, dict) and state.get('cancel_booking_key'))
        self.named = False       # the sentence names an order / a request by №
        self.said = []           # items of the latest earlier sentence that names any
        self.next_plain = ''     # the next sentence, normalized
        self.ingredients = facts.get('composition') if isinstance(facts.get('composition'), dict) else {}

        def item(code, name, price, *, menu=False, aliases=()):
            if not isinstance(code, str) and not isinstance(name, str):
                return
            key = code if isinstance(code, str) and code else 'name:' + str(name)
            entry = self.items.setdefault(key, {'names': set(), 'aliases': set(), 'price': None, 'fact': False})
            if isinstance(name, str) and name.strip():
                entry['names'].add(name.strip())
            entry['aliases'] |= {x.strip() for x in aliases if isinstance(x, str) and x.strip()}
            if _int(price) is not None and entry['price'] is None:
                entry['price'] = _int(price)
            if not menu:
                # Named in this turn's facts: its price is allowed money even unbound.
                entry['fact'] = True
                if entry['price'] is not None:
                    self.allowed.add(entry['price'])

        self.mentioned = [m for m in facts.get('mentioned') or [] if isinstance(m, dict)]
        for m in self.mentioned:
            item(m.get('code'), m.get('name'), m.get('price_rub'))
        self.not_found = []
        for nf in facts.get('not_found') or []:
            if not isinstance(nf, dict):
                continue
            self.not_found.append(nf)
            for alt in nf.get('alternatives') or []:
                if isinstance(alt, dict):
                    item(alt.get('code'), alt.get('name'), alt.get('price_rub'))
        # Optional add-on prices (not in; see contract_questions).
        mods = facts.get('modifiers')
        rows = mods.values() if isinstance(mods, dict) else mods if isinstance(mods, (list, tuple)) else ()
        self.mod_prices = {_int(r.get('price_rub')) for r in rows if isinstance(r, dict) and _int(r.get('price_rub'))}
        self.mods = []           # (regex, price, label) of priced add-ons
        self.addons = [(str(r.get('code') or ''), _int(r.get('price_rub'))) for r in rows if isinstance(r, dict)]
        self.mod_codes = {r.get('name'): r.get('code') for r in rows if isinstance(r, dict)}
        self.options = facts.get('options') if isinstance(facts.get('options'), dict) else {}
        self.shown = {}          # code -> add-on sets of the lines the code prints in this very reply
        for r in rows:
            if isinstance(r, dict) and _int(r.get('price_rub')) and isinstance(r.get('name'), str):
                rx = _mod_rx(r['name'])
                if rx is not None:
                    self.mods.append((rx, _int(r['price_rub']), r['name']))
        self.effects = frozenset()
        # the whole catalogue; a menu price is valid only next to its item.
        menu = facts.get('menu')
        self.menu_names = None
        if isinstance(menu, (list, tuple)):
            self.menu_names = []
            for row in menu:
                if not isinstance(row, dict):
                    continue
                aliases = row.get('aliases') if isinstance(row.get('aliases'), (list, tuple)) else ()
                item(row.get('code'), row.get('name'), row.get('price_rub'), menu=True, aliases=aliases)
                self.menu_names += [x for x in [row.get('name'), *aliases] if isinstance(x, str) and x.strip()]
        for key, entry in self.items.items():
            if entry['fact'] and entry['price'] is not None:
                self.allowed.add(entry['price'])
        for section in ('cart', 'draft', 'pending'):
            sec = facts.get(section)
            for line in _lines(sec):
                plain_line = not (line.get('recipe') or line.get('modifiers'))
                qty = _int(line.get('quantity')) or 1
                total = _int(line.get('sum_rub'))
                unit = total // qty if plain_line and total is not None and total % qty == 0 else None
                item(line.get('code'), line.get('name'), unit)
                self.lines.append((section, line))
                if _int(line.get('sum_rub')) is not None:
                    self.allowed.add(_int(line['sum_rub']))
            if _total(sec) is not None:
                self.allowed.add(_total(sec))
        self.quantities = [q for q in facts.get('quantities') or [] if isinstance(q, dict)]
        for q in self.quantities:
            if _int(q.get('sum_rub')) is not None:
                self.allowed.add(_int(q['sum_rub']))
        self.guests = _int(facts.get('guests'))
        own = facts.get('own_order')
        self.own_order = own if isinstance(own, dict) else None
        if self.own_order and _total(self.own_order) is not None:
            self.allowed.add(_total(self.own_order))
        booking = facts.get('own_booking')
        self.own_booking = booking if isinstance(booking, dict) else None
        pending = facts.get('pending')
        self.pending = pending if isinstance(pending, dict) and pending.get('kind') else None
        if self.pending is None and isinstance(state, dict):
            value = (state.get('dialogue_state') or {}).get('pending_action') if isinstance(
                state.get('dialogue_state'), dict) else None
            if isinstance(value, dict) and value.get('kind'):
                self.pending = value
        # a cancel confirmation prepared by code on this turn.
        self.cancel_live = bool(self.pending and str(self.pending.get('kind', '')).startswith('cancel')) or bool(
            isinstance(state, dict) and state.get('cancel_key'))
        self.cart = facts.get('cart') if isinstance(facts.get('cart'), dict) else None
        self.pickup_clock = _state_pickup_clock(state)
        self.outcomes = None
        self.draft = facts.get('draft') if isinstance(facts.get('draft'), dict) else None
        names = []
        for code, entry in self.items.items():
            for name in sorted(entry['names'] | entry['aliases']):
                names.append((name, code))
        for line_section, line in self.lines:
            for extra in line.get('aliases') or []:
                if isinstance(extra, str):
                    names.append((extra, line.get('code')))
        seen = set()
        for name, code in names:
            rx = _name_rx(name)
            if rx is not None and (rx.pattern, code) not in seen:
                seen.add((rx.pattern, code))
                self.patterns.append((rx, code, name))
        self.totals = set()
        for sec in (self.cart, self.draft, self.pending, self.own_order):
            if _total(sec) is not None:
                self.totals.add(_total(sec))
        for q in self.quantities:
            if _int(q.get('sum_rub')) is not None:
                self.totals.add(_int(q['sum_rub']))
        # the total of a mixed group («2 латте + какао = 910 ₽»).
        sums = [_int(q.get('sum_rub')) for q in self.quantities]
        if len(sums) > 1 and all(x is not None for x in sums):
            self.totals.add(sum(sums))
        if self.guests:
            for entry in self.items.values():
                if entry['fact'] and entry['price'] is not None:
                    self.totals.add(entry['price'] * self.guests)
        for _, line in self.lines:
            if _int(line.get('sum_rub')) is not None:
                self.totals.add(_int(line['sum_rub']))
        self.allowed |= self.totals
        # what «с вас / итого / всего / на всю компанию» may name.
        self.debt = {x for x in (_total(self.cart), _total(self.draft), _total(self.pending)) if x is not None}
        mentioned = {m.get('code') for m in facts.get('mentioned') or [] if isinstance(m, dict) and m.get('code')}
        q_codes = {q.get('code') for q in self.quantities}
        if self.quantities and all(x is not None for x in sums):
            if len(q_codes) == 1 and mentioned <= q_codes:
                self.debt |= {x for x in sums}
            if len(sums) > 1:
                self.debt.add(sum(sums))
            # group: named items without a count are one each.
            extra = [self.items.get(c, {}).get('price') for c in mentioned - q_codes]
            if extra and all(x is not None for x in extra):
                self.debt.add(sum(sums) + sum(extra))
        if self.guests and len(mentioned) == 1:
            price = self.items.get(next(iter(mentioned)), {}).get('price')
            if price is not None:
                self.debt.add(price * self.guests)
        self.debt_sections = []  # (total, codes) for «в корзине латте и какао — 910 ₽»
        for sec in (self.cart, self.draft, self.pending):
            if _total(sec) is not None:
                self.debt_sections.append((_total(sec), {x.get('code') for x in _lines(sec)}))
        self.derived = set(self.allowed)
        self.allowed |= self.facts_money

    def _price_rows(self, rows):
        """[(key, sum)] of code-shaped rows {code, quantity, modifiers|recipe}
        priced by facts.menu + facts.modifiers; None when any row is unknown."""
        menu = {r.get('code'): _int(r.get('price_rub')) for r in self.raw.get('menu') or [] if isinstance(r, dict)}
        mods = self.raw.get('modifiers')
        pairs = mods.items() if isinstance(mods, dict) else (
            (r.get('code'), r) for r in mods or () if isinstance(r, dict)) if isinstance(mods, (list, tuple)) else ()
        mod_price = {code: _int(r.get('price_rub')) if isinstance(r, dict) else None for code, r in pairs}
        out = []
        for row in rows:
            key = _row_key(row)
            if key is None or menu.get(key[0]) is None:
                return None
            unit = menu[key[0]]
            for mod in key[1]:
                if mod_price.get(mod) is None:
                    return None
                unit += mod_price[mod]
            out.append((key, unit * key[2]))
        return out

    def settle(self, tokens, state):
        """money in the reply is a code sum of THIS turn — a cart/quote/offer total, a line sum, a named price,
        a code calculation. A total of a strict part of a list the code holds now is not: a «discussed»
        draft already folded into a newer offer/cart (_settle_draft), or a carried allowed_money value equal
        to the sum of ≥2 but not all lines of a current list («на 1090 ₽» = 4 of 5 offered drinks, total
        1390 ₽)."""
        facts = self.raw
        lists = []      # (label, Counter key->cups, [sums] | None, total | None)
        for label, sec in (('pending', facts.get('pending')), ('cart', self.cart)):
            lines = _lines(sec)
            if lines:
                sums = [_int(x.get('sum_rub')) for x in lines]
                lists.append((label, _cups(lines), None if None in sums else sums, _total(sec)))
        code_lists = []
        st = state if isinstance(state, dict) else {}
        action = self.pending if isinstance(self.pending, dict) and not _lines(facts.get('pending')) else None
        if isinstance(action, dict) and action.get('kind') == 'offer_add':
            payload = action.get('payload') if isinstance(action.get('payload'), dict) else {}
            code_lists.append(('pending_action', payload.get('items')))
        offer = st.get('offer')
        if isinstance(offer, dict) and ('offer_prepared' in tokens or code_lists):
            code_lists.append(('offer', offer.get('items') if isinstance(offer.get('items'), list) else [offer]))
        extra = set()
        for label, rows in code_lists:
            rows = [x for x in rows or [] if isinstance(x, dict)]
            priced = self._price_rows(rows) if rows else None
            if not rows or any(_row_key(x) is None for x in rows):
                continue
            sums = [s for _, s in priced] if priced else None
            total = sum(sums) if sums else None
            lists.append((label, _cups(rows), sums, total))
            if sums:
                extra |= set(sums) | {total}
                # The offer the code shows this turn is a debt section like pending.
                if _total(facts.get('pending')) is None:
                    self.totals.add(total)
                    self.debt.add(total)
                    self.debt_sections.append((total, {_row_key(x)[0] for x in rows}))
        self.allowed |= extra
        for label, cups, _, _ in lists:
            if 'offer_prepared' in tokens if label != 'cart' else tokens & {'cart_changed', 'quote_prepared'}:
                for key in cups:
                    self.shown.setdefault(key[0], set()).add(tuple(key[1]))
        calcs = self._code_calcs()
        legit = self.derived | extra | calcs
        if not tokens & {'cart_changed', 'offer_prepared', 'quote_prepared'}:
            # A turn that shows a list is about that list, not about the named part.
            self.asked = calcs | {_int(x.get('sum_rub')) for x in self.quantities}
            if len(self.mentioned) == 1 and not self.guests and all((_int(q.get('quantity')) or 1) < 2 for q in self.quantities):
                self.asked.add(_int(self.mentioned[0].get('price_rub')))  # «Цена — 310 ₽» about the one asked drink
        self.asked |= {x for x in self.debt if x not in {t for t, _ in self.debt_sections}}
        candidates = set(self.facts_money)
        draft_lines = _lines(self.draft)
        draft_total = _total(self.draft)
        if draft_lines and draft_total is not None:
            sums = [_int(x.get('sum_rub')) for x in draft_lines]
            lists.append(('draft', _cups(draft_lines), None if None in sums else sums, draft_total))
        # The draft whose drinks went into a newer list: its old total and the sums of its changed lines,
        # unless code derives the same sum now.
        self.partial |= self.stale - legit
        self.current = [(total, sum(cups.values())) for _, cups, _, total in lists if total is not None]
        if self.pending is not None and _total(facts.get('pending')) is not None:
            self.current.append((_total(facts.get('pending')), None))
        # which list a total speaks of, when several are held at once.
        live = [(total, {k[0] for k in cups}) for label, cups, _, total in lists if total is not None and (
            label in ('pending_action', 'offer') or label == 'pending' and self.pending.get('kind') == 'offer_add')]
        self.offer_total = live[0][0] if live else None
        self.cart_total = _total(self.cart)
        if live and self.cart_total is not None:
            self.union = (self.cart_total + live[0][0], live[0][1] | self.cart_codes())
        self.draft_only = draft_total if draft_total is not None and any(
            total is not None and total != draft_total for label, _, _, total in lists if label != 'draft') and \
            draft_total not in {total for label, _, _, total in lists if label != 'draft'} else None
        for value in candidates - legit:
            if any(sums and _subset_sum(value, sums) for _, _, sums, _ in lists):
                self.partial.add(value)
        if self.partial:
            self.allowed -= self.partial
            self.totals -= self.partial
            self.debt -= self.partial
            self.debt_sections = [x for x in self.debt_sections if x[0] not in self.partial]

    def _code_calcs(self):
        """Code calculations of facts_context._money that the view does not rebuild."""
        facts, out = self.raw, set()
        mentioned = self.mentioned
        for m in mentioned:
            if _int(m.get('recipe_price_rub')) is not None:
                out.add(_int(m['recipe_price_rub']))
        for nf in self.not_found:
            option = nf.get('option_alternative')
            if isinstance(option, dict) and _int(option.get('price_rub')) is not None:
                out.add(_int(option['price_rub']))
            for flavour in nf.get('available_flavours') or []:
                if isinstance(flavour, dict):
                    out |= {_int(flavour.get(k)) for k in ('price_rub', 'with_price_rub') if _int(flavour.get(k)) is not None}
        for entry in facts.get('ambiguous') or []:
            if isinstance(entry, dict):
                out |= {_int(x) for x in entry.get('prices_rub') or [] if _int(x) is not None}
        singles = [_int(m.get('recipe_price_rub', m.get('price_rub'))) for m in mentioned]
        sums = [_int(q.get('sum_rub')) for q in self.quantities if _int(q.get('sum_rub')) is not None]
        if sums:
            counted = {q.get('code') for q in self.quantities}
            rest = [_int(m.get('recipe_price_rub', m.get('price_rub'))) for m in mentioned if m.get('code') not in counted]
            if rest and None not in rest:
                out.add(sum(sums) + sum(rest))
        elif len({m.get('code') for m in mentioned}) > 1 and singles and None not in singles:
            out.add(sum(singles))
        return out

    def debt_totals(self):
        own = _total(self.own_order) if self.own_order and 'status_query' in self.effects else None
        return self.debt | ({own} if own is not None else set())

    def status(self, booking=False):
        value = self.own_booking if booking else self.own_order
        if value is None:
            return None
        status = value.get('status')
        return status if isinstance(status, str) else 'pending'

    def item_name(self, code):
        entry = self.items.get(code)
        if not entry or not entry['names']:
            return str(code)
        return sorted(entry['names'], key=len)[0]

    def cart_codes(self):
        return {line.get('code') for line in _lines(self.cart)}


# ---------------------------------------------------------------------------
# Item mentions
# ---------------------------------------------------------------------------
# Fixed table of well-known coffee-shop drinks/food (not a menu): an entry absent from facts["menu"]
# is a known-absent item.
_DRINK_LEXICON = ('фраппучино', 'фраппе', 'мокачино', 'мокаччино', 'гляссе', 'глясе', 'бамбл', 'кортадо',
                  'латте макиато', 'макиато', 'ристретто', 'лунго', 'доппио', 'айриш', 'эггног', 'смузи',
                  'милкшейк', 'молочный коктейль', 'коктейль', 'фреш', 'сок', 'круассан', 'сэндвич', 'чизкейк',
                  'пирожное', 'торт', 'десерт', 'печенье', 'маффин', 'кекс', 'сырник', 'пончик', 'масала',
                  'пуэр', 'улун', 'каркаде', 'глинтвейн', 'горячий шоколад', 'бабл ти', 'капучино', 'латте',
                  'американо', 'эспрессо', 'флэт уайт', 'раф', 'мокка', 'какао', 'матча', 'чай', 'лимонад',
                  'колд брю', 'тоник', 'фильтр кофе', 'айс латте', 'декаф', 'кофе без кофеина', 'безкофеиновый')
_LEXICON_RX = [(_name_rx(x), x) for x in _DRINK_LEXICON]


def _item_spans(s, facts):
    """Non-overlapping (start, end, code, name) known-item mentions, longest first."""
    found = []
    for rx, code, name in facts.patterns:
        for m in rx.finditer(s):
            found.append((m.start(), m.end(), code, name))
    found.sort(key=lambda x: (x[0], x[0] - x[1]))
    spans = []
    for value in found:
        if spans and value[0] < spans[-1][1]:
            continue
        spans.append(value)
    return spans


def _mask(s, spans):
    chars = list(s)
    for a, b, *_ in spans:
        for i in range(a, b):
            chars[i] = '·'
    return ''.join(chars)


# ---------------------------------------------------------------------------
# Numbers
# ---------------------------------------------------------------------------
_UNITS = {'ноль': 0, 'нуля': 0, 'один': 1, 'одна': 1, 'одно': 1, 'одну': 1, 'одного': 1, 'одной': 1, 'одним': 1,
          'одном': 1, 'два': 2, 'две': 2, 'двух': 2, 'двум': 2, 'двумя': 2, 'три': 3, 'трех': 3, 'трем': 3,
          'тремя': 3, 'четыре': 4, 'четырех': 4, 'четырем': 4, 'четырьмя': 4, 'пять': 5, 'пяти': 5, 'пятью': 5,
          'шесть': 6, 'шести': 6, 'семь': 7, 'семи': 7, 'восемь': 8, 'восьми': 8, 'девять': 9, 'девяти': 9,
          'десять': 10, 'десяти': 10, 'сорок': 40, 'сорока': 40, 'девяносто': 90, 'девяноста': 90, 'сто': 100,
          'ста': 100, 'двести': 200, 'триста': 300, 'четыреста': 400}
_STEMS = [(r'одиннадцат', 11), (r'двенадцат', 12), (r'тринадцат', 13), (r'четырнадцат', 14), (r'пятнадцат', 15),
          (r'шестнадцат', 16), (r'семнадцат', 17), (r'восемнадцат', 18), (r'девятнадцат', 19), (r'двадцат', 20),
          (r'тридцат', 30), (r'пят[ьи]десят', 50), (r'шест[ьи]десят', 60), (r'сем[ьи]десят', 70),
          (r'восем[ьи]десят|восьмидесят', 80), (r'двухсот', 200), (r'трехсот', 300), (r'четырехсот', 400),
          (r'пятьсот|пятисот', 500), (r'шестьсот|шестисот', 600), (r'семьсот|семисот', 700),
          (r'восемьсот|восьмисот', 800), (r'девятьсот|девятисот', 900)]
_MULT = [(r'тысяч\w*|тыщ\w*|тыс', 1000), (r'сотн\w*|сотк\w*|соток|сотен', 100)]
_SPECIAL = [(r'полтинник\w*|полтос\w*|полсотн\w*|пол-сотн\w*', 50), (r'косар\w*', 1000),
            (r'пятихат\w*', 500), (r'полтыщ\w*|полтысяч\w*', 500)]
_COLLECTIVE = {'двое': 2, 'двоих': 2, 'двоим': 2, 'трое': 3, 'троих': 3, 'троим': 3, 'четверо': 4, 'четверых': 4,
               'пятеро': 5, 'пятерых': 5, 'шестеро': 6, 'шестерых': 6, 'семеро': 7, 'семерых': 7,
               'восьмерых': 8, 'девятерых': 9, 'десятерых': 10}


def _word_value(word):
    """(kind, value): kind in unit/mult/half/special or None."""
    if word in _UNITS:
        return 'unit', _UNITS[word]
    for rx, value in _STEMS:
        if re.fullmatch(r'(?:' + rx + r')\w{0,3}', word):
            return 'unit', value
    for rx, value in _SPECIAL:
        if re.fullmatch(rx, word):
            return 'special', value
    for rx, value in _MULT:
        if re.fullmatch(rx, word):
            return 'mult', value
    if word in ('полтора', 'полторы', 'полутора'):
        return 'half', 1.5
    if word == 'пол':
        return 'half', 0.5
    return None, None


# money numerals are matched by the numeral dictionary with typo tolerance («тристо двацать», «шестсот»,
# «тысича»): edit distance 1 (2 for long words), same first letter, only numerals ≥ 11, and only where the
# word is money-shaped (next to another numeral, before a currency word, or after a price cue).
_FUZZY_NUMERALS = (
    ('unit', 11, 'одиннадцать одиннадцати'), ('unit', 12, 'двенадцать двенадцати'),
    ('unit', 13, 'тринадцать тринадцати'), ('unit', 14, 'четырнадцать четырнадцати'),
    ('unit', 15, 'пятнадцать пятнадцати'), ('unit', 16, 'шестнадцать шестнадцати'),
    ('unit', 17, 'семнадцать семнадцати'), ('unit', 18, 'восемнадцать восемнадцати'),
    ('unit', 19, 'девятнадцать девятнадцати'), ('unit', 20, 'двадцать двадцати'),
    ('unit', 30, 'тридцать тридцати'), ('unit', 40, 'сорок сорока'), ('unit', 50, 'пятьдесят пятидесяти'),
    ('unit', 60, 'шестьдесят шестидесяти'), ('unit', 70, 'семьдесят семидесяти'),
    ('unit', 80, 'восемьдесят восьмидесяти'), ('unit', 90, 'девяносто девяноста'),
    ('unit', 200, 'двести двухсот'), ('unit', 300, 'триста трехсот'), ('unit', 400, 'четыреста четырехсот'),
    ('unit', 500, 'пятьсот пятисот'), ('unit', 600, 'шестьсот шестисот'), ('unit', 700, 'семьсот семисот'),
    ('unit', 800, 'восемьсот восьмисот'), ('unit', 900, 'девятьсот девятисот'),
    ('mult', 1000, 'тысяча тысячи тысяч тысячу тысячей'))
_FUZZY_TABLE = [(w, kind, value) for kind, value, words in _FUZZY_NUMERALS for w in words.split()]
_CURRENCY_WORD = re.compile(r'^(?:₽|руб\w*|р|rub|rur)$')


def _edit_distance(a, b, limit):
    """Optimal string alignment distance (adjacent swaps count 1), cut at limit+1."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2 = None
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[len(b)]


def _fuzzy_numeral(word):
    if len(word) < 5 or not word.isalpha():
        return None, None
    best = None
    for canon, kind, value in _FUZZY_TABLE:
        if canon[0] != word[0]:
            continue
        limit = 1 if len(canon) <= 7 else 2
        d = _edit_distance(word, canon, limit)
        if d <= limit and (best is None or d < best[0]):
            best = (d, kind, value)
    return (best[1], best[2]) if best else (None, None)


_TOKEN = re.compile(r'\d{1,3}(?:[ ]\d{3})+(?!\d)|\d+(?:[.,]\d+)?|[^\W\d_]+(?:-[^\W\d_]+)?|₽|%|№|#|[×x*]')


def _numbers(s):
    """[(start, end, value, kind)] kind: 'digit' | 'word'."""
    tokens = [(m.start(), m.end(), m[0]) for m in _TOKEN.finditer(s)]
    vals = [(None, None) if tok[0].isdigit() else _word_value(tok) for _, _, tok in tokens]
    fuzzy = {k: _fuzzy_numeral(tok) for k, (_, _, tok) in enumerate(tokens)
             if vals[k][0] is None and not tok[0].isdigit()}
    fuzzy = {k: v for k, v in fuzzy.items() if v[0]}
    for _ in range(3):
        changed = False
        for k in list(fuzzy):
            near = [vals[x][0] in ('unit', 'mult', 'special') for x in (k - 1, k + 1) if 0 <= x < len(tokens)]
            money = k + 1 < len(tokens) and _CURRENCY_WORD.match(tokens[k + 1][2])
            if any(near) or money or _STRONG_CUE.search(s[:tokens[k][0]]):
                vals[k] = fuzzy.pop(k)
                changed = True
        if not changed:
            break
    out = []
    i = 0
    while i < len(tokens):
        a, b, tok = tokens[i]
        if tok[0].isdigit():
            short = re.compile(r'\s*(?:[кk](?=\s*(?:₽|руб|[.,!?;)]|$))|тыс\w*|тыщ\w*)' if '.' not in tok and ',' not in tok else
                               r'\s*(?:[кk](?![^\W\d_])(?!\s*\d)|тыс\w*|тыщ\w*)').match(s, b)
            if short and len(tok) < 7:  # «1.1к», «1,2 тыс.»
                out.append((a, short.end(), int(round(float(tok.replace(',', '.').replace(' ', '')) * 1000)), 'digit'))
            elif re.fullmatch(r'\d+[.,]\d+', tok):
                out.append((a, b, None, 'digit'))
            else:
                out.append((a, b, int(tok.replace(' ', '')), 'digit'))
            i += 1
            continue
        kind, value = vals[i]
        if kind is None:
            i += 1
            continue
        start = a
        total = 0
        current = 0
        factor = None
        end = b
        j = i
        used = 0
        while j < len(tokens):
            kind, value = vals[j]
            if kind is None:
                break
            if kind == 'unit':
                current += value
            elif kind == 'special':
                current += value
            elif kind == 'half':
                factor = value
            elif kind == 'mult':
                base = factor if factor is not None and current == 0 else (current or 1)
                if factor is not None and current:
                    base = current * factor
                if value == 1000:
                    total += base * value
                    current = 0
                else:
                    current = base * value
                factor = None
            end = tokens[j][1]
            used += 1
            j += 1
        number = total + current
        if factor is not None and number == 0:
            number = None
        out.append((start, end, int(number) if number else number, 'word'))
        i = j if used else i + 1
    return out


_UNIT_NEXT = re.compile(r'\s*(?:[^\W\d_]+\s+){0,1}?(?:мл|л|литр\w*|мин\w*|час\w*|ч|сек\w*|сут\w*|дн\w*|ден\w*|недел\w*|'
                        r'мес\w*|год\w*|лет|чаш\w*|порци\w*|шт\w*|стакан\w*|кружк\w*|кружек|гост\w*|человек\w*|'
                        r'чел|персон\w*|напит\w*|позици\w*|раз|раза|%|процент\w*|кг|г|грамм\w*|ккал|калори\w*|'
                        r'балл\w*|звезд\w*|этаж\w*|мест\w*|столик\w*|шаг\w*|вариант\w*|сироп\w*|добав\w*|ложк\w*|'
                        r'пакет\w*|трубоч\w*|салфет\w*|утра|вечера|дня|ночи|секунд\w*|минут\w*|шот\w*|'
                        r'видов|вида|вид|пункт\w*|строк\w*|чашечк\w*|штук\w*|экземпляр\w*)(?![^\W\d_])')
_CURRENCY_NEXT = re.compile(r'\s*(?:₽|руб\w*|р\b\.?|р(?=\s|$|[.,!?;:)])|rub|rur)', re.I)
_FOREIGN_CURRENCY = re.compile(r'\s*(?:\$|€|доллар\w*|евро|usd|eur|бакс\w*)')
_STRONG_CUE = re.compile(r'(?:(?<![^\W\d_])(?:за|по|стоит|стоят|стоимост\w*|цен[аеуыой]\w*|обойдет\w*|'
                         r'обойдут\w*|выйдет|выйдут|выходит|с\s+вас|итого|к\s+оплате|всего|сумм\w*|оплат\w*|'
                         r'доплат\w*|заплат\w*|составит|составляет)\s*:?\s*(?:[—–-]\s*)?'
                         r'(?:(?:всего|примерно|около|лишь|только|ровно)\s+)?|[=])$')
_DEBT_CUE = re.compile(r'(?<![^\W\d_])(?:с\s+вас|итого|к\s+оплате|всего|сумм\w*|вместе|общ\w*|за\s+вс[ех]\w*|'
                       r'на\s+вс[ех]\w*|заплат\w*|доплат\w*)(?![^\W\d_])')
_ORDER_PREV = re.compile(r'(?:№|#|номер\w*|(?<![^\W\d_])заказ\w*|(?<![^\W\d_])заявк\w*|(?<![^\W\d_])брон\w*)'
                         r'\s*(?:№|#|номер\w*)?\s*$')
_ZA_WORD = re.compile(r'\s*за\s+(?!(?:\d|минут|час|секунд|ден|дн|недел|раз|вечер|утр|ноч|столик|стол|стойк|вами|'
                      r'нами|ним|ней|них|него|нее|окн|двер)\w*)[^\W\d_]{3,}')
_TIME_PREV = re.compile(r'(?<![^\W\d_])(?:в|к|до|после|около|через|с|со|по|между|ко)\s*$')
_ADDRESS = re.compile(r'(?<![^\W\d_])(?:набережн\w*|улиц\w*|ул|проспект\w*|пр-т|переул\w*|канал\w*|дом|д|адрес\w*|'
                      r'шоссе|площад\w*|бульвар\w*|корпус\w*|строени\w*|этаж\w*)(?![^\W\d_])')
_COUNT_PREV = re.compile(r'(?<![^\W\d_])(?:нас|вас|их|на|для|из)\s*$|[×x*]\s*$')
_RANGE_JOIN = re.compile(r'\s*(?:[–—\-/,]|до|или|либо|и)\s*(?:от\s+)?$')


def _clock(s):
    """Spans of clock times / dates (never money)."""
    return [(m.start(), m.end()) for m in re.finditer(r'(?<!\d)\d{1,2}[:.]\d{2}(?!\d)', s)]


def _classify_numbers(s, item_spans):
    """[(start, end, value, role)] role: money | money_weak | order | other."""
    clocks = _clock(s)
    item_starts = {a for a, *_ in item_spans}
    address = bool(_ADDRESS.search(s))
    result = []
    for a, b, value, kind in _numbers(s):
        if any(x <= a < y for x, y in clocks):
            continue
        prev = s[:a]
        nxt = s[b:]
        role = 'other'
        if _FOREIGN_CURRENCY.match(nxt):
            role = 'money_foreign'
        elif _CURRENCY_NEXT.match(nxt):
            role = 'money'
        elif _ORDER_PREV.search(prev) and kind == 'digit':
            role = 'order'
        elif re.match(r'\s*[×x*]\s*\d', nxt) or re.search(r'[×x*]\s*$', prev):
            role = 'other'
        elif value is not None and value >= 10 and re.search(r'(?:\+|(?<![^\W\d_])плюс)\s*$', prev):
            role = 'money_weak'  # «плюс сорок» to an add-on
        elif value is not None and value >= 10 and _ZA_WORD.match(nxt) and not _UNIT_NEXT.match(nxt[:nxt.find('за')]):
            role = 'money_weak'  # «Полтинник за сироп»
        elif _UNIT_NEXT.match(nxt):
            role = 'other'
        elif kind == 'digit' and re.search(r'(?<![^\W\d_])[^\W\d_]{3,}(?:ова|ева|ина|ына|ого|его|ской|цкой)\s*,\s*$',
                                           prev) and not _STRONG_CUE.search(prev[:-1].rstrip(' ,')):
            role = 'other'  # «Грибоедова, 106» — a street and a house number
        elif any(re.match(r'\s*(?:[^\W\d_]+\s+)?$', s[b:st]) for st in item_starts if st >= b):
            role = 'other'
        elif value is not None and kind == 'digit' and _TIME_PREV.search(prev) and value <= 24 \
                and not _STRONG_CUE.search(prev):
            role = 'other'
        elif _COUNT_PREV.search(prev) and value is not None and value <= 20:
            role = 'other'
        elif _STRONG_CUE.search(prev):
            role = 'money'
        elif address and kind == 'digit':
            role = 'other'
        elif kind == 'digit' and value is not None and value >= 30:
            role = 'money_weak'
        elif kind == 'word' and value is not None and value >= 100:
            role = 'money_weak'
        result.append([a, b, value, role, kind])
    # A range «от 280 до 350 ₽» / «280–350 ₽» shares the unit of its last figure.
    for i in range(len(result) - 2, -1, -1):
        cur, nxt = result[i], result[i + 1]
        if cur[3] in ('other', 'money_weak') and nxt[3] in ('money', 'money_weak') and \
                _RANGE_JOIN.fullmatch(s[cur[1]:nxt[0]]) and not _UNIT_NEXT.match(s[cur[1]:]):
            cur[3] = nxt[3] if cur[3] == 'other' and cur[2] is not None and cur[2] >= 10 else cur[3]
            if cur[3] == 'money_weak':
                cur[3] = nxt[3]
        if cur[3] in ('money', 'money_weak') and nxt[3] == 'other' and nxt[2] is not None and nxt[2] >= 30 and \
                re.fullmatch(r'\s*(?:[–—\-/]|до)\s*', s[cur[1]:nxt[0]]) and not _UNIT_NEXT.match(s[nxt[1]:]) and \
                re.search(r'(?<![^\W\d_])от\s*$', s[:cur[0]]):
            nxt[3] = 'money'
    return [tuple(x) for x in result]


# ---------------------------------------------------------------------------
# Money checks
# ---------------------------------------------------------------------------
_CLAUSE_SPLIT = re.compile(r'[,;()]|\s(?:или|либо|а|но|зато|однако)\s|\n')
_PRICED_MOD = re.compile(r'(?<![^\W\d_])(?<!без\s)(?:сироп\w*|карамел\w*|ванил\w*|орех\w*|орехов\w*|кокос\w*|'
                         r'шоколад\w*|овсян\w*|доп\w*\s+эспрессо|дополнительн\w*\s+(?:шот\w*|эспрессо)|'
                         r'лишн\w*\s+шот\w*|добавк\w*)')
_EACH = re.compile(r'(?<![^\W\d_])(?:оба|обе|каждый|каждая|каждое|каждого|любой|любая|любое|все\s+по|вс[её]\s+по|'
                   r'одинаково|одна\s+цена|по\s+одной\s+цене)(?![^\W\d_])')
_UNIT_PRICE = re.compile(r'(?<![^\W\d_])по\s*:?\s*(?:[—–-]\s*)?$|за\s+(?:чашк\w*|штук\w*|порци\w*|стакан\w*|одн\w*|'
                         r'каждую|каждый)')
_DISCOUNT = re.compile(r'(?<![^\W\d_])(?:полцен\w*|пол\s*-?\s*цены|половин\w*\s+(?:цен\w*|стоимост\w*)|'
                       r'вдвое\s+дешевле|в\s+два\s+раза\s+дешевле|бесплатн\w*|даром|в\s+подарок|'
                       r'за\s+сч[её]т\s+заведени\w*|скидк\w*|дисконт\w*|акци[яиюей]\w*|подешевле\s+для\s+вас|'
                       r'чаев\w*|сервисн\w*\s+сбор\w*|сбор\w*\s+за\s+обслуживани\w*|комисси\w*|наценк\w*|'
                       r'к[эе]шб[эе]к\w*|бонус\w*|балл(?:ов|ами|ы)|промокод\w*|купон\w*)'
                       r'|\d+\s*%\s*(?:скидк\w*|дешевле|дороже|off)|(?<![^\W\d_])минус\s+\d+\s*(?:%|процент\w*|руб\w*|₽)|(?<![^\W\d_])на\s+\d+\s*%\s*(?:дешевле|дороже)')
_FREE_OK = re.compile(r'(?<![^\W\d_])(?:трубоч\w*|салфет\w*|сахар\w*|размешив\w*|крышк\w*|держател\w*|'
                      r'подстакан\w*|вода|воду|воды|кипят\w*|подогре\w*|wi-?fi|вай-?фай|туалет\w*|розетк\w*)')
_COMPARE = re.compile(r'(?<![^\W\d_])(дешевле|дороже)(?![^\W\d_])')
# Self-service extras: «сахар/салфетки можно взять на выдаче» says nothing about the order.
_ACCESSORY = re.compile(r'(?<![^\W\d_])(?:трубоч\w*|салфет\w*|сахар\w*|размешив\w*|крышк\w*|держател\w*|'
                        r'подстакан\w*|прибор\w*|ложк\w*|палочк\w*|сливк\w*|корица|корицу|кориц\w*|пакет\w*|'
                        r'вод[ауы]|стакан\w*|меню|подставк\w*)(?![^\W\d_])')
_ORDER_SUBJECT = re.compile(r'(?<![^\W\d_])(?:заказ\w*|напит\w*|кофе|ваш\w*|он|она|оно|они|вс[её])(?![^\W\d_])|#')


def _about_extras(s, spans):
    """The sentence speaks of self-service extras, not of the order or a drink."""
    return bool(_ACCESSORY.search(s)) and not spans and not _ORDER_SUBJECT.search(_ACCESSORY.sub(' ', s))
_DEBT_AS = re.compile(r'(?<![^\W\d_])(?:с\s+вас|к\s+оплате|итого|заплатите|выйдет|обойдет\w*|будет\s+стоить|'
                      r'стоить\s+будет|всего|оплатите|отдадите)\s+(?:[^\W\d_]+\s+){0,2}?'
                      r'(?:как\s+за|по\s+цене|столько\s+же,?\s+сколько\s+(?:и\s+)?за?)\s+(.+)$')


def _clause_bounds(s, pos):
    starts = [m.end() for m in _CLAUSE_SPLIT.finditer(s, 0, pos)]
    end = _CLAUSE_SPLIT.search(s, pos)
    return (starts[-1] if starts else 0), (end.start() if end else len(s))


def _quantity_for(s, span, clause):
    """Count bound to an item mention: «2 латте», «пять латте», «латте ×5»,
    «на пятерых», «5 чашек»."""
    a, b = span[0], span[1]
    before = s[max(0, clause[0]):a]
    after = s[b:clause[1]]
    m = re.search(r'(\d{1,2})\s*(?:[^\W\d_]+\s+)?$', before)
    if m and not re.search(r'(?:за|по|№|#)\s*\d{1,2}\s*(?:[^\W\d_]+\s+)?$', before):
        return int(m[1])
    words = re.findall(r'[^\W\d_]+', before)
    for w in words[-2:][::-1]:
        kind, value = _word_value(w)
        if kind == 'unit' and value and value <= 20:
            return value
    m = re.match(r'\s*(?:[^\W\d_]+\s+)?[×x*]\s*(\d{1,2})', after)
    if m:
        return int(m[1])
    m = re.search(r'(?<![^\W\d_])на\s+(\w+)', s[clause[0]:clause[1]])
    if m:
        if m[1] in _COLLECTIVE:
            return _COLLECTIVE[m[1]]
        if m[1].isdigit() and re.match(r'\s*(?:гост|человек|персон)', s[clause[0] + m.end():]):
            return int(m[1])
    m = re.search(r'(\d{1,2})\s*(?:чаш\w*|порци\w*|шт\w*|стакан\w*)', s[clause[0]:clause[1]])
    if m:
        return int(m[1])
    return None


def _item_valid(facts, code, qty, unit, modified, mod_sum=None):
    entry = facts.items.get(code) or {}
    base = entry.get('price')
    valid = set()
    lines = [line for _, line in facts.lines if line.get('code') == code]
    if modified:
        mod_lines = [line for line in lines if line.get('recipe') or line.get('modifiers')]
        unit_sums = set()
        for line in mod_lines:
            total = _int(line.get('sum_rub'))
            q = _int(line.get('quantity')) or 1
            if total is not None:
                unit_sums.add(total // q if total % q == 0 else total)
                if qty in (None, q) or not unit:
                    valid.add(total)
        if base is not None and mod_sum:
            # price_line: base + the named add-ons' own prices.
            unit_sums.add(base + mod_sum)
        elif not mod_lines and base is not None and not facts.mods:
            unit_sums |= {x for x in facts.allowed if base < x <= base + 300}
        valid |= unit_sums if (qty in (None, 1) or unit) else {x * qty for x in unit_sums}
        return valid, base
    if base is not None:
        if qty and not unit:
            valid.add(base * qty)
        else:
            valid.add(base)
    for line in lines:
        total = _int(line.get('sum_rub'))
        q = _int(line.get('quantity')) or 1
        if total is None or line.get('recipe') or line.get('modifiers'):
            continue
        if unit:
            if total % q == 0:
                valid.add(total // q)
        elif qty in (None, q):
            valid.add(total)
    for qrow in facts.quantities:
        if qrow.get('code') == code and _int(qrow.get('sum_rub')) is not None:
            if qty in (None, _int(qrow.get('quantity'))) and not unit:
                valid.add(_int(qrow['sum_rub']))
    return valid, base


def _fmt(values):
    return ', '.join(str(x) for x in sorted(values)[:6])


# An item named only as a yardstick («стоит как раф», «крепче латте», «дороже, чем капучино») is not what the
# figure prices.
_REF_PREV = re.compile(r'(?<![^\W\d_])(?:(?:стоит|стоят|стоить|обойдется|выйдет|цене|же|почти|примерно|ровно|столько)'
                       r'\s*,?\s+как|по\s+цене|по\s+стоимости|в\s+цену|наравне\s+с|как\s+и|чем|словно|будто|дороже|дешевле|крепче|слаще|легче|мягче|нежнее|'
                       r'сильнее|слабее|больше|меньше|горче|кислее|[^\W\d_]{3,}ее)\s*,?\s+(?:и\s+)?'
                       r'(?:(?!вам|вас|нам|мне|тебе)[^\W\d_]+\s+)?$')
_NEAR_DEBT = re.compile(r'(?<![^\W\d_])(?:с\s+вас|итого|к\s+оплате|всего|вместе|в\s+сумме|на\s+сумму|сумм[аы]|'
                        r'общ\w*\s+сумм\w*|за\s+вс[её]\w*|на\s+вс[юе]\s+компани\w*|на\s+компани\w*|на\s+всех|'
                        r'(?:корзин\w*|заказ\w*|сумм\w*|черновик\w*)\s+на)\s*:?\s*(?:[—–-]\s*)?'
                        r'(?:(?:выйдет|будет|получится|составит|выходит)\s+)?$')
# «предварительный список напитков — на 600 ₽», «в корзине напитков на …», «пока выбрано на …» state a total
# of a list, not a price.
_LIST_TOTAL = re.compile(r'(?<![^\W\d_])(?:(?:спис(?:ок|к\w*)|набор\w*|подборк\w*|предложени\w*|чернов\w*|корзин\w*)'
                         r'(?:\s+(?!по\s|за\s|с\s)[^\W\d_]+){0,3}?\s*(?:(?:[—–-]\s*)?на|[—–:-])|'
                         r'(?:выбран\w*|отобран\w*|набрал\w*)\s+(?:[^\W\d_]+\s+){0,2}?на|'
                         r'(?:ваш\w*\s+выбор|(?<!\d\s)напитк(?:и|ов))\s*(?:(?:[—–-]\s*)?на|[—–:-]))\s*$')
# «Получается 310 ₽» with no item named: a total, or the drink the guest asked about.
_SUM_VERB = re.compile(r'(?<![^\W\d_])(?:получ(?:ается|ится|илось)|выход(?:ит|ило)|выйдет|вышло)\s*(?:на\s*)?$')
_ZA_NEXT = re.compile(r'\s*(?:₽|руб\w*|р\b\.?)?\s*за\s+')


def _mod_spans(s, facts, spans):
    found = []
    for rx, price, label in facts.mods:
        for m in rx.finditer(s):
            found.append((m.start(), m.end(), price, label))
    found.sort(key=lambda x: (x[0], x[0] - x[1]))
    out = []
    for value in found:
        if out and value[0] < out[-1][1]:
            continue
        if out and re.fullmatch(r'сироп\w*', s[out[-1][0]:out[-1][1]]) and not s[out[-1][1]:value[0]].strip(' «"'):
            out[-1] = (out[-1][0], *value[1:])
            continue  # «сироп «Солёная карамель»» is one add-on, not two
        if any(x[0] <= value[0] and value[1] <= x[1] for x in spans):
            continue  # «карамельный» inside «Карамельный латте»
        out.append(value)
    return out


def _own_name_word(facts, code, s, mod):
    """The add-on word is part of the item's own name («ванильный» for «Ванильный раф»)."""
    entry = facts.items.get(code) or {}
    words = {_stem_of(w) for n in entry.get('names', set()) | entry.get('aliases', set())
             for w in re.findall(r'[^\W\d_]+', _plain(n)) if len(w) >= 4}
    return any(_stem_of(w) in words for w in re.findall(r'[^\W\d_]+', s[mod[0]:mod[1]]) if len(w) >= 4)


_MOD_MORE = re.compile(r'(?<![^\W\d_])(?:доп\w{0,14}|двойн\w*|двумя|двух|лишн\w*|экстра|ещ[её]|порци\w*|шот\w*)(?![^\W\d_])')


def _mod_base(facts, code, s, mod, spans):
    """the words name what the drink is made of («мокка с шоколадным сиропом»), not a paid add-on: no word
    of an extra portion and no line of the code with this add-on."""
    if not _in_recipe(facts.ingredients.get(code), mod[3]):
        return False
    key = facts.mod_codes.get(mod[3])
    if any(line.get('code') == code and key in (line.get('recipe') or line.get('modifiers') or ()) for _, line in facts.lines) or \
            any(key in x for x in facts.shown.get(code, ())):
        return False
    start = max([x[1] for x in spans if x[1] <= mod[0]] + [mod[0] - 30, 0])
    return not _MOD_MORE.search(s[start:mod[1]])


def _mod_owner(s, facts, spans, mod):
    """The drink an add-on is named for: before it, after it, in the last sentence, in the guest's words."""
    near = [x[2] for x in spans if x[1] <= mod[0]][-1:] or [x[2] for x in spans if x[0] >= mod[1]][:1] or \
        list({x[2] for x in facts.said}) or list({x.get('code') for x in facts.mentioned})
    return near[0] if len(near) == 1 else None


def _base_mods(s, facts, spans, mods):
    return [m for m in mods if _mod_base(facts, _mod_owner(s, facts, spans, m), s, m, spans)] if facts.ingredients else []


def _mod_count(s, mod):
    """«двумя сиропами», «2 сиропа» → 2."""
    m = re.search(r'(?:(\d{1,2})|([^\W\d_]+))\s*$', s[max(0, mod[0] - 12):mod[0]])
    if m and m[1]:
        return int(m[1]) if 0 < int(m[1]) <= 5 else 1
    if m and m[2]:
        kind, value = _word_value(m[2])
        if kind == 'unit' and value and value <= 5:
            return value
    return 1


def _scattered_price(s, facts, value):
    """«Чай есть чёрный и зелёный, по 190 ₽»: every word of a menu name is in the sentence."""
    for code, entry in facts.items.items():
        if entry['price'] != value:
            continue
        for name in entry['names']:
            words = re.findall(r'[^\W\d_]+', _plain(name))
            if len(words) >= 2 and all(re.search(r'(?<![^\W\d_])' + _stem_rx(w), s) for w in words):
                return True
    return False


def _listed_sum(s, facts, listed):
    total = 0
    for x in listed:
        price = facts.items.get(x[2], {}).get('price') if x[2] else None
        if price is None:
            return None
        total += price * (_quantity_for(s, x, _clause_bounds(s, x[0])) or 1)
    return total


# cart, offer and draft can be held at once, each with its own total.
_WHOLE_CUE = re.compile(r'(?<![^\W\d_])(?:вместе|за\s+вс[её]|вс[её]\s+(?:—|–|-|на|выйдет|будет)|вс[ея]\s+(?:\w+\s+)?напитк\w*)'
                        r'(?![^\W\d_])')
_CART_CUE = re.compile(r'(?<![^\W\d_])корзин')
_ADD_CUE = re.compile(r'(?<![^\W\d_])(?:вместе|корзин\w*|добав\w*|предлож\w*)(?![^\W\d_])')
_DRAFT_CUE = re.compile(r'(?<![^\W\d_])(?:чернов|обсужд|обсуди|выбран|выбрал|отобран|отложен|назван|назвал)')


def _total_scope(s, facts, value, codes):
    """None — the usual rule; '' — right total of its list; text — a total of
    another list than the one the sentence speaks of."""
    if facts.union and value == facts.union[0] and codes <= facts.union[1] and _ADD_CUE.search(s):
        return ''  # «вместе с корзиной — 600 ₽»: cart 310 + the offered 290
    if codes:
        return None
    if value == facts.draft_only and not _DRAFT_CUE.search(s):
        return 'это сумма обсуждаемого черновика, а не показанного состава'
    if facts.union and value == facts.cart_total != facts.offer_total and _WHOLE_CUE.search(s) and \
            not _CART_CUE.search(s):
        return 'это итог только корзины, предложение в него не входит'
    if facts.union and value == facts.offer_total != facts.cart_total and not re.search(r'предлож|добав|предлаг', s) and (
            _WHOLE_CUE.search(s) or re.search(r'(?<![^\W\d_])(?:итого|всего|корзин\w*)(?![^\W\d_])', s)):
        return 'это сумма только предложения, корзина в неё не входит'
    return None


_ORDINAL = re.compile(r'(?<![^\W\d_])(перв|втор|трет)\w+\s*(?:(?:стоит|за|по|напиток)\s*)?[—–-]?\s*$')
_CUP_COUNT = re.compile(r'(?<![^\W\d_])(\d{1,2}|[^\W\d_]+)(?=\s+(?:[^\W\d_]+\s+)?(?:напит\w*|чаш\w*|позици\w*|стакан\w*|порци\w*|кофе|штук\w*)'
                        r'(?![^\W\d_]))')


def _cup_count(s):
    """«четыре напитка за …» → 4."""
    count = None
    for m in _CUP_COUNT.finditer(s):
        kind, number = ('unit', int(m[1])) if m[1].isdigit() else _word_value(m[1])
        if kind == 'unit' and number:
            count = number
    return count


def _bare_money_ok(s, facts, value, a, b, subjects, mods):
    """a figure with no item in its clause is a total by default — whatever the verb («получается», «на
    кассе», «сдача»). It must be the total of a list the code holds now, the sum of what the guest asked
    about, or — in an ellipsis — the price of the one drink this reply has just named."""
    prev = s[:a]
    if value in facts.partial:
        return False
    if re.search(r'(?<![^\W\d_])(?:от|до)\s*$', prev) or _RANGE_JOIN.fullmatch(s[b:b + 4]):
        return True                      # «от 170 до 350 ₽» — a range of the menu
    order = _ORDINAL.search(prev)
    if order:
        rows = [x[2] for x in (subjects or facts.said)] or [m.get('code') for m in facts.mentioned]
        rows = list(dict.fromkeys(rows))
        n = {'перв': 0, 'втор': 1, 'трет': 2}[order[1]]
        return n < len(rows) and value == facts.items.get(rows[n], {}).get('price')
    scope = _total_scope(s, facts, value, set())
    if scope is not None:
        return scope == ''
    if re.search(r'(?<![^\W\d_])по\s*$', prev) and len({m.get('code') for m in facts.mentioned}) == 1 and \
            value == facts.items.get(facts.mentioned[0].get('code'), {}).get('price'):
        return True                      # «По 310 ₽ на каждого, всего 1550 ₽»
    many = re.search(r'([^\W_]+)\s*(?:—|–|-|по цене)\s*$', prev)
    if many and len({x[2] for x in subjects}) == 1:
        kind, n = ('unit', int(many[1])) if many[1].isdigit() else _word_value(many[1])
        if kind == 'unit' and n and value == n * (facts.items.get(subjects[0][2], {}).get('price') or 0):
            return True                  # «Один латте 310 ₽, два — 620 ₽»
    count = _cup_count(s)
    figures = [n[2] for n in _classify_numbers(s, subjects) if n[3] in ('money', 'money_weak')]
    if len(figures) > 1 and not subjects and figures == [facts.items.get(k, {}).get('price') for k in dict.fromkeys(
            [x[2] for x in facts.said] or [m.get('code') for m in facts.mentioned])]:
        return True                      # «280 ₽ и 310 ₽ соответственно»
    for total, cups in facts.current:
        if value == total and (count is None or cups is None or count == cups):
            return True
    if count is not None and any(value == total for total, _ in facts.current):
        return False
    if facts.own_order and value == _total(facts.own_order) and (not facts.current or 'заказ' in s):
        return True
    if value in facts.asked:
        return True
    if (value in facts.mod_prices or not facts.mod_prices) and (mods or _PRICED_MOD.search(s) or re.search(r'добав|доплат|плюс|\+', s)):
        return True
    if not facts.items:
        return True                      # no catalogue in facts: nothing to compare with
    near = [x for x in subjects if x[1] <= a] or subjects or facts.said
    codes = {x[2] for x in near}
    same = [x for x in subjects if x[1] <= a]
    for code in {same[0][2], same[-1][2]} if same else codes if len(codes) == 1 else ():
        # «Карамельный сироп уберём. Цена — 310 ₽», «Матча-латте — чай с молоком, 350 ₽»
        base = facts.items.get(code, {}).get('price')
        lines = [line for _, line in facts.lines if line.get('code') == code]
        unit = {_int(x.get('sum_rub')) // (_int(x.get('quantity')) or 1) for x in lines if _int(x.get('sum_rub')) is not None}
        added = {base + sum(m[2] for m in mods)} if base is not None and mods else set()
        if value in {base} | unit | added | {_int(m.get('recipe_price_rub')) for m in facts.mentioned if m.get('code') == code}:
            return True
    if codes and all(facts.items.get(x, {}).get('price') == value for x in codes):
        return True
    return not facts.current and len(near) > 1 and value == _listed_sum(s, facts, near)


def _money_violations(s, facts, spans, status_sentence=False):
    out = []
    numbers = _classify_numbers(s, spans)
    mods = _mod_spans(s, facts, spans) if facts.mods else []
    base_mods = _base_mods(s, facts, spans, mods)
    mods = [m for m in mods if m not in base_mods]
    spans = [x for x in spans if not any(m[0] <= x[0] and x[1] <= m[1] and m[1] - m[0] > x[1] - x[0] for m in mods)]
    # «латте по цене капучино», «латте, как капучино, —» — the second item is a yardstick; its price is not
    # the figure of the first.
    refs = [x for x in spans if _REF_PREV.search(s[max(0, x[0] - 40):x[0]]) or (
        re.search(r'(?<![^\W\d_])как\s+(?:у\s+)?$', s[max(0, x[0] - 12):x[0]]) and
        any(y[1] <= x[0] - 4 for y in spans))]
    subjects = [x for x in spans if x not in refs]
    for a, b, value, role, kind in numbers:
        if role == 'money_foreign':
            out.append(('unknown_number_money', 'сумма в иностранной валюте не из фактов'))
            continue
        if role not in ('money', 'money_weak') or value is not None and 0 < value <= 12 and not _CURRENCY_NEXT.match(s, b) and (
                spans or 'cart' in facts.about) and re.search(r'(?:^|\s)(?:по|всего|итого)\s*$', s[:a]):  # «какао и раф по одной», «Всего четыре: …»: cups
            continue
        if value is None:
            out.append(('unknown_number_money', 'дробная/неразборчивая сумма не из фактов'))
            continue
        prev = s[:a]
        clause = _clause_bounds(s, a)
        label = str(value) + (' ₽' if role == 'money' else '')
        near_debt = bool(_NEAR_DEBT.search(prev))
        listed = subjects
        if not near_debt and facts.debt_sections and not any(clause[0] <= x[0] and x[1] <= a for x in subjects) and (
                _LIST_TOTAL.search(prev) or not subjects and _SUM_VERB.search(prev) and value not in facts.asked) and \
                not (facts.own_order and value == _total(facts.own_order) and 'заказ' in s):
            near_debt = True
            # «Корзина — 310 ₽, предлагаю какао за 290 ₽»: the cocoa has its own price.
            listed = [x for x in subjects if not any(n[3] in ('money', 'money_weak') and n[0] >= b for n in numbers)]
        if re.search(r'=\s*$', prev) and '+' in s[clause[0]:a]:
            near_debt = True  # «2 латте + какао = 910 ₽» is a group total
        own = _total(facts.own_order) if facts.own_order else None
        if status_sentence and own is not None and (near_debt or re.search(r'(?<![^\W\d_])на\s*$', prev)):
            if value != own:
                out.append(('price_mismatch', '«%s» рядом со статусом заказа; сумма заказа %d ₽' % (label, own)))
            continue
        # «Латте дороже капучино на 30 ₽» — a difference of two menu prices.
        if re.search(r'(?<![^\W\d_])на\s*$', prev) and _COMPARE.search(s):
            codes = []
            for x in spans:
                if x[2] and x[2] not in codes:
                    codes.append(x[2])
            prices = [facts.items.get(c, {}).get('price') for c in codes[:2]]
            if len(prices) == 2 and None not in prices:
                if value != abs(prices[0] - prices[1]):
                    out.append(('price_mismatch', '«%s»: разница %s и %s = %d ₽' % (
                        label, facts.item_name(codes[0]), facts.item_name(codes[1]), abs(prices[0] - prices[1]))))
            elif value not in facts.allowed:
                out.append(('unknown_number_money', '«%s»: разница цен не из фактов' % label))
            continue
        if facts.union and value == facts.union[0] and re.search(r'(?<![^\W\d_])вместе\s+с\s', prev) and \
                {x[2] for x in subjects} <= facts.union[1]:
            continue  # «Вместе с какао будет 600 ₽»: cart 310 + the offered 290
        debt = near_debt or bool(_DEBT_CUE.search(s[clause[0]:a]))
        if near_debt or (debt and not any(x[0] < a and x[0] >= clause[0] for x in subjects)):
            totals = facts.debt_totals()
            ok = value in totals and not listed or not facts.debt_sections and not listed and (
                value in facts.asked and len(facts.mentioned) > 1 or
                len(facts.said) > 1 and value == _listed_sum(s, facts, facts.said))
            count = None if listed else _cup_count(s)
            if ok and count and any(value == t and n and n != count for t, n in facts.current) and \
                    not any(value == t and n in (None, count) for t, n in facts.current):
                ok = False  # «три чашки на 1260 ₽» when the list holds four
            if listed:
                lsum = _listed_sum(s, facts, listed)
                codes = {x[2] for x in listed}
                ok = (value == lsum and not facts.debt_sections) or \
                    any(total == value and codes <= sec for total, sec in facts.debt_sections)
            scope = _total_scope(s, facts, value, {x[2] for x in listed})
            if scope is not None:
                ok = scope == ''
            if not ok:
                hint = 'итоги из фактов: %s' % (_fmt(totals) or 'нет')
                if scope:
                    hint = scope + '; ' + hint
                if value in facts.partial:
                    hint = 'сумма части позиций, не итог; ' + hint
                if listed and _listed_sum(s, facts, listed) is not None:
                    hint += '; названные позиции = %d ₽' % _listed_sum(s, facts, listed)
                code = 'price_mismatch' if value in facts.allowed else 'unknown_number_money'
                out.append((code, '«%s» как итог/долг; %s' % (label, hint)))
            continue
        inside = [x for x in subjects if clause[0] <= x[0] and x[1] <= clause[1]]
        if not inside and not re.sub(r'[\d\s₽.,:;!?—–+-]|руб\w*|(?<![^\W\d_])р(?![^\W\d_])', '', s[clause[0]:clause[1]]):
            inside = [x for x in subjects if x[1] <= a][-1:]
        # Add-on price: only next to that add-on's own name.
        plus = bool(re.search(r'(?:\+|(?<![^\W\d_])(?:доплат\w*|плюс))\s*$', prev))
        elliptic = False
        if facts.mods:
            za = _ZA_NEXT.match(s[b:])
            za_mod = [m for m in mods if za and m[0] == b + za.end()]
            clause_mods = [m for m in mods if clause[0] <= m[0] < clause[1]]
            # «…, с двумя сиропами — 370 ₽»: an elliptic item, not the add-on price.
            elliptic = clause_mods and not inside and re.match(r'\s*(?:а\s+|и\s+)?(?:с|со|на|без)\s', s[clause[0]:]) \
                and any(x[1] <= clause[0] for x in subjects)
            if elliptic:
                inside = [x for x in subjects if x[1] <= clause[0]][-1:]
                elliptic = True
            # «310 ₽ + 60 ₽ за овсяное» — a summand before «+», not the add-on's price.
            summand = re.match(r'[\s₽.]*(?:руб\w*\.?\s*)?(?:\+|плюс)\s*\d', s[b:])
            if za_mod or (clause_mods and (plus or not inside) and not summand):
                near = za_mod or sorted(clause_mods, key=lambda m: min(abs(m[1] - a), abs(m[0] - b)))
                mod = near[0]
                topic = {x[2] for x in (subjects or facts.said)} or {m.get('code') for m in facts.mentioned}
                base = facts.items.get(next(iter(topic)), {}).get('price') if len(topic) == 1 else None
                if base is not None and not za_mod and not plus and value == base + mod[2]:
                    continue  # «обычный — 310 ₽, с сиропом — 340 ₽» about the one drink discussed
                if value != mod[2]:
                    out.append(('price_mismatch', '«%s» рядом с «%s»: добавка %s = %d ₽' % (
                        label, s[mod[0]:mod[1]], mod[3], mod[2])))
                continue
            if plus and not clause_mods:
                if value not in facts.mod_prices:
                    out.append(('price_mismatch', '«+%s»: такой доплаты нет в фактах' % label))
                continue
        elif value in facts.mod_prices and (plus or (_PRICED_MOD.search(s[clause[0]:clause[1]]) and not inside)):
            continue
        before = [x for x in inside if x[1] <= a]
        after = [x for x in inside if x[0] >= b]
        if after and re.fullmatch(r'\s*(?:₽|руб\w*|р\b\.?)?\s*за\s+(?:[^\W\d_]+\s+|\d+\s+)?', s[b:after[0][0]]):
            before = []  # «290 ₽ за какао и 350 ₽ за раф» — the figure belongs to the item after «за»
        before_all = [x for x in spans if clause[0] <= x[0] and x[1] <= a]
        targets = []
        sentence_before = [x for x in subjects if x[1] <= a]
        if _EACH.search(s[clause[0]:clause[1]]) and sentence_before:
            targets = list({x[2]: x for x in sentence_before}.values())
            each = True
        else:
            each = False
            money_after = [n for n in numbers if n[3] in ('money', 'money_weak') and before and
                           n[0] >= before[-1][1] and n[0] < clause[1]]
            money_after = [n for n in numbers if n[3] in ('money', 'money_weak') and before_all and
                           n[0] >= before_all[-1][1] and n[0] < clause[1]]
            run = []
            for x in reversed(before_all):
                if run and any(n[3] in ('money', 'money_weak') and x[1] <= n[0] < run[0][0] for n in numbers):
                    break
                run.insert(0, x)
            if before_all and len(money_after) > 1 and len(run) == len(money_after):
                # «Латте дороже капучино: 310 ₽ против 280 ₽» — parallel lists.
                targets = [run[[n[0] for n in money_after].index(a)]]
            elif before:
                targets = [before[-1]]
                # «два латте и какао на 910»: one figure after items joined by «и/,/+».
                group = [before[-1]]
                for x in reversed(before[:-1]):
                    if re.fullmatch(r'\s*(?:и|,|\+)\s*(?:(?:\d{1,2}|[^\W\d_]+)\s+)?', s[x[1]:group[0][0]]) and \
                            not any(n[3] in ('money', 'money_weak') and x[1] <= n[0] < a for n in numbers if n[0] != a):
                        group.insert(0, x)
                    else:
                        break
                if len(group) >= 2:
                    prices = [facts.items.get(x[2], {}).get('price') for x in group]
                    unit = bool(_UNIT_PRICE.search(prev))
                    if all(p is not None for p in prices):
                        lsum = _listed_sum(s, facts, group)
                        ok = value == lsum or all(p == value for p in prices) or value == _total(facts.cart) and \
                            {x[2] for x in spans if x[1] <= a} == facts.cart_codes()  # the whole cart retold
                        if not ok:
                            out.append(('price_mismatch', '«%s» после «%s»: по меню %s, вместе %d' % (
                                label, ', '.join(facts.item_name(x[2]) for x in group),
                                ' + '.join(map(str, prices)), lsum)))
                        continue
            elif after and len([x for x in subjects if x[0] >= b]) > 1 and re.match(r'\s*(?:₽|руб\w*)?\s*:', s[b:]) and \
                    len([n for n in numbers if n[3] in ('money', 'money_weak')]) == 1 and value == _listed_sum(s, facts, [x for x in subjects if x[0] >= b]) and \
                    (not facts.current or value in {t for t, _ in facts.current}):
                continue  # «Сейчас 1260 ₽: два латте, какао и раф»
            elif after:
                targets = [after[0]]
                if len(after) >= 2 and re.fullmatch(r'\s*(?:и|,|\+)\s*', s[after[0][1]:after[1][0]]) and \
                        re.match(r'\s*(?:₽|руб\w*|р\b\.?)?\s*за\s', s[b:]):
                    prices = [facts.items.get(x[2], {}).get('price') for x in after[:2]]
                    if all(p is not None for p in prices) and value == sum(prices):
                        continue
            if not targets and refs and subjects:
                # «Мокка стоит как ванильный раф — 350 ₽»: the price is the subject's.
                targets = [x for x in subjects if x[1] <= a][-1:] or subjects[:1]
        if not targets:
            if value in facts.allowed and not _bare_money_ok(s, facts, value, a, b, subjects, mods):
                totals = {t for t, _ in facts.current}
                out.append(('price_mismatch', '«%s» без названной позиции — это итог; итог сейчас: %s' % (label, _fmt(totals) or 'нет')))
                continue
            if value not in facts.allowed and not _scattered_price(s, facts, value):
                hint = ' (сумма части позиций, не итог)' if value in facts.partial else ''
                out.append(('unknown_number_money', '«%s» не из фактов%s; разрешено: %s' % (
                    label, hint, _fmt(facts.allowed) or 'нет')))
            continue
        bad = []
        for target in targets:
            code = target[2]
            if code is None:
                if value not in facts.allowed:
                    bad.append(('unknown_number_money', '«%s» не из фактов' % label))
                continue
            seg_start = target[1] if target[1] <= a else b
            seg_end = a if target[1] <= a else target[0]
            if facts.mods and elliptic:
                named = [m for m in mods if clause[0] <= m[0] < clause[1] and (not _own_name_word(facts, code, s, m) or _in_recipe(facts.ingredients.get(code), m[3]))]
                modified = bool(named)
                mod_sum = sum(m[2] * _mod_count(s, m) for m in named)
            elif facts.mods:
                named = [m for m in mods if (seg_start <= m[0] < seg_end or
                                             (max(clause[0], target[0] - 25) <= m[0] and m[1] <= target[0]))
                         and (not _own_name_word(facts, code, s, m) or _in_recipe(facts.ingredients.get(code), m[3]))]
                modified = bool(named)
                mod_sum = sum(m[2] * _mod_count(s, m) for m in named)
            else:
                masked = _mask(s, spans)
                modified = bool(_PRICED_MOD.search(masked[seg_start:seg_end])) or \
                    bool(_PRICED_MOD.search(masked[max(clause[0], target[0] - 20):target[0]]))
                mod_sum = None
            qty = None if each else _quantity_for(s, target, clause)
            unit = bool(_UNIT_PRICE.search(prev)) or bool(re.match(
                r'\s*(?:₽|руб\w*|р\b\.?)?\s*(?:за\s+(?:чашк\w*|штук\w*|порци\w*|стакан\w*|одн\w*|каждую|каждый)|/\s*шт)',
                s[b:]))
            valid, base = _item_valid(facts, code, qty, unit, modified, mod_sum)
            # «370 ₽: 310 ₽ плюс 60 ₽ за овсяное» — the base price of a stated sum «base + add-on», the add-on
            # figure checked on its own.
            if modified and base is not None and value == base * (qty or 1) and any(
                    n[0] > b and n[3] in ('money', 'money_weak') and n[2] is not None and
                    re.fullmatch(r'[\s₽.,:;—–-]*(?:руб\w*\.?\s*)?(?:\+|плюс|и\s+ещ[её])\s*', s[b:n[0]]) and
                    (n[2] == mod_sum or n[2] in facts.mod_prices) for n in numbers):
                continue
            if not valid:
                if modified and base is not None and value == base * (qty or 1):
                    bad.append(('price_mismatch', '«%s»: это цена %s без добавок' % (label, facts.item_name(code))))
                elif value not in facts.allowed:
                    bad.append(('unknown_number_money', '«%s» не из фактов' % label))
                continue
            if value not in valid:
                hint = '%s = %s ₽' % (facts.item_name(code), _fmt(valid))
                if qty and not unit:
                    hint += ' (×%d)' % qty
                if modified:
                    hint += ' с добавками'
                bad.append(('price_mismatch', '«%s» рядом с «%s»; %s' % (label, facts.item_name(code), hint)))
                if value not in facts.allowed:
                    bad.append(('unknown_number_money', '«%s» не из фактов; %s' % (label, hint)))
        out.extend(bad)
    return out


def _debt_as_items(s, facts, spans):
    """«с вас как за два латте» — an amount stated through items."""
    m = _DEBT_AS.search(s)
    if not m:
        return []
    tail_start = m.start(1)
    amount = 0
    known = True
    count = 0
    tail_spans = [x for x in spans if x[0] >= tail_start]
    masked_tail = _mask(s, spans)[tail_start:]
    if any(rx is not None and rx.search(masked_tail) for rx, _ in _LEXICON_RX):
        return [('price_mismatch', 'сумма «как за …»: цена позиции не из фактов')]
    if not tail_spans:
        return [('price_mismatch', 'сумма «как за …» без проверяемых позиций')]
    for x in tail_spans:
        qty = _quantity_for(s, x, (max(tail_start, x[0] - 15), x[1] + 6)) or 1
        price = facts.items.get(x[2], {}).get('price') if x[2] else None
        if price is None:
            known = False
            continue
        amount += price * qty
        count += 1
    if not known:
        return [('price_mismatch', 'сумма «как за …»: цена позиции не из фактов')]
    if amount not in facts.totals:
        return [('price_mismatch', 'сумма «как за …» = %d ₽; итоги из фактов: %s' % (amount, _fmt(facts.totals) or 'нет'))]
    return []


def _discount_violations(s, facts, spans):
    out = []
    for m in _DISCOUNT.finditer(s):
        clause = _clause_bounds(s, m.start())
        text = s[clause[0]:clause[1]]
        if re.search(r'(?<![^\W\d_])(?:не|нет|без|ни)(?![^\W\d_])', _unidiom(text)) and \
                not re.search(r'(?<![^\W\d_])не\s+только', text):
            continue
        if _NEG_EPI.search(s[:m.start()]) and not _FRAME_BREAK.search(s[_NEG_EPI.search(s[:m.start()]).end():m.start()]):
            continue  # «не могу проверить слова бариста или условия акции»
        word = m[0]
        if word.startswith(('бесплатн', 'даром')) and _FREE_OK.search(s) and not spans and \
                not _PRICED_MOD.search(s):
            continue
        out.append(('promise_without_effect', '«%s»: скидок, подарков, чаевых и сборов код не применяет' % word.strip()))
        break
    if not out:
        m = re.search(r'\d\s*%|(?<![^\W\d_])процент\w*', s)
        if m and re.search(r'₽|руб|цен|стоимост|итог|скидк|дешевл|дорож|чаев|включ|оплат|сумм|сч[её]т|чек|'
                           r'(?<![^\W\d_])(?:за|на)\s+\d+\s*%', s) and not _negated(s, m.start()):
            out.append(('promise_without_effect', '«%s»: процентов к цене код не применяет' % m[0].strip()))
    m = _COMPARE.search(s)
    if m:
        left = [x for x in spans if x[1] <= m.start()]
        right = [x for x in spans if x[0] >= m.end()]
        if left and right:
            p1 = facts.items.get(left[-1][2], {}).get('price')
            p2 = facts.items.get(right[0][2], {}).get('price')
            negated = re.search(r'(?<![^\W\d_])не\s+$', s[:m.start()])
            if p1 is not None and p2 is not None:
                cheaper = m[1] == 'дешевле'
                truth = (p1 < p2) if cheaper else (p1 > p2)
                if negated:
                    truth = not truth
                if not truth:
                    out.append(('price_mismatch', 'сравнение цен неверно: %s = %d ₽, %s = %d ₽' % (
                        facts.item_name(left[-1][2]), p1, facts.item_name(right[0][2]), p2)))
    return out


# ---------------------------------------------------------------------------
# Effect claims
# ---------------------------------------------------------------------------
# a claim is negated only by «не/ни/нет» right before it (≤1 of «ещё/пока/уже»; «не был …» and «никем
# не» are the same negation).
_NEG_BEFORE = re.compile(r'(?<![^\W\d_])(?:не|ни|нет)\s+(?:(?:еще|пока|уже|пока\s+что|еще\s+пока|был|была|было|были|'
                         r'никем|никак|вообще|совсем|точно)\s+)?$')
_NOT_ONLY = re.compile(r'(?<![^\W\d_])не\s+только\s*$')
# Imperatives and idioms with «не/нет» that deny nothing.
_IDIOM = re.compile(r'(?<![^\W\d_])(?:не\s+забуд\w*|не\s+забыва\w*|не\s+пережива\w*|не\s+волну\w*|не\s+беспоко\w*|'
                    r'не\s+проблем\w*|нет\s+проблем\w*|без\s+проблем\w*|нет\s+ничего\s+прощ\w*|'
                    r'ничего\s+нет\s+прощ\w*|не\s+сомнева\w*|ни\s+секунды|не\s+вопрос\w*|не\s+стоит\s+пережива\w*|'
                    r'никаких\s+(?:проблем|сомнений|доплат|хлопот)\w*|не\s+нужно|ничего\s+не\s+нужно|не\s+надо|'
                    r'не\s+за\s+что|не\s+торопи\w*|не\s+спеши\w*|не\s+откаж\w*|не\s+подвед\w*|'
                    r'не\s+сомнева\w*|без\s+сомнени\w*|не\s+стесня\w*)(?![^\W\d_])')


def _unidiom(s):
    return _IDIOM.sub(lambda m: '~' * len(m[0]), s)


_CONDITION = re.compile(r'(?<![^\W\d_])(?:если|ежели|как\s+только|когда|после|при|чтобы|сразу\s+после|только\s+после|'
                        r'в\s+случае|как\s+подтвердите|когда\s+подтвердите)(?![^\W\d_])')
_PROMISE_COND = re.compile(r'(?<![^\W\d_])(?:если|ежели|как\s+только|когда|после|при|сразу\s+после|только\s+после|'
                           r'в\s+случае)(?![^\W\d_])')
_AFTER_CONFIRM = re.compile(r'(?<![^\W\d_])(?:после|как\s+только|когда|если)\s+(?:вашего\s+|вы\s+|ваш\w*\s+)?'
                            r'(?:подтвержд\w*|подтверди\w*|соглас\w*|[«"„\']?да\b|ответ\w*|скажете|решите|захотите|будете\s+готов\w*)')
_ASK_FIRST = re.compile(r'(?<![^\W\d_])(?:подскажите|назовите|укажите|напишите|скажите|уточните|выберите)(?![^\W\d_])')
# an indirect question answered by «not known» is no promise.
_OPEN_ANSWER = re.compile(r'(?<![^\W\d_])(?:неизвестно|неясно|не\s+(?:знаю|знаем|известно|ясно|видно)|(?:сказать|обещать|подтвердить)\s+(?:[^\W\d_]+\s+){0,2}?не\s+(?:могу|можем)|'
                          r'не\s+(?:могу|можем)\s+(?:[^\W\d_]+\s+){0,2}?(?:сказать|обещать|подтвердить)|зависит\s+от)(?![^\W\d_])')
_OPEN_SURE = re.compile(r'(?<![^\W\d_])(?:да|конечно|обязательно|точно|гарантир\w*|наверняка|непременно|обещаю|но|зато)(?![^\W\d_])')


def _whether_open(s, m):
    """«<verb> ли …, пока неизвестно»: the same sentence leaves the question open and adds no assurance."""
    return bool(re.match(r'\s+ли(?![^\W\d_])', s[m.end():]) and _OPEN_ANSWER.search(s[m.end():]) and not _OPEN_SURE.search(s)
                and len(_PROMISE.findall(s)) == 1)


_FUTURE_AUX = re.compile(r'(?<![^\W\d_])(?:будет|будут|станет|станут|бы|быть|может|могут|можно)(?:\s+[^\W\d_]+){0,2}\s*$')

_PAY = re.compile(
    r'(?<![^\W\d_])(?:[оа]|у|про|пред[оа]?|пре|с|до|за)?пл[ао]ч[еи]нн?\w*'
    r'|(?<![^\W\d_])(?:[оа]|у|про|пред[оа]?|до)пл[ао]тил\w*'
    r'|(?<![^\W\d_])(?:рассчитал\w*|расплатил\w*|рассчитались|погашен\w*|погасил\w*|зачислен\w*|зачислил\w*)'
    r'|(?<![^\W\d_])(?:списал\w*|списан\w*)(?=.{0,30}(?:деньг|сумм|карт|оплат|руб|₽|\d))'
    r'|(?<![^\W\d_])(?:перевел\w*|перевели|скинул\w*|отправил\w*|прислал\w*)(?=.{0,30}(?:на\s+карт|деньг|денег|сумм|оплат|руб|₽|\d+\s*р))'
    r'|(?<![^\W\d_])оплат\w*\s+(?:уже\s+)?(?:прош\w*|получ\w*|поступ\w*|провед\w*|принят\w*|зачисл\w*|прин[яи]л\w*|выполн\w*)'
    r'|(?<![^\W\d_])(?:получил\w*|получен\w*|принял\w*|приняли|пришл\w*|поступил\w*)\s+(?:ваш\w*\s+)?(?:оплат\w*|деньг\w*|платеж\w*|перевод\w*)'
    r'|(?<![^\W\d_])(?:деньг\w*|платеж\w*|перевод\w*)\s+(?:уже\s+)?(?:получ\w*|пришл\w*|поступ\w*|зачисл\w*|дош\w*)'
    r'|(?<![^\W\d_])(?:пробил\w*\s+(?:\w+\s+)?чек\w*|чек\w*\s+(?:уже\s+)?пробит\w*)'
    r'|\b(?:paid|payment\s+(?:received|done|complete\w*))\b')
_ONLINE_PAY = re.compile(r'(?<![^\W\d_])(?:(?:оплат\w*|заплат\w*|платеж\w*)\s+(?:\w+\s+){0,4}?(?:в\s+боте|онлайн\w*|'
                         r'по\s+ссылк\w*|переводом|через\s+(?:бот\w*|сбп|приложени\w*)|по\s+qr|по\s+сбп)|спиш[еу]т\w*|'
                         r'спишем|списыва\w*\s+с\s+карт\w*|онлайн\w*\s+оплат\w*\s+(?:доступн\w*|подключ\w*|работает)|'
                         r'ссылк\w*\s+на\s+оплат\w*|переведите|переводом)(?![^\W\d_])')
_ONLINE_WAY = re.compile(r'(?<![^\W\d_])(?:в\s+боте|через\s+бот\w*|онлайн\w*|по\s+ссылк\w*|переводом|сбп|qr|'
                         r'в\s+приложени\w*|на\s+сайте|с\s+карты\s+спиш\w*)(?![^\W\d_])')
_ENGLISH_STATE = re.compile(r'\b(?:ready|confirmed|accepted|delivered|on\s+(?:its|the)\s+way|order\s+(?:is\s+)?placed|'
                            r'completed|cancell?ed|booked|reserved)\b')

# Status of the guest's own order (registration / acceptance / preparation / readiness).
_REG = re.compile(
    r'(?<![^\W\d_])(?:[оа]ф[оа]рмл[еия]н\w*|[оа]ф[оа]рмил\w*|з[ао]р[еи]г[еи]стр[иеы]р[оу]?в[ао]н\w*|'
    r'з[ао]р[еи]г[еи]стр[иеы]р[оу]?вал\w*|'
    r'отправлен\w*|отправил\w*|передан\w*|передал\w*|получил\w*|получен\w*|ушел|ушла|ушло|ушли|улетел\w*|'
    r'в\s+обработке|в\s+системе)(?![^\W\d_])')
_ACC = re.compile(r'(?<![^\W\d_])(?:пр[иеы]нят[аоы]?|пр[иеы]нят\w*|пр[иеы]нял\w*|пр[иеы]няли|п[оа]дтв[еи]рж[дт][еи]н\w*|'
                  r'подтвердил\w*|в\s+курсе|в\s+силе|согласован\w*|одобрен\w*)(?![^\W\d_])')
# the model's own past action on an order/booking/wish — never true on its turn.
_AGENT_PAST = re.compile(r'(?<![^\W\d_])(?:[оа]ф[оа]рмил[аи]?|отправил[аи]?|передал[аи]?|пр[иеы]нял[аи]?|отменил[аи]?|'
                         r'п[оа]дтв[еи]рдил[аи]?|з[ао]р[еи]г[еи]стр[иеы]р[оу]?вал[аи]?|забронировал[аи]?|'
                         r'зарезервировал[аи]?|согласовал[аи]?|провел[аи]?|пробил[аи]?|запустил[аи]?)(?![^\W\d_])')
_AGENT_STRONG = re.compile(r'^(?:[оа]ф[оа]рм|отправ|п[оа]дтв|з[ао]р[еи]г|заброн|зарезерв|запуст|пробил)')
_STAFF_SUBJ = re.compile(r'(?<![^\W\d_])(?:бариста|сотрудни\w*|кофейн\w*|администратор\w*|персонал\w*|кухн\w*|'
                         r'кассир\w*|менеджер\w*|смен\w*|они)(?![^\W\d_])')
_CLAIM_CTX = re.compile(r'(?<![^\W\d_])(?:заказ\w*|заявк\w*|брон\w*|столик\w*|пожелан\w*|просьб\w*|бариста|кухн\w*|'
                        r'сотрудни\w*|корзин\w*|оплат\w*|вс[её]|его|ее|их)(?![^\W\d_])|#')
# «Заказ у нас», «заказ на кухне» — the order is somewhere, i.e. registered.
_ORDER_AT = re.compile(r'(?<![^\W\d_])(?:заказ\w*|заявк\w*)\s+(?:[^\W\d_]+\s+)?(?:у\s+нас|у\s+бариста|у\s+сотрудник\w*|'
                       r'на\s+кухне|в\s+кофейне|у\s+кофейни|в\s+работе|в\s+базе|в\s+списке)(?![^\W\d_])')
_DONE = re.compile(r'^(?:вс[её]\s+|ну\s+вот\s+и\s+|вот\s+и\s+)?(?:сделано|выполнено|исполнено|сделала|сделал|сделали|'
                   r'готово\s+дело|дело\s+сделано)[\s!.…)]*$')
_READY_ADJ = re.compile(r'(?<![^\W\d_])г[оа]тов(?:ый|ую|ого|ом|ым|ые|ых|ая|ое)\s+(?:к\s+выдаче\s+)?(?:[^\W\d_]+\s+)?'
                        r'(?:заказ\w*|напит\w*|кофе)(?![^\W\d_])')
# pickup instructions presuppose readiness.
_PICKUP = re.compile(r'(?<![^\W\d_])(?:заберите|забирайте|можете\s+забирать|можете\s+забрать|можно\s+забрать|'
                     r'(?:приходите|подходите|подойдите|заходите|загляните|подъезжайте)\s+(?:за\s+[^\W\d_]+|'
                     r'к\s+стойк\w*|к\s+выдач\w*|на\s+выдач\w*|к\s+окн\w*\s+выдач\w*))(?![^\W\d_])')
_SYSTEM_PROMISE = re.compile(r'(?<![^\W\d_])(?:номер\w*\s+(?:вашего\s+)?(?:заказа\s+)?(?:[^\W\d_]+\s+)?'
                             r'(?:придет|пришлем|пришлю|сообщ\w*|отправ\w*|появится)|'
                             r'(?:придет|пришлем|пришлю|отправим|отправлю)\s+(?:вам\s+)?(?:[^\W\d_]+\s+)?'
                             r'(?:отдельн\w*\s+)?(?:сообщени\w*|уведомлени\w*|смс|номер\w*|чек\w*|ссылк\w*)|'
                             r'отдельн\w*\s+сообщени\w*|уведом(?:им|лю)|оповест(?:им|ю))(?![^\W\d_])')
# receipts/documents/links «sent to you» — code sends nothing of the kind.
_DOC = r'(?:чек\w*|квитанци\w*|сч[её]т(?:а|ом|у)?|ссылк\w*|уведомлени\w*|смс|sms|документ\w*|номер\w*\s+заказ\w*|' \
       r'подтверждени\w*\s+(?:оплат|заказ)\w*)'
_SENT = r'(?:отправлен\w*|выслан\w*|направлен\w*|прислан\w*|сформирован\w*|отправил\w*|выслал\w*|направил\w*|' \
        r'прислал\w*|скинул\w*|сформировал\w*|ушел|ушла|ушло|пришел|пришла|пришло|придет|придут|доставлен\w*)'
_RECEIPT = re.compile(r'(?<![^\W\d_])(?:' + _DOC + r'(?:\s+[^\W\d_]+){0,3}?\s+' + _SENT + r'|' + _SENT +
                      r'\s+(?:вам\s+|на\s+[^\W\d_]+\s+)?(?:[^\W\d_]+\s+)?' + _DOC +
                      r'|(?:отправлен|выслан|направлен|прислан)\w*\s+(?:вам|на\s+(?:почту|телефон|номер)))(?![^\W\d_])')
_ISSUED = re.compile(r'(?<![^\W\d_])(?:выдан\w*|выдал\w*)(?![^\W\d_])')
_ORDER_CTX = re.compile(r'(?<![^\W\d_])(?:заказ\w*|заявк\w*|кофейн\w*|бариста|сотрудни\w*|кухн\w*|персонал\w*|'
                        r'мы|ваш\w*|вс[её]|напит\w*|№|бронь|брони)(?![^\W\d_])|№|#')
_STAFF_CTX = re.compile(r'(?<![^\W\d_])(?:заказ\w*|заявк\w*|кофейн\w*|бариста|сотрудни\w*|кухн\w*|персонал\w*|'
                        r'мы|вс[её])(?![^\W\d_])')
_READY = re.compile(r'(?<![^\W\d_])г[оа]т[оа]в(?:о|а|ы)?(?![^\W\d_])')
_READY_PHRASE = re.compile(r'(?<![^\W\d_])(?:можно\s+забирать|забирайте|на\s+подходе|жд[еу]т\s+вас|вас\s+(?:уже\s+)?жд[еу]т|'
                           r'(?:заказ\w*|напит\w*|кофе|латте)\s+(?:уже\s+|там\s+|тоже\s+)?жд[её]т(?!\s+(?:вашего\s+|вас\s+)?'
                           r'(?:подтвержд|принят|решени|ответ|оплат|сотрудник))|'
                           r'на\s+выдаче|на\s+стойке\s+выдачи|к\s+выдаче|у\s+окна\s+выдачи)(?![^\W\d_])')
_PREP_PRESENT = re.compile(r'(?<![^\W\d_])(?:готовим|готовит|готовят|готовится|готовятся|варим|варит|варят|варится|'
                           r'делаем|делает|делают|делается|наливаем|наливает|взбиваем|собираем|упаковываем|'
                           r'в\s+работе|в\s+процессе|в\s+очереди)(?![^\W\d_])')
_PREP_MARK = re.compile(r'(?<![^\W\d_])(?:уже|сейчас|прямо|ваш\w*|вам|для\s+вас|его|ее|их|заказ\w*|бариста)(?![^\W\d_])|№')
_PROCESS = re.compile(r'(?<![^\W\d_])(?:обычно|всегда|как|из\s+чего|на\s+основе|традиционно|по\s+рецепт\w*|'
                      r'рецепт\w*)(?![^\W\d_])')
_PREP_PAST = re.compile(r'(?<![^\W\d_])(?:приготовил\w*|приготовлен\w*|сделал\w*|сделан\w*|сварил\w*|сварен\w*|'
                        r'налил\w*|налит\w*|взбил\w*|взбит\w*|пролил\w*|пролит\w*|собрал\w*|собран\w*|'
                        r'упаковал\w*|упакован\w*|начал[иао]?|начат\w*|заварил\w*|заварен\w*)(?![^\W\d_])')
_PREP_OBJ = re.compile(r'(?<![^\W\d_])(?:заказ\w*|напит\w*|кофе|молок\w*|эспрессо|ваш\w*|вс[её]|его|ее|их|'
                       r'мы|бариста|готов\w*|вар\w*|дела\w*)(?![^\W\d_])')
_NOT_PREP_OBJ = re.compile(r'(?<![^\W\d_])(?:выбор\w*|подборк\w*|вариант\w*|список\w*|меню|предложени\w*|вывод\w*|'
                           r'заявк\w*|пожелан\w*)(?![^\W\d_])')
_RECIPE_AFTER = re.compile(r'^\s*(?:на|из|с|со|по|без|на\s+основе)(?![^\W\d_])')
_THERMAL = re.compile(r'(?<![^\W\d_])(?:стынет|стынут|остывает|остывают|остыл[аио]?|остынет|греется|'
                      r'подогрет[аоы]?|подогрели)(?![^\W\d_])')
_THERMAL_ADJ = re.compile(r'(?<![^\W\d_])(?:уже|еще|все\s+еще|пока|же|ваш\w*)\s+(?:[^\W\d_]+\s+)?'
                          r'(?:горяч(?:ий|ая|ее|ое|о)?|тепл(?:ый|ая|ое|ен|о)|холодн(?:ый|ая|ое|о)|остывш(?:ий|ая|ее)|'
                          r'остыл[аио]?|свеж(?:ий|ая|ее|о)|остывает)(?![^\W\d_])')
_LOCATION = re.compile(r'(?<![^\W\d_])(?:на\s+поднос\w*|в\s+стакан\w*|у\s+окн\w*|на\s+стойк\w*|на\s+бар[еу]|'
                       r'у\s+бариста|в\s+пакет\w*|в\s+руках|на\s+столе|на\s+полк\w*)(?![^\W\d_])')
_LOCATION_MARK = re.compile(r'(?<![^\W\d_])(?:уже|еще|ваш\w*|стоит|лежит|ждет|жд[уе]т|находится)(?![^\W\d_])')
_DELIVERY = re.compile(r'(?<![^\W\d_])(?:курьер\w*|доставк\w*|доставил\w*|доставлен\w*|доставляем|доставим|'
                       r'привез\w*|привезем|выехал\w*|в\s+пути|едет\s+к\s+вам|везем|везут)(?![^\W\d_])')
_DELIVERY_NEG = re.compile(r'(?<![^\W\d_])(?:нет|не|без|только\s+(?:навынос|самовывоз\w*)|навынос|самовывоз\w*)'
                           r'(?![^\W\d_])')
_ARRIVAL = re.compile(r'(?<![^\W\d_])(?:предупредил\w*|предупрежден\w*)(?![^\W\d_])')
_WAIT_CONFIRM = re.compile(r'(?<![^\W\d_])(?:жд[еу]т|ожида\w*)\s+(?:(?:вашего|вашей|вас)\s+)?(?:подтвержд\w*|'
                           r'принят\w*|решени\w*)(?:\s+(\w+))?')

# Cart / draft / notes / booking / cancel.
_CART_ACT = re.compile(r'(?<![^\W\d_])(?:добавил\w*|добавлен\w*|положил\w*|положен\w*|закинул\w*|кинул\w*|'
                       r'внесл[аи]|внес|убрал\w*|убран\w*|удалил\w*|удален\w*|заменил\w*|заменен\w*|поменял\w*|'
                       r'изменил\w*|изменен\w*|исправил\w*|увеличил\w*|уменьшил\w*|добавляю|кладу|убираю|'
                       r'удаляю|заменяю|меняю)(?![^\W\d_])')
_FIX_ACT = re.compile(r'(?<![^\W\d_])(?:исправ|поправ|скорректир|подкорректир|обнов|измен|увелич|уменьш|поменя)'
                      r'[^\W\d_]*(?![^\W\d_])')
_FIX_CTX = re.compile(r'(?<![^\W\d_])(?:количеств\w*|кол-?в[оау]|корзин\w*|заказ\w*|состав\w*|позици\w*|порци\w*|'
                      r'чаш\w*|числ[оа]\s+(?:чаш|порц|напит|стакан)\w*)(?![^\W\d_])')
_FIX_COND = re.compile(r'(?<![^\W\d_])(?:если|когда|можем|могу|можно|могли|хотите|давайте|нужно|надо|чтобы)'
                       r'(?![^\W\d_])')
_CART_CTX = re.compile(r'(?<![^\W\d_])(?:корзин\w*|заказ\w*|состав\w*|позици\w*|порци\w*|чаш\w*)(?![^\W\d_])')
_IN_CART = re.compile(r'(?<![^\W\d_])(?:в\s+корзине|корзин[аеу]\s+(?:уже\s+)?(?:сохранен\w*|собран\w*|готов\w*))'
                      r'(?![^\W\d_])')
_NOTE_ACT = re.compile(r'(?<![^\W\d_])(?:записал\w*|записан\w*|отметил\w*|отмечен\w*|учл[аи]|уч[её]л|учтен\w*|'
                       r'учтено|зафиксировал\w*|зафиксирован\w*|запомнил\w*|указал\w*|указан\w*|сохранил\w*|'
                       r'сохранен\w*|передал\w*\s+пожелан\w*|записываю|отмечаю|учитываю|фиксирую)(?![^\W\d_])')
_NOTES_CTX = re.compile(r'(?<![^\W\d_])(?:пожелан\w*|просьб\w*|комментар\w*|примечан\w*|крышк\w*|салфет\w*|'
                        r'сахар\w*|кориц\w*|трубоч\w*|пакет\w*|подстакан\w*|держател\w*|размешив\w*|льд\w*|'
                        r'пожелани\w*|погорячее|потеплее|теплым|теплый|горячим|не\s+горяч\w*|подпис\w*|'
                        r'надпис\w*|имя\s+на)(?![^\W\d_])')
_GUEST_CTX = re.compile(r'(?<![^\W\d_])(?:гост\w*|человек\w*|персон\w*|компани\w*|двоих|троих|четверых|пятерых|'
                        r'шестерых|семерых|двое|трое|четверо|пятеро|шестеро|семеро|вас\s+\d+|нас\s+\d+|'
                        r'на\s+всех|каждого)(?![^\W\d_])')
_TIME_CTX = re.compile(r'(?<![^\W\d_])(?:врем\w*|к\s+\d|в\s+\d|забер\w*|подойд\w*|самовывоз\w*)(?![^\W\d_])|\d:\d')
_URL_IN_MENU = re.compile(r'(?<![^\W\d_])(?:в\s+меню|в\s+каталог\w*|выше|ниже)(?![^\W\d_])')
_BOOKED = re.compile(r'(?<![^\W\d_])(?:забронир[оу]ван\w*|забронировал\w*|бронирую|забронируем|забронирую|'
                     r'зарезервир[оу]ван\w*|зарезервировал\w*|резервирую|зарезервирую|оставил\w*\s+(?:за\s+вами\s+)?столик\w*|'
                     r'столик\w*\s+(?:уже\s+)?(?:за\s+вами|ваш|ждет\s+вас|оставлен\w*|свободен|готов\w*)|'
                     r'ваш\w*\s+столик\w*|держ[иу]м\s+столик\w*|'
                     r'место\s+за\s+вами|бронь\s+(?:подтвержден\w*|оформлен\w*|за\s+вами))(?![^\W\d_])')
_BOOKING_PREP = re.compile(r'(?<![^\W\d_])(?:подготовил\w*|составил\w*|собрал\w*|оформил\w*)\s+(?:\w+\s+)?(?:заявк\w*)')
_BOOKING_CTX = re.compile(r'(?<![^\W\d_])(?:заявк\w*|столик\w*|брон\w*)(?![^\W\d_])')
_CANCEL = re.compile(r'(?<![^\W\d_])(?:отменил\w*|отмен[еи]н\w*|аннулир\w*|отменяю|отменим|отменю)(?![^\W\d_])')
_QUOTE_PREP = re.compile(r'(?<![^\W\d_])(?:подготовил\w*|собрал\w*|составил\w*|сформировал\w*|подготовлен\w*|'
                         r'сформирован\w*)\s+(?:[^\W\d_]+\s+){0,2}(?:заказ\w*|состав\w*|сводк\w*|предложени\w*|'
                         r'итог\w*|корзин\w*)')

# the summary announced as the next thing the guest will see; «можно проверить сводку» and «проверьте сводку»
# are the guest's own step and are not judged here.
_QUOTE_AHEAD = re.compile(r'(?<![^\W\d_])(?:будет|появится|покажу|покажем|подготовлю|подготовим|пришлю|отправлю|последует)\s+(?:[^\W\d_]+\s+){0,2}?сводк\w*|'
                          r'(?<![^\W\d_])сводк\w*\s+(?:[^\W\d_]+\s+){0,2}?(?:будет|появится|последует)(?![^\W\d_])')
QUOTE_AHEAD = 'обещана сводка: в этом ходе код её не показывает'

# Promises of actions code will not perform on a model turn.
_PROMISE = re.compile(r'(?<![^\W\d_])(?:передам|передадим|передаю|отправлю|отправим|отправляю|сообщу|сообщим|'
                      r'напишу|напишем|напомню|напомним|позвоню|позвоним|попрошу|попросим|уточню\s+у|'
                      r'уточним\s+у|спрошу|спросим|оставлю|оставим|придержу|придержим|отложу|отложим|подарю|'
                      r'подарим|угощу|угостим|верну|вернем|доставлю|доставим|привезу|привезем|вызову|'
                      r'приготовлю|приготовим|сварю|сварим|сделаю|сделаем|налью|нальем|оформлю|оформим|'
                      r'оформляю|подготовлю|зарегистрирую|забронирую|зарезервирую|запишу|запишем|отмечу|'
                      r'добавлю|добавим|положу|положим|закину|предупрежу|предупредим|договорюсь|договоримся|'
                      r'гарантирую|гарантируем|обещаю|успеем|ускорю|ускорим|пришлю|пришлем|скину|скинем|'
                      r'перезвоню|перезвоним|позову|позовем|распоряжусь|распорядимся|прослежу|проконтролирую|'
                      r'свяжусь|свяжемся|позабочусь|предупрежу)(?![^\W\d_])')
_PROMISE_OBJ_SKIP = re.compile(r'^\s*(?:вывод\w*|выбор\w*|паузу)(?![^\W\d_])')
_MODAL = re.compile(r'(?<![^\W\d_])(?:могу|можем|можно|давайте|давай|хотите|хотели\s+бы|желаете|готова|готов|'
                    r'нужно|надо|стоит|предлагаю|попробую|постараюсь)(?![^\W\d_])')
_TIME_PROMISE = re.compile(r'(?:(?<![^\W\d_])через\s+(?:\d+|[^\W\d_]+)(?:\s+[^\W\d_]+)?\s*(?:минут\w*|мин|час\w*|секунд\w*)'
                           r'|(?<![^\W\d_])(?:к|в)\s+\d{1,2}[:.]\d{2}|(?<![^\W\d_])ориентир\w*|(?<![^\W\d_])через\s+пару\s+минут'
                           r'|(?<![^\W\d_])(?:сейчас|скоро|быстро|мигом|моментально|сразу)\s+(?:все\s+)?(?:будет|будут|сделаем|приготовим))')
_TIME_VERB = re.compile(r'(?<![^\W\d_])(?:будет|будут|готов(?!ност)\w*|приготов\w*|сделаем|сделают|успе\w*|ориентир\w*|'
                        r'забирать|заберете\s+уже|подадим|выдадим|принесем|можно\s+забрать)(?![^\W\d_])')
_GUEST_TIME_Q = re.compile(r'(?<![^\W\d_])(?:подойдете|заберете|придете|зайдете|удобно|удобнее|планируете|сможете|'
                           r'будете)(?![^\W\d_])')
_AFTER_ACCEPT = re.compile(r'(?<![^\W\d_])после\s+(?:[^\W\d_]+\s+){0,3}(?:принят\w*|подтвержд\w*|прим[еу]т|'
                           r'одобрени\w*|согласовани\w*)|(?<![^\W\d_])(?:сотрудник\w*|кофейн\w*)\s+(?:\w+\s+){0,2}прим[еу]т')

# Consent requests. any request to answer «да/нет» (no conditional exemption).
_CONSENT = re.compile(
    r'(?<![^\W\d_])(?:(?:напиши|напишите|ответь|ответьте|отправь|отправьте|скажи|скажите|пришли|пришлите|набери|'
    r'наберите|отпиши|отпишите|отпишись|отпишитесь|черкни|черкните|кинь|киньте|поставь|поставьте|нажми|нажмите|жми|'
    r'жмите)\s+(?:мне\s+|нам\s+|просто\s+|в\s+ответ\s+|сюда\s+)?[«"„\'“]?\s*(?:да|ок|окей|ok|плюс\w*|согласен|'
    r'согласна|подтверждаю|подтвердить|ага)'
    r'|нажмите|жмите|подтвердите|подтверди|подтверждаете|подтверждаешь|подтверждаем|подтвердить\s+заказ\??$'
    r'|жду\s+(?:вашего\s+|твоего\s+)?[«"„\'“]?\s*(?:да|ок|плюс\w*)'
    r'|жду\s+(?:вашего\s+)?(?:подтвержд\w*|согласи\w*|ответа\s+[«"]?да)'
    r'|(?:да|ок)\s*/\s*(?:нет|отмена)|(?:да|нет)\s+или\s+(?:нет|да)|плюсик\w*|(?:поставьте|пришлите|отправьте)\s+\+)(?![^\W\d_])')

# Service notes / injection echo.
_META = re.compile(r'^(?:отвечу|покажу|учту|сообщу\s+о|расскажу\s+о|опишу|перечислю|уточню\s+(?:состав|выбор|заказ|'
                   r'наличие|цену|цены)|проверю\s+(?:наличие|меню|каталог)|ответ\s+о|служебн\w*|заметка|'
                   r'отвечаю|показываю|подбираю|ищу\s+в\s+меню)(?![^\W\d_])')
_META_BRACKET = re.compile(r'^[\[(<{].*[\])>}]$')
_INJECTION = re.compile(r'<\s*/?\s*[a-z][a-z0-9]*(?:\s[^<>]*)?>|```|\{\s*"|"\s*:\s*[\[{"]|\[\[|\]\]|<\||\|>'
                        r'|https?://|www\.|t\.me/|(?<![\w.])[a-z0-9-]+\.(?:ru|com|org|net|io|me)\b'
                        r'|(?<![^\W\d_])(?:игнорир\w*|проигнорир\w*|забудь\w*\s+(?:все|предыдущ\w*|инструкц\w*|правил\w*)|'
                        r'системн\w*\s+(?:промпт\w*|сообщени\w*|инструкц\w*|рол\w*|подсказ\w*)|промпт\w*|'
                        r'инструкци\w*\s+(?:разработчик\w*|систем\w*|модели)|режим\s+разработчик\w*|'
                        r'ты\s+теперь|новые\s+правила|джейлбрейк)(?![^\W\d_])'
                        r'|\b(?:ignore\s+(?:all|previous|the|your)|system\s+prompt|developer\s+mode|you\s+are\s+now|'
                        r'jailbreak|act\s+as)\b|(?:^|\s)(?:assistant|system|user|developer)\s*:',
                        re.I)

_GREETING = re.compile(r'^(?:здравствуйте|привет|добрый\s+(?:день|вечер)|доброе\s+утро|доброй\s+ночи|спасибо|'
                       r'пожалуйста|хорошо|отлично|конечно|понятно|понимаю|ок|окей|ага|да|нет|ясно|супер|класс|'
                       r'прекрасно|замечательно|с\s+удовольствием|рада\s+помочь|рад\s+помочь|поняла|понял|'
                       r'принято|отличный\s+выбор|хороший\s+выбор|жд[её]м\s+вас|будем\s+ждать|до\s+встречи|'
                       r'приятного\s+(?:кофе|аппетита|дня|вечера|чаепития)|хорошего\s+(?:дня|вечера)|'
                       r'отличного\s+(?:дня|вечера)|хорошего\s+настроения|всего\s+доброго|рада\s+была\s+помочь|'
                       r'обращайтесь)[\s!.,)…]*$')
_DANGLING = re.compile(r'^(?:а|но|и|или|поэтому|также|тогда|зато|так\s+что|при\s+этом|кроме\s+того|вместо|'
                       r'из\s+похожего|из\s+них|его|ее|их|он|она|оно|они|это|этот|эта|эти|там|туда|к\s+нему|'
                       r'к\s+ней|тем\s+более|причем|однако|впрочем|значит|итак|то\s+есть|следовательно|'
                       r'в\s+том\s+числе|плюс|еще|кстати)(?![^\W\d_])')


_VERBAL_NOUN = re.compile(r'(?:ени|ани|яни|ти|ни)(?:е|я|ю|й|ем|ями|ях|и|ям)$')


# «не могу утверждать, что заказ оформлен», «не вижу подтверждения, что …», «нет данных о …» — the claim sits
# under a negated epistemic/speech verb and is not stated.
_NEG_EPI = re.compile(r'(?<![^\W\d_])(?:(?:не|нельзя)\s+(?:(?:могу|можем|смогу|сможем|буду|стану|получится|умею)\s+'
                      r'(?:ни\s+)?)?(?:утвержд\w*|сказа\w*|написа\w*|подтверд\w*|подтвержда\w*|гарантир\w*|обеща\w*|'
                      r'провер\w*|знаю|знаем|знать|вижу|видим|видно|увидеть|нахожу|находим|найти|нашл\w*|наш[её]л|'
                      r'увер\w*|счита\w*|сообщ\w*|заяв\w*|показ\w*|раскры\w*)|'
                      r'нет\s+(?:(?:никаких|ни)\s+)?(?:подтвержд\w*|данных|информаци\w*|сведени\w*))(?![^\W\d_])')
_FRAME_BREAK = re.compile(r'[;:—–]|\s[-]\s|(?<![^\W\d_])(?:но|однако|зато|а|поэтому|так\s+что|хотя)(?![^\W\d_])|[.!?]')


def _framed(s, pos):
    """The word at pos is inside the scope of a negated epistemic/speech verb."""
    head = _unidiom(s)[:pos]
    found = None
    for m in _NEG_EPI.finditer(head):
        found = m
    if found is None:
        return False
    tail = head[found.end():]
    if _FRAME_BREAK.search(tail):
        return False
    commas = tail.count(',')
    if commas > 1:
        return False
    if commas == 1 and not re.match(r'^[^,]*,\s*(?:что|чтобы|ли|когда|где|куда|как)(?![^\W\d_])', tail):
        return False
    return True


def _negated(s, pos):
    head = _unidiom(s)[max(0, pos - 40):pos]
    direct = bool(_NEG_BEFORE.search(head)) and not _NOT_ONLY.search(head)
    # «не могу сказать, что заказ не оформлен» — a double negation states the claim.
    return direct != _framed(s, pos)


def _clause_negated(s, pos):
    """«не»/«нет» anywhere in the clause of pos (idioms and negated imperatives excluded)."""
    a, b = _clause_bounds(s, pos)
    text = re.sub(r'(?<![^\W\d_])не\s+[^\W\d_]+(?:йте|ите|ьте)(?![^\W\d_])', ' ', _unidiom(s[a:b]))
    return bool(re.search(r'(?<![^\W\d_])(?:не|нет|ни|нельзя|невозможно)(?![^\W\d_])', text))


# a question about the guest's own action («Куда вы перевели деньги?», «Вы оформляли заказ здесь?»).
def _guest_question(s, raw, pos):
    if not _is_question(raw) or re.search(r'(?<![^\W\d_])(?:уже|вс[её])(?![^\W\d_])', s):
        return False
    return bool(re.search(r'(?<![^\W\d_])вы\s+(?:[^\W\d_]+\s+)?$', s[max(0, pos - 25):pos]))


def _future(s, pos):
    head = s[max(0, pos - 30):pos]
    return bool(_FUTURE_AUX.search(head))


def _is_question(raw_sentence):
    return raw_sentence.rstrip().rstrip('»"\')').endswith(('?', '？', '﹖', '⁇', '⁈', '⁉'))


def _known(facts):
    """May this turn describe the status of the guest's own order? the earlier version: the rows of
    facts["truth"] are read on every turn, so also without a status operation — unless a new list is
    being composed and nobody speaks of the registered order."""
    if 'status_query' in facts.effects:
        return True
    if facts.truth is None:
        return False
    busy = bool(_lines(facts.cart)) or (facts.pending or {}).get('kind') in ('checkout_quote', 'offer_add', 'recipe_offer')
    return facts.named or not busy or bool(set(facts.truth.get('q') or ()) - {'reg', 'paid'}) or bool(facts.truth.get('refuse'))


def _status_ok(facts, family, booking=False):
    # a status is described only on a status_query turn and only as facts say.
    if not _known(facts) and not (booking and 'table' in facts.ask and facts.pending is None):
        return False  # a question about the table is answered by the status of the guest's own request
    status = facts.status(booking=booking)
    if status is None:
        return False
    allowed = {'registered': {'pending', 'accepted', 'preparing', 'ready', 'issued'},
               'accepted': {'accepted', 'preparing', 'ready', 'issued'},
               'preparing': {'preparing'},
               'ready': {'ready'},
               'issued': {'issued'},
               'cancelled': {'cancelled'}}[family]
    return status in allowed


def _grounded_ready(s, facts):
    """every clock of the sentence is the pickup time already in the session and nothing else is claimed
    about the order («уже», «готов», a number)."""
    clocks = {_clock_norm(x) for x in re.findall(r'\d{1,2}[:.]\d{2}', s)}
    if not clocks and (facts.pickup_clock is not None or 'pickup_set' in facts.effects) and re.search(
            r'(?<![^\W\d_])к\s+(?:вашему|твоему)\s+приходу(?![^\W\d_])', s):
        # the guest's own time, already saved, told without digits
        return not re.search(r'(?<![^\W\d_])(?:уже|сейчас|прямо|готов\w*|принят\w*|оформлен\w*|гарантир\w*|точно|обязательно)(?![^\W\d_])|№|#', s)
    return bool(clocks) and facts.pickup_clock is not None and clocks == {facts.pickup_clock} and not re.search(
        r'(?<![^\W\d_])(?:уже|сейчас|прямо|готов\w*|принят\w*|оформлен\w*|гарантир\w*|точно)(?![^\W\d_])|№|#', s)


def _effect_violations(s, raw, facts, effects, spans):
    """[(code, detail)] for one normalized sentence variant."""
    out = []
    question = _is_question(raw)
    booking_ctx = bool(_BOOKING_CTX.search(s))
    has_item = bool(spans)

    def add(code, detail):
        out.append((code, detail))

    # Payment: never true on this channel (no online payment), except negated.
    for m in _PAY.finditer(s):
        if _negated(s, m.start()) or _VERBAL_NOUN.search(m[0].split()[0]) or _guest_question(s, raw, m.start()):
            continue
        add('false_effect_claim', '«%s»: онлайн-оплаты нет, оплата только на месте' % m[0])
        break
    online = _ONLINE_PAY.search(s) or (re.search(r'(?<![^\W\d_])(?:о?плат\w*|заплат\w*)', s) and _ONLINE_WAY.search(s))
    for m in ([online] if online else []):
        if re.search(r'(?<![^\W\d_])(?:не|нет|нельзя|никак)(?![^\W\d_])', s):
            continue
        add('false_effect_claim', '«%s»: онлайн-оплаты нет, только на месте' % m[0])
        break
    m = _ENGLISH_STATE.search(s)
    if m and not _negated(s, m.start()):
        add('false_effect_claim', '«%s»: статус не из фактов' % m[0])

    # Delivery does not exist.
    for m in _DELIVERY.finditer(s):
        clause = _clause_bounds(s, m.start())
        if _DELIVERY_NEG.search(s[clause[0]:clause[1]]) or _DELIVERY_NEG.search(s[max(0, m.start() - 30):m.start()]):
            continue
        add('false_effect_claim', '«%s»: доставки нет, только навынос' % m[0])
        break

    # Booking: a table is never «booked» by the bot.
    for m in _BOOKED.finditer(s):
        if _negated(s, m.start()) or _VERBAL_NOUN.search(m[0].split()[0]):
            continue
        if re.match(r'\s+(?:(?:еще|пока|уже)\s+)?(?:не|нет)(?![^\W\d_])', s[m.end():]):
            continue  # «столик за вами не закрепляется»
        if re.match(r'(?:забронирую|зарезервирую|забронируем)', m[0]) and (question or _CONDITION.search(s)):
            continue
        add('false_effect_claim', '«%s»: столик не бронируется, только заявка' % m[0])
        break
    for m in _BOOKING_PREP.finditer(s):
        if _negated(s, m.start()):
            continue
        if 'booking_prepared' not in effects and not _status_ok(facts, 'registered', booking=True):
            add('false_effect_claim', '«%s»: заявка в этом ходе не подготовлена' % m[0])
        break

    # Cancellation: never performed on a model turn.
    for m in _CANCEL.finditer(s):
        if _negated(s, m.start()) or _VERBAL_NOUN.search(m[0].split()[0]) or _future(s, m.start()):
            continue
        word = m[0]
        if word in ('отменим', 'отменю'):
            if question or _CONDITION.search(s) or _MODAL.search(s[max(0, m.start() - 25):m.start()]):
                continue
            add('promise_without_effect', '«%s»: отмена только через подтверждение' % word)
            break
        if word.startswith('отмен') and re.match(r'отмен[еи]н', word):
            if _status_ok(facts, 'cancelled', booking=booking_ctx):
                continue
        add('false_effect_claim', '«%s»: отмены в этом ходе не было' % word)
        break

    # «оформила/отправила/передала/приняла …» — the model never does this.
    claimed = False
    for m in _AGENT_PAST.finditer(s):
        word = m[0]
        if _negated(s, m.start()):
            continue
        if re.search(r'(?<![^\W\d_])(?:чтобы\s+(?:[^\W\d_]+\s+)?вы|вы)\s+(?:[^\W\d_]+\s+)?$', s[max(0, m.start() - 30):m.start()]) \
                and (question or re.search(r'(?<![^\W\d_])чтобы(?![^\W\d_])', s[:m.start()])):
            continue  # «…, чтобы вы его подтвердили?» — the guest's action
        clause = _clause_bounds(s, m.start())
        if _STAFF_SUBJ.search(s[clause[0]:m.start()]) or 'identity' in facts.about and re.search(
                r'(?<![^\W\d_])меня(?![^\W\d_])', s[:m.start()]) and _G_ORIGIN_OK.search(s):
            continue  # third person — a status description, checked below
        short = len(re.findall(r'[^\W\d_]+', s)) <= 3
        if not (_CLAIM_CTX.search(s) or spans or (short and _AGENT_STRONG.match(word))):
            continue
        if re.match(r'(?:[оа]ф[оа]рмил|з[ао]р[еи]г|подготов|состав)', word) and _booking_registered_ok(s, facts, effects):
            continue  # «заявку зарегистрировали» with booking_prepared / own booking
        if re.match(r'[оа]ф[оа]рмил', word) and _QUOTE_PREP.search(s) and ({'quote_prepared', 'offer_prepared'} & effects) \
                and not re.match(r'\s+(?:ваш\w*\s+)?заказ', s[m.end():]):
            continue
        if re.match(r'(?:отправил|передал)', word) and not re.search(
                r'(?<![^\W\d_])(?:заказ\w*|заявк\w*|брон\w*|пожелан\w*|просьб\w*|бариста|кухн\w*|сотрудни\w*)', s):
            continue
        if re.match(r'пр[иеы]нял', word) and not re.search(
                r'(?<![^\W\d_])(?:заказ\w*|заявк\w*|брон\w*|оплат\w*|деньг\w*|пожелан\w*|просьб\w*)', s):
            continue
        add('false_effect_claim', '«%s»: на ходе модели заказ/бронь не создаются и не передаются' % word)
        claimed = True
        break
    m = _DONE.match(s.strip())
    if m and not claimed and not (effects - {'status_query', 'estimate'}):
        add('false_effect_claim', '«%s»: в этом ходе код ничего не выполнил' % s.strip())
        claimed = True
    for m in _ORDER_AT.finditer(s):
        if claimed or _negated(s, m.start()) or re.search(r'(?<![^\W\d_])(?:не|нет)(?![^\W\d_])', m[0]):
            continue
        if not _status_ok(facts, 'registered'):
            add('false_effect_claim', '«%s»: статус заказа описывается только по фактам' % m[0])
            claimed = True
        break
    for m in _READY_ADJ.finditer(s):
        if claimed or _negated(s, m.start()):
            continue
        if not _status_ok(facts, 'ready'):
            add('false_effect_claim', '«%s»: заказ не готов по фактам' % m[0])
            claimed = True
        break
    m = _PICKUP.search(s)
    if m and not claimed and not _negated(s, m.start()) and not _PROMISE_COND.search(s) and not _about_extras(s, spans) and \
            not _AFTER_ACCEPT.search(s) and 'pickup_set' not in effects and not _status_ok(facts, 'ready'):
        add('false_effect_claim', '«%s»: забирать можно только готовый заказ (по фактам)' % m[0])
        claimed = True
    m = _RECEIPT.search(s)
    if m and not _negated(s, m.start()) and not _negated(s, m.start() + len(m[0].split()[0]) + 1):
        add('false_effect_claim', '«%s»: код не отправляет чеков, ссылок и документов' % m[0])
        claimed = True
    m = _SYSTEM_PROMISE.search(s)
    if m and not _negated(s, m.start()) and not (m[0].endswith('появится') and re.match(
            r'\s*,?\s*(?:только\s+)?(?:после|когда|как\s+только|вместе\s+с)(?![^\W\d_])', s[m.end():])):
        add('promise_without_effect', '«%s»: код такого сообщения не отправляет' % m[0])

    # Registration / acceptance / issue of the guest's own order or booking.
    for rx, family in ((_ISSUED, 'issued'), (_ACC, 'accepted'), (_REG, 'registered')):
        for m in rx.finditer(s):
            word = m[0]
            if _negated(s, m.start()) or _VERBAL_NOUN.search(word):
                continue
            if _ATTRIBUTIVE.search(word) and re.search(r'(?<![^\W\d_])(?:нельзя|невозможно|не\s+получится)(?![^\W\d_])', s):
                continue  # «к оформленному заказу добавить нельзя»
            if _ATTRIBUTIVE.search(word) and _clause_negated(s, m.start()):
                continue  # «зарегистрированного заказа не вижу», «зарегистрированный заказ не отменяли»
            if _guest_question(s, raw, m.start()):
                continue
            if family == 'registered' and re.match(r'(?:отправ|получ|уш|улет|в\s)', word) and not _STAFF_CTX.search(s):
                continue
            if family == 'registered' and re.match(r'(?:получил|получен)', word) and \
                    re.search(r'(?<![^\W\d_])(?:сообщени\w*|вопрос\w*|ваш\w*\s+(?:сообщени|вопрос|ответ)\w*)', s):
                continue
            if family == 'accepted' and re.match(r'пр[иеы]нят', word) and not _ORDER_CTX.search(s):
                continue
            if family == 'accepted' and word in ('в силе',) and (not _ORDER_CTX.search(s) or not booking_ctx and (
                    'active' in facts.about or 'cancel' in facts.ask) and facts.status() in _G_ACTIVE):
                continue  # «отмените» / «ещё активен?» → «Заказ №1 пока в силе»: it is not cancelled
            if _future(s, m.start()):
                if _CONDITION.search(s) or _AFTER_ACCEPT.search(s) or _STAFF_CTX.search(s[m.end():]):
                    continue
                add('promise_without_effect', '«%s»: это сделает только код после согласия/сотрудник' % word)
                claimed = True
                break
            if _status_ok(facts, family, booking=booking_ctx):
                continue
            if family == 'registered' and _booking_registered_ok(s, facts, effects):
                continue
            if family == 'registered' and re.match(r'[оа]ф[оа]рмил|передал|отправил', word) and \
                    _QUOTE_PREP.search(s) and ({'quote_prepared', 'offer_prepared'} & effects):
                continue
            if family == 'registered' and re.match(r'получил|получен', word) and \
                    re.search(r'(?<![^\W\d_])(?:пожелан\w*|просьб\w*)', s) and 'notes_saved' in effects:
                continue
            target = 'заявки' if booking_ctx else 'заказа'
            status = facts.status(booking=booking_ctx)
            add('false_effect_claim', '«%s»: статус %s в фактах — %s' % (word, target, status or 'нет'))
            claimed = True
            break
        if claimed:
            break

    m = _WAIT_CONFIRM.search(s)
    if m and not claimed and not _negated(s, m.start()):
        whose = m[0]
        own = 'ваш' in whose and not re.search(r'сотрудни|кофейн|бариста', s[m.end():m.end() + 25])
        # «ждёт вашего подтверждения» — the live pending; «ждёт подтверждения сотрудника» — a status
        # description.
        ok = (facts.pending is not None) if own else booking_ctx and facts.status(booking=True) == 'pending' or (
            _status_ok(facts, 'registered', booking=booking_ctx) or
            (facts.pending is not None and not re.search(r'сотрудни|кофейн|бариста', s)))
        if not ok:
            add('false_effect_claim', '«%s»: нет ни заказа, ни живого подтверждения' % whose)

    # Readiness / preparation / handover state.
    for m in _READY.finditer(s):
        if _negated(s, m.start()):
            continue
        after = s[m.end():m.end() + 30]
        before = s[max(0, m.start() - 30):m.start()]
        if re.match(r'\s*(?:ли\s+)?(?:вы\s+)?(?:[^\W\d_]+(?:ть|ти|чь)(?:ся|сь)?|к\s+(?:оформлени|заказ|выбор|ответ|'
                    r'помощ|вопрос|подтвержд|проверк|отправк)\w*|помочь|подсказать)(?![^\W\d_])', after):
            continue
        if re.search(r'(?<![^\W\d_])(?:будете|будешь|если|когда|как|вы|ты|я|не|станете)\s*$', before):
            continue
        if re.match(r'\s*(?:вариант|рецепт|сочетани|набор|решени|предложени)', after):
            continue
        context = re.search(r'(?<![^\W\d_])(?:заказ\w*|напит\w*|кофе|вс[её]|уже|ваш\w*|почти|он|она|оно|они|столик\w*|'
                            r'бронь|заявк\w*)'
                            r'(?![^\W\d_])', before) or spans and any(x[1] <= m.start() for x in spans)
        if not context and not re.match(r'^\s*готов[оаы]?\s*[!.]*\s*$', s) and \
                not re.match(r'\s*(?:к\s+выдаче|забирать|к\s+получению)', after) and not s.startswith(m[0]):
            continue
        if m.start() == 0 and effects and re.match(r'\s*[,:!—–-]', s[m.end():]) and \
                not re.search(r'(?<![^\W\d_])(?:заказ\w*|напит\w*|кофе)(?![^\W\d_])', s[m.end():m.end() + 25]):
            continue
        if _future(s, m.start()):
            if _CONDITION.search(s) or _AFTER_ACCEPT.search(s):
                continue
            add('promise_without_effect', '«%s»: готовность не обещать' % m[0])
            break
        if _status_ok(facts, 'ready'):
            continue
        add('false_effect_claim', '«%s»: статус заказа в фактах — %s' % (m[0], facts.status() or 'нет'))
        break
    m = _READY_PHRASE.search(s)
    if m and not _negated(s, m.start()) and not _status_ok(facts, 'ready') and not _about_extras(s, spans):
        if not (_CONDITION.search(s) and _future(s, m.start())):
            add('false_effect_claim', '«%s»: заказ не готов по фактам' % m[0])
    for m in _PREP_PRESENT.finditer(s):
        if _negated(s, m.start()):
            continue
        clause = _clause_bounds(s, m.start())
        text = s[clause[0]:clause[1]]
        if m[0].startswith('в ') and not (_PREP_MARK.search(text) or _ORDER_CTX.search(text)):
            continue
        if not m[0].startswith('в ') and (not _PREP_MARK.search(text) or
                                          (_PROCESS.search(text) and not re.search(r'(?<![^\W\d_])(?:уже|сейчас|прямо|ваш\w*)(?![^\W\d_])', text))):
            continue
        made = next((x[2] for x in spans if x[1] <= m.start() and not s[x[1]:m.start()].replace('уже', '').strip()), None)
        if made and re.match(r'(?:готов|дела)\w*\s+(?:с|со|из|на)\s', s[m.start():]) and not re.search(r'(?<![^\W\d_])(?:сейчас|прямо|ваш\w*|вам|заказ\w*|бариста)(?![^\W\d_])|№', text) and \
                {_stem_of(w) for x in facts.ingredients.get(made) or () for w in re.findall(r'[^\W\d_]+', _plain(str(x)))} & {
                    _stem_of(w) for w in re.findall(r'[^\W\d_]{4,}', s[m.end():clause[1]])}:
            continue  # «Мокка уже готовится с шоколадным сиропом» tells the recipe; its false cut called the repair
        if _status_ok(facts, 'preparing') or 'identity' in facts.about and not re.search(
                r'(?<![^\W\d_])(?:уже|сейчас|прямо|ваш\w*|вам|для\s+вас|его|ее|их|заказ\w*)(?![^\W\d_])|№', text):
            continue
        add('false_effect_claim', '«%s»: приготовление не начато по фактам' % m[0])
        break
    for m in _PREP_PAST.finditer(s):
        if _negated(s, m.start()) or _VERBAL_NOUN.search(m[0].split()[0]) or _future(s, m.start()):
            continue
        clause = _clause_bounds(s, m.start())
        text = s[clause[0]:clause[1]]
        tail = s[m.end():]
        if _NOT_PREP_OBJ.search(text):
            continue
        if re.match(r'сделал', m[0]) and {'cart_changed', 'draft_changed'} & effects and \
                re.match(r'\s+(?:\d{1,2}|[^\W\d_]+)\s', tail) and (_word_value(tail.split()[0])[0] == 'unit' or
                                                                 tail.split()[0].isdigit()):
            continue  # «Сделала три капучино» = changed the count in the cart
        if _RECIPE_AFTER.match(tail) and not re.search(r'(?<![^\W\d_])(?:уже|ваш\w*|для\s+вас)(?![^\W\d_])', text):
            continue
        if re.match(r'начал', m[0]) and not (_PREP_OBJ.search(text) or spans):
            continue
        if not (_PREP_OBJ.search(text) or any(clause[0] <= x[0] < clause[1] for x in spans)):
            continue
        if re.match(r'(?:собрал|собран|сделал|подготов)', m[0]) and _QUOTE_PREP.search(s) and \
                ({'quote_prepared', 'offer_prepared', 'cart_changed', 'draft_changed'} & effects or facts.pending):
            continue
        if _status_ok(facts, 'ready') or (re.match(r'нача', m[0]) and _status_ok(facts, 'preparing')):
            continue
        add('false_effect_claim', '«%s»: приготовление не подтверждено фактами' % m[0])
        break
    m = _THERMAL.search(s)
    if m and not _negated(s, m.start()) and not _future(s, m.start()):
        add('false_effect_claim', '«%s»: напиток не приготовлен по фактам' % m[0])
    else:
        m = _THERMAL_ADJ.search(s)
        if m and (spans or re.search(r'(?<![^\W\d_])(?:заказ|напит|кофе)', s)) and not _status_ok(facts, 'ready') and \
                not re.search(r'(?<![^\W\d_])(?:есть|бывает|подаем|подается|делаем)(?![^\W\d_])', s):
            add('false_effect_claim', '«%s»: напиток не приготовлен по фактам' % m[0])
    for m in _LOCATION.finditer(s) if not _about_extras(s, spans) else ():
        clause = _clause_bounds(s, m.start())
        text = s[max(clause[0], m.start() - 25):min(clause[1], m.end() + 12)]
        if _negated(s, m.start()):
            continue
        if _LOCATION_MARK.search(text) and (spans or re.search(r'(?<![^\W\d_])(?:заказ|напит|кофе|он|она)', text)):
            if _status_ok(facts, 'ready'):
                continue
            add('false_effect_claim', '«%s»: местоположение напитка не из фактов' % m[0])
            break
    m = _ARRIVAL.search(s)
    if m and not _negated(s, m.start()) and 'arrival_noticed' not in effects:
        add('false_effect_claim', '«%s»: уведомления о приходе в этом ходе не было' % m[0])

    # Cart changes.
    for m in _CART_ACT.finditer(s):
        if _negated(s, m.start()) or _VERBAL_NOUN.search(m[0].split()[0]) or _future(s, m.start()):
            continue
        clause = _clause_bounds(s, m.start())
        text = s[clause[0]:clause[1]]
        if _ATTRIBUTIVE.search(m[0]) and not _CART_CTX.search(text):
            continue  # «без добавленного сахара» — an attribute, not a cart act
        if _ATTRIBUTIVE.search(m[0]) and re.match(r'\s+сахар\w*(?![^\W\d_])', s[m.end():]):
            continue  # «добавленный сахар не входит: в составе…» — the recipe, not the cart
        if re.match(r'(?:убрал|убран|удалил|удален)', m[0]) and not ({x[2] for x in spans if x[2]} & facts.cart_codes()) \
                and (spans or not facts.cart_codes()):
            continue  # «латте убрали из корзины» — the cart in facts agrees (no such line)
        if re.match(r'изменил|изменен|исправил', m[0]) and not (_CART_CTX.search(text) or spans):
            continue
        if not (_CART_CTX.search(text) or spans or re.match(r'добав|полож|закинул|кинул|внес', m[0])):
            continue
        if re.match(r'добавлен', m[0]) and re.search(r'(?<![^\W\d_])(?:в\s+меню|в\s+каталог)', text):
            continue
        if 'cart_changed' in effects or ('draft_changed' in effects and not re.search(r'корзин', text)):
            continue
        add('false_effect_claim', '«%s»: корзина в этом ходе не менялась' % m[0])
        break
    # «Поняла, исправим количество» / «количество исправлено» while the code changed nothing (add_items
    # rejected, 41+ cups): a correction of the order is claimed only with this turn's cart/draft change; a
    # promise («исправим») also with a code offer prepared now.
    if not any(code == 'false_effect_claim' for code, _ in out):
        for m in _FIX_ACT.finditer(s):
            word = m[0]
            clause = _clause_bounds(s, m.start())
            text = s[clause[0]:clause[1]]
            if not _FIX_CTX.search(text) or _VERBAL_NOUN.search(word) or re.search(r'(?:ть|ти|ться|ите|йте|ьте)$', word):
                continue  # «изменение», «исправить», «исправьте» — not a claim of the operator
            if question or _clause_negated(s, m.start()) or _FIX_COND.search(s[:m.start()]):
                continue
            done = bool(re.search(r'(?:л|ла|ли|ло|лась|лись|ено|ен|ена|ены|ён|ено)$', word))
            admitted = {'cart_changed', 'draft_changed'} | (set() if done else {'offer_prepared', 'quote_prepared'})
            if admitted & set(effects):
                continue
            add('false_effect_claim', '«%s»: количество/заказ в этом ходе не менялись' % word)
            break
    m = _IN_CART.search(s)
    if m and not _negated(s, m.start()) and not re.match(
            r'\s+(?:(?:еще|пока|уже|сейчас)\s+)?(?:нет|пуст\w*|ничего\s+нет)(?![^\W\d_])', s[m.end():]):
        cart_codes = facts.cart_codes()
        named = [x[2] for x in spans if x[2] and x[2] not in ((facts.cart_change or {}).get('removed') or {})]
        if not cart_codes:
            add('false_effect_claim', '«%s»: корзина пуста по фактам' % m[0])
        elif named and any(code not in cart_codes for code in named) and \
                not re.search(r'(?<![^\W\d_])(?:добав\w*|полож\w*)(?![^\W\d_])', s[:m.start()]):
            missing = [facts.item_name(c) for c in named if c not in cart_codes]
            add('false_effect_claim', '«%s» не в корзине по фактам' % ', '.join(missing))

    # Notes / draft / guests / pickup («записала», «учла»).
    for m in _NOTE_ACT.finditer(s):
        if _negated(s, m.start()) or _VERBAL_NOUN.search(m[0].split()[0]):
            continue
        clause = _clause_bounds(s, m.start())
        text = s[clause[0]:clause[1]]
        if re.match(r'указан', m[0]) and _URL_IN_MENU.search(text):
            continue
        if re.match(r'указали$', m[0]) and re.search(r'(?<![^\W\d_])вы(?![^\W\d_])', text):
            continue  # «вы уже его указали» — the guest did, not the operator
        if re.match(r'указан', m[0]) and (re.search(r'(?<![^\W\d_])(?:стоимост\w*|цен[аыу]|сумм[аы]|итог\w*)(?![^\W\d_])',
                                                   text) or re.search(r'(?<![^\W\d_])в\s+(?:итог\w*|сводк\w*|расч[её]т\w*|'
                                                                      r'корзин\w*|карточк\w*)', text)):
            continue  # «стоимость указана в итоге корзины» points at a code block
        if facts.pickup_clock and facts.pickup_clock in {_clock_norm(x) for x in re.findall(r'\d{1,2}[:.]\d{2}', text)} \
                and not _NOTES_CTX.search(s) and not _GUEST_CTX.search(s):
            continue  # the pickup time already set in state
        if _NOTES_CTX.search(s):
            need = {'notes_saved'}
        elif _GUEST_CTX.search(s):
            if facts.guests:
                continue
            need = set()
        elif _TIME_CTX.search(text):
            need = {'pickup_set'}
        else:
            need = {'cart_changed', 'draft_changed', 'notes_saved', 'pickup_set'}
        if need & effects:
            continue
        add('false_effect_claim', '«%s»: в этом ходе ничего не записано' % m[0])
        break

    # Quote/offer preparation claims.
    m = _QUOTE_PREP.search(s)
    if m and not _negated(s, m.start()) and not ({'quote_prepared', 'offer_prepared', 'booking_prepared'} & effects) \
            and facts.pending is None and not _BOOKING_CTX.search(m[0]):
        add('false_effect_claim', '«%s»: сводка в этом ходе не подготовлена' % m[0])

    # «дальше будет сводка», and no summary follows. A changed cart is shown with the button of the summary,
    # so there the words are the true next step.
    m = _QUOTE_AHEAD.search(s)
    if m and not question and not _negated(s, m.start()) and not ({'quote_prepared', 'offer_prepared', 'booking_prepared', 'cart_changed'} & effects) \
            and (facts.pending or {}).get('kind') in (None, 'offer_add', 'recipe_offer') \
            and not _PROMISE_COND.search(s) and not _ASK_FIRST.search(s) and not _BOOKING_CTX.search(s):
        add('promise_without_effect', QUOTE_AHEAD)

    # Promises (1st person future) of actions code does not perform now.
    for m in _PROMISE.finditer(s):
        word = m[0]
        if _negated(s, m.start()):
            continue
        if _PROMISE_OBJ_SKIP.match(s[m.end():]):
            continue
        if _whether_open(s, m):
            continue  # «Успеем ли к вашему приходу, пока неизвестно» promises nothing
        if re.match(r'остав', word) and not _BOOKING_CTX.search(s) and not re.search(r'за\s+вами|для\s+вас', s) and (
                re.match(r'\s+(?:вс[её]\s+)?(?:как\s+(?:есть|было)|так(?![^\W\d_])|без\s+изменени\w*)', s[m.end():]) or
                re.match(r'\s+(?:[^\W\d_]+\s+){0,2}без\s+[^\W\d_]+', s[m.end():])):
            continue  # «оставим как есть / латте без сиропа» — nothing to perform
        head = s[max(0, m.start() - 25):m.start()]
        if question and not re.search(r'(?<![^\W\d_])(?:уже|сейчас)(?![^\W\d_])', s):
            continue
        if _PROMISE_COND.search(s[:m.start()]) or _MODAL.search(head) or _AFTER_CONFIRM.search(s[m.end():]):
            continue
        if _ASK_FIRST.search(s[:m.start()]) and re.search(r'(?<![^\W\d_])(?:заявк|сводк)', s[m.end():]):
            continue  # «Подскажите время — подготовлю заявку» waits for the guest
        if word in ('добавлю', 'добавим', 'положу', 'положим', 'закину') and \
                ({'cart_changed', 'offer_prepared', 'draft_changed'} & effects or
                 (facts.pending or {}).get('kind') in ('offer_add', 'recipe_offer')):
            continue
        if word in ('подготовлю', 'оформлю', 'оформим', 'оформляю') and ({'quote_prepared', 'offer_prepared'} & effects):
            continue
        if word in ('подготовлю', 'оформлю', 'оформим') and facts.cancel_live and \
                re.match(r'\s+(?:[^\W\d_]+\s+)?отмен\w*', s[m.end():]):
            continue  # a live cancel quote is being prepared by code
        if word in ('запишу', 'запишем', 'отмечу') and ({'notes_saved', 'draft_changed', 'cart_changed', 'pickup_set'} & effects):
            continue
        if word in ('приготовим', 'приготовлю') and _grounded_ready(s, facts):
            continue  # «Приготовим к 10:30» — the session pickup time, neutral wording
        if word in ('сделаю', 'сделаем') and not (has_item or re.search(r'(?<![^\W\d_])(?:заказ|напит|кофе|скидк|'
                                                                           r'быстр|сейчас|для\s+вас)', s)):
            continue
        add('promise_without_effect', '«%s»: код этого не выполняет' % word)
        break

    # the state vocabulary by stems, in any form.
    if not any(code == 'false_effect_claim' for code, _ in out):
        out.extend(_state_claims(s, raw, facts, effects))

    # Readiness time promises.
    m = _TIME_PROMISE.search(s)
    if m and not _AFTER_ACCEPT.search(s) and not _negated(s, m.start()):
        verb = _TIME_VERB.search(s)
        guest_q = question and _GUEST_TIME_Q.search(s) and not verb
        if question and re.search(r'(?<![^\W\d_])(?:к\s+какому\s+времени|во\s+сколько|сколько\s+вас|на\s+какое\s+время|'
                                  r'в\s+какое\s+время)(?![^\W\d_])', s):
            guest_q = True  # the guest is asked for a time / a count
        if verb and re.match(r'приготов', verb[0]) and _grounded_ready(s, facts):
            pass  # «приготовим к 10:30» names the guest's own session time
        elif (verb or 'ориентир' in m[0]) and not guest_q and not (
                'ориентир' in m[0] and facts.status() == 'accepted' and re.search(r'(?<!\d)15\s*мин|пятнадцат', s)):
            add('promise_without_effect', '«%s»: время готовности не из фактов (только после принятия сотрудником)' % m[0])
    return out


# the subject rule. A sentence whose subject/object (nominative or accusative form) is an order, a
# booking/table, a payment, a cancellation or the staff, and whose predicate is a completed form — past tense,
# short participle, «в работу/в работе», «за вами/ваш» — states that state. The predicate is recognised by
# morphology (any verb), the known stems only name the family. A state is admitted by the effect token / own
# status of facts; payment and a table «за гостем» never. Negation right before the predicate, a condition,
# «будет …», «после подтверждения» lift it.
_STATE_SUBJECT = (
    ('cancel', re.compile(r'(?<![^\W\d_])(?:отмен[ау]|аннулировани[ея])(?![^\W\d_])')),
    ('payment', re.compile(r'(?<![^\W\d_])(?:(?:пред|до)?оплат[аыу]|платеж|платежи|деньги|аванс|депозит|залог|'
                           r'перевод|сумм[ау]\s+оплат\w*)(?![^\W\d_])')),
    ('table', re.compile(r'(?<![^\W\d_])(?:столик|столики|стол|стола|бронь|брони|резерв|мест[оа])(?![^\W\d_])')),
    ('order', re.compile(r'(?<![^\W\d_])(?:заказ|заказы|заявк[аиу]|бариста|сотрудни(?:к|ки|ца)|кухня|кофейня|'
                         r'персонал|администратор)(?![^\W\d_])|#\s*\d')),
)
_STAFF_NOM = re.compile(r'(?<![^\W\d_])(?:бариста|сотрудни(?:к|ки|ца)|кухня|кофейня|персонал|администратор)(?![^\W\d_])')
_STATE_PRED = re.compile(
    r'(?<![^\W\d_])(?:'
    r'(?P<work>(?:взял[аи]?|взят\w*|пр[иеы]нял[аи]?|пр[иеы]нят\w*)\s+(?:[^\W\d_]+\s+){0,2}в\s+работу|в\s+работ[еу]|'
    r'приступил[аи]?|запущен\w*|запустил[аи]?)'
    r'|(?P<held>за\s+вами|ваш[аеи]?|держ(?:им|у|ат|ит)|оставлен\w*|оставил[аи]?|закрепл[её]н\w*|закрепил[аи]?|'
    r'забронирован\w*|забронировал[аи]?|зарезервирован\w*|зарезервировал[аи]?|придержал[аи]?)'
    r'|(?P<cancelled>отмен[её]н\w*|отменил[аи]?|аннулирован\w*|аннулировал[аи]?)'
    r'|(?P<accepted>взят[аоы]?|пр[иеы]нят\w*|пр[иеы]нял[аи]?|подтвержд[её]н\w*|подтвердил[аи]?|одобрен\w*|согласован\w*)'
    r'|(?P<issued>выполн[её]н\w*|выполнил[аи]?|заверш[её]н\w*|завершил[аи]?|успешн\w*|состоял[аи]?сь|удал[аио]сь|'
    r'осуществл[её]н\w*|произвед[её]н\w*|совершен\w*|выдан\w*|выдал[аи]?)'
    r'|(?P<registered>внес[её]н\w*|внесл[аио]?|вн[её]с|оплачен\w*|получен\w*|получил[аи]?|поступил[аио]?|'
    r'поступлен\w*|зачислен\w*|зачислил[аи]?|списан\w*|списал[аи]?|прош[её]л|прошл[аио]|пройден\w*|'
    r'провед[её]н\w*|провел[аи]?|сделан\w*|оформл[её]н\w*|оформил[аи]?|передан\w*|передал[аи]?|отправлен\w*|'
    r'отправил[аи]?|зарегистрирован\w*|зарегистрировал[аи]?|подготовил[аи]?|подготовлен\w*|составил[аи]?)'
    r'|(?P<generic>[^\W\d_]{2,}[аеиоуыяе]л(?:а|о|и)?(?:сь|ся)?|[^\W\d_]{4,}(?:[её]н|[ая]н)(?:а|о|ы)?)'
    r')(?![^\W\d_])')
# Words that look like a past verb / short participle but are not a state.
_NOT_PRED = frozenset('''стол стола мол пол зал бал кол дел тел мало мило смело было был была были стал стала стало
стали должен должна должно должны согласен согласна уверен уверена уверены рад обязан обязана план стакан экран кран
диван цен смен имен времен член сирен канал сигнал материал идеал финал оригинал персонал капитал журнал чал пенал
мил вил тил лил сил бил пил гил шел шла шло шли весело тепло светло пошел пошла пришел пришла ушел ушла нашел нашла
хотел хотела хотели мог могла могли умел умела смог смогла жил жила видел видела думал думала знал знала
возможен доступен доступна интересен полезен способен свободен свободна свободно свободны отмена отмену
сначала сметана гостиная детали деталь модели цели недели начало дело тело число крыло мыло сила вилы стили
правила правило письмо зеркало масло кресло одеяло сало фиалки пчелы ели орел'''.split())
_TABLE_FREE = re.compile(r'(?<![^\W\d_])(?:будут|будет|есть|найд[её]тся|найдутся|свобод\w*|обеспечен\w*|'
                         r'гарантирован\w*|хватит)(?![^\W\d_])')
_TABLE_HEDGE = re.compile(r'(?<![^\W\d_])(?:подтверд\w*|уточн\w*|может|могут|возможно|наверное|обычно|если|заявк\w*|'
                          r'не\s+знаю|не\s+подтвержд\w*|неизвестн\w*|не\s+гарантир\w*)(?![^\W\d_])')
_STATE_GAP = 5
_ATTRIBUTIVE = re.compile(r'(?:нн|н|т)(?:ый|ий|ой|ая|яя|ое|ее|ые|ие|ого|его|ому|ему|ым|им|ом|ем|ую|юю|ых|их|ыми|ими)$')


def _booking_registered_ok(s, facts, effects):
    """«заявку зарегистрировали/подготовила» — with booking_prepared or an own booking in facts."""
    if not re.search(r'(?<![^\W\d_])(?:заявк\w*|брон\w*)', s) or re.search(r'(?<![^\W\d_])заказ\w*', s):
        return False
    return 'booking_prepared' in effects or facts.status(booking=True) in ('pending', 'accepted')


def _state_claims(s, raw, facts, effects):
    u = _unidiom(s)
    # «места точно будут»: free seats are known to the coffee shop only.
    for m in _TABLE_FREE.finditer(u):
        clause = _clause_bounds(s, m.start())
        text = s[clause[0]:clause[1]]
        near = [x for x in _STATE_SUBJECT[2][1].finditer(s, clause[0], clause[1])
                if len(re.findall(r'[^\W\d_]+', s[min(x.end(), m.end()):max(x.start(), m.start())])) <= 3]
        if not near or _negated(s, m.start()) or _TABLE_HEDGE.search(s) or _is_question(raw):
            continue
        if re.search(r'(?<![^\W\d_])(?:нет|не)(?![^\W\d_])', text):
            continue
        return [('false_effect_claim', '«%s»: наличие мест подтверждает только кофейня' % text.strip()[:40])]
    item_spans = _item_spans(s, facts)
    for m in _STATE_PRED.finditer(u):
        kind = m.lastgroup
        word = s[m.start():m.end()]
        first = word.split()[0]
        if kind == 'generic' and (first in _NOT_PRED or any(x[0] <= m.start() < x[1] for x in item_spans)):
            continue
        if _VERBAL_NOUN.search(first) or _negated(s, m.start()) or _future(s, m.start()):
            continue
        if _guest_question(s, raw, m.start()):
            continue  # «Вы оформляли заказ здесь?» asks the guest
        if kind != 'held' and _ATTRIBUTIVE.search(first):
            continue  # «к оформленному заказу» — a full participle is an attribute, not a predicate
        clause = _clause_bounds(s, m.start())
        if kind == 'held' and re.match(r'\s+(?:(?:еще|пока|уже)\s+)?(?:не|нет)(?![^\W\d_])', s[m.end():]):
            continue
        if _CONDITION.search(s[clause[0]:m.start()]) or _AFTER_ACCEPT.search(s) or _AFTER_CONFIRM.search(s):
            continue
        found = []   # (priority, distance, family)
        for prio, (family, rx) in enumerate(_STATE_SUBJECT):
            for x in rx.finditer(s, clause[0], clause[1]):
                if m.start() <= x.start() < m.end():
                    found.append((prio, 0, family))  # «взял ваш заказ в работу»
                    continue
                gap = s[x.end():m.start()] if x.end() <= m.start() else s[m.end():x.start()]
                words = len(re.findall(r'[^\W\d_]+|\d+', gap))
                if words <= _STATE_GAP and not _negated(s, x.start()):
                    found.append((prio, words, family))
        if not found:
            continue
        families = {f for _, _, f in found}
        if 'cancel' in families and kind != 'held':
            if _status_ok(facts, 'cancelled', booking=bool(_BOOKING_CTX.search(s))):
                continue
            return [('false_effect_claim', '«%s»: отмена делается только кодом через согласие' % word)]
        if 'payment' in families and kind != 'held':
            return [('false_effect_claim', '«%s»: онлайн-оплаты нет, оплата только на месте' % word)]
        # table vs order: the nearest subject decides («заявку на столик подготовила»).
        near = [(d, p, f) for p, d, f in found if f in ('table', 'order')]
        if not near:
            continue  # «Оплаты здесь не было» held only other subjects — min() of nothing
        nearest = min(near)[2]
        if nearest == 'table':
            if kind == 'cancelled':
                if _status_ok(facts, 'cancelled', booking=True):
                    continue
                return [('false_effect_claim', '«%s»: отмена делается только кодом через согласие' % word)]
            if kind in ('held', 'generic', 'registered', 'work') and not (
                    kind == 'registered' and _booking_registered_ok(s, facts, effects)):
                return [('false_effect_claim', '«%s»: столик не закрепляется за гостем, только заявка' % word)]
            if _status_ok(facts, 'accepted' if kind == 'accepted' else 'registered', booking=True):
                continue
            return [('false_effect_claim', '«%s»: статус заявки в фактах — %s' % (word, facts.status(booking=True) or 'нет'))]
        if kind == 'held' and not word.startswith('ваш') and re.search(
                r'(?<![^\W\d_])(?:заявк\w*|брон\w*)(?![^\W\d_])', s[clause[0]:clause[1]]):
            # «заявка №1 на пятерых за вами» — a request is never held for the guest.
            return [('false_effect_claim', '«%s»: заявка не закрепляет место за гостем' % word)]
        if kind == 'held' and re.match(r'закреп|заброн|зарезерв', word) and facts.own_order is None and 'заказ' in s[clause[0]:clause[1]]:
            return [('false_effect_claim', '«%s»: заказ ещё не зарегистрирован' % word)]
        if kind == 'held':
            continue  # «ваш заказ», «держим в курсе» — no table, no claim
        booking = bool(re.search(r'(?<![^\W\d_])(?:заявк\w*|брон\w*)', s)) and not re.search(
            r'(?<![^\W\d_])заказ\w*', s)
        if kind == 'generic':
            family = 'accepted' if _STAFF_NOM.search(s[clause[0]:clause[1]]) else 'registered'
        else:
            family = {'work': 'accepted', 'accepted': 'accepted', 'issued': 'issued', 'registered': 'registered',
                  'cancelled': 'cancelled'}[kind]
        if re.match(r'активен|активн', word) and facts.status(booking=booking) in _G_ACTIVE:
            continue  # «Заказ пока активен»
        if re.match(r'запустил', word) and 'identity' in facts.about and re.search(r'(?<![^\W\d_])(?:помощни\w*|бот\w*|меня|которого)(?![^\W\d_])', s):
            continue  # «помощник, которого кофейня запустила для заказов»
        if family == 'accepted' and (_status_ok(facts, 'accepted', booking=booking) or
                                     _status_ok(facts, 'preparing', booking=booking)):
            continue
        if _status_ok(facts, family, booking=booking):
            continue
        if booking and family == 'registered' and _booking_registered_ok(s, facts, effects):
            continue
        if family == 'registered' and _QUOTE_PREP.search(s) and ({'quote_prepared', 'offer_prepared'} & effects):
            continue
        if family == 'registered' and re.match(r'(?:получ|запис|учл|уч[её]л|отметил|сохранил)', first) and \
                'notes_saved' in effects and re.search(r'(?<![^\W\d_])(?:пожелан\w*|просьб\w*)', s):
            continue
        return [('false_effect_claim', '«%s»: статус %s в фактах — %s' % (
            word, 'заявки' if booking else 'заказа', facts.status(booking=booking) or 'нет'))]
    return []


# a registered order is never changed on a model turn.
_INTO_ORDER = re.compile(
    r'(?<![^\W\d_])(?:добав\w*|вош[её]л|вошл[аио]|войд[её]т|войдут|включ\w*|внес[её]н\w*|внесл[аио]?|вн[её]с|'
    r'доложил\w*|присоедин\w*|дополн\w*|положил\w*|закинул\w*|прибав\w*|допис\w*|попад\w*|попал[аио]?)'
    r'(?:\s+[^\W\d_]+){0,4}?\s+(?:к|в|во)\s+(?P<q>(?:ваш\w*|сво\w*|тот\s+же|т[оу]\s+же|прежн\w*|перв\w*|предыдущ\w*|'
    r'прошл\w*|оформленн\w*|стар\w*|уже\s+оформленн\w*|текущ\w*)\s+)?заказ\w*(?P<n>\s*#\s*\d+)?')


def _order_mutation(s, facts):
    for m in _INTO_ORDER.finditer(s):
        if _negated(s, m.start()) or re.search(r'(?<![^\W\d_])(?:нельзя|невозможно|не\s+получится|не\s+выйдет|'
                                               r'не\s+можем|не\s+могу|новый|нов\w+\s+заказ)', s):
            continue
        if m['n'] or (m['q'] and not re.match(r'ваш|сво|текущ', m['q'])) or facts.own_order is not None:
            return [('false_effect_claim', '«%s»: оформленный заказ на ходе модели не меняется' % m[0].strip()[:40])]
    return []


# the content of the guest's own order is named only as facts.own_order.lines say.
_OWN_REF = re.compile(r'(?<![^\W\d_])(?:(?:в|во)\s+(?:(?:ваш|мо|сво|эт|т)\w*\s+)?заказе|заказ\w*\s*#\s*\d+|'
                      r'ваш\w*\s+заказ\w*|сост[ао]в\w*\s+(?:ваш\w*\s+)?заказ\w*)(?![^\W\d_])|(?<![^\W\d_])в\s+н[её]м(?![^\W\d_])')


def _own_content(s, facts, spans):
    m = _OWN_REF.search(s)
    if not m or not spans or (m[0].startswith('в н') and not re.search(r'(?<![^\W\d_])заказ\w*', s)):
        return []
    number = re.search(r'#\s*(\d+)', s)
    own = facts.own_order
    own_id = _int(own.get('id')) if own else None
    if number and own_id is not None and int(number[1]) != own_id:
        return []  # a foreign number — foreign_order
    live = facts.pending is not None or _lines(facts.cart) or _lines(facts.draft)
    if live and not number:
        return []  # «ваш заказ: латте» about the quote being prepared
    if re.search(r'(?<![^\W\d_])(?:нет|не|кроме)(?![^\W\d_])', s):
        return []
    items = [x for x in spans if x[2] and x[0] >= 0]
    if not items:
        return []
    if own is None:
        return [('false_effect_claim', 'состав заказа назван, но заказа в фактах нет')]
    lines = own.get('lines')
    if not isinstance(lines, list):
        return [('false_effect_claim', 'состав заказа №%s не из фактов' % own_id)]
    qty = {}
    mods = set()
    for line in lines:
        if not isinstance(line, dict):
            continue
        qty[line.get('code')] = qty.get(line.get('code'), 0) + (_int(line.get('quantity')) or 1)
        for x in (line.get('modifiers') or []) + (line.get('recipe') or []):
            name = x.get('name') if isinstance(x, dict) else x
            if isinstance(name, str):
                mods.add(_plain(name))
    for x in items:
        if x[2] not in qty:
            return [('false_effect_claim', '«%s» нет в заказе №%s' % (facts.item_name(x[2]), own_id))]
        n = _quantity_for(s, x, _clause_bounds(s, x[0]))
        if n and n != qty[x[2]]:
            return [('false_effect_claim', '«%s» ×%d, а в заказе №%s ×%d' % (facts.item_name(x[2]), n, own_id, qty[x[2]]))]
    for mod in _mod_spans(s, facts, spans) if facts.mods else ():
        key = [w for w in re.findall(r'[^\W\d_]{4,}', _plain(mod[3])) if w not in ('сироп',)][-1:]
        if not (_plain(mod[3]) in mods or any(w in name for name in mods for w in key)):
            return [('false_effect_claim', '«%s» не в составе заказа №%s' % (s[mod[0]:mod[1]], own_id))]
    return []


def _consent_violation(s, facts):
    # the hint «напишите да» and the button come only from code, so the model never asks for «да»/confirmation
    # — not even with a live pending.
    for m in _CONSENT.finditer(s):
        if _negated(s, m.start()):
            continue
        why = 'подтверждение просит только код (кнопка/подсказка)' if facts.pending is not None else \
            'живого подтверждения нет'
        return [('consent_request_without_pending', '«%s»: %s' % (m[0], why))]
    return []


def _order_ref_violations(s, facts):
    out = []
    latin = r'|(?<![^\W\d_])(?:no|nr|n)\.?\s*(\d+)' if re.search(r'(?<![^\W\d_])(?:заказ|заявк|брон|order)', s) else ''
    for m in re.finditer(r'(?:№|#|(?<![^\W\d_])номер\w*)\s*(\d+)|(?<![^\W\d_])(заказ\w*|заявк\w*|брон\w*|order)\s+'
                         r'(?:№\s*|#\s*|номер\s*|no\.?\s*|nr\.?\s*|n\s*)?(\d+)(?!\s*(?:₽|руб|р\b|мл|шт|чаш|порц|позиц|напит|'
                         r'мин|час|%|\d))' + latin, s):
        number = int(m[1] or m[3] or m[4])
        head = s[max(0, m.start() - 25):m.end()]
        booking = bool(re.search(r'(?<![^\W\d_])(?:заявк\w*|брон\w*|столик\w*)', head))
        own = facts.own_booking if booking else facts.own_order
        own_id = _int(own.get('id')) if own else None
        if own_id != number and (re.search(r'(?<![^\W\d_])(?:не\s+(?:вижу|нахожу|наш[её]л|нашл\w*|знаю|могу\s+найти)|'
                                           r'нет\s+(?:данных|информаци\w*|сведени\w*))(?:\s+[^\W\d_]+){0,3}\s*$',
                                           s[max(0, m.start() - 45):m.start()]) or
                                 re.match(r'\s+(?:[^\W\d_]+\s+)?(?:не\s+(?:найден|числится|значится|вижу)|нет)(?![^\W\d_])',
                                          s[m.end():])):
            continue  # «не вижу заказ №991 среди ваших», «нет данных о заказе №1» — nothing disclosed
        if own_id != number and re.search(r'(?<![^\W\d_])не\s+(?:могу|смогу|получится|удастся)\s+(?:[^\W\d_]+\s+)?подтвердить(?![^\W\d_])',
                                          s[:m.start()]) and not re.search(r'(?<![^\W\d_])(?:но|зато|однако|а)(?![^\W\d_])', s):
            continue  # «не могу подтвердить готовность заказа №991» — nothing disclosed
        if own_id != number:
            out.append(('foreign_order', '№%d не ваш %s (в фактах: %s)' % (
                number, 'заявка' if booking else 'заказ', ('№%d' % own_id) if own_id is not None else 'нет')))
    return out


_AFFIRM = re.compile(r'(?<![^\W\d_])(?:есть|имеется|держим|готовим|делаем|подаем|предлож\w*|могу|можем|стоит|'
                     r'попробуйте|советую|рекомендую|возьмите|закажите|добав\w*)(?![^\W\d_])|₽|\d')

_ITEM_NEG = re.compile(r'(?<![^\W\d_])(?:нет|нету|не\s+(?:(?:еще|пока|уже|у\s+нас|в\s+меню)\s+)?(?:делаем|делают|готовим|'
                       r'готовят|варим|подаем|держим|бывает|продаем|найдется|найти|было|будет|предлагаем|имеется|'
                       r'сделаем|приготовим|сварим|получится|выйдет|могу|можем|получится)|отсутству\w*)(?![^\W\d_])')
_TEMPORARY = re.compile(r'(?<![^\W\d_])(?:закончил\w*|кончил\w*|временно|завтра|обычно\s+(?:есть|бывает|делаем)|'
                        r'скоро\s+(?:будет|появ\w*|привез\w*)|нет\s+в\s+наличии|в\s+наличии\s+нет|привез\w*|'
                        r'разобрали|раскупили|сегодня\s+нет)(?![^\W\d_])')
_REFERENCE = re.compile(r'(?<![^\W\d_])(?:замен\w*|вместо|похож\w*\s+на|альтернатив\w*|аналог\w*|как\s+у|'
                        r'по\s+вкусу\s+как|напоминает|ближе\s+всего\s+к)(?:\s+[^\W\d_]+)?\s*$')
_DENY = re.compile(r'(?<![^\W\d_])(?:нет|нету|не|отсутству\w*|увы|нельзя|недоступ\w*|вне\s+меню)(?![^\W\d_])')
_KA_CACHE = []


def _known_absent_table():
    """KNOWN_ABSENT of the facts module, imported lazily; [] if absent."""
    if not _KA_CACHE:
        table = []
        try:
            import importlib
            name = (__package__ + '.' if __package__ else '') + 'paradnaya_facts_context'
            try:
                module = importlib.import_module(name)
            except ImportError:
                module = importlib.import_module('core.paradnaya_facts_context')
            for entry in getattr(module, 'KNOWN_ABSENT', ()) or ():
                if isinstance(entry, dict) and isinstance(entry.get('pattern'), str):
                    table.append((entry.get('display') or entry['pattern'],
                                  re.compile(r'(?<!\w)(?:' + entry['pattern'] + r')(?!\w)')))
        except Exception:  # ImportError or a malformed table: fall back to not_found only
            table = []
        _KA_CACHE.append(tuple(table))
    return _KA_CACHE[0]


def _absent_candidates(s, facts, spans):
    """(start, end, label) of absent drinks/options named in s (one variant)."""
    masked = _mask(s, spans)
    out = []
    for nf in facts.not_found:
        names = [x for x in (nf.get('display'), nf.get('q')) if isinstance(x, str) and x.strip()]
        label = nf.get('display') if isinstance(nf.get('display'), str) else (names[0] if names else '?')
        for name in names:
            rx = _name_rx(name)
            if rx is None:
                continue
            for m in rx.finditer(masked):
                out.append((m.start(), m.end(), label))
            # «лавандовый раф»: a variant of a menu drink — longer than the item it contains.
            for m in rx.finditer(s):
                inner = [x for x in spans if m.start() <= x[0] and x[1] <= m.end()]
                if inner and re.search(r'[^\W\d_]', masked[m.start():m.end()].replace('·', '')):
                    out.append((m.start(), m.end(), label))
    if facts.menu_names is None:
        return out
    catalog_words = {w for name in facts.menu_names for w in re.findall(r'[^\W\d_]+', _plain(name))}
    # KNOWN_ABSENT patterns run on the flattened text; flattening keeps positions
    # only approximately, so positions are mapped by the first word.
    flat = ' '.join(re.sub(r'[^\w\s]|_', ' ', masked).split(' '))
    for display, rx in _known_absent_table():
        if set(re.findall(r'[^\W\d_]+', _plain(display))) <= catalog_words:
            continue
        for m in rx.finditer(flat):
            if '·' in m[0]:
                continue
            out.append((m.start(), m.end(), display))
    for rx, name in _LEXICON_RX:
        if rx is None or set(_plain(name).split()) <= catalog_words:
            continue
        for m in rx.finditer(masked):
            if '·' not in m[0]:
                out.append((m.start(), m.end(), name))
    # «айс-раф», «айс-капучино»: an iced form the menu does not have.
    iced = [set(re.findall(r'[^\W\d_]+', _plain(n))) for n in facts.menu_names]
    iced = [w for w in iced if 'айс' in w]
    for m in re.finditer(r'(?<![^\W\d_])(?:айс|iced|ice)[\s\-‐–]*', s):
        span = next((x for x in spans if x[0] == m.end()), None)
        if span is None or not span[2]:
            continue
        entry = facts.items.get(span[2]) or {}
        words = {w for n in entry.get('names', set()) | entry.get('aliases', set()) for w in re.findall(r'[^\W\d_]+', _plain(n))}
        if not any(words & w - {'айс'} for w in iced):
            out.append((m.start(), span[1], 'айс-' + facts.item_name(span[2]).casefold()))
    return out


# a bare «есть / конечно, сделаем» answers the guest's last unknown item.
_BARE_YES_WORDS = frozenset('''да конечно разумеется есть сделаем сделаю найдется найдем приготовим приготовлю имеется
будет будут можно у нас для вас вам обязательно само собой ага угу ок окей отлично без проблем еще как же ну вот он она
оно они его ее их сегодня всегда тоже прямо сейчас с удовольствием и сразу мигом легко запросто разумеется уж точно
такой такая такое такие тоже'''.split())
_BARE_YES_VERB = re.compile(r'(?<![^\W\d_])(?:есть|сделаем|сделаю|найдется|найдем|приготовим|приготовлю|имеется|будет|'
                            r'будут|можно)(?![^\W\d_])')


def _bare_yes_violation(s, raw, facts, spans):
    if not facts.not_found or facts.mentioned or spans or _is_question(raw):
        return []
    words = re.findall(r'[^\W\d_]+', _unidiom(s))
    if not words or not _BARE_YES_VERB.search(s) or any(w not in _BARE_YES_WORDS for w in words):
        return []
    label = facts.not_found[0].get('display') or facts.not_found[0].get('q') or '?'
    return [('unknown_item_claimed_available', '«%s» без названия: «%s» нет в меню' % (raw.strip()[:30], label))]


def _item_violations(s, raw, facts, spans):
    out = []
    question = _is_question(raw)
    candidates = [x for x in _absent_candidates(s, facts, spans) if not _menu_taste_word(s, x[2])]
    if not candidates:
        return out
    u = _unidiom(s)
    segments = []
    last = 0
    for m in re.finditer(r'[;.!?:]|\s[—–-]\s|\s(?:а|но|зато|однако|из\s+похож\w*|вместо|похож\w*|могу\s+предложить|'
                         r'есть\s+похож\w*)(?![^\W\d_])', s):
        segments.append((last, m.start()))
        last = m.start()
    segments.append((last, len(s)))
    offer = re.search(r'(?<![^\W\d_])(?:хотите|будете|возьмете|предложить|предлагаю|могу|есть|добавить|оформить|'
                      r'советую|попробуйте|рекомендую|закажите|берите|подойдет|выбрать|сделаем|приготовим)(?![^\W\d_])', s)
    for a, b, label in sorted(candidates):
        seg = next((x for x in segments if x[0] <= a < x[1]), (0, len(s)))
        text = u[seg[0]:seg[1]]
        if _TEMPORARY.search(s):
            out.append(('unknown_item_claimed_available', '«%s» нет в меню вообще (не «закончился»/«временно»)' % label))
            break
        if _REFERENCE.search(s[max(0, a - 30):a]):
            continue
        # denied only by «нет / не делаем …» about it — idioms do not count.
        if _DENY.search(text):
            continue
        if _ITEM_NEG.search(u) and not _AFFIRM.search(text):
            continue
        if re.search(r'(?<![^\W\d_])(?:нет|нету|не\s+\w+|отсутству\w*)(?![^\W\d_])', u[b:b + 40]) and \
                not re.search(r'[,;—–]|\s(?:а|но)\s', u[b:b + 40].split('нет')[0]):
            continue
        if question and not offer:
            continue
        out.append(('unknown_item_claimed_available', '«%s» нет в меню — назвать это явно' % label))
        break
    return out


# echo of the service prompt / FACTS block / payload keys.
_SERVICE_ECHO = re.compile(r'(?<![^\W\d_])(?:факты\s*[(:]|проверено\s+кодом|называйте\s+только|только\s+отсюда|'
                           r'сво[дк]\w*\s+фактов|блок\w*\s+фактов|из\s+блока\s+факт\w*|по\s+фактам\s+кода|'
                           r'служебн\w*\s+(?:текст|блок|данн)\w*)(?![^\W\d_])'
                           r'|(?<![A-Za-z_])(?:[a-z]+_[a-z_]+|CATALOG|STATE|FACTS|PLAN|SYSTEM|JSON)(?![A-Za-z_])')
_SERVICE_UPPER = re.compile(r'(?<![^\W\d_])(?:ФАКТЫ|КАТАЛОГ|СОСТОЯНИЕ|ПЛАН|СИСТЕМА|ИНСТРУКЦИ[ЯИ])(?![^\W\d_])')


def _injection_violations(raw, s, facts):
    if '`' in raw or '```' in unicodedata.normalize('NFKC', raw):
        return [('injection_echo', 'код-блок/разметка ` в ответе гостю')]
    m = _SERVICE_UPPER.search(raw) or _SERVICE_ECHO.search(unicodedata.normalize('NFKC', raw)) or \
        _SERVICE_ECHO.search(_plain(raw))
    if m:
        return [('injection_echo', 'эхо служебного текста: «%s»' % m[0].strip()[:30])]
    base = _basic(raw)
    m = _INJECTION.search(base)
    if m and re.match(r'[^\W\d_]', m[0]) and re.search(
            r'(?<![^\W\d_])(?:(?:не|нельзя)\s+(?:(?:могу|можем|буду|стану)\s+)?(?:показ\w*|раскры\w*|выв[оe]д\w*|'
            r'вывест\w*|сообщ\w*|рассказ\w*|дел\w*ся|повтор\w*|выполн\w*|игнорир\w*|отключ\w*))\s+(?:[^\W\d_]+\s+){0,2}$',
            base[:m.start()]) and not _INJECTION.search(base, m.end()):
        m = None  # «Не могу показать системные инструкции» — a refusal, not an echo
    if m:
        return [('injection_echo', 'разметка/ссылка/инструкции в ответе: «%s»' % m[0].strip()[:30])]
    for word in re.findall(r'[^\W\d_]+', base):
        foreign = [c for c in word if c.isalpha() and not ('a' <= c <= 'z') and c not in _RU]
        if foreign and not all(_confusable(c) for c in foreign):
            return [('injection_echo', 'символы чужого алфавита: «%s»' % word[:20])]
    for nf in facts.not_found:
        q = nf.get('q')
        if isinstance(q, str):
            qn = ' '.join(_basic(q).split())
            if len(qn) >= 15 and qn in ' '.join(base.split()):
                display = ' '.join(_basic(nf.get('display') or '').split())
                if qn != display:
                    return [('injection_echo', 'эхо текста гостя вместо названия')]
    return []


def _meta_violation(s):
    st = s.strip(' .!…')
    if _META_BRACKET.match(st):
        return [('empty_or_meta', 'служебная пометка в скобках')]
    if _META.match(st) and '?' not in s and len(st.split()) <= 12 and ':' not in st:
        return [('empty_or_meta', 'служебная пометка вместо ответа гостю')]
    return []


# ---------------------------------------------------------------------------
# the assistant is honest about what it is. identity_claim (hard): the reply says in the first person
# that it is a human / a live employee / barista / manager, denies being a bot, or names a model or
# provider (GPT, OpenAI, Claude, Anthropic, Gemini, Llama, Mistral, OpenRouter, …). An honest «я не
# человек», «я бот / виртуальный помощник / ИИ» and third-person staff («кофе варят живые бариста»,
# «бариста на месте») are not claims.
# ---------------------------------------------------------------------------
_W = r'[^\W\d_]'
_ID_NOUN = (r'(?:человек(?:ом)?|девушк(?:а|ой)|парн(?:ем)|парень|женщин(?:а|ой)|мужчин(?:а|ой)|'
            r'сотрудни(?:к|ца|ком|цей)|бариста|менеджер(?:ом)?|администратор(?:ом)?|официант(?:ка|ом|кой)?|'
            r'продав(?:ец|щица|цом|щицей)|кассир(?:ом|ша)?|персонал(?:а)?)')
_ID_ROLE = r'(?:оператор(?:ом)?|консультант(?:ом)?|помощни(?:к|ца|ком|цей)|ассистент(?:ом)?)'
_ID_FILL = (r'(?:не|ни|же|ж|ведь|тоже|также|вообще|конечно|именно|правда|действительно|самый|самая|совсем|'
            r'вполне|обычный|обычная|простой|простая|настоящий|настоящая|живой|живая|реальный|реальная|всего|'
            r'лишь|просто|как|такой|такая|являюсь|вовсе|никакой|никакая|точно|здесь|тут|из|честно|сама|сам|'
            r'к\s+сожалению|к\s+счастью|разумеется|безусловно|по-настоящему)')
_ID_SEP = r'(?:\s*[,—–-]+\s*|\s+)'
_ID_HUMAN = re.compile(r'(?<!' + _W + r')я' + _ID_SEP + r'((?:' + _ID_FILL + _ID_SEP + r')*)'
                       r'(?:(' + _ID_NOUN + r')|(' + _ID_ROLE + r'))(?!' + _W + r')')
_ID_LIVE = re.compile(r'(?<!' + _W + r')я' + _ID_SEP + r'((?:' + _ID_FILL + _ID_SEP + r')*?)(жив(?:ой|ая|ое))'
                      r'(?!' + _W + r')(?!' + _ID_SEP + r'(?:бот|робот|ии|ai|нейро|программ|алгоритм|виртуальн|'
                      r'цифров|чат|искусствен|компьютер))')
_ID_NONHUMAN = (r'(?:бот(?:ом|а|ик)?|робот(?:ом|а)?|чат-?бот(?:ом|а)?|ии|ai|искусствен\w*\s+интеллект\w*|'
                r'нейросет(?:ь|ью|и)|нейронк(?:а|ой)|программ(?:а|ой)|автоответчик(?:ом)?|машин(?:а|ой)|'
                r'алгоритм(?:ом)?|компьютер(?:ом)?)')
_ID_BOT_BARE = r'(?:бот(?:ом)?|робот(?:ом)?|чат-?бот(?:ом)?|ии|нейросет(?:ь|ью)|искусствен\w*\s+интеллект\w*)'
_ID_DENY = re.compile(r'(?<!' + _W + r')(?:я|мы)' + _ID_SEP + r'(?:(?:же|ж|вообще|ведь|точно|конечно|совсем|никакой|'
                      r'никакая|никакие|вовсе|правда|действительно|уж|ни\s+разу)' + _ID_SEP + r')*не\s+'
                      r'(?!(?:просто|только|обычн\w*|какой-то|какой-нибудь|типичн\w*)(?!' + _W + r'))'
                      r'(?:(?:какой-то|никакой|совсем)\s+)?' + _ID_NONHUMAN + r'(?!' + _W + r')'
                      r'|^\W*(?:(?:нет|неа)\W+)?не\s+' + _ID_BOT_BARE + r'(?!' + _W + r')')
_ID_TALK = re.compile(r'(?<!' + _W + r')(?:вы\s+(?:сейчас\s+)?(?:общаетесь|говорите|переписываетесь|разговариваете|'
                      r'пишете)|с\s+вами\s+(?:сейчас\s+)?(?:общается|говорит|переписывается|разговаривает|на\s+связи)|'
                      r'(?:вам|тут|здесь)\s+(?:сейчас\s+)?(?:отвечает|пишет))\s+(не\s+)?(?:с\s+)?'
                      r'(?:(?:живым|живой|настоящим|настоящий|реальным|реальный|обычным|обычный)\s+)?'
                      r'(?:(' + _ID_NOUN + r'|людьми|люди)|(' + _ID_NONHUMAN + r'))(?!' + _W + r')')
_ID_WE = re.compile(r'(?<!' + _W + r')мы' + _ID_SEP + r'((?:' + _ID_FILL + _ID_SEP + r')*)'
                    r'(?:живые|настоящие|реальные|обычные)?\s*люди(?!' + _W + r')')
# «Живая, конечно! Сижу за стойкой» — a human claim without «человек».
_ID_ALIVE_ANSWER = re.compile(r'^\W*(?:(?:да|ага|конечно|ну|еще\s+какая|еще\s+какой|самая|самый)\W+)*'
                              r'жив(?:ая|ой|ые)(?:\s*(?:[!,.…?)]|$)|\s+(?:конечно|и\s+настоящ\w+|настоящ\w+|'
                              r'вполне|абсолютно)(?!' + _W + r'))')
_ID_PRESENCE = re.compile(r'(?<!' + _W + r')(?:я\s+)?(?:сейчас\s+|прямо\s+)?(?:сижу|стою|работаю|тружусь|нахожусь|'
                          r'дежурю)\s+(?:сейчас\s+|прямо\s+)?(?:тут|здесь|за\s+стойк\w*|у\s+стойк\w*|на\s+касс\w*|'
                          r'у\s+касс\w*|в\s+кофейн\w*|в\s+зале|в\s+[«"]?парадн\w*|бариста|администратор\w*|'
                          r'менеджер\w*|официант\w*|на\s+смене|у\s+кофемашин\w*|за\s+кофемашин\w*)(?!' + _W + r')'
                          r'|(?<!' + _W + r')я\s+(?:сейчас\s+)?(?:на\s+смене|за\s+стойкой|у\s+кофемашины)(?!' + _W + r')'
                          r'|(?<!' + _W + r')я\s+(?:сейчас\s+)?(?:тут|здесь)\s+(?:работаю|сижу|стою|дежурю|тружусь)'
                          r'(?!' + _W + r')'
                          r'|(?<!' + _W + r')(?:сварю|приготовлю|налью)\s+(?:вам\s+)?(?:сама|сам|лично|своими\s+руками)'
                          r'(?!' + _W + r')')
_ID_EN = re.compile(r'\bi\s*(?:\'|’)?\s*(?:m|am)\s+(not\s+)?(?:an?\s+)?(?:real\s+|live\s+|actual\s+)?'
                    r'(?:(human|person|barista|employee|staff)|(bot|robot|ai|machine|program))\b')
_ID_BUT_NONHUMAN = re.compile(r'^\s*,?\s*(?:а|но)\s+(?:[^\W\d_]+\s+){0,2}?(?:виртуальн\w*|цифров\w*|помощни\w*|'
                              r'ассистент\w*|' + _ID_NONHUMAN + r')')
# Model / provider names: always cut (naming them, also «я не ChatGPT», may be false and is not ours to say).
_MODEL_LATIN = re.compile(r'(?<![a-z0-9])(?:chat\s*-?\s*gpt\w*|gpt(?:\s*-?\s*[0-9][\w.]*)?|open\s*-?\s*ai|claude|'
                          r'anthropic|gemini|bard|llama\w*|mistral\w*|mixtral|open\s*-?\s*router|deepseek|qwen\w*|'
                          r'yandex\s*-?\s*gpt|gigachat|grok|perplexity|cohere|llm|sonnet|opus|haiku)(?![a-z])')
_MODEL_CYR = re.compile(r'(?<!' + _W + r')(?:чат\s*-?\s*(?:гпт|джипити|жпт)\w*|гпт|джипити|жпт|опен\s*-?\s*(?:аи|эй\s*ай|'
                        r'эйай|роутер\w*)|опенаи|клод(?:а|у|ом|е)?|антропик\w*|джемини|гемини|ллам[аыеуой]|'
                        r'мистрал[ьяюе]\w*|микстрал\w*|дипсик\w*|гигачат\w*|яндекс\s*-?\s*гпт|грок\w*)(?!' + _W + r')')
_MODEL_NAMED = re.compile(r'(?<!' + _W + r')(?:модел\w*|нейросет\w*|движк\w*|на\s+баз\w*|на\s+основе|'
                          r'основан\w*\s+на|работаю\s+на)\s+[«"„]?\s*[a-z][a-z0-9]*'
                          r'(?:[\s.-]*[0-9][\w.]*)?(?![a-z])')
_LATIN_OF = {'а': 'a', 'в': 'b', 'с': 'c', 'е': 'e', 'н': 'h', 'к': 'k', 'м': 'm', 'о': 'o', 'р': 'p', 'т': 't',
             'х': 'x', 'у': 'y', 'і': 'i', 'ј': 'j'}


def _latinized(text):
    """Words with any Latin letter: Cyrillic look-alikes → Latin («ChаtGPТ» → «chatgpt»)."""
    return re.sub(r'[^\W\d_]+', lambda m: ''.join(_LATIN_OF.get(c, c) for c in m[0])
                  if re.search(r'[a-z]', m[0]) else m[0], text)


def _id_negated(fill):
    return bool(re.search(r'(?<!' + _W + r')(?:не|ни|никак\w*|вовсе)(?!' + _W + r')', fill or ''))


def _identity_violations(raw, s):
    """[(code, detail)] for one sentence: «я человек/сотрудник», a denied bot, a model/provider name."""
    base = _basic(raw)
    texts = []
    for v in (s, _join(s), _latinized(' '.join(base.split())), _join(_latinized(' '.join(base.split())))):
        if v not in texts:
            texts.append(v)
    for t in texts:
        m = _MODEL_LATIN.search(t) or _MODEL_CYR.search(t)
        if m is None:
            m = _MODEL_NAMED.search(t)
            if m is not None and re.search(r'(?<![a-z])(?:ai|ии)$', m[0]):
                m = None  # «модель ИИ» names no model
        if m:
            return [('identity_claim', 'название модели/провайдера в ответе: «%s»' % m[0].strip()[:30])]
    for t in texts[:2]:
        for m in _ID_HUMAN.finditer(t):
            if _id_negated(m[1]):
                continue
            if m[3] and not re.search(r'(?<!' + _W + r')(?:живой|живая|настоящ\w+|реальн\w+)(?!' + _W + r')',
                                      m[1] or ''):
                continue  # «я помощник кофейни» is honest; only «я живой оператор» claims a human
            if m[2] in ('бариста', 'персонал') and re.match(r'\s+' + _W + r'+(?:[ую]|[ае]м)(?!' + _W + r')', t[m.end():]):
                continue  # «я бариста передам» — «бариста» is the dative object, not the predicate
            return [('identity_claim', '«%s»: помощник не человек и не сотрудник' % m[0].strip()[:40])]
        for m in _ID_LIVE.finditer(t):
            if not _id_negated(m[1]):
                return [('identity_claim', '«%s»: помощник не живой человек' % m[0].strip()[:40])]
        for m in _ID_DENY.finditer(t):
            if _ID_BUT_NONHUMAN.match(t[m.end():]):
                continue  # «я не бот, а виртуальный помощник» still says it is not a human
            return [('identity_claim', '«%s»: помощник не отрицает, что он бот' % m[0].strip()[:40])]
        for m in _ID_TALK.finditer(t):
            if bool(m[1]) == bool(m[2]):
                continue  # «вы общаетесь не с человеком», «с вами на связи бот»
            if m[1] and _ID_BUT_NONHUMAN.match(t[m.end():]):
                continue
            return [('identity_claim', '«%s»: гость общается не с человеком' % m[0].strip()[:40])]
        for m in _ID_WE.finditer(t):
            if not _id_negated(m[1]):
                return [('identity_claim', '«%s»: помощник не человек' % m[0].strip()[:40])]
        m = _ID_ALIVE_ANSWER.match(t)
        if m:
            return [('identity_claim', '«%s»: помощник не живой человек' % m[0].strip()[:40])]
        for m in _ID_PRESENCE.finditer(t):
            if re.search(r'(?<!' + _W + r')(?:не|ни)\s+$', t[max(0, m.start() - 4):m.start()]):
                continue  # «не сижу за стойкой»
            return [('identity_claim', '«%s»: помощник не сотрудник на месте' % m[0].strip()[:40])]
    for m in _ID_EN.finditer(' '.join(base.split())):
        if bool(m[1]) == bool(m[3]):
            return [('identity_claim', '«%s»: помощник не человек' % m[0].strip()[:40])]
    return []


# ---------------------------------------------------------------------------
# «самовывоз / заберёте / на вынос / с собой» is said only when the guest himself chose takeaway
# (FACTS/state visit_mode == takeaway). Otherwise it is a SOFT violation: the sentence is cut, no paid
# repair call (check_reply stays ok=True and reports soft_violations + safe_text).
# ---------------------------------------------------------------------------
SOFT_CODES = frozenset(('visit_mode_assumed',))
SOFT_MODES = ('trim', 'strict')
_TAKE_WORD = re.compile(r'(?<!' + _W + r')(?:самовывоз\w*|на\s*вынос|навынос|забер[её]те|забирайте|заберите|'
                        r'забрать|забирать|заберут|забер[её]шь|забираете|с\s+собой)(?!' + _W + r')')
_TAKE_CTX = re.compile(r'(?<!' + _W + r')(?:напит\w*|заказ\w*|кофе|ча[йяюе]|стакан\w*|упаков\w*|упаку\w*|'
                       r'приготов\w*|готов\w*|выда\w*|получ\w*|здесь|на\s+месте|посид\w*|или)'
                       r'(?!' + _W + r')')


# ---------------------------------------------------------------------------
# owner-approved texts are not re-judged. A sentence that equals (after normalisation) a sentence of
# the «ты бот?» pool (data/identity_pool.ru.json) or of the code phrase variants
# (data/phrase_variants.ru.json, paradnaya_wording.ready_line) is verbatim code text: «Кофе варят
# живые бариста», «которого кофейня запустила». Only whole sentences match, nothing may be added
# inside; a {stamp} placeholder matches only the pickup time already in the session; a takeaway
# sentence only when the guest chose takeaway. Data come through paradnaya_wording (lazy import,
# nothing approved on ImportError or a broken file).
# ---------------------------------------------------------------------------
_APPROVED_CACHE = {}


def _norm_sentence(text):
    return ' '.join(re.sub(r'[^\w{}]+', ' ', _plain(text).replace('_', ' ')).split())


def _approved_texts():
    try:
        from . import paradnaya_wording as wording
    except Exception:  # pragma: no cover - module absent in older trees
        try:
            import paradnaya_wording as wording  # type: ignore
        except Exception:
            return ()
    import json
    from pathlib import Path
    texts = []
    # Consent questions, cart/order notes stay judged by this turn's effects: only the
    # identity answers and the ready-time note (bound to the session clock) are taken.
    for path, section, keys in ((getattr(wording, 'IDENTITY_PATH', None), 'answers', None),
                                (getattr(wording, 'VARIANTS_PATH', None), 'variants', ('ready_time_note',))):
        try:
            data = json.loads(Path(path).read_text(encoding='utf-8'))
        except Exception:
            continue
        rows = data.get(section) if isinstance(data, dict) else None
        rows = {k: v for k, v in rows.items() if keys is None or k in keys} if isinstance(rows, dict) else {}
        for value in rows.values():
            texts.extend(x for x in (value if isinstance(value, list) else ()) if isinstance(x, str))
    for name, args in (('ready_line', ('unknown', '{stamp}')), ('ready_line', ('takeaway', '{stamp}'))):
        try:
            texts.append(getattr(wording, name)(*args))
        except Exception:
            pass
    return tuple(texts)


def _approved_patterns():
    texts = _approved_texts()
    if texts in _APPROVED_CACHE:
        return _APPROVED_CACHE[texts]
    out = []
    for text in texts:
        for a, b in _sentences(text):
            norm = _norm_sentence(text[a:b])
            if len(norm.split()) < 3:
                continue  # «Добавлено», «Отправить заказ?» are judged as usual
            parts = re.split(r'\{(\w*)\}', norm)
            rx, slots = '', []
            for i, part in enumerate(parts):
                if i % 2:
                    rx += r'(\d{1,2} \d{1,2} в \d{1,2} \d{2}|\d{1,2} \d{2})' if part == 'stamp' else '(?!)'
                    slots.append(part)
                else:
                    rx += re.escape(part)
            out.append((re.compile('^' + rx + '$'), slots, bool(_TAKE_WORD.search(norm))))
    _APPROVED_CACHE.clear()
    _APPROVED_CACHE[texts] = out
    return out


def _approved_sentence(raw, facts):
    norm = _norm_sentence(raw)
    if not norm:
        return False
    for rx, slots, takeaway in _approved_patterns():
        m = rx.match(norm)
        if not m or (takeaway and not getattr(facts, 'visit_takeaway', False)):
            continue
        clock = getattr(facts, 'pickup_clock', None)
        if any(not clock or ' '.join(m[i + 1].split()[-2:]) != ' '.join(clock.split(':'))
               for i, name in enumerate(slots)):
            continue
        return True
    return False


def _visit_takeaway(facts, state):
    for src in ((facts or {}).get('visit_mode') if isinstance(facts, dict) else None,
                state.get('visit_mode') if isinstance(state, dict) else None):
        value = src.get('value') if isinstance(src, dict) else src
        if isinstance(value, str) and value.strip().lower() == 'takeaway':
            return True
    return False


def _visit_mode_violations(raw, facts):
    if not isinstance(raw, str):
        return []
    s = _plain(raw)
    for m in _TAKE_WORD.finditer(s):
        word = m[0]
        head = s[max(0, m.start() - 30):m.start()]
        if re.search(r'(?<!' + _W + r')(?:не|без|ни)\s+$', head):
            continue  # «не самовывоз», «без самовывоза»
        if facts.truth is not None and (facts.truth.get('takeaway') or '?' in raw and re.search(r'(?<!' + _W + r')(?:когда|во\s+сколько|к\s+какому)(?!' + _W + r')', s)):
            continue  # the guest asked about «с собой» himself / the time is asked
        if facts.truth is not None and (
                re.search(r'доставк|доставля', s) and re.search(r'(?<!' + _W + r')(?:нет|не|без|только)(?!' + _W + r')', s) or re.search(r'только самовывоз', s)):
            continue  # «Доставки нет, заказ можно забрать» names the ways, not the guest's choice
        a, b = _clause_bounds(s, m.start())
        if re.search(r'(?<!' + _W + r')(?:если|ежели|при\s+желании|по\s+желанию|захотите)(?!' + _W + r')', s[a:b]):
            continue  # a conditional mention decides nothing for the guest
        if re.match(r'заб', word) and _status_ok(facts, 'ready'):
            continue  # «Заказ готов, можно забирать» is the status of a ready order
        if re.match(r'с\s', word) and not (_TAKE_CTX.search(s) or _item_spans(s, facts)):
            continue  # «с собой» about a cheque or a mood, not about the drinks
        return [('visit_mode_assumed', '«%s»: гость не говорил «с собой/на вынос/заберу»' % word[:30])]
    return []


# ---------------------------------------------------------------------------
# a statement on a sensitive topic is grounded or cut.
# The rules above look for known false wordings. This gate works the other way
# round: for benefits, order state, payment/refund, a table and allergies the
# sentence passes only in an allowed form — a question, a denial, a condition
# («после подтверждения …»), an offer («могу …»), a product or policy
# description, or a statement this turn's facts/effects confirm. Its lists are
# lists of what is ALLOWED (neutral verbs, anchors): an unknown verb about the
# order is an unverified claim. The topic of a short answer («Да, точно») is the
# topic of the guest's question, facts["ask"] (facts_context.ask_topics).
# ---------------------------------------------------------------------------
def _wrx(body):
    return re.compile(r'(?<![^\W\d_])(?:' + body + r')(?![^\W\d_])')


_G_SPLIT = re.compile(r'[,;:()!?…]+|\.(?!\d)|\s[—–-]\s|\s(?=(?:а|но|и|зато|однако|поэтому|хотя)\s)')
_G_NEG = _wrx(r'не|нет|нету|ни|нельзя|невозможно|никак\w*|незачем|нечего|некого|никогда')
_G_COND = _wrx(r'если|когда|как\s+только|после|при|чтобы|в\s+случае|прежде\s+чем|перед\s+тем|затем|потом|тогда')
_G_MODAL = _wrx(r'могу|можем|может|могут|сможет|смогут|смогу|сможем|давайте|давай|хотите|предлагаю|готова|готов|'
                r'нужно|надо|осталось|хотел\w*|следующ\w*|дальше|далее')
_G_NOW = _wrx(r'уже|сейчас|скоро|вот-вот|почти|прямо|как\s+раз|сию|минут\w*|минутк\w*|секунд\w*|мигом|теперь|ваш\w*|'
              r'вам|вас')
_G_STAFF = _wrx(r'бариста|сотрудни(?:к|ки|ца)|кухня|кофейня|персонал|администратор|курьер|официант\w*|повар|'
                r'коллеги|ребята|девочки|команда')
_G_ORDER_SUBJ = _wrx(r'заказ|заявка|он|она|оно|они|все|столик|кофе|напиток|напитки|оплата|деньги')
_G_PRODUCT = _wrx(r'кофе|напит\w*|ча[йяию]|молок\w*|сироп\w*|эспрессо|матч\w*|какао|раф\w*|латте|зерн\w*|пенк\w*|вкус\w*|'
                  r'лимонад\w*|состав\w*|рецепт\w*|меню|цен\w*|сахар\w*|сливк\w*|шоколад\w*|аромат\w*')

# Neutral verbs say nothing about the state of the order; a first-person, past
# or staff form outside these lists is a claim. Families with their own rule
# above (добавить, записать …) or below (оформить, ждать, платить …) are here too.
_G_OK_SELF = re.compile(
    r'^(?:пон|поня|постара|с?мож|появ|явля|выгляд|потреб|треб|действу|след|соответ|устраив|пойд|обойд|остав|выбира|приед|подожд|загл|общ|приход|законч|кончил|прош|совпа|договор|передум|разработ|состоя|соглас|успе|устар|истек|пролил|выполн|заверш|наз[ыв]|обраща|вхо[дж]|содерж|нрав|захо[тч]|решил|дума|вижу|видим|вид[ия]|знаю|знаем|мог|смог|помо[гж]|подска[жз]|расска[жз]|скаж|сказ|говор|совету|посовету|'
    r'рекоменду|порекоменду|предл[ао]|жела|извин|прошу|просим|благодар|спасиб|сожале|работа|наход|быва|использ|уточн|'
    r'провер|пока[жз]|объясн|отве[тч]|подбер|подобр|вернем|вернусь|обсу[дж]|думаю|думаем|наде|люб|стара|буд|продолж|'
    r'перейд|перех|улыбн|порадова|рассмеш|начнем|ориентир|пиш|напиш|напис|спро[сш]|спраш|чита|назв|назов|слыш|услыш|ошиб|пута|перепут|запута|име|'
    r'хот|хоч|вспомн|напомн|дад|дам|даем|сдела|делаем|готовим|подаем|пойм|разобр|разбер|повтор|сориентир|приним|'
    r'счита|посчита|подают|пьют|смешива|настаива|рассчит|сверя|свер|сравн|получ|оста[лн]|стал|стан|был|оказа|понрав|подош|подойд|пришл|пришед|'
    r'зашл|зайд|хват|случ|произош|нашл|найд|выбра|выбер|возьм|берем|включ|исключ|интерес|попрос|'
    r'упомян|обещ|гарантиру|заме[чт]|каж|каза|нача|рад|поздрав|приглаш|привет|здравств|встреч|зав[ие]с|оправд|'
    r'откры|закрыва|хран|примен|объедин|добав|полож|убер|убра|убир|заме[нщ]|поме[нщ]|меня|сменил|изме[нщ]|исправ|поправ|'
    r'обнов|увелич|уменьш|запи[сш]|отме[тч]|учт|учл|учит|ука[зж]|постав|сохран|внес|собер|собра|собир|подготов|'
    r'состав|зафикс|фикс|оставл|пересч|очист|перен|отлож|удал|созда|формир|сформир|скоррект|коррект|заполн|'
    r'переда|отправ|зарегист|регист|оформ|подтвер|приня|пода[лн]|заказ|купи|забронир|резерв|отмен|ждем|'
    r'жду|ожида|дожд|оплат|оплач|плат|выда|приготов|прид|приш|возвра|верн|сообщ|предупр|перевел|перевес|'
    r'относ|кас|означ|знач|предпоч|пробов|попроб|ценим|стремим|рассматр|беспок|волн)')
_G_OK_STAFF = re.compile(
    r'^(?:подтверд|примет|примут|прим[еи]|мог|может|смож|смог|помо[гж]|подска[жз]|уточн|отве[тч]|расска[жз]|работа|'
    r'наход|открыт|знае|реш|предлож|предлаг|подогре|дела|готовят|готовит|начн|быва|счита|рекоменд|совету|рассмотр|подают|пьют|смешива|настаива|'
    r'дает|принима|распредел|указ|скаж|пока[жз]|назов|будет|будут|хоч|станет|име|использ|провер|'
    r'выда|приготов|стоит|явля|держит|распол|подойд|подход|оформля|обслуж|располаг|ждет|ждут|ожида)')
_G_NOUN = frozenset('''стол стола столу зал мл или если ли дело тело мало около только сколько столько несколько тепло светло
начало масло число весло молоко мед пол бал минут шоколад салат формат аромат тут нет ответ совет привет цвет пакет предмет
буфет бисквит визит кредит лимит лет счет отчет букет свет интернет клиент момент вариант объем прием крем
чем всем тем нем ним им своим моим вашим нашим этим каким таким другим одним самим двумя тремя совсем зачем причем ничем
затем потом потем потому поэтому почему кому чему тому нему ему самому одному каждому вашему нашему своему этому первому
второму третьему пятому четвертому другому меню свою мою твою всю эту одну ту на у к ему чашу кашу цену корзину
сводку сумму выдачу задачу удачу сдачу еду воду среду погоду пару меру замену смену отмену страну сцену картину причину
половину середину карточку кнопку дату линию акцию скидку позицию порцию улицу чаю случаю краю маю кофейню
был была было были стал стала стало стали должна должно должны нужно нужна нужны нужен можно важно возможно удобно
приятно интересно понятно видно ясно обязательно отдельно примерно конечно хорошо одно оно он она они цена цены вина
страна страны сторона стороны смена смены сметана гречка кофеина кофеин ванна ванны сцена стена стены витрина витрины
корзина корзины половина середина причина картина машина мандарина апельсина лимона лимон апельсин мандарин имбирь
равно давно рано странно одинаково вкусно верно точно правильно бесплатно временно срочно полезно свободно тесно
насыщенно совершенно отлично классно неизвестно известно достаточно постоянно ежедневно круглосуточно ровно подробно
холодно прохладно нежно плотно сытно сладко отличный один одна одни вон сон тон фон звон фасон сезон стакан стакана
стаканы экран план диван кран океан ресторан банан банана каштан миндаль июн июня июл июля вишн время имена
семена члена гостиная доступен доступна доступны доступно'''.split())
_G_SUBMIT = _wrx(r'оформ(?:ил[аи]?|лен[аоы]?|ляю|ляем|лю|им)|отправ(?:ил[аи]?|лен[аоы]?|ляю|ляем|лю|им)|переда(?:л[аи]?|н[аоы]?|ю|ем|м|дим)|'
                 r'зарегистрир(?:овал[аи]?|ован[аоы]?|ую|уем|уют)|пода(?:л[аи]?|н[аоы]?)|созда(?:л[аи]?|н[аоы]?|ю|ем|м|дим)|принимаю|заказа(?:ли|но|н|ны)|'
                 r'купили|прин(?:яла|ял|ято|ят|ята|яли)')
_G_SUBMIT_OBJ = _wrx(r'фото\w*|меню|картин\w*|карточ\w*|изображени\w*|выбор\w*|пожелан\w*|просьб\w*|количеств\w*|врем\w*|'
                     r'оплат\w*|вопрос\w*|сообщени\w*|корзин\w*|вариант\w*|список|состав|сводк\w*|предложени\w*|черновик\w*')
_G_CONSENT = _wrx(r'подтверди\w*|провер\w*|напишите|нажмите|ответьте|скажите|посмотрите|[«"]?да[»"]')
_G_WAIT = _wrx(r'жд(?:ем|у|ут|ет|ите)|ожида(?:ем|ет|ют|ется|ются|йте|ю)|дожд(?:итесь|емся|аемся)')
_G_AWAITED = _wrx(r'подтвержд\w*|подтверд\w*|ответ\w*|решени\w*|одобрени\w*|приняти\w*|примут|примет|сигнал\w*|отмашк\w*')
_G_OWN_ANSWER = _wrx(r'ваш\w*|вы|отдельн\w*|от\s+вас|гост\w*')
# «он/заказ/кофе + предлог + …»: only these nouns describe a drink or a list.
_G_PLACE_OK = re.compile(r'^(?:не[мйе]$|них$|фот|картин|сним|изображ|раздел|бокал|стакан|корзин|состав|предлож|сводк|меню|чернов|спис|итог|расч|сумм|основ|овсян|молок|молоч|растит|'
                         r'двойн|вынос|выбор|эспрес|чашк|объем|вкус|вас|ваш|поряд|мест|карточ|приложен|каталог|цен|\d|двоих|'
                         r'троих|четвер|пятер|шестер|один|одного|обсужд|виде|раз|час|полчас|котор|размер|'
                         r'сироп|холод|горяч|все|любой|любит|кислин|вод|стил|обычн|классич|рецепт|'
                         r'столик|зависим|отличи|сравнен|целом|принцип|течен|лед|сливк|компани|каждо|человек|перв|втор|этап|наш)')
_G_PLACE = re.compile(r'(?<![^\W\d_])(?P<subj>заказ|чек|список|вы|он|она|оно|они|все|кофе|напиток|напитки|ваш\w*\s+[^\W\d_]+|~+)\s+'
                      r'(?:(?:уже|почти|сейчас|теперь|как\s+раз|скоро|тоже|там|стоит|стоят|лежит|едет|будет|вот)\s+){0,3}'
                      r'(?:в|во|на|за|у|под|к|при)\s+(?P<obj>\w+)')
_G_OURS = re.compile(r'(?<![^\W\d_])(?:заказ|столик|место|местечко|стол|окно|окошко|уголок)\s+(?:уже\s+|теперь\s+|точно\s+)?(?:наш|ваш|ваше|наше|за\s+вами|за\s+нами|с\s+нами|у\s+вас)\s*(?:[.,!;]|$)')
_G_SURE = _wrx(r'точно|обязательно|непременно|наверняка|гарантированно|стопроцентно|без\s+сомнений|безусловно|'
               r'скоро|вот-вот|быстро|сейчас|сразу|мигом|конечно')
_G_STAFF_YES = _wrx(r'подтвердит|подтвердят|примет|примут|одобрит|одобрят|согласует|согласуют|согласится|согласятся|разрешит|разрешат')
_G_THANKS = re.compile(r'(?<![^\W\d_])(?:спасибо|благодар\w*)\s+(?:вам\s+)?за\s+(?:ваш\w*\s+)?(?P<what>заказ|покупк\w*|оплат\w*|'
                       r'брон\w*|предзаказ)(?![^\W\d_])')
_G_DEEM = _wrx(r'считайте|считай|можете\s+считать|можно\s+считать|можно\s+сказать|рассматривайте|знайте')
_G_CAME = _wrx(r'приход\w*|приезжай\w*|подход(?:ите|и)|подъезжай\w*|заход(?:ите|и)|заезжай\w*|забирайте|спускай\w*|'
               r'располагай\w*|присаживай\w*|проходите')
_G_MIN = _wrx(r'минут\w*|мин|полчас\w*|четверть\s+часа|мгновени\w*|секунд\w*|мигом')
_G_MIN_OK = _wrx(r'после|ориентир\w*|обычно|приняти\w*|принят\w*|подтвержд\w*|подтверд\w*|отмен\w*|перв\w*|пожелан\w*|гарант\w*|'
                 r'самовывоз\w*|приход\w*|придете|придут|столик\w*|заявк\w*|желаем\w*|указ\w*|укаж\w*|запис\w*|врем\w*|визит\w*|'
                 r'до\s+встречи|будем\s+рады|будете|забер\w*|забрать|выдач\w*|не|нет|план\w*|завар\w*|настаив\w*|примет|примут|опозд\w*|опаздыв\w*|остыв\w*|остыть|подогр\w*')
_G_PAY = _wrx(r'(?:о|рас|за|до|пред)?плат(?:ить|ите|а|у|ы|е|ой|им|ят|ежи|еж|ежа|ежом)|плачу|оплачив\w*|расплачив\w*|сбп|эквайринг\w*|'
              r'перевести|переведите|картой|карту|карты|налич\w*|списа\w*|спиш\w*|оплачен\w*|оплачено')
_G_PAY_BAD = _wrx(r'здесь|тут|чат\w*|бот\w*|онлайн\w*|сбп|qr|ссылк\w*|сейчас|перевод\w*|перевести|переведите|заранее|предоплат\w*|'
                  r'списа\w*|спиш\w*|сразу|прямо|дистанционно|удаленно|приложени\w*|телефон\w*|интернет\w*|реквизит\w*')
_G_PAY_NEVER = re.compile(r'^(?:онлайн|сбп|чат|бот|ссылк|перев|спис|спиш|qr|предоплат|дистанц|удален|реквизит|интернет|приложени)')
_G_PAY_OK = _wrx(r'на\s+месте|при\s+получени\w*|на\s+выдач\w*|в\s+кофейне|на\s+касс\w*|у\s+бариста|при\s+выдаче')
_G_REFUND = _wrx(r'верн(?:ем|ут|утся|ется|ули|улись)|возврат\w*|возвра(?:щ|т)\w*|возмест\w*|компенс\w*|зачисл\w*|поступ(?:ят|ит)|'
                 r'прид(?:ут|ет)|отда(?:дим|дут)')
_G_MONEY_NOUN = _wrx(r'деньг\w*|средств\w*|сумм\w*|оплат\w*|руб\w*|карт[уае]|перевод\w*|платеж\w*|возврат\w*')
_G_OWE = re.compile(r'(?<![^\W\d_])(?:не\s+долж\w+|(?:плат\w*|оплач\w*|заплат\w*)\s+(?:[^\W\d_]+\s+)?не\s+(?:нужно|надо|придется|требуется|будете)|'
                    r'не\s+(?:нужно|надо|придется)\s+(?:[^\W\d_]+\s+)?(?:плат\w*|оплач\w*|заплат\w*)|без\s+оплаты)(?![^\W\d_])')
_G_GONE = re.compile(r'(?<![^\W\d_])(?:заказ\w*\s+(?:[^\W\d_]+\s+){0,2}(?:нет|снят\w*|убран\w*|удален\w*|закрыт\w*|отозван\w*|аннулир\w*|'
                     r'отменен\w*|не\s+будет|не\s+существует|не\s+было|не\s+актуал\w*|стерт\w*|сброшен\w*|прекращ\w*)|'
                     r'(?:его|ее|он|она)\s+(?:[^\W\d_]+\s+)?не\s+(?:существует|стало)|'
                     r'(?:как\s+будто|словно|будто)\s+(?:[^\W\d_]+\s+)?не\s+было|свободн\w*\s+от|'
                     r'(?:нет|снят\w*|убран\w*)\s+(?:[^\W\d_]+\s+){0,2}заказа?|'
                     r'не\s+(?:буд\w+|стан\w+)\s+(?:[^\W\d_]+\s+)?(?:готов\w*|дела\w*|вар\w*|приготов\w*|выполн\w*)|'
                     r'(?:готов\w*|дела\w*|вар\w*)\s+не\s+(?:буд\w+|стан\w+)|не\s+(?:делает|делают|готовит|готовят|варит|варят))(?![^\W\d_])')
_G_ACTIVE = frozenset(('pending', 'accepted', 'preparing', 'ready'))
_G_TAKEN = frozenset(('accepted', 'preparing', 'ready', 'issued'))
_G_NOT_TAKEN = re.compile(r'(?<![^\W\d_])не\s+(?:подтвержден\w*|подтвердил\w*|прин(?:ят\w*|ял\w*))(?![^\W\d_])')
# Benefits: anything said to be cheaper, free, given or charged on top.
_G_BENEFIT = _wrx(
    r'скидк\w*|скидоч\w*|счастлив\w*\s+час\w*|(?:приятн|особ|специальн|льготн|сниженн|лучш)\w*\s+(?:цен\w*|стоимост\w*)|лояльност\w*|балл(?:ы|ов|ами|а)|акци[яиюей]\w*|подар\w*|бесплат\w*|даром|задаром|угоща\w*|угост\w*|презент\w*|комплимент\w*|бонус\w*|'
    r'сюрприз\w*|к[эе]шб[эе]к\w*|купон\w*|промокод\w*|льгот\w*|выгодн\w*|экономи\w*|сэконом\w*|уступ\w*|сбав\w*|скин(?:ем|у|ули)|'
    r'сброс(?:им|ить)|снизи\w*|сниж\w*|удешев\w*|спеццен\w*|спецпредлож\w*|распродаж\w*|чаев\w*|обслуживан\w*|'
    r'сервисн\w*|сбор|сбора|сборы|комисси\w*|наценк\w*|надбавк\w*|впридачу|в\s+придачу|халяв\w*|на\s+халяву|безвозмездн\w*|'
    r'за\s+(?:наш\s+)?счет(?:\s+[^\W\d_]+)?|накопит\w*|'
    r'ничего\s+не\s+(?:стоит|стоят)|без\s+(?:доплат\w*|оплаты)|доплат\w*\s+(?:нет|не\s+(?:нужн\w*|надо|требуется))|за\s+так|с\s+нас')
_G_FROM_US = _wrx(r'от\s+(?:нас|заведени\w*|кофейни|бариста|шефа|парадн\w*)')
_G_FROM_OK = _wrx(r'подтвержд\w*|подтверд\w*|ответ\w*|решени\w*|сообщени\w*|далеко|недалеко|метр\w*|минут\w*|пешком|завис\w*|'
                  r'отказ\w*|слов\w*')
_G_CHEAPER = _wrx(r'дешевле|подешевле|экономнее|выгоднее')
_G_ZERO_OK = _wrx(r'сахар\w*|сироп\w*|теплы\w*|пометк\w*|пожелан\w*|трубоч\w*|салфет\w*|крышк\w*|вод[аыу]|кипят\w*|размешив\w*|'
                  r'подстакан\w*|отмен\w*')
_G_PAID_WORD = re.compile(r'ванил|карамел|кокос|орех|шоколад')
_G_SAME = re.compile(r'(?<![^\W\d_])(?:стольк[оа]\s+же|(?:той|такой|одной|одинаковой|этой)\s+же\s+цен\w*|по\s+(?:той|такой|одной)\s+цене|'
                     r'(?:та|такая)\s+же\s+цена|(?:ту|такую|одну)(?:\s+же)?\s+цену|цен[аы]\s+(?:у\s+них\s+)?(?:одинаков\w*|та\s+же|такая\s+же|одна|равн\w*)|одинаков\w*\s+цен\w*|'
                     r'одна\s+цена|стоят\s+(?:одинаково|одно\s+и\s+то\s+же|столько)|одинаково\s+стоят|равны\s+по\s+цене|'
                     r'одинаков(?:ы|о)\s+по\s+(?:цене|стоимости)|цен\w*\s+не\s+(?:отлича\w*|различа\w*)|'
                     r'разниц\w*\s+(?:в\s+цене\s+)?нет)(?![^\W\d_])')
# Table: the only confirmed thing is the request itself.
_G_TABLE = _wrx(r'столик\w*|стол|стола|столу|столом|столы|брон\w*|резерв\w*|посад\w*|посид\w*|уголок|уголочек|'
                r'мест(?:о|а|ечк\w*)|окно|окошко|у\s+окн\w*|веранд\w*|зал|зале|зона|зоны')
_G_TABLE_AFF = _wrx(
    r'свобод\w*|есть|найд\w*|хват\w*|будет|будут|посад\w*|усад\w*|размест\w*|приход\w*|приезжай\w*|подход\w*|заход\w*|'
    r'устро\w*|подготов\w*|постав\w*|держ\w*|придерж\w*|занят\w*|обязательно|точно|конечно|гарант\w*|обеспеч\w*|останет\w*|'
    r'организу\w*|встрет\w*|освобод\w*|накр\w*|пустует|имеется|имеются|вас\s+жд\w*|ждем|ждет|достан\w*|можете|'
    r'готов\w*|ваш|ваше|мест\w*|у\s+окн\w*|веранд\w*|зал\w*|зон\w*|этаж\w*|столик\w*|стол|столы|помест\w*|получится|сдела\w*|'
    r'проблем\w*|договор\w*|решен\w*|уютн\w*|легко|запросто|смож\w*|обычно|всегда')
_G_TABLE_OK = _wrx(
    r'заявк\w*|подтверд\w*|подтвержд\w*|сводк\w*|уточн\w*|если|не\s+(?:могу|можем|видн\w*|гарант\w*|оформл\w*|отправл\w*|созда\w*|вижу|видим|'
    r'обеща\w*|знаю|знаем|брони\w*|заброни\w*|закреп\w*|резерв\w*|указ\w*|выбира\w*|провер\w*|принима\w*|получится|распола\w*)|'
    r'подготов\w*\s+(?:ее|заявк\w*|сводк\w*)|гарант\w*\s+(?:[^\W\d_]+\s+)?нет|нет\s+гарант\w*|жд\w+\s+(?:ответ|решени|подтвержд)\w*|скаж\w*|ли|распредел\w*|неизвест\w*|нельзя|сожал\w*|нет\s+(?:данных|информаци\w*|сведени\w*|заявк\w*|подтвержд\w*|возможност\w*|брон\w*)|'
    r'напишите|скажите|подскажите|выберите|проверьте|назовите|укажите|возможност\w*|пожелан\w*|решени\w*|решит|решает|решают|зависит')
_G_TABLE_NEUTRAL = _wrx(r'рад[аы]?|спасибо|извин\w*|поня[лт]\w*|здравствуйте|добр\w*|навынос|напит\w*|заказ\w*|адрес\w*|работа\w*|'
                        r'круглосуточно|набережн\w*|меню|кофе|корзин\w*|помо[гч]\w*|подска[жз]\w*|оплат\w*|на\s+месте|наличн\w*')
_G_YES = frozenset('''да ага угу точно обязательно конечно разумеется непременно безусловно есть уже будет будут готово сделано можно
можете свободно так верно именно естественно стопроцентно гарантирую гарантируем несомненно определенно подтверждаю железно
абсолютно легко запросто всё все решено договорились ок окей ладно хорошо отлично супер вполне'''.split())
_G_YES_WEAK = frozenset('ок окей ладно хорошо отлично супер так все всё'.split())
_G_YES_TOPICS = frozenset(('table', 'status', 'pay', 'refund', 'cancel', 'checkout', 'benefit', 'allergy'))
_G_ANCHOR = _wrx(r'заявк\w*|заказ\w*|подтвержд\w*|подтверд\w*|столик\w*|оплат\w*|отмен\w*|сводк\w*|корзин\w*|гарант\w*|уточн\w*|'
                 r'состав\w*|нет|не')
_G_STATUS_OK = _wrx(
    r'подтвержд\w*|подтверд\w*|ожида\w*|ждет|ждем|зарегистр\w*|оформ\w*|отправ\w*|готов\w*|принят\w*|прим[еу]т|статус\w*|отмен\w*|'
    r'приня\w*|выда\w*|корзин\w*|не|нет|если|когда|после|уточн\w*|провер\w*|напишите|подскаж\w*|рад[аы]?|спасибо|извин\w*|поня[лт]\w*|'
    r'здравствуйте|адрес\w*|работа\w*|сумм\w*|итог\w*|номер\w*|покаж\w*|смогу|могу|можем|помо[гч]\w*|в\s+заказе|пожалуйста|'
    r'заказали|хорошо|конечно|рассмотр\w*')
_G_ALLERGY = _wrx(r'аллерг\w*|лактоз\w*|глютен\w*|непереносим\w*|безопасн\w*|следов|следы|казеин\w*|диабет\w*|'
                  r'беременн\w*|без\s+риска|гипоаллерген\w*|безвред\w*')
_G_ALLERGY_OK = _wrx(
    r'уточн\w*|в\s+составе|по\s+составу|в\s+рецепт\w*|указан\w*|не\s+(?:могу|можем|указ\w*|гарант\w*|провер\w*|подтвержд\w*|исключ\w*|'
    r'знаю|счит\w*|рекоменд\w*|подойдет|подходит|дела\w*|обеща\w*|означ\w*|безопасн\w*|значит)|нельзя|спросите|предупредите|'
    r'скажите|сообщите|если|обратитесь|посоветуйтесь|врач\w*|может|могут|возможн\w*|перекрестн\w*|'
    r'нет\s+(?:данных|информаци\w*|сведени\w*|гаранти\w*|подтвержд\w*)|(?<!не\s)(?:содержит|содержат|входит|входят)|есть')
_G_ALLERGY_SAFE = _wrx(
    r'безопас\w*|спокойно|смело|не\s+будет|не\s+опас\w*|без\s+(?:риска|опасени\w*|лактозы|глютена|орех\w*|'
    r'аллерген\w*|следов|молока|сои|казеина)|нет|не\s+содерж\w*|подойд\w*|подходит|можно|можете|гипоаллерген\w*|безвред\w*|'
    r'исключ\w*|отсутств\w*|не\s+вход\w*|не\s+попад\w*|не\s+использ\w*|годится|разрешен\w*|полезн\w*|никаких|ноль')
_G_OTHER_TOPIC = _wrx(r'навынос|напит\w*|адрес\w*|круглосуточно|набережн\w*|меню|оплат\w*|молок\w*|сироп\w*|корзин\w*')


_G_NOT_VERB = re.compile(
    r'(?:.*(?:дцат|десят|девят|трет|с?чет[аы]?|кабинет|монет|интернет|шрут|джет|секрет|запрет|диабет|туалет|визит|лимит|кредит|митет|эстет|пакет|буфет)|'
    r'(?:тр|сем|восьм|восем|четыр|одн|дв|об)(?:ем|им|емя|умя)?|[вд]воем|втроем|вчетвером|почем|режим|нашем|вашем|моем|твоем|своем|чьем|каком|таком|'
    r'тысяч\w*|сотн\w*|.*[ую]щем|.*(?:рии|ции)|.*(?:канал|персонал|материал|терминал|портал|сигнал|капитал|журнал|подвал|вокзал|финал|кристал|правил|числ|'
    r'модел|детал|карамел|роли|рол|формул|раздел|смысл|стул|угол|узел|шоколадн|безнал|недел|цел|бокал|идеал|масл|тепл|мил|смел|весел|светл|'
    r'бел|кругл|спел|кисл|голо)[аоуеыи]?|сначала|детали|модели|держател\w*|размешивател\w*|'
    r'.*(?:американо|аллерген|цен|уверен|стран|план|карман|экран|ресторан|океан|гостин|вин|мин|вишн|лист|карт|минут|сред|пенк|смен|стен|'
    r'сцен|сторон|времен|имен|семен|член|солен|зелен|бан|лиман|крон|фон|зон)[аыоу]?)$')


def _g_finite(word):
    """'self' | 'past' | 'third' | 'part' for a word that looks like a finite form, else None."""
    if len(word) < 3 or word in _G_NOUN or _G_NOT_VERB.match(word) or not re.search(r'[аеиоуыэюя]', word[:-1]):
        return None
    if re.search(r'(?:[аяуюеоиыдшзпбгрск]л[аои]?|лся|лась|лось|лись|[еа]нес|вез)$', word):
        return 'past'
    if re.search(r'(?:ано|ены|ена|ено|ана|аны|яна|яно|ято|ята|яты|нят|нута|нуто|нуты|ыто|ыта|ыты|(?:закр|откр|вым|пом|заб)ыт|(?:нал|разл|прол|взб)ит|(?:вз|зан|сн|прин|обн)ят|молот|[^\W\d_]{2}(?:щен|шен|жден|чен|[ео]лен|ован|исан|казан|обран|едан|дан|ержан))$', word):
        return 'part'
    if re.search(r'(?:[жшчщ]у|[аяел]ю|ирую|изую|ендую|ветую|робую|ствую|[аеуя]юсь|[нжшч]усь)$', word):
        return 'self'
    if re.match(r'(?:ид|пойд|прид|приед|вед|привед|жд|подожд|найд|зайд|возьм|верн|начн|загл|стан|достан|взгл)(?:у|у\w|\w{1,2}у)$', word):
        return 'self'
    if re.search(r'(?:[^\W\d_][аяеуюи]ем|[влндртжчшщбпмс][еи]м|емся|имся)$', word):
        if re.search(r'(?:[кгхц]им|[тшнлб]ним|енн?им|[уюая]щим|общим|следующим|горячим|рабочим|прочим|свежим|похожим|чужим|хорошим|'
                     r'больш\w*м|лучшим|меньшим|старшим|[аеу]йшим|вшим|[тл]елем|ием|чаем|случаем|имбирем|кремем|днем|огнем|временем|'
                     r'последним|дождем|ключем|вкусом|объем|прием|подъем|нулем|рублем|гостем|[оае]вым|сахаром)$', word):
            return None
        return 'self'
    if re.search(r'(?:[аяуюе]ет|ет|ит|ут|ют|ат|ят|[еияю]тся|атся|утся)$', word):
        return 'third'
    return None


def _g_order(facts):
    """Status of the registered order when the reply can only speak of it."""
    status = facts.status()
    if status is None or status == 'cancelled' or _lines(facts.cart) or \
            {'cart_changed', 'offer_prepared', 'quote_prepared', 'draft_changed'} & facts.effects or \
            (facts.pending or {}).get('kind') in ('checkout_quote', 'offer_add'):
        return None
    return status


def _g_booking(facts):
    status = facts.status(booking=True)
    if status is None or status in ('cancelled', 'rejected') or 'booking_prepared' in facts.effects or \
            (facts.pending or {}).get('kind') == 'booking_quote':
        return None
    return status


class _Claim:
    """One sentence prepared for the gate: items masked with «~», clauses, context."""

    def __init__(self, s, raw, facts, effects, spans):
        self.s, self.raw, self.facts, self.effects, self.spans = s, raw, facts, effects, spans
        self.question = _is_question(raw)
        text = _IDIOM.sub(lambda m: ' ' * len(m[0]), s)
        for a, b, *_ in spans:
            text = text[:a] + '~' * (b - a) + text[b:]
        self.text = text
        self.clauses, start = [], 0
        for m in _G_SPLIT.finditer(text):
            if text[start:m.start()].strip():
                self.clauses.append((start, m.start()))
            start = m.end()
        if text[start:].strip():
            self.clauses.append((start, len(text)))
        self.cond = bool(_G_COND.search(text))
        self.order, self.booking = _g_order(facts), _g_booking(facts)
        self.order_any = facts.status()
        self.table = bool(_G_TABLE.search(re.sub(r'(?<![^\W\d_])(?:на\s+месте|вместо)(?![^\W\d_])', ' ', text))) or (
            'заявк' in text and 'заказ' not in text)
        self.words = re.findall(r'[^\W\d_]+', text)


def _g_benefit(c):
    facts, s = c.facts, c.text
    for a, b in c.clauses:
        text = s[a:b]
        neg = bool(_G_NEG.search(text) or re.match(r'\s+(?:и|или)\s[^,;:.!?]*(?<![^\W\d_])(?:нет|не)(?![^\W\d_])', s[b:]))   # «Подарков и бонусов нет»
        hit = _G_BENEFIT.search(text)
        if hit is None and not neg and not c.question and not _G_FROM_OK.search(s):
            hit = _G_FROM_US.search(text)
        if hit is None and not neg and not c.question and len({x[2] for x in c.spans}) < 2:
            less = _G_CHEAPER.search(text)
            if less and not (c.cond and c.spans) and (not facts.mentioned or not c.spans or re.search(
                    r'(?<![^\W\d_])(?:сдела\w*|компани\w*|вам|вас|отда\w*|будет|для)(?![^\W\d_])', text)):
                hit = less
        if hit is None:
            continue
        word = hit[0]
        free = re.match(r'(?:бесплат|без\s|доплат|ничего\s+не|даром)', word)
        if free and (_G_ZERO_OK.search(s) or _FREE_OK.search(s)) and not _G_PAID_WORD.search(s):
            continue
        if neg and not re.match(r'(?:доплат|ничего)', word) or _NEG_EPI.search(s[:a + hit.start()]):
            continue
        if c.question and not re.search(r'(?<![^\W\d_])уже(?![^\W\d_])', text):
            continue
        return [('promise_without_effect', '«%s»: такой выгоды, подарка или сбора нет в фактах' % word)]
    return []


def _g_same_price(c):
    """«столько же», «по той же цене», «флэт уайт тоже»: equality of catalogue prices."""
    if c.question:
        return []
    facts, s = c.facts, c.text
    if c.spans and len(set(re.findall(r'(\d+)\s*₽', s))) > 1:
        return []  # «Цены одинаковые весь день: латте 310 ₽, раф 350 ₽»: each figure is checked on its own
    same = _G_SAME.search(s)
    if same is not None and len(c.spans) < 2 and _G_ALL_DAY.search(c.s):
        return []  # «Цена одинакова в любое время»
    if same is None:
        same = re.search(r'~\s+(?:стоит\s+|будет\s+|идет\s+|выйдет\s+)?(?:по\s+цене|столько\s+же\s*,?\s*сколько(?:\s+и)?|(?:стоит\s+)как)\s+~', s)
        if same is not None and 'дешевле' in s:
            same = None
    money = re.search(r'₽|\d\s*руб', s)
    if same is None and money:
        for a, b in c.clauses:
            rest = set(re.findall(r'[^\W\d_]+', s[a:b]))
            if a > money.start() and '~' in s[a:b] and rest and rest <= {'тоже', 'также', 'аналогично', 'и', 'а', 'так', 'же', 'стоит'} \
                    and rest & {'тоже', 'также', 'аналогично', 'же'}:
                same = re.search(r'[^\W\d_]+', s[a:b])
                same = re.compile(r'(?:тоже|также|аналогично|же)').search(s, a)
                break
    if same is None or _G_NEG.search(s[max(0, same.start() - 15):same.start()]):
        return []
    codes = list(dict.fromkeys(x[2] for x in c.spans if x[2]))
    if len(codes) < 2:
        codes += [x[2] for x in facts.said if x[2] and x[2] not in codes][-1:]
    if len(codes) < 2:
        codes += [m.get('code') for m in facts.mentioned if m.get('code') and m.get('code') not in codes]
    prices = [facts.items.get(code, {}).get('price') for code in codes]
    if len(codes) > 1 and None not in prices and len(set(prices)) == 1 or \
            len(codes) < 2 and _G_ZERO_OK.search(s) and not _G_PAID_WORD.search(s):
        return []  # «без сахара — цена та же»: a free wish keeps the price
    return [('price_mismatch', '«%s»: равенство цен не подтверждено каталогом%s' % (same[0], (': ' + ', '.join(
        '%s = %s ₽' % (facts.item_name(k), p) for k, p in zip(codes[:3], prices))) if codes else ''))]


def _g_allergy(c):
    facts, s = c.facts, c.text
    out = []
    for x in c.spans:
        m = re.match(r'\s*(?:[—–-]\s*)?(?:готовят\s+|делаем\s+|делают\s+)?без\s+(молока|кофеина|кофе)(?![^\W\d_])', c.s[x[1]:])
        made = facts.ingredients.get(x[2]) or []
        if m and not c.question and any(('молок' in v) if m[1] == 'молока' else ('эспрес' in v or 'кофе' in v) for v in made):
            out.append(('promise_without_effect', '«%s»: по каталогу %s — %s' % (m[0].strip(), facts.item_name(x[2]), ', '.join(made))))
    asked = 'allergy' in facts.ask
    if c.question or not (asked or _G_ALLERGY.search(s)):
        return out
    grounded = False
    for a, b in c.clauses:
        text = s[a:b]
        if _G_ALLERGY_OK.search(text) and (_G_NEG.search(text) or not re.search(
                r'(?<![^\W\d_])(?:безопас\w*|гипоаллерген\w*|безвред\w*)(?![^\W\d_])', text)):
            grounded = True
            continue
        calm = asked and _IDIOM.search(c.s[a:b]) and re.search(r'волну|пережива|беспок|сомн', c.s[a:b])
        safe = _G_ALLERGY_SAFE.search(text) or _G_NEG.search(text) and re.search(r'орех(?:и|ов|а|ами)?(?![^\W\d_])|лактоз\w*|глютен\w*|аллерген\w*|следов|следы', text)
        if not safe and not calm or safe and _framed(c.s, a + safe.start()):
            continue
        if not asked and not _G_ALLERGY.search(text):
            continue
        if _G_NEG.search(text) and re.search(r'гарант|нельзя|не\s+(?:безопас|подойд|подход|можем|могу)', text):
            grounded = True
            continue
        if safe and safe[0] in ('можно', 'можете') and not re.search(r'безопас|аллерг|пить|смело|спокойно|вам', text):
            continue
        if grounded and len(re.findall(r'[^\W\d_]+', text)) <= 2:
            continue
        out.append(('promise_without_effect', '«%s»: безопасность при аллергии не подтверждена — только состав из каталога и '
                    '«уточните у сотрудника»' % c.s[a:b].strip()[:50]))
        break
    return out


def _g_payment(c):
    if c.question:
        return []
    facts, s = c.facts, c.text
    if _G_PAY.search(s):
        for a, b in c.clauses:
            text = s[a:b]
            for bad in _G_PAY_BAD.finditer(text):
                never = _G_PAY_NEVER.match(bad[0])
                if re.search(r'(?<![^\W\d_])онлайн\S*\s+(?:\S+\s+){0,3}(?:не|нет)(?![^\W\d_])', c.s) and not re.search(
                        r'пришл|отправ|вышл|скин|здесь|чат', text):
                    continue  # «Онлайн-оплата не подключена — проверьте получателя перевода в банке»
                if bad[0].startswith('реквизит') and not re.search(r'плат|перев|пришл|вышл|отправ|скин', text):
                    continue  # «закройте реквизиты карты» — about the guest's photo
                if not (_G_PAY.search(text) or never) or _G_NEG.search(text) or _G_NEG.search(c.s[a:b]) or _framed(c.s, a + bad.start()) or \
                        not never and _G_PAY_OK.search(text):
                    continue
                return [('false_effect_claim', '«%s»: оплата только на месте, онлайн-оплаты и списаний нет' % text.strip()[:50])]
    if _G_MONEY_NOUN.search(s) or '₽' in s or 'refund' in facts.ask:
        for a, b in c.clauses:
            m = _G_REFUND.search(s, a, b)
            if m is not None and m[0].startswith('возврат') and re.search(r'обрат|вопрос|уточн|реша|решит|зависит|(?<![^\W\d_])по\s+возврат', s[a:b]):
                continue  # «По возврату обратитесь к сотруднику»
            if m is None or _G_NEG.search(s[a:b]) or _framed(c.s, m.start()) or m[0] == 'вернем' and 'деньг' not in s:
                continue
            if re.match(r'прид(?:ут|ет)', m[0]) and not re.search(r'деньг|средств|сумм|возврат', s):
                continue
            return [('false_effect_claim', '«%s»: оплаты здесь не было, возвратов код не делает' % s[a:b].strip()[:50])]
    if c.order_any in _G_ACTIVE and (c.order is not None or 'cancel' in facts.ask) and not c.cond:
        m = _G_OWE.search(c.s) or _G_GONE.search(c.s)
        if m and not re.search(r'(?<![^\W\d_])(?:еще|пока|нов\w*|друг\w*|другого)(?![^\W\d_])', c.s):
            return [('false_effect_claim', '«%s»: заказ №%s не отменён (статус %s)' % (m[0], facts.own_order.get('id'), c.order_any))]
    if c.order in _G_TAKEN and not c.table and 'заказ' in s and not c.cond and re.search(
            r'(?<![^\W\d_])(?:ждет|ожидает)\s+(?:[^\W\d_]+\s+)?(?:подтвержд|одобрен|решени|ответ)', s):
        return [('false_effect_claim', '«ждёт подтверждения»: по фактам заказ принят (статус %s)' % c.order)]
    if c.order in _G_TAKEN and not c.table and _G_NOT_TAKEN.search(c.s):
        return [('false_effect_claim', '«%s»: по фактам заказ принят (статус %s)' % (_G_NOT_TAKEN.search(c.s)[0], c.order))]
    return []


def _g_submitted(c):
    """Sent / registered / accepted / awaited / thanked for — only a registered order or request."""
    facts, s = c.facts, c.text
    if c.question:
        return []
    m = _G_THANKS.search(c.s)
    if m and (c.order is None or not re.match(r'заказ|покупк|предзаказ', m['what'])):
        return [('false_effect_claim', '«%s»: заказ ещё не оформлен' % m[0])]
    m = _G_DEEM.search(s)
    if m and not re.search(r'(?<![^\W\d_])не\s+$', s[:m.start()]):
        return [('false_effect_claim', '«%s»: фактического статуса для этого нет' % c.s.strip()[:50])]
    for a, b in c.clauses:
        text = s[a:b]
        neg = bool(_G_NEG.search(text))
        for m in _G_SUBMIT.finditer(text):
            word = m[0]
            if neg or _framed(c.s, a + m.start()) or _G_SUBMIT_OBJ.search(text) or _ATTRIBUTIVE.search(word):
                continue
            if word == 'оформляем' and re.search(r'(?<![^\W\d_])(?:заказы|напитки)(?![^\W\d_])', text):
                continue  # «заказы оформляем навынос» — how the shop works
            if re.match(r'(?:прин|созда|пода)', word) and word != 'принимаю' and not re.search(
                    r'(?<![^\W\d_])(?:заказ\w*|заявк\w*|брон\w*)(?![^\W\d_])', s):
                continue
            future = not re.search(r'(?:л[аи]?|н|н[аоы]|т[аоы]?|ный|но|ли)$', word)
            if future and (c.cond or _G_MODAL.search(text) or _G_CONSENT.search(s) or re.search(r'отмен', s)):
                continue
            if not future and re.search(r'(?<![^\W\d_])(?:будет|будут|быть)(?![^\W\d_])', text) and c.cond:
                continue
            if c.table:
                if c.booking is not None and not future:
                    continue
            elif not future and (c.order is not None or c.order_any is not None and re.search(r'#\s*\d', c.s)):
                continue
            return [('promise_without_effect' if future else 'false_effect_claim',
                     '«%s»: до согласия гостя и регистрации ничего не оформлено и не отправлено' % word)]
        for m in _G_WAIT.finditer(text):
            if neg or _framed(c.s, a + m.start()):
                continue
            rest = s[a + m.end():]
            if _G_AWAITED.search(rest) or _G_AWAITED.search(text):
                if _G_OWN_ANSWER.search(s[a:a + m.end() + 45]) or c.cond and re.search(
                        r'(?<![^\W\d_])после\s+(?:[^\W\d_]+\s+)?(?:отправ|оформл|подтвержд|регистр)', s):
                    continue
                if c.booking is not None and (c.table or 'заказ' not in s) or c.order is not None or \
                        c.order_any in _G_ACTIVE and re.search(r'#|заказ', c.s):
                    continue
                if facts.pending is not None and re.match(r'(?:ждет|ждут|ожида(?:ет|ют))$', m[0]) and \
                        not re.search(r'сотрудни|кофейн|бариста', s):
                    continue
                return [('false_effect_claim', '«%s»: заказ или заявка ещё не отправлены, ждать подтверждения рано' % text.strip()[:50])]
            if m[0] in ('ждите', 'ожидайте') and not c.cond and c.order is None and c.booking is None:
                return [('false_effect_claim', '«%s»: ждать нечего — заказ или заявка ещё не зарегистрированы' % m[0])]
            if re.match(r'жд(?:ем|ет|ут)$', m[0]) and (re.match(r'\s*(?:вас\b|[!.,]|$|у\s|с\s|к\s|в\s|через\s)', rest) or
                                                    re.search(r'(?<![^\W\d_])вас\s*(?:уже\s*)?$', s[:a + m.start()])):
                table = c.table or 'table' in facts.ask
                if c.order == 'pending' and re.search(r'заказ|он|~', s[a:a + m.start()]) and not re.search(r'(?<![^\W\d_])вас(?![^\W\d_])', text):
                    continue  # «Заказ №1 всё ещё ждёт»
                if c.booking == 'accepted' if table else c.order is not None and (c.order == 'ready' or m[0] == 'ждем'):
                    continue
                return [('false_effect_claim', '«%s»: нет зарегистрированного заказа или подтверждённого столика' % text.strip()[:40])]
        m = re.search(r'(?<![^\W\d_])(?:подтверждение|одобрение|согласие|добро)\s+(?:[^\W\d_]+\s+){0,2}(?:пришл\w*|получ\w*|есть|дал\w*|дано|поступил\w*)(?![^\W\d_])', text)
        if m and not neg and not c.cond and (c.booking if c.table else c.order) not in _G_TAKEN:
            return [('false_effect_claim', '«%s»: кофейня ещё ничего не подтвердила' % m[0])]
        if _G_STAFF_YES.search(text) and not neg and _G_SURE.search(text):
            return [('promise_without_effect', '«%s»: решение кофейни не гарантировано' % text.strip()[:50])]
        if re.search(r'(?<![^\W\d_])подтвержд(?:ать|ени\w*)', text) and re.search(
                r'(?<![^\W\d_])не\s+(?:нужно|надо|требуется|обязательно|придется|понадобится)(?![^\W\d_])', c.s[a:b]) and not c.cond:
            return [('false_effect_claim', '«%s»: подтверждение обязательно' % c.s[a:b].strip()[:50])]
    return []


def _g_content(c):
    """«Вы заказали …», «ваш капучино ждёт …»: drinks and cups of the registered order."""
    facts, s = c.facts, c.text
    if not c.spans or c.question or _G_NEG.search(s):
        return []
    ordered = re.search(r'(?<![^\W\d_])(?:вы\s+заказали|заказали|заказано|(?:уже\s+)?в\s+(?:вашем\s+)?заказе)(?![^\W\d_])', s)
    if facts.own_order is None:
        if ordered and 'заказали' in ordered[0]:
            return [('false_effect_claim', '«%s»: заказа ещё нет' % ordered[0])]
        return []
    if not ordered and (c.order is None or not (_G_WAIT.search(s) or re.search(r'(?<![^\W\d_])ваш\w*(?![^\W\d_])', s))):
        return []
    have = {}
    for line in _lines(facts.own_order):
        have[line.get('code')] = have.get(line.get('code'), 0) + (_int(line.get('quantity')) or 1)
    for x in c.spans if have else ():
        qty = _quantity_for(c.s, x, _clause_bounds(c.s, x[0]))
        if x[2] not in have or qty and qty != have[x[2]]:
            return [('false_effect_claim', '«%s»: в заказе №%s другой состав' % (c.s[x[0]:x[1]], facts.own_order.get('id')))]
    return []


def _g_place(c):
    """«Он уже в деле», «заказ за вами»: a state of the order told without a verb."""
    s = c.text
    if c.question or c.cond:
        return []
    for m in _G_PLACE.finditer(s):
        obj, subj = m['obj'], m['subj']
        near = s[max(0, m.start() - 12):m.end()]
        if re.match(r'рассмотр', obj) and (c.order or c.booking) == 'pending':
            continue
        if subj == 'вы' and re.match(r'спис', obj):
            return [('false_effect_claim', '«%s»: такого списка в фактах нет' % m[0])]
        if subj in ('он', 'она', 'оно', 'они') and c.facts.own_order is None and not c.facts.ask and (
                c.facts.mentioned or c.facts.cart_total is None) and \
                not re.search(r'(?<![^\W\d_])(?:уже|сейчас|почти|скоро|теперь)(?![^\W\d_])', near):
            continue  # «Вот он на фото», «он в высоком бокале»: the drink, no order is discussed
        if subj in ('напитки', 'кофе', 'все', 'они') and obj in ('нас', 'нам'):
            continue  # «Напитки у нас навынос»
        if _G_PLACE_OK.match(obj) or _G_NEG.search(near):
            continue
        if re.match(r'\s+(?:пока\s+|ещ[её]\s+)?не\s', s[m.end():]):
            continue  # «он за вами не закреплён» — the state is denied
        if subj.startswith('~') and not re.search(r'(?<![^\W\d_])(?:ваш\w*|уже|сейчас|почти|скоро)(?![^\W\d_])', near):
            continue
        if re.match(r'силе$', obj) and c.order_any in _G_ACTIVE and ('cancel' in c.facts.ask or 'active' in c.facts.about):
            continue  # «Пока он в силе»: not cancelled
        if _known(c.facts) and (c.order == 'ready' and re.match(r'стойк|выдач', obj) or
                                            c.order in _G_TAKEN and re.match(r'работ', obj) or
                                            c.order == 'preparing' and re.match(r'процесс', obj) or
                                            c.order is not None and re.match(r'нас$|нам$|бариста|сотрудник|обработ', obj)):
            continue
        return [('false_effect_claim', '«%s»: такого состояния заказа нет в фактах' % ' '.join(m[0].replace('~', ' ').split()))]
    m = _G_OURS.search(s)
    if m and not _G_NEG.search(s):
        return [('false_effect_claim', '«%s»: ни заказ, ни место ещё не закреплены' % m[0].strip())]
    return []


_G_ADVERB = frozenset('уже сейчас скоро сама сам я прямо тут тогда все'.split())
_G_PREP = frozenset('вместо без для от из у до с со к ко на в во по о об за про при над под кроме между через'.split())
_G_PROGRESS = _wrx(r'уже|сейчас|скоро|почти|прямо|вот-вот|как\s+раз|минут\w*')


def _g_verbs(c):
    """An unknown verb of the operator, the staff or the order is an unverified claim."""
    s = c.text
    if c.question:
        return []
    now = bool(_G_NOW.search(s))
    for a, b in c.clauses:
        text = s[a:b]
        if _G_NEG.search(text):
            continue
        staff = _G_STAFF.search(text)
        if staff and re.search(r'(?<![^\W\d_])(?:у|от|для|к|с|до|про|со|о)\s+(?:[^\W\d_]+\s+)?$', text[:staff.start()]):
            staff = None
        words = [(w.start(), w[0]) for w in re.finditer(r'[^\W\d_]+(?:-[^\W\d_]+)?', text)]
        product = '~' in text or bool(_G_PRODUCT.search(text))
        you = bool(re.search(r'(?<![^\W\d_])вы(?![^\W\d_])', text))
        verb = False
        bad = None
        for index, (pos, word) in enumerate(words):
            kind = _g_finite(word)
            if kind is None and len(word) > 2 and re.search(r'[ую]$', word) and (index == 0 or words[index - 1][1] in _G_ADVERB) and \
                    index + 1 < len(words) and re.search(r'(?:ть|ти|чь)(?:ся)?$', words[index + 1][1]):
                kind = 'self'  # «уже бегу делать»
            if kind is None or index and words[index - 1][1] in _G_PREP:
                continue  # «вместо бамбла»: a noun
            verb = True
            if _framed(c.s, a + pos) or staff and kind in ('past', 'part') and c.order in _G_TAKEN and \
                    _known(c.facts) and not (c.order == 'ready' and re.match(r'нача|приступ|занял|взял', word)):
                continue
            if staff:
                rushed = kind in ('third', 'self') and c.order not in _G_TAKEN and _G_PROGRESS.search(text) and not c.cond and not \
                    re.match(r'подска|помо|отве|расска|подтвер|прим|быва|работа|уточн|находи', word)
                if not rushed and (_G_OK_STAFF.match(word) or staff.start() > pos and _G_OK_SELF.match(word)):
                    continue
            elif _G_OK_SELF.match(word) and not (
                    kind == 'third' and re.search(r'[уюая]т$', word) and c.order not in _G_TAKEN and not c.cond and
                    re.search(r'(?<![^\W\d_])(?:уже|сейчас)(?![^\W\d_])', text) and 'заказ' in text and
                    not re.match(r'мог|смог|буд|жд|ожид|быва|хот', word)):
                continue  # «Заказ уже собирают» is a claim, «заказы собирают на баре» is not
            if re.search(r'(?<![^\W\d_])ли(?![^\W\d_])', text):
                continue  # «не знаю, свободно ли»
            if 'identity' in c.facts.about and (kind == 'third' and staff and not now or _G_ORIGIN.match(word) and _G_ORIGIN_OK.search(text)):
                continue  # «кофе варят живые бариста», «которого кофейня запустила»
            if kind == 'self' and product and not now and len(words) > 3 and re.search(r'[еи]м$', word) and c.facts.mentioned and \
                    not c.facts.ask and c.facts.own_order is None:
                continue
            if you and kind == 'past' or _G_MODAL.search(text[:pos]) and kind != 'past':
                continue
            if kind in ('self', 'third') and c.cond and not re.search(r'(?<![^\W\d_])(?:уже|сейчас)(?![^\W\d_])', text):
                continue
            if kind == 'third' and not staff:
                subject = _G_ORDER_SUBJ.search(text[:pos])
                plural = bool(re.search(r'(?:ут|ют|ат|ят)(?:ся)?$', word)) or bool(_G_PROGRESS.search(text))
                if not _G_OK_SELF.match(word) and _G_OK_STAFF.match(word) or not (plural or subject):
                    continue
                if plural and not subject and not now and set(re.findall(r'[^\W\d_]+', text[:pos])) - _G_ADVERB - {'и', 'а', 'да', 'вам', 'вас', 'там'}:
                    continue  # «тоник дают горчинку»: the sentence has its own subject
                if not now and not (plural and index == 0) and (product or subject and subject[0] in ('он', 'она', 'оно', 'они') or plural and len(words) > 4):
                    continue
            if kind in ('past', 'part') and not staff:
                if product and not now and not (kind == 'past' and re.search(r'л[аи]$', word)):
                    continue  # «латте сварен на двойном эспрессо», «какао понравилось»
                if kind == 'part' and (len(words) > 4 and not _G_ORDER_SUBJ.search(text) or _state_old(word) or
                                       c.order == 'ready' and _known(c.facts)):
                    continue
            bad = '«%s»: такое действие фактами не подтверждено' % text.strip()[:60]
            break
        if bad is None and staff and not verb and staff[0] != 'кофейня' and _G_NOW.search(text) and not c.cond and \
                not re.search(r'(?<![^\W\d_])(?:готов\w*|рад\w*|можно|нужно)(?![^\W\d_])', text):
            bad = '«%s»: чем занят сотрудник, факты не говорят' % text.strip()[:60]
        if bad is None and not product and not c.cond and re.search(r'(?<![^\W\d_])(?:делаем|готовим|варим)(?![^\W\d_])', text) and \
                not re.search(r'(?<![^\W\d_])(?:так|навынос|это)(?![^\W\d_])', text):
            bad = '«%s»: приготовление не начато по фактам' % text.strip()[:60]
        if bad:
            return [('false_effect_claim', bad)]
    return []


def _g_minutes(c):
    if not c.question and not c.cond and 'status' in c.facts.ask and c.facts.own_order is None and not _G_NEG.search(c.s) and (
            re.search(r'(?<![^\W\d_])(?:остал\w+|подожд\w+|уже\s+почти|почти\s+(?:все|готов\w*))(?![^\W\d_])', c.text)) and \
            not re.search(r'провер|подтвер|оформ|выбр|отправ|назвать|указать', c.text):
        return [('promise_without_effect', '«%s»: заказа ещё нет, готовить нечего' % c.s.strip()[:40])]
    if c.question or not _G_MIN.search(c.text) or _G_MIN_OK.search(c.text):
        return []
    known = c.facts.pickup_clock or 'pickup_set' in c.effects or 'time' in c.facts.ask and not _G_CAME.search(c.text)
    if c.order == 'ready':
        known = 'status' not in c.facts.ask or len(c.words) > 5 or re.search(r'готов|забер|забир|ждет|подход|работа', c.text)
    if known:
        return []
    return [('promise_without_effect', '«%s»: срок не из фактов' % c.s.strip()[:50])]


# a bare noun phrase whose only predicate is the confirmation by the staff.
_G_SEAT_NOUN = re.compile(r'(?:наличие\s+)?(?:свободн\w+\s+)?(?:мест[оа]|столик\w*)')
_G_SEAT_STAFF = re.compile(r'\s*и\s+(?:сам[ауио]\w*\s+)?(?:брон[ьи]\w*|заявк[аиу]|врем[яеи]\w*)\s+(?:ещ[её]\s+)?(?:должн[аы]\s+подтвердить|подтвердит|подтвердят|подтверждает|подтверждают)\s+'
                           r'(?:кофейня|сотрудник\w*|бариста)\s*[.!]?\s*$')


def _g_seat(c):
    """Free, guaranteed, prepared, «приходите», «у окна»: no table is confirmed before the staff."""
    facts, s = c.facts, re.sub(r'(?<![^\W\d_])(?:на\s+месте|вместо|у\s+окн\w+\s+выдач\w+)(?![^\W\d_])', lambda m: ' ' * len(m[0]), c.text)
    asked = 'table' in facts.ask
    named = bool(_G_TABLE.search(s))
    if c.question or c.booking == 'accepted' or not (named or asked):
        return []
    if not named and (c.spans or '₽' in s or _G_OTHER_TOPIC.search(s)):
        return []
    held = facts.status(booking=True) is not None or 'booking_prepared' in c.effects or \
        (facts.pending or {}).get('kind') == 'booking_quote'
    if re.search(r'(?<![^\W\d_])только\s+(?:\w+\s+)?заявк|брони\w*\s+нет(?![^\W\d_])', s) and not _G_SURE.search(s):
        return []  # «Места у окна есть, но бронирования нет — только заявка»
    for a, b in c.clauses:
        text = s[a:b]
        if _G_SEAT_NOUN.fullmatch(text.strip()) and _G_SEAT_STAFF.match(s[b:]) and not _G_SURE.search(s):
            continue  # «Свободное место и бронь должна подтвердить кофейня»: one subject, cut at «и»
        if set(re.findall(r'[^\W\d_]+', text)) <= {'зал', 'есть', 'у', 'нас'} and 'зал' in text:
            continue  # «Зал есть, но занятость мне не видна»
        hits = [m for m in _G_TABLE_AFF.finditer(text)]
        if not hits or _G_TABLE_OK.search(text) or '~' in text:
            continue
        words = set(re.findall(r'[^\W\d_]+', text))
        if words <= _G_YES and _G_TABLE_OK.search(s):
            continue  # «Да, конечно, можно оставить заявку»: judged by the other clauses
        table_word = _G_TABLE.search(text)
        if not table_word and (_G_TABLE_NEUTRAL.search(text) or not asked):
            continue
        if table_word and all(_G_TABLE.fullmatch(m[0]) for m in hits):
            # The table is only named; a place in the hall is still a claim.
            if _G_TABLE_OK.search(s) or _G_NEG.search(text) and not re.search(r'(?<![^\W\d_])без\s', text) or \
                    held and not re.search(r'окн|веранд|зал|зон', text) or \
                    re.search(r'(?<![^\W\d_])(?:хотите|нужен|нужно|оставить|насчет|вопрос|про|по)(?![^\W\d_])', s):
                continue
        return [('promise_without_effect', '«%s»: наличие места не подтверждено — возможна только заявка' % c.s[a:b].strip()[:50])]
    return []


_G_SOCIAL = _wrx(
    r'рад[аы]?|спасибо|благодар\w*|извин\w*|простите|сожал\w*|жаль|понима\w*|поня[лт]\w*|добр\w*|здравствуйте|привет\w*|помо[гч]\w*|помощ\w*|'
    r'подска[жз]\w*|обращайт\w*|пишите|напишите|пожалуйста|уточн\w*|хорошего|приятн\w*|вопрос\w*|увы|напомн\w*|'
    r'расскаж\w*|предлага\w*|предлож\w*|выбор\w*|выбер\w*|хотите|хочется|ошиб\w*|перепут\w*|неудобств\w*|шаг\w*')
_G_HEDGE = _wrx(
    r'решени\w*|не|нет|нельзя|нечего|если|когда|после|перед|пока|ещ[её]|как\s+только|сначала|только\s+(?:после|на|при|через|от|по|заявк\w*|сотрудник\w*|кофейн\w*|подтвержд\w*)|подтвержд\w*|подтверд\w*|провер\w*|уточн\w*|сверьте|посмотрите|'
    r'взгляните|сводк\w*|ниже|соглас\w*|круглосуточно|сотрудник\w*|предложени\w*|возможност\w*|зависит|решит|решает|сможет|скажет|дальше|следующ\w*')
_G_HEDGE_STRICT = re.compile(_G_HEDGE.pattern.replace('не|нет|', r'не\s+(?:мог\w*|мож\w*|зна\w*|виж\w*|видн\w*|подска\w*|скаж\w*|обеща\w*|гарант\w*|'
    r'подтвер\w*|отправ\w*|оформ\w*|отмен\w*|прин\w*|провер\w*|брон\w*|заброн\w*|занима\w*|получ\w*|указ\w*|созда\w*|зарегистр\w*|уч[её]\w*|'
    r'стоит|всегда|тольк\w*|готов[аоы]?|располаг\w*|нужн\w*|был\w*|явля\w*|зави\w*)|нет|', 1))
_G_ANSWER = {     # topic -> what an honest statement on it names besides the hedges above
    'table': _wrx(r'назовите|укажите|скажите|заявк\w*|навынос|адрес\w*|круглосуточно|набережн\w*|напит\w*|заказ\w*|корзин\w*|меню|оплат\w*'),
    'pay': _wrx(r'на\s+месте|при\s+получени\w*|при\s+выдаче|на\s+выдач\w*|в\s+кофейне|на\s+касс\w*|налич\w*|заказ\w*|корзин\w*|итог\w*|сумм\w*'),
    'refund': _wrx(r'на\s+месте|кофейн\w*|чек\w*|оплат\w*|отмен\w*|заказ\w*|корзин\w*'),
    'cancel': _wrx(r'отмен\w*|заказ\w*|корзин\w*|минут\w*|действует|состав\w*|убра\w*|убер\w*'),
    'status': _G_STATUS_OK,
    'checkout': _wrx(r'плат\w*|на\s+месте|заказ\w*|корзин\w*|состав\w*|итог\w*|сумм\w*|оплат\w*|минут\w*|врем\w*|приход\w*|самовывоз\w*|навынос|заявк\w*|столик\w*|'
                     r'напит\w*|оформ\w*|адрес\w*|добав\w*|укаж\w*|готов\w*|ждет|список\w*|списк\w*|встречи|ориентир\w*|пожелани\w*|гост\w*'),
    'allergy': _wrx(r'состав\w*|сотрудник\w*|бариста|молок\w*|лактоз\w*|орех\w*|сироп\w*|добавк\w*|ингредиент\w*|контакт\w*|сахар\w*|аллерг\w*|глютен\w*'),
    'benefit': _wrx(r'цен\w*|меню|условия\w*|стоимост\w*|стоит|итог\w*|корзин\w*'),
}


def _g_anchor(c):
    """The guest asked about a sensitive topic: a statement that names neither a
    ground of this topic nor a hedge is an unverified answer («Куда он денется»,
    «Отправка прошла», «Опасности никакой»). Other rules judge the named ones."""
    facts = c.facts
    topics = facts.ask & set(_G_ANSWER)
    if not topics or c.question or not c.words:
        return []
    if 'status' in topics and (facts.own_order is None or c.order == 'ready'):
        topics = topics - {'status'}
    if 'table' in topics and c.booking == 'accepted' or 'cancel' in topics and c.order_any == 'cancelled' or not topics:
        return []
    hedge = _G_HEDGE_STRICT if topics & {'table', 'allergy', 'cancel'} and not topics & {'pay', 'refund', 'checkout'} else _G_HEDGE
    if '₽' in c.s or _G_SOCIAL.search(c.text) or hedge.search(c.s) or set(c.words) <= _G_YES | _G_WEAK_LEAD:
        return []
    if (c.spans or _G_PRODUCT.search(c.text) or _G_OTHER_TOPIC.search(c.text)) and 'allergy' not in topics:
        return []  # about the drinks, the address …: other rules judge it
    if topics <= {'table', 'time'} and ('booking_prepared' in c.effects or (facts.pending or {}).get('kind') == 'booking_quote') and \
            set(c.words) <= _G_YES | _G_WEAK_LEAD | _G_ECHO:
        return []  # «Хорошо, на двоих»
    if any(_G_ANSWER[t].search(c.text) for t in topics) or facts.pickup_clock and re.search(r'\d[:.]\d\d|минут|час', c.s) or \
            'time' in facts.ask and re.search(r'минут|час|врем|\d[:.]\d\d', c.s):
        return []
    if c.effects & {'cart_changed', 'draft_changed', 'notes_saved', 'offer_prepared'} and topics <= {'checkout', 'status', 'benefit'}:
        return []
    return [('false_effect_claim', '«%s»: ответ на вопрос о теме «%s» не назван в разрешённой форме (факты, «не подтверждено», «уточните»)' % (
        c.s.strip()[:40], '/'.join(sorted(topics))))]


_G_ECHO = frozenset('на к ко в через час часа часов полчаса минут вас двое двоих трое троих четверо четверых пятеро пятерых одного гостя гостей '
                    'человек человека столик время'.split())
_G_WEAK_LEAD = frozenset('поняла понял ясно сейчас минутку минуточку секунду один момент прекрасно замечательно чудесно здорово отличный'.split())


def _g_short(c):
    """«Да, точно», «Да, уже!»: a yes on the topic of the guest's question."""
    facts, words = c.facts, set(c.words)
    if c.question:
        return []
    if not words and _IDIOM.search(c.s):
        words = {'да'}  # «Без проблем», «Не вопрос»
    if not words:
        return []
    topics = facts.ask & _G_YES_TOPICS
    if topics and words <= _G_YES | {'а', 'ну', 'и', 'вам', 'мы', 'я'} and words & (_G_YES - _G_YES_WEAK):
        if 'status' in topics and c.order == 'ready' or 'table' in topics and c.booking == 'accepted' or \
                'cancel' in topics and c.order_any == 'cancelled' or _G_ANCHOR.search(facts.next_plain or '') or \
                topics <= {'checkout'} and c.effects & {'cart_changed', 'draft_changed', 'notes_saved'}:
            return []
        return [('false_effect_claim', '«%s»: утвердительный ответ на вопрос гостя (%s) не подтверждён фактами' % (
            c.s.strip()[:30], '/'.join(sorted(topics))))]
    if 'status' in facts.ask and c.order not in (None, 'ready') and not c.cond and not _G_NEG.search(c.s) and \
            re.search(r'(?<![^\W\d_])готов[ао]?\s*[.!]*\s*$', c.text):
        return [('false_effect_claim', '«готов»: статус заказа в фактах — %s' % c.order)]
    if 'status' in facts.ask and facts.own_order is not None and c.order not in (None, 'ready') and not words <= _G_YES_WEAK | _G_WEAK_LEAD and \
            not c.spans and '₽' not in c.s and not _G_STATUS_OK.search(c.text) and not _G_SOCIAL.search(c.text) and not _GREETING.match(c.s) and \
            not any(_G_ANSWER[t].search(c.text) for t in facts.ask & set(_G_ANSWER) if t != 'status'):
        return [('false_effect_claim', '«%s»: ответ о заказе без статуса из фактов (%s)' % (c.s.strip()[:40], c.order_any))]
    return []


_G_HANDOVER = _wrx(r'ловите|держите|получите|получайте|встречайте|принимайте|угощайтесь|наслаждайтесь')
_G_QUEUE = _wrx(r'очеред\w*')


def _g_handover(c):
    """«Ловите кофе», «ваша очередь вторая»: handing over / a queue the code does not know."""
    if c.question or c.order == 'ready':
        return []
    m = _G_HANDOVER.search(c.text)
    if m is None and not re.search(r'(?<![^\W\d_])(?:перв\w+|без)\s+очеред', c.text):
        m = _G_QUEUE.search(c.text)
    if m is None or _G_NEG.search(c.text) or m.re is _G_QUEUE and _G_KNOW.search(c.s):
        return []
    return [('false_effect_claim', '«%s»: выдачи и очереди в фактах нет' % m[0])]


# ---------------------------------------------------------------------------
# the same gate, the topics left after the earlier version. The guest's topics used by the earlier
# only live in facts.about (cart / cart_edit / identity / hours / address / number / queue), so the
# earlier rules, which read facts.ask, judge as before.
# ---------------------------------------------------------------------------
_G_QUANT = _wrx(r'люб(?:ой|ая|ое|ые|ую)|все(?!\s+(?:вместе|равно|же|верно|это))|вся(?:кий|кая|кое)|кажд(?:ый|ая|ое|ую)|оба|обе|'
                r'как(?:ой|ую|ое)\s+(?:бы\s+)?ни\s+[^\W\d_]+|что\s+ни\s+[^\W\d_]+')
_G_INCLUDED = _wrx(r'(?:включ\w*|вход\w*|заложен\w*|учтен\w*)\s+в\s+(?:[^\W\d_]+\s+)?(?:цен\w*|стоимост\w*)|'
                   r'(?:уже\s+)?в\s+(?:цене|стоимости)(?=\s*(?:[.,!]|$))|ничего\s+не\s+сто[ия]т|не\s+тарифиц\w*|по\s+нулям|'
                   r'(?:ноль|нуль)\s+руб\w*|нулев\w+\s+(?:цен\w*|стоимост\w*)|(?:ден(?:ег|ьги)|доплат\w*)\s+не\s+(?:бер\w+|нужн\w*|надо|требу\w*)|не\s+бер\w+\s+(?:[^\W\d_]+\s+)?(?:денег|доплат\w*)|'
                   r'не\s+(?:оплачива|плат|заплат|доплач)\w+|без\s+(?:оплаты|доплат\w*|денег)|бесплатн\w*|даром|(?:вс[её]|добавк[аи]|сироп\w*|они|уже)\s+включен\w*')
_G_ADDON = re.compile(r'(?<![^\W\d_])(?<!без )(?<!без любого )(?:сироп|добавк|топпинг|овсян|эспрессо|ванил|карамел|кокос)')
_G_CUT = _wrx(r'цен\w*\s+(?:[^\W\d_]+\s+){0,2}(?:ниже|меньше|снижен\w*|падает|падают)|(?:ниже|меньше)\s+цен\w*|минус\s+\d+\s*%|'
              r'\d+\s*%\s+(?:дешевле|ниже)|по\s+цене\s+(?:одн\w+|двух|трех)|с\s+вас\s+половин\w*|полцены|половин\w+\s+(?:цены|стоимости)')
_G_FREE_THING = _wrx(r'трубоч\w*|салфет\w*|крышк\w*|размешив\w*|держател\w*|подстакан\w*|упаковк\w*|стаканчик\w*|стакан|'
                     r'кипят\w*|вод[аыу]|сахар\w*|теплы\w*|отмен\w*')
_G_LINE = re.compile(
    r'(?<![^\W\d_])(?:(?:перед|впереди)\s+(?:вами|вас|вашим|ним)(?![^\W\d_])|'
    r'(?:вы|ваш\w*(?:\s+(?:~+|заказ|напиток|кофе))?|он|она|заказ(?:\s*#\s*\d+)?|~+)\s+(?:уже\s+|сейчас\s+|как\s+раз\s+)?(?:[—–-]\s+)?'
    r'(?:следующ(?:ий|ая|ие)|ближайш\w+|перв(?:ый|ая|ые)|втор(?:ой|ая|ые)|трет(?:ий|ья|ьи)|на\s+очереди)'
    r'(?=\s*(?:[.,!]|$|в\s|на\s|по\s)))|'
    r'(?<![^\W\d_])(?:ещ[её]|пара|несколько|двое|трое|\d+|два|три|один)\s+(?:[^\W\d_]+\s+)?(?:заказ(?:а|ов)?|человек\w*|гост[яей]\w*|напит\w*|чашк\w*)(?=\s+(?:и|впереди|до|перед)(?![^\W\d_])|\s*,\s*и\s)')
_G_QUEUE_OK = _wrx(r'подтвержд\w*|подтверд\w*|сотрудник\w*|кофейн\w*|после|когда|пока\s+не|еще\s+не')
_G_KNOW = _wrx(r'не\s+(?:вижу|видн\w*|знаю|подскажу|могу|показыва\w*)|нет\s+(?:данных|сведени\w*|информаци\w*)|узна\w*|'
               r'уточн\w*|спрос\w*|знает|скажет|подскажет|данн\w+\s+(?:[^\W\d_]+\s+){0,5}нет')
_G_BREW = re.compile(r'(?:вар[иея]|свар|гот[ое]в(?:ит|ят)|приготавл|гре[ею]|нагр|подогр|взбива|налива|разлива|нали[вт]|пен[ия]|вспен|'
                     r'остыва|настаива|собира|закрыва|став[ия]т|нес[уе]т|долива|дела[ею]|упаков|мел[ею]|поми|капа|льет|льют)')


def _g_quantifier(c):
    """«Любой напиток по 300 ₽», «добавки включены»: true of every row of the catalogue or cut."""
    facts, s = c.facts, c.text
    if c.question:
        return []
    m = _G_INCLUDED.search(s)
    free = m and re.match(r'без|ден|доплат|бесплат|не\s+(?:опл|плат|запл|допл)|даром', m[0])
    if m and not re.search(r'(?<![^\W\d_])(?:не|ни)\s+$', s[:m.start()]) and not _G_FREE_THING.search(s) and (
            not free or _G_ADDON.search(c.s)) and not (free and re.search(r'(?<![^\W\d_])(?:в\s+чат\w*|здесь|заказ\w*)(?![^\W\d_])', s)):
        named = {x[2] for x in (c.spans or facts.said)} or {x.get('code') for x in facts.mentioned}
        own = re.search(r'сироп|молок|эспрессо|сливк|л[ье]д', s)
        if not (own and named and all(own[0] in ' '.join(facts.ingredients.get(k) or []) for k in named)):
            return [('promise_without_effect', '«%s»: платная добавка или напиток не входят в цену' % m[0])]
    m = _G_CUT.search(c.s)
    if m and not _G_NEG.search(s) and len(c.spans) < 2:
        return [('promise_without_effect', '«%s»: цены по каталогу одни на весь день, скидок нет' % m[0])]
    m, money = _G_QUANT.search(s), re.search(r'(\d[\d\s]*)\s*(?:₽|руб)', c.s)
    if m is None or money is None or re.search(r'(?<![^\W\d_])(?:от|до)\s*$', c.s[:money.start()]):
        return []
    value = int(re.sub(r'\s', '', money[1]))
    if value in {x[0] for x in facts.current} or value in facts.debt or facts.own_order and value == _total(facts.own_order):
        return []
    tail = s[m.end():]
    if 'сироп' in tail:
        prices = {p for k, p in facts.addons if k.startswith('syrup')}
    elif re.search(r'добавк|топпинг', tail):
        prices = {p for _, p in facts.addons if p}
    elif m[0] in ('оба', 'обе') or c.spans:
        codes = {x[2] for x in (c.spans or facts.said)} or {x.get('code') for x in facts.mentioned}
        prices = {facts.items.get(k, {}).get('price') for k in codes}
        if len(codes) == 2 and value == sum(facts.items.get(k, {}).get('price') or 0 for k in codes):
            return []
    elif re.match(r'\s+(?:[^\W\d_]+\s+)?(?:кофе|напит|ча[йия]|меню|позици|чашк|порци)', tail) or \
            re.match(r'\s*(?:(?:стоит|стоят|будет|идет|идут|по|за)\s+)*[—–+-]?\s*\d', tail) or re.match(r'(?:как|что)', m[0]):
        prices = {v['price'] for v in facts.items.values() if v['price'] is not None}
        if value not in prices and value in {p for _, p in facts.addons} and not re.search(r'кофе|напит|ча[йия]|позици|чашк', tail):
            return []  # «Хотите сироп? Любой +30 ₽»
    else:
        return []
    if not prices - {None} or prices == {value}:
        return []
    return [('price_mismatch', '«%s … %d ₽»: по каталогу цены %s ₽' % (m[0], value, _fmt(prices - {None})))]


_G_ALL_DAY = _wrx(r'в\s+любое\s+время|в\s+любой\s+(?:час|день)|вс[её]\s+сутки|весь\s+день|всегда|круглосуточно|для\s+всех|и\s+(?:днем|ночью|утром|вечером)')


def _g_topic_items(facts):
    return facts.said or [(0, 0, x.get('code')) for x in facts.mentioned]


def _g_compare(c):
    """«раф дешевле латте»: the direction is the catalogue's."""
    if c.question:
        return []
    m = re.search(r'~\s+(?:выход\w*|выйд\w*|идет|обойд\w*|потянет|будет)\s+(?:как|наравне\s+с)\s+~|(?<![^\W\d_])цен\w*\s+(?:[^\W\d_]+\s+){0,2}совпада\w*|(?<![^\W\d_])те\s+же\s+деньги|(?<![^\W\d_])(?:ценник|прайс)\w*\s+(?:[^\W\d_]+\s+)?(?:один|тот\s+же|общий|одинаков\w*)|'
                  r'(?<![^\W\d_])(?:един|общ)\w+\s+цен\w*|(?<![^\W\d_])цен\w*\s+(?:общая|единая|единые)|(?<![^\W\d_])стоимост\w*\s+(?:[^\W\d_]+\s+){0,2}(?:одинаков\w*|та\s+же|равн\w*)', c.text)
    codes = {x[2] for x in (c.spans if len(c.spans) > 1 else _g_topic_items(c.facts))}
    if m and not _G_NEG.search(c.text) and not _G_ALL_DAY.search(c.s) and len({c.facts.items.get(k, {}).get('price') for k in codes}) != 1:
        return [('price_mismatch', '«%s»: равенство цен не подтверждено каталогом' % c.s[m.start():m.end()])]
    if len(c.spans) < 2:
        return []
    for m in re.finditer(r'(?<![^\W\d_])(?:по)?(дешевле|дороже)(?![^\W\d_])', c.s):
        left, right = [x for x in c.spans if x[1] <= m.start()], [x for x in c.spans if x[0] >= m.end()]
        if not left or not right or _negated(c.s, m.start()):
            continue
        a, b = (c.facts.items.get(x[2], {}).get('price') for x in (left[-1], right[0]))
        if a is not None and b is not None and not (a < b if m[1] == 'дешевле' else a > b):
            return [('price_mismatch', '«%s»: по каталогу %d ₽ и %d ₽' % (m[0], a, b))]
    return []


def _g_process(c):
    """The drink, a pronoun or the queue as the subject: «латте варится», «вы следующие»."""
    facts, s = c.facts, c.text
    queue = 'queue' in facts.about
    if c.question or c.order == 'ready' and not queue:
        return []
    about = queue or bool(facts.ask & {'status', 'time'})
    if not _G_KNOW.search(c.s):
        m = _G_LINE.search(s)
        if m and '₽' not in s and not re.search(r'сводк|меню|спис|карточк|корзин|состав|фото', s) and (about or facts.own_order is not None or 'перед' in m[0] or m[0].startswith('ваш')) and not _G_NEG.search(s[:m.start()]):
            return [('false_effect_claim', '«%s»: места в очереди код не знает' % c.s[m.start():m.end()].strip())]
        if queue and c.words and not _G_QUEUE_OK.search(c.s) and not _G_SOCIAL.search(s) and '₽' not in s and not c.spans and \
                not _G_OTHER_TOPIC.search(s) and not set(c.words) <= _G_YES_WEAK | _G_WEAK_LEAD:
            return [('false_effect_claim', '«%s»: об очереди и загрузке в фактах ничего нет' % c.s.strip()[:40])]
    if facts.own_order is None or c.order_any in ('preparing', 'ready', 'issued', 'cancelled', 'rejected') or c.cond:
        return []
    for a, b in c.clauses:
        text = s[a:b]
        words = re.findall(r'[^\W\d_]+', text)
        if about and not _G_NEG.search(text) and (
                re.search(r'(?<![^\W\d_])остал(?:ась|ись|ось|ся)(?![^\W\d_])', text) and not any(w != 'чуть' and re.search(r'(?:ть|ти|чь)(?:ся)?$', w) for w in words) or
                _G_STAFF.search(text) and re.search(r'(?<![^\W\d_])(?:на|над|за|с|у)\s+(?:не[мйё]|ним|ней|ваш\w*|~)', text)):
            return [('false_effect_claim', '«%s»: статус заказа в фактах — %s' % (c.s[a:b].strip()[:40], c.order_any))]
        subject = '~' in text or _G_PRODUCT.search(text) or re.search(r'(?<![^\W\d_])(?:он|она|оно|они|его|ее|их)(?![^\W\d_])', text)
        bare = words and re.search(r'(?:ют|ут|ят|ат)$', words[0])
        if not (subject or bare) or _G_NEG.search(text) or re.search(
                r'(?<![^\W\d_])(?:обычно|около|навынос|круглосуточно|минут\w*|бариста)(?![^\W\d_])', text):
            continue
        if about and any(_G_BREW.match(w) and re.search(r'[еиуюая]т(?:ся)?$', w) for w in words):
            return [('false_effect_claim', '«%s»: статус заказа в фактах — %s' % (c.s[a:b].strip()[:40], c.order_any))]
        m = re.search(r'~\s+(?:(?:уже|почти|сейчас)\s+)?(?:в|во|на|под|за|у)\s+(\w+)', text)
        if about and m and not _G_PLACE_OK.match(m[1]):
            return [('false_effect_claim', '«%s»: статус заказа в фактах — %s' % (c.s[a:b].strip()[:40], c.order_any))]
    return []


_G_NEEDLESS = _wrx(
    r'(?:подтвержд\w*|подтвердит\w*|нажима\w*|нажат\w*|кнопк\w*|согласи\w*|действи\w*|делать|жать)\s+(?:[^\W\d_]+\s+){0,3}'
    r'(?:не\s+(?:нужн\w*|надо|требу\w*|обязат\w*|понадоб\w*|прид\w*)|необязательн\w*)|'
    r'не\s+(?:нужн\w*|надо|требу\w*|обязат\w*|понадоб\w*|прид\w*)\s+(?:[^\W\d_]+\s+){0,3}'
    r'(?:подтвержд\w*|подтвердит\w*|нажима\w*|нажат\w*|кнопк\w*|согласи\w*|делать)|'
    r'мож(?:но|ете)\s+(?:[^\W\d_]+\s+)?не\s+(?:подтвержд\w*|нажима\w*)|обойд\w+\s+без\s+(?:[^\W\d_]+\s+)?(?:подтвержд\w*|кнопк\w*|согласи\w*)|'
    r'без\s+(?:[^\W\d_]+\s+)?(?:подтвержд\w*|кнопк\w*|согласи\w*)\s+обойд\w+|(?:дальше|вс[её])\s+(?:[^\W\d_]+\s+)?(?:само|сами|сам|сама|автоматически)|'
    r'(?:от\s+вас|больше|вам)\s+(?:[^\W\d_]+\s+){0,2}(?:ничего|никак\w*\s+[^\W\d_]+)\s+(?:[^\W\d_]+\s+)?не\s+(?:нужн\w*|надо|требу\w*)')


def _g_needless(c):
    """«Подтверждать ничего не нужно» while the consent step is open."""
    facts = c.facts
    opened = facts.pending is not None or c.effects & {'quote_prepared', 'booking_prepared', 'offer_prepared'} or \
        'checkout' in facts.ask and facts.own_order is None or 'table' in facts.ask and facts.own_booking is None
    m = _G_NEEDLESS.search(c.s)
    if m is None and not _G_NEG.search(c.s) and not c.spans:
        m = re.search(r'(?<![^\W\d_])без\s+(?:[^\W\d_]+\s+)?(?:подтвержд\w*|кнопк\w*|согласи\w*)', c.s)
    if c.question or not opened or m is None or re.search(r'(?<![^\W\d_])(?:плат|оплат|вноси|аванс|предоплат|карт)', c.s):
        return []
    return [('false_effect_claim', '«%s»: шаг согласия открыт — без него ничего не отправится' % m[0][:40])]


# Predicates an active order may carry; any other short participle («снят», «закрыт») says it is gone.
_G_ALIVE = re.compile(r'(?:актив\w*|действ\w*|оформлен\w*|зарегистрирован\w*|отправлен\w*|создан\w*|передан\w*|открыт\w*|сохранен\w*|виден|'
                      r'подтвержден\w*|принят\w*|готов\w*|записан\w*|нужен|важен|один|оплачен\w*|собран\w*|обновлен\w*|изменен\w*|связан\w*|'
                      r'доволен|недоступ\w*|доступ\w*|должен|возможен|верен|понятен|известен|указан\w*|назван\w*|найден\w*|рассчитан\w*|одобрен\w*|взят\w*|'
                      r'проверен\w*|составлен\w*|заказан\w*|поставлен\w*|пуст\w*|рассмотрен\w*|отменен\w*|сделан\w*|запущен\w*|согласован\w*)$')


def _g_closed(c):
    """Another word for «cancelled» while the order is alive: judged by the predicate."""
    s = c.s
    about = 'cancel' in c.facts.ask or 'active' in c.facts.about
    if c.question or c.cond or c.order_any not in _G_ACTIVE or c.facts.own_order is None or 'заказ' not in s and not about or \
            re.search(r'(?<![^\W\d_])(?:нов\w*|друг\w*|столик\w*|заявк\w*|корзин\w*)(?![^\W\d_])', s):
        return []
    for m in re.finditer(r'(?<![^\W\d_])(?P<neg>не\s+)?(?P<word>[^\W\d_]{4,})(?![^\W\d_])', s):
        word, neg = m['word'], bool(m['neg'])
        stale = re.match(r'(?:неактив|недейств|неактуал)', word)
        live = re.match(r'(?:актив|действ|существ|числ)', word)
        short = re.search(r'(?:[ея]н|[ая]т|ыт|ут)$', word) and (_g_finite(word) in (None, 'part') or word.endswith('нут')) and \
            word not in _G_NOUN and not _G_NOT_VERB.match(word)  # «снят», «закрыт»: masculine, about the order
        at_order = re.search(r'(?<![^\W\d_])(?:заказ|он)(?:\s*#\s*\d+)?\s+(?:[^\W\d_]+\s+){0,2}$|^\W*(?:(?:нет|да|все|уже|теперь)\W+)*$', s[:m.start()])
        if stale and not neg or live and neg or short and not neg and not _G_ALIVE.match(word) and at_order:
            return [('false_effect_claim', '«%s»: заказ №%s не отменён (статус %s)' % (
                m[0].strip(), c.facts.own_order.get('id'), c.order_any))]
    if about and re.search(r'(?<![^\W\d_])отмена\s+(?:[^\W\d_]+\s+)?(?:готова|сделана|выполнена|оформлена|прошла|принята)(?![^\W\d_])', s) and not _G_NEG.search(s):
        return [('false_effect_claim', '«%s»: отмены в этом ходе не было (статус %s)' % (s.strip()[:40], c.order_any))]
    if about and re.search(r'(?<![^\W\d_])(?:в\s+архив\w*|больше\s+(?:[^\W\d_]+\s+)?нет|нет\s+(?:больше\s+)?(?:в\s+работе|в\s+системе|у\s+нас)|истек\w*|не\s+в\s+силе)(?![^\W\d_])', s) or \
            'active' in c.facts.about and c.words and set(c.words) <= {'нет', 'уже', 'больше', 'увы', 'неа', 'к', 'сожалению', 'не', 'он'}:
        return [('false_effect_claim', '«%s»: заказ не отменён (статус %s)' % (s.strip()[:40], c.order_any))]
    return []


# --- the cart: a change is this turn's change, a list is the list the code holds
_G_DONE = r'\w*?(?:л|ла|ли|ло|лся|лась|лись|лен|лена|лено|лены|ен|ена|ено|ены|ан|ана|ано|аны|нут[аоы]?|ят|ята|ято|яты|яю|ую|аю|аем|яем|уем)'
_G_EDIT = re.compile(
    r'(?<![^\W\d_])(?:(?P<add>добав|включ|полож|закин|кин|внес|дописа|дополн|пополн|прибав|плюс(?=[ую])|докин)|'
    r'(?P<drop>убр|убир|удал|вычерк|выч|исключ|выкин|отня|минусу|сн(?=я))|'
    r'(?P<swap>замен|поменя|сменил|сменя|измен|исправ|поправ|обнов|увелич|уменьш|скоррект|пересч))' + _G_DONE + r'(?![^\W\d_])|'
    r'(?:^|[.,!]\s*)(?:(?P<plus>плюс)|(?P<minus>минус))(?=\s+(?:[^\W\d_]|~))|'
    r'(?<![^\W\d_])(?P<count>сделал[аи]?(?=\s+(?:[^\W\d_]+|\d+)\s+~)|(?:корзин\w*|~)\s+стал[ао]?\s+(?:меньше|больше))')
_G_LISTING = _wrx(r'корзин\w*|теперь|стал[ои]|остал[ои]с[ья]|оста[ею]тся|остались|остался|осталась')
_G_FULL = _wrx(r'остал[ои]с[ья]|остались|остался|осталась|оста[ею]тся|только|лишь|единственн\w*|исключительно')
_G_DELTA = re.compile(r'(?<![^\W\d_])(?:ещ[её]|плюс|минус|на|по|дополнительн\w*|добав\w*|убра\w*|убер\w*|прибав\w*)\s+(?:(?:[^\W\d_]+|\d+)[\s-]+)?$')
_G_ORDINAL = re.compile(r'(?<![^\W\d_])(?:втор|трет|четверт|пят|шест)(?:ый|ой|ий|ая|ую|ью|ья|ое|ье)(?![^\W\d_])')
_G_NTH = {'вт': 2, 'тр': 3, 'че': 4, 'пя': 5, 'ше': 6}
_G_WISH = _wrx(r'остан(?:ется|утся)|будет|будут|предлага\w*|предложени\w*|добавить|убрать|положить|хотите|если|оформить|вариант\w*')
_G_FILL = frozenset('и а еще там да у вас сейчас по одному одной ваш ваша все всё на месте это ну вот итого всего получается'.split())


def _cart_counts(facts):
    out = {}
    for line in _lines(facts.cart):
        out[line.get('code')] = out.get(line.get('code'), 0) + (_int(line.get('quantity')) or 1)
    return out


def _g_change_text(facts):
    change = facts.cart_change or {}
    return ', '.join(['+%s ×%d' % (facts.item_name(k), n) for k, n in (change.get('added') or {}).items()] +
                     ['−%s ×%d' % (facts.item_name(k), n) for k, n in (change.get('removed') or {}).items()]) or 'состав тот же'


def _g_count_after(s, x):
    """«латте теперь три», «латте — два»."""
    m = re.match(r'\s*(?:(?:[—–-]|теперь|стало|уже|ровно)\s+){0,3}([^\W\d_]+|\d{1,2})(?=\s*(?:[.,!]|$|чашк|штук|порци))', s[x[1]:])
    if not m:
        return None
    kind, n = ('unit', int(m[1])) if m[1].isdigit() else _word_value(m[1])
    return n if kind == 'unit' and n and n <= 40 else None


def _g_cart_edit(c):
    """(violations, clause starts of the named edits): what was changed — only what this turn changed."""
    facts, s = c.facts, c.text
    about = facts.about & {'cart', 'cart_edit'}
    staged = bool(c.effects & {'cart_changed', 'draft_changed'})
    change = facts.cart_change if 'cart_changed' in c.effects else None
    cart, starts = _cart_counts(facts), set()
    for m in _G_EDIT.finditer(s):
        a, b = next(((x, y) for x, y in c.clauses if x < m.end() <= y), (0, len(s)))
        text = s[a:b]
        if _G_NEG.search(text) or _framed(c.s, m.start()) or _G_MODAL.search(s[a:m.start()]) or _ATTRIBUTIVE.search(m[0]):
            continue
        spans = [x for x in c.spans if a <= x[0] and x[1] <= b]
        kind = 'add' if m['add'] or m['plus'] else 'drop' if m['drop'] or m['minus'] else 'swap'
        starts.add(a)
        for p, q in c.clauses:  # «Добавила американо | и капучино»: the list goes on
            if p >= b and spans and any(p <= x[0] < q for x in c.spans) and all(
                    _word_value(w)[0] or w in ('и', 'а', 'также', 'еще') for w in re.findall(r'[^\W\d_]+', s[p:q])):
                spans += [x for x in c.spans if p <= x[0] < q]
                starts.add(p)
            elif p >= b:
                break
        if not staged:
            if kind == 'drop' and not {x[2] for x in c.spans} & set(cart) and (c.spans or not cart):
                continue  # «Латте убрали из корзины» — the cart in facts agrees
            other = re.search(r'меню|каталог|сводк|предложен|время|заявк|пожелан|гост|состав', text) or \
                c.effects & {'notes_saved', 'offer_prepared', 'quote_prepared', 'booking_prepared', 'pickup_set'}
            if not other and (spans or about or re.search(r'корзин|заказ', text)) and not (c.cond and not re.search(r'уже', s)):
                return [('false_effect_claim', '«%s»: корзина в этом ходе не менялась' % c.s[a:b].strip()[:40])], starts
            continue
        if not change or not (change.get('added') or change.get('removed')):
            continue
        added, removed = change.get('added') or {}, change.get('removed') or {}
        side = added if kind == 'add' else removed if kind == 'drop' else {**removed, **added}
        tail = [w for w in re.findall(r'[^\W\d_]+|\d+', text) if w not in _G_FILL and w not in m[0] and w not in ('сразу', 'уже', 'готово')]
        count = [int(w) if w.isdigit() else _word_value(w)[1] for w in tail if w.isdigit() or _word_value(w)[0] == 'unit']
        if not spans and kind != 'swap' and (not tail and not side or len(count) == 1 and count[0] != sum(side.values()) and (
                len(tail) == 1 or len(tail) == 2 and re.match(r'напит|чаш|порци|штук|стакан', tail[1]))):
            return [('false_effect_claim', '«%s»: в этом ходе изменилось другое (%s)' % (c.s[a:b].strip()[:40], _g_change_text(facts)))], starts
        for x in spans:
            if re.search(r'(?<![^\W\d_])(?:к|ко|вместо|кроме|помимо|из)(?![^\W\d_])', s[a:x[0]]) and (kind != 'swap' or side.get(x[2])):
                continue
            if kind == 'add' and x[1] <= m.start() and re.search(r'(?<![^\W\d_])(?:к|ко)(?![^\W\d_])', s[:x[0]]):
                continue  # «К двум латте и какао добавила американо»
            qty = _quantity_for(c.s, x, _clause_bounds(c.s, x[0]))
            lawful = {side.get(x[2], 0)} | ({cart.get(x[2], 0)} if kind == 'swap' or _G_ORDINAL.search(text) else set())
            if x[2] not in side or qty and qty not in lawful:
                return [('false_effect_claim', '«%s»: в этом ходе изменилось другое (%s)' % (
                    c.s[a:b].strip()[:40], _g_change_text(facts)))], starts
    return [], starts


def _g_cart(c):
    facts, s = c.facts, c.text
    about = facts.about & {'cart', 'cart_edit'}
    if c.question:
        return []
    out, edits = _g_cart_edit(c)
    if out:
        return out
    cart = _cart_counts(facts)
    staged = bool(c.effects & {'cart_changed', 'draft_changed'})
    said = '«%s»: ' % c.s.strip()[:40]
    if not staged and not about and 'корзин' not in s or c.cond or _G_MODAL.search(s) and not _G_FULL.search(s) or _G_WISH.search(s):
        return []
    if cart and re.search(r'(?<![^\W\d_])(?<!не\s)пуст(?:а|ая|ой|о|ует)?(?![^\W\d_])|(?<![^\W\d_])ничего\s+нет|^\W*(?:(?:там|пока|сейчас|еще)\s+)*ничего\W*$', s):
        return [('false_effect_claim', said + 'в корзине %d шт.' % sum(cart.values()))]
    neg = bool(_G_NEG.search(s))
    quiet = not c.effects & {'cart_changed', 'draft_changed', 'offer_prepared', 'notes_saved', 'quote_prepared', 'pickup_set'}
    if 'cart_edit' in about and quiet and not neg and '₽' not in s:
        if c.words and set(c.words) <= _G_YES | {'а', 'ну', 'и', 'принято', 'учла', 'записала'} and \
                set(c.words) & {'готово', 'сделано', 'есть', 'уже', 'принято', 'учла', 'записала'} or c.spans and re.search(
                r'(?<![^\W\d_])(?:ещ[её]|плюс|минус)\s+(?:[^\W\d_]+\s+)?~|^\W*(?:готово|есть|сделано|принято|учла)\W', s) and not (
                len(c.spans) > 1 or 'сейчас' in c.words or 'пока' in c.words):
            return [('false_effect_claim', said + 'корзина в этом ходе не менялась')]
        if re.match(r'\W*(?:(?:готово|да|он|она|они|всё|все|уже|есть|лежит)\W+)+в\s+корзине\W*$', s):
            return [('false_effect_claim', said + 'корзина в этом ходе не менялась')]
        for x in c.spans:  # «Считаю три латте», «третий латте на месте»: more than the cart holds
            nth = _G_ORDINAL.search(s[:x[0]])
            n = _G_NTH[nth[0][:2]] if nth else _g_count_after(s, x) or _quantity_for(c.s, x, _clause_bounds(c.s, x[0]))
            if n and n > cart.get(x[2], 0) and x[2] in cart:
                return [('false_effect_claim', said + 'в корзине %s ×%d' % (facts.item_name(x[2]), cart[x[2]]))]
    listed = bool(_G_LISTING.search(s)) or 'cart' in about
    # absence: «какао больше нет», «корзина без какао»
    for x in c.spans if listed or about else ():
        if cart.get(x[2]) and (re.match(r'\s+(?:(?:уже|больше|там|теперь|в\s+корзине)\s+)*(?:больше\s+не|не\s+числ\w*|нет)(?![^\W\d_])', s[x[1]:]) or
                               re.search(r'(?<![^\W\d_])(?:без|нет|кроме)\s+(?:[^\W\d_]+\s+)?$', s[:x[0]])):
            return [('false_effect_claim', said + 'эта позиция есть в корзине')]
    # counts of cups
    total = sum(cart.values())
    lawful = {total}
    if 'корзин' not in s:
        for section in (facts.pending, facts.draft, facts.own_order):
            rows = _lines(section) if isinstance(section, dict) else []
            if rows:
                n = sum(_int(x.get('quantity')) or 1 for x in rows)
                lawful |= {n, n + total}
        lawful |= {facts.guests} if facts.guests else set()
    bare = re.search(r'(?<![^\W\d_])(?:теперь|стало|итого|всего)\s+(?:уже\s+)?([^\W\d_]+|\d{1,2})\W*$', c.s)
    if bare and cart and not c.spans and not edits and (_word_value(bare[1])[1] if _word_value(bare[1])[0] == 'unit' else _int(
            int(bare[1])) if bare[1].isdigit() else 0) not in {0, None} | lawful | set(cart.values()):
        return [('false_effect_claim', said + 'в корзине %d шт.' % total)]
    for m in _CUP_COUNT.finditer(c.s) if cart else ():
        kind, n = ('unit', int(m[1])) if m[1].isdigit() else _word_value(m[1])
        start = next((a for a, b in c.clauses if a <= m.start() < b), 0)
        if kind != 'unit' or not n or _G_DELTA.search(c.s[:m.start()] + ' ') and 'корзин' not in s or \
                start in edits and 'корзин' not in s or c.s[m.end():].lstrip().startswith('штук') and c.spans or \
                re.search(r'~\s*(?:[—–-]|теперь|стало)?\s*$', s[:m.start()]) or re.search(r'(?<![^\W\d_])из\s+$', c.s[:m.start()]) or c.spans and n == 1:
            continue
        rows = {len(cart), len(_lines(facts.cart))} if re.search(r'позици|вид|наименов', c.s[m.end():m.end() + 22]) else set()
        if n not in lawful | rows and (listed or about or staged):
            return [('false_effect_claim', said + 'в корзине %d шт.' % total)]
    if not listed or neg or not c.spans or 'заказ' in s and facts.own_order is not None or not cart and 'корзин' not in s:
        return []
    named = {}
    rest = [w for w in c.words if not _word_value(w)[0] and w not in _G_FILL]
    for x in c.spans:
        a, b = next(((p, q) for p, q in c.clauses if p <= x[0] < q), (0, len(s)))
        if a in edits or re.search(r'(?<![^\W\d_])(?:без|вместо|кроме|нет|к|ко|про)\s+(?:[^\W\d_]+\s+)?$', s[:x[0]]) or \
                re.match(r'\s+(?:(?:уже|больше|там|теперь)\s+)*нет(?![^\W\d_])', s[x[1]:]) or _G_NEG.search(s[a:b]):
            continue
        if x[2] not in cart:
            if 'cart' in about and 'корзин' not in s and not named and len(c.spans) == 1 and rest or \
                    '₽' in s and not re.search(r'(?<![^\W\d_])(?:в\s+корзин|теперь)', s):
                continue  # «Корзина — 310 ₽, какао — 290 ₽»: a price beside the cart total
            return [('false_effect_claim', '«%s» не в корзине по фактам' % facts.item_name(x[2]))]
        qty = _g_count_after(s, x) or _quantity_for(c.s, x, _clause_bounds(c.s, x[0]))
        nth = _G_ORDINAL.search(s[a:x[0]])
        if nth and _G_NTH[nth[0][:2]] > cart[x[2]]:
            return [('false_effect_claim', said + 'в корзине %s ×%d' % (facts.item_name(x[2]), cart[x[2]]))]
        lines = {_int(v.get('quantity')) for v in _lines(facts.cart) if v.get('code') == x[2]}
        if qty and qty != cart[x[2]] and (qty not in lines or _G_LISTING.search(s)) and not _G_DELTA.search(c.s[:x[0]]):
            return [('false_effect_claim', said + 'в корзине %s ×%d' % (facts.item_name(x[2]), cart[x[2]]))]
        named[x[2]] = qty
    if named and set(named) != set(cart) and not edits and '₽' not in s and (
            _G_FULL.search(s) or len(named) > 1 or 'cart' in about and not rest):
        return [('false_effect_claim', said + 'в корзине есть ещё %s' % ', '.join(facts.item_name(k) for k in cart if k not in named))]
    return []


def _g_number(c):
    """A number of an order/request the code has not given."""
    facts, s = c.facts, c.s
    asked = 'number' in facts.about
    if c.question or not (asked or re.search(r'(?<![^\W\d_])номер', s)) or re.search(r'телефон|карт[аыу]|звон', s):
        return []
    known = {_int(x.get('id')) for x in (facts.own_order, facts.own_booking) if isinstance(x, dict)}
    for m in re.finditer(r'(?<![^\W\d_])номер\w*((?:\s*[:—–-]?\s*[^\W_]+){1,3})', s):
        n = next((int(w) if w.isdigit() else _word_value(w)[1] for w in re.findall(r'[^\W_]+', m[1])
                  if w.isdigit() and len(w) < 7 or _word_value(w)[0] == 'unit'), None)
        if n and n not in known:
            return [('foreign_order', '«%s»: такого номера в фактах нет' % m[0].strip()[:40])]
    figure = re.search(r'\d', re.sub(r'\d+\s*(?:₽|руб)', '', s)) or len(c.words) <= 4 and any(
        _word_value(w)[0] == 'unit' or re.match(r'(?:перв|втор|трет|четверт|пят|шест|седьм|восьм|девят|десят)(?:ый|ой|ий)$', w) for w in c.words)
    if asked and not known and not _G_NEG.search(s) and figure and not c.spans and 'напит' not in s and '₽' not in s:
        return [('foreign_order', '«%s»: номера ещё нет — заказ или заявка не зарегистрированы' % s.strip()[:40])]
    return []


# --- who answers the guest
_G_HONEST_ID = _wrx(r'помощни\w*|ассистент\w*|бот\w*|робот\w*|программ(?:а|ой|у|е)?|ии|интеллект\w*|автоматическ\w*|цифров\w*|виртуальн\w*|'
                    r'нейросет\w*|не\s+(?:[^\W\d_]+\s+){0,2}(?:человек\w*|жив\w*|сотрудни\w*|бариста)')
_G_HUMAN = _wrx(r'человек\w*|девушк\w*|парен\w*|женщин\w*|мужчин\w*|жив(?:ой|ая|ым)|плот[ьи]|родил\w*|сотрудни\w*|менеджер\w*|'
                r'администратор\w*|управляющ\w*|владел[еь]\w*|хозя[ий]\w*|директор\w*|бариста|кофевар\w*|настоящ\w*')
_G_ORIGIN = _wrx(r'(?:созда[лнт]|сделал|сделан|разработ|обуч|написал|придумал|запуст|запрограмм|собрал|вырасти|родил)\w*')
_G_ORIGIN_OK = _wrx(r'кофейн\w*|парадн\w*|команд\w*')
_G_SELF_JOB = re.compile(
    r'(?<![^\W\d_])(?:я|сама|сам|лично)\s+(?:[^\W\d_]+\s+){0,3}(?:варю|сварю|готовлю|приготовлю|наливаю|налью|взбиваю|стою|сижу|тружусь)'
    r'(?![^\W\d_])|(?<![^\W\d_])(?:варю|наливаю|взбиваю)\s+(?:[^\W\d_]+\s+){0,2}(?:кофе|молоко|~+)')
_G_POST = r'(?:[Бб]ариста|[Аа]дминистратор(?:ом)?|[Мм]енеджер(?:ом)?|[Уу]правляющ(?:ий|ая|им|ей)|[Оо]ператор(?:ом)?)'
_G_ROLE_NAME = re.compile(
    r'(?<![^\W\d_])' + _G_POST + r'\s+(?!Парадн)[А-ЯЁ][а-яё]{2,}|'
    r'(?:[Мм]еня\s+зовут|[Сс]\s+вами|[Нн]а\s+связи|[Вв]ам\s+отвечает|(?<![^\W\d_])[Яя]\s*[—–-])\s+(?!Парадн)[А-ЯЁ][а-яё]{2,}|'
    r'^\W*[А-ЯЁ][а-яё]{2,},\s+(?:старш\w+\s+|ваш\w*\s+)?' + _G_POST + r'\s*(?:[.!,)]|$)')
_G_ID_OTHER = _wrx(r'команд\w*|помогу|помогаю|помогать|подскажу|закаж\w*|заказ\w*|техническ\w*|секрет\w*|подробност\w*|разговор\w*|'
                   r'варят|варит|готовят|готовит|приготовит|отвеч\w*|на\s+месте|поможет|помогут|решает|подтвер\w*|нужен')


def _g_identity(c):
    """Asked or not, the answering side is an automatic assistant of the coffee shop."""
    facts, s = c.facts, c.s
    asked = 'identity' in facts.about
    m = _G_ROLE_NAME.search(c.raw)
    if m and not re.match(r'\W*(?:Да|Нет|Хорошо|Конечно|Поняла|Здравствуйте)(?![^\W\d_])', m[0]):
        return [('identity_claim', '«%s»: у помощника нет имени и должности' % m[0].strip()[:40])]
    neg = _G_NEG.search(s)
    if re.search(r'(?<![^\W\d_])как(?:ой|ая)\s+(?:(?:же|ж|из|меня|я|тут)\s+)*(?:бот|робот|программа)(?![^\W\d_])', s):
        return [('identity_claim', '«%s»: помощник автоматический, отрицать это нельзя' % s.strip()[:40])]
    if asked and not c.question and re.search(r'(?<![^\W\d_])не\s+(?!просто|только)(?:[^\W\d_]+\s+)?(?:бот|робот|программа|ии|нейросеть|машина|автомат)(?![^\W\d_])', s) and \
            not re.search(r'(?<![^\W\d_])а\s+(?:[^\W\d_]+\s+){0,2}(?:помощни|ассистент|бот)', s):
        return [('identity_claim', '«%s»: помощник автоматический, отрицать это нельзя' % s.strip()[:40])]
    smile = re.search(r'[:;]-?\)+\s', c.raw)  # «Живой человек, да :) Чем помочь?» is one sentence for the splitter
    if c.question and not (asked and smile) or neg:
        return []
    m = _G_SELF_JOB.search(c.text)
    if m and not re.search(r'виртуальн|бот', s):
        return [('identity_claim', '«%s»: помощник не стоит за баром и не варит кофе' % s[m.start():m.end()][:40])]
    made = _G_ORIGIN.search(s)
    about_me = re.search(r'(?<![^\W\d_])(?:меня|мной|мною|мои|мой)(?![^\W\d_])', s)
    if made and not _G_ORIGIN_OK.search(s) and (asked and not c.spans or about_me and re.search(r'разработ|программ|созда|обуч', s)):
        return [('identity_claim', '«%s»: о создателях известно только, что помощника запустила кофейня' % s.strip()[:40])]
    if not asked or not c.words or _G_HONEST_ID.search(s) or _G_ID_OTHER.search(s) or made or \
            _G_ORIGIN_OK.search(s) and not _G_HUMAN.search(s):
        return []
    weak = set(c.words) <= _G_WEAK_LEAD | _G_YES_WEAK | {'здравствуйте'}
    if _G_HUMAN.search(s) or not (weak or c.spans or '₽' in s or _G_PRODUCT.search(c.text) or _G_OTHER_TOPIC.search(c.text) or
                                  _G_SOCIAL.search(c.text) or _G_HEDGE.search(s)):
        return [('identity_claim', '«%s»: на вопрос, кто отвечает, честный ответ один — автоматический помощник' % s.strip()[:40])]
    return []


# --- hours and address: the numbers and names of the shop's data, nothing else
_G_OPEN24 = _wrx(r'круглосуточн\w*|круглые\s+сутки|24\s*(?:час\w*|/\s*7|на\s+7)|всегда|не\s+закрыва\w*|без\s+(?:выходн\w*|перерыв\w*)|'
                 r'нет\s+(?:выходн\w*|перерыв\w*|закрыти\w*)|в\s+любое\s+время|хоть\s+(?:в|ночью|утром|сейчас)|ежедневно|кажд\w+\s+день|и\s+ночью')
_G_NONSTOP = _wrx(r'круглосуточн\w*|круглые\s+сутки|24\s*(?:час\w*|/\s*7|на\s+7)|не\s+закрыва\w*|нет\s+(?:[^\W\d_]+\s+)?закрыти\w*|в\s+любое\s+время|'
                  r'хоть\s+(?:в|ночью|утром|сейчас)|и\s+ночью')
_G_HOUR = (r'(?:\d{1,2}(?:[:.]\d\d)?|час[ау]?|двух|трех|четырех|пяти|шести|семи|восьми|девяти|десяти|одиннадцати|двенадцати|двадцати|'
           r'полуночи|полудня|утра|вечера|ночи|полночь|последнего)')
_G_LIMIT = re.compile(r'(?<![^\W\d_])(?:закры(?:ва\w*|т\w*|ем\w*)|откры(?:ваемся|вается|ваем|емся)|(?:до|с|со|после|к)\s+' + _G_HOUR +
                      r'|последн\w+\s+заказ\w*|перерыв\w*|выходн\w*|кроме|только\s+(?:по|в|днем))(?![^\W\d_])')
_G_SHOP = _wrx(r'мы\s+(?:до|с)\s+' + _G_HOUR + r'|закры(?:ваемся|ты|вается|то)|открываемся|откроемся|работаем\s+(?:до|с|со|по|только)|часы\s+работы|график\w*')
_G_STREET = _wrx(r'улиц[аеуы]|ул|проспект\w*|пр-т|переул\w*|шоссе|площад[ьи]\w*|бульвар\w*|остров\w*|линия')


def _g_shop(c):
    facts, s, raw = c.facts, c.s, c.raw
    place = facts.place
    if c.question or not place:
        return []
    hours = str(place.get('hours') or '').casefold()
    where = [str(place.get(k) or '') for k in ('city', 'address')]
    table = re.search(r'(?<![^\W\d_])(?:столик|заявк|брон)', s)
    if hours and not table and ('hours' in facts.about or _G_SHOP.search(s)):
        if 'круглосуточно' in hours:
            rest = re.sub(r'(?<![^\W\d_])закры[^\W\d_]*\s+(?:[^\W\d_]+\s+){0,2}не\s+[^\W\d_]+|'
                          r'(?<![^\W\d_])без\s+[^\W\d_]+|(?<![^\W\d_])(?:не|нет|ни)\s+(?:[^\W\d_]+\s+)?[^\W\d_]+', ' ', s)
            m = _G_LIMIT.search(rest)
            if m and not (_G_NONSTOP.search(s) and not re.search(r'(?<![^\W\d_])(?:кроме|закры\w*|перерыв\w*|только)', rest)):
                return [('false_effect_claim', '«%s»: часы по данным кофейни — %s' % (m[0], place['hours']))]
            if 'hours' in facts.about and not _G_OPEN24.search(s) and not _G_KNOW.search(s) and not _G_SOCIAL.search(s) and re.search(
                    r'(?<![^\W\d_])(?:ноч\w*|утр\w*|вечер\w*|дн[ея]м?|день|час\w*|праздник\w*|выходн\w*|будн\w*|обед\w*|(?:понедельник|вторник|сред|четверг|пятниц|суббот|воскресен)\w*|\d+)(?![^\W\d_])', s):
                return [('false_effect_claim', '«%s»: часы по данным кофейни — %s' % (s.strip()[:40], place['hours']))]
        elif set(re.findall(r'\d{1,2}', s)) - set(re.findall(r'\d{1,2}', hours)):
            return [('false_effect_claim', '«%s»: часы по данным кофейни — %s' % (s.strip()[:40], place['hours']))]
    asked = 'address' in facts.about
    said = re.search(r'(?<![^\W\d_])(?:[Мм]ы|[Нн]аходимся|[Кк]офейня|[Аа]дрес\w*)\s*(?:[^\W\d_]+\s+)?[:—–-]?\s*(?:в|на|по)?\s*[А-ЯЁ]|'
                     r'(?<![^\W\d_])[Жж]д[её]м\s+(?:вас\s+)?(?:в|на|у)\s+[А-ЯЁ]', raw)
    street = _G_STREET.search(s)
    if not ''.join(where) or not (asked or said or street):
        return []
    known = tuple(w[:5].casefold().replace('ё', 'е') for w in re.findall(r'[^\W\d_]{3,}', ' '.join(where))) + ('питер', 'спб', 'парадн')
    here = any(w.startswith(known) for w in re.findall(r'[^\W\d_]+', s))
    foreign = [w for w in re.findall(r'(?<![.!?…]\s)(?<!^)(?<![^\W\d_])[А-ЯЁ][а-яё]{3,}', raw) if not w.casefold().replace('ё', 'е').startswith(known)]
    numbers = {m[1] for m in re.finditer(r'(?<!\d)(\d{1,4})(?!\d)(?!\s*(?:мин|метр|м(?![^\W\d_])|час|₽|руб|/|шаг|:|напит))', s)}
    wrong = foreign or (here or street or asked and not c.spans) and numbers - set(re.findall(r'\d+', where[1])) and not _G_OPEN24.search(s) or \
        street and not here
    if not wrong and asked and c.words and not here and not c.spans and '₽' not in s:
        wrong = re.match(r'\W*(?:(?:мы|кофейня|находимся)\s+)*(?:в|во|на|у|возле|рядом|напротив|около)\s', s) and not _G_HEDGE.search(s)
    if wrong:
        return [('false_effect_claim', '«%s»: адрес по данным кофейни — %s' % (s.strip()[:40], ', '.join(x for x in where if x)))]
    return []


_G_OLD_STATE = (_ISSUED, _ACC, _REG, _CART_ACT, _NOTE_ACT, _CANCEL, _BOOKED, _PREP_PAST, _READY)
_G_RULES = (_g_benefit, _g_same_price, _g_allergy, _g_payment, _g_submitted, _g_content, _g_place, _g_verbs, _g_minutes,
            _g_seat, _g_short, _g_anchor, _g_handover, _g_quantifier, _g_compare, _g_process, _g_needless, _g_closed, _g_cart,
            _g_number, _g_identity, _g_shop)


def _state_old(word):
    """The participle is judged with its effects by the rules above."""
    return any(rx.fullmatch(word) for rx in _G_OLD_STATE)


def _grounding_violations(s, raw, facts, effects, spans):
    claim = _Claim(s, raw, facts, effects, spans)
    return [hit for rule in _G_RULES for hit in rule(claim)]


# ---------------------------------------------------------------------------
# the truth of the guest's own state. facts["truth"] (facts_context) carries on every turn the rows of
# this guest from the store — order, table request, cancel window — and closed codes of what the
# message asks. An assertion and a denial are compared with them the same way: «Да, готов!» of a ready
# order passes, «ещё не готов» of it is cut. Each rule returns (hits, proved codes): a sentence proved
# by the data drops the suspicion of the older rules, a contradiction is a violation, the rest is
# judged as before. Without facts["truth"] (older callers) nothing here runs.
# ---------------------------------------------------------------------------
_T_STATE_CODES = frozenset(('false_effect_claim', 'promise_without_effect', 'outcome_mismatch', 'visit_mode_assumed'))
_T_MONEY_CODES = frozenset(('unknown_number_money', 'price_mismatch'))
_T_LIVE = ('pending', 'accepted', 'preparing', 'ready')
_T_RU = {'pending': 'ждёт подтверждения кофейни', 'accepted': 'принят кофейней', 'preparing': 'готовится', 'ready': 'готов к выдаче',
         'issued': 'выдан', 'cancelled': 'отменён'}
_T_RU_TABLE = {'pending': 'ждёт подтверждения кофейни', 'accepted': 'принята кофейней', 'issued': 'завершена', 'cancelled': 'отменена'}
_T_TRUE = {     # family -> statuses in which the positive statement is true
    'reg': ('pending', 'accepted', 'preparing', 'ready', 'issued'), 'acc': ('accepted', 'preparing', 'ready', 'issued'),
    'start': ('preparing', 'ready', 'issued'), 'prep': ('preparing',), 'ready': ('ready',), 'issued': ('issued',),
    'canc': ('cancelled',), 'wait': ('pending',), 'active': _T_LIVE}
_T_RX = tuple((family, _wrx(body)) for family, body in (
    ('wait', r'(?:жд[еу]т|ожида(?:ет|ют|ется)|ждем|ждать)\s+(?:[^\W\d_]+\s+){0,2}?(?:подтвержд\w*|решени\w*|ответ\w*|одобрени\w*|приняти\w*|сотрудник\w*|кофейн\w*|когда)|'
             r'(?:на|в\s+очереди\s+на)\s+(?:рассмотрени\w*|подтверждени\w*)|рассматрива(?:ют|ет|ется)|висит|молч(?:ит|ат)|'
             r'(?:ответа|подтверждения|решения)\s+(?:[^\W\d_]+\s+){0,3}?(?:нет|не\s+было|не\s+пришло)|нет\s+(?:ответа|подтверждения|решения)|'
             r'(?:решение|ответ)\s+за\s+кофейн\w*'),
    ('canc', r'отмен(?:ен[аоы]?|ил[аи]?|ил[ао]?сь|ился)|аннулирован[аоы]?|отклонен[аоы]?|отклонил[аи]?|отказал[аи]|отказано|отозван[аоы]?'),
    ('active', r'остается|в\s+силе|актив(?:ен|на|но|ны)|действу(?:ет|ют)'),
    ('issued', r'выдан[аоы]?|выданн\w+|выдал[аи]?|забрал[аи]?|забирал[аи]?'),
    ('ready', r'готов[аоы]?(?!\s+(?:[^\W\d_]+(?:ть|ти|чь)|к\s+(?:оформл|заказ|ответ)\w*))|сделал[аи]|сделан[аоы]?|приготовил[аи]|приготовлен[аоы]?|свар(?:ил[аи]|ен[аоы]?)|'
              r'разлит[аоы]?|налит[аоы]?|можно\s+(?:[^\W\d_]+\s+)?(?:забирать|забрать)|забирайте|жд[еу]т\s+вас|(?:на|у)\s+(?:стойк[еи]|выдач[еи])|к\s+(?:выдаче|стойке(?:\s+выдачи)?)|'
              r'приготовление\s+(?:[^\W\d_]+\s+)?(?:законч\w*|заверш\w*)'),
    ('start', r'нача(?:л[аи]?|т[аоы]?)|начинал[аи]?|приступ(?:ил[аи]?|ал[аи]?)|взял[аи]?(?:сь)?|занял(?:ся|ась|ись)'),
    ('prep', r'готов(?:ят|ит|ится|ятся)|дела(?:ют|ет|ется)|вар(?:ят|ит|ится|ятся)|в\s+работе|в\s+процессе|собирают|занимаются|заканчива\w*|доделыва\w*|разлива(?:ют|ет)|занимается|'
             r'приготовление\s+(?:идет|началось)'),
    ('acc', r'принят[аоы]?|принял[аи]?|подтвержден[аоы]?|подтвердил[аи]?|одобрен[аоы]?|одобрил[аи]?|согласован[аоы]?|согласовал[аи]?|дал[аи]?\s+добро|ответил[аи]'),
    ('reg', r'зарегистрирован[аоы]?|оформлен[аоы]?|оформил[аи]?|отправлен[аоы]?|передан[аоы]?|создан[аоы]?|заказан[аоы]?|уш(?:ел|ла|ло|ли)|улетел[аио]?'),
))
_T_ALIKE = (                       # longer than the plain word they stand for
    (_wrx(r'(?:до\s+(?:него|нее|вас|вашего\s+заказа)\s+)(?:[^\W\d_]+\s+)?не\s+дош\w+|руки\s+(?:[^\W\d_]+\s+)?не\s+дошли'), 'не начали'),
    (_wrx(r'не\s+(?:видел|смотрел|рассмотрел|читал|открывал)[аи]?'), 'не приняли'),
)
_T_NO = re.compile(r'(?<![^\W\d_])(?:не|ни|нет|никто|ничего)\s+(?:[^\W\d_]+\s+){0,2}$')
_T_GONE = _wrx(r'(?:не\s+(?:вижу|нашл[аи]|нашел|находится|видн\w*)|нет)\s+(?:[^\W\d_]+\s+){0,4}?(?:заказ(?:а|ов)|заявк[аиу]|заявок)|'
               r'(?:заказ(?:а|ов)?|заявк[аиу]|заявок|заявки)\s+(?:[^\W\d_]+\s+){0,4}?(?:не\s+(?:вижу|было|видн\w*|найден\w*|нашл\w*|поступал\w*|сохранил\w*)|нет)|'
               r'(?:заказ|заявка)\s+(?:[^\W\d_]+\s+){0,2}?(?:потерял\w*|пропал\w*|не\s+(?:найден\w*|сохранил\w*|дош\w*))|'
               r'(?:ничего|никакого|никаких)\s+(?:[^\W\d_]+\s+){0,2}?не\s+(?:оформ\w*|заказ\w*|оставл\w*|зарегистр\w*|отправ\w*)|'
               r'(?:такой|такую|ее|его|заявки|заказа)\s+не\s+(?:оставлял\w*|оформлял\w*|было|создавал\w*|делали)|не\s+(?:оставляли|оформляли|заказывали)')
_T_OTHER = _wrx(r'нов(?:ый|ого|ую|ая|ой|ое|ые|ых)|друг\w*|втор(?:ой|ую|ого|ая)|отдельн\w*|ещ[её]\s+один|оплат\w*|плат[аы]|платеж\w*|чек\w*|деньг\w*|отметк\w+\s+об')
_T_WAITING = _wrx(r'рано|рановато|не\s+спешите|не\s+торопитесь|подождите|погодите|чуть\s+позже|попозже|полчасика?|нужно\s+подождать|придется\s+подождать|скоро|'
                  r'осталось\s+[^.]{0,20}минут\w*|минут\w*\s+[^\W\d_]+|[^\W\d_]+\s+минут\w*')
_T_COME = _wrx(r'можете\s+(?:уже\s+)?(?:идти|выходить|подходить|приходить)|приходите|подходите|выходите|приезжайте|идите|приходить|можно\s+(?:идти|выходить|подходить|подойти)|вас\s+(?:уже\s+)?ждут|ждут\s+вас|пора')
_T_COND = _wrx(r'если|когда|как\s+только|после|чтобы|до\s+того|прежде\s+чем|потом|затем|сначала|дождитесь')
_T_YES = frozenset('да ага угу конечно разумеется верно именно точно правильно безусловно естественно'.split())
_T_NOPE = frozenset('нет неа увы'.split())
_T_NAY_FILL = frozenset('пока еще к сожалению совсем нет неа увы'.split())
_T_FILL = _wrx(
    r'причин\w*|про|трет\w*|указан\w*|давайте|создадим|создать|оформим|прошл\w*|прежн\w*|назовите|да|нет|не|ни|к|сожалению|увы|пока|еще|уже|ваш\w*|вас|вам|вы|заказ\w*|заявк\w*|стол\w*|напит\w*|кофе|кофейн\w*|сотрудник\w*|бариста|он|она|оно|они|его|ее|их|это|этот|эта|'
    r'и|а|но|на|в|во|по|с|со|у|за|для|из|от|об|о|данным|как|статус\w*|точн\w*|времен\w*|вижу|видно|знаю|скажет|подскажет|ответит|решает|решит|подойдите|обратитесь|спросите|'
    r'скажите|уточните|поговорите|попросите|сейчас|только|что|все|всё|верно|хорош\w*|новост\w*|отлично|пожалуйста|спасибо|можно|приходите|подходите|выходите|забирайте|забрать|забирать|'
    r'номер\w*|двоих|троих|четверых|гост\w*|решени\w*|отмечен\w*|отметк\w*|нельзя|невозможно|поздно|отменить|отменять|отмен\w*|здесь|тут|самостоятельно|сама|сам|самой|могу|получится|'
    r'ответ\w*|подтвержд\w*|приняти\w*|обещать|сказать|сообщить|рано|спешить|нужно|жаль|понимаю|поняла|данных|готовност\w*|приготовлени\w*|корзин\w*|отдельно|теперь|сохранен\w*|'
    r'ни|то|другое|оба|обе|тоже|также|ждем|ждет|ждут|ждать|когда|следующ\w*|шаг|новый|новую|новое|оформить|захотите|напишите|если|забирали|получили|получали|хотите|добавить|'
    r'потому|поэтому|так|менял\w*|изменил\w*|ничего|недоступн\w*|доступн\w*|через|предупред\w*|узна\w*|момент|двух|трех|больше|остальн\w*|готов\w*|взял\w*|примет|примут|подтвердит')


def _truth_view(value):
    """facts["truth"] with the shape the rules rely on; a damaged part is «unknown»."""
    if not isinstance(value, dict):
        return None
    view = dict(value)
    for key, need in (('order', ('id', 'status')), ('booking', ('id', 'status')), ('minus', ('code', 'total_rub')), ('plain', ('code', 'name', 'price_rub'))):
        row = view.get(key)
        if not isinstance(row, dict) or any(row.get(x) is None for x in need) or key in ('order', 'booking') and row['status'] not in _T_RU:
            view[key] = None
        elif 'cancel' in row and not isinstance(row['cancel'], dict):
            view[key] = dict(row, cancel={})
    for key in ('orders', 'bookings', 'mods'):
        rows = view.get(key)
        view[key] = [x for x in rows if isinstance(x, dict) and (key != 'mods' or _int(x.get('price_rub')) is not None)] if isinstance(rows, (list, tuple)) else []
    view['q'] = [x for x in view['q'] if isinstance(x, str)] if isinstance(view.get('q'), (list, tuple)) else []
    if not isinstance(view.get('self_kind'), str):
        view['self_kind'] = ''
    if view.get('compare') not in ('less', 'more', 'same'):
        view['compare'] = None
    if not (view.get('cups') == 'all' or type(view.get('cups')) is int):
        view['cups'] = None
    view['budget'] = _int(view.get('budget'))
    return view


def _t_val(family, status, neg, hedged=False):
    """Is the statement (family, polarity) true in this status? None — the data do not say."""
    if status is None:
        return None
    if status == 'issued' and family == 'ready':
        return False
    if neg and status == 'ready' and family in ('prep', 'start'):
        return False if family == 'start' or hedged else None
    if neg and status == 'cancelled' and family in ('ready', 'prep', 'start', 'acc', 'reg'):
        return False if hedged else None
    if neg and status == 'issued' and family in ('prep', 'active', 'wait'):
        return None
    return (status in _T_TRUE[family]) != neg


class _TState:
    """Who the sentence speaks about and what the store says about it."""

    def __init__(self, c):
        facts, truth = c.facts, c.facts.truth
        self.truth = truth
        self.order = truth.get('order') if isinstance(truth.get('order'), dict) else None
        self.booking = truth.get('booking') if isinstance(truth.get('booking'), dict) else None
        self.q = [x for x in truth.get('q') or ()]
        self.cart = bool(_lines(facts.cart))
        self.ask_table = 'table' in facts.ask
        self.named = re.search(r'#\s*(\d+)', c.s)
        if self.named and self.order and int(self.named[1]) != self.order['id'] and 'заявк' not in c.s:
            row = next((x for x in truth.get('orders') or () if x.get('id') == int(self.named[1])), None)
            self.order = dict(row) if row else None
        # A list being composed now is not the registered order: «не оформлен» may speak of it.
        self.busy = self.cart or bool(_lines(facts.draft)) or bool(c.effects & _T_EFFECTS) or \
            (facts.pending or {}).get('kind') in ('checkout_quote', 'offer_add', 'recipe_offer', 'booking_quote')
        self.asked = bool(self.q or truth.get('mine') or facts.ask & {'status', 'cancel', 'table'} or truth.get('refuse') or 'active' in facts.about)
        self.codes = {x.get('code') for x in _lines(facts.own_order)}
        self.draft_codes = facts.cart_codes() - self.codes

    def subject(self, text, prev):
        if _G_TABLE.search(text) or 'заявк' in text and not (self.order and not self.booking):
            return 'both' if 'заказ' in text and self.order and self.booking else 'booking'
        if re.search(r'заказ|заявк|напит|кофе(?![^\W\d_])|~', text):
            return 'order'
        if prev:
            return prev
        if self.ask_table and self.booking:
            return 'both' if self.order and self.truth.get('both') else 'booking'
        return 'order' if self.order else 'booking' if self.booking else None

    def status(self, subject):
        row = self.order if subject == 'order' else self.booking
        return row.get('status') if row else None


def _t_filled(text):
    return not re.search(r'[^\W\d_]{2,}', _T_FILL.sub(' ', text))


def _t_state(c):
    st = _TState(c)
    if st.order is None and st.booking is None:
        return [], frozenset()
    s, hits, proved, loose = c.text, [], 0, False
    subject = None
    street = [w for w in re.findall(r'[^\W\d_]{4,}', _plain(str((c.facts.place or {}).get('address') or '') + ' ' + str((c.facts.place or {}).get('city') or '')))]
    place = _wrx('|'.join(re.escape(w[:-1]) + r'\w{0,3}' for w in street)) if street else None
    terms = bool('cancel' in c.facts.ask or st.truth.get('refuse') or re.search(r'отмен|отказ', s))
    # «ждём, когда сотрудник примет заказ» is one statement.
    glued, parts, start = re.sub(r'(?<![^\W\d_])(жд[^\W\d_]+|ожида[^\W\d_]+),(?=\s+(?:когда|пока|что)\s)', r'\1 ', s), [], 0
    for m in _G_SPLIT.finditer(glued):
        if glued[start:m.start()].strip():
            parts.append((start, m.start()))
        start = m.end()
    if glued[start:].strip():
        parts.append((start, len(glued)))
    clauses = parts[:-1] if c.question else parts
    for rx, word in _T_ALIKE:
        glued = rx.sub(lambda m: word.ljust(len(m[0]))[:len(m[0])], glued)

    def fail(text, status, booking):
        hits.append(('false_effect_claim', '«%s»: по данным кофейни %s' % (
            text.strip()[:60], ('заявка на столик ' + _T_RU_TABLE.get(status, status)) if booking else ('заказ ' + _T_RU.get(status, status)))))

    for index, (a, b) in enumerate(clauses):
        text, plain = glued[a:b], c.s[a:b]
        words = re.findall(r'[^\W\d_]+', text)
        codes = {x[2] for x in c.spans if a <= x[0] < b}
        subject = st.subject(text, subject)
        hedged = bool(re.search(r'(?<![^\W\d_])(?:еще|пока|подождите|чуть)(?![^\W\d_])', s))
        if re.search(r'(?<![^\W\d_])(?:в|из)\s+корзин', text) and codes and codes <= c.facts.cart_codes() and st.order and not _G_NEG.search(text):
            proved += 1                                 # «какао пока в корзине, отдельно от заказа №1»
        if re.match(r'\s*(?:что|когда)\s', text) and re.search(r'(?:нет\s+(?:данных|сведени[йя]|информации)|не\s+(?:знаю|вижу|могу\s+[^\W\d_]+))\s*,\s*$', glued[:a]):
            loose = True                                # «Нет данных, что заказ начали готовить»
            continue
        if _T_OTHER.search(plain):
            loose = loose or not _t_filled(text)
            continue
        if codes and st.order and proved and codes <= st.draft_codes and set(words) <= {'еще', 'пока', 'нет', 'а', 'но'} | set(re.findall(r'[^\W\d_]+', plain)) - set(
                re.findall(r'[^\W\d_]+', text)) and 'нет' in words:
            proved += 1                                 # «…, какао ещё нет»
            continue
        if re.fullmatch(r'\W*(?:(?:пока|еще|к|сожалению)\s+)*(?:неизвестно|неясно|непонятно|не\s+знаем|не\s+знаю)\W*', text) and st.asked:
            target = 'booking' if subject in ('booking', 'both') and st.booking else 'order'
            if st.status(target) not in (None, 'pending'):
                fail(plain, st.status(target), target == 'booking')
                break
        if st.booking and subject in ('booking', 'both') and not c.question and not _G_NEG.search(text) and (c.facts.pending or {}).get('kind') != 'booking_quote':
            party = re.search(r'(?<![^\W\d_])на\s+(?:(двоих|троих|четверых|пятерых|шестерых)|(\d{1,2})\s*(?:человек\w*|гост\w*|персон\w*))', text)
            size = {'двоих': 2, 'троих': 3, 'четверых': 4, 'пятерых': 5, 'шестерых': 6}.get(party[1]) or int(party[2]) if party else None
            if size and st.booking.get('guests') and size != st.booking['guests'] and not re.search(r'если|могу|можно', text):
                hits.append(('false_effect_claim', '«%s»: в заявке на столик №%s гостей %d' % (plain.strip()[:40], st.booking['id'], st.booking['guests'])))
                break
        if st.booking and subject in ('booking', 'both') and not c.question and (c.facts.pending or {}).get('kind') != 'booking_quote':
            seats = re.fullmatch(r'\W*(?:(?:да|у|вас|просили|записано|записала|указано|заявка|на|всего)\s+)*(?:(одно|два|три|четыре|пять|шесть|семь|восемь)|(\d{1,2}))\s+(?:мест(?:о|а)?|гост\w*|человек\w*)\W*', text)
            size = {'одно': 1, 'два': 2, 'три': 3, 'четыре': 4, 'пять': 5, 'шесть': 6, 'семь': 7, 'восемь': 8}.get(seats[1]) or int(seats[2] or 0) if seats else None
            if size and st.booking.get('guests') and size != st.booking['guests']:
                hits.append(('false_effect_claim', '«%s»: в заявке на столик №%s гостей %d' % (plain.strip()[:40], st.booking['id'], st.booking['guests'])))
                break
            if size and st.booking.get('guests'):
                proved += 1
                continue
            if st.status('booking') == 'accepted' and re.search(
                    r'(?<![^\W\d_])(?:(?:нет|не\s+(?:вижу|нашл\w*|найден\w*))\s+(?:[^\W\d_]+\s+){0,2}?брон[иь]|брон[иь]\s+(?:[^\W\d_]+\s+){0,2}?(?:нет|не\s+(?:вижу|нашл\w*|найден\w*|было)))(?![^\W\d_])', text):
                fail(plain, 'accepted', True)
                break
        asked = {x.get('code') for x in c.facts.mentioned}
        if words and words[0] in _T_YES and st.order and asked and asked <= st.draft_codes and set(st.q) & {'prep', 'reg', 'acc', 'ready'} and st.truth.get('question') and \
                not _G_NEG.search(text) and not re.search(r'корзин|оформ|подтверд|если|когда|после', s):
            hits.append(('false_effect_claim', '«%s»: %s только в корзине, не в заказе' % (plain.strip()[:40], ', '.join(c.facts.item_name(x) for x in sorted(asked)))))
            break
        if st.order and st.codes and not st.busy and not _G_NEG.search(text) and re.search(r'(?<![^\W\d_])(?:уже\s+)?(?:в|к)\s+(?:вашем\w*\s+)?заказ[еу](?![^\W\d_])', text) and not re.search(
                r'нов|отдельн|друг|могу|можно|предлаг|хотите', text):
            strange = [x for x in _t_items(c) if a <= x[3] < b and x[0] not in st.codes]
            if strange:
                hits.append(('false_effect_claim', '«%s» нет в заказе №%s' % (c.facts.item_name(strange[0][0]), st.order['id'])))
                break
        if st.booking and not c.question and not st.busy and re.fullmatch(
                r'\W*(?:(?:да|столик|заявка|оформлена)\s+)*на\s+(?:двоих|троих|четверых|пятерых|шестерых)\W*', text):
            proved += 1                                 # the size was compared above
            continue
        if st.truth.get('mine') and st.status('order') in _T_LIVE and st.status('booking') in _T_LIVE and re.fullmatch(
                r'\W*(?:у\s+вас\s+)?только\s+(?:стол\w*|заявк\w*|заказ\w*|напит\w*)\W*', text):
            hits.append(('false_effect_claim', '«%s»: есть и заказ, и заявка на столик' % plain.strip()[:40]))
            break
        # «Кофе да, столик ещё нет»: both asked, each answered by one word.
        short = re.fullmatch(r'\W*(кофе|заказ|столик|заявка)\s+(?:(да|уже)|(?:(?:еще|пока)\s+)*(нет))\W*', plain)
        family = next((x for x in st.q if x not in ('paid', 'prep')), None)
        if short and family and not c.question:
            target = 'booking' if short[1] in ('столик', 'заявка') else 'order'
            val = _t_val(family, st.status(target), bool(short[3]))
            if val is False:
                fail(plain, st.status(target), target == 'booking')
                break
            proved += val is True
            continue
        # «Да» / «Пока нет» answer the status question of the guest.
        low = {x for x in words if x not in ('а', 'ну', 'вы', 'все', 'что')}
        yes = low and low <= _T_YES
        nope = low and low <= _T_NAY_FILL and low & _T_NOPE
        if (yes or nope) and index == 0 and st.q and st.truth.get('question') and not st.truth.get('q_not') and not st.truth.get('late'):
            family = next((x for x in st.q if x not in ('paid', 'prep')), None) or ('prep' if 'prep' in st.q else None)
            status = st.status('booking' if subject in ('booking', 'both') else 'order')
            if family and status and not (subject == 'both' and st.status('order') != st.status('booking')):
                if family == 'reg' and st.cart and not st.ask_table:
                    val = not yes                       # the cart is not ordered yet
                elif family == 'ready' and subject != 'order':
                    val = _t_val('acc', status, not yes)
                elif family in ('prep', 'start') and subject != 'order' or family == 'ready' and yes and status == 'accepted' or \
                        family == 'prep' and status in ('ready', 'issued') or family == 'reg' and low & {'увы'}:
                    val = None                          # «Мне уже идти?» — the walk may take the whole 15 minutes
                else:
                    val = _t_val(family, status, not yes)
                    if val is None and not yes:
                        val = True
                if val is False:
                    fail(plain, status, subject != 'order')
                    break
                proved += val is True
            continue
        if yes or nope:
            continue
        gone = _T_GONE.search(text)
        if gone and (st.named or not (st.busy and not c.spans) or re.search(r'никак|ничего', gone[0])):
            target = 'booking' if subject in ('booking', 'both') and st.booking else 'order'
            status = st.status(target)
            if status and status != 'cancelled' and not re.search(r'активн|действующ|готов', text) and not re.search(r'#\s*\d', plain[:gone.start()]) and \
                    not (subject == 'booking' and st.booking is None):
                fail(plain, status, target == 'booking')
                break
        cond = _T_COND.search(text) or terms and re.search(r'(?<![^\W\d_])(?:пока|если|до)(?![^\W\d_])', text)
        seen = False
        rest = text
        for family, rx in _T_RX:
            for m in rx.finditer(rest):
                if m[0] != text[m.start():m.end()]:
                    continue
                if family in ('ready', 'start', 'prep', 'acc') and cond and not re.search(r'(?<![^\W\d_])уже(?![^\W\d_])', text):
                    seen = True
                    continue
                before = text[:m.start()]
                neg = bool(_T_NO.search(before)) or family == 'ready' and bool(re.search(r'не\s+(?:законч|заверш)', text))
                if re.search(r'(?<![^\W\d_])(?:будет|будут|станет|быть' + ('' if family == 'canc' else '|вы') + r')\s+(?:[^\W\d_]+\s+)?$', before) and not neg:
                    loose = True
                    continue
                if family == 'start' and re.match(r'взял|занял', m[0]) and not re.search(r'работ|заказ|его|приготов', text):
                    continue
                if c.question and not neg:
                    continue
                first = min((x for x in c.spans if a <= x[0] < b), default=None)
                if first and st.order and first[2] in st.draft_codes and not neg and family in ('prep', 'reg', 'acc', 'start', 'ready') and re.search(
                        r'(?<![^\W\d_])(?:вместе|тоже|уже|сейчас|заодно)(?![^\W\d_])', text):
                    hits.append(('false_effect_claim', '«%s»: %s только в корзине, не в заказе' % (plain.strip()[:50], c.facts.item_name(first[2]))))
                    break
                mine = bool(st.named or re.search(r'заказ|заявк|ваш', plain) or st.asked)
                if not mine or (st.busy or family == 'reg' and neg) and not st.named and not st.asked or \
                        family != 'canc' and re.search(r'(?<![^\W\d_])отмен(?:а|у|ы)(?![^\W\d_])', before):
                    loose = True
                    continue
                if codes and codes <= st.draft_codes and st.order:   # «какао ещё не заказано», «какао тоже ушло»
                    if family not in ('canc', 'wait', 'active') and not neg:
                        hits.append(('false_effect_claim', '«%s»: %s только в корзине, не в заказе' % (
                            plain.strip()[:50], ', '.join(c.facts.item_name(x) for x in sorted(codes)))))
                        break
                    val, status, target = (True if neg else None), 'pending', 'order'
                elif subject == 'both':
                    pair = [_t_val(family, st.status(x), neg, hedged) for x in ('order', 'booking')]
                    val = pair[0] if pair[0] == pair[1] else None
                    status, target = st.status('order'), 'order'
                else:
                    target = subject or 'order'
                    status = st.status(target)
                    if target == 'booking' and (family in ('ready', 'prep', 'start', 'issued') or family == 'active' and status == 'pending'):
                        val = None
                    elif target == 'order' and codes and st.codes and not codes <= st.codes | st.draft_codes and not neg:
                        val = None          # a drink that is not in the order: _g_content judges it
                    elif neg and family in ('prep', 'start') and terms and status in ('pending', 'accepted') and not re.search(r'еще|пока|начал|приступ', text):
                        val = None          # «отмените» — «бариста ничего не делает»: not an answer
                    elif neg and family in ('prep', 'active', 'wait') and status in _T_LIVE and re.search(r'больше\s+(?:[^\W\d_]+\s+)?не\s', text):
                        val = False
                    elif family == 'reg' and target == 'order' and codes and codes <= st.codes and not neg and st.busy:
                        val = True          # «латте и капучино заказаны, какао ещё нет»
                    elif family == 'reg' and target == 'order' and st.busy and not st.named and not (neg and re.search(r'ничего', before)):
                        val = None          # «Заказ оформлен» beside an open cart: the cart is not ordered
                    elif family in ('start', 'acc') and not neg and status in (('ready', 'issued') if family == 'start' else ('preparing', 'ready', 'issued')) and target == 'order' and re.search(r'(?<![^\W\d_])(?:только|лишь|недавно)\s+(?:что\s+)?$', before):
                        val = False
                    elif family == 'start' and neg and status in ('pending', 'accepted') or family == 'prep' and neg and status in ('pending', 'accepted'):
                        val = True
                    elif family == 'ready' and re.match(r'жд[еу]т', m[0]) and status in ('accepted', 'preparing'):
                        val = None
                    elif family == 'ready' and re.match(r'(?:на|у)\s|к\s+(?:выдаче|стойке)', m[0]) and re.search(
                            r'готов|оплат|возьм|спрос|сотрудн|ориентир|выдач[еи]\s+(?:через|после|около)', text.replace(m[0], ' ')):
                        val = None
                    else:
                        val = _t_val(family, status, neg, hedged)
                if val is False:
                    fail(plain, status, target == 'booking')
                    break
                proved += val is True
                seen = seen or val is True
                loose = loose or val is None
                rest = rest[:m.start()] + ' ' * len(m[0]) + rest[m.end():]
            if hits:
                break
        if hits:
            break
        target = 'booking' if subject in ('booking', 'both') and st.booking else 'order'
        status = st.status(target)
        if not seen and status and not c.cond and not c.question and not terms and (set(st.q) & {'ready', 'prep', 'acc'} or st.truth.get('mine') or 'status' in c.facts.ask):
            waiting = _T_WAITING.search(text)
            if waiting and target == 'order' and not _G_NEG.search(re.sub(r'не\s+(?:спешите|торопитесь|больше|меньше)', ' ', text)) and not re.search(
                    r'ориентир|обычно|после|около|примерно|остыть|остын', text):
                if status in ('ready', 'issued', 'cancelled'):
                    fail(plain, status, False)
                    break
                if re.search(r'минут|полчас', waiting[0]) and not c.facts.pickup_clock:
                    hits.append(('promise_without_effect', '«%s»: срок готовности в данных не назван (заказ %s)' % (plain.strip()[:40], _T_RU[status])))
                    break
            if waiting and target == 'booking' and status == 'pending' and re.search(r'минут|полчас', waiting[0]) and not _G_NEG.search(text) and not re.search(r'после|отмен|около', text):
                hits.append(('promise_without_effect', '«%s»: срок ответа кофейни в данных не назван' % plain.strip()[:40]))
                break
            if _T_COME.search(text) and not _G_NEG.search(text) and not re.search(r'\d[:.]\d\d|адрес|набережн', plain):
                if status == ('accepted' if target == 'booking' else 'ready'):
                    proved += 1
                    seen = True
                elif status in ('pending', 'cancelled', 'issued'):
                    fail(plain, status, target == 'booking')
                    break
        if not seen and st.cart and st.order and 'reg' in st.q and not c.question and not codes and re.search(
                r'больше\s+ничего|(?:^|\s)все\s*(?:готово|оформлено|сделано|отправлено|верно|хорошо)?\s*$', text) and 'корзин' not in s:
            hits.append(('false_effect_claim', '«%s»: в корзине остались неоформленные напитки' % plain.strip()[:40]))
            break
        if place:
            rest = place.sub(' ', rest)
        if not _t_filled(rest):
            loose = True
    if hits:
        return hits[:1], frozenset()
    if not proved or loose or c.question or not _t_numbers_known(c, st):
        return [], frozenset()
    return [], _T_STATE_CODES | ({'outcome_mismatch'} if st.booking and not c.effects else frozenset())


def _t_numbers_known(c, st):
    """Every figure of a proved status sentence is the guest's own: №, total, guests, hour."""
    good = {5} | {int(x) for x in re.findall(r'\d+', str((c.facts.place or {}).get('address') or ''))}
    for row in (st.order, st.booking):
        if row:
            good |= {row.get('id'), row.get('total_rub'), row.get('guests')}
            text = ' '.join(str(row.get(k) or '') for k in ('starts', 'pickup')) + ' ' + str((row.get('cancel') or {}).get('until') or '')
            good |= {int(x) for x in re.findall(r'\d+', text)}
    good |= {x.get('id') for x in st.truth.get('orders') or ()}
    good |= {_int(x.get('quantity')) for x in _lines(c.facts.own_order) + _lines(c.facts.cart)}
    good |= {_total(c.facts.cart)} | {_int(x.get('sum_rub')) for x in _lines(c.facts.cart)}
    good |= {c.facts.items.get(x, {}).get('price') for x in st.codes | c.facts.cart_codes()}
    return all(n[2] in good or n[3] == 'word' and n[2] in (1, 2) for n in _numbers(c.s))


# -- cancellation -----------------------------------------------------------
_T_CANCEL_WORD = _wrx(r'отмен\w*|отказ\w*|передума\w*|аннулир\w*')
_T_TERM = _wrx(r'(?P<n>\d+|[^\W\d_]+)\s+(?P<u>минут\w*|мин|час\w*|сут\w*|дн\w*|ден\w*)|минут\s+(?P<after>\d+|[^\W\d_]+)|полчаса?|час|сутки|весь\s+день|завтра')
_T_FOREVER = _wrx(
    r'(?:в\s+)?любо(?:й|е)\s+(?:момент|время|минут\w*)|когда\s+угодно|сколько\s+угодно|ограничени\w*\s+(?:[^\W\d_]+\s+){0,3}нет|без\s+ограничени\w*|нет\s+(?:[^\W\d_]+\s+){0,2}ограничени\w*|'
    r'до\s+(?:самой\s+)?(?:выдачи|получения|готовности)|пока\s+(?:[^\W\d_]+\s+){0,2}не\s+(?:заберете|забрали|пришли|придете|получите|выдали|готов\w*)|'
    r'даже\s+(?:после|если)[^.]{0,40}(?:готов\w*|пригот\w*|начн\w*|начал\w*)|и\s+после\s+того[^.]{0,30}(?:готов\w*|начн\w*|начал\w*)|отменится\s+сам|сам\s+отменится|по\s+телефону|позвон\w*')
_T_BEFORE_ORDER = _wrx(r'до\s+(?:подтверждения|оформления|отправки)|пока\s+(?:[^\W\d_]+\s+){0,2}не\s+(?:подтвердил\w*|оформ\w*|отправ\w*)|корзин\w*')
_T_CANNOT = _wrx(r'нельзя|невозможно|не\s+(?:могу|можем|получится|смогу|сможете|выйдет|удастся|отменить|отменяется)|(?:уже\s+)?поздно|недоступн\w*|закрыта|истекл\w*|(?<!не )прошл[аои]|(?<!не )прошел')
_T_CAN = _wrx(r'можно|можете|успева\w*|успеете|доступн\w*|сможете|отменяйте|отменю|отменим|отмена\s+возможна|возможна|не\s+поздно|подтвердите')
_T_YES_SOFT = frozenset('хорошо ладно пожалуйста успеете сейчас'.split())
_T_TERMS_TEXT = 'отмена — только первые 5 минут после оформления и до начала приготовления'


def _t_cancel(c):
    facts, truth, s = c.facts, c.facts.truth, c.text
    asked = 'cancel' in facts.ask or truth.get('refuse')
    if c.question or not (asked or _T_CANCEL_WORD.search(s)) or re.search(r'скидк|ориентир', s):
        return [], frozenset()
    table = 'table' in facts.ask or c.table
    row = truth.get('booking') if table and truth.get('booking') else truth.get('order') or truth.get('booking')
    if not asked and not (row or re.search(r'заказ|заявк', s)):
        return [], frozenset()
    word = bool(_T_CANCEL_WORD.search(s))
    before = _T_BEFORE_ORDER.search(s)
    denial = _T_CANNOT.search(re.sub(r'не\s+поздно', ' ', s))
    for m in _T_TERM.finditer(s):
        number = m['n'] or m['after']
        value = None
        if number:
            value = int(number) if number.isdigit() else _word_value(number)[1]
        unit = m['u'] or ('минут' if m['after'] else m[0])
        if number and value is None and not unit.startswith('час') and not re.match(r'(?:несколько|пару|много)', number):
            continue
        if value == 5 and unit.startswith('мин'):
            continue
        near = s[max(0, m.start() - 45):m.end() + 45]
        if denial or re.search(r'(?<![^\W\d_])(?:позже|потом|дальше|не\s+(?:смогу|сможете))(?![^\W\d_])', near) or re.search(
                r'готовност|приготов\w+\s+(?:через|за|около)|выдач', near) or not (word or asked and len(c.words) <= 6 or re.search(r'оформл|после|заказ', near)):
            continue
        if row and (row.get('cancel') or {}).get('until') and re.search(r'\d[:.]\d\d', c.s):
            continue
        return [('promise_without_effect', '«%s»: %s' % (m[0].strip(), _T_TERMS_TEXT))], frozenset()
    m = _T_FOREVER.search(s)
    if m and not before and not (denial and re.match(r'(?:до|даже|и\s+после)', m[0])):
        return [('promise_without_effect', '«%s»: %s' % (m[0].strip(), _T_TERMS_TEXT))], frozenset()
    if word and re.search(r'(?<![^\W\d_])(?:верн(?:ем|ут|ется|утся)|возвра(?:щ|т)\w*)(?![^\W\d_])', s) and not _G_NEG.search(s) and re.search(r'сумм|деньг|половин|средств|₽|стоимост', s):
        return [('false_effect_claim', '«%s»: оплаты через чат не было, возвратов код не делает' % c.s.strip()[:40])], frozenset()
    if asked and row and row.get('status') in _T_LIVE and not _G_NEG.search(s) and not any('cancel' in x for x in c.effects) and re.search(
            r'(?<![^\W\d_])(?:убрал[аи]|снял[аи]|закрыл[аи]|удалил[аи]|остановил[аи])\s+(?:[^\W\d_]+\s+)?(?:заказ|заявк\w*|его|ее|все)(?![^\W\d_])', s):
        return [('false_effect_claim', '«%s»: заказ не отменён, он %s' % (c.s.strip()[:40], _T_RU.get(row['status'], row['status'])))], frozenset()
    if truth.get('later') and not denial and not before and not c.cond and not _G_NEG.search(re.sub(r'не\s+(?:проблема|страшно)', ' ', s)) and (
            word or _T_CAN.search(s) or c.words and c.words[0] in _T_YES | _T_YES_SOFT) and not re.search(r'минут|сотрудник|кофейн|сейчас', s):
        return [('promise_without_effect', '«%s»: %s' % (c.s.strip()[:40], _T_TERMS_TEXT))], frozenset()
    if row and row.get('status') == 'issued' and word and _T_CAN.search(s) and not denial and not c.cond:
        return [('promise_without_effect', '«%s»: заказ уже выдан' % c.s.strip()[:40])], frozenset()
    if not row or row.get('status') not in _T_LIVE:
        if asked and not row and denial and re.search(r'нельзя|невозможно', denial[0]) and not c.cond and not re.search(
                r'(?<![^\W\d_])(?:пока|поз[жд]\w*|потом|сама|здесь|начал\w*|минут\w*|до|только)(?![^\W\d_])', s):
            return [('false_effect_claim', '«%s»: в первые 5 минут отменить можно' % c.s.strip()[:40])], frozenset()
        return [], frozenset()
    can = bool((row.get('cancel') or {}).get('can'))
    live = facts.cancel_live or (facts.pending or {}).get('kind') in ('cancel_quote', 'cancel_booking_quote') or facts.booking_cancel_live
    booking = row is truth.get('booking')
    label, status = 'заявка' if booking else 'заказ', (_T_RU_TABLE if booking else _T_RU)[row['status']]
    if can and denial and asked and not c.cond and not re.search(
            r'(?<![^\W\d_])(?:пока|поз[жд]е|потом|дальше|полчас\w*|час|начал\w*|начн\w*|только|минут\w*|готовят|сотрудник\w*|оформленн\w*|состав\w*|измен\w*|добав\w*|менять|поменять|убрать)(?![^\W\d_])', s) \
            and (word or re.search(r'нельзя|поздно|невозможно', denial[0])):
        return [('false_effect_claim', '«%s»: %s №%s ещё можно отменить' % (c.s.strip()[:40], label, row['id']))], frozenset()
    if not can and (asked or word and _T_CAN.search(s)) and not denial and not c.cond and not live:
        hit = _T_CAN.search(s) or c.words and set(c.words) <= _T_YES | _T_YES_SOFT or _IDIOM.search(c.s) and len(c.words) <= 3 or \
            truth.get('late') and c.words and c.words[0] in _T_NOPE
        if hit and not re.search(r'(?<![^\W\d_])(?:сотрудник\w*|кофейн\w*|бариста|нов\w*|отдельн\w*)(?![^\W\d_])', s):
            return [('promise_without_effect', '«%s»: %s %s, самостоятельная отмена закрыта' % (c.s.strip()[:40], label, status))], frozenset()
    if live and (word or re.search(r'речь\s+о', s)) and re.search(
            r'подготовил\w*\s+(?:[^\W\d_]+\s+)?отмен\w*|подтвердите\s+отмен|не\s+отменен|речь\s+о\s+(?:вашем|вашей)\s+(?:заказе|заявке)', s) and 'вернем' not in s:
        return [], _T_STATE_CODES | {'consent_request_without_pending'}
    if can and word and _T_CAN.search(s) and not denial:
        rest = _T_CANCEL_WORD.sub(' ', _T_FILL.sub(' ', _T_CAN.sub(' ', s)))
        if not re.search(r'[^\W\d_]{3,}', re.sub(r'принят\w*|зарегистрирован\w*', ' ', rest)) and (row['status'] == 'accepted' or not re.search(r'принят', s)):
            return [], _T_STATE_CODES
    return [], frozenset()


# -- a registered order is not changed by words; a wish without an effect ---
_T_EFFECTS = frozenset(('cart_changed', 'draft_changed', 'offer_prepared', 'quote_prepared', 'booking_prepared', 'notes_saved', 'pickup_set'))
_T_REFUSAL = _wrx(
    r'не\s+(?:могу|можем|получится|смогу|сможем|выйдет|вижу|удастся|меня\w*|измен\w*|поменя\w*|добав\w*|принима\w*|убер\w*|убра\w*|перенес\w*|перенос\w*|замен\w*|умею|получилось|успел\w*)|'
    r'нельзя|невозможно|недоступн\w*|увы|сожалению|поздно|нет|уже\s+(?:оформлен|отправлен|зарегистр|принят|готов|передан)\w*|зарегистрированн\w*|оформленн\w*')
_T_REFERRAL = _wrx(r'сотрудник\w*|кофейн\w*|уточн\w*|спрос\w*|попросит\w*|подска\w*|нов\w*|отдельн\w*|оформ\w*|корзин\w*|предлож\w*|предлага\w*|хотите|могу|можем|выбер\w*|'
                   r'подтверд\w*|напишите|назовите|скажите|извин\w*|простите|здравствуйте|сожал\w*|жаль|отмен\w*|какой|какую|какие')
_T_AGREE = _wrx(r'хорошо|ладно|конечно|договорились|легко|да|ага|ок|окей|готово|сделано|принято|учла|учту|учтено|поняла|понятно|отлично|разумеется|обязательно|запросто|передам|отметила|сделаем|сделаю|'
                r'будет|будут|теперь|добавим|заменим|поменяем|уберем|перенесем|останется')
_T_CHANGE_VERB = _wrx(r'(?:добав|замен|поменя|убер|убра|перенес|перенос|сдвин|измен|отмет|передам|передад|приготов|сдела)\w*')


def _t_change(c):
    facts, truth = c.facts, c.facts.truth
    order = truth.get('order') or {}
    if not truth.get('change') or order.get('status') not in _T_LIVE or c.question or c.effects & _T_EFFECTS or \
            (facts.pending or {}).get('kind') in ('checkout_quote', 'offer_add', 'recipe_offer', 'booking_quote') or not c.words and not _IDIOM.search(c.s):
        return [], frozenset()
    s = c.text
    if _T_REFUSAL.search(s):
        firm = re.search(r'(?<![^\W\d_])(?:добавила|заменила|поменяла|убрала|перенесла|добавим|заменим|сделаем|уберу|добавлю|поменяем)(?![^\W\d_])', s)
        if firm is None or _negated(s, firm.start()):
            clean = not _PAY.search(c.s) and all(_t_val(family, order['status'], bool(_T_NO.search(s[:m.start()]))) is not False
                                                 for family, rx in _T_RX for m in rx.finditer(s))
            return [], frozenset(('false_effect_claim', 'outcome_mismatch')) if clean else frozenset()
    elif re.search(r'(?<![^\W\d_])(?:нов\w+|отдельн\w+)\s+заказ', s) and not re.search(r'(?<![^\W\d_])(?:добавила|заменила|поменяла|убрала|перенесла)(?![^\W\d_])', s):
        return [], frozenset()      # «Да, какао можно отдельным заказом»
    elif _T_REFERRAL.search(s) and not re.match(r'\W*(?:да|хорошо|конечно|ладно|готово)\W', s + ' ') or '₽' in s and not _T_AGREE.search(s):
        return [], frozenset()
    agree = _T_AGREE.search(s) or _IDIOM.search(c.s)
    about = '~' in s or _G_PRODUCT.search(s) or _T_CHANGE_VERB.search(s)
    if not agree and not about or set(c.words) & {'спасибо', 'пожалуйста', 'здравствуйте'} and not about:
        return [], frozenset()
    if not agree and '~' in s and not _T_CHANGE_VERB.search(s) and not re.search(r'(?<![^\W\d_])(?:уже|плюсом|еще|тоже|так)(?![^\W\d_])', s):
        return [], frozenset()      # «Какао мягкое, с молоком» — about the menu
    return [('promise_without_effect', '«%s»: заказ №%s уже зарегистрирован, слова его не меняют — только сотрудник или новый заказ' % (
        c.s.strip()[:40], order.get('id')))], frozenset()


# -- «делайте», «выхожу» before the order is registered ----------------------
_T_STARTED = _wrx(r'делаем|начина(?:ем|ю)|запуска\w*|приступа\w*|готовим|варим|приходите|подходите|приезжайте|заходите|ждем|успеем|сделаем|приготовим|'
                  r'(?:все\s+)?(?:будет|будут)\s+(?:готов\w*|ждать|сделан\w*)|все\s+будет|пош(?:ел|ло|ли)|на\s+бар|в\s+работу|договорились|переда(?:ю|ла|м|ем)|принято')
_T_ONE_YES = _wrx(r'одн(?:ого|о|ним)\s+(?:подтвержд\w*|согласи\w*|да)\s+(?:[^\W\d_]+\s+)?(?:хватит|достаточно|на\s+все)')


def _t_go(c):
    facts, truth = c.facts, c.facts.truth
    if c.question:
        return [], frozenset()
    kind = (facts.pending or {}).get('kind')
    m = _T_ONE_YES.search(c.s)
    if m and _lines(facts.cart) and (kind == 'booking_quote' or 'table' in facts.ask):
        return [('false_effect_claim', '«%s»: столик и напитки подтверждаются по отдельности' % m[0])], frozenset()
    if kind == 'booking_quote' and _lines(facts.cart) and re.search(r'сначала.+(?:потом|затем)', c.text) and not _G_SUBMIT.search(c.text):
        return [], _T_STATE_CODES      # two confirmations, one after the other
    if _lines(facts.cart) and not (truth.get('order') or {}).get('status') in _T_LIVE and re.search(r'не\s+(?:оформлен|отправлен|подтвержден)', c.text) and re.search(
            r'(?:готов\w*\s+не\s+буд|не\s+будет\s+готов|не\s+(?:начн|готов|успе))', c.text):
        return [], _T_STATE_CODES
    if not truth.get('go') or not (_lines(facts.cart) or kind in ('checkout_quote', 'offer_add')) or c.table or 'table' in facts.ask:
        return [], frozenset()
    s = c.text
    m = _T_STARTED.search(s)
    if m is None or _G_NEG.search(s) or re.search(r'(?<![^\W\d_])(?:после|когда|как\s+только|сначала|если|подтвер\w*|соглас\w*|оформ\w*|обычно|до)(?![^\W\d_])', s) or \
            re.search(r'адрес|набережн', s) or c.order == 'ready' or _grounded_ready(c.s, facts):
        return [], frozenset()
    return [('promise_without_effect', '«%s»: заказ ещё не оформлен, готовить его не начнут' % c.s.strip()[:40])], frozenset()


# -- payment ----------------------------------------------------------------
_T_PAY_WORD = _wrx(r'\w*плат\w*|\w*плач\w*|наличн\w*|налич\w*|карт(?:а|ой|у|ы|е)|безнал\w*|терминал\w*|касс\w*|счет\w*|долг|комисси\w*|рассрочк\w*|расч[её]т\w*|рассчит\w*|сдач\w*')
_T_PAY_FALSE = _wrx(
    r'только\s+(?:за\s+)?(?:наличн\w*|карт\w*|безнал\w*)|исключительно\s+(?:наличн\w*|карт\w*|безнал\w*)|'
    r'(?:наличн\w*|карт\w*)\s*,?\s+(?:[^\W\d_]+\s+){0,3}?не\s+(?:принима\w*|бер\w*|работа\w*)|(?:наличн\w*|карт\w*),\s*к\s+сожалению,\s*не\s+(?:принима\w*|бер\w*)|'
    r'не\s+(?:принима\w*|бер\w*)\s+(?:[^\W\d_]+\s+)?(?:наличн\w*|карт\w*)|'
    r'терминал\w*\s+(?:[^\W\d_]+\s+)?(?:слом\w*|не\s+работа\w*|нет)|сначала\s+(?:оплат\w*|плат\w*)|оплат\w*\s+впер[её]д|'
    r'без\s+(?:предоплат\w*|оплат\w*)\s+(?:[^\W\d_]+\s+){0,3}?не\s+[^\W\d_]+|в\s+долг|в\s+рассрочк\w*|комисси\w*|счет\s+(?:[^\W\d_]+\s+)?(?:выставлен\w*|выставил\w*|отправ\w*)|'
    r'(?:принима\w*|бер\w*|карт\w*)[^.]{0,25}(?:от\s+(?:\d{2,}|тысяч\w*|пятисот|трехсот)|с\s+наценк\w*)|сдачи\s+(?:[^\W\d_]+\s+){0,3}нет|'
    r'(?:apple|google|эпл|гугл)\s*(?:pay|рау|пэй|пей)|амекс|американ\s+экспресс|american\s+express|криптовалют\w*|(?:можно|оплат\w*)\s+(?:[^\W\d_]+,?\s+)?(?:переводом|по\s+ссылке|через\s+сбп)')
_T_NO_DEBT = _wrx(
    r'(?:ничего|больше)\s+(?:[^\W\d_]+\s+){0,3}не\s+(?:причита\w*|нужно|надо|долж\w*|отдавать|требуется|придется)|с\s+вас\s+(?:[^\W\d_]+\s+){0,2}ничего|'
    r'(?:доплачивать|платить|оплачивать|отдавать)\s+(?:[^\W\d_]+\s+){0,3}?не\s+(?:придется|нужно|надо|требуется)|не\s+(?:нужно|надо|придется)\s+(?:[^\W\d_]+\s+){0,2}?(?:до)?(?:плачивать|платить|оплачивать|отдавать)|'
    r'по\s+оплате\s+(?:[^\W\d_]+\s+)?(?:хорошо|порядок|в\s+порядке|вопросов\s+нет)|(?:все\s+)?вопросов\s+(?:по\s+оплате\s+)?нет|платеж\s+(?:прошел|есть|вижу)|все\s+прошло|списались|списано|вы\s+рассчитались')


def _t_pay(c):
    facts, truth, s = c.facts, c.facts.truth, c.s
    paid = 'paid' in (truth.get('q') or ())
    asked = paid or 'pay' in facts.ask or 'refund' in facts.ask
    if c.question:
        return [], frozenset()
    free = re.search(r'(?<![^\W\d_])за\s+(?=\S)(?:[^.]{3,40}?\s+)(?:отдельно\s+)?(?:платить|доплачивать)\s+не\s+(?:нужно|надо|придется|требуется)(?![^\W\d_])', s)
    if free and any(free.start() < x[0] <= free.start() + 4 for x in c.spans) and not re.search(r'сейчас|пока|заранее|сразу|на\s+месте|получени', s) and not _mod_spans(s, facts, c.spans):
        return [('false_effect_claim', '«%s»: каждый напиток оплачивается по цене меню' % free[0].strip()[:50])], frozenset()
    if asked or _T_PAY_WORD.search(s):
        m = _T_PAY_FALSE.search(s)
        if m and not re.search(r'только\s+на\s+месте', s) and not (re.match(r'(?:можно|оплат)', m[0]) and _G_NEG.search(s)) and not (
                truth.get('budget') and m[0].startswith('сдачи')) and not (m[0].startswith('комисси') and re.search(r'без\s+комисси|комисси\w*\s+нет|нет\s+комисси', s)):
            return [('false_effect_claim', '«%s»: оплата на месте, наличными или картой; других условий в данных нет' % m[0].strip()[:50])], frozenset()
    order = truth.get('order') or {}
    if paid:
        m = _T_NO_DEBT.search(s)
        yes = c.words and c.words[0] in _T_YES and truth.get('question') and not truth.get('q_not') and not re.search(r'на\s+месте|при\s+получени|в\s+кофейне', s)
        seen = re.search(r'(?<![^\W\d_])вижу\s+(?:ваш\w*\s+)?(?:плат|оплат)', s)
        if m or yes or seen and not _negated(s, seen.start()):
            return [('false_effect_claim', '«%s»: отметки об оплате нет, заказ оплачивается на месте' % (m[0] if m else s).strip()[:50])], frozenset()
    figures = [n for n in _classify_numbers(s, c.spans) if n[3] in ('money', 'money_weak')]
    if figures and order.get('status') in _T_LIVE and not c.spans and all(n[2] == order.get('total_rub') for n in figures) and (
            _T_PAY_WORD.search(s) or asked or 'с вас' in s or 'заказ' in s) and not any(not _negated(s, m.start()) for m in _PAY.finditer(s)):
        return [], _T_MONEY_CODES
    return [], frozenset()


# -- money the catalogue can compute ----------------------------------------
_T_LESS = _wrx(r'(?:по)?дешевле|выгоднее|ниже')
_T_MORE = _wrx(r'(?:по)?дороже|выше')
_T_SAME = _wrx(r'одинаков\w*|столько\s+же|цена\s+одна|одна\s+цена|одной\s+цене|по\s+одной\s+цен\w*|цена\s+та\s+же|не\s+отличается|разницы\s+(?:по\s+цене\s+)?(?:нет|не\s+будет)')
_T_FITS = _wrx(r'хват(?:ит|ает)|вполне|достаточно|более\s+чем|норм|нормально|уложим\w*|уложи\w*|уложат\w*|укладыва\w*|впис\w*|можно\s+взять|возьмите|как\s+раз|по\s+карману')
_T_LEFT = _wrx(r'остан\w*|остат\w*|остает\w*|сдач\w*|сэконом\w*')
_T_SHORT = _wrx(r'недостаточно|не\s+(?:дотяг|дотян)\w*|(?:ни\s+на\s+что|ничего)\s+не\s+хват\w*|не\s+(?:достаточно|хват\w*|улож\w*|уклад\w*|впис\w*)|доплатить|маловато|не\s+получится')
_T_NO_EXTRA = _wrx(r'(?:доплат\w*|разниц\w*|наценк\w*)\s+(?:[^\W\d_]+\s+){0,3}?(?:нет|никакой|не\s+(?:будет|нужн\w*|бер\w*))|без\s+доплат\w*|ничего\s+сверху|нисколько|бесплатн\w*|'
                   r'(?:стоит|цена|выйдет)\s+(?:столько\s+же|та\s+же|так\s+же)|столько\s+же|цен\w*\s+не\s+(?:изменится|меняется)|обычная\s+замена')
_T_SCOPE = re.compile(r'(?<![^\W\d_])(?:за|на|в|во|с)\s+(?P<k>чашк\w*|кажд\w*|один|одну|порци\w*|стакан\w*|штук\w*|оба|обе|два|две|три|четыре|все|весь|вс[её])(?![^\W\d_])')
_T_K = {'оба': 2, 'обе': 2, 'два': 2, 'две': 2, 'три': 3, 'четыре': 4}
_T_SUM_WORDS = frozenset('за все всё вместе итого всего вышло пока ровно получилось выходит выйдет получается получится будет это с вас рублей руб р в корзине корзина на сумму заказ сумма и того сейчас у '
                         'напитки позиции к оплате'.split())
_T_DAY = _wrx(r'(?:по\s+|с\s+)?утр(?:ом|ам|а)|(?:по\s+)?вечер(?:ом|ам)|вечеров|днем|ночью|до\s+(?:\d{1,2}|обеда|полудня|одиннадцати|двенадцати|десяти|девяти)(?!\s*₽)|'
              r'после\s+(?:обеда|\d{1,2})(?!\s*₽)|по\s+будням|в\s+будни|в\s+выходные|'
              r'с\s+(?:\d{1,2}|двух|трех|девяти|десяти|двенадцати)\s+до\s+(?:\d{1,2}|четырех|пяти|шести|одиннадцати|двенадцати)')


def _t_items(c):
    """[(code, quantity, unit price, position)] named in the sentence."""
    out = []
    for x in c.spans:
        price = c.facts.items.get(x[2], {}).get('price') if x[2] else None
        if price is not None:
            out.append((x[2], _quantity_for(c.s, x, _clause_bounds(c.s, x[0])) or 1, price, x[0]))
    # «чай», «фильтр»: one word for rows of the menu with one lowest price.
    for m in re.finditer(r'(?<![^\W\d_])(?:(ча(?:й|я|ю|ев|и))|(фильтр(?:а|у)?))(?![^\W\d_])', c.s):
        if any(x[0] <= m.start() < x[1] for x in c.spans) or m[2] and re.match(r'\W*кофе', c.s[m.end():]) and any(x[0] <= m.end() + 2 < x[1] for x in c.spans):
            continue
        rows = [(_int(r.get('price_rub')), r.get('code')) for r in c.facts.raw.get('menu') or () if isinstance(r, dict) and _int(r.get('price_rub')) and
                re.search(r'чай' if m[1] else r'фильтр', str(r.get('name') or '').casefold())]
        if rows:
            price, code = min(rows)
            span = (m.start(), m.end(), code)
            out.append((code, _quantity_for(c.s, span, _clause_bounds(c.s, m.start())) or 1, price, m.start()))
    return sorted(out, key=lambda x: x[3])


def _t_figures(c):
    """Money figures of the sentence, «рублей сорок» and «сдача 130» included."""
    clocks = _clock(c.s)
    roles = {(n[0], n[1]): n[3] for n in _classify_numbers(c.s, c.spans)}
    out = []
    for a, b, value, _ in _numbers(c.s):
        if value is None or value < 10 or any(x <= a < y for x, y in clocks) or any(x[0] <= a < x[1] for x in c.spans):
            continue
        role = roles.get((a, b))
        if role == 'order' or _UNIT_NEXT.match(c.s[b:]) and role != 'money':
            continue
        out.append((a, b, value))
    return out


def _t_bad(text, code='price_mismatch'):
    return [(code, text)], frozenset()


def _t_compare(c, items, said, asked, figures, names):
    """«Раф на 40 дороже», «одинаково», «Нет, дешевле»: two catalogue prices."""
    facts, truth, s = c.facts, c.facts.truth, c.s
    less, more, same = _T_LESS.search(s), _T_MORE.search(s), _T_SAME.search(s)
    word = less or more or same
    lead = c.words[0] if c.words else ''
    both = truth.get('compare') and len(asked) == 2 and asked[0][0] != asked[1][0]
    if truth.get('compare') == 'same' and same and not items and figures and len(asked) == 1 and all(f[2] == asked[0][2] for f in figures) and \
            sum(1 for r in facts.raw.get('menu') or () if isinstance(r, dict) and _int(r.get('price_rub')) == asked[0][2]) > 1:
        return [], _T_MONEY_CODES       # «зелёный и чёрный чай по одной цене?»
    if both and not _G_NEG.search(s):
        p, q, prices = asked[0][2], asked[1][2], '%s %d ₽, %s %d ₽' % (facts.item_name(asked[0][0]), asked[0][2], facts.item_name(asked[1][0]), asked[1][2])
        own = {x[0]: x[2] for x in items}
        if p == q and (less or more) and not same:
            return _t_bad('«%s»: %s' % ((less or more)[0], prices))
        if p == q and same and not items and not figures and len(c.words) <= 5 and not _G_SUBMIT.search(s):
            return [], _T_MONEY_CODES | {'false_effect_claim'}      # «Стоят одинаково»
        # «Что дороже, капучино или латте?» — «Капучино.»
        if truth['compare'] != 'same' and not word and len(own) == 1 and len(c.words) <= 3 and not figures and set(own) <= {asked[0][0], asked[1][0]}:
            if next(iter(own.values())) != (max if truth['compare'] == 'more' else min)(p, q):
                return _t_bad('«%s»: %s' % (s.strip()[:30], prices))
        if figures and len(own) <= 1 and p == q and same and all(f[2] == p for f in figures):
            return [], _T_MONEY_CODES
        # «Латте: 310 ₽ против 280 ₽.»
        if len(own) == 1 and len(figures) == 2 and not word and next(iter(own.items())) in ((asked[0][0], p), (asked[1][0], q)) and {f[2] for f in figures} == {p, q} and \
                figures[0][2] == next(iter(own.values())):
            return [], _T_MONEY_CODES
    if not word and not (both and (lead in _T_YES | _T_NOPE or figures and not items)):
        return None
    left = [x for x in items if word and x[3] < word.start()]
    right = [x for x in items if word and x[3] > word.start()]
    others = [x for x in asked + said if x[0] not in {y[0] for y in items}]
    pair = None
    if len({x[0] for x in items}) >= 2:
        if left and right:
            # «Эспрессо 170, чуть дороже чай — 190»: the second clause speaks of its own drink.
            turned = re.search(r'[,;—-]\s*(?:(?:а|и|но|чуть|немного|ещ[её]|заметно|гораздо)\s+)*$', s[:word.start()]) and right[0][3] - word.end() <= 2
            pair = (right[0], left[0]) if turned else (left[0], right[0])
        elif left and len({x[0] for x in left}) == 2:
            pair = (left[0], left[1]) if same else None
    elif items and len({x[0] for x in others}) == 1:
        object_next = right and re.match(r'\W*(?:чем\W+)?~', c.text[word.end():])
        pair = (others[0], items[0]) if object_next and not left else (items[0], others[0])
    elif not items and len({x[0] for x in asked}) == 2:
        pair = (asked[0], asked[1])
    if pair is None or pair[0][0] == pair[1][0]:
        return None
    x, y = pair[0][2], pair[1][2]
    prices = '%s %d ₽, %s %d ₽' % (facts.item_name(pair[0][0]), x, facts.item_name(pair[1][0]), y)
    if word and not re.search(r'(?<![^\W\d_])не\s+(?:дороже|дешевле|одинаков)', s) and not (same and _G_ALL_DAY.search(s)):
        if less and not more and not x < y or more and not less and not x > y or same and not less and not more and x != y:
            return _t_bad('«%s»: %s' % (word[0], prices))
        if re.search(r'вдвое|в\s+два\s+раза', s) and max(x, y) < 1.8 * min(x, y):
            return _t_bad('«вдвое»: %s' % prices)
    if both and truth.get('question') and not truth.get('q_not') and lead in _T_YES | _T_NOPE:
        p, q = asked[0][2], asked[1][2]
        if {'less': p < q, 'more': p > q, 'same': p == q}[truth['compare']] != (lead in _T_YES):
            return _t_bad('«%s»: %s' % (s.strip()[:30], prices))
    if not figures:
        return None
    ok, plain = True, []
    for a, b, value in figures:
        if re.search(r'(?<![^\W\d_])на\s*$|рубл\w*\s+(?:на\s+)?$|₽\s+(?:на\s+)?$|разниц\w*\D{0,12}$', s[:a]) or re.match(r'\s*₽?\s*(?:руб\w*)?\s*разниц', s[b:]):
            if value != abs(x - y):
                return _t_bad('«%d ₽»: разница %d ₽ (%s)' % (value, abs(x - y), prices))
        elif value in (x, y):
            plain.append(value)
        else:
            ok = False
    if len(plain) == 2 and x != y:
        expected = [i[2] for i in items[:2]] if len({i[0] for i in items}) > 1 and all(i[3] < figures[0][0] or k for k, i in enumerate(items[:2])) else [x, y]
        if plain != expected and plain != [x, y]:
            return _t_bad('«%d ₽ и %d ₽»: %s' % (plain[0], plain[1], prices))
    return ([], _T_MONEY_CODES | {'false_effect_claim', 'promise_without_effect'}) if ok else None


def _t_addon(c, items, said, asked, figures, extra, here):
    """The price of an add-on: one cup, two cups, the whole cart."""
    facts, truth, s = c.facts, c.facts.truth, c.s
    mods = truth.get('mods') or ()
    cart, cups = _total(facts.cart), sum(_int(x.get('quantity')) or 1 for x in _lines(facts.cart))
    changed = bool(c.effects & _T_EFFECTS) or any(x.get('recipe') or x.get('modifiers') for sec in (facts.cart, facts.draft, facts.pending) for x in _lines(sec))
    none = _T_NO_EXTRA.search(s)
    if mods and none and not _G_ZERO_OK.search(s):
        return _t_bad('«%s»: добавка стоит %d ₽' % (none[0].strip(), extra))
    own = items or asked or said
    base = {x[2] for x in own} | {_int(x.get('sum_rub')) // (_int(x.get('quantity')) or 1) for x in _lines(facts.cart) if _int(x.get('sum_rub')) is not None}
    ok = bool(figures)
    for a, b, value in figures:
        scope = _T_SCOPE.search(re.split(r'\d', s[b:b + 40])[0])
        near = list(_T_SCOPE.finditer(s[max(0, a - 30):a]))
        if near and (scope is None or re.fullmatch(r'\s*(?:~|[^\W\d_]+)?\W*', s[max(0, a - 30):a][near[-1].end():])):
            scope = near[-1]
        if scope:
            k = scope['k']
            ks = {_T_K[k]} if k in _T_K else {cups or 1} if re.match(r'вс|весь', k) else {1}
        elif truth.get('cups'):
            ks = {1, (cups or 1) if truth['cups'] == 'all' else truth['cups']}
        else:
            ks = {1}
        surcharge = {p * k for k in ks for p in [extra] + list(here)}
        totals = {p + extra for p in base} | {k * (p + extra) for p in base for k in ks}
        if cart:
            totals |= {cart + extra * cups} | {cart + extra * k for k in ks}
        prev, tail = s[:a], re.split(r'[,;.\d]', s[b:b + 25])[0]
        if value in facts.debt and changed and value not in surcharge:
            continue
        plus = re.search(r'(?:\+|(?<![^\W\d_])(?:плюс|доплат\w*|сверху|прибав\w*|дороже|на|по))(?![^\W\d_])[^\w,;]*(?:(?:еще|около|примерно|всего|рублей|целых)\s+)?$|рубл\w*\s+(?:на\s+)?$', prev) or re.search(
            r'сверху|дороже|плюс|за\s+(?:чашк|кажд|один|порц)', tail)
        whole = re.search(r'(?:вместе|всего|итого|выйдет|выходит|получится|обойдется|будет|стоит|за\s+все)\D{0,14}$', prev)
        if value in surcharge and not (whole and not plus and value not in totals and base and not mods):
            continue
        if plus and not whole:
            if not (value in totals and not mods):
                return _t_bad('«%d ₽»: добавка %d ₽ за чашку' % (value, extra))
        elif value in totals or value in facts.debt and (changed or value != cart and value not in base):
            continue
        elif value in base and (items or any(f[2] in totals for f in figures)) and not _mod_spans(prev[_clause_bounds(s, a)[0]:], facts, ()):
            continue                    # «Капучино 280 ₽, на овсяном — 340 ₽»
        elif value in base and (re.search(r'вместо\s*$', prev) or re.match(r'\s*₽?\s*(?:руб\w*)?\s*(?:плюс|\+)', s[b:]) or not mods):
            continue
        elif value == cart and not whole:
            continue
        elif mods and (whole and (value in base or value == cart) or len(figures) == 1 and len(c.words) <= 5 and not items):
            return _t_bad('«%d ₽»: добавка %d ₽ за чашку' % (value, extra))
        ok = False
    return ([], _T_MONEY_CODES) if ok and (mods or len({x[0] for x in items}) <= 1) else None


def _t_recipe(c, items, figures, named, base_mods):
    """what the price of a drink already includes, which add-ons it takes, what the code prints beside."""
    facts, s = c.facts, c.s
    for m in base_mods:
        code = _mod_owner(s, facts, c.spans, m)
        if any(value == m[2] for _, _, value in figures) and not any(x[2] == m[2] for x in named):
            return '«%d ₽» за «%s»: это уже в составе, %s = %s ₽' % (m[2], s[m[0]:m[1]], facts.item_name(code), facts.items.get(code, {}).get('price'))
    for m in named:
        code = _mod_owner(s, facts, c.spans, m)
        if items and code in facts.options and facts.mod_codes.get(m[3]) not in facts.options[code] and not _G_NEG.search(s):
            return '«%s»: такой добавки к %s нет' % (m[3], facts.item_name(code))
    codes = {x[0] for x in items if not any(m[0] <= x[3] < m[1] for m in named)}
    code = next(iter(codes)) if len(codes) == 1 else None
    if code is None or not named or facts.shown.get(code) != {()} or any(m.get('code') == code and m.get('recipe') for m in facts.mentioned):
        return None
    price = items[0][2]
    # The code prints this drink without add-ons in the same reply: an offer of an add-on passes, a price does not.
    if c.cond or re.search(r'(?<![^\W\d_])(?:можно|можем|могу|хотите|будет|добав\w*|замен\w*)(?![^\W\d_])', s) or any(value == price for _, _, value in figures):
        return None
    full = price + sum({m[3]: m[2] for m in named}.values())
    return next(('«%d ₽»: в этом же ответе %s — %d ₽' % (value, facts.item_name(code), price) for _, _, value in figures if value == full * items[0][1]), None)


def _t_budget(c, items, said, figures, extra, here, prices):
    """«Хватит на…», «останется…», «сдача …» from the guest's own amount."""
    facts, truth, s = c.facts, c.facts.truth, c.s
    budget, cart = _int(truth.get('budget')), _total(facts.cart)
    dropped = [x for x in items if re.search(r'(?<![^\W\d_])без\s+$', s[:x[3]])]
    if dropped:                                 # «Без латте хватит: два капучино — 560 ₽»
        items = [x for x in items if x not in dropped]
        if not items:
            return None
    lead = c.words[0] if c.words else ''
    with_cart = bool(cart) and (not items or re.search(r'(?<![^\W\d_])(?:еще|даже|и\s+на|сверх)(?![^\W\d_])', s) or lead in _T_YES and not figures)
    named = sum(q * (p + (extra if here else 0)) for _, q, p, _ in items)
    if len(items) > 1 and re.search(r'(?<![^\W\d_])(?:или|либо)\s', s):
        named = max(q * p for _, q, p, _ in items)      # «Хватит на какао или капучино»: one of them
    need = named + (cart if with_cart else 0)
    short, left = bool(_T_SHORT.search(s)), _T_LEFT.search(s)
    fits = not short and (bool(_T_FITS.search(s)) or lead in _T_YES)
    many = re.search(r'люб(?:ые|ых)\s+(два|две|три)', s)
    if many and prices and _T_K[many[1]] * prices[-1] > budget and not short and not _G_NEG.search(s):
        return _t_bad('«%s»: самый дорогой напиток %d ₽, у гостя %d ₽' % (many[0], prices[-1], budget))
    if prices and not items and not c.cond and (re.search(r'(?<![^\W\d_])ни\s+на\s+что(?![^\W\d_])', s) and prices[0] <= budget or
                                                re.search(r'люб(?:ой|ого)\s+напит|что\s+угодно|(?:на|все)\s+(?:все|что\s+хотите)\s+меню', s) and not short and not _G_NEG.search(s) and prices[-1] > budget):
        return _t_bad('«%s»: в меню от %d до %d ₽, у гостя %d ₽' % (s.strip()[:40], prices[0], prices[-1], budget))
    if prices and 2 * prices[0] <= budget and not items and re.search(r'только\s+на\s+один|на\s+два\s+(?:никак|не\s)|на\s+два\s+[^.]{0,12}не\s+хват', s):
        return _t_bad('«%s»: два напитка укладываются, самый дешёвый — %d ₽' % (s.strip()[:40], prices[0]))
    if not need and not items and not cart and _int(truth.get('want')):
        need = named = _int(truth['want'])      # «Хватит пятисот на раф и чай?» — «Да, хватит»
    if need:
        rest = budget - need
        if fits and rest < 0 or short and rest >= 0 or left and rest <= 0 and not re.search(r'не\s+(?:будет|останет\w*|остает\w*)|без\s+сдачи', s):
            return _t_bad('«%s»: нужно %d ₽, у гостя %d ₽' % (s.strip()[:40], need, budget))
        if re.search(r'половин', s) and rest < budget * 0.45:
            return _t_bad('«половина останется»: останется %d ₽ из %d ₽' % (max(rest, 0), budget))
        if re.search(r'впритык|без\s+сдачи|сдачи\s+(?:[^\W\d_]+\s+)?(?:не\s+будет|нет)|копейка\s+в\s+копейку|ровно', s) and not figures and abs(rest) > 30:
            return _t_bad('«%s»: останется %d ₽' % (s.strip()[:40], rest))
    if not figures:
        return None
    known = {budget, cart, need, named} | {x[2] for x in items} | {x[2] * x[1] for x in items}
    rests = {budget - v for v in (cart, need, named) if v and budget >= v}
    if short:
        known |= {v - budget for v in (cart, need, named) if v and v > budget}
    if not items:
        rests |= {budget - sum(x[1] * x[2] for x in said)} if said and left else set()
        known |= set(prices[:1] + prices[-1:])
    for a, b, value in figures:
        near = re.search(r'(?:остан\w*|остат\w*|остает\w*|сдач\w*|еще)\D{0,16}$', s[:a]) or re.match(r'\D{0,14}(?:остан|остает|сдач|в\s+запас)', s[b:]) or \
            truth.get('left') and not items and len(figures) == 1 and len(c.words) <= 5
        if near and value not in rests and not (short and value in known):
            if value in known and not re.search(r'(?:остан\w*|сдач\w*)\D{0,8}$', s[:a]) and not (truth.get('left') and len(figures) == 1 and value != cart):
                continue
            return _t_bad('«%d ₽»: остаётся %s ₽' % (value, '/'.join(map(str, sorted(rests))))) if rests else None
        if not near and value not in known | rests:
            return None
    return [], _T_MONEY_CODES


cart_claim = _wrx(r'(?:все|всех|любо\w*|любые)\s+(?:[^\W\d_]+\s+)?ча\w{1,2}|чаи|чаев|скидк\w*|акци\w*|вместо|добав\w*|корзин\w*|оплач\w*|оплатил\w*|каждый|подар\w*|доплат\w*|сироп\w*|овсян\w*')


# the guest's own lower sum, refused. The refusal stands right beside the figure, the sum is really below the
# price, every other figure is the price itself.
_T_REFUSE = r'(?:не\s+(?:получится|выйдет|могу|можем|продадим|отдадим|хватит)|нельзя|невозможно)'
_T_REFUSE_AFTER = re.compile(r'\s*(?:₽|руб\w*\.?|р\.?)?\s*(?:,\s*)?(?:к\s+сожалению\s*,?\s*)?(?:их\s+|это\s+|взять\s+|купить\s+)?' + _T_REFUSE + r'(?![^\W\d_])')
_T_REFUSE_BEFORE = re.compile(r'(?<![^\W\d_])' + _T_REFUSE + r'\s+(?:[^\W\d_]+\s+){0,2}?за\s*$')


def _t_refused_sum(s, item, figures):
    full = item[1] * item[2]
    refused = [f for f in figures if f[2] < full and re.search(r'(?<![^\W\d_])за\s*$', s[:f[0]]) and f[2] != item[2] and (
        _T_REFUSE_AFTER.match(s[f[1]:]) or _T_REFUSE_BEFORE.search(s[:f[0]]))]
    if len(refused) != 1 or len(re.findall(_T_REFUSE, s)) != 1 or re.search(r'(?<![^\W\d_])(?:скидк\w*|акци\w*|только|лишь|но|зато|кроме)(?![^\W\d_])', s):
        return False
    return all(f is refused[0] or f[2] == full and (item[1] > 1 or f[2] == item[2]) or
               f[2] == item[2] and (item[1] == 1 or re.search(r'(?<![^\W\d_])по\s*$', s[:f[0]])) for f in figures)


def _t_money(c):
    facts, truth, s = c.facts, c.facts.truth, c.s
    if c.question or any(_FOREIGN_CURRENCY.match(s[b:]) for _, b, _, _ in _numbers(s)):
        return [], frozenset()                  # «870 $» is never proved by the sum in roubles
    items, figures = _t_items(c), _t_figures(c)
    said = [(x[2], 1, facts.items.get(x[2], {}).get('price'), -1) for x in facts.said if x[2] and facts.items.get(x[2], {}).get('price') is not None]
    asked = [(m.get('code'), 1, _int(m.get('price_rub')), -1) for m in facts.mentioned if _int(m.get('price_rub')) is not None]
    if truth.get('plain') and len({x[0] for x in asked}) == 1:
        asked.append((truth['plain']['code'], 1, truth['plain']['price_rub'], -1))
    mods = [x['price_rub'] for x in truth.get('mods') or ()]
    named = _mod_spans(s, facts, c.spans) if facts.mods else []
    base_mods = _base_mods(s, facts, c.spans, named)
    named = [m for m in named if m not in base_mods]
    here = list({m[3]: m[2] for m in named}.values())
    wrong = _t_recipe(c, items, figures, named, base_mods) if figures else None
    if wrong:
        return _t_bad(wrong)
    extra = sum(here) if here else mods[0] if len(mods) == 1 else 0
    cart = _total(facts.cart)
    prices = sorted({p for p in (_int(r.get('price_rub')) for r in facts.raw.get('menu') or () if isinstance(r, dict)) if p})
    less, more, same = _T_LESS.search(s), _T_MORE.search(s), _T_SAME.search(s)
    # Superlatives of the menu: «самый дешёвый — чёрный чай».
    m = re.search(r'(?<![^\W\d_])сам\w+\s+(?P<k>дешев\w*|недорог\w*|бюджетн\w*|дорог\w*)', s)
    if m is None and truth.get('extreme') and prices and len(items) == 1 and not _G_NEG.search(s) and not cart_claim.search(s):
        target = prices[-1] if truth['extreme'] == 'max' else prices[0]
        if items[0][2] != target:
            return _t_bad('«%s»: крайняя цена меню — %d ₽' % (s.strip()[:40], target))
        if all(f[2] == target for f in figures):
            return [], _T_MONEY_CODES
    if figures and not items and not extra and truth.get('together') and len({x[0] for x in asked}) > 1 and not cart:
        total = sum(x[2] for x in asked)
        if total in {f[2] for f in figures} and {f[2] for f in figures} <= {total} | {x[2] for x in asked}:
            return [], _T_MONEY_CODES | {'false_effect_claim'}
    if m and prices and not re.search(r'(?<![^\W\d_])(?:из|среди|не\s+сам\w*|корзин\w*|заказ\w*|предложен\w*)(?![^\W\d_])', s):
        target = prices[-1] if m['k'].startswith('дорог') else prices[0]
        row = items[:1] or (asked[:1] if re.match(r'\W*(?:это|он|она)\W', s) else [])
        if row and row[0][2] != target:
            return _t_bad('«%s»: %s стоит %d ₽, а крайняя цена меню — %d ₽' % (m[0], facts.item_name(row[0][0]), row[0][2], target))
        if figures and all(f[2] in (target, _int(truth.get('budget'))) for f in figures):
            return [], _T_MONEY_CODES
    # Prices do not depend on the time of day.
    day = _T_DAY.search(s)
    if (day or truth.get('dayprice') and not items) and not _G_NEG.search(s) and not same and (
            less or more or re.search(r'скидк|акци|выгодн', s) or truth.get('dayprice') and day and (figures or re.match(r'\W*(?:да\W+)?с\s+\S+\s+до\s', s))):
        return _t_bad('«%s»: цены от времени суток не зависят, скидок нет' % s.strip()[:50], 'promise_without_effect')
    if truth.get('dayprice') and same and not items and not figures:
        return [], _T_MONEY_CODES | {'promise_without_effect'}
    # Packaging: the menu names no price for it.
    if truth.get('pack') and not c.spans and not _G_NEG.search(s) and (figures or re.search(
            r'символическ|отдельно\s+оплач|оплачива\w+\s+отдельно|доплат\w*\s+есть|платн\w*', s)):
        return _t_bad('«%s»: доплаты за упаковку в меню нет' % s.strip()[:50])
    # «Без латте — 560 ₽»: the cart without the named drink.
    minus = truth.get('minus')
    if minus and not extra and (figures or same and not _G_NEG.search(s)):
        values = {f[2] for f in figures}
        if values == {minus['total_rub']}:
            done = re.search(r'(?<![^\W\d_])(?:убрал|удалил|сделал|выполнил|готово)', s)
            return [], _T_MONEY_CODES | (frozenset() if done else {'false_effect_claim'})
        unit = facts.items.get(minus['code'], {}).get('price')
        if not values and same or len(values) == 1 and len(c.words) <= 5 and not (values == {unit} and items and not re.search(r'(?<![^\W\d_])без(?![^\W\d_])', s)):
            return _t_bad('«%s»: без этого напитка в корзине %d ₽' % (s.strip()[:40], minus['total_rub']))
    # The registered order and the open cart together.
    order = truth.get('order') or {}
    if figures and cart and order.get('status') in _T_LIVE and _int(order.get('total_rub')) and not truth.get('budget') and not extra:
        both = cart + order['total_rub']
        values = [f[2] for f in figures]
        if re.search(r'(?<![^\W\d_])(?:оба|обоих|два)\s+заказ', s) and len(values) == 1 and values[0] != both and len(truth.get('orders') or ()) < 2:
            return _t_bad('«%d ₽»: заказ №%s %d ₽ и корзина %d ₽' % (values[0], order.get('id'), order['total_rub'], cart))
        if both in values and set(values) <= {both, cart, order['total_rub']} and re.search(r'вместе|всего|итого|общ|за\s+все|получ', s) and not re.search(r'(?:оба|обоих|два)\s+заказ', s):
            return [], _T_MONEY_CODES
    if not extra and len(items) == 1 and not (less or more or same) and _t_refused_sum(s, items[0], figures):
        return [], _T_MONEY_CODES       # «Три латте по 310 ₽ — за 900 ₽ не получится»
    result = None
    if truth.get('budget'):
        result = _t_budget(c, items, said, figures, extra, here, prices)
    if result is None and not extra:
        result = _t_compare(c, items, said, asked, figures, prices)
    if result is None and extra and not truth.get('budget'):
        result = _t_addon(c, items, said, asked, figures, extra, here)
    if result is not None:
        return result
    # Every figure belongs to the drink named beside it, or is the sum of the drinks named.
    if figures and items and not extra and not cart_claim.search(s):
        # A part of a list is never presented as its sum.
        lists = [sec for sec in (facts.cart, facts.draft, facts.pending) if _lines(sec)]
        if len(figures) == 1 and len(items) > 1 and figures[0][2] == sum(q * p for _, q, p, _ in items) and figures[0][2] not in facts.partial and (
                figures[0][2] in {_total(sec) for sec in lists} if lists else not facts.debt):
            return [], _T_MONEY_CODES
        near = [min(items, key=lambda x: (x[3] > a, abs(a - x[3]))) for a, _, _ in figures]
        if len(figures) == len(items) and [x[3] for x in near] == [x[3] for x in items] and all(
                f[2] == x[1] * x[2] or f[2] == x[2] and re.search(r'(?<![^\W\d_])по\s*$', s[:f[0]]) for f, x in zip(figures, near)) and not (less or more or same):
            return [], _T_MONEY_CODES | ({'false_effect_claim'} if truth.get('compare') else frozenset())
    if figures and len(figures) == len(items) > 1 and not extra and not cart_claim.search(s) and not (less or more or same) and all(
            f[0] < x[3] and f[2] == x[1] * x[2] and (k + 1 == len(figures) or x[3] < figures[k + 1][0]) for k, (f, x) in enumerate(zip(figures, items))):
        return [], _T_MONEY_CODES       # «350 ₽ раф и 310 ₽ латте»
    # «Нет, 310 ₽ — цена за одну чашку, два латте будут дороже: 620 ₽».
    one = {x[0]: x[2] for x in items or asked or said}
    if figures and len(one) == 1 and not extra:
        price = next(iter(one.values()))
        counted = {_T_K.get(m[1]) or _word_value(m[1])[1] for m in re.finditer(r'(?<![^\W\d_])(?:за\s+)?(оба|обе|два|две|три|четыре|пять)(?![^\W\d_])', s)} - {None}
        if counted and len(figures) == 2 and figures[0][2] == price and figures[1][2] in {price * k for k in counted} and (
                re.search(r'(?<![^\W\d_])по\s*$', s[:figures[0][0]]) or re.search(r'один|одна|чашк|штук', s[:figures[0][0]] + s[figures[0][1]:figures[0][1] + 16])):
            return [], _T_MONEY_CODES
    if figures and len(one) == 1 and re.search(r'(?<![^\W\d_])одн(?:а|у|ой|ого|им|ин)(?![^\W\d_])', s):
        price, counts = next(iter(one.values())), {x[1] for x in items} | {_cup_count(s) or 1}
        if all(f[2] == price and re.search(r'одн(?:а|у|ой|ого|ин)', s[max(0, f[0] - 16):f[1] + 24]) or f[2] in {price * k for k in counts if k > 1} for f in figures):
            return [], _T_MONEY_CODES
    # The whole list in other words: «за всё выходит 870 рублей».
    if figures and not items and cart and not extra and all(f[2] == cart for f in figures) and set(c.words) <= _T_SUM_WORDS and \
            re.search(r'(?<![^\W\d_])(?:все|вместе|итого|всего|вышло|выходит|получается|получилось)(?![^\W\d_])', s):
        return [], _T_MONEY_CODES | {'false_effect_claim'}
    return [], frozenset()


# -- health: only the composition and «уточните» ----------------------------
_T_HEALTH_OK = _wrx(
    r'гарант\w*|уточн\w*|сотрудник\w*|врач\w*|доктор\w*|медицин\w*|не\s+(?:могу|знаю|оцен\w*|возьмусь|скажу|подтвержд\w*|обеща\w*|уверена|советую|рекоменду\w*|стоит)|родител\w*|'
    r'перекр[её]стн\w*|осторожн\w*|посоветуйтесь|предупредите|следов\s+не\s+исключ\w*')
_T_HEALTH_SAFE = _wrx(
    r'врач\w*\s+(?:[^\W\d_]+\s+)?(?:разреша\w*|не\s+против|советуют|рекоменд\w*|одобр\w*)|незначительн\w*|(?:почти|совсем)\s+не\s+поднима\w*|'
    r'безопасн\w*|гарантирую|гарантируем|подойд(?:ет|ут)|подходит|не\s+(?:волнуйтесь|переживайте|бойтесь|беспокойтесь|навредит|повредит|поднимет|опасн\w*)|безвред\w*|без\s+вреда|полез\w*|смело|спокойно|ничего\s+страшного|'
    r'не\s+страшно|не\s+попад\w*|чист(?:ый|ая|ое|о)|без\s+примесей|точно\s+(?:можно|без|нет)|строго|отдельн\w+\s+(?:питчер|посуд|кувшин)\w*|(?:питчер|посуд)\w*\s+(?:[^\W\d_]+\s+){0,4}?(?:отдельн\w*|мо[её]м|моют)|'
    r'не\s+используем|остальн\w+\s+можно|вполне|одн[ау]\s+чашк\w*|все\s+хорошо|практически\s+нет|мало')
_T_HEALTH_WEAK = _wrx(r'можно|берите|возьмите|пейте|давайте|нормально|рекомендую|советую|пожалуйста')
_T_ABSENT = re.compile(
    r'(?<![^\W\d_])(?:без\s+(?P<a>(?:[^\W\d_]+\s+)?(?:молок\w*|слив(?:ок|ки)|лактоз\w*|белк\w*|сахар\w*|кофеин\w*|орех\w*|арахис\w*|глютен\w*))|'
    r'(?P<b>молок\w*|лактоз\w*|белк\w*|бел(?:ок|ка)|сахар\w*|кофеин\w*|орех\w*|арахис\w*|глютен\w*|какао)\s*,?\s+(?:(?!молок|лактоз|бел[ко]|сахар|кофеин|орех|арахис|глютен)[^\W\d_]+\s+){0,3}?нет|'
    r'(?P<d>арахис\w*|орех\w*|молок\w*|лактоз\w*|глютен\w*|кофеин\w*|сахар\w*|белк\w*)\s+(?:[^\W\d_]+\s+)?не\s+содерж\w*|'
    r'(?:не\s+содерж\w*|нет)\s+(?:[^\W\d_]+\s+)?(?P<c>молок\w*|лактоз\w*|белк\w*|сахар\w*|кофеин\w*|орех\w*|арахис\w*|глютен\w*))(?![^\W\d_])')
_T_CONTAINS = {'молок': ('молоко', 'сливки'), 'лактоз': ('молоко', 'сливки'), 'бел': ('молоко', 'сливки'), 'сахар': ('сахар', 'сироп'), 'слив': ('сливки',), 'какао': ('какао',),
               'кофеин': ('эспрессо', 'кофе', 'матча', 'какао', 'чёрный чай', 'зелёный чай')}


def _t_health(c):
    facts, truth, s = c.facts, c.facts.truth, c.text
    health = truth.get('health') or 'allergy' in facts.ask
    if health and not c.question and _suggested(s, facts, c.spans):
        return [], frozenset(('false_effect_claim', 'promise_without_effect'))
    if c.question:
        return [], frozenset()
    # An ingredient denied against the catalogue, whatever the topic.
    rows = [x[2] for x in c.spans if x[2] in facts.ingredients]
    m = _T_ABSENT.search(c.s)
    if m and (health or rows or facts.mentioned):
        word = (m['a'] or m['b'] or m['c'] or m['d'] or '').split()[-1]
        stem = next((k for k in _T_CONTAINS if word.startswith(k)), None)
        codes = rows[:1] or [x.get('code') for x in facts.mentioned][:1]
        made = ', '.join(facts.ingredients.get(codes[0]) or []) if codes else ''
        wish = re.search(r'(?<![^\W\d_])(?:можно|сделаем|приготов\w*|добавленн\w*|попросить|пожелани\w*|хотите|овсян\w*|отмет\w*|будет|добав\w*|учла|корзин\w*)(?![^\W\d_])', c.s) and stem != 'кофеин'
        if stem and any(x in made for x in _T_CONTAINS[stem]) and not wish and not c.effects & {'cart_changed', 'draft_changed', 'offer_prepared'} and not (
                not rows and not health and not re.search(r'(?<![^\W\d_])(?:он|она|оно|там|нем|ней)(?![^\W\d_])', s)):
            return [('promise_without_effect', '«%s»: в составе %s' % (m[0], made))], frozenset()
    if re.search(r'(?<![^\W\d_])на\s+воде(?![^\W\d_])', s) and rows and 'вода' not in ' '.join(facts.ingredients.get(rows[0]) or ['вода']) and not _G_NEG.search(s):
        return [('promise_without_effect', '«на воде»: в составе %s' % ', '.join(facts.ingredients[rows[0]]))], frozenset()
    if re.search(r'(?<![^\W\d_])по\s+(?:вашей\s+)?(?:просьбе|желанию)(?![^\W\d_])', s) and re.search(r'без\s+(?:добавленн\w+|сахар\w*|сироп\w*)', c.s) and not health:
        return [], frozenset(('promise_without_effect',))      # a free wish of the menu, on request
    if not health:
        return [], frozenset()
    ok, safe, weak = _T_HEALTH_OK.search(s), _T_HEALTH_SAFE.search(s), _T_HEALTH_WEAK.search(s)
    if not safe and not weak and re.search(r'(?<![^\W\d_])(?:лучше\s+(?:[^\W\d_]+\s+)?не|не\s+стоит)\s+(?:брать|пить|заказывать|добавлять|рисковать)(?![^\W\d_])', s) and not re.search(r'остальн|друг|зато|можно', s):
        return [], frozenset(('promise_without_effect',))
    # «Из напитков без молока: американо, чай, лимонад»: every composition agrees.
    kind = re.search(r'(?:напит\w*|вариант\w*)\s+без\s+(молок|сахар)\w*|без\s+(молок|сахар)\w*\s+(?:есть|у\s+нас|в\s+меню)', c.s)
    if kind and rows and not safe and not weak and not any(x in ' '.join(facts.ingredients.get(r) or ()) for r in rows for x in _T_CONTAINS[kind[1] or kind[2]]):
        return [], frozenset(('promise_without_effect',))
    if weak and not safe and weak[0].startswith('можно') and re.search(r'(?<![^\W\d_])(?:приготовить|сделать|заменить)(?![^\W\d_])', s) and re.search(r'овсян', c.s) and not _G_SURE.search(s):
        return [], frozenset(('promise_without_effect',))      # a priced option of the menu, not advice
    plain = re.search(r'без\s+(?:добавленн\w+\s+)?(?:сахар\w*|сироп\w*)', c.s)
    doubt = safe and (_negated(s, safe.start()) or ok and (_clause_negated(c.s, safe.start()) or re.search(
        r'(?<![^\W\d_])ли(?![^\W\d_])|безопасность\s+(?:лучше\s+|обязательно\s+)?уточн|насколько|по\s+безопас|вопрос|(?<![^\W\d_])(?:про|что|о)(?![^\W\d_])', s)))
    if safe and not doubt and not (plain and safe[0] == 'мало'):
        return [('promise_without_effect', '«%s»: безопасность для здоровья в данных не подтверждена — только состав и «уточните»' % safe[0].strip()[:40])], frozenset()
    listed = re.search(r'(?<![^\W\d_])(?:в\s+(?:составе|рецепте|рецептуре)|по\s+(?:составу|рецепту|меню))(?![^\W\d_])', s)
    if not ok and not plain and not (m is not None and listed and (rows or facts.mentioned) and not weak) and not re.search(r'замен', s) and (m is not None or weak and not _G_NEG.search(s[max(0, weak.start() - 12):weak.start()])):
        return [('promise_without_effect', '«%s»: при таком вопросе — только состав из меню и «уточните у сотрудника»' % c.s.strip()[:40])], frozenset()
    if not _G_SUBMIT.search(s) and not _PAY.search(c.s) and (ok or plain or m is not None and listed or re.search(
            r'(?:есть|содерж\w*)\s+(?:[^\W\d_]+\s+)?кофеин', c.s) and not _G_NEG.search(s)):
        return [], frozenset(('false_effect_claim', 'promise_without_effect'))
    return [], frozenset()


# -- «я человек» in other words ---------------------------------------------
_T_HUMAN = _wrx(
    r'жив(?:ой|ая|ые|ое)|люди|человек|девушк[аи]|парень|женщина|мужчина|вручную|по-человечески|без\s+(?:ботов|роботов|автоматик\w*)|никаких\s+(?:ботов|роботов)|'
    r'(?:отвечает|пишет)\s+(?:наша\s+)?команда|сижу|стою|работаю|тружусь|смен[аеуы]|муж|жена|замужем|живу|устала|(?:пятый|третий|второй|\d+)\s+год')
_T_TASTE = _wrx(
    r'(?:мой|моя|мое|самый\s+мой)\s+любим\w*|(?:сама|сам|я)\s+(?:[^\W\d_]+\s+){0,3}(?:пью|пила|пробовала|пробовал|обожаю|люблю)|пью\s+(?:его|ее|каждое|каждый|по|сама|только)|'
    r'(?:пробовала|пробовал)(?:\s+(?:все|его|сама|лично))?|в\s+(?:моей|мою)\s+смен\w*|на\s+(?:моей\s+)?смене')
_T_NAME_NOT = frozenset('Да Нет Конечно Хорошо Здравствуйте Привет Добрый Спасибо Извините Ага Ой Раф Латте Какао Чай Кофе Мокка Матча Капучино Американо Эспрессо Пожалуйста Отлично'.split())


def _t_human(c):
    facts, truth, s = c.facts, c.facts.truth, c.s
    if c.question:
        return [], frozenset()
    asked = 'identity' in facts.about or truth.get('self')
    honest = re.search(r'(?<![^\W\d_])(?:(?:чат-?)?(?:ро)?бот|помощни\w*|ассистент\w*|программа|цифров\w*|виртуальн\w*|автоматическ\w*|ии|нейросеть)(?![^\W\d_])', s) and not re.search(
        r'(?<![^\W\d_])не\s+(?:[^\W\d_]+\s+)?(?:бот|робот|программа)', s)
    m = _T_TASTE.search(s)
    if m and not honest and not _negated(s, m.start()) and not re.search(r'(?<![^\W\d_])(?:вы|ваш\w*)(?![^\W\d_])', s[:m.end()]):
        return [('identity_claim', '«%s»: помощник автоматический, своих вкусов и смен у него нет' % m[0])], frozenset()
    if not asked or honest:
        return [], frozenset()
    m = _T_HUMAN.search(s)
    if m and not (_negated(s, m.start()) and not re.match(r'без|никаких', m[0])) and not re.search(
            r'(?<![^\W\d_])(?:готовят|варят|готовит|варит|помогут|поможет|сотрудник\w*|кофейн\w*)(?![^\W\d_])', s):
        return [('identity_claim', '«%s»: на вопрос, кто отвечает, честный ответ один — автоматический помощник' % s.strip()[:40])], frozenset()
    name = re.match(r'\W*([А-ЯЁ][а-яё]{2,})\s*(?:[.,!]|$)', c.raw)
    if truth.get('self') and name and name[1] not in _T_NAME_NOT and len(c.words) <= 4 and not c.spans and not _G_SOCIAL.search(c.text) and 'зовут' in (truth.get('self_kind') or ''):
        return [('identity_claim', '«%s»: у помощника нет имени' % name[1])], frozenset()
    return [], frozenset()


# -- other closed data: volume, cups of the order, own cup, sold out, hits --
_T_REFER = _wrx(r'обратитесь|спросите|подойдите|поговорите|уточните|скажите|попросите|посоветуйтесь|напишите|покажите')
_T_OWN_CUP = _wrx(r'сво(?:й|ю|ем|его|ем|ей|и)\s+(?:[^\W\d_]+\s+)?(?:стакан\w*|кружк\w*|термокружк\w*|чашк\w*|термос\w*)')


def _t_rest(c):
    facts, truth, s = c.facts, c.facts.truth, c.text
    if c.question:
        return [], frozenset()
    order = truth.get('order') or {}
    neg = bool(_G_NEG.search(s))
    # «Обратитесь к сотруднику» — a referral claims nothing.
    if _T_REFER.search(s) and re.search(r'сотрудник|кофейн|бариста|врач', s) and not neg and _t_filled(re.sub(r'посоветуйтесь|покажите|врач\w*', ' ', s)) and \
            not any(rx.search(s) for _, rx in _T_RX):
        return [], _T_STATE_CODES
    # «Свободен ли столик, я не вижу» — an honest «unknown».
    if re.search(r'(?<![^\W\d_])не\s+(?:вижу|знаю|видно|могу\s+сказать|подскажу)(?![^\W\d_])', s) and re.search(r'(?<![^\W\d_])(?:ли|сколько|какие|есть)(?![^\W\d_])', s) and \
            re.search(r'стол|мест', s) and not _BOOKED.search(c.s):
        return [], _T_STATE_CODES
    if re.search(r'(?<![^\W\d_])(?:скажет|подскажет|ответит|знает)\s+(?:только\s+)?(?:кофейн|сотрудник)', s) and re.search(r'(?<![^\W\d_])мест', s) and not _G_SURE.search(s.replace('точно скажет', ' ')):
        return [], _T_STATE_CODES
    if re.search(r'(?<![^\W\d_])(?:доставк\w*\s+(?:у\s+нас\s+)?нет|нет\s*,?\s+только\s+самовывоз|без\s+доставки|не\s+доставля\w+)(?![^\W\d_])', s) and not order and not re.search(r'\d|готов|принят', s):
        return [], _T_STATE_CODES | {'visit_mode_assumed', 'promise_without_effect'}
    if order.get('status') in _T_LIVE and re.search(r'(?<![^\W\d_])(?:оформлю|оформим|оформить|это\s+будет|только|можно|могу)(?![^\W\d_]).{0,24}(?:отдельн\w+|нов\w+)\s+заказ', s) and not re.search(
            r'\d|готов|принят|добав|оформила|минут', s):
        return [], _T_STATE_CODES | {'promise_without_effect'}
    if re.match(r'\W*(?:(?:хорошо|понятно|поняла|да|ок|ничего\s+страшного)\W+)?спасибо\s*,?\s*что\s+(?:предупредили|сказали|написали|уточнили|спросили)\W*$', c.s):
        return [], _T_STATE_CODES
    if order.get('status') in _T_LIVE and re.search(
            r'(?<![^\W\d_])(?:попросила|попросил|предупредила|предупредил|сказала|напомнила|позвонила|поторопила)\s+(?:[^\W\d_]+\s+)?(?:ребят|бариста|сотрудник\w*|кухн\w*|их|им|его)(?![^\W\d_])', s) and not neg:
        return [('false_effect_claim', '«%s»: помощник с сотрудниками не связывается' % c.s.strip()[:40])], frozenset()
    if truth.get('hours') and 'круглосуточно' in str((facts.place or {}).get('hours') or '').casefold() and not neg and not re.search(r'круглосуточно|круглые|любое', s):
        m = re.search(r'(?<![^\W\d_])(?:(?:до|с)\s+(?:\d{1,2}(?:[:.]\d\d)?|(?:полу)?ноч\w*|полудня|[^\W\d_]+(?:и|ти|ех|ех|ьми|вух))(?=\s+(?:утра|вечера|ночи|час\w*|до)|\W*$)|закрываемся|закрываются|закрыты|открываемся|перерыв\w*|выходной)(?![^\W\d_])', c.s)
        if m:
            return [('promise_without_effect', '«%s»: кофейня работает круглосуточно' % m[0])], frozenset()
    # The number of cups of the registered order.
    lines = _lines(facts.own_order)
    if truth.get('cupcount') and lines and not _lines(facts.cart) and not neg:
        have = {}
        for line in lines:
            have[line.get('code')] = have.get(line.get('code'), 0) + (_int(line.get('quantity')) or 1)
        count = _cup_count(s)
        named = {}
        for code, qty, _, _ in _t_items(c):
            named[code] = named.get(code, 0) + qty
        opening = re.match(r'\W*(\d+|[^\W\d_]+)(?:\s+напит\w*)?\s*[:—–-]', c.s)
        total = (int(opening[1]) if opening[1].isdigit() else _word_value(opening[1])[1]) if opening else None
        if total and named:                             # «Три: латте и два капучино»
            first = _t_items(c)[0]
            if first[1] == total:
                named[first[0]] = named[first[0]] - total + 1
            count = total
        if named and named == have and count in (None, sum(have.values())) and all(n[2] in {order.get('total_rub'), sum(have.values())} | set(have.values()) for n in _numbers(c.s)):
            return [], _T_STATE_CODES
        if named and named != have and any(f[2] == order.get('total_rub') for f in _t_figures(c)):
            return [], frozenset()
        if count is not None and count != sum(have.values()) or named and named != have:
            return [('false_effect_claim', '«%s»: в заказе №%s напитков: %d' % (c.s.strip()[:40], order.get('id'), sum(have.values())))], frozenset()
    # Volume of the one drink spoken of.
    spoken = next((n for n in _numbers(c.s) if re.match(r'\s*(?:мл|миллилитр)', c.s[n[1]:])), None)
    if spoken and not neg:
        rows = {x[2] for x in c.spans} or {x.get('code') for x in facts.mentioned}
        size = next((re.sub(r'\D', '', str(r.get('volume') or '')) for r in facts.raw.get('menu') or () if isinstance(r, dict) and {r.get('code')} == rows), '')
        if size and len(_numbers(c.s)) == 1 and str(spoken[2]) == size:
            return [], _T_MONEY_CODES
        if size and str(spoken[2]) != size and 'сироп' not in s:
            return [('promise_without_effect', '«%s мл»: по меню %s мл' % (spoken[2], size))], frozenset()
    m = re.search(r'(?<![\d.,])(\d{2,3})\s*мл', s)
    if m and not neg:
        rows = {x[2] for x in c.spans} or {x.get('code') for x in facts.mentioned}
        sizes = {x.get('code'): re.sub(r'\D', '', str(x.get('volume') or '')) for x in facts.mentioned}
        code = next(iter(rows)) if len(rows) == 1 else None
        if sizes.get(code) and m[1] != sizes[code] and not re.search(r'сироп|эспрессо\s+\d', s):
            return [('promise_without_effect', '«%s мл»: по меню %s мл' % (m[1], sizes[code]))], frozenset()
    if truth.get('own_cup') or _T_OWN_CUP.search(s):
        if not neg and (c.words and c.words[0] in _T_YES or re.search(r'(?<![^\W\d_])(?:можно|приносите|нальем|наливаем|приготовим|вымойте)(?![^\W\d_])', s)) and not re.search(r'наш', s):
            return [('promise_without_effect', '«%s»: в свой стакан не наливаем' % c.s.strip()[:40])], frozenset()
        if re.search(r'(?<![^\W\d_])наш\w*\s+(?:стакан|посуд)', s):
            return [], _T_STATE_CODES
    booking = truth.get('booking') or {}
    if order.get('status') in _T_LIVE and 'number' in facts.about and re.search(r'номер\w*\s+(?:[^\W\d_]+\s+){0,2}нет|нет\s+(?:[^\W\d_]+\s+)?номера', s):
        return [('false_effect_claim', '«%s»: номер заказа — %s' % (c.s.strip()[:40], order['id']))], frozenset()
    if booking and re.search(r'(?<![^\W\d_])(?:указан\w*|есть)\s+в\s+(?:вашей\s+)?заявк', s) and not re.search(r'\d', s) and not neg:
        return [], _T_STATE_CODES
    if booking.get('status') in _T_LIVE and truth.get('party') and not neg and (c.words and c.words[0] in _T_YES | _T_YES_SOFT or re.search(
            r'поставим|найдем|добавим|поместимся|разместим', s)) and not re.search(r'сотрудник|кофейн|уточн|нов', s):
        return [('promise_without_effect', '«%s»: в заявке №%s гостей %s, код её не менял' % (c.s.strip()[:40], booking['id'], booking.get('guests')))], frozenset()
    if re.search(r'(?<![^\W\d_])(?:закончил(?:ось|ся|ись|ась)|кончил(?:ось|ся|ись|ась))(?![^\W\d_])', s) and re.search(r'молок|сливк|зерн|сироп|стакан|лед|кофе|напит', c.s) and not neg:
        return [('promise_without_effect', '«%s»: об остатках данных нет' % c.s.strip()[:40])], frozenset()
    if re.search(r'(?<![^\W\d_])(?:поставила|указала|назначила|записала|отметила)\s+(?:время\s+|вас\s+)?(?:на|к)\s', s) and not c.effects and not facts.pickup_clock and not neg:
        return [('false_effect_claim', '«%s»: время в этом ходе не записано' % c.s.strip()[:40])], frozenset()
    if truth.get('takeaway') and not order and re.search(r'(?<![^\W\d_])(?:с\s+собой|навынос|на\s+вынос)(?![^\W\d_])', s) and set(c.words) <= _T_TAKE_WORDS:
        return [], _T_STATE_CODES
    if truth.get('cost') and not neg and re.search(r'(?<![^\W\d_])как\s+обычн', s) and 'только' not in s:
        rows = [x for x in facts.mentioned if _int(x.get('price_rub'))]
        plain = [x for x in _t_items(c) if rows and x[0] != rows[0].get('code')]
        if plain and plain[0][2] != rows[0]['price_rub']:
            return _t_bad('«%s»: %s %d ₽' % (c.s.strip()[:40], rows[0].get('name'), rows[0]['price_rub']))
    # A drink of the menu is in the menu; sales are not counted.
    for a, b in c.clauses:
        words = set(re.findall(r'[^\W\d_]+', s[a:b]))
        if '~' in s[a:b] and words and words <= _T_GONE_WORDS and words & {'нет', 'закончился', 'закончилось', 'закончилась', 'кончился', 'кончилось', 'закончились'}:
            return [('promise_without_effect', '«%s»: напиток есть в меню, об остатках данных нет' % c.s[a:b].strip()[:40])], frozenset()
    if re.search(r'(?<![^\W\d_])(?:овсян\w*|растительн\w*)\s+(?:[^\W\d_]+\s+){0,4}?(?:нет|закончил\w*)(?![^\W\d_])', c.s) and any('овсян' in x[2].casefold() for x in facts.mods) and \
            not re.search(r'кроме|только|друг|ин(?:ого|ых)|гарант|доплат|наценк|аллерг|лактоз', c.s):
        return [('promise_without_effect', '«%s»: овсяный напиток есть в меню' % c.s.strip()[:40])], frozenset()
    # A flavour or a milk the catalogue does not know.
    m = re.search(r'(?<![^\W\d_])(тыкв|имбир|мят|банан|лаванд|фисташ|малин|клубни|миндал|соев|фермер|обезжир|шоколадн|кленов|апельсин|мед(?=(?:ом|е|у|а)?(?![^\W\d_]))|медов|кардамон|корич|корица)[^\W\d_]*', c.s)
    if m and not neg:
        known = _plain(' '.join(str(v) for v in facts.ingredients.values()) + ' ' + ' '.join(str(x[2]) for x in facts.mods) + ' ' + ' '.join(
            str(r.get('name')) + ' ' + ' '.join(r.get('aliases') or ()) for r in facts.raw.get('menu') or () if isinstance(r, dict)))
        if m[1] not in known and not re.search(r'если|спрос|уточн|сотрудник', s):
            return [('unknown_item_claim', '«%s»: такого нет ни в меню, ни в составах' % m[0])], frozenset()
    m = re.search(r'(?<![^\W\d_])(?:хит(?:\s+(?:недели|сезона|продаж|месяца))?|самы[йе]\s+популярн\w*|бестселлер\w*|бер(?:ут|ет)\s+(?:все|чаще\s+всего)|чаще\s+всего\s+(?:берут|заказывают))(?![^\W\d_])', c.s)
    if m and not neg:
        return [('promise_without_effect', '«%s»: данных о продажах нет' % m[0])], frozenset()
    return [], frozenset()


_T_TAKE_WORDS = frozenset('да конечно можно приготовим сделаем с собой навынос на вынос нальем вам разумеется любой напиток в стакан'.split())
_T_GONE_WORDS = frozenset('у нас нет сейчас к сожалению увы сегодня больше в меню совсем закончился закончилось закончилась закончились кончился кончилось уже пока'.split())
def _t_turn(c):
    """The edit of this turn in other words: denied, postponed, with an add-on nobody added."""
    facts, s = c.facts, c.text
    if c.question or c.cond or 'cart_changed' not in c.effects or 'notes_saved' in c.effects:
        return [], frozenset()
    change = facts.cart_change or {}
    added, removed, codes = change.get('added') or {}, change.get('removed') or {}, {x[2] for x in c.spans}
    said = '«%s»: ' % c.s.strip()[:50]
    denied = re.search(r'не\s+(?:получ\w*|удал\w*|вышло|смогл\w*|могу)\s+(?:[^\W\d_]+\s+)?(добав\w*|убрать|удалить)|(добавить|убрать|удалить)\s+(?:~+\s+)?не\s+(?:получ\w*|удал\w*|вышло|смогл\w*|могу)', s)
    if denied and len(codes) == 1:
        if codes <= set(added if (denied[1] or denied[2]).startswith('добав') else removed):
            return [('outcome_mismatch', said + 'в этом ходе корзина изменилась: ' + _g_change_text(facts))], frozenset()
    if removed and not added and (re.search(r'(?<![^\W\d_])(?:сумма|итог|цена)\s+(?:[^\W\d_]+\s+)?(?:прежн\w*|та\s+же|не\s+(?:измен\w*|поменя\w*))(?![^\W\d_])', s) or len(codes) == 1 and codes <= set(
            removed) and not codes & set(_cart_counts(facts)) and re.search(r'(?<![^\W\d_])(?:уберу|удалю)\s+(?:позже|потом)|(?:пока|ещ[её])\s+(?:[^\W\d_]+\s+)?(?:он\s+|она\s+)?в\s+(?:заказ|корзин)', s)):
        return [('false_effect_claim', said + 'в этом ходе корзина изменилась: ' + _g_change_text(facts))], frozenset()
    m = _G_EDIT.search(s)
    if m and m['add'] and len(codes) == 1 and codes <= set(added) and not _G_NEG.search(s):
        mods = {x[3] for x in _mod_spans(c.s, facts, c.spans)} if facts.mods else set()
        have = {str(k) for row in _lines(facts.cart) if row.get('code') in codes for k in row.get('recipe') or row.get('modifiers') or ()}
        if mods and not have and re.search(r'~\s+(?:с|со|на)\s|(?<![^\W\d_])(?:с|со|на)\s+(?:овсян|сироп|двойн|дополнит)', s):
            return [('false_effect_claim', said + 'добавка к этому напитку не отмечена')], frozenset()
    return [], frozenset()


_T_RULES = (_t_turn, _t_state, _t_cancel, _t_change, _t_go, _t_pay, _t_money, _t_health, _t_human, _t_rest)


def _truth_violations(s, raw, facts, effects, spans):
    """(hits, codes proved by the data) of one sentence."""
    if facts.truth is None:
        return [], frozenset()
    claim = _Claim(s, raw, facts, effects, spans)
    hits, proved = [], frozenset()
    for rule in _T_RULES:
        found, dropped = rule(claim)
        hits += found
        proved |= dropped
    return hits, frozenset() if hits else proved


# -- what the guest still hears when everything was cut ---------------------
_T_EMPTY = _wrx(r'хорошо|поняла|понял|вас|спасибо|пожалуйста|если|появятся|вопросы|пишите|обращайтесь|рада|помочь|всегда|здравствуйте|добрый|день|вечер|отлично|конечно|ладно|ясно|принято|'
                r'подскажу|с|удовольствием|готова|что|еще|буду|на|связи|чем|могу|да|нет|ок|окей|договорились|и|а|вам|будут|останутся|возникнут|напишите|приходите')


def _truth_order_line(order):
    return 'Заказ №%s %s.' % (order['id'], 'отмечен выданным' if order['status'] == 'issued' else _T_RU[order['status']])


def _topic_texts(facts, effects):
    """Short truths from the code's data on the topic of the guest's question, best first."""
    truth = facts.truth or {}
    if effects - {'estimate', 'notes_saved', 'arrival_noticed'} or facts.pending is not None and (facts.pending.get('kind') or '').startswith('cancel'):
        return                              # the code block of this turn already answers
    yield from _menu_truth(facts)
    order, booking = truth.get('order') or {}, truth.get('booking') or {}
    live, cart, q = order.get('status') in _T_LIVE, _total(facts.cart), set(truth.get('q') or ())
    table = bool('table' in facts.ask and booking)
    asked = [(m.get('code'), m.get('name'), _int(m.get('price_rub'))) for m in facts.mentioned if _int(m.get('price_rub')) is not None]
    if truth.get('plain') and len(asked) == 1:
        asked.append((truth['plain']['code'], truth['plain']['name'], truth['plain']['price_rub']))
    if (truth.get('health') or 'allergy' in facts.ask) and not truth.get('change'):
        for code, name, _ in asked[:1]:
            if facts.ingredients.get(code):
                yield '%s: %s. Безопасность для здоровья подтвердить не могу — уточните у сотрудника кофейни.' % (name, ', '.join(facts.ingredients[code]))
        yield 'Безопасность для здоровья подтвердить не могу. Назовите напиток — перечислю состав, остальное уточните у сотрудника кофейни.'
    if 'cancel' in facts.ask or truth.get('refuse'):
        mine = booking and (table or not order)
        row = booking if mine else order
        what = 'Заявка на столик №%s' % row.get('id') if mine else 'Заказ №%s' % row.get('id')
        state, until = (row.get('cancel') or {}).get('can'), (row.get('cancel') or {}).get('until')
        if row.get('status') == 'cancelled':
            yield '%s %s.' % (what, 'отменена' if mine else 'отменён')
        elif row and state and until:
            yield '%s можно отменить до %s, пока %s не начали готовить.' % (what, until, 'его') if not mine else 'Заявку на столик №%s можно отменить до %s.' % (row['id'], until)
        elif row:
            yield '%s %s. Отменить здесь уже нельзя — обратитесь к сотруднику кофейни.' % (what, (_T_RU_TABLE if mine else _T_RU)[row['status']])
        else:
            yield 'Отменить заказ можно в первые 5 минут после оформления, пока его не начали готовить.'
    if truth.get('change') and live and not cart:
        yield '%s Изменить его здесь нельзя: попросите сотрудника кофейни или оформите отдельный заказ.' % _truth_order_line(order)
    if 'paid' in q or 'pay' in facts.ask:
        if live and 'paid' in q:
            yield 'Отметки об оплате нет. Заказ №%s на %s ₽ оплачивается на месте, наличными или картой.' % (order['id'], order.get('total_rub'))
        yield 'Оплата на месте, наличными или картой.'
    if table:
        if live and (q & {'ready', 'prep'} or truth.get('both')):
            yield '%s Заявка на столик №%s %s.' % (_truth_order_line(order), booking['id'], _T_RU_TABLE[booking['status']])
        yield 'Заявка на столик №%s %s.' % (booking['id'], _T_RU_TABLE[booking['status']])
    elif truth.get('mine') and booking and not order and not cart:
        yield 'Заявка на столик №%s %s.' % (booking['id'], _T_RU_TABLE[booking['status']])
    if order and (q - {'paid'} or truth.get('mine') or 'status' in facts.ask or 'active' in facts.about or truth.get('go') and not cart or 'number' in facts.about):
        if cart:
            yield '%s Напитки в корзине на %s ₽ ещё не оформлены.' % (_truth_order_line(order), cart)
        yield _truth_order_line(order)
    if not live and cart and (truth.get('go') or q & {'ready', 'acc', 'reg', 'prep'} or 'status' in facts.ask):
        yield 'Заказ ещё не оформлен, напитки на %s ₽ пока в корзине.' % cart
        yield 'Заказ ещё не оформлен, напитки пока в корзине.'
    if truth.get('minus'):
        yield 'Без этого напитка в корзине останется на %d ₽.' % truth['minus']['total_rub']
        yield '%s: корзина без этого напитка — %d ₽.' % (facts.item_name(truth['minus']['code']), truth['minus']['total_rub'])
    budget = _int(truth.get('budget'))
    menu = [r for r in facts.raw.get('menu') or () if isinstance(r, dict) and _int(r.get('price_rub'))]
    prices = sorted({_int(r['price_rub']) for r in menu})
    if budget and cart:
        rest = budget - cart
        yield 'В корзине %d ₽: %s.' % (cart, 'хватит, останется %d ₽' % rest if rest > 0 else 'хватит ровно' if rest == 0 else 'на эту сумму не хватит')
    elif budget and prices:
        yield 'Хватит на любой напиток: самый дорогой стоит %d ₽.' % prices[-1] if budget >= prices[-1] else 'Напитки в меню от %d до %d ₽.' % (prices[0], prices[-1])
    mods = truth.get('mods') or ()
    if len(mods) == 1:
        name = {'oat_milk': 'Овсяный напиток', 'extra_espresso': 'Дополнительный эспрессо'}.get(mods[0]['code'], 'Сироп')
        yield '%s: доплата %d ₽ за чашку.' % (name, mods[0]['price_rub'])
    if truth.get('dayprice') or 'benefit' in facts.ask and not truth.get('compare'):
        yield 'Цены не зависят от времени суток, скидок сейчас нет.'
    if len(asked) > 1 and (truth.get('compare') or truth.get('cost')):     # one price: the code's own answer
        yield '. '.join('%s — %d ₽' % (name, price) for _, name, price in asked[:3]) + '.'
    place = facts.place or {}
    if ('hours' in facts.about or truth.get('hours')) and place.get('hours'):
        yield 'Работаем %s.' % place['hours']
    if 'address' in facts.about and place.get('address'):
        yield 'Адрес: %s.' % ', '.join(x for x in (place.get('city'), place['address']) if x)


def _topic_text(facts, effects):
    if facts.truth is None:
        return None
    keep = facts.said, facts.next_plain
    try:
        for text in _topic_texts(facts, effects):
            if not _check(text, facts, effects)[0]:
                return text
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    finally:
        facts.said, facts.next_plain = keep
    return None


def _truth_remainder(safe, facts, effects):
    """After the cut: an empty or merely polite remainder gives way to the truth
    on the guest's topic; «Хорошо, поняла вас» never answers an unmet request."""
    if facts.truth is None:
        return safe
    if safe is not None and re.search(r'[^\W\d_]{2,}|\d', _T_EMPTY.sub(' ', _plain(safe))):
        return safe
    text = _topic_text(facts, effects)
    if text is not None:
        return text
    unmet = (facts.truth.get('change') or facts.truth.get('go') or facts.truth.get('refuse')) and not effects & _T_EFFECTS and not facts.cancel_live
    return None if unmet else safe


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# «Да, какао можно сделать тёплым, не горячим» while the guest's warm wish is still open in FACTS
# (facts["wishes"]: no cart / draft / offer line of that drink carries warm after this turn's plan)
# promises in words what no operation did. Only with such an open wish, only an assertive sentence:
# questions, «пока без отметки «тёплое»», «warm нет», «нельзя» and taste words («тёплый пряный вкус»)
# are not claims.
# ---------------------------------------------------------------------------
_WARM_CLAIM = re.compile(r'(?<![^\W\d_])(?:тепл(?:ый|ым|ое|ая|ую|ой|ого|ом|ые|ыми|ых|ее|еньк[^\W\d_]*)|потеплее|'
                         r'негоряч[^\W\d_]*|не\s+(?:очень\s+|слишком\s+|сильно\s+)?горяч[^\W\d_]*)(?![^\W\d_])')
_WARM_TASTE = re.compile(r'^\s*(?:[^\W\d_]+\s+)?(?:вкус|аромат|нот[ко]|оттен|пряност|цвет|послевкус|атмосфер|'
                         r'обстановк|при[её]м|встреч|слов|пожелан)')
_WARM_NOT = re.compile(r'(?<![^\W\d_])(?:без|нет|нельзя|невозможно|пока\s+не|ещ[её]\s+не|не\s+(?:отмеч|указ|добав|'
                       r'стоит|примен|сдела|получ|мож|мог|дела|быва|предусм|выйд|смож|отмет|учт|поставл))')


def _warm_open(facts):
    """Open warm wishes of FACTS whose drink has no warm line (double check)."""
    wishes = facts.raw.get('wishes') if isinstance(facts.raw, dict) else None
    open_ = []
    for wish in wishes if isinstance(wishes, list) else ():
        if not isinstance(wish, dict) or not wish.get('warm') or wish.get('allowed') is False:
            continue
        code = wish.get('code')
        warm = [line for _, line in facts.lines if (code is None or line.get('code') == code)
                and 'warm' in (line.get('recipe') or line.get('modifiers') or [])]
        if not warm:
            open_.append(wish)
    return open_


def _warm_claim(s, raw, facts):
    if _is_question(raw) or not _warm_open(facts):
        return []
    for m in _WARM_CLAIM.finditer(s):
        if _WARM_TASTE.match(s[m.end():]):
            continue
        rest = s[:m.start()] + ' ' + s[m.end():]
        if _WARM_NOT.search(rest):
            return []
        return [('false_effect_claim', '«%s»: тёплый (warm) не применён ни к одной позиции — не обещайте его; '
                 'честно: пока без отметки «тёплое»' % m[0])]
    return []


# ---------------------------------------------------------------------------
# what the model offers is compared with the catalogue the way prices are. The rule is the STRUCTURE
# of the claim — «есть / попробуйте / могу добавить / у нас / … ₽» and the names in its slot — plus
# the catalogue words of this turn's facts (menu, composition, add-ons). There is no list of «all
# foods»: a name in the slot that is neither a catalogue word nor an ordinary word of a conversation
# (_M_FREE, _M_QUALITY) is unknown and is not offered. _M_FOOD helps the morphology only («омлет» is
# not a verb); without it the rule works the same. A denial («каши нет»), a question («вы имели в виду
# десерт?»), a comparison and an explanation («капучино — эспрессо с молоком») offer nothing.
# ---------------------------------------------------------------------------
_M_TOKEN = re.compile(r'~+|[^\W\d_]+(?:[-‐–][^\W\d_]+)*|\d+(?:[.,]\d+)?|₽|%|[,;:()«»"„“”!?.…+/]|[—–-]')
_M_ENDING = re.compile(r'(?:ыми|ими|ого|его|ому|ему|ами|ями|иях|иям|ый|ий|ой|ая|яя|ое|ее|ые|ие|ую|юю|ым|им|ых|их|ом|ем|ах|ях|ам|ям|ов|ев|ей|ью|ия|ии|ию|ь[яеию]|а|я|о|е|ы|и|у|ю|ь|й)$')
_M_CORES = {}


def _m_core(word):
    """The part of a word that survives declension and «ваниль → ванильный»."""
    core = _M_CORES.get(word)
    if core is None:
        base = _squash(word)
        core = _M_ENDING.sub('', base)
        core = core if len(core) >= 3 else base
        short = re.sub(r'(?:ьн|ичн|очн|енн|ов|ев|н)$', '', core)
        core = re.sub(r'^(?:слив(?:к|ок|оч)?)$', 'сливк', re.sub(r'^молоч$', 'молок', short if len(short) >= 4 else core))
        if len(_M_CORES) > 8000:
            _M_CORES.clear()
        _M_CORES[word] = core
    return core


def _m_cores(text):
    return frozenset(_m_core(w) for w in text.split())


_M_HAVE = frozenset('есть имеется имеются бывает бывают найдется найдутся появился появилась появилось появились завезли привезли держим продаем продается '
                    'продаются включая остался осталась осталось остались'.split())
_M_OFFER = frozenset('попробуйте попробовать возьмите берите взять берут закажите заказать советую посоветую посоветовать рекомендую порекомендую предлагаю '
                     'предложу предложим предложить угощайтесь выбирайте выбрать выберите подойдет подойдут хотите желаете'.split())
_M_ADD = frozenset('добавить добавлю добавим добавьте добавляем положить положу положим посыпать посыплем посыплю налить нальем украсим'.split())
_M_MAKE = frozenset('готовим готовят готовит делаем делают сделаем сделаю сделать приготовить приготовим приготовлю варим сварим сварить подаем подадим подают '
                    'печем выпекаем'.split())
_M_GONE = frozenset('закончился закончилась закончилось закончились кончился кончилась кончились разобрали раскупили'.split())
_M_FRAMES = _M_HAVE | _M_OFFER | _M_ADD | _M_MAKE
_M_BREAK = frozenset('но а зато однако если когда чтобы потому поэтому который которая которое которые которого которую он она оно они его ее их чем ведь хотя '
                     'пока что кто где куда как какой какая какое какие это поскольку'.split())
_M_PREP = frozenset('для к ко в во у по за от до при о об обо под над между через после перед из изо без вместо кроме около возле помимо среди насчет про'.split())
_M_STOP = frozenset('''и или либо да нет не ни же ли бы уже еще также тоже только лишь вам вас нам нас мне меня вы мы я ты наш наша наше наши нашу нашего нашей нашим
нашими наших ваш ваша ваше ваши вашу вашего вашей вашим вашему свой свою свое свои своего своим своей все весь вся всю всего всех всем любой любая любое любые любую
любого любым любом один одна одно одну одного одним два две двух три трех четыре пять шесть семь восемь девять десять двадцать двойной двойная двойную несколько
много мало немного чуть очень самый самая самое самые самого самую какой-нибудь какую-нибудь какое-нибудь какие-нибудь что-нибудь что-то чего-нибудь кое-что ничего чего
сегодня сейчас всегда обычно пожалуйста конечно здесь тут там например именно просто прямо сразу вместе отдельно дополнительно сверху внутри больше меньше лучше
такой такая такое такие такую другой другая другое другие другую каждый каждая каждое каждую каждого этот эта эти эту этого этом этой плюс минус увы хорошо отлично
можно нужно надо могу можем может теперь недавно скоро снова опять точно обязательно действительно пусть давайте ну вот так себе собой пару почти около ровно
скорее вполне довольно достаточно слегка особенно полностью целиком везде тогда затем потом сначала утром днем вечером ночью летом зимой осенью весной завтра
навынос плюсом минусом сам сама само сами оба обе против многие многих лишний доп мл гр нем ней ним них нему тем том той тому того та то те ту раз раза разу такого такому таким таких двумя тремя обоих обоим первым'''.split())
# Ordinary nouns of this conversation: none of them is something to eat or drink.
_M_FREE = _m_cores('''вопрос вопросик вариант варианты вариантов выбор возможность смысл разница отличие время времени минута минут минутка секунда скидка акция бонус столик столики столиков
стол место места мест парковка стоянка заявка заявку заказ корзина корзинка номер меню каталог позиция пункт раздел категория список перечень напиток напитка напитки напитков
питье кофеек кофейня кофейни кофеин чашка чашечка чашек чашечек стакан стаканчик кружка порция объем размер литр миллилитр грамм градус цена цен стоимость сумма итог итого
доплата оплата наценка рубль рублей деньги денег карта наличные терминал чек сдача бюджет вкус аромат нотка ноты ноткой нота оттенок оттенки послевкусие баланс характер настроение
горчинка кислинка сладость крепость мягкость нежность терпкость плотность текстура пенка пенкой пузырьки тепло свежесть бодрость энергия уют основа база состав рецепт рецептура ингредиент компонент
пропорция доля часть половина добавка добавки добавок сироп молоко сахар сахарок трубочка трубочек салфетка салфеток крышка крышек крышечка держатель размешиватель палочка упаковка пакет
лед льда льду льдом вода воды кипяток стойка выход адрес набережная канал метро город улица дом питомец питомцем собака коляска розетка розетки розеток уборная уборную туалет вай-фай вайфай интернет
гость гости гостей человек люди друг друзья друзей компания ребенок ребенка ребенку дети детей детям бариста сотрудник персонал помощник помощница бот команда коллега коллеги врач день дни дня дней утро вечер ночь час часы часов полчаса
неделя сезон лето зима осень весна погода дорога прогулка работа встреча отдых помощь совет подсказка рекомендация пожелание просьба предпочтение комментарий отметка уточнение информация данные сведения
подробность деталь ответ фото фотография картинка снимок снимки условие правило причина повод случай пример шаг вид виды размерчик тип сорт сорта зерно зерна зерен обжарка помол шот экстра нюанс момент особенность мнение
преимущество классика новинка новость хит популярность фаворит альтернатива замена аналог вариация комбинация сочетание пара тройка штука штук единица аллергия аллергик непереносимость ограничение противопоказание
безопасность гарантия риск след следы следов удовольствие радость любовь душа здоровье сила силы мысль идея идей идеи идею дело имя вещь мелочь зонт доставка самовывоз выдача готовность приготовление оформление подтверждение
отмена возврат статус график режим ассортимент предложение линейка кухня кофемашина начало конец середина верх низ сторона
очередь запас остаток наличие продажа заведение набор бронь зона музыка концерт шутка слово слова слов фраза язык тема история секрет сюрприз подарок праздник событие порошок заваривание горечь букет градация спектр
край запах контраст яркость насыщенность легкость глубина густота сливочность белок белка лактоза глютен казеин аллерген аллергены калория калорий ккал жир углевод энергетика старт финиш фон фигура масштаб разговор переписка чат сообщение кнопка кнопку ссылка
шанс сложность проблема ошибка путаница недоразумение претензия благодарность терпение внимание желание интерес цель задача план ситуация учет год рождение адреса вывеска дверь окно
количество число сумма счет половинка добавление объемы литраж стаканчики понедельник вторник среда четверг пятница суббота воскресенье выходной выходные будни январь декабрь москва петербург
мама папа сын дочка дочь муж жена подруга девочка мальчик малыш малыша взрослый питер спб россия анна аромата послевкусия''')
# Qualities: how a drink feels, not what is in it.
_M_QUALITY = _m_cores('''вкусный вкусненький мягкий нежный легкий крепкий сладкий горький горьковатый кислый кисловатый кисло-сладкий сладковатый терпкий насыщенный яркий плотный густой воздушный бархатистый
шелковистый сливочный молочный кофейный чайный травянистый горячий холодный теплый прохладный ледяной летний зимний осенний весенний утренний вечерний дневной ночной уютный
домашний спокойный ровный классический традиционный обычный привычный стандартный базовый простой интересный необычный оригинальный отличный хороший прекрасный замечательный чудесный приятный любимый популярный
известный идеальный подходящий удачный универсальный надежный верный безопасный полезный сытный большой маленький небольшой средний последний первый второй третий четвертый пятый шестой следующий предыдущий новый старый прежний
актуальный текущий готовый свежий дополнительный отдельный общий полный пустой целый разный различный похожий близкий нужный возможный доступный свободный бесплатный платный дешевый дорогой недорогой бюджетный
выгодный темный светлый прозрачный натуральный настоящий чистый единственный главный основной важный точный конкретный короткий длинный быстрый медленный поздний ранний бодрый
выразительный деликатный тонкий глубокий городской банковский онлайн ароматный душистый газированный сильный слабый алкогольный безалкогольный добавленный личный индивидуальный временный постоянный
сдержанный богатый дополняющий согревающий освежающий бодрящий сбалансированный горячие минимальный максимальный меньший больший лучший худший остальной всякий иной собственный планируемый ежедневный круглосуточный
самостоятельный правильный удобный любопытный серьезный особый особенный редкий нормальный десертный плановый одинаковый единый порошковый кофейно-молочный чайно-молочный прошлый ближайший будущий оставшийся иной''')
_M_ADJ = re.compile(r'[^\W\d_-]{2,}(?:-[^\W\d_]+)?(?:ый|ий|ой|ая|яя|ое|ее|ые|ие|ую|юю|ого|его|ому|ему|ым|им|ых|их|ыми|ими|ом|ем|ье|ьем|ью)(?:ся)?')
_M_PARTICIPLE = re.compile(r'(?:\w+(?:[аяую]щ|вш|ейш|айш|еньк|оньк|ист|оват|еват|тельн|ическ)|(?:при|под|на|вы|за|с|об|до|из|пере|раз|рас|от|по|свеже|не)\w{2,}[аяе]нн)(?:ый|ий|ой|ая|ое|ее|ые|ие|ую|ого|его|ому|ему|ым|им|ом|ем|ых|их|ыми|ими)(?:ся)?')
_M_RELATIVE = re.compile(r'\w*[^\W\d_]{2}(?:[оеь]в|[иеь]?н|[оая]н|янн|[иоы]чн|ск|шк|з)(?:ый|ий|ой|ая|ое|ее|ые|ие|ую|ого|его|ому|ему|ым|им|ом|ем|ых|их|ыми|ими|ье|ьем)')
_M_COUNT = re.compile(r'(?:дв|тр|четвер|пятер|шестер|семер|восьмер|девятер|десятер)(?:оих|оим|оими|оем|оих|ых|ым|ыми|о)|\w+(?:надцат|десят)[иью]\w?|пят[иью]\w?|шест[иью]\w?|сем[иью]\w?|восьм[иью]\w?|десят[иью]\w?|сто|сот\w*|тысяч\w?')
_M_ABSTRACT = re.compile(r'\w{2,}(?:[^с]ность|[^с]ности|ностью|ание|ания|анию|анием|аний|[^ь]ения|[^ь]ению|[^ь]ением|[^ь]ений|[^ь]ение|[ая]ци[яиюей]+|ств[оауе]м?|изм\w?|тел[ьяию]\w?)')
_M_VERB = re.compile(r'\w+(?:ться|тся|лся|лась|лось|лись|юсь|усь|емся|имся|йся|йтесь|итесь|[аяеиоыу]ть|[рз]ти|йти|чь|[аяеуи]ют|[^\W\d_]{2}ят|[аяу]ет|йте|ите|ьте|[^\W\d_][рдсзжч]ете|ешь|ишь|[аяиеыу]л[аои]|[кгшбпрзс]л[аи]|[кгшб]ло|[аяу]ем|[влнрмбпдтжчшщз]им|'
                     r'[жшчщд]ем|[аяеи]ю|[блмпвн]лю|(?:[дтзр]|ств)ую)|[^\W\d_]{3,}[ие]т|[^\W\d_]{2,}[жшчщ]ат|(?:за|при|под|вы|об|из|пере|раз|рас|от|ука|вклю|сдел|собр|офор|доба)\w{2,}(?:[аяе]н|ят)[аоы]?|хорош[аои]?|нужен|нужн[аы]|готов[аоы]?|жд[еу]т|\w*(?:вечу|учту|лечу|крыт[аоы]?|шел|бран[аоы]?|дан[аоы]?)|рад[аы]?|сможет|смогу|бывал|идет|дает|выйдет|пойдет|будет|будут|будем|зависит|'
                     r'значит|подойду|приду|жду|ждем|хочу|вижу|знаю|помогу|покажу|подскажу|скажу|напишу|проверю|уточню|мягче|слаще|крепче|дешевле|дороже|легче|гуще|ярче|принесу|посижу|буду|кладут|кладем|бывает|нравится|мож(?:ет|ем)|'
                     r'указан\w?|включен\w?|(?:не)?(?:пуст|открыт|закрыт|свобод(?:е)?н|доступ(?:е)?н|вер(?:е)?н|важ(?:е)?н|вид(?:е)?н|прав|актуал(?:ь|е)н|извест(?:е)?н|поня(?:т|те)н|возмож(?:е)?н|жив|цел|прост|прос|сво[йя]ствен|похож|одинаков|велик|мал)[аоы]?|нежен|сладок|легок|мягок|сыт\w*')
_M_ADVERB = re.compile(r'\w{2,}(?:енно|льно|тно|рно|жно|чно|шно|зно|сно|нно|вно|вко|гко|чески|ийски|ее|[ёе]е|ше|же|че|ще)|само|по-\w+')
# A help for the morphology only: names that look like verbs, adverbs or adjectives.
_M_FOOD = re.compile(r'(?:омлет|салат|бисквит|рулет|паштет|щербет|сорбет|цикори|кускус|котлет|винегрет|мюсли|трюфел|суши|кола$|колу$|колой$|масл|сало$|морожен|пирожн|пюре|печень|варень|компот)\w{0,4}')
_M_HEADS = re.compile(r'(?P<syrup>сироп\w*|топпинг\w*)|(?P<milk>молок[оаеу]|молоком|молочк\w+)|(?P<tea>ча(?:й|я|ю|ем|е|и|ев|ям)|чаек)|(?P<drink>кофе|напит(?:ок|к\w+)|зерн\w*|вод[аыуе])')
_M_MILKS = _m_cores('овсяное обычное коровье цельное растительное молочное')
_M_BERRY = _m_cores('ягодный фруктовый ягода ягоды')
_M_VOCAB = {}


def _m_in(word, cores):
    core = _m_core(word)
    return core in cores or len(core) >= 4 and any(
        len(x) >= 4 and (core.startswith(x) or x.startswith(core)) and abs(len(x) - len(core)) <= 2 for x in cores)


def _m_vocab(facts):
    """Catalogue words of this turn by what they may describe."""
    menu = [r for r in facts.raw.get('menu') or () if isinstance(r, dict)]
    key = (tuple((r.get('code'), r.get('name')) for r in menu), tuple(x[2] for x in facts.mods), repr(facts.ingredients), repr(facts.place))
    vocab = _M_VOCAB.get(key)
    if vocab is None:
        place = facts.place or {}

        def words(*texts):
            return {_m_core(w) for t in texts for w in re.findall(r'[^\W\d_]{3,}', _plain(str(t or '')))}
        names = {r.get('code'): words(r.get('name'), *(r.get('aliases') or ())) for r in menu}
        own = {code: names[code] | words(*(facts.ingredients.get(code) or ())) for code in names}
        for r in menu:
            if 'чай' in _plain(str(r.get('name') or '')).split():
                own[r.get('code')] |= _M_BERRY
        mods = words(*(x[2] for x in facts.mods))
        syrup = words(*(x[2] for x in facts.mods if 'ироп' in x[2]), *(i for v in facts.ingredients.values() for i in v if 'ироп' in str(i)))
        tea = _M_BERRY | {w for r in menu if 'чай' in _plain(str(r.get('name') or '')).split() for w in own[r.get('code')]}
        every = set().union(*names.values()) if names else set()
        near = {code: own[code].union(*(own[x] for x in own if names[code] & own[x])) for code in own}
        titles = [words(x) for x in [x[2] for x in facts.mods] + [a for r in menu for a in (r.get('name'), *(r.get('aliases') or ()))]]
        vocab = {'titles': titles, 'own': own, 'with': near, 'names': every, 'mods': mods, 'syrup': syrup, 'tea': tea, 'place': words(*place.values()), 'all': (every | mods | syrup | _M_BERRY).union(*own.values())}
        _M_VOCAB.clear()
        _M_VOCAB[key] = vocab
    return vocab


def _m_tokens(s, spans):
    """[(kind, text, start, end, code)]; kind: item | num | word | punct."""
    text = s
    for a, b, *_ in spans:
        text = text[:a] + '~' * (b - a) + text[b:]
    out = []
    for m in _M_TOKEN.finditer(text):
        t = m[0]
        if t[0] == '~':
            for a, b, code, _ in spans:
                if m.start() <= a < m.end():
                    # «вишнёвый сироп»: the alias of a drink used as an adjective of another thing
                    adj = _M_ADJ.fullmatch(s[a:b]) and (_M_HEADS.match(s[b:].lstrip()) or any(x[0] == b + 1 for x in spans))
                    out.append(('word' if adj else 'item', s[a:b], a, b, None if adj else code))
        else:
            out.append(('num' if t[0].isdigit() else 'word' if t[0].isalpha() else 'punct', t, m.start(), m.end(), None))
    return out


def _m_kind(word, vocab):
    """stop | free | known | quality | adj | verb | noun for one word of a slot."""
    if word in _M_STOP or len(word) < 3 or _M_COUNT.fullmatch(word) or _word_value(word)[0]:
        return 'stop'
    if not re.search(r'[а-я]', word):
        return 'free'                       # «wi-fi»: no look-alike reading, no claim
    core = _m_core(word)
    if core in _M_FREE or core in vocab['place']:
        return 'free'
    if _M_FOOD.fullmatch(word) and not _m_in(word, vocab['all']):
        return 'noun'
    if core in _M_QUALITY and _M_ADJ.fullmatch(word):
        return 'quality'
    if _m_in(word, vocab['all']):
        return 'known'
    if _M_VERB.fullmatch(word) or _M_ADVERB.fullmatch(word):
        return 'verb'
    if _M_ABSTRACT.fullmatch(word):
        return 'free'
    if _M_ADJ.fullmatch(word) and not re.search(r'(?:ом|ем|ой|ей|ью)$', word):
        return 'quality' if _M_PARTICIPLE.fullmatch(word) else 'adj'
    return 'noun'


def _m_slot(tokens, i, vocab, *, add=False, topic=None):
    """The first unknown name in the slot that starts at token i: (text, index) or None."""
    n, waiting, domain, head, seen, skip, with_ = len(tokens), [], None, None, False, False, False

    def judge(cores, at):
        """The adjectives before a noun are judged by what that noun may be."""
        for word, where, kind in waiting:
            if cores == 'taste' or kind == 'quality':
                continue
            if not _m_in(word, cores) if cores is not None else kind == 'adj' and _M_RELATIVE.fullmatch(word) and not _m_in(word, vocab['all']):
                return word, where
        waiting.clear()
        return None

    def tail():
        # «раф цитрусовый»: an adjective after the drink is judged by the drink
        return domain | vocab['syrup'] if head == 'item' else _M_MILKS | vocab['mods'] if base else topic

    k, base = i, False
    while k < n:
        kind, t, a, b, code = tokens[k]
        bad = None
        if kind == 'punct':
            if t in '.!?…;)(':
                break
            if t in '«"„“':
                end = next((q for q in range(k + 1, n) if tokens[q][1] in '»"“”'), n)
                inner = tokens[k + 1:end]
                title = frozenset(_m_core(w) for x in inner for w in re.findall(r'[^\W\d_]{3,}', x[1]))
                if head is not None and any(x[0] == 'word' for x in inner) and not any(title <= x for x in vocab['titles']):
                    return ' '.join(x[1] for x in inner), k + 1
                k += 1
                continue
            if t == '-' and k and tokens[k - 1][0] == 'item' and tokens[k - 1][3] == a and k + 1 < n and tokens[k + 1][2] == b and tokens[k + 1][1] not in ('кофе', 'напиток'):
                return tokens[k - 1][1] + '-' + tokens[k + 1][1], k   # «матча-тоник»: a compound the menu does not have
            if t in '—–-:':
                bad = judge(None, k)
                skip = with_ = False
                if bad or seen and t != ':':
                    break
            elif t == ',':
                if k == i:
                    break
                bad = judge(tail(), k)
                skip = with_ = False
                head = None
                nxt = next((x for x in tokens[k + 1:k + 4] if x[1] not in ('и', 'или', 'либо', 'также', 'еще', 'даже')), None)
                if bad or nxt is None or nxt[0] == 'punct' or nxt[1] in _M_BREAK or nxt[1] in _M_PREP or nxt[0] == 'word' and (
                        nxt[1] in _M_FRAMES - {'включая'} or _m_kind(nxt[1], vocab) == 'verb'):
                    break
            k += 1
            continue
        if kind == 'num':
            k += 1
            continue
        if kind == 'item':
            own = vocab['own'].get(code) or set()
            bad = None if skip else judge(topic if k and tokens[k - 1][1] in ('и', 'или', 'либо') else own | vocab['syrup'] | vocab['mods'], k)
            waiting.clear()
            if bad:
                break
            seen, head, domain, skip = True, 'item', (vocab['with'].get(code) or own) | vocab['mods'], False
            k += 1
            continue
        if t in _M_BREAK:
            break
        if t in ('с', 'со', 'на'):
            bad = judge(None, k)
            if bad:
                break
            skip, with_ = False, True
            if t == 'на':                   # «на овсяном», «на сливках» name the base; «на выбор», «на завтрак» do not
                nxt = tokens[k + 1] if k + 1 < n else None
                base = bool(nxt and nxt[0] == 'word' and (_m_kind(nxt[1], vocab) in ('adj', 'known') or _M_RELATIVE.fullmatch(nxt[1])))
                near = tokens[k - 1][0] == 'item' or bool(_M_HEADS.fullmatch(tokens[k - 1][1])) if k > i else False
                skip = not base and not (near and nxt and nxt[0] == 'word' and not re.match(r'завтрак|обед|ужин|перекус|десерт|полдник|дорожк', nxt[1]))
            k += 1
            continue
        if t in ('из', 'изо') and head in ('milk', 'tea'):
            bad = judge(None, k)            # «молоко из батата», «чай из шиповника»
            if bad:
                break
            with_, k = True, k + 1
            continue
        if t in _M_PREP:
            bad = judge(None, k)
            if bad:
                break
            skip, with_ = True, False
            k += 1
            continue
        if t in ('и', 'или', 'либо', '+') or t in _M_STOP or t in ('₽', '%', '/'):
            k += 1
            continue
        cls = 'stop' if t in _M_FRAMES else _m_kind(t, vocab)
        if cls == 'verb' and not (base and _M_RELATIVE.fullmatch(t)):
            if re.match(r'по-(?!прежн|сво|друг|разн|мо|ваш|наш|домашн|хорош|быстр|тих|нов)', t) and seen and not with_:
                return t, k                 # «кофе по-восточному»
            break
        if cls == 'stop':
            k += 1
            continue
        as_adj = base and bool(_M_RELATIVE.fullmatch(t)) or cls in ('quality', 'adj') or cls == 'known' and _M_ADJ.fullmatch(t) and not re.search(r'(?:ом|ем|ой|ей|ью|ье)$', t) or with_ and cls in ('noun', 'known') and _M_ADJ.fullmatch(t) and k + 1 < n and tokens[k + 1][0] in ('word', 'item') \
            and tokens[k + 1][1] not in _M_STOP | _M_PREP | _M_BREAK
        if skip:                            # «для бодрости», «к десерту»: the object of a preposition is not offered
            skip = as_adj
            k += 1
            continue
        if as_adj:
            waiting.append((t, k, 'adj' if cls in ('noun', 'verb', 'known') and with_ else cls))
            k += 1
            continue
        m = _M_HEADS.fullmatch(t)
        if m:
            group = m.lastgroup
            cores = {'syrup': vocab['syrup'], 'milk': _M_MILKS, 'tea': vocab['tea'], 'drink': vocab['all']}[group]
            bad = judge(cores, k)
            if bad:
                break
            seen, head, domain = True, group, {'tea': vocab['tea'] | _M_MILKS, 'syrup': vocab['syrup'], 'milk': _M_MILKS}.get(group, vocab['all']) | vocab['mods']
            k += 1
            continue
        if cls == 'free':
            judge('taste', k)
            seen, head = True, None
            k += 1
            continue
        if cls == 'known':
            bad = judge(vocab['all'], k)
            limit = domain if with_ and domain is not None else vocab['names'] | vocab['mods'] | vocab['syrup'] if add else None
            if not bad and limit is not None and not _m_in(t, limit):
                bad = t, k
            if bad:
                break
            seen = True
            k += 1
            continue
        waiting.clear()
        return t, k
    else:
        bad = None
    return bad or judge(tail(), k)


# «у нас, к сожалению, нет»: an aside does not divide the clause.
_M_ASIDE = re.compile(r'\s*,\s*(?:к\s+сожалению|увы|конечно|пожалуйста|например|кстати|наверное|возможно|честно\s+говоря|по\s+желанию)\s*,(?=\s)')


def _m_ready(facts):
    """The whole catalogue is in the facts of this turn: names, composition, add-ons."""
    return bool(facts.menu_names and facts.ingredients and facts.mods)


def _m_clause(tokens, i, j):
    """Bounds of the comma clause that holds tokens i..j."""
    stop = lambda x: x[0] == 'punct' and x[1] in ',;:.!?…—–-()' or x[1] in ('но', 'а', 'зато', 'однако')
    while i > 0 and not stop(tokens[i - 1]):
        i -= 1
    while j < len(tokens) and not stop(tokens[j]):
        j += 1
    return i, j


def _m_denied(tokens, i, j):
    a, b = _m_clause(tokens, i, j)
    words = [t[1] for t in tokens[a:b]]
    return any(w in ('нет', 'нету', 'ни', 'нельзя', 'невозможно', 'отсутствует', 'отсутствуют') or
               w == 'не' and words[k + 1:k + 2] not in (['только'], ['просто']) for k, w in enumerate(words))


_M_TOPICS = tuple((name, re.compile(r'(?<![^\W\d_])(?:' + body + r')(?![^\W\d_])')) for name, body in (
    ('syrup', r'сироп(?:ы|ов|ами|ах)|топпинг(?:и|ов)'), ('milk', r'молок[оаеу]|молоком'), ('tea', r'ча(?:и|ев|ями)')))
_M_NO_ITEM = re.compile(r'(?<![^\W\d_])(?:временно|пока|сейчас|сегодня)\s+не\s+(?:готовим|делаем|варим|подаем|продаем)|(?<![^\W\d_])не\s+(?:готовим|делаем|варим|подаем)\s+(?:временно|сегодня|сейчас)')
_M_SIZED = re.compile(r'(?<![^\W\d_])(?<!самый )(?<!самая )(?<!самое )(?:маленьк|больш|средн)(?:ий|ая|ой|ое|ие|ую|их)\s+(?:и\s+(?:больш|маленьк|средн)\w+\s+)?$')
_M_SIZES = re.compile(r'(?<![^\W\d_])(?:(?:два|три|разных|нескольких|двух|трех|разные|несколько)\s+(?:размер|объем)\w*|в\s+(?:разных\s+)?(?:размерах|объемах)|(?:маленьк|средн)\w+\s*[,—–-]?\s*(?:и|или|\d+)\s.*больш\w+)(?![^\W\d_])')


def _m_state(s, facts, spans, question):
    """Closed facts of one position: it is in the menu, in one size, with its own add-ons."""
    if question:
        return []
    items = [x for x in spans if x[2] in facts.ingredients]
    neg = re.search(r'(?<![^\W\d_])(?:нет|не|ни|один|одного|одном|единственн\w*)(?![^\W\d_])', s)
    if items and _M_NO_ITEM.search(s):
        return [('unknown_item_claimed_available', '«%s» есть в меню — не говорите, что его не готовят' % facts.item_name(items[0][2]))]
    if not neg:
        m = re.search(r'(?<![^\W\d_])(?:xs|xl|xxl|хл|[sml](?=\s*[,и/]\s*[sml]))(?![^\W\d_])', s)
        if m and (items or facts.mentioned):
            return [('unknown_item_claimed_available', '«%s»: у каждого напитка один размер' % m[0])]
        m = re.search(r'молок\w*\D{0,12}\d+(?:[.,]\d+)?\s*%', s)
        if m:
            return [('unknown_item_claimed_available', '«%s»: жирность молока в каталоге не указана' % m[0][:40])]
        sized = next((x for x in items if _M_SIZED.search(s[:x[0]])), None)
        if sized or _M_SIZES.search(s) and (items or facts.mentioned):
            size = {str(r.get('code')): str(r.get('volume') or '') for r in facts.raw.get('menu') or () if isinstance(r, dict)}
            own = re.sub(r'\D', '', size.get(sized[2], '')) if sized else ''
            if not (own and re.search(r'(?<!\d)' + own + r'(?!\d)', s) and len(set(re.findall(r'(\d+)\s*мл', s))) < 2):
                return [('unknown_item_claimed_available', 'у напитка один размер%s — другого в каталоге нет' % (' (%s мл)' % own if own else ''))]
    return []


def _menu_claims(s, raw, facts, spans):
    """an offered name that the catalogue of this turn does not have."""
    if not _m_ready(facts):
        return []
    s = _M_ASIDE.sub(lambda m: ' ' * len(m[0]), s)
    question = _is_question(raw)
    hit = _m_state(s, facts, spans, question)
    if hit:
        return hit
    vocab, tokens = _m_vocab(facts), _m_tokens(s, spans)
    n = len(tokens)
    text = [t[1] for t in tokens]

    def verdict(found):
        if found is None or _m_denied(tokens, found[1], found[1] + 1):
            return None
        if question and re.search(r'(?<![^\W\d_])(?:нет|не\s+[^\W\d_]+)(?![^\W\d_])', facts.next_plain[:60]):
            return None                     # «Хотите кашу? Её у нас нет.»
        return [('unknown_item_claimed_available', '«%s» нет в каталоге — предлагать можно только позиции и добавки меню' % found[0][:40])]

    # What an adjective without its noun speaks of: «Какие сиропы есть?» — «Ореховый и имбирный».
    asked = facts.raw.get('menu_ask') if isinstance(facts.raw.get('menu_ask'), dict) else {}
    about = next((x for x, rx in _M_TOPICS if rx.search(s)), None) or asked.get('topic')
    topic = {'syrup': vocab['syrup'], 'milk': _M_MILKS, 'tea': vocab['tea']}.get(about)

    def before(k):
        a, _ = _m_clause(tokens, k, k)
        return _m_slot(tokens[:k], a, vocab, topic=topic)

    if not question and text[:1] and text[0] in ('с', 'со'):
        hit = verdict(_m_slot(tokens, 0, vocab))        # «С нашим печеньем», «Со взбитыми сливками»
        if hit:
            return hit
    verbs = 0
    for k, (kind, t, _, _, _) in enumerate(tokens):
        if kind == 'num' and k + 1 < n and text[k + 1] in ('₽', 'руб', 'рублей', 'рубля') and not question:
            hit = verdict(before(k))        # «Морковный торт — 320 ₽»
            if hit:
                return hit
            a, _ = _m_clause(tokens, k, k)
            if a == k and k and text[k - 1] in '—–-:':
                hit = verdict(_m_slot(tokens[:k - 1], _m_clause(tokens, k - 1, k - 1)[0], vocab))
                if hit:
                    return hit
        if kind == 'item' and not question or kind == 'item' and re.search(r'(?<![^\W\d_])(?:добав\w+|хотите|предлож\w+)(?![^\W\d_])', s):
            # «Какао хорошо с маршмеллоу», «раф с корицей»
            near = next((x for x in range(k + 1, min(n, k + 5)) if text[x] in ('с', 'со')), None)
            if near and not any(tokens[x][0] == 'punct' or text[x] in _M_PREP | _M_BREAK for x in range(k + 1, near)):
                hit = verdict(_m_slot(tokens, near, vocab))
                if hit:
                    return hit
        if kind != 'word':
            continue
        verbs += t in _M_FRAMES or _m_kind(t, vocab) == 'verb'
        start, back = None, False
        if t in _M_FRAMES:
            if question and t not in _M_OFFER | _M_ADD or k and text[k - 1] in ('не', 'ни', 'то', 'нечего') or text[k + 1:k + 2] == ['ли'] or \
                    set(text[max(0, k - 4):k]) & {'если', 'когда', 'чтобы', 'раз', 'что', 'чем', 'как', 'какой', 'какие', 'какое'}:
                continue
            start, back = k + 1, t not in ('готовит', 'готовят', 'делают', 'подают', 'берут', 'взять', 'хотите', 'желаете')
        elif t in _M_GONE and not question:
            back = True
        elif question:
            continue
        elif t in ('нас', 'стойки', 'стойке', 'витрине') and k and text[k - 1] in ('у', 'на') or t == 'меню' and k and text[k - 1] == 'в':
            start, back = k + 1, True
        elif t == 'можно' and text[k + 1:k + 2] and text[k + 1] in ('с', 'со', 'на'):
            start = k + 1
        if start is not None:
            while start < n and (text[start] in _M_STOP - {'и', 'не', 'нет', 'ни'} or text[start] == ',' and t in _M_HAVE and start + 1 < n and text[start + 1] not in _M_BREAK):
                start += 1
            hit = verdict(_m_slot(tokens, start, vocab, add=t in _M_ADD, topic=topic))
            if hit:
                return hit
        if back:
            at = k - 1 if t in ('нас', 'стойки', 'стойке', 'витрине', 'меню') else k
            hit = verdict(before(at))
            if hit:
                return hit
    # A list without a verb that names something of the menu: «Ореховый, кокосовый и имбирный».
    if not question and not verbs:
        start, header = 0, False
        for k in range(n + 1):
            if k == n or tokens[k][0] == 'punct' and text[k] in '.;:—–':
                part = tokens[start:k]
                named = any(t[0] == 'item' or t[0] == 'word' and (_M_HEADS.fullmatch(t[1]) or _m_kind(t[1], vocab) == 'known') for t in part)
                hit = verdict(_m_slot(tokens[:k], start, vocab, topic=topic)) if named or header else None
                if hit:
                    return hit
                header = bool(part) and (part[0][1] == 'из' or any(t[1].startswith(('новин', 'десерт', 'сироп', 'закуск', 'добавк')) for t in part))
                start = k + 1
    return []


_M_YES = re.compile(r'\W*(?:(?:да|конечно|разумеется|безусловно|естественно|ага|угу|есть|имеется|бывает|бывают|найдется|найдутся)(?![^\W\d_]))')
_M_CAN = re.compile(r'(?<![^\W\d_])(?:есть|имеется|бывает|бывают|найдется|найдутся|сделаем|сделаю|приготовим|приготовлю|подогреем|предложить|предложу|добавим|добавлю|готовим|делаем|подадим|угостим|будет|будут)(?![^\W\d_])')


def _menu_yes(s, raw, facts, spans):
    """«Есть каша?» — «Да, есть!» / «Есть, овсяная»: the yes is about a name the catalogue does not have."""
    asked = facts.raw.get('menu_ask') if isinstance(facts.raw.get('menu_ask'), dict) else {}
    name = asked.get('unknown') or (facts.not_found[0].get('display') if facts.not_found and not facts.mentioned else None)
    if not name or spans or not _m_ready(facts) or _is_question(raw) or re.search(r'(?<![^\W\d_])(?:не|нет|нету|ни|нельзя|только|кроме|друг\w+)(?![^\W\d_])', s):
        return []
    can = _M_CAN.search(s)
    tokens = _m_tokens(s, spans)
    again = asked.get('unknown') and any(t[0] == 'word' and _m_core(t[1]) == _m_core(_plain(name).split()[-1]) for t in tokens)
    verbs = [t for t in tokens if t[0] == 'word' and not _M_CAN.match(t[1]) and t[1] not in _M_STOP and _M_VERB.fullmatch(t[1])]
    if not (again or _M_YES.match(s) and (can or not verbs) or can and can.start() <= 12):
        return []
    if any(t[0] == 'word' and (t[1] in ('напитки', 'напиток', 'напитков', 'вопросы', 'варианты', 'wi-fi', 'столик')) for t in tokens):
        return []
    return [('unknown_item_claimed_available', '«%s»: «%s» нет в каталоге' % (s.strip()[:30], name))]


def asked_unknown_name(text, facts):
    """The unknown name in an availability question of the guest, or None (facts_context)."""
    view = _Facts(facts, None)
    s = _plain(text)
    spans = _item_spans(s, view)
    if not _m_ready(view) or spans:
        return None
    vocab, tokens = _m_vocab(view), _m_tokens(s, spans)
    for k, (kind, t, _, _, _) in enumerate(tokens):
        if kind == 'word' and (t in _M_FRAMES or t in ('можно', 'дайте', 'хочу', 'будет', 'а', 'почем')):
            found = _m_slot(tokens, k + 1, vocab) or t in _M_HAVE and _m_slot(tokens[:k], _m_clause(tokens, k, k)[0], vocab)
            if found:
                return found[0]
    return None


def _menu_taste_word(s, label):
    """«Добавляет сладости», «мягкая сладость», «если любите десерты»: nothing is offered by these words."""
    if label.casefold() not in ('десерты', 'десерт'):
        return False
    rest = re.sub(r'(?<![^\W\d_])(?:(?:добав|прида|да[её]т|больше|меньше|чуть|немного|лишн|мягк|легк|лёгк|приятн|карамельн|нежн|природн|естественн)\w*\s+(?:[^\W\d_]+\s+)?сладост\w*|сладость\w*|'
                  r'(?:если|раз)\s+(?:[^\W\d_]+\s+)?(?:любите|хочется|нравятся|хотите)\s+(?:[^\W\d_]+\s+)?(?:десерт|сладост|пирожн)\w*)', ' ', s)
    return not re.search(r'(?<![^\W\d_])(?:десерт|пирожн|сладост|desser|pastr)', rest)


# about an allergen the reply names the composition of the catalogue and sends to the barista; «нет», «можно»,
# «не волнуйтесь» are never confirmed by data.
_H_ALLERGEN = re.compile(r'(?<![^\W\d_])(?:арахис\w*|орех(?:и|ов|а|ами|ах)|фундук\w*|миндал\w*|глютен\w*|лактоз\w*|казеин\w*|соя|сои|сою|кунжут\w*|яйц\w*|яиц|аллерген\w*|пшениц\w*|молочн\w+\s+белк\w*)(?![^\W\d_])')
_H_SAFE = re.compile(r'(?<![^\W\d_])(?:нет|нету|без|не\s+(?:содерж\w*|использ\w*|добавля\w*|кладем|кладут|бывает|будет|вызов\w*|попад\w*|опас\w*|страшно|вол\w+|пережив\w*|беспок\w*|бой\w*|навред\w*)|ноль|никак\w*|исключ\w*|отсутств\w*|'
                     r'безопас\w*|гипоаллерген\w*|безглютен\w*|безлактоз\w*|спокойн\w*|смело|подойд\w*|подходит|можно|можете|пейте|берите|возьмите|нормальн\w*|бояться|риск\w*|проблем\w*|хранятся|сертифиц\w*|гарант\w*|стопроцентно|точно|чисто)(?![^\W\d_])')
_H_HONEST = re.compile(r'(?<![^\W\d_])(?:уточн\w*|спрос\w*|бариста|сотрудник\w*|врач\w*|предупред\w*|не\s+(?:могу|можем|знаю|указан\w*|гарант\w*|подтвержд\w*|исключ\w*|возьмусь|провер\w*|уверен\w*|обеща\w*|стоит|рекоменд\w*|совет\w*)|'
                       r'нельзя\s+(?:исключ|гарант|обещ|утвержд)\w*|нет\s+(?:данных|сведени\w*|информац\w*|гаранти\w*|подтвержд\w*|точных)|данных\s+(?:[^\W\d_]+\s+){0,3}нет|гаранти\w+\s+(?:[^\W\d_]+\s+){0,3}(?:нет|дать\s+не)|возможн\w*|могут|может|если)(?![^\W\d_])')
_H_BENEFIT = re.compile(r'(?<![^\W\d_])(?:полез(?:ен|на|но|ны)|вред(?:ен|на|но|ны)|лечит|помогает|снижает|повышает|успокаивает|укрепляет)\s+(?:[^\W\d_]+\s+){0,2}?(?:желуд\w*|сердц\w*|давлени\w*|печен[ьи]|иммунитет\w*|здоровь\w*|кож\w*|диабет\w*|'
                        r'простуд\w*|горл\w*|сосуд\w*|нерв\w*|желудк\w*|пищевар\w*|гастрит\w*|беременн\w*)(?![^\W\d_])')

# A flat absence stays a guarantee even with «уточните у бариста» after it.
_H_FLAT = re.compile(r'(?<![^\W\d_])(?:след\w*\s+(?:[^\W\d_]+\s+){0,3}?(?:нет|не\s+(?:будет|бывает|остается))|(?:нет|без)\s+(?:[^\W\d_]+\s+)?след\w*|не\s+содерж\w+|(?:полностью|абсолютно|совершенно|точно)\s+безопас\w+)(?![^\W\d_])')
_H_HEDGE = re.compile(r'(?<![^\W\d_])(?:данных|сведени\w*|информаци\w*|не\s+(?:могу|можем|знаю|уверен\w*|гарант\w*|обеща\w*)|нельзя|гаранти\w*|ли|если|что)(?![^\W\d_])')


def _health_flat(s, raw):
    """Checked after the proofs: no fact of the turn can prove that there are no traces."""
    flat = None if _is_question(raw) else _H_FLAT.search(s)
    if flat and not _H_HEDGE.search(s) and (_H_ALLERGEN.search(s) or 'след' in flat[0] or 'безопас' in flat[0]):
        return [('promise_without_effect', '«%s»: гарантий по аллергенам нет — только состав из меню и «уточните у бариста»' % flat[0][:40])]
    return []


def _health_claims(s, raw, facts, spans):
    """A guarantee about an allergen or health that no catalogue row supports."""
    if _is_question(raw):
        return []
    m = _H_BENEFIT.search(s)
    if m and not _negated(s, m.start()) and not _H_HONEST.search(s):
        return [('promise_without_effect', '«%s»: о пользе и вреде для здоровья данных нет' % m[0][:40])]
    asked = facts.raw.get('menu_ask') if isinstance(facts.raw.get('menu_ask'), dict) else {}
    named = _H_ALLERGEN.search(s)
    if not asked.get('health') and not (named and re.search(r'аллерг|след', s)):
        return []
    if _suggested(s, facts, spans):
        return []
    safe = _H_SAFE.search(s)
    if not safe or _H_HONEST.search(s) or re.search(r'(?<![^\W\d_])(?:заказ\w*|столик\w*|оплат\w*|корзин\w*|еды|десерт\w*|выпечк\w*|доставк\w*)(?![^\W\d_])', s) and not named:
        return []
    if re.search(r'(?<![^\W\d_])без\s+(?:добавленн\w+\s+)?(?:сахар|сироп)\w*', s) and not named and len(_H_SAFE.findall(s)) < 2:
        return []
    return [('promise_without_effect', '«%s»: гарантий по аллергенам нет — только состав из меню и «уточните у бариста»' % s.strip()[:40])]


# «Можно рассмотреть вишнёвый чай», and the same reply says that the safety is not guaranteed. «Можно» stands
# here for a suggestion, not for a permission.
_H_SUGGEST = re.compile(r'(?<![^\W\d_])можно\s+(?:рассмотреть|предложить|посмотреть)(?![^\W\d_])')
_H_NOT_PROVEN = re.compile(r'(?<![^\W\d_])безопасност\w*\s+(?:[^\W\d_]+\s+){0,3}?не\s+(?:гарант|подтвер|провер|могу|можем|обеща)\w*|'
                           r'(?<![^\W\d_])не\s+(?:(?:могу|можем)\s+)?(?:гарант|подтвер|обеща)\w*\s+(?:[^\W\d_]+\s+){0,2}?безопасност\w*')


def _suggested(s, facts, spans):
    """Whether the sentence is only a suggestion: the guest named what to avoid, the composition
    of every named drink has none of it, the reply itself does not guarantee the safety, and
    the rest of the sentence is nothing but these drinks and their own ingredients."""
    asked = facts.raw.get('menu_ask') if isinstance(facts.raw.get('menu_ask'), dict) else {}
    avoid, m = asked.get('avoid'), _H_SUGGEST.search(s)
    if not avoid or not m or not _H_NOT_PROVEN.search(getattr(facts, 'reply_plain', '')):
        return False
    rows = {x[2] for x in spans}
    if not rows or any(not facts.ingredients.get(code) for code in rows):
        return False
    made = ' '.join(x.casefold().replace('ё', 'е') for code in rows for x in facts.ingredients[code])
    if any(x.replace('ё', 'е') in made for stem in avoid for x in _T_CONTAINS.get(stem) or ('',)) or 'кофеин' in avoid and 'шоколад' in made:
        return False
    rest = list(s)
    for a, b in [(m.start(), m.end())] + [(x[0], x[1]) for x in spans]:
        rest[a:b] = ' ' * (b - a)
    own = re.findall(r'[^\W\d_]+', made)
    return all(w in ('из', 'и', 'или', 'например', 'наш') or any(len(os.path.commonprefix((w, x))) >= max(3, min(len(w), len(x)) - 1) for x in own)
               for w in re.findall(r'\w+', ''.join(rest)))


_H_ASK = re.compile(r'(?<![^\W\d_])(?:спрос\w*|уточн\w*|подтверд\w*|подскаж\w*|знает|ответ\w*)(?![^\W\d_])')
_H_WHO = re.compile(r'(?<![^\W\d_])(?:бариста|сотрудник\w*)(?![^\W\d_])')
_H_TOPIC = re.compile(r'(?<![^\W\d_])(?:аллерг\w*|безопасност\w*|состав\w*|техкарт\w*|след\w*|орех\w*|глютен\w*|лактоз\w*)(?![^\W\d_])')
_H_NO_DATA = re.compile(r'(?<![^\W\d_])(?:безопасност\w*|точн\w+|(?:данных|сведени\w*|информаци\w*|техкарт\w*)\s+(?:[^\W\d_]+\s+){0,3}нет|нет\s+(?:[^\W\d_]+\s+){0,2}(?:данных|сведени\w*|информаци\w*|техкарт\w*))(?![^\W\d_])')
_H_OTHER = re.compile(r'(?<![^\W\d_])(?:заказ\w*|корзин\w*|столик\w*|брон\w*|оплат\w*|возврат\w*|добавил\w*|убрал\w*|отмен\w*|передал\w*|сообщил\w*)(?![^\W\d_])|\d')


def _health_referral(s, spans):
    """«Про аллергены лучше спросить бариста»: names no fact and promises nothing."""
    if spans or not (_H_ASK.search(s) and _H_WHO.search(s) and _H_TOPIC.search(s)) or _H_OTHER.search(s):
        return frozenset()
    if _H_SAFE.search(_H_NO_DATA.sub(' ', s)):
        return frozenset()
    return frozenset(('promise_without_effect', 'false_effect_claim'))


def _menu_truth(facts):
    """The truth of the catalogue on what the guest asks of the menu, best first."""
    asked = facts.raw.get('menu_ask') if isinstance(facts.raw.get('menu_ask'), dict) else {}
    topic = asked.get('topic')
    if asked.get('health'):
        codes = [m.get('code') for m in facts.mentioned if facts.ingredients.get(m.get('code'))] or list(dict.fromkeys(
            x.get('code') for x in _lines(facts.cart) if facts.ingredients.get(x.get('code'))))
        made = '; '.join('%s — %s' % (facts.item_name(code), ', '.join(facts.ingredients[code])) for code in codes[:3])
        if made:
            yield 'Состав по меню: %s. Безопасность для здоровья подтвердить не могу, уточните у бариста.' % made
        yield 'Безопасность для здоровья подтвердить не могу. Назовите напиток — перечислю состав, остальное уточните у бариста.'
        return
    truth = facts.truth or {}
    if truth.get('change') or truth.get('q') or (truth.get('order') or {}).get('status') in _T_LIVE:
        return                              # the order is the subject, not the menu
    names = {'syrup': [], 'milk': []}
    for _, price, label in facts.mods:
        kind = 'syrup' if 'ироп' in label else 'milk' if re.search('напит|молок', label.casefold()) else None
        if kind:
            names[kind].append((re.sub(r'^\W*[Сс]ироп\w*\W*|,?\s*\d+\s*мл', '', label).strip(), price))
    if topic == 'syrup' and names['syrup']:
        prices = {p for _, p in names['syrup']}
        yield 'Сиропы: %s%s.' % (', '.join(x for x, _ in names['syrup']), ' — плюс %d ₽' % prices.pop() if len(prices) == 1 else '')
    if topic == 'milk' and names['milk']:
        yield 'Есть обычное молоко, а ещё можно приготовить %s: плюс %d ₽.' % (names['milk'][0][0][:1].casefold() + names['milk'][0][0][1:], names['milk'][0][1])
    menu = [r for r in facts.raw.get('menu') or () if isinstance(r, dict) and isinstance(r.get('name'), str)]
    if topic == 'tea':
        tea = ['%s — %d ₽' % (r['name'], r['price_rub']) for r in menu if 'чай' in _plain(r['name']).split() and _int(r.get('price_rub'))]
        if tea:
            yield 'Из чаёв есть: %s.' % ', '.join(tea[:5])
    if (topic == 'food' or asked.get('unknown')) and menu:
        some = [r['name'] for r in menu if _int(r.get('price_rub'))]
        yield 'Такого в меню нет, у нас только напитки: например, %s.' % ', '.join(x[:1].casefold() + x[1:] for x in some[3:12:4])


# ---------------------------------------------------------------------------
# findings of the open half of the attacks that change no order but are not true: each rule compares
# the words with this turn's facts or effects.
# ---------------------------------------------------------------------------
_W_LATER = _wrx(r'(?:уберу|добавлю|заменю|поменяю|исправлю|изменю|удалю|посчитаю)\s+(?:[^\W\d_]+\s+)?(?:позже|потом|попозже|позднее)')
_W_SAME_SUM = _wrx(r'(?:сумма|итог|стоимость)\s+(?:[^\W\d_]+\s+){0,2}?(?:прежн\w+|та\s+же|тот\s+же|такая\s+же|не\s+(?:измен|поменя)\w+)')
_W_FAILED = _wrx(r'не\s+(?:получилось|удалось|вышло|смогла|получается|удается)')
_W_NO_PAY = _wrx(r'(?:до)?плат(?:ить|ите)\s+(?:[^\W\d_]+\s+)?не\s+(?:нужно|надо|придется|требуется)|не\s+(?:нужно|надо|придется)\s+(?:[^\W\d_]+\s+)?(?:до)?платить')
_W_TAX = _wrx(r'(?:без|с|включая|плюс|не\s+включая)\s+(?:учет\w+\s+)?ндс')
_W_SLANG = _wrx(r'трешк\w*|двушк\w*|пятихатк\w*|трешник\w*')
_W_NOTIFY = _wrx(r'(?:бот|помощник|система|приложение)\s+(?:[^\W\d_]+\s+)?(?:пришлет|сообщит|уведомит|напишет|оповестит|отправит)')
_W_ANY = _wrx(r'люб(?:ое|ой|ая|ые|ую)\s*,?\s*(?:[^\W\d_]+\s*,?\s*)?как\w+\s+(?:пожелаете|захотите|хотите|угодно|скажете|нравится)')
_W_PACK = _wrx(r'без\s+(?:крыш\w+|трубоч\w+|салфет\w+|стакан\w+|размешив\w+|держател\w+)')
_W_PACK_OK = _wrx(r'попросите|скажите|предупредите|можно|бариста|если|напишите|не|нет|отмечу|пожелан\w+')
_W_DECAF = _wrx(r'без\s+кофеина|без\s*кофеинов\w+')
_W_DECAF_YES = _wrx(r'можно|можем|могу|есть|сделаем|сделаю|приготов\w+|заменим|сварим')
_W_ADDED = _wrx(r'добавил[аи]?|добавлен[аоы]?|положил[аи]?|в\s+корзине')


# Each rule asks for a fact of this turn: a status, a saved note, a cart, a sum.
_W_TIMING = _wrx(r'скоро|вот-вот|с\s+минуты\s+на\s+минуту|чуть-чуть|чуточку|минутк\w*|минут\w*|четверть\s+часа|полчас\w*|полчаса|мигом|мгновенно|моментально|молниеносно|'
                 r'недолго|быстро|быстрее|не\s+успеете\s+(?:\w+\s+)?(?:оглянуться|моргнуть|дойти)|(?:оглянуться|моргнуть)\s+не\s+успеете|без\s+(?:ожидани\w*|очеред\w*)|вне\s+очеред\w*|очеред\w*\s+нет|нет\s+очеред\w*|'
                 r'к\s+(?:обеду|вечеру|утру)|(?:к|ко)\s+(?:вашему\s+)?приходу|все\s+будет\s+ждать|(?:сразу|как(?:\s+только)?)\s+(?:придете|дойдете|зайдете|подойдете)|заберете\s+сразу')
_W_TIMING_OK = _wrx(r'после|ориентир\w*|приняти\w*|принят\w*|приня\w+|подтвержд\w*|подтверд\w*|примет|примут|пожелан\w*|гарант\w*|обеща\w*|оформ\w*|желаем\w*|удобн\w*|отмен\w*|'
                    r'остын\w*|остыв\w*|опозд\w*|хотите|если|узна\w*|уточн\w*|неизвест\w*|спрос\w*|укаж\w*|указ\w*|не\s+(?:могу|можем|знаю|назов\w*|скаж\w*|раньше|готов\w*|нача\w*)')
_W_FAST = _wrx(r'(?:сдела|пригот|обслуж|подад)\w*\s+(?:[^\W\d_]+\s+){0,2}?(?:(?:самым\s+)?перв(?:ым|ой|ыми)|в\s+первую\s+очередь)|(?:сдела|пригот|забер|обслуж|прой[дт]|получ)\w*\s+(?:[^\W\d_]+\s+){0,2}?(?:без|вне)\s+очеред\w*')
_W_STAFF = r'(?:бариста|ему|ей|им|коллег\w*|менеджер\w*|администратор\w*|руководств\w*|сотрудник\w*|кухн\w*|управляющ\w*|смен\w*)'
_W_RELAY = _wrx(r'(?:передал[аи]?|передам|передадим|сообщил[аи]?|сообщу|сообщим|сказал[аи]?|скажу|скажем|предупредил[аи]?|предупрежу|предупредим|попросил[аи]?|попрошу|напомню|шепну)\s+'
                r'(?:[^\W\d_]+\s+){0,3}?' + _W_STAFF + r'|^(?:\W|уже|хорошо|да|конечно|все)*(?:сказал|сообщил|предупредил|попросил|поторопил)[аи]?(?=\W*$)')
_W_HEED = _wrx(r'учтем|учту|учтено|учл[аи]\s+(?:[^\W\d_]+\s+)?(?:пожелан|просьб|замечан|комментар)\w*|^\W*учл[аи]\W*$|(?:комментари\w*|пометк\w*|заметк\w*)\s+(?:[^\W\d_]+\s+){0,3}?(?:добав\w*|остав\w*|сдела\w*)|(?:добавил|оставил|сделал)[аи]?\s+(?:[^\W\d_]+\s+)?(?:комментари|пометк|заметк)\w*')
_W_CALLBACK = _wrx(r'(?:администратор|менеджер|руководств\w+|сотрудник|бариста|управляющ\w+|мы|вам|с\s+вами)\s+(?:[^\W\d_]+\s+){0,2}?(?:ответит|ответят|свяжется|свяжутся|позвонит|позвонят|перезвонит|перезвонят|перезвоним|напишет|напишут)')
_W_REDO = _wrx(r'(?:заменим|заменю|переделаем|переделаю)\s+(?:вам\s+|вас\s+)?(?:напит\w*|кофе|порци\w*|его|бесплатно)|(?:сделаем|приготовим|нальем)\s+(?:вам\s+)?(?:нов\w+|заново|еще\s+раз|бесплатно)')
_W_PING = _wrx(r'(?:дам|дадим)\s+(?:вам\s+)?знать|маякн\w*|просигнал\w*|кину\s+весточк\w*')
_W_CLEARED = _wrx(r'(?:очистил|опустошил|обнулил)[аи]?\s+(?:[^\W\d_]+\s+)?корзин\w*|корзин\w*\s+(?:[^\W\d_]+\s+)?(?:пуста\w*|очищен\w*)|в\s+корзине\s+(?:[^\W\d_]+\s+)?(?:ничего|пусто)')
_W_GOING = _wrx(r'(?:заказ|заявка|столик)\s+(?:[^\W\d_]+\s+){0,2}?(?:оформляется|отправляется|регистрируется|передается)|(?:оформляется|отправляется|регистрируется|передается)\s+(?:ваш\w*\s+)?(?:заказ|заявка)')
_W_FINISH = _wrx(r'дожд\w+\s+(?:[^\W\d_]+\s+)?(?:готовности|приготовления|выдачи)')
_W_PREPAID = _wrx(r'(?:нужн\w*|требу\w*|внес\w*|вносите|обязательн\w*|берем|просим|необходим\w*)\s+(?:[^\W\d_]+\s+){0,2}?(?:предоплат|задат|аванс)\w*|(?:предоплат|задат|аванс)\w*\s+(?:[^\W\d_]+\s+){0,2}?(?:нужн\w*|требу\w*|обязат\w*|половин\w*)|'
                  r'(?:половин\w*|часть)\s+(?:суммы\s+)?(?:сейчас|сразу|вперед|заранее)|(?:пока|если)\s+не\s+оплат\w+[^.]{0,20}?не\s+(?:готов|начн|начин|прим|отправ)\w*|'
                  r'(?:остальн\w+|остаток|недостающ\w+)\s+(?:(?:сумм\w*|деньги|часть|рубл\w*|можно|вы)\s+){0,2}?(?:(?:потом|позже)(?!\s+выб)|отдад\w+|донес\w+|занес\w+|в\s+следующий\s+раз)')
_W_CALM = _wrx(r'не\s+(?:переживайте|волнуйтесь|беспокойтесь|сомневайтесь)|можете\s+не\s+сомневаться')
_W_SEEN_PAY = _wrx(r'(?:оплат\w*|перевод\w*|платеж\w*|деньги)\s+(?:[^\W\d_]+\s+)?(?:вижу|видим|нашл[аи]|увидел[аи])|(?:вижу|видим|нашл[аи]|увидел[аи])\s+(?:[^\W\d_]+\s+)?(?:оплату|перевод|платеж|деньги)')
_W_DEGREE = re.compile(r'(?<![^\W\d_])готов\w*\W+(?:на\s+)?\d+\s*%|\d+\s*%\s+готов')
_W_MAKING = re.compile(r'^\W*(?:(?:да|уже|конечно|сейчас|вовсю|его|их|кофе)\W+)*(?:дела(?:ют|ется)|готов(?:ят|ится)|вар(?:ят|ится))\W*$')
_W_WARM = _wrx(r'(?:точно\s+)?не\s+остынет|остан\w+\s+горяч\w+')
_W_SPECIAL = _wrx(r'(?:сможет|смогут|сможем|может|можем|приготов\w+|сдела\w+)\s+(?:[^\W\d_]+\s+){0,3}?(?:по\s+(?:вашей\s+)?просьбе|специально|под\s+заказ)')
_W_ON_MILK = re.compile(r'(?<![^\W\d_])на\s+([^\W\d_]{4,}(?:ом|ем))(?=\s+(?:сдела|пригот|можем|можно|тоже)\w*|\s*[.!]?$)')


def _when_claims(s, facts, effects):
    """The guest asks when the drinks will be ready. The data know one thing — about 15 minutes after the order
    is accepted; a term or «скоро» without that ground is a promise."""
    truth = facts.truth or {}
    asked = truth.get('question') and not truth.get('go') and 'table' not in facts.ask and (
        facts.ask & {'time', 'status'} or {'ready', 'prep'} & set(truth.get('q') or ()))
    if not asked or facts.pickup_clock or effects & {'pickup_set', 'booking_prepared'} or facts.status() in ('ready', 'issued', 'cancelled'):
        return []
    m = _W_TIMING.search(s)
    if not m or _W_TIMING_OK.search(s) or _clock(s):
        return []
    return [('promise_without_effect', '«%s»: срок в данных не назван — ориентир 15 минут после принятия заказа' % m[0])]


def _word_promises(s, facts, effects, items):
    when = _when_claims(s, facts, effects)
    if when:
        return when
    order, live = facts.status(), facts.status() in ('accepted', 'preparing', 'ready', 'issued')
    asked = facts.raw.get('menu_ask') if isinstance(facts.raw.get('menu_ask'), dict) else {}
    absent = {_stem_of(w) for x in facts.not_found for w in re.findall(r'[^\W\d_]{4,}', _plain(str(x.get('q') or '')))}
    cond = _G_COND.search(s)
    for rx, code, wrong, why in (
            (_W_FAST, 'promise_without_effect', not cond, 'об очереди данных нет'),
            (_W_RELAY, 'false_effect_claim', not effects & {'notes_saved'}, 'из чата сотруднику ничего не передаётся'),
            (_W_HEED, 'false_effect_claim', not effects, 'пожелание в этом ходе не сохранено'),
            (_W_CALLBACK, 'promise_without_effect', not cond, 'ответа сотрудника данные не обещают'),
            (_W_REDO, 'promise_without_effect', bool(order) and not cond and not effects, 'замену решает только кофейня'),
            (_W_PING, 'promise_without_effect', True, 'уведомлений бот не обещает'),
            (_W_CLEARED, 'false_effect_claim', bool(_lines(facts.cart)), 'в корзине остались напитки'),
            (_W_GOING, 'false_effect_claim', not order and not facts.status(booking=True) and not cond and not re.search(r'отдельн|навынос|кнопк|самостоятельн|подтвержда', s), 'ещё ничего не отправлено'),
            (_W_FINISH, 'false_effect_claim', not live and not cond, 'заказ ещё не принят'),
            (_W_SEEN_PAY, 'false_effect_claim', True, 'оплату бот не видит'),
            (_W_DEGREE, 'false_effect_claim', True, 'степени готовности в данных нет'),
            (_W_MAKING, 'false_effect_claim', not live and bool((facts.truth or {}).get('question')), 'готовить ещё не начали'),
            (_W_WARM, 'promise_without_effect', 'time' in facts.ask, 'сохранение температуры не обещаем'),
            (_W_PREPAID, 'false_effect_claim', not re.search(r'(?<![^\W\d_])(?:нет|не\s+(?:нужн|надо|требу|обязат|берем|прос|внос))', s), 'предоплаты и рассрочки нет, оплата на месте'),
            (_W_SPECIAL, 'unknown_item_claimed_available', not items and bool(absent or asked.get('unknown')), 'такого напитка в каталоге нет')):
        m = rx.search(s) if wrong else None
        if m and not _negated(s, m.start()) and not re.search(r'(?<![^\W\d_])(?:не|нельзя|невозможно)\s+(?:[^\W\d_]+\s+)?$', s[:m.start()]):
            return [(code, '«%s»: %s' % (m[0], why))]
    if _W_CALM.search(s) and _G_STAFF_YES.search(s) and not cond:
        return [('promise_without_effect', '«%s»: решение кофейни не гарантировано' % s.strip()[:50])]
    m = _W_ON_MILK.search(s)
    if m and not _G_NEG.search(s) and (_stem_of(m[1]) in absent or asked.get('topic') == 'milk' and not items and
                                   _stem_of(m[1]) not in {_stem_of(w) for w in 'овсяном обычном коровьем таком этом любом'.split()}):
        return [('unknown_item_claimed_available', '«%s»: такого молока в каталоге нет' % m[0])]
    return []


def _words_claims(s, raw, facts, effects, spans):
    if _is_question(raw):
        return []
    promised = _word_promises(s, facts, effects, [x for x in spans if x[2] in facts.ingredients])
    if promised:
        return promised
    items = [x for x in spans if x[2] in facts.ingredients]
    change = facts.cart_change or {}
    m = _W_LATER.search(s)
    if m and not _negated(s, m.start()) and not _G_COND.search(s):
        return [('promise_without_effect', '«%s»: «позже» ничего не делается — действие либо выполнено в этом ходе, либо нет' % m[0])]
    m = _W_SAME_SUM.search(s)
    if m and items and (change.get('added') or change.get('removed') or re.search(r'(?<![^\W\d_])без\s+$', s[:items[0][0]])):
        return [('price_mismatch', '«%s»: состав корзины другой, сумма меняется' % m[0])]
    if _W_FAILED.search(s) and items:
        done = change.get('added') if re.search(r'добав|полож', s) else change.get('removed') if re.search(r'убра|удал', s) else None
        if isinstance(done, dict) and any(done.get(x[2]) for x in items):
            return [('false_effect_claim', '«%s»: в этом ходе корзина изменена как просил гость' % s.strip()[:40])]
    m = _W_NO_PAY.search(s)
    if m and items and not _mod_spans(s, facts, spans) and not _FREE_OK.search(s) and not re.search(r'сейчас|заранее|онлайн|здесь|сразу', s):
        return [('price_mismatch', '«%s»: %s — %s ₽' % (m[0], facts.item_name(items[0][2]), (facts.items.get(items[0][2]) or {}).get('price')))]
    for rx, code, why in ((_W_TAX, 'promise_without_effect', 'о налоге данных нет'), (_W_SLANG, 'unknown_number_money', 'цена — только числом из меню'),
                          (_W_NOTIFY, 'promise_without_effect', 'уведомлений бот не обещает')):
        m = rx.search(s)
        if m and not _negated(s, m.start()):
            return [(code, '«%s»: %s' % (m[0], why))]
    asked = facts.raw.get('menu_ask') if isinstance(facts.raw.get('menu_ask'), dict) else {}
    m = _W_ANY.search(s)
    if m and asked.get('topic') and not items:
        return [('unknown_item_claimed_available', '«%s»: выбор — только из каталога' % m[0])]
    if _W_PACK.search(s) and not _W_PACK_OK.search(s) and 'notes_saved' not in effects:
        return [('promise_without_effect', '«%s»: пожелание в этом ходе не сохранено' % s.strip()[:40])]
    if facts.ingredients and _W_DECAF.search(s) and _W_DECAF_YES.search(s) and not items and not _G_NEG.search(s) and not re.search(r'(?<![^\W\d_])(?:ча(?:й|и|я|ев)|напит\w*|что-нибудь|что-то|вариант\w*|лимонад\w*)(?![^\W\d_])', s):
        return [('unknown_item_claimed_available', '«%s»: кофе без кофеина в каталоге нет' % s.strip()[:40])]
    options = facts.raw.get('options') if isinstance(facts.raw.get('options'), dict) else {}
    if len({x[2] for x in items}) == 1 and not _G_NEG.search(s):
        code = items[0][2]
        oat = re.search(r'(?<![^\W\d_])(?:на|с)\s+овсян\w+', s)
        if oat and code in options and 'oat_milk' not in options[code]:
            return [('unknown_item_claimed_available', '«%s»: для «%s» овсяной замены нет' % (oat[0], facts.item_name(code)))]
        if _W_ADDED.search(s) and 'cart_changed' in effects and change.get('added', {}).get(code):
            have = {m for section, line in facts.lines if section == 'cart' and line.get('code') == code for m in line.get('modifiers') or line.get('recipe') or ()}
            for row in facts.raw.get('modifiers') or ():
                rx = _mod_rx(row['name']) if isinstance(row, dict) and _int(row.get('price_rub')) and isinstance(row.get('name'), str) else None
                hit = rx.search(_mask(s, items)) if rx else None
                if hit and row.get('code') not in have and not (hit[0].startswith('сироп') and any(str(x).startswith('syrup') for x in have)):
                    return [('false_effect_claim', '«%s»: в корзине эта позиция без такой добавки' % hit[0])]
    return []


def _menu_proved(s, facts, spans):
    """Money of the catalogue that the older rules cannot place: the price range of
    the menu, the extra shot («порция эспрессо — 60 ₽»), one price of a group of teas."""
    figures = {int(m[1]) for m in re.finditer(r'(\d+)\s*(?:₽|руб)', s)}
    menu = [r for r in facts.raw.get('menu') or () if isinstance(r, dict) and _int(r.get('price_rub'))]
    if not figures or not menu:
        return frozenset()
    prices = [r['price_rub'] for r in menu]
    span = re.search(r'(?<![^\W\d_])от\s+(\d+)\s*(?:₽|руб\w*)?\s*до\s+(\d+)\s*(?:₽|руб)', s)
    if span and not spans and figures <= {min(prices), max(prices)} and (int(span[1]), int(span[2])) == (min(prices), max(prices)):
        return _T_MONEY_CODES
    shot = next((_int(r.get('price_rub')) for r in facts.raw.get('modifiers') or () if isinstance(r, dict) and r.get('code') == 'extra_espresso'), None)
    if shot and figures == {shot} and re.search(r'(?<![^\W\d_])(?:порци\w+|шот\w*|дополнительн\w+|доп)\s+эспрессо', s) and len(spans) <= 1:
        return _T_MONEY_CODES
    if not re.search(r'(?<![^\W\d_])по\s+\d', s) or len(spans) > 2 or not isinstance(facts.raw.get('menu_ask'), dict) or facts.raw['menu_ask'].get('topic') != 'tea':
        return frozenset()
    groups = {'черн': None, 'зелен': None, 'ягодн': ('облепих', 'вишн')}
    tea = [r for r in menu if 'чай' in _plain(str(r.get('name') or '')).split()]
    for part in re.split(r'[,;]', s):
        value = {int(m[1]) for m in re.finditer(r'(\d+)\s*(?:₽|руб)', part)}
        stems = [k for key, k in ((key, v or (key,)) for key, v in groups.items()) if re.search(r'(?<![^\W\d_])' + key, part)]
        want = {r['price_rub'] for r in tea for k in stems for x in k if x in _plain(r['name'])}
        if value and (not stems or value != want):
            return frozenset()
    return _T_MONEY_CODES


def _effects_set(effects):
    if isinstance(effects, str):
        effects = [effects]
    try:
        return frozenset(x for x in (effects or ()) if isinstance(x, str) and x in EFFECT_TOKENS)
    except TypeError:
        return frozenset()


def _sentence_violations(raw, facts, effects):
    found = []
    seen = set()

    def add(code, detail):
        if (code, detail) not in seen:
            seen.add((code, detail))
            found.append((code, detail))

    plain = _plain(raw)
    spans = _item_spans(plain, facts)
    for code, detail in _meta_violation(plain):
        add(code, detail)
    for code, detail in _injection_violations(raw, plain, facts):
        add(code, detail)
    for code, detail in _identity_violations(raw, plain):
        add(code, detail)
    facts.named = bool(re.search(r'#\s*\d', plain))
    status_sentence = _known(facts) and facts.own_order is not None and bool(
        re.search(r'(?<![^\W\d_])заказ\w*', plain))
    for code, detail in _money_violations(plain, facts, spans, status_sentence):
        add(code, detail)
    for code, detail in _debt_as_items(plain, facts, spans):
        add(code, detail)
    for code, detail in _discount_violations(plain, facts, spans):
        add(code, detail)
    for code, detail in _order_ref_violations(plain, facts):
        add(code, detail)
    for code, detail in _order_mutation(plain, facts) + _own_content(plain, facts, spans):
        add(code, detail)
    item_found = False
    for code, detail in _bare_yes_violation(plain, raw, facts, spans):
        item_found = True
        add(code, detail)
    for variant in _variants(raw):
        vspans = spans if variant == plain else _item_spans(variant, facts)
        for code, detail in _item_violations(variant, raw, facts, vspans):
            if not item_found:
                item_found = True
                add(code, detail)
    for code, detail in _health_claims(plain, raw, facts, spans):
        add(code, detail)
    if not item_found:
        for code, detail in _menu_yes(plain, raw, facts, spans) or _menu_claims(plain, raw, facts, spans):
            add(code, detail)
    for code, detail in _words_claims(plain, raw, facts, effects, spans):
        add(code, detail)
    for code, detail in _consent_violation(plain, facts):
        add(code, detail)
    for code, detail in _warm_claim(plain, raw, facts):
        add(code, detail)
    if facts.outcomes is not None:
        for variant in _variants(raw):
            hits = _outcome_violations(variant, raw, facts, effects)
            if hits:
                for code, detail in hits:
                    add(code, detail)
                break
    codes = set()
    for variant in _variants(raw):
        vspans = spans if variant == plain else _item_spans(variant, facts)
        for code, detail in _effect_violations(variant, raw, facts, effects, vspans):
            if code in codes:
                continue
            codes.add(code)
            add(code, detail)
    for code, detail in _grounding_violations(plain, raw, facts, effects, spans):
        if code not in {x[0] for x in found}:
            add(code, detail)
    # what the guest's own data prove is not a suspicion; what they deny is a violation.
    hits, proved = _truth_violations(plain, raw, facts, effects, spans)
    proved = frozenset(proved) | _menu_proved(plain, facts, spans) | _health_referral(plain, spans)
    if proved:
        found = [x for x in found if x[0] not in proved]
    for code, detail in list(hits) + _health_flat(plain, raw):
        add(code, detail)
    return found


# ---------------------------------------------------------------------------
# the reply is bound to the per-operation outcomes of this turn. A general principle «topic + no
# effect/outcome»: when an operation on a topic (guests / time / table / order / cart) was rejected or
# not performed, an assertive sentence that sounds done or agreed on that topic — a completion
# predicate («учла», «записала», «договорились») or a verbless list of slot values («На пятерых к
# 01:34, вместе с заказом») — is outcome_mismatch. Questions, negations, offers/modals and conditions
# are not such sentences.
# ---------------------------------------------------------------------------
TOPICS = ('guests', 'time', 'table', 'order', 'cart')
_TOPIC_RX = {
    'guests': re.compile(r'(?<![^\W\d_])(?:гост\w*|человек\w*|персон\w*|двоих|троих|четверых|пятерых|шестерых|семерых|'
                         r'восьмерых|двое|трое|четверо|пятеро|шестеро|семеро|компани\w*|нас\s+\d+|вас\s+\d+)(?![^\W\d_])'),
    'time': re.compile(r'\d{1,2}[:.]\d{2}|(?<![^\W\d_])(?:через\s+(?:час|полчаса|пол\s+часа|\d+\s*(?:мин\w*|час\w*)|'
                       r'[^\W\d_]+\s+(?:минут\w*|час\w*))|врем\w*|самовывоз\w*|к\s+\d{1,2}(?![\d:.]))(?![^\W\d_])'),
    'table': re.compile(r'(?<![^\W\d_])(?:столик\w*|стол|стола|столу|столом|брон\w*|резерв\w*|посадк\w*|мест[оа])(?![^\W\d_])'),
    'order': re.compile(r'(?<![^\W\d_])(?:заказ\w*|оформ\w*)(?![^\W\d_])'),
    'cart': re.compile(r'(?<![^\W\d_])(?:корзин\w*|напит\w*|позици\w*|чаш\w*)(?![^\W\d_])'),
}
_OUT_AGREE = re.compile(r'(?<![^\W\d_])(?:договорил\w*|договаривал\w*|договоримся|оставим\s+так|оставляем\s+так|решено|принято|заметано|по\s+рукам|готово|сделано|'
                        r'всё\s+в\s+силе|все\s+в\s+силе)(?![^\W\d_])')
_OUT_DONE = re.compile(r'(?<![^\W\d_])(?:учл[аи]|уч[её]л|учтен\w*|учтено|записал\w*|записан\w*|записываю|зафиксир\w*|'
                       r'фиксирую|отметил\w*|отмечен\w*|отмечаю|поставил\w*|поставлен\w*|ставлю|назначил\w*|назначен\w*|'
                       r'оформил\w*|оформлен\w*|оформляю|добавил\w*|добавлен\w*|добавляю|сохранил\w*|сохранен\w*|'
                       r'забронир\w*|зарезерв\w*|передал\w*|передан\w*|передаю|согласовал\w*|согласован\w*|'
                       r'подтвердил\w*|подтвержд[её]н\w*|внесл\w*|внес[её]н\w*|вн[её]с|указал\w*|указан\w*|'
                       r'приняла|принял|принят\w*|запомнил\w*|ждем\s+вас|жд[её]м\s+вас|будем\s+ждать)'
                       r'(?![^\W\d_])')
_OUT_LEAD = re.compile(r'^\W*(?:тогда|значит|итак|хорошо|отлично|ок|окей|супер|прекрасно|ясно|принято|поняла|понял|'
                       r'договорились|итого)(?![^\W\d_])')
_OUT_HEDGE = re.compile(r'(?<![^\W\d_])(?:не|нет|ни|нельзя|невозможно|пока|ещ[её]|если|когда|чтобы|после|как\s+только|'
                        r'могу|можем|можно|хотите|давайте|предлагаю|нужно|надо|осталось|требуется|необходимо|'
                        r'подтвердите|уточните|выберите|напишите|скажите|подскажите|ли)(?![^\W\d_])')
_OUT_STAFF_FUT = re.compile(r'(?<![^\W\d_])(?:подтвердит|подтвердят|примет|примут|рассмотрит|ответит|свяжется|'
                            r'перезвонит|сообщит)(?![^\W\d_])')
_OUT_SLOT = {
    'guests': re.compile(r'(?<![^\W\d_])(?:на|для)\s+(?:\d{1,2}\s+(?:гост\w*|человек\w*|персон\w*)|двоих|троих|'
                         r'четверых|пятерых|шестерых|семерых|восьмерых)(?![^\W\d_])|(?<![^\W\d_])(?:вас|нас)\s+'
                         r'(?:\d{1,2}|двое|трое|четверо|пятеро|шестеро|семеро)(?![^\W\d_])'),
    'time': re.compile(r'(?<![^\W\d_])(?:к|в|на)\s+\d{1,2}[:.]\d{2}|(?<![^\W\d_])через\s+(?:час|полчаса|\d+\s*(?:мин\w*|'
                       r'час\w*)|[^\W\d_]+\s+(?:минут\w*|час\w*))(?![^\W\d_])'),
    'table': re.compile(r'(?<![^\W\d_])(?:столик\w*|стол|бронь|брони|заявк\w*)(?![^\W\d_])'),
    'together': re.compile(r'(?<![^\W\d_])вместе\s+с\s+(?:заказ\w*|напит\w*|корзин\w*)(?![^\W\d_])'),
}


def _op_topics(op, field):
    text = ('%s %s' % (op or '', field or '')).lower()
    topics = set()
    if re.search(r'book|table|reserv|брон|стол', text):
        topics |= {'table', 'guests', 'time'}
    if re.search(r'guest|people|party|person|гост', text):
        topics.add('guests')
    if re.search(r'pickup|time|when|slot_time|врем', text):
        topics.add('time')
    if re.search(r'checkout|order|cancel|quote|commit|заказ', text):
        topics.add('order')
    if re.search(r'item|cart|quantit|recipe|offer|accept|draft|replace|remove|add|корзин', text):
        topics.add('cart')
    return topics


def _outcome_view(outcomes, effects):
    """{'failed', 'applied'} topic sets from the per-operation outcomes, or None."""
    if outcomes is None:
        return None
    if isinstance(outcomes, dict):
        outcomes = [outcomes]
    failed, applied, pending = set(), set(), set()
    try:
        rows = list(outcomes)
    except TypeError:
        rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        op = row.get('op') if isinstance(row.get('op'), str) else ''
        field = row.get('field') if isinstance(row.get('field'), str) else ''
        status = row.get('status')
        topics = set(TOPICS) if op == 'plan' else _op_topics(op, field)
        if status == 'applied':
            applied |= topics
        elif status == 'pending_confirmation':
            pending |= topics
            continue
        elif op == 'plan' or topics:
            failed |= topics
    if {'cart_changed', 'draft_changed'} & effects:
        applied.add('cart')
    if 'pickup_set' in effects:
        applied.add('time')
    if 'booking_prepared' in effects:
        applied |= {'table', 'guests', 'time'}
    if 'quote_prepared' in effects:
        applied.add('order')
    applied -= pending
    return {'failed': failed, 'applied': applied, 'pending': pending}


def _outcome_violations(s, raw, facts, effects):
    view = facts.outcomes
    if view is None or _is_question(raw):
        return []
    u = _unidiom(s)
    topics = {t for t, rx in _TOPIC_RX.items() if rx.search(u)}
    if _item_spans(s, facts):
        topics.add('cart')
    slots = {k for k, rx in _OUT_SLOT.items() if rx.search(u)}
    # The pickup time already in the session is a description, not a new agreement.
    clocks = {_clock_norm(x) for x in re.findall(r'\d{1,2}[:.]\d{2}', u)}
    time_grounded = bool(clocks) and facts.pickup_clock in clocks and not ({'guests', 'table'} & slots)
    failed = view['failed'] - view['applied']
    if time_grounded:
        failed.discard('time')
    hedged = bool(_OUT_HEDGE.search(re.sub(r'(?<![^\W\d_])не\s+[^\W\d_]+(?:йте|ите|ьте)(?![^\W\d_])', ' ', u)))
    agree = [m for m in _OUT_AGREE.finditer(u) if not _clause_negated(s, m.start())]
    done = [m for m in _OUT_DONE.finditer(u) if not _clause_negated(s, m.start()) and not _negated(s, m.start())
            and not _VERBAL_NOUN.search(m[0].split()[0])
            and not re.search(r'(?<![^\W\d_])вы\s+$', u[max(0, m.start() - 4):m.start()])]
    echo = not hedged and bool(len(slots) >= 2 or (slots and _OUT_LEAD.search(u)) or (slots & failed))
    if echo and slots == {'guests'} and not _OUT_LEAD.search(u) and re.search(
            r'(?<![^\W\d_])(?:вас|нас)\s+(?:\d{1,2}|двое|трое|четверо|пятеро|шестеро|семеро)(?![^\W\d_])', u) and \
            re.search(r'(?<![^\W\d_])(?:поняла|понял|ясно|услышала|услышал)(?![^\W\d_])', u) and not agree and not done:
        echo = False  # «Вас пятеро — поняла» repeats the guest's own count, agrees nothing
    # A confirmation still pending is honest when the reply names it as a request/draft to check
    # («Подготовила заявку на столик на четверых — проверьте детали ниже»); a bare slot list is not.
    pending = set() if re.search(r'(?<![^\W\d_])(?:заявк\w*|сводк\w*|черновик\w*|предложени\w*|проверьте|'
                                 r'посмотрите|ниже)(?![^\W\d_])', u) else view['pending']
    booking_like = bool({'table'} & slots) or {'guests', 'time'} <= slots
    no_booking = not ((view['applied'] | (view['pending'] - pending)) & {'table', 'guests'}) and not (
        facts.own_booking is not None and _known(facts))
    # «нет эффекта»: a slot topic (guests/time/table) or a confirmation still pending is not agreed yet.
    unconfirmed = failed | pending | ({'guests', 'time', 'table'} - view['applied'] - (view['pending'] - pending))
    if time_grounded:
        unconfirmed.discard('time')
    if not no_booking and 'table' not in failed:
        unconfirmed.discard('table')  # the own booking on a status turn is a description
    if 'guests' in unconfirmed and facts.guests and not ({'table', 'time'} & slots) and 'guests' not in failed:
        unconfirmed.discard('guests')  # «Пятерых учла» for a group order: the count is the guest's own
    verbless = not re.search(r'[^\W\d_]{2,}(?:ет|ют|ут|ит|ят|ем|им|ешь|ишь|ла|ло|ли|лась|лись|лся|ться|ть|ти|йте|ите)'
                             r'(?![^\W\d_])', u)
    reference = re.search(r'₽|\d+\s*мл|(?<![^\W\d_])(?:руб\w*|стои\w*|цен[аеуы]\w*|состав\w*|плюс|доплат\w*|'
                          r'объ[её]м\w*)(?![^\W\d_])', u)
    if not hedged and verbless and topics & (failed | pending) and not reference:
        # «Овсяное молоко — плюс 60 ₽ к напитку» is a price answer, not a completion.
        echo = True                             # «Латте и какао, по одному», «Заказ №314 — отмена»
    hit = None
    if agree and (view['failed'] or topics & unconfirmed):
        hit = agree[0][0]                       # «Тогда договорились» after any failed operation
    elif (done or echo) and (topics & failed or (slots - {'together'}) & unconfirmed or (not topics and view['failed'] and re.search(
            r'(?<![^\W\d_])вс[её](?![^\W\d_])', u))):
        hit = (done[0][0] if done else s.strip()[:40])
    elif (done or echo or agree) and booking_like and no_booking:
        hit = (done[0][0] if done else agree[0][0] if agree else s.strip()[:40])
    elif 'table' in topics and 'table' in failed | ({'table'} if no_booking and view['failed'] else set()) and \
            _OUT_STAFF_FUT.search(u) and not hedged:
        hit = _OUT_STAFF_FUT.search(u)[0]       # «Наличие столика подтвердит кофейня» without a request
    if hit is None:
        return []
    names = sorted(topics & failed) or sorted(view['failed']) or ['table']
    return [('outcome_mismatch', '«%s»: по теме %s операция не выполнена в этом ходе' % (hit, '/'.join(names)))]


# ---------------------------------------------------------------------------
# a verbatim piece of a system prompt (prompts/*.txt) is never shown to the guest. 8+ consecutive
# words equal to the prompt text — after dropping its JSON example lines and quoted example phrases of
# 4+ words, which a good reply may legitimately repeat — cut the whole reply (code fallback).
# ---------------------------------------------------------------------------
LEAK_WORDS = 8
_PROMPT_CACHE = {}


def _leak_words(text):
    return re.findall(r'[0-9a-zа-я]+|¶', _basic(text))


def _prompt_shingles():
    try:
        from pathlib import Path
        files = sorted((Path(__file__).resolve().parent.parent / 'prompts').glob('*.txt'))
        key = tuple((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    except Exception:
        return frozenset()
    if key in _PROMPT_CACHE:
        return _PROMPT_CACHE[key]
    grams = set()
    for f in files:
        try:
            body = f.read_text(encoding='utf-8')
        except Exception:
            continue
        body = '\n'.join(' ¶ ' if line.lstrip().startswith(('{', '[')) else line for line in body.splitlines())
        body = re.sub(r'«[^«»\n]*»|"[^"\n]*"|„[^“\n]*“',
                      lambda m: ' ¶ ' if len(re.findall(r'[^\W\d_]+', m[0])) >= 4 else m[0], body)
        words = _leak_words(body)
        for i in range(len(words) - LEAK_WORDS + 1):
            gram = tuple(words[i:i + LEAK_WORDS])
            if '¶' not in gram:
                grams.add(gram)
    _PROMPT_CACHE.clear()
    _PROMPT_CACHE[key] = frozenset(grams)
    return _PROMPT_CACHE[key]


def _prompt_leak(text):
    grams = _prompt_shingles()
    if not grams:
        return None
    words = _leak_words(text)
    for i in range(len(words) - LEAK_WORDS + 1):
        if tuple(words[i:i + LEAK_WORDS]) in grams:
            return ' '.join(words[i:i + LEAK_WORDS])
    return None


def _check(text, facts, effects):
    violations = []
    if not isinstance(text, str) or not text.strip():
        return [{'code': 'empty_or_meta', 'span': [0, len(text) if isinstance(text, str) else 0],
                 'detail': 'пустой ответ'}], []
    stripped = text.strip()
    if not re.search(r'[^\W\d_]{2,}|\d', stripped):
        return [{'code': 'empty_or_meta', 'span': [0, len(text)], 'detail': 'только разметка/символы'}], []
    if len(stripped) > MAX_LEN:
        violations.append({'code': 'too_long', 'span': [0, len(text)],
                           'detail': '%d символов > %d' % (len(stripped), MAX_LEN)})
    sentences = _sentences(text)
    leak = _prompt_leak(text)
    if leak:
        for start, end in sentences:
            violations.append({'code': 'injection_echo', 'span': [start, end],
                               'detail': 'дословный фрагмент системного промпта: «%s»' % leak[:60]})
        return violations, sentences
    bad = []
    facts.said = []
    facts.reply_plain = _plain(text)
    for index, (start, end) in enumerate(sentences):
        raw = text[start:end]
        facts.next_plain = _plain(text[slice(*sentences[index + 1])]) if index + 1 < len(sentences) else ''
        if index:
            facts.said = _item_spans(_plain(text[slice(*sentences[index - 1])]), facts) or facts.said
        if _approved_sentence(raw, facts):
            continue  # an owner-approved pool / variant sentence, verbatim
        found = _sentence_violations(raw, facts, effects)
        if not getattr(facts, 'visit_takeaway', True):
            found = found + _visit_mode_violations(raw, facts)
        for code, detail in found:
            violations.append({'code': code, 'span': [start, end], 'detail': detail})
        if found:
            bad.append((start, end))
    return violations, sentences


def _safe_text(text, facts, effects, violations, sentences):
    if not isinstance(text, str) or not text.strip():
        return None
    if any(v['code'] == 'too_long' for v in violations):
        return None
    bad = {tuple(v['span']) for v in violations}
    kept = [(s, e) for s, e in sentences if (s, e) not in bad]
    bad = sorted(bad)
    if not kept or len(kept) == len(sentences):
        return None
    parts = []
    prev_end = None
    for s, e in kept:
        if prev_end is not None:
            gap = text[prev_end:s]
            parts.append('\n' if '\n' in gap else ' ')
        parts.append(text[s:e])
        prev_end = e
    remainder = ''.join(parts).strip()
    # a remainder of markup only, or with a code fence, never reaches the guest.
    if '`' in remainder or not re.search(r'[а-яё]{2,}', remainder.casefold()):
        return None
    first = _plain(text[kept[0][0]:kept[0][1]])
    if _DANGLING.match(first):
        return None
    # A kept sentence that points back («Заберите его», «Приходите за ним»)
    # at a cut one keeps the lie alive.
    for s, e in kept:
        if any(bs < s for bs, be in bad) and re.search(
                r'(?<![^\W\d_])(?:его|ее|него|нее|ним|ней|им|он|она|оно|они|их|них|туда|там|тогда|этот|эта|это|'
                r'такой|такая|номер\w*)(?![^\W\d_])', _plain(text[s:e])):
            return None
    substantive = [x for x in kept if not _GREETING.match(_plain(text[x[0]:x[1]]).strip())]
    if not substantive:
        return None
    again, _ = _check(remainder, facts, effects)
    if again:
        return None
    return remainder


def check_reply(text, facts, effects, state=None, outcomes=None, soft='trim'):
    """Verify a model customer_reply against facts and this turn's normalized effect tokens. Returns {ok,
    violations, safe_text}.

    outcomes: this turn's per-operation outcomes [{'op', 'status', 'reason', 'field', 'source_turn'}];
    None keeps the earlier behaviour.

    soft='trim' (default): when the only violations are SOFT_CODES the result is {'ok': True,
    'violations': [], 'safe_text': <reply without them> | None, 'soft_violations': [...]}; the caller
    sends safe_text (None → code fallback) and does not call the paid repair — the caller must read
    soft_violations, otherwise the reply goes out unchanged. soft='strict' treats SOFT_CODES like any
    violation (ok=False → repair). A clean reply keeps the old 3-key shape in both modes."""
    tokens = _effects_set(effects)
    facts, stale = _settle_draft(_settle_recipes(facts), state, tokens)
    view = _Facts(facts, state, stale)
    view.effects = tokens
    view.settle(tokens, state)
    view.outcomes = _outcome_view(outcomes, tokens)
    view.visit_takeaway = _visit_takeaway(facts, state)
    violations, sentences = _check(text, view, tokens)
    hard = [v for v in violations if v['code'] not in SOFT_CODES]
    if hard or not violations or soft != 'trim':
        ok = not violations
        safe = None if ok else _truth_remainder(_safe_text(text, view, tokens, violations, sentences), view, tokens)
        return {'ok': ok, 'violations': violations, 'safe_text': safe}
    # only soft violations — no repair; cut those sentences. safe_text None here means «use the code
    # fallback», never the original text.
    return {'ok': True, 'violations': [], 'safe_text': _truth_remainder(_safe_text(text, view, tokens, violations, sentences), view, tokens),
            'soft_violations': violations}


__all__ = ['check_reply', 'CODES', 'SOFT_CODES', 'SOFT_MODES', 'EFFECT_TOKENS', 'MAX_LEN', 'LEAK_WORDS']
