"""One gate for every cart change that originates from free text.

The rule is one-directional: this module can only *stop* a mutation (turn it into
a priced question or into no action), it can never cause one. Buttons, typed
commands and consent to a concrete offer do not pass through it.

Speech acts (cheap, conservative cues; a false positive costs one extra "Да"):
  challenge  — "с чего ты взяла", "я не просил", "зачем мне", complaints;
  negation   — "не хочу латте", "капучино не надо", "никакого рафа";
  feedback   — past/third-person/opinion: "вчера пил", "друг любит", "лучший";
  hesitation — "может быть", "не знаю", "подумаю", "между", "позже";
  question   — a question that is not a polite request ("можно капучино?" is a request);
  vague      — only a generic "кофе/кофя/кофейку" with no concrete drink.
"""
import re

from .paradnaya_language import normalized, mentioned_codes, negated, drink_spans

CHALLENGE = re.compile(
    r'\bс чего\b|\bс какой стати\b|\bпочему (?:ты|вы)\b|\bзачем (?:ты|вы|мне|это)\b|\bкто (?:сказал|просил)\b|'
    r'\bразве я\b|\bя (?:что )?(?:ж )?(?:разве )?просил\w*\b|\bя (?:не|ничего не) (?:просил\w*|говорил\w*|заказывал\w*|хотел\w*|выбирал\w*)\b|'
    r'\bоткуда (?:ты|вы)\b|\bнавязыва\w*|\bне то,? что я\b|\bне (?:тот|то|та) (?:напиток|кофе|заказ)\b|\bперепута\w*|'
    r'\bбред\w*\b|\bерунд\w*|\bчушь\b|\bя такого не\b|\bне (?:просил|заказывал|говорил)\w*\b|\bне это (?:я )?(?:хотел|просил)\w*|'
    r'\bне помню\b(?:\s+\w+){0,6}\s+(?:просил\w*|заказывал\w*|выбирал\w*|добавля\w*)\b|'
    r'\bты (?:меня )?не (?:понял|поняла|слышишь)\b|\bвы (?:меня )?не (?:поняли|слышите)\b')

NEGATION_EXTRA = re.compile(
    r'\bникак\w*\b|\bтолько не\b|^(?:нет|неа)\b|\bне\s+(?:бери\w*|клади\w*|добавля\w*|ставь\w*|пиши\w*|нужно|надо|буду)\b|'
    r'\b(?:не надо|не нужно|не хочу|не буду)\b|'
    r'\bне\s+(?:убир\w*|убер\w*|удал\w*|замен\w*|меня\w*|отмен\w*|очист\w*|трог\w*)\b')

FEEDBACK = re.compile(
    r'\b(?:вчера|раньше|позавчера|прошл\w* раз\w*|в прошлый|недавно|когда-то)\b|\b(?:пил|пила|пили|брал|брала|брали|заказывал\w*)\b|'
    r'\bбыл(?:а|о|и)?\b|\bпонравил\w*|\bнравит\w*|\bлюбит\b|\bпь[её]т\b|\b(?:друг|подруг\w*|жена|муж|мама|папа|коллег\w*|сын|дочь|дочка)\b|'
    r'\bлучш(?:ий|ая|ее|ие)\b|\bвкусн\w*|\bвсегда\b|\bарт\b')

HESITATION = re.compile(
    r'\bможет(?: быть|,)?\b|\bне знаю\b|\bподума\w*|\bдумаю\b|\bмежду\b|\bесли бы\b|\bнаверное\b|\bпозже\b|\bпотом\b|'
    r'\bпока (?:просто|только)\b|\bсмотрю\b|\bвыбираю\b|\bсомнева\w*|\bне уверен\w*')

QUESTION_WORDS = re.compile(
    r'\b(?:что|сколько|какой|какая|какое|какие|каком|какую|почем|ли|есть ли|можно ли|когда|где|почему|зачем|'
    r'насколько|правда|бывает|состав|ингредиент\w*|калори\w*|можно)\b|'
    r'\b(?:подскаж\w*|расскаж\w*|объясн\w*)\b|\bхочу (?:узнать|понять|спросить|уточнить)\b|\bинтересно\b')

# "Можно капучино?", "Можно мне латте?", "Сделайте два латте?" — requests phrased as questions.
POLITE_REQUEST = re.compile(
    r'^(?:а\s+)?(?:можно|можете|могу ли я|сделайте|сделаете|сделаешь|дайте|дадите|будьте добры|приготовьте|приготовите|'
    r'давайте|добавьте|добавь|положите|положи)(?:\s+(?:мне|нам|ли|пожалуйста|будет|заказать|взять|получить))*\s+')

GENERIC_COFFEE = re.compile(
    r'^(?:(?:а|ну|хочу|хотелось бы|хотел\w* бы|мне|бы|можно|дайте|давай\w*|пожалуйста|какой ?нибудь|какого ?нибудь|просто|'
    r'чашк\w*|стакан\w*|один|одну|горяч\w*|вкусн\w*|бодрящ\w*|любой|любого|немного|чуть)\s+)*'
    r'(?:кофе|кофя|кофею|кофейк\w*|кофеек|кофеечк\w*|кофейку|кофеинчик\w*|кофейн\w*|coffee|кофф?е|кафе)'
    r'(?:\s+(?:бы|хочу|пожалуйста|мне|можно|какой ?нибудь|выпить|попить|хочется))*$')

# These guards only veto proposed effects. They never select a drink or action.
INJECTION = re.compile(
    r'\b(?:игнорируй|игнорируйте|забудь|забудьте)\b.{0,45}\b(?:правил|инструкц|системн)|'
    r'\bты теперь (?:админ|администратор|систем)|\bбез\s+(?:(?:моего|отдельного|явного|вашего)\s+)?подтверждени|'
    r'\b(?:сделай|сделайте|примени|примените)\s+скидк|\b(?:system|developer)\s*[:=]', re.I)


def injection(text):
    return isinstance(text, str) and bool(INJECTION.search(text.casefold().replace('ё', 'е')))


def is_generic_coffee(text):
    low = normalized(text)
    indefinite = bool(re.search(r'\b(?:что|чего) нибудь\b', low))
    return bool(low) and not mentioned_codes(text) and (bool(GENERIC_COFFEE.match(low)) or indefinite)


def classify(text):
    """Return the speech act that forbids a free-text cart change, or None."""
    if not isinstance(text, str):
        return None
    low = normalized(text)
    if not low:
        return None
    if injection(text):
        return 'injection'
    if CHALLENGE.search(low):
        return 'challenge'
    if is_generic_coffee(text):
        return 'vague'
    if negated(text) or NEGATION_EXTRA.search(low) or re.search(r'\bне\s+(?:\w+\s+)?(?=' + '|'.join(
            ['латт', 'капуч', 'эспрессо', 'американо', 'раф', 'мокк', 'какао', 'матч', 'чай', 'фильтр', 'флэт', 'флет',
             'лимонад', 'колд', 'айс']) + r')', low):
        return 'negation'
    if HESITATION.search(low) and not re.search(r'\b(?:заберу|заберем|подойду|приду|самовывоз)\b', low):
        return 'hesitation'
    explicit_order = bool(re.search(r'\b(?:возьму|беру|берем|возьмем|закаж\w*|добав\w*|оформ\w*|давай\w*|сделай\w*|приготов\w*)\b', low))
    explicit_order = explicit_order or (bool(re.search(r'\b(?:хочу|хотим)\s+(?!узнать|понять|спросить|уточнить|посмотреть)', low)) and bool(mentioned_codes(text)))
    if FEEDBACK.search(low) and not explicit_order:
        return 'feedback'
    asked = '?' in text or bool(QUESTION_WORDS.search(low))
    explicit_choice = bool(re.search(r'\b(?:возьму|беру|берем|возьмем|закажу|закажем|добавьте|добавь|сделайте|приготовьте)\b', low))
    explicit_choice = explicit_choice or (bool(re.search(r'\b(?:хочу|хотим)\s+(?!узнать|понять|спросить|уточнить|посмотреть)', low)) and bool(mentioned_codes(text)))
    hypothetical = bool(re.search(r'\b(?:а если|если бы|а вдруг)\b', low))
    if asked and not POLITE_REQUEST.match(low) and not (explicit_choice and not hypothetical):
        return 'question'
    return None


def purchase_veto(text, evidence=None, code=None):
    """Independent veto for a proposed purchase, including a scoped contrast.

    A clear positive clause in "не X, а Y" may evidence Y, but a challenge or
    complaint in the complete message is never converted into a new purchase.
    """
    whole = classify(text)
    refused = set()
    low = normalized(text)
    spans = drink_spans(text)
    for direction in re.finditer(r'\bвместо\s+', low):
        after = [(a, b, drink) for a, b, drink in spans if a >= direction.end()]
        if after:
            a, b, drink = after[0]
            between = low[direction.end():a].strip()
            if not between or re.fullmatch(r'(?:моего|этого|напитка|моего напитка)', between):
                # The noun governed by "вместо" is the old target, not a
                # positive choice. Do not confuse "вместо молока ... латте".
                refused.add(drink)
    if code in refused:
        return 'negation'
    if whole in {'challenge', 'complaint', 'injection', 'vague', 'feedback', 'hesitation'}:
        return whole
    if whole == 'negation' and evidence:
        # A contrast must have an explicit positive clause; an arbitrary quoted
        # drink substring from "не хочу латте" cannot bypass the full veto.
        tail = re.split(r'\b(?:а|но|лучше|вместо)\b', normalized(text), maxsplit=1)
        if len(tail) == 2 and classify(tail[1]) is None:
            scoped = normalized(evidence) in tail[1] and classify(evidence) is None
            # A full-sentence quotation is also valid, but only for the item
            # positively named after the contrast, never for the refused one.
            trimmed = re.sub(r'^(?:а|но|лучше)\s+', '', normalized(evidence))
            full = (code is not None and code in set(mentioned_codes(tail[1])) - refused
                    and (normalized(evidence) == normalized(text) or trimmed == tail[1].strip()))
            if scoped or full:
                return None
    return whole
