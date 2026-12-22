"""Code-checked FACTS block for the voiced reply.

build_facts() reads the guest text, the catalogue, the guest's own session and
the guest's own orders/bookings, and returns a compact deterministic dict. The
block tells the model what really exists and what it really costs; it never
writes a session, quote, order or booking and never calls a model or network.

Matching is deliberately conservative. A drink is "mentioned" only on an exact
catalogue form, a known diminutive, or a tight single-candidate typo. Known
non-menu drinks (frappuccino, mochaccino, smoothies, food, ...) and loose near
misses become not_found with real catalogue alternatives. Nothing is guessed.
"""
from __future__ import annotations

import copy
import re
from datetime import datetime, timedelta, timezone

from .paradnaya_estimate import CARDINAL, COLLECTIVE, TOGETHER, _modifiers
from .paradnaya_language import drink_spans, normalized

VERSION = 1
MAX_CHARS = 1200
MAX_MENTIONED = 10
MAX_NOT_FOUND = 5
MAX_LINES = 20
MAX_PEOPLE = 40
HEADER = 'ФАКТЫ (проверено кодом; цены, суммы и наличие называйте только отсюда):'
ORDER_STATUS = {'pending': 'зарегистрирован, ждёт подтверждения сотрудника',
                'accepted': 'принят кофейней', 'preparing': 'готовится',
                'ready': 'готов к выдаче', 'issued': 'выдан', 'cancelled': 'отменён'}
BOOKING_STATUS = {'pending': 'заявка зарегистрирована, ждёт подтверждения сотрудника',
                  'accepted': 'заявка принята кофейней', 'issued': 'завершена',
                  'cancelled': 'отменена'}
PENDING_TEXT = {'checkout_quote': 'оформление заказа', 'cancel_quote': 'отмена заказа',
                'booking_quote': 'заявка на столик', 'cancel_booking_quote': 'отмена заявки на столик',
                'recipe_offer': 'изменение рецепта', 'offer_add': 'добавление в корзину'}

# Diminutives and frequent misspellings that unambiguously name ONE catalogue
# drink. Longest-span selection still lets "айс латте" or "эспрессо тоник" win.
EXTRA_FORMS = {
    'D01': [r'[эе]к?спрес+(?:о|ик\w*|ичк\w*|ич\w*)', r'espresso'],
    'D02': [r'американ(?:чик\w*|к[аиуе])', r'americano'],
    'D03': [r'фильтр(?:ик\w*|а|у|ом)?(?: кофе)?', r'фильтр кофе'],
    'D04': [r'кап+уч+(?:ин+\w*)?'],
    'D05': [r'лат+[еэ]\w*', r'латеш\w*'],
    'D06': [r'фл[эе]т(?:ик\w*)?'],
    'D07': [r'раф(?:ик\w*|чик\w*)'],
    'D09': [r'мока', r'мокко', r'мокк(?:и|у|ой|е|ою)'],
    'D10': [r'какао\w*', r'какавушк\w*'],
    'D11': [r'матч(?:а|и|у|ей|ой|ою|ик\w*|ечк\w*)', r'мача', r'матя', r'матчя'],
    'D19': [r'колд ?бр[юу]\w*', r'cold ?brew'],
    'D20': [r'лимона[дт]\w*'],
}
# Latin spellings: matched like Cyrillic forms and listed in menu aliases.
LATIN_ALIASES = {
    'D01': ['espresso', 'double espresso'], 'D02': ['americano'], 'D03': ['filter coffee', 'filter'],
    'D04': ['cappuccino', 'capuccino', 'cappucino'], 'D05': ['latte', 'caffe latte', 'cafe latte'],
    'D06': ['flat white', 'flatwhite'], 'D07': ['raf', 'vanilla raf', 'raf coffee'],
    'D08': ['caramel latte'], 'D09': ['mocha', 'mocca', 'mokka'], 'D10': ['cocoa', 'cacao', 'hot cocoa'],
    'D11': ['matcha', 'matcha latte'], 'D12': ['black tea'], 'D13': ['green tea'],
    'D14': ['sea buckthorn tea'], 'D15': ['cherry tea'], 'D16': ['iced latte', 'ice latte'],
    'D17': ['iced matcha latte', 'ice matcha latte'], 'D18': ['espresso tonic'],
    'D19': ['cold brew', 'coldbrew'], 'D20': ['lemonade', 'citrus lemonade'],
}
TEA_WORD = r'ча(?:й|я|ю|ем|е|ек|йк\w*|ечк\w*|йн\w*)'
TEA_CODES = ('D12', 'D13', 'D14', 'D15')

# Known drinks/foods that are NOT in this catalogue. Features name catalogue-
# derived categories (see _features) used to choose real alternatives.
NOT_IN_MENU = [
    ('Фраппучино', r'фр[аеэ]п+у?ч+[иеа]н+\w*|фр[аеэ]п+[еэ]|frap+uc+h?ino\w*|frap+e', 'drink', ('coffee', 'cold', 'milk')),
    # Only decaf COFFEE is absent; "какао без кофеина" is a true description, not a miss.
    ('Декаф', r'дека[фв]\w*|decaf\w*|(?:кофе|эспрессо|латт?е|капучино|американо|раф)\w* без кофеина|'
              r'бескофеинов\w* (?:кофе|эспрессо|латт?е|капучино|американо|раф)\w*', 'drink', ('caffeine_free', 'milk')),
    ('Мокаччино', r'мок[аоуэ]ч+[иеа]н+\w*|moc+h?ac+h?ino', 'drink', ('coffee', 'chocolate', 'milk')),
    ('Эспрессо-мартини', r'эспрессо мартини\w*|espresso martini', 'drink', ('coffee', 'cold')),
    ('Горячий шоколад', r'горяч\w* шоколад\w*|hot chocolate', 'drink', ('chocolate', 'milk', 'sweet')),
    ('Глясе', r'(?:кофе )?гл[яеи]с+[еэ]|(?:caf+[eé] )?glac[eé]', 'drink', ('coffee', 'cold', 'milk')),
    ('Кортадо', r'кортад\w*|cortado', 'drink', ('coffee', 'milk')),
    ('Макиато', r'(?:латт?е )?мак+и?[аья]т+о\w*|(?:latte )?mac+h?iat+o', 'drink', ('coffee', 'milk')),
    ('Ристретто', r'ристрет+о\w*|ristretto', 'drink', ('coffee',)),
    ('Лунго', r'лунго|lungo', 'drink', ('coffee',)),
    ('Доппио', r'доп+ио|doppio', 'drink', ('coffee',)),
    ('Бамбл', r'бамбл\w*|bumble', 'drink', ('coffee', 'cold', 'fruit')),
    ('Мате', r'мате|mate|yerba mate', 'drink', ('tea',)),
    ('Масала', r'масал\w*(?: ' + TEA_WORD + r')?|masala(?: chai| tea)?|chai latte', 'drink', ('tea', 'milk', 'sweet')),
    ('Каркаде', r'каркаде|hibiscus(?: tea)?|karkade', 'drink', ('tea', 'fruit')),
    ('Улун', r'улун\w*|oolong', 'drink', ('tea',)),
    ('Пуэр', r'пу[эе]р\w*|pu ?erh', 'drink', ('tea',)),
    ('Иван-чай', r'иван ' + TEA_WORD, 'drink', ('tea',)),
    ('Травяной чай', r'травян\w* ' + TEA_WORD, 'drink', ('tea', 'fruit')),
    ('Ромашковый чай', r'ромашк\w*(?: ' + TEA_WORD + r')?', 'drink', ('tea',)),
    ('Смузи', r'смузи|smoothies?', 'drink', ('fruit', 'cold')),
    ('Милкшейк', r'мил[кл]?шейк\w*|молочн\w* коктейл\w*|milk ?shakes?', 'drink', ('milk', 'cold', 'sweet')),
    ('Сок', r'сок(?:а|и|у|ом|ов)?|фреш(?:а|и|у)?|juice|fresh juice', 'drink', ('fruit', 'cold')),
    ('Глинтвейн', r'глинтвейн\w*|mulled wine', 'drink', ('fruit', 'sweet')),
    ('Десерты', r'десерт\w*|пирожн\w*|сладост\w*|desserts?|pastry|pastries', 'food', ()),
    ('Круассаны', r'круас+ан\w*|croissants?', 'food', ()),
    ('Чизкейк', r'чизкейк\w*|cheesecakes?', 'food', ()),
    ('Торты', r'торт(?:ы|ов|ик\w*|а|у)?|cakes?', 'food', ()),
    ('Выпечка', r'выпечк\w*|булоч\w*|булк\w*|пирог\w*|пирожк\w*|маффин\w*|кекс\w*|печень\w*|эклер\w*|брауни|muffins?|cookies?|brownies?|eclairs?|buns?', 'food', ()),
    ('Сэндвичи', r'с[эе]ндвич\w*|бутерброд\w*|сырник\w*|sandwich\w*', 'food', ()),
]
# Flavours a guest may name for a drink. Availability is decided by the catalogue only: a flavour exists when
# an allowed syrup of that drink has it in its name (price_line accepts it) or the drink already contains it.
# Otherwise "лавандовый раф" is a not_found variant, never plain raf.
FLAVOURS = [
    (r'ванил\w*', 'ванильный'), (r'карамел\w*', 'карамельный'), (r'орех\w*|орехов\w*', 'ореховый'),
    (r'кокос\w*', 'кокосовый'), (r'шоколад\w*', 'шоколадный'), (r'лаванд\w*', 'лавандовый'),
    (r'мят(?:н\w*|ой|а|у)', 'мятный'), (r'тыкв\w*', 'тыквенный'), (r'мед(?:ов\w*|ом|а|у)', 'медовый'),
    (r'халв\w*', 'халвичный'), (r'банан\w*', 'банановый'), (r'клубни\w*', 'клубничный'),
    (r'ягод\w*', 'ягодный'), (r'малин\w*', 'малиновый'), (r'пряни\w*', 'пряничный'),
    (r'клен\w*', 'кленовый'), (r'фисташ\w*', 'фисташковый'), (r'имбир\w*', 'имбирный'),
    (r'апельсин\w*', 'апельсиновый'), (r'черни\w*', 'черничный'), (r'арахис\w*', 'арахисовый'),
    (r'попкорн\w*', 'попкорновый'), (r'роз(?:ов\w*|ой|а|ы)', 'розовый'), (r'кори[цч]\w*', 'коричный'),
    (r'кардамон\w*', 'кардамоновый'), (r'вишн\w*', 'вишнёвый'), (r'облепих\w*', 'облепиховый'),
    (r'цитрус\w*', 'цитрусовый'), (r'карамел\w* солен\w*|солен\w* карамел\w*', 'солёно-карамельный'),
]
FLAVOUR_KEY = {'ванильный': 'ванил', 'карамельный': 'карамел', 'ореховый': 'орех', 'кокосовый': 'кокос',
               'шоколадный': 'шоколад', 'солёно-карамельный': 'солен'}
SHORT_NAME = {'D07': 'раф', 'D14': 'облепиховый чай', 'D20': 'лимонад', 'D10': 'какао'}
# Milk replacements other than the catalogue's oat option.
MILK = [('Миндальное молоко', r'миндальн\w*|almond milk'), ('Кокосовое молоко', r'кокосов\w* (?:молок|напит)\w*|coconut milk'),
        ('Соевое молоко', r'соев\w*|soy milk|soya milk'), ('Безлактозное молоко', r'безлактозн\w*|lactose free(?: milk)?'),
        ('Рисовое молоко', r'рисов\w* (?:молок|напит)\w*|rice milk'), ('Банановое молоко', r'бананов\w* (?:молок|напит)\w*')]
# Public, read-only table of known absent drinks/foods/options for the reply verifier. Patterns apply to
# paradnaya_language.normalized(text) with word boundaries, exactly as known_absent() does. Dynamic misses
# ("айс-раф", "лавандовый раф", near-miss typos) are reported per turn in facts.not_found.
KNOWN_ABSENT = tuple(
    [{'display': d, 'pattern': p, 'category': c, 'features': tuple(f)} for d, p, c, f in NOT_IN_MENU]
    + [{'display': d, 'pattern': p, 'category': 'option', 'features': ()} for d, p in MILK])


def known_absent(text):
    """[{display, category, span}] of KNOWN_ABSENT mentions in normalized(text)."""
    low = normalized(text) if isinstance(text, str) else ''
    found = []
    for entry in KNOWN_ABSENT:
        for match in re.finditer(r'(?<!\w)(?:' + entry['pattern'] + r')(?!\w)', low):
            found.append({'display': entry['display'], 'category': entry['category'],
                          'span': [match.start(), match.end()]})
    return sorted(found, key=lambda x: (x['span'][0], -x['span'][1], x['display']))


# "айс" + a hot catalogue drink that has no iced version in this catalogue.
ICED_BASE = {'D01': 'эспрессо', 'D02': 'американо', 'D03': 'фильтр-кофе', 'D04': 'капучино',
             'D06': 'флэт уайт', 'D07': 'раф', 'D08': 'карамельный латте', 'D09': 'мокка',
             'D10': 'какао'}
ICED_VARIANT = {'D05': 'D16', 'D11': 'D17'}
# Words that are never a drink even when they look like one.
STOP = frozenset('''какой какая какое какие каком какую каких также такое такой такая
только тоже этого этому потом почему сколько вообще вместо кроме можно нужно
надо хотим хочу хотела хотели давай давайте спасибо пожалуйста привет здравствуйте
американцы американец американский американская американское заказ заказать
заказы заказе оформить оформите корзина корзину корзине меню столик столика
спрашивает спрашивают спросил спросила пятый пятого пятая четвертый третий второй первый
ещё ладно хорошо отлично понятно сделать сделайте сделаю'''.split())
# Conditions, payment and service words: never a drink, never not_found, whatever their spelling distance to a
# menu name.
CONDITION = re.compile(
    r'(?<!\w)(?:карт\w*|налич\w*|наличк\w*|оплат\w*|плат\w*|сбп|qr|терминал\w*|перевод\w*|'
    r'безнал\w*|кешб\w*|бонус\w*|скидк\w*|акци\w*|чаев\w*|сдач\w*|чек\w*|достав\w*|курьер\w*|'
    r'собой|навынос|вынос|wi ?fi|wifi|вай ?фа\w*|интернет\w*|розет\w*|заряд\w*|туалет\w*|уборн\w*|'
    r'парков\w*|машин\w*|столик\w*|стол\w*|брон\w*|мест\w*|посид\w*|сесть|адрес\w*|улиц\w*|'
    r'метро|наход\w*|где|работ\w*|открыт\w*|закрыт\w*|круглосуточ\w*|час\w*|время|времени|'
    r'минут\w*|скольк\w*|график\w*|выходн\w*|питом\w*|собак\w*|кошк\w*|коляск\w*|пандус\w*|'
    r'крышк\w*|трубоч\w*|салфет\w*|стакан\w*|пакет\w*|упаков\w*|размеш\w*|держател\w*|'
    r'аллерг\w*|калори\w*|кбжу|состав\w*|ингредиент\w*|отмен\w*|заказ\w*|статус\w*|корзин\w*)(?!\w)')
# Short item questions that continue the previous turn.
FOLLOW_UP_FILLER = frozenset('здравствуйте здравствуй привет добрый доброе день вечер утро пожалуйста '
                             'а и ну вот так тогда скажите подскажите'.split())
FOLLOW_UP_WORDS = frozenset('''есть ли у вас он она оно они его ее него нее такой такая такое такие это этот
эта сколько стоит стоят будет выйдет почем цена цену какая какой какое какие что в нем ней по составу состав
ингредиенты объем калории калорийность кбжу сладкий сладкая крепкий холодный горячий большой бывает делаете
сейчас еще там вообще итоге то'''.split())
FOLLOW_UP_CUE = frozenset('сколько почем цена цену какая какой какое какие ли состав составу ингредиенты '
                          'объем калории калорийность кбжу'.split())


def _follow_up(text, low):
    """A short question about the previous item, with no answer/consent/refusal words."""
    words = [w for w in low.split() if w not in FOLLOW_UP_FILLER]
    if not words or len(words) > 8 or any(w not in FOLLOW_UP_WORDS for w in words):
        return False
    return '?' in text or any(w in FOLLOW_UP_CUE for w in words)


AVAILABILITY = re.compile(r'\b(?:есть|нету|нет|бывает|бывают|делаете|готовите|подаете|продаете|'
                          r'найдется|найдутся|где|имеется|можно)\b')
NUM_WORD = r'(?:\d{1,2}|' + '|'.join(sorted(CARDINAL, key=len, reverse=True)) + r')'
COLL_WORD = r'(?:' + '|'.join(sorted(COLLECTIVE, key=len, reverse=True)) + r')'
UNIT = r'(?:шт\w*|штук\w*|чаш\w*|стакан\w*|порци\w*|кружк\w*)'
PEOPLE_NOUN = r'(?:человек\w*|чел|гост\w*|персон\w*|людей)'


def _rub(value):
    return f'{value} ₽'


def _plain(value):
    return normalized(value) if isinstance(value, str) else ''


def _distance(a, b, limit=3):
    """Optimal-string-alignment distance; returns limit+1 once exceeded."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2 = None
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if (prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2]
                    and a[i - 2] == b[j - 1]):
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


def _fold(word):
    return word.replace('э', 'е')


def _safe_display(value):
    """Letters, space and hyphen only, at most 40 characters (injection-proof)."""
    text = re.sub(r'[^A-Za-zА-Яа-яЁё \-]+', ' ', value if isinstance(value, str) else '')
    text = re.sub(r'\s+', ' ', text).strip(' -')[:40].strip(' -')
    return text[:1].upper() + text[1:] if text else ''


def _features(item):
    """Category signals derived from catalogue ingredients only."""
    ingredients = [x.casefold().replace('ё', 'е') for x in item.get('ingredients', [])]
    joined = ' '.join(ingredients)
    result = set()
    if 'лед' in ingredients:
        result.add('cold')
    if re.search(r'эспрессо|кофе', joined):
        result.add('coffee')
    if re.search(r'молоко|сливки', joined):
        result.add('milk')
    if re.search(r'чай|матча', joined):
        result.add('tea')
    if re.search(r'какао|шоколад', joined):
        result.add('chocolate')
    if re.search(r'сахар|сироп', joined):
        result.add('sweet')
    if re.search(r'лимон|апельсин|вишня|облепиха', joined):
        result.add('fruit')
    if not result & {'coffee', 'tea'}:
        result.add('caffeine_free')
    return result


# browse categories built from catalogue data only (code, name, ingredients; tags if a catalogue ever carries
# them). A position whose ingredients are missing is never placed by guess.
BROWSE_TITLES = (('coffee_milk', 'Кофе с молоком'), ('coffee_black', 'Чёрный кофе'), ('tea', 'Чай'),
                 ('cold', 'Холодные напитки'), ('no_coffee', 'Без кофе'))
MAX_CATEGORY_CODES = 12
_COFFEE = re.compile(r'(?<!\w)(?:эспрессо|кофе\w*)(?!\w)')
_TEA = re.compile(r'(?<!\w)(?:ча[йяюе]\w*|матч\w*)(?!\w)')
_DAIRY = re.compile(r'(?<!\w)(?:молок\w*|сливк\w*|сливок)(?!\w)')
_ICE = re.compile(r'(?<!\w)(?:лед|льд\w*)(?!\w)')


def _category_text(item):
    """(name, ingredients, tags) folded; ingredients None when absent or malformed."""
    fold = lambda value: value.casefold().replace('ё', 'е') if isinstance(value, str) else ''
    ingredients = item.get('ingredients')
    if not isinstance(ingredients, list) or not ingredients or not all(isinstance(x, str) for x in ingredients):
        ingredients = None
    else:
        ingredients = ' | '.join(fold(x) for x in ingredients)
    tags = item.get('tags')
    tags = ' | '.join(fold(x) for x in tags if isinstance(x, str)) if isinstance(tags, list) else ''
    return fold(item.get('name')), ingredients, tags


def _browse_categories(items):
    members = {key: [] for key, _ in BROWSE_TITLES}
    for code, item in items.items():
        if not isinstance(item, dict) or not isinstance(code, str):
            continue
        name, ingredients, tags = _category_text(item)
        if ingredients is None:
            continue  # composition unknown: no category at all
        coffee = bool(_COFFEE.search(ingredients) or _COFFEE.search(tags))
        # Tea leaf or matcha in the composition. A drink only NAMED "чай" (D14/D15: fruit, sugar, water) is
        # still shown as tea, but "без кофе" is decided by the composition alone.
        tea = bool(_TEA.search(ingredients))
        tea_named = bool(re.search(r'(?<!\w)ча[йяюе]\w*(?!\w)', name + ' | ' + ingredients + ' | ' + tags))
        dairy = bool(_DAIRY.search(ingredients))
        if coffee and dairy:
            members['coffee_milk'].append(code)
        if coffee and not dairy and not tea:
            members['coffee_black'].append(code)
        if tea_named and not coffee and not _ICE.search(ingredients):
            members['tea'].append(code)
        if _ICE.search(ingredients):
            members['cold'].append(code)
        if not _COFFEE.search(ingredients) and not tea:
            members['no_coffee'].append(code)
    return {key: {'title': title, 'codes': tuple(members[key])} for key, title in BROWSE_TITLES if members[key]}


def browse_categories(catalog):
    """{id: {'title', 'codes'}} for coffee_milk, coffee_black, tea, cold, no_coffee.

    Built from catalogue data only, in catalogue order; an empty category is
    omitted. Black and green tea (and matcha) are tea, never "no_coffee";
    "no_coffee" is decided by the composition only (no tea leaf, coffee, matcha)."""
    items = getattr(catalog, 'items', None)
    if not isinstance(items, dict):
        return {}
    cached = getattr(catalog, '_facts_categories', None)
    if cached is None or cached[0] is not items:
        cached = (items, _browse_categories(items))
        try:
            catalog._facts_categories = cached
        except AttributeError:
            pass
    return {key: {'title': value['title'], 'codes': list(value['codes'])} for key, value in cached[1].items()}


class _Vocab:
    """Catalogue-derived forms; built per catalogue, deterministic order."""

    def __init__(self, catalog):
        self.items = catalog.items
        self.order = list(catalog.items)
        words = {}
        for code in self.order:
            item = self.items[code]
            for form in [item.get('name', '')] + list(item.get('aliases', [])):
                form = _plain(form)
                if form and ' ' not in form and len(form) >= 4:
                    words.setdefault(_fold(form), set()).add(code)
        self.words = {key: tuple(sorted(value, key=self.order.index)) for key, value in sorted(words.items())}
        self.alias_patterns = {}
        for code in self.order:
            forms = [_plain(x) for x in self.items[code].get('aliases', [])] + [_plain(self.items[code]['name'])]
            self.alias_patterns[code] = sorted({re.escape(x) for x in forms if x}, key=lambda x: (-len(x), x))
        # Ingredient and option words ("лимона", "кокосом") are never typos of
        # a drink: "латте с лимоном" must not become a lemonade or a miss.
        stems = set()
        sources = [x for item in self.items.values() for x in item.get('ingredients', [])]
        sources += [x.get('name', '') for x in getattr(catalog, 'modifiers', {}).values()]
        for source in sources:
            for word in _plain(source).split():
                word = _fold(word)
                if len(word) >= 4 and word not in self.words:
                    stems.add((word[:-1] if word[-1] in 'аеиоуыюяй' and len(word) > 4 else word, word))
        self.stems = tuple(sorted(stems))
        # Consultation topics of the catalogue (Wi-Fi, parking, packing ...) are not drinks.
        guidance = set()
        for topic in getattr(catalog, 'data', {}).get('consultation_guidance', []):
            for keyword in topic.get('keywords', []) if isinstance(topic, dict) else []:
                keyword = _plain(keyword)
                if len(keyword) >= 3 and not any(_fold(w).startswith(_fold(keyword)) for w in self.words):
                    guidance.add(keyword)
        self.guidance = tuple(sorted(guidance))


def _vocab(catalog):
    cached = getattr(catalog, '_facts_vocab', None)
    if cached is None or cached.items is not catalog.items:
        cached = _Vocab(catalog)
        try:
            catalog._facts_vocab = cached
        except AttributeError:
            pass
    return cached


def _scan(low, catalog):
    """Return (spans, unknown) on normalized text. Longest span wins overall."""
    vocab = _vocab(catalog)
    found = []  # (start, end, kind, payload)
    for start, end, code in drink_spans(low):
        if code in catalog.items:
            found.append((start, end, 'code', code))
    for code in vocab.order:
        patterns = (vocab.alias_patterns.get(code, []) + EXTRA_FORMS.get(code, [])
                    + [re.escape(x) for x in LATIN_ALIASES.get(code, [])])
        for pattern in patterns:
            for match in re.finditer(r'(?<!\w)(?:' + pattern + r')(?!\w)', low):
                found.append((match.start(), match.end(), 'code', code))
    for index, (_display, pattern, _kind, _features_hint) in enumerate(NOT_IN_MENU):
        for match in re.finditer(r'(?<!\w)(?:' + pattern + r')(?!\w)', low):
            found.append((match.start(), match.end(), 'unknown', index))
    for index, (_display, pattern) in enumerate(MILK):
        for match in re.finditer(r'(?<!\w)(?:на\s+)?(?:' + pattern + r')(?:\s+(?:молок|напит)\w*)?(?!\w)', low):
            found.append((match.start(), match.end(), 'option', index))
    found.extend(_flavour_misses(low, catalog, [x for x in found if x[2] == 'code']))
    for match in re.finditer(r'(?<!\w)(?:айс|ice|iced)\s+(\w+(?:\s+\w+)?)', low):
        tail = match[1]
        inner = [(a, b, c) for a, b, k, c in found if k == 'code'
                 and a == match.start(1) and b <= match.start(1) + len(tail)]
        if inner:
            a, b, code = max(inner, key=lambda x: (x[1] - x[0], x[2]))
            if code in ICED_BASE:
                found.append((match.start(), b, 'iced', code))
            elif code in ICED_VARIANT and ICED_VARIANT[code] in catalog.items:
                found.append((match.start(), b, 'code', ICED_VARIANT[code]))
    for match in re.finditer(r'(?<!\w)' + TEA_WORD + r'(?!\w)', low):
        found.append((match.start(), match.end(), 'tea', None))
    priority = {'unknown': 0, 'iced': 0, 'flavour': 0, 'option': 0, 'code': 1, 'tea': 2}
    selected = []
    for start, end, kind, payload in sorted(found, key=lambda x: (-(x[1] - x[0]), priority[x[2]], x[0], str(x[3]))):
        if not any(start < b and end > a for a, b, _, _ in selected):
            selected.append((start, end, kind, payload))
    return sorted(selected, key=lambda x: (x[0], x[1]))


def _flavour_available(catalog, code, adjective):
    """True when the catalogue offers this flavour for this drink (syrup or recipe)."""
    item = catalog.items[code]
    key = FLAVOUR_KEY.get(adjective, adjective[:5])
    ingredients = ' '.join(_fold(_plain(x)) for x in item.get('ingredients', []) + [item.get('name', '')])
    if _fold(key[:4]) in ingredients:
        return True
    table = getattr(catalog, 'modifiers', {}) or {}
    for mod in item.get('allowed_modifiers', []):
        name = table.get(mod, {}).get('name', '') if isinstance(table.get(mod), dict) else ''
        if mod.startswith('syrup:') and any(_fold(w).startswith(_fold(key[:4])) for w in _plain(name).split()):
            if adjective == 'карамельный' and 'солен' in _fold(_plain(name)):
                continue
            try:
                catalog.price_line(code, 1, [mod])
            except (ValueError, TypeError, KeyError):
                continue
            return True
    return False


def _flavour_misses(low, catalog, code_spans):
    """("лавандовый раф" | "раф лавандовый" | "раф с лавандой") -> unavailable variant spans."""
    maximal = [(a, b, c) for a, b, _, c in code_spans
               if not any(a2 <= a and b <= b2 and (b2 - a2) > (b - a) for a2, b2, _, _ in code_spans)]
    result = []
    for a, b, code in sorted(set(maximal)):
        before = re.search(r'(?:^|\s)(\w+)\s+$', low[:a])
        after = low[b:]
        candidates = []
        if before:
            candidates.append((a - len(before[0]) + len(before[0]) - len(before[0].lstrip()), b, before[1]))
        post = re.match(r'\s+(\w+)(?!\s+(?:молок|напит))', after)
        if post and not re.match(r'\s+на\b', after):
            candidates.append((a, b + post.end(), post[1]))
        tail = re.match(r'\s+(?:с|со)\s+(?:сироп\w*\s+)?(\w+(?:\s+\w+)?)', after)
        if tail:
            candidates.append((a, b + tail.end(), tail[1]))
        for start, end, words in candidates:
            for pattern, adjective in FLAVOURS:
                if re.match(r'(?:' + pattern + r')(?!\w)', words):
                    if not _flavour_available(catalog, code, adjective):
                        result.append((start, end, 'flavour', (code, adjective)))
                    break
            else:
                continue
            break
    return result


# closed classes of Russian (pronouns, question words, prepositions, conjunctions, particles, adverbs of time
# and degree, modal words) never name a drink: «До какого времени можно отменить?» is not a typo of «Какао».
_FUNCTION_WORD = re.compile(
    r'(?:как(?:ой|ого|ому|им|ом|ая|ую|ое|ие|их|ими)(?:-то|-нибудь|-либо)?|никак\w*|некотор\w*|котор\w*|так(?:ой|ого|ому|им|ом|ая|ую|ое|ие|их|ими)|'
    r'эт(?:от|ого|ому|им|ом|ой|ими?|их)|сам(?:ый|ого|ому|ым|ом|ая|ую|ое|ой|ые|ых|ими?|ими)|кажд\w*|люб(?:ой|ого|ому|ым|ом|ая|ую|ое|ые|ых|ыми)|'
    r'друг(?:ой|ого|ому|им|ом|ая|ую|ое|ие|их|ими)|ина(?:че|я)|ин(?:ой|ого|ую|ые)|ваш\w{0,3}|наш\w{0,3}|сво(?:й|его|ему|им|ем|я|ю|е|и|их|ими)|'
    r'кого|кому|чего|чему|чем|ничего|никого|некого|нечего|что-то|кто-то|чтобы|потому|поэтому|почему|зачем|отчего|откуда|куда|туда|сюда|когда|'
    r'тогда|всегда|иногда|никогда|сколько|столько|несколько|насколько|настолько|каково|таково|одинаков\w*|если|либо|также|тоже|только|лишь|даже|'
    r'хотя|пусть|разве|неужели|после|перед|через|около|между|кроме|вместо|вместе|против|ради|сразу|сейчас|теперь|потом|затем|позже|раньше|скоро|'
    r'долго|давно|недавно|сегодня|завтра|вчера|послезавтра|утром|днем|вечером|ночью|рано|поздно|очень|совсем|вообще|почти|просто|прямо|точно|'
    r'ровно|примерно|обычно|часто|редко|быстро|много|мало|немного|больше|меньше|можно|нужно|надо|нельзя|возможно|конечно|наверное|кажется|'
    r'пожалуйста|спасибо|кстати|например|значит|итак|опять|снова|обратно|отдельно|иначе|здесь|там|тут|везде|нигде|один|одна|одну|одно|одного|'
    r'одной|оба|обе|обоих|двое|трое)')


def _fuzzy(low, covered, catalog, has_drinks):
    """Typos of single-word names: confident match, ambiguity, or near miss."""
    vocab = _vocab(catalog)
    confident, ambiguous, near = [], [], []
    context = bool(AVAILABILITY.search(low)) or has_drinks
    for match in re.finditer(r'[^\W\d_]{4,}', low):
        if any(match.start() < b and match.end() > a for a, b in covered):
            continue
        token = match[0]
        folded = _fold(token)
        if token in STOP or CONDITION.fullmatch(token) or _FUNCTION_WORD.fullmatch(token.replace('ё', 'е')):
            continue
        scored = []
        for word, codes in vocab.words.items():
            if word[0] != folded[0]:
                continue
            scored.append((_distance(folded, word), word, codes))
        if not scored:
            continue
        best = min(x[0] for x in scored)
        if any(folded.startswith(stem) and _distance(folded, word) <= best for stem, word in vocab.stems):
            continue
        best_codes = []
        for dist, _word, codes in sorted(scored, key=lambda x: (x[0], x[1])):
            if dist == best:
                best_codes.extend(c for c in codes if c not in best_codes)
        limit = 1 if len(folded) < 8 else 2
        if len(folded) >= 5 and best <= limit:
            if len(best_codes) == 1:
                confident.append((match.start(), match.end(), best_codes[0], token))
            else:
                ambiguous.append((token, tuple(sorted(best_codes, key=vocab.order.index))))
        elif (context and len(folded) >= 6 and best <= (3 if len(folded) >= 9 else 2)
                and not any(folded.startswith(_fold(k)) for k in vocab.guidance) and folded[:2] == next(
                w for d, w, _ in sorted(scored, key=lambda x: (x[0], x[1])) if d == best)[:2]):
            near.append((match.start(), match.end(), token, best))
    return confident, ambiguous, near


def _alternatives(catalog, features, exclude=(), seed=None, limit=3):
    order = list(catalog.items)
    if features:
        weights = {name: len(features) - i for i, name in enumerate(features)}
        scored = []
        for code in order:
            if code in exclude:
                continue
            have = _features(catalog.items[code])
            score = sum(w for name, w in weights.items() if name in have)
            if score > 0:
                scored.append((-score, order.index(code), code))
        codes = [c for _, _, c in sorted(scored)[:limit]]
    else:
        codes = []
    if seed:
        ranked = sorted((_distance(_fold(seed), _fold(_plain(catalog.items[c]['name'])), 20), order.index(c), c)
                        for c in order if c not in exclude and c not in codes)
        codes.extend(c for _, _, c in ranked[:max(0, min(limit, 3) - len(codes))])
    result = []
    for code in codes[:limit]:
        line = catalog.price_line(code)
        result.append({'code': code, 'name': line['name'], 'price_rub': line['unit_price_rub']})
    return result


def _mod_names(catalog, mods):
    table = getattr(catalog, 'modifiers', {}) or {}
    names = []
    for mod in mods:
        name = table.get(mod, {}).get('name') if isinstance(table.get(mod), dict) else None
        names.append(name[:1].lower() + name[1:] if isinstance(name, str) and name else mod)
    return names


# «Сколько стоит кофе?» names no drink: three usual ones with prices.
COFFEE_PRICE = re.compile(r'\b(?:сколько|почем|цен[аыу]|стоит|стоимость)\b')
COFFEE_WORD = re.compile(r'\bкофе\b')
COFFEE_CODES = ('D02', 'D04', 'D05')
# An extra portion the guest named. Without it «мокка с шоколадом» tells what the drink is made of, not a paid addition.
EXTRA_PORTION = re.compile(r'\b(?:ещ[её]|двойн\w*|двумя|доп|дополнительн\w*|добавочн\w*|лишн\w*|экстра|побольше|больше|добав\w*)\W+'
                           r'(?:порци\w*\s+)?(?:(?:шоколадн|ванильн|карамельн|сахарн)\w*\s+)?(?:сироп|порци|шоколад|ванил|карамел)\w*')


def _recipe(catalog, code, segment):
    try:
        mods = _modifiers(segment)
    except (re.error, TypeError, ValueError):
        return None
    if mods and not EXTRA_PORTION.search(segment):
        from .paradnaya_reply_check import _in_recipe       # one rule for the facts and for the check of the reply
        made = catalog.items[code].get('ingredients')
        mods = [m for m in mods if not _in_recipe(made, (catalog.modifiers.get(m) or {}).get('name') or '')]
    if not mods:
        return None
    try:
        line = catalog.price_line(code, 1, mods)
    except (ValueError, TypeError, KeyError):
        return None
    return line['modifiers'], line['unit_price_rub']


def _count(word):
    if word is None:
        return None
    if word.isdigit():
        return int(word)
    return CARDINAL.get(word, COLLECTIVE.get(word))


def _guests(low):
    patterns = [
        r'(?<!\bу )\bнас\s+(\d{1,2})(?:\s*-?\s*(?:ро|еро|ером|ерых|ых|ой|ем|х))?\b',
        r'(?<!\bу )\bнас\s+(' + COLL_WORD + r'|' + NUM_WORD + r')\b',
        r'\b(\d{1,2})\s*-?\s*(?:ро|еро|ером|ерых)\b',
        r'\b(?:на|для)\s+(' + COLL_WORD + r')\b',
        r'\b(?:на|для)\s+(' + NUM_WORD + r')\s+' + PEOPLE_NOUN + r'\b',
        r'\bкомпани\w*\s+из\s+(' + NUM_WORD + r')\b',
        r'\b(' + NUM_WORD + r')\s+' + PEOPLE_NOUN + r'\b',
        r'\b(' + COLL_WORD + r')\b',
    ]
    for pattern in patterns:
        match = re.search(pattern, low)
        if match:
            value = _count(match[1])
            if value is not None and 1 <= value <= MAX_PEOPLE:
                return value
    for word, value in TOGETHER.items():
        if re.search(r'\b' + word + r'\b', low):
            return value
    return None


def _quantity(low, start, end, stop):
    before = low[:start].split()
    # A count must be named at the item: "два латте" yes; "нас двое, латте" / "нас 2, латте" no.
    if (before and before[-1] not in COLLECTIVE and _count(before[-1]) is not None
            and not (len(before) > 1 and before[-2] in ('по', 'нас'))):
        return _count(before[-1])
    if len(before) > 1 and re.fullmatch(UNIT, before[-1]) and _count(before[-2]) is not None:
        return _count(before[-2])
    after = low[end:stop]
    match = re.match(r'(?:\s+(?!\d)\w+){0,3}?\s+(?:(?:[xх](\d{1,2}))|(\d{1,2})\s*' + UNIT + r'|(?:на|для)\s+('
                     + COLL_WORD + r'|' + NUM_WORD + r'\s+' + PEOPLE_NOUN + r'))(?!\w)', after)
    if match:
        if match[3]:
            return _count(match[3].split()[0])
        return int(match[1] or match[2])
    return None


def _customer(chat_id, customer):
    """Own customer key only; an int chat_id must agree with the customer key."""
    if isinstance(chat_id, str) and chat_id and len(chat_id) <= 180:
        return chat_id
    if isinstance(customer, str) and type(chat_id) is int and not isinstance(chat_id, bool):
        match = re.fullmatch(r'telegram:\d+:(-?\d+)', customer)
        if match and int(match[1]) == chat_id:
            return customer
    return None


def _priced_lines(catalog, rows, stored_price=False):
    lines, total = [], 0
    for row in rows[:MAX_LINES]:
        if not isinstance(row, dict):
            continue
        code, quantity = row.get('code'), row.get('quantity', 1)
        mods = row.get('modifiers', row.get('recipe', []))
        mods = list(mods) if isinstance(mods, list) else []
        if not isinstance(code, str) or code not in catalog.items or type(quantity) is not int or not 1 <= quantity <= 40:
            continue
        unit = row.get('unit_price_rub') if stored_price else None
        name = catalog.items[code]['name']
        if type(unit) is not int or unit < 0:
            try:
                priced = catalog.price_line(code, quantity, mods)
            except (ValueError, TypeError, KeyError):
                continue
            unit, mods = priced['unit_price_rub'], priced['modifiers']
        line = {'code': code, 'name': name, 'quantity': quantity, 'recipe': sorted(mods),
                'sum_rub': unit * quantity}
        if line['recipe']:
            line['recipe_names'] = _mod_names(catalog, line['recipe'])
        if isinstance(row.get('line_id'), str):
            line = {'line_id': row['line_id'], **line}
        lines.append(line)
        total += line['sum_rub']
    return lines, total


def _structural(state):
    from .paradnaya_state import StateConflict, ensure_state
    if not isinstance(state, dict):
        return {}
    try:
        return ensure_state(state)['dialogue_state']
    except (StateConflict, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _cart(catalog, state):
    legacy = state.get('cart') if isinstance(state, dict) else None
    if not isinstance(legacy, list) or not legacy:
        return None
    slots = _structural(state).get('cart', [])
    rows = []
    for index, row in enumerate(legacy[:MAX_LINES]):
        if not isinstance(row, dict):
            continue
        row = dict(row)
        slot = slots[index] if index < len(slots) and isinstance(slots[index], dict) else None
        if slot and slot.get('code') == row.get('code') and slot.get('quantity') == row.get('quantity'):
            row['line_id'] = slot.get('line_id')
        rows.append(row)
    lines, total = _priced_lines(catalog, rows, stored_price=True)
    return {'lines': lines, 'total_rub': total} if lines else None


def _draft(catalog, state):
    data = _structural(state)
    rows = [{'line_id': x.get('line_id'), 'code': x.get('code'), 'quantity': x.get('quantity'),
             'modifiers': x.get('modifiers', [])} for x in data.get('draft', []) if isinstance(x, dict)]
    lines, total = _priced_lines(catalog, rows)
    return {'lines': lines, 'total_rub': total} if lines else None


def _pending(catalog, state, store, customer, now):
    data = _structural(state)
    action = data.get('pending_action')
    if not isinstance(action, dict) or action.get('kind') not in PENDING_TEXT:
        return None
    try:
        created = datetime.fromisoformat(str(action['created_at']).replace('Z', '+00:00'))
        if created.utcoffset() is None or type(action.get('ttl')) is not int:
            return None
        if now >= created + timedelta(seconds=action['ttl']):
            return None
    except (KeyError, ValueError, TypeError):
        return None
    kind, payload = action['kind'], action.get('payload') if isinstance(action.get('payload'), dict) else {}
    result = {'kind': kind, 'total_rub': None, 'lines': []}
    if kind == 'checkout_quote':
        cart = _cart(catalog, state)
        if cart:
            result.update(lines=cart['lines'], total_rub=cart['total_rub'])
    elif kind == 'offer_add':
        items = payload.get('items', []) if isinstance(payload.get('items'), list) else []
        offer = state.get('offer')
        if state.get('last_action') == 'offer_add' and isinstance(offer, dict):
            # a new offer is saved first and bound to a pending action after the reply is checked; until then
            # the payload is the old list.
            fresh = offer.get('items') if isinstance(offer.get('items'), list) else [offer]
            if fresh and _cups(fresh) not in (None, _cups(items)):
                items = fresh
        lines, total = _priced_lines(catalog, items)
        result.update(lines=lines, total_rub=total if lines else None)
    elif kind == 'recipe_offer':
        item = payload.get('item') if isinstance(payload.get('item'), dict) else {}
        lines, total = _priced_lines(catalog, [item], stored_price=True)
        result.update(lines=lines, total_rub=total if lines else None)
    elif kind == 'cancel_quote':
        order_id = state.get('cancel_order_id')
        order = _own_order_by_id(store, customer, order_id)
        if order:
            result.update(order_id=order['id'], total_rub=order['total_rub'])
    return result


def _own_order_by_id(store, customer, order_id):
    if store is None or customer is None or type(order_id) is not int:
        return None
    try:
        order = store.get_order(customer, order_id)
    except (ValueError, TypeError, AttributeError):
        return None
    if not isinstance(order, dict) or order.get('customer_id') not in (None, customer):
        return None
    if type(order.get('id')) is not int or type(order.get('total_rub')) is not int:
        return None
    return order


def _own_order(state, store, customer):
    if store is None or customer is None:
        return None
    order = _own_order_by_id(store, customer, state.get('last_order_id') if isinstance(state, dict) else None)
    if order is None:
        try:
            rows = store.list_orders(customer, limit=1)
        except (ValueError, TypeError, AttributeError):
            rows = []
        order = rows[0] if rows and isinstance(rows[0], dict) else None
        if order is not None and (order.get('customer_id') not in (None, customer)
                                  or type(order.get('id')) is not int or type(order.get('total_rub')) is not int):
            order = None
    if order is None or order.get('status') not in ORDER_STATUS:
        return None
    return {'id': order['id'], 'status': order['status'], 'total_rub': order['total_rub'],
            'lines': _order_lines(order)}


def _order_lines(order):
    """Stored receipt composition of the guest's own order: code, name, quantity."""
    lines = []
    source = order.get('lines')
    for value in source[:MAX_LINES] if isinstance(source, list) else []:
        if (not isinstance(value, dict) or not isinstance(value.get('code'), str)
                or not re.fullmatch(r'D[0-9]{2}', value['code'])
                or type(value.get('quantity')) is not int or not 1 <= value['quantity'] <= 40):
            continue
        name = _safe_display(value.get('name')) if isinstance(value.get('name'), str) else ''
        lines.append({'code': value['code'], 'name': name or value['code'], 'quantity': value['quantity']})
    return lines


def _own_booking(state, store, customer):
    if store is None or customer is None:
        return None
    booking = None
    booking_id = state.get('last_booking_id') if isinstance(state, dict) else None
    try:
        if type(booking_id) is int:
            booking = store.get_booking(customer, booking_id)
        if booking is None:
            rows = store.list_bookings(customer, limit=1)
            booking = rows[0] if rows else None
    except (ValueError, TypeError, AttributeError):
        booking = None
    if (not isinstance(booking, dict) or booking.get('customer_id') not in (None, customer)
            or type(booking.get('id')) is not int or booking.get('status') not in BOOKING_STATUS):
        return None
    return {'id': booking['id'], 'status': booking['status']}


def _money(facts):
    values = set()
    guests = facts.get('guests')
    mentioned_codes = {x.get('code') for x in facts.get('mentioned', [])}
    # guests × price only for ONE named drink and no explicit counts ("нас пятеро, латте сколько").
    # "нас двое, латте и какао" is one of each, not two of each.
    if len(mentioned_codes) != 1 or facts.get('quantities'):
        guests = None
    for item in facts.get('mentioned', []):
        for key in ('price_rub', 'recipe_price_rub'):
            if type(item.get(key)) is int:
                values.add(item[key])
                if type(guests) is int:
                    values.add(item[key] * guests)
    for entry in facts.get('not_found', []):
        values.update(x['price_rub'] for x in entry.get('alternatives', []) if type(x.get('price_rub')) is int)
        option = entry.get('option_alternative')
        if isinstance(option, dict) and type(option.get('price_rub')) is int:
            values.add(option['price_rub'])
        for flavour in entry.get('available_flavours', []):
            values.update(flavour[k] for k in ('price_rub', 'with_price_rub') if type(flavour.get(k)) is int)
    for entry in facts.get('ambiguous', []):
        values.update(x for x in entry.get('prices_rub', []) if type(x) is int)
    sums = [x['sum_rub'] for x in facts.get('quantities', []) if type(x.get('sum_rub')) is int]
    values.update(sums)
    if sums:
        # One group total for the turn: "2 латте и какао" = 2×310 + 290 = 910.
        values.add(sum(sums))
        counted = {x.get('code') for x in facts.get('quantities', [])}
        singles = [x.get('recipe_price_rub', x.get('price_rub')) for x in facts.get('mentioned', [])
                   if x.get('code') not in counted]
        if singles and all(type(x) is int for x in singles):
            values.add(sum(sums) + sum(singles))
    elif len(mentioned_codes) > 1:
        # "латте и какао — вместе 600 ₽": one of each named drink.
        singles = [x.get('recipe_price_rub', x.get('price_rub')) for x in facts.get('mentioned', [])]
        if all(type(x) is int for x in singles):
            values.add(sum(singles))
    for key in ('cart', 'draft', 'pending'):
        block = facts.get(key)
        if isinstance(block, dict):
            if type(block.get('total_rub')) is int:
                values.add(block['total_rub'])
            values.update(x['sum_rub'] for x in block.get('lines', [])
                          if type(x.get('sum_rub')) is int and not x.get('stale'))
    order = facts.get('own_order')
    if isinstance(order, dict) and type(order.get('total_rub')) is int:
        values.add(order['total_rub'])
    return sorted(x for x in values if type(x) is int and x >= 0)


def _ambiguous(catalog, q, codes):
    lines = [catalog.price_line(c) for c in codes]
    return {'q': q, 'candidates': list(codes), 'names': [x['name'] for x in lines],
            'prices_rub': [x['unit_price_rub'] for x in lines]}


def _menu(catalog):
    """Every catalogue position for the verifier; never rendered into the prompt."""
    result = []
    for code in catalog.items:
        line = catalog.price_line(code)
        aliases = sorted({_plain(x) for x in list(catalog.items[code].get('aliases', []))
                          + LATIN_ALIASES.get(code, []) if _plain(x)})
        result.append({'code': code, 'name': line['name'], 'volume': f"{line['volume_ml']} мл",
                       'price_rub': line['unit_price_rub'], 'aliases': aliases})
    return result


def _modifier_prices(catalog):
    """Add-on/milk-replacement prices from the same table price_line uses; not rendered."""
    table = getattr(catalog, 'modifiers', {}) or {}
    return [{'code': code, 'name': value['name'], 'price_rub': value['price_rub']}
            for code, value in table.items()
            if isinstance(value, dict) and isinstance(value.get('name'), str)
            and type(value.get('price_rub')) is int and value['price_rub'] >= 0]


def _carry(previous, catalog):
    """Last model turn's items for a bare follow-up ("есть?"), marked carried."""
    if not isinstance(previous, dict):
        return [], []
    mentioned, not_found = [], []
    codes = previous.get('mentioned', [])
    for code in (codes if isinstance(codes, list) else [])[:5]:
        if isinstance(code, str) and code in catalog.items and code not in {x['code'] for x in mentioned}:
            line = catalog.price_line(code)
            mentioned.append({'q': _safe_display(line['name']).casefold(), 'code': code, 'name': line['name'],
                              'volume': f"{line['volume_ml']} мл", 'price_rub': line['unit_price_rub'],
                              'carried': True})
    queries = previous.get('not_found', [])
    for q in (queries if isinstance(queries, list) else [])[:5]:
        q = _safe_display(q).casefold() if isinstance(q, str) else ''
        if not q:
            continue
        # Re-derive from the catalogue: a stored word is data, never a trusted entry.
        for entry in build_facts(q, catalog, {}, None, None, now=_EPOCH)['not_found']:
            if entry['display'].casefold() not in {x['display'].casefold() for x in not_found}:
                not_found.append(dict(entry, carried=True))
    return mentioned, not_found


_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
MAX_SHOWN_PHOTOS = 20
BOT_SAID_CHARS = 160
# Bare consent, refusal, thanks and numbers answer the current question; their recurrence is not a repeated
# message.
REPEAT_IGNORED = frozenset(('да нет не неа ага угу ок окей ok хорошо ладно давай давайте конечно верно '
                            'отлично понятно ясно спасибо благодарю yes no ну так').split())


def _visit_mode(state):
    """'takeaway' | 'unknown' through paradnaya_state.visit_mode when present."""
    try:
        from .paradnaya_state import visit_mode
    except ImportError:
        visit_mode = None
    if callable(visit_mode):
        try:
            value = visit_mode(state)
        except Exception:
            value = 'unknown'
    else:
        slot = state.get('visit_mode')
        value = slot.get('value', 'unknown') if isinstance(slot, dict) else 'unknown'
    return 'takeaway' if value == 'takeaway' else 'unknown'


def _party_size(state):
    slot = state.get('party_size')
    value = slot.get('value') if isinstance(slot, dict) else None
    return value if type(value) is int and 1 <= value <= MAX_PEOPLE else None


def _shown_photo_codes(catalog, state):
    values = state.get('shown_photo_codes')
    result = []
    for code in values if isinstance(values, list) else []:
        if isinstance(code, str) and code in catalog.items and code not in result:
            result.append(code)
    return result[:MAX_SHOWN_PHOTOS]


def _facts_categories(catalog):
    return [{'id': key, 'title': value['title'], 'codes': value['codes'][:MAX_CATEGORY_CODES]}
            for key, value in browse_categories(catalog).items()]


def _bot_said(value):
    text = re.sub(r'[\[\]{}<>«»"`\\]', ' ', value if isinstance(value, str) else '')
    # Prices are named only from priced FACTS lines, never from an old reply.
    text = re.sub(r'\s*[—–-]?\s*\d[\d  ]*\s*(?:₽|руб\w*|р\.)', '', text)
    text = ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in text).split())
    return text if len(text) <= BOT_SAID_CHARS else text[:BOT_SAID_CHARS - 1].rstrip() + '…'


def _repeat_of_turn(text, state):
    """{'turn','bot_said','count'} when the guest already wrote the same text.

    The source is the transcript the model sees (state['history'] from
    conversation_boundary, exactly as understanding.select_history reads it);
    nothing is stored. turn is the 1-based number of the guest's latest equal
    message in this conversation, count how many earlier equal messages there
    are (1 = first repeat), bot_said the reply delivered right after it."""
    key = normalized(text) if isinstance(text, str) else ''
    if not key or text.lstrip().startswith('/') or key.isdigit() or set(key.split()) <= REPEAT_IGNORED:
        return None
    history = state.get('history')
    history = history if isinstance(history, list) else []
    boundary = state.get('conversation_boundary', 0)
    if type(boundary) is not int or boundary < 0:
        boundary = 0
    entries = [x for x in history[boundary:] if isinstance(x, dict) and x.get('role') in {'user', 'assistant'}
               and isinstance(x.get('content'), str)]
    if entries and entries[-1]['role'] == 'user' and entries[-1]['content'] == text:
        entries = entries[:-1]  # the current message itself (select_history rule)
    guest_number, match, count = 0, None, 0
    for index, entry in enumerate(entries):
        if entry['role'] != 'user':
            continue
        guest_number += 1
        if normalized(entry['content']) == key:
            count += 1
            match = (guest_number, index)
    if match is None:
        return None
    said = ''
    for entry in entries[match[1] + 1:]:
        if entry['role'] == 'user':
            break
        said = entry['content']
        break
    return {'turn': match[0], 'bot_said': _bot_said(said), 'count': count}


# the guest's wish to a drink («не горячее», «тёплое», «для ребёнка») is an open item of the conversation
# until a cart/draft/offer line of that drink really carries it (warm), the guest takes it back or the drink
# is registered. It is read from the guest's own messages of the current conversation (state['history'] from
# conversation_boundary + this message); nothing is stored, nothing is applied by this block.
MAX_WISHES = 3
WISH_MESSAGES = 12
_WARM_WISH = re.compile(r'(?<!\w)(?:тепл(?:ый|ым|ое|ая|ую|ой|ого|ом|ые|ыми|ых|ее|еньк\w*|оват\w*)|потеплее|'
                        r'негоряч\w*|не\s+(?:очень\s+|слишком\s+|сильно\s+|такой\s+|такое\s+|такая\s+|так\s+)?'
                        r'горяч\w*|не\s+обжига\w*)(?!\w)')
_HOT_WISH = re.compile(r'(?<!\w)(?:погорячее|горяч\w*|кипят\w*)(?!\w)')
_HOT_NOT_WISH = re.compile(r'\s+(?:шоколад|напит|блюд)\w*')
_CHILD_WISH = re.compile(r'(?<!\w)(?:ребен\w*|ребенк\w*|дет(?:ей|ям|и|ск\w*)|малыш\w*|дочк\w*|дочер\w*|дочь|'
                         r'сын(?:у|а|ом|ишк\w*|ок)?)(?!\w)')
_WISH_NEG_BEFORE = re.compile(r'(?:^|\s)(?:не|без|не\s+надо|не\s+нужно|не\s+стоит)\s+(?:\w+\s+)?$')
_DRINK_DROP_BEFORE = re.compile(r'(?:^|\s)(?:без|не\s+надо|не\s+нужно|уберите|убери|убрать|удалите|удали|'
                                r'отмените|не\s+будем|не\s+буду|вместо|кроме)\s+(?:\w+\s+)?$')
_DRINK_DROP_AFTER = re.compile(r'^\s+(?:\w+\s+)?(?:не\s+надо|не\s+нужно|не\s+будем|не\s+буду|не\s+хочу|'
                               r'не\s+хотим|уберите|убираем|отменяем)(?!\w)')
_WARM_COMPLAINT = re.compile(r'(?<!\w)(?:остыл\w*|остыва\w*|холодн\w*|еле\s+тепл\w*|чуть\s+тепл\w*|'
                             r'(?:уже|совсем)\s+не\s+горяч\w*)(?!\w)')
_DECLINE_ALL = re.compile(r'(?<!\w)(?:ничего\s+не\s+(?:надо|нужно|будем|буду)|передумал\w*|отбой)(?!\w)')


def _nearest_code(codes, start, end):
    """The drink span closest to [start, end); a preceding one wins a tie."""
    best = None
    for a, b, code in codes:
        gap = start - b if b <= start else a - end if a >= end else 0
        key = (gap, 0 if b <= start else 1)
        if best is None or key < best[0]:
            best = (key, code)
    return best[1] if best else None


def _wish_lines(facts, state):
    """(where, line) of every live line: cart, offer/pending, draft."""
    out = []
    for key, where in (('cart', 'cart'), ('pending', 'offer'), ('draft', 'draft')):
        block = facts.get(key)
        for line in (block.get('lines') if isinstance(block, dict) else None) or []:
            if isinstance(line, dict) and isinstance(line.get('code'), str):
                out.append((where, line.get('code'), list(line.get('recipe') or []), line.get('line_id')))
    offer = state.get('offer') if isinstance(state, dict) else None
    rows = offer.get('items', [offer]) if isinstance(offer, dict) else []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get('code'), str):
            mods = row.get('modifiers', row.get('recipe', []))
            out.append(('offer', row['code'], list(mods) if isinstance(mods, list) else [], None))
    return out


def _guest_messages(text, state):
    history = state.get('history') if isinstance(state, dict) else None
    history = history if isinstance(history, list) else []
    boundary = state.get('conversation_boundary', 0) if isinstance(state, dict) else 0
    if type(boundary) is not int or boundary < 0:
        boundary = 0
    entries = [(x['role'], x['content']) for x in history[boundary:] if isinstance(x, dict)
               and x.get('role') in {'user', 'assistant'} and isinstance(x.get('content'), str)]
    if entries and entries[-1] == ('user', text):
        entries = entries[:-1]  # the current message itself (select_history rule)
    if isinstance(text, str) and text.strip():
        entries.append(('user', text))
    users = [i for i, (role, _) in enumerate(entries) if role == 'user']
    return entries[users[-WISH_MESSAGES]:] if len(users) > WISH_MESSAGES else entries


def _wishes(text, catalog, state, facts):
    """Open guest wishes [{code,name,warm,child,allowed,where,line_id}] (at most 3)."""
    state = state if isinstance(state, dict) else {}
    lines = _wish_lines(facts, state)
    wishes = {}  # code (None = drink not named) -> {'warm': bool, 'child': bool}
    order = facts.get('own_order') if isinstance(facts.get('own_order'), dict) else None
    order_codes = {x['code'] for x in order.get('lines') or []} if order else set()
    for role, content in _guest_messages(text, state):
        if role == 'assistant':
            # A registered order of this conversation closes the wishes to its drinks.
            if order and re.search(r'№\s*%d(?!\d)' % order['id'], content):
                for code in [c for c in wishes if c is None or c in order_codes]:
                    wishes.pop(code)
            continue
        low = normalized(content)
        if not low or content.lstrip().startswith('/'):
            continue
        if _DECLINE_ALL.search(low):
            wishes.clear()
            continue
        codes = [(a, b, code) for a, b, kind, code in _scan(low, catalog) if kind == 'code']
        absent = [(a, b) for a, b, kind, _ in _scan(low, catalog) if kind != 'code']
        for a, b, code in codes:
            if code in wishes and (_DRINK_DROP_BEFORE.search(low[:a]) or _DRINK_DROP_AFTER.search(low[b:])):
                wishes.pop(code)

        def target(match):
            code = _nearest_code(codes, match.start(), match.end())
            if code is None:
                live = {c for _, c, _, _ in lines}
                child = [c for c, w in wishes.items() if c is not None and w['child']]
                code = (child[-1] if len(child) == 1 else next(iter(live)) if len(live) == 1 else None)
            return code

        for match in _HOT_WISH.finditer(low):
            if (_HOT_NOT_WISH.match(low[match.end():]) or re.search(r'(?:^|\s)не\s+(?:\w+\s+)?$', low[:match.start()])
                    or any(a <= match.start() < b for a, b in absent)):
                continue
            code = target(match)
            for key in ([code] if code in wishes else list(wishes) if code is None else []):
                wishes[key]['warm'] = False
                if not wishes[key]['child']:
                    wishes.pop(key)
        for match in _WARM_WISH.finditer(low):
            if any(a <= match.start() < b for a, b in absent) or _WARM_COMPLAINT.search(low):
                continue
            code = target(match)
            if not match[0].startswith('не') and _WISH_NEG_BEFORE.search(low[:match.start()]):
                if code in wishes:  # «не тёплое, обычное»
                    wishes[code]['warm'] = False
                    if not wishes[code]['child']:
                        wishes.pop(code)
                continue
            wishes.setdefault(code, {'warm': False, 'child': False})['warm'] = True
        children = {_nearest_code(codes, m.start(), m.end()) for m in _CHILD_WISH.finditer(low)} - {None}
        if children:
            # The child's drink changed («тогда ребёнку латте»): an older bare child wish goes.
            for code in [c for c, w in wishes.items() if c not in children and w['child'] and not w['warm']]:
                wishes.pop(code)
        for code in children:
            wishes.setdefault(code, {'warm': False, 'child': False})['child'] = True
    result = []
    for code, wish in wishes.items():
        here = [x for x in lines if code is None or x[1] == code]
        if wish['warm'] and any('warm' in mods for _, _, mods, _ in here):
            continue  # applied
        if not wish['warm'] and (not wish['child'] or here):
            continue  # the child's drink is already in the cart/offer/draft
        item = catalog.items.get(code) if code is not None else None
        if code is not None and not isinstance(item, dict):
            continue
        where = next((w for w in ('cart', 'offer', 'draft') if any(x[0] == w for x in here)), 'none')
        result.append({'code': code, 'name': item['name'] if item else None, 'warm': wish['warm'],
                       'child': wish['child'],
                       'allowed': item is None or 'warm' in (item.get('allowed_modifiers') or []),
                       'where': where if code is not None else 'none',
                       'line_id': next((x[3] for x in here if x[0] == where and isinstance(x[3], str)), None)})
    return result[-MAX_WISHES:]


WISH_WHERE = {
    'none': 'его нет ни в корзине, ни в предложении — offer_add с recipe ["warm"]',
    'offer': 'в предложении без warm — offer_add всего состава, у него recipe ["warm"]',
    'draft': 'в черновике без warm — offer_add всего состава, у него recipe ["warm"]',
    'cart': 'в корзине{ref} без warm — просит: modify_recipe add ["warm"] (бесплатно); только спрашивает: offer_recipe add ["warm"]',
}


def _wish_text(wish):
    child = ', для ребёнка (возраст для заказа не нужен)' if wish.get('child') else ''
    if wish.get('code') is None:
        return 'Пожелание гостя (не применено): тёплый, не горячий (warm) — напиток не назван, уточните какой'
    name = _safe_display(wish.get('name') or wish['code'])
    if not wish.get('warm'):
        return f"Пожелание гостя: {name}{child}; напитка нет ни в корзине, ни в предложении"
    if not wish.get('allowed'):
        return f"Пожелание гостя: {name} тёплым — warm для этого напитка в меню нет"
    where = WISH_WHERE.get(wish.get('where'), WISH_WHERE['none'])
    ref = f" ({wish['line_id']})" if isinstance(wish.get('line_id'), str) else ''
    return f"Пожелание гостя (не применено): {name} — тёплый, не горячий (warm){child}; " + where.format(ref=ref)




def build_facts(text, catalog, state, store, chat_id, *, customer=None, now=None, previous=None):
    """Deterministic FACTS dict for one guest message (contract section 3.2).

    chat_id is the guest's own customer key (``telegram:<bot>:<chat>``) or an
    integer chat id together with that key in ``customer``. Store access is
    read-only and always scoped to that one key.
    """
    now = now or datetime.now(timezone.utc)
    state = state if isinstance(state, dict) else {}
    own = _customer(chat_id, customer)
    text = text if isinstance(text, str) else ''
    # "латте ×5", "латте x 5", "латте *5": a multiplication sign is a count.
    low = normalized(re.sub(r'(?<![^\W\d_])[×xх*]\s*(\d{1,2})(?!\d)', r' х\1', text))
    spans = _scan(low, catalog)
    covered = [(a, b) for a, b, _, _ in spans]
    has_drinks = any(kind == 'code' for _, _, kind, _ in spans)
    confident, fuzzy_ambiguous, near = _fuzzy(low, covered, catalog, has_drinks)
    events = [(a, b, kind, payload, low[a:b]) for a, b, kind, payload in spans]
    events += [(a, b, 'code', code, token) for a, b, code, token in confident]
    events += [(a, b, 'near', dist, token) for a, b, token, dist in near]
    events.sort(key=lambda x: (x[0], x[1]))
    mentioned, not_found, ambiguous, quantities = [], [], [], []
    seen_codes, seen_unknown = set(), set()
    guests = _guests(low)
    for index, (start, end, kind, payload, raw) in enumerate(events):
        q = _safe_display(raw).casefold()
        if kind == 'code' and payload not in seen_codes:
            seen_codes.add(payload)
            line = catalog.price_line(payload)
            entry = {'q': q, 'code': payload, 'name': line['name'], 'volume': f"{line['volume_ml']} мл",
                     'price_rub': line['unit_price_rub']}
            following = events[index + 1][0] if index + 1 < len(events) else len(low)
            segment = low[start:following]
            previous = low[:start].split()[-1:]
            # "кокосовый раф" = raf + coconut syrup; only the adjacent adjective.
            if previous and re.fullmatch(r'(?:ванил|карамел|кокос|орех|шоколад|солен)\w*(?:ый|ой|ий|ая|ое|ую|ым)', previous[0]):
                segment = previous[0] + ' ' + segment
            recipe = _recipe(catalog, payload, segment)
            if recipe:
                entry['recipe'], entry['recipe_price_rub'] = recipe
                entry['recipe_names'] = _mod_names(catalog, entry['recipe'])
                if EXTRA_PORTION.search(segment):
                    entry['recipe_extra'] = True        # read by reply_check
            mentioned.append(entry)
            count = _quantity(low, start, end, following)
            if count is not None and 1 <= count <= 40:
                unit = entry.get('recipe_price_rub', entry['price_rub'])
                quantities.append({'code': payload, 'quantity': count, 'sum_rub': unit * count})
        elif kind in ('unknown', 'iced', 'near', 'flavour', 'option'):
            extra = None
            extra_flavours = None
            if kind == 'option':
                display, category, alternatives = MILK[payload][0], 'option', []
                oat = getattr(catalog, 'modifiers', {}).get('oat_milk')
                if isinstance(oat, dict) and type(oat.get('price_rub')) is int:
                    extra = {'name': str(oat.get('name', '')).lower(), 'price_rub': oat['price_rub']}
            elif kind == 'flavour':
                code, adjective = payload
                short = SHORT_NAME.get(code, catalog.items[code]['name'].lower())
                if code == 'D10':  # neuter: "лавандовое какао"
                    adjective = re.sub(r'(?:ый|ой)$', 'ое', re.sub(r'ий$', 'ее', adjective))
                display, category = _safe_display(adjective + ' ' + short), 'drink'
                order = ['coffee', 'milk', 'chocolate', 'tea', 'fruit', 'cold', 'sweet']
                features = tuple(sorted(_features(catalog.items[code]) - {'caffeine_free'}, key=order.index))
                base = catalog.price_line(code)
                alternatives = [{'code': code, 'name': base['name'], 'price_rub': base['unit_price_rub']}]
                alternatives += _alternatives(catalog, features, exclude=(code,), limit=2)
                flavours = []
                table = getattr(catalog, 'modifiers', {}) or {}
                for mod in catalog.items[code].get('allowed_modifiers', []):
                    if mod.startswith('syrup:') and isinstance(table.get(mod), dict):
                        try:
                            priced = catalog.price_line(code, 1, [mod])
                        except (ValueError, TypeError, KeyError):
                            continue
                        flavours.append({'code': mod, 'name': table[mod]['name'],
                                         'price_rub': table[mod]['price_rub'],
                                         'with_price_rub': priced['unit_price_rub']})
                extra_flavours = flavours
            elif kind == 'unknown':
                display, _pattern, category, features = NOT_IN_MENU[payload]
                alternatives = _alternatives(catalog, features) if category == 'drink' else []
            elif kind == 'iced':
                display = _safe_display('Айс-' + ICED_BASE[payload])
                category = 'drink'
                features = ('cold',) + tuple(sorted(_features(catalog.items[payload]) - {'sweet', 'caffeine_free'},
                                                    key=['coffee', 'tea', 'chocolate', 'milk', 'fruit'].index))
                alternatives = _alternatives(catalog, features, exclude=(payload,), limit=2)
                base = catalog.price_line(payload)
                alternatives.append({'code': payload, 'name': base['name'], 'price_rub': base['unit_price_rub']})
            else:
                display, category = _safe_display(raw), 'drink'
                alternatives = _alternatives(catalog, (), seed=raw)
            key = display.casefold()
            if not display or key in seen_unknown:
                continue
            seen_unknown.add(key)
            entry = {'q': q, 'display': display, 'alternatives': alternatives}
            if category != 'drink':
                entry['category'] = category
            if extra:
                entry['option_alternative'] = extra
            if extra_flavours:
                entry['available_flavours'] = extra_flavours
            not_found.append(entry)
        elif kind == 'tea':
            codes = [c for c in TEA_CODES if c in catalog.items]
            if codes and q not in {x['q'] for x in ambiguous}:
                ambiguous.append(_ambiguous(catalog, q, codes))
    for token, codes in fuzzy_ambiguous:
        q = _safe_display(token).casefold()
        if q and q not in {x['q'] for x in ambiguous}:
            ambiguous.append(_ambiguous(catalog, q, codes))
    if not (mentioned or not_found or ambiguous) and COFFEE_WORD.search(low) and COFFEE_PRICE.search(low):
        codes = [c for c in COFFEE_CODES if c in catalog.items]
        if codes:
            ambiguous.append(_ambiguous(catalog, 'кофе', codes))
    # Only a short item question ("есть?", "а он есть?", "сколько стоит?", "а состав?")
    # continues the last model turn. Consent, refusal, thanks and small talk never do:
    # "Да" / "Нет, ничего не надо" must not repeat a stale "Фраппучино у нас нет".
    if previous is not None and not (mentioned or not_found or ambiguous) and _follow_up(text, low):
        mentioned, not_found = _carry(previous, catalog)
    truncated = len(mentioned) > MAX_MENTIONED or len(not_found) > MAX_NOT_FOUND
    facts = {'v': VERSION, 'mentioned': mentioned[:MAX_MENTIONED], 'not_found': not_found[:MAX_NOT_FOUND],
             'ambiguous': ambiguous[:5], 'guests': guests, 'quantities': quantities[:MAX_MENTIONED],
             'cart': _cart(catalog, state), 'draft': _draft(catalog, state),
             'pending': _pending(catalog, state, store, own, now),
             'own_order': _own_order(state, store, own), 'own_booking': _own_booking(state, store, own),
             'composition': {code: [str(x) for x in catalog.items[code].get('ingredients') or []] for code in catalog.items},
             'business': _business(catalog),
             'menu': _menu(catalog), 'modifiers': _modifier_prices(catalog),
             'categories': _facts_categories(catalog), 'shown_photo_codes': _shown_photo_codes(catalog, state),
             'visit_mode': _visit_mode(state), 'party_size': _party_size(state),
             'repeat_of_turn': _repeat_of_turn(text, state),
             'allowed_money': [], 'truncated': truncated}
    supersede_draft(facts, state)
    facts['ask'] = ask_topics(text, facts)
    facts['about'] = about_topics(text)
    facts['truth'] = _truth(text, catalog, store, own, now, facts, low)
    try:
        facts['wishes'] = _wishes(text, catalog, state, facts)
    except (re.error, TypeError, ValueError, KeyError, AttributeError):
        facts['wishes'] = []
    facts['menu_ask'] = _menu_ask(text, facts)
    facts['options'] = {code: list(row.get('allowed_modifiers') or []) for code, row in catalog.items.items()}
    facts['allowed_money'] = _money(facts)
    facts['truncated'] = truncated or _render(facts)[1]
    return facts


# The guest's own state, read from the store on EVERY turn (also when the model asked for no status), plus
# what the guest's message asks for in closed codes: check_reply compares assertions and denials with it. No
# guest text is kept.
_CANCEL_WINDOW = timedelta(minutes=5)      # store policy «within_5_minutes»
_ACTIVE_ORDER = ('pending', 'accepted', 'preparing', 'ready')


def _aware(value):
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


def _local_clock(moment):
    try:
        from .paradnaya_time import ZONE as zone
    except Exception:
        zone = timezone(timedelta(hours=3))
    return moment.astimezone(zone)


def _own_rows(store, own, method, statuses):
    try:
        rows = getattr(store, method)(own, limit=10)
    except (ValueError, TypeError, AttributeError):
        return []
    return [x for x in rows or [] if isinstance(x, dict) and type(x.get('id')) is int and x.get('status') in statuses
            and x.get('customer_id') in (None, own)]


def _cancel_state(row, now):
    created = _aware(row.get('created_at'))
    if created is None:
        return {'can': row.get('status') in ('pending', 'accepted'), 'until': None}
    until = created + _CANCEL_WINDOW
    return {'can': row.get('status') in ('pending', 'accepted') and created <= now <= until,
            'until': _local_clock(until).strftime('%H:%M')}


_HUNDRED_OF = {'ста': 100, 'двухсот': 200, 'трехсот': 300, 'четырехсот': 400, 'пятисот': 500, 'шестисот': 600, 'семисот': 700, 'восьмисот': 800, 'девятисот': 900}
_AMOUNT_WORD = re.compile(r'(?<![^\W\d_])(?:(полторы|полтора|полутора|две|двух|три|трех|четыре|четырех|пять|пяти|шесть|шести|семь|восемь|девять|десять)\s+)?'
                          r'(?:(?<=\s)тысяч(?=\W|$)|тысяч[аиую]|тыщ[аиу]?|косар[ья]?|штук[аиу]?(?=\s+(?:руб|денег|есть|с\s+собой)))(?![^\W\d_])')
_HUNDREDS = {'сто': 100, 'сотня': 100, 'сотню': 100, 'двести': 200, 'триста': 300, 'четыреста': 400, 'пятьсот': 500, 'пятихатка': 500,
             'пятихатку': 500, 'пятисотка': 500, 'пятисотку': 500, 'шестьсот': 600, 'семьсот': 700, 'восемьсот': 800, 'девятьсот': 900}
_AMOUNT_ASK = re.compile(r'(?<![^\W\d_])(?:хват\w*|верн(?:ут|ете|ешь)|а\s+если(?=\s+\d{3,5}\W*$)|улож\w*|останет\w*|сдач\w*|есть|с\s+собой|бюджет\w*|на\s+сумму|в\s+пределах|дам|отдам|заплачу|'
                         r'максимум|не\s+больше|рассчитыва\w*|достаточн\w*|скинул\w*|только(?=\s+\d{3,5}(?!\d)))(?![^\W\d_])')


def _budget(low):
    """Roubles the guest has in hand («У меня тысяча, хватит?»), or None."""
    if not _AMOUNT_ASK.search(low):
        return None
    digits = re.search(r'(?<![\d:.])(\d{3,5})(?!\s*мл)(?![\d:.]\d)', low.replace(' 000', '000'))
    if digits:
        return int(digits[1])
    word = _AMOUNT_WORD.search(low)
    if word:
        count = {None: 1, 'полторы': 1.5, 'полтора': 1.5, 'полутора': 1.5}.get(word[1]) or CARDINAL.get(word[1]) or 1
        return int(1000 * count)
    total = [value for name, value in {**_HUNDREDS, **_HUNDRED_OF}.items() if re.search(r'(?<![^\W\d_])' + name + r'(?![^\W\d_])', low)]
    return total[0] if len(total) == 1 else None


_Q = tuple((family, re.compile(r'(?<![^\W\d_])(?:' + body + r')(?![^\W\d_])')) for family, body in (
    ('ready', r'готов(?!ят|ит)\w*|сделал[аи]?|приготовил[аи]?|сварил[аи]?|пора|(?:мне\s+|нам\s+|уже\s+|можно\s+)*(?:идти|выходить|подходить|забирать|забрать|подойти)|долго|сколько\s+(?:еще\s+)?(?:ждать|осталось)|'
              r'когда\s+(?:\w+\s+)?(?:будет|забирать|приходить)|скоро'),
    ('issued', r'выдал[аи]?|выдан[аоы]?|забрал[аи]?'),
    ('acc', r'приня(?:ли|т|та|то|л)|подтвержд[её]?н\w*|подтвердил[аи]?|одобр\w*|согласова\w*|услышал[аи]'),
    ('canc', r'отмен(?:ен\w*|ил\w*|ился|илось)|аннулир\w*'),
    ('active', r'в\s+силе|актив\w*|действу\w*|за\s+(?:мной|нами)'),
    ('reg', r'(?:все\s+)?(?:оформил\w*|оформлен\w*|зарегистрир\w*|отправил\w*|отправлен\w*|заказан\w*|заказал\w*|получил[аи]|дошел|дошла)'),
    ('prep', r'(?:при)?готов(?:ят|ит)\w*|дела(?:ют|ете)|варят|варите|начали|в\s+работе|делается'),
    ('paid', r'(?:уже\s+)?(?:рассчитал\w*|расплатил\w*|оплатил\w*|заплатил\w*|оплачен\w*|перевел\w*|списал\w*)'),
))
_CHANGE = re.compile(
    r'(?<![^\W\d_])(?:добав(?:ь|ьте|им|ить|ляйте|лю)|можно\s+(?:[^\W\d_]+\s+){0,2}(?:сделать|приготовить)\s+(?:с|без|на|по)(?=\s)|(?:по)?лож(?:и|ите)|закин\w*|кинь\w*|докин\w*|убер(?:и|ите|ем)|убрать|удал(?:и|ите|ить)|вычерк\w*|'
    r'замен(?:и|ите|ить)|поменя(?:й|йте|ть)|исправ(?:ь|ьте|ить)|измени(?:те|ть)?|перенес(?:и|ите|ти)|перенести|сдвин\w*|отлож(?:и|ите|ить)|'
    r'сделайте|сделай|приготовьте|вместо|не\s+(?:надо|нужен|нужно|нужны)|ещ[её]\s+(?:один|одну|одно|два|две|три|и\s+)|и\s+[^?]{0,40}туда\s+же|'
    r'(?:прид[ую]|подойд[ую]|приед[ую]|забер[ую]|буду|зайд[ую])\s+(?:\w+\s+){0,2}(?:попозже|позже|позднее|раньше|пораньше)|на\s+(?:вечер|утро|завтра)|'
    r'погорячее|похолоднее|покрепче|послабее|хочу\s+вместо)(?![^\W\d_])')
_GO = re.compile(r'(?<![^\W\d_])(?:делайте|готовьте|начинайте|запускайте|варите|оформляйте|отправляйте|выхожу|вышел|вышла|выезжаю|еду|бегу|иду|лечу|'
                 r'(?:скоро|сейчас|уже)\s+буду|буду\s+через|заберу|подойду|подойдем|приду|зайду|приеду|через\s+[^?]{1,20}(?:буду|заберу|подойду|приду))(?![^\W\d_])')
_HEALTH = re.compile(
    r'(?<![^\W\d_])(?:аллерг\w*|лактоз\w*|глютен\w*|непереносим\w*|не\s+перенос\w*|отек\w*|от[её]чн\w*|анафилак\w*|белок|белка|казеин\w*|диабет\w*|инсулин\w*|'
    r'беремен\w*|кормлю|кормящ\w*|грудн\w*|давлени\w*|гипертон\w*|сердц\w*|аритм\w*|гастрит\w*|язв\w*|операци\w*|врач\w*|желуд\w*|печен[ьи]|почк\w*|'
    r'эпилепс\w*|астм\w*|мне\s+\d{1,2}\s+(?:лет|год\w*)|вредн\w*|безопасн\w*|безопаснее|следы|следов|'
    r'(?:мне|ей|ему|сыну|дочке|жене|мужу|нам|маме|папе)\s+(?:\w+\s+){0,3}нельзя)(?![^\W\d_])')
_CHILD = re.compile(r'(?<![^\W\d_])(?:реб[её]н\w*|малыш\w*|дет(?:ям|ей|и)|дочк\w*|дочер\w*|сын(?:у|а|ок|очк\w*)?|внук\w*|внучк\w*|школьник\w*)(?![^\W\d_])')
_CHILD_ASK = re.compile(r'(?<![^\W\d_])(?:можно|нельзя|подойдет|годится|лет|год(?:а|ик\w*)?|разреша\w*|рано)(?![^\W\d_])')
_PACK = re.compile(r'(?<![^\W\d_])(?:стаканчик\w*|стакан(?:ы|а|ов)?|крышк\w*|трубоч\w*|салфет\w*|упаковк\w*|подставк\w*|держател\w*|размешив\w*|пакет\w*)(?![^\W\d_])')
_DAYTIME = re.compile(r'(?<![^\W\d_])(?:утр\w*|вечер\w*|ноч\w*|днем|до\s+(?:\w+\s+)?обеда|после\s+обеда|будн\w*|выходн\w*|счастлив\w*|час\w*\s+скид\w*)(?![^\W\d_])')
_SELF = re.compile(r'(?<![^\W\d_])(?:(?:вы|ты|сами|сам|сама)\s+(?:\w+\s+){0,2}(?:пробовал\w*|пьете|пьешь|любите|любишь|работаете|устали|живете|спали|'
                   r'девушка|парень|женщина|мужчина|человек|живая|живой|замужем|женаты)|как\s+(?:вас|тебя)\s+зовут|сколько\s+(?:вам|тебе)\s+лет)(?![^\W\d_])')


def _truth(text, catalog, store, own, now, facts, low):
    """Closed codes only: rows of this guest from the store and what the message asks."""
    low = low.replace('ё', 'е')
    result = {'order': None, 'orders': [], 'booking': None, 'bookings': []}
    if store is not None and own is not None:
        rows = _own_rows(store, own, 'list_orders', ORDER_STATUS)
        result['orders'] = [{'id': x['id'], 'status': x['status'], 'total_rub': x.get('total_rub')} for x in rows]
        shown = facts.get('own_order')
        row = next((x for x in rows if shown and x['id'] == shown.get('id')), None)
        if row is not None:
            result['order'] = {'id': row['id'], 'status': row['status'], 'total_rub': row.get('total_rub'), 'cancel': _cancel_state(row, now)}
            wanted = _aware(row.get('requested_pickup_at') or row.get('pickup_at'))
            if wanted is not None:
                result['order']['pickup'] = _local_clock(wanted).strftime('%H:%M')
        rows = _own_rows(store, own, 'list_bookings', BOOKING_STATUS)
        result['bookings'] = [{'id': x['id'], 'status': x['status']} for x in rows]
        shown = facts.get('own_booking')
        row = next((x for x in rows if shown and x['id'] == shown.get('id')), None)
        if row is not None:
            result['booking'] = {'id': row['id'], 'status': row['status'], 'guests': row.get('guests') if type(row.get('guests')) is int else None,
                                 'cancel': _cancel_state(row, now)}
            starts = _aware(row.get('starts_at'))
            if starts is not None:
                result['booking']['starts'] = _local_clock(starts).strftime('%d.%m %H:%M')
    result['q'] = [family for family, rx in _Q if rx.search(low)]
    result['q_not'] = bool(re.search(r'(?<![^\W\d_])(?:не|нет)(?![^\W\d_])', re.sub(r'ещ[её]\s+не\s+поздно', ' ', low)))
    result['question'] = '?' in str(text or '')
    result['late'] = bool(re.search(r'(?<![^\W\d_])не\s+поздно(?![^\W\d_])', low))
    result['refuse'] = bool(re.search(r'(?<![^\W\d_])(?:отмен\w*|отказа\w*|передум\w*|аннулир\w*)(?![^\W\d_])', low))
    result['change'] = bool(_CHANGE.search(low)) and not result['refuse']
    result['go'] = bool(_GO.search(low))
    result['health'] = bool(_HEALTH.search(low) or _CHILD.search(low) and _CHILD_ASK.search(low) and not re.search(r'горяч|тепл|остуд|сироп', low))
    result['pack'] = bool(_PACK.search(low))
    result['daytime'] = bool(_DAYTIME.search(low))
    result['mine'] = '?' in str(text or '') and not result['change'] and bool(re.search(
        r'(?<![^\W\d_])(?:мо(?:й|я|е|и|его|ей|им)|наш\w{0,2}|с\s+(?:моим\s+)?заказом|заказ(?:а|ы|ано)?|столик\w*|заявк\w*|оформлено|записал[аи]|когда\s+(?:ответ|подтверд|примут|начнут)\w*|на\s+сколько\s+(?:человек|персон))(?![^\W\d_])', low))
    result['hours'] = 'hours' in (facts.get('about') or ()) or bool(re.search(
        r'(?<![^\W\d_])(?:до\s+скольк\w*|во\s+сколько\s+(?:вы\s+)?(?:закр|откр)\w*|закрыва\w*|открыва\w*|часы\s+работы|график\w*|режим\s+работы|круглосуточно|работаете)(?![^\W\d_])', low))
    result['takeaway'] = bool(re.search(r'(?<![^\W\d_])(?:с\s+собой|навынос|на\s+вынос|забер\w*|забрать)(?![^\W\d_])', low)) and not re.search(
        r'(?<![^\W\d_])(?:не|без)\s+(?:с\s+собой|на\s*вынос|забер\w*|самовывоз\w*)|(?<![^\W\d_])(?:на\s+месте|в\s+зале)(?![^\W\d_])', low)
    extreme = re.search(r'(?<![^\W\d_])сам\w+\s+(дешев|недорог|бюджетн|дорог)', low)
    result['extreme'] = ('max' if extreme[1] == 'дорог' else 'min') if extreme else None
    result['party'] = bool(re.search(r'(?<![^\W\d_])(?:втроем|вчетвером|впятером|вшестером|нас\s+(?:уже\s+)?будет|придет\s+еще|с\s+другом|с\s+подругой)(?![^\W\d_])', low))
    result['together'] = bool(re.search(r'(?<![^\W\d_])(?:вместе|всего|итого|за\s+оба|за\s+все)(?![^\W\d_])', low))
    result['plain'] = None
    codes = [x.get('code') for x in facts.get('mentioned') or () if isinstance(x, dict)]
    if len(set(codes)) == 1 and re.search(r'(?<![^\W\d_])(?:обычн|прост)(?:ого|ой|ый|ым)(?![^\W\d_])', low):
        name = str((catalog.items.get(codes[0]) or {}).get('name') or '').casefold()
        for code, row in catalog.items.items():
            other = str(row.get('name') or '').casefold()
            if code != codes[0] and other and other in re.split(r'[\s-]+', name):
                line = catalog.price_line(code)
                result['plain'] = {'code': code, 'name': line['name'], 'price_rub': line['unit_price_rub']}
    if result['plain'] is None and len(set(codes)) == 1 and 'чай' in str((catalog.items.get(codes[0]) or {}).get('name') or '').casefold():
        # «Чёрный и зелёный чай по одной цене?»: one noun for two rows of the menu.
        for code, row in catalog.items.items():
            other = str(row.get('name') or '').casefold().replace('ё', 'е')
            if code != codes[0] and 'чай' in other and re.search(r'(?<![^\W\d_])' + re.escape(other.split()[0][:-2]) + r'(?:ый|ого|ому|ым|ом)(?![^\W\d_])', low):
                line = catalog.price_line(code)
                result['plain'] = {'code': code, 'name': line['name'], 'price_rub': line['unit_price_rub']}
    result['self'] = bool(_SELF.search(low))
    result['own_cup'] = bool(re.search(r'(?<![^\W\d_])сво(?:й|ю|ем|его|им|ей)\s+(?:\w+\s+)?(?:стакан\w*|кружк\w*|термокружк\w*|чашк\w*|термос\w*)(?![^\W\d_])', low))
    result['cupcount'] = bool(re.search(r'(?<![^\W\d_])(?:что\s+(?:я|мы)\s+(?:за)?каз\w*|что\s+в\s+(?:моем\s+)?заказе|состав\s+(?:моего\s+)?заказа)(?![^\W\d_])|(?<![^\W\d_])сколько\s+(?:\w+\s+){0,3}(?:чаш\w*|напит\w*|стакан\w*|порци\w*|позици\w*)(?![^\W\d_])', low))
    result['self_kind'] = 'зовут' if 'зовут' in low else ''
    result['dayprice'] = result['daytime'] and bool(re.search(r'(?<![^\W\d_])(?:цен\w*|стои\w*|скидк\w*|дешевле|дороже|акци\w*|счастлив\w*)(?![^\W\d_])', low))
    result['cost'] = bool(re.search(r'(?<![^\W\d_])(?:сколько|цена|цены|почем|стоит|стоят|во\s+сколько)(?![^\W\d_])', low)) and not result['daytime']
    result['want'] = None                     # «Хватит пятисот на раф и чай?»: what the named drinks cost together
    if re.search(r'(?<![^\W\d_])(?:хват\w*|улож\w*)(?![^\W\d_])', low):
        named = {x.get('code'): x.get('price_rub') for x in facts.get('mentioned') or () if isinstance(x, dict) and x.get('carried') is not True and type(x.get('price_rub')) is int}
        if named and not re.search(r'(?<![^\W\d_])(?:или|либо|один|одну|одно|два|две|двух|три|трех|четыре|пять|оба|обе|пару|на\s+двоих|на\s+троих)(?![^\W\d_])', low):
            teas = [catalog.price_line(code)['unit_price_rub'] for code, row in catalog.items.items() if 'чай' in str(row.get('name') or '').casefold()]
            tea = re.search(r'(?<![^\W\d_])ча(?:й|я|ю|ек)(?![^\W\d_])', low) and teas and not any(
                'чай' in str((catalog.items.get(code) or {}).get('name') or '').casefold() for code in named)
            result['want'] = sum(named.values()) + (min(teas) if tea else 0)
    result['left'] = bool(re.search(r'(?<![^\W\d_])(?:сдач\w*|останет\w*|остан\w*)(?![^\W\d_])', low))
    result['both'] = bool(re.search(r'(?<![^\W\d_])(?:заказ\w*|кофе|напит\w*)(?![^\W\d_])', low)) and bool(
        re.search(r'(?<![^\W\d_])(?:столик\w*|стол|заявк\w*|брон\w*)(?![^\W\d_])', low))
    result['budget'] = _budget(low)
    result['cups'] = None
    count = re.search(r'(?<![^\W\d_])(?:за|на|в|во)\s+(все|оба|обе|два|две|три|четыре|пять)(?:\s+(\w+))?', low)
    if count:
        result['cups'] = 'all' if count[1] == 'все' else {'оба': 2, 'обе': 2, 'два': 2, 'две': 2, 'три': 3, 'четыре': 4, 'пять': 5}[count[1]]
    mods = []
    table = getattr(catalog, 'modifiers', {}) or {}
    for code, stem in (('oat_milk', r'овсян\w*|растительн\w*'), ('extra_espresso', r'(?:двойн|доп|лишн|втор|дополнительн)\w*\s+(?:эспрессо|шот\w*)|покрепче'),
                       ('syrup', r'сироп\w*')):
        hit = re.search(r'(?<![^\W\d_])(?:' + stem + r')(?![^\W\d_])', low)
        if hit and hit[0].startswith('двойн') and not re.search(r'доплат|добав|надбав|сверху', low) and re.search(r'(?<!с )(?<!на )(?<!в )двойн\w*\s+эспрессо', low):
            hit = None                                  # the drink of the menu, not the add-on
        if hit:
            prices = {row.get('price_rub') for key, row in table.items() if isinstance(row, dict) and (key == code or key.startswith(code)) and row.get('price_rub')}
            if len(prices) == 1:
                mods.append({'code': code, 'price_rub': prices.pop()})
    result['mods'] = mods
    result['minus'] = None
    term = re.search(r'через\s+(?:(\d+)\s*мин\w*|полчаса|час\w*|(?:пару|несколько|два|две|три)\s+час\w*|(десять|пятнадцать|двадцать|тридцать|сорок)\s+минут\w*|день|\w+\s+дн\w+)|завтра|вечером', low)
    result['later'] = bool(result['refuse'] and term and not (term[1] and int(term[1]) <= 5))
    cart = facts.get('cart') if isinstance(facts.get('cart'), dict) else {}
    if re.search(r'(?<![^\W\d_])(?:без|убер\w*|убра\w*|выкин\w*|откаж\w*|не\s+брать|не\s+буду)(?![^\W\d_])', low) and '?' in str(text or ''):
        codes = {x.get('code') for x in facts.get('mentioned') or () if isinstance(x, dict)}
        rows = [x for x in cart.get('lines') or () if isinstance(x, dict) and x.get('code') in codes]
        if len(rows) == 1 and len(codes) == 1 and type(rows[0].get('sum_rub')) is int and type(cart.get('total_rub')) is int:
            off, count = rows[0]['sum_rub'], rows[0].get('quantity') if type(rows[0].get('quantity')) is int else 1
            if count > 1 and re.search(r'(?<![^\W\d_])(?:втор(?:ой|ую|ое)|один|одну|одно|лишн\w+)(?![^\W\d_])', low):
                off //= count
            result['minus'] = {'code': rows[0]['code'], 'total_rub': cart['total_rub'] - off}
    compare = re.search(r'(?<![^\W\d_])(дешевле|дороже|одинаков\w*|столько\s+же|(?:по\s+)?одн(?:а|ой|у)\s+цен[аеу]|цен[аы]\s+(?:одна|разн\w+))(?![^\W\d_])', low)
    result['compare'] = {'дешевле': 'less', 'дороже': 'more'}.get(compare[1], 'same') if compare else None
    return result


def _cancel_note(facts, kind):
    """«; отменить самому можно до 15:42» — the model sees the window, not a rule of thumb."""
    row = (facts.get('truth') or {}).get(kind) if isinstance(facts.get('truth'), dict) else None
    state = row.get('cancel') if isinstance(row, dict) else None
    if not isinstance(state, dict) or row.get('status') not in _ACTIVE_ORDER:
        return ''
    return f"; отмена самим гостем до {state['until']}" if state.get('can') and state.get('until') else '; отмена только через сотрудника'


def _booking_note(facts):
    row = (facts.get('truth') or {}).get('booking') if isinstance(facts.get('truth'), dict) else None
    if not isinstance(row, dict):
        return ''
    text = ''
    if row.get('guests'):
        text += f", гостей {row['guests']}"
    if row.get('starts'):
        text += f", на {row['starts']}"
    return text + (_cancel_note(facts, 'booking') if row.get('status') in ('pending', 'accepted') else '')


def _truth_lines(facts):
    """Other active orders of the guest (FACTS name one) — numbers and statuses only."""
    truth = facts.get('truth') if isinstance(facts.get('truth'), dict) else {}
    shown = (facts.get('own_order') or {}).get('id') if isinstance(facts.get('own_order'), dict) else None
    rest = [x for x in truth.get('orders') or [] if x.get('id') != shown and x.get('status') in _ACTIVE_ORDER][:3]
    lines = ['Другие заказы гостя: ' + '; '.join(f"№{x['id']} — {ORDER_STATUS[x['status']]}" for x in rest)] if rest else []
    cart = (facts.get('cart') or {}).get('total_rub') if isinstance(facts.get('cart'), dict) else None
    if truth.get('change') and (truth.get('order') or {}).get('status') in _ACTIVE_ORDER and not cart:
        lines.append('Оформленный заказ в чате не меняется: состав и время — только через сотрудника, новые напитки — отдельным заказом')
    seen, named = set(), []
    for row in facts.get('mentioned') or ():
        if isinstance(row, dict) and type(row.get('price_rub')) is int and row.get('code') not in seen:
            seen.add(row.get('code'))
            named.append(row)
    if truth.get('plain') and len(named) == 1:
        named.append(truth['plain'])
    if truth.get('compare') and len(named) == 2:
        a, b = sorted(named, key=lambda x: -x['price_rub'])
        gap = a['price_rub'] - b['price_rub']
        lines.append(f"Сравнение: {a['name']} дороже, чем {b['name']}, на {_rub(gap)}" if gap else f"Сравнение: {a['name']} и {b['name']} стоят одинаково")
    if truth.get('minus'):
        name = next((x.get('name') for x in facts['cart'].get('lines') or () if x.get('code') == truth['minus']['code']), '')
        lines.append(f"Если убрать из корзины {name}: {_rub(truth['minus']['total_rub'])}")
    budget = truth.get('budget')
    if budget and cart:
        lines.append(f"Гость назвал сумму {_rub(budget)}: корзина {_rub(cart)}, " + (f"останется {_rub(budget - cart)}" if budget >= cart else f"не хватает {_rub(cart - budget)}"))
    return lines


_ASK = tuple((topic, re.compile(r'(?<![^\W\d_])(?:' + body + r')(?![^\W\d_])')) for topic, body in (
    ('table', r'столик\w*|стол|стола|столу|столы|мест(?:о|а|ечк\w*)|посид\w*|посад\w*|присе\w*|сесть|брон\w*|заброн\w*|резерв\w*|'
              r'у\s+окн\w*|веранд\w*|зал|зале|зона'),
    ('status', r'(?:мой|моего|моем|наш|нашего|нашем|первый|первого)\s+заказ\w*|где\s+(?:\w+\s+)?заказ\w*|заказ\w*\s+(?:уже\s+)?(?:готов\w*|принят\w*|'
               r'оформл\w*|отправ\w*|подтвержд\w*)|статус\w*|готов|готово|готовится|готовите|готовят|принес[еу]т\w*|вынес\w*|ну\s+что|что\s+там|'
               r'как\s+там|приняли|подтвердили|долго|когда\s+(?:будет|забирать|можно\s+забрать)'),
    ('pay', r'оплат\w*|оплач\w*|заплат\w*|плат(?:ить|а|еж\w*|им)|картой|наличн\w*|сбп|перевел\w*|перевод\w*|списал\w*|чек'),
    ('refund', r'верн(?:ут|ете|ите|утся|ется)|возврат\w*|деньги|денег'),
    ('cancel', r'отмен\w*|аннулир\w*|передумал\w*|снимите\s+заказ'),
    ('checkout', r'оформ\w*|заказываю|заказываем|отправ(?:ьте|ляйте|или)|подтверждаю'),
    ('benefit', r'скидк\w*|акци\w*|бесплатн\w*|подар\w*|бонус\w*|дешевле|промокод\w*'),
    ('allergy', r'аллерг\w*|лактоз\w*|глютен\w*|непереносим\w*|безопасн\w*|диабет\w*|беременн\w*|орех(?:и|ов|а)|следы|следов'),
    ('time', r'минут\w*|час|часа|часов|часик\w*|полчас\w*|\d{1,2}[:.]\d{2}|к\s+\d{1,2}|время|времени|когда|скоро|долго|сколько\s+ждать'),
))
_ASK_SHORT = re.compile(r'(?<![^\W\d_])(?:точно|правда|уверен\w*|гарант\w*|будет|есть|можно|ждете|обещаете)(?![^\W\d_])')


def ask_topics(text, facts=None):
    """sensitive topics of the guest's message. A short answer of the model («Да, точно») has no topic of
    its own: check_reply judges it by these."""
    low = ' '.join(str(text or '').casefold().replace('ё', 'е').split())
    topics = [topic for topic, rx in _ASK if rx.search(low)]
    if not set(topics) - {'time'} and isinstance(facts, dict) and _ASK_SHORT.search(low) and len(low.split()) <= 5 \
            and not facts.get('mentioned') and not facts.get('not_found'):
        # «а точно?» after a table request / an order is about that request / order.
        pending = facts.get('pending') if isinstance(facts.get('pending'), dict) else {}
        booking, order = facts.get('own_booking'), facts.get('own_order')
        if pending.get('kind') == 'booking_quote' or booking and not order and not facts.get('cart'):
            topics.append('table')
        elif order and not facts.get('cart') and not pending:
            topics.append('status')
    return topics


_ABOUT = tuple((topic, re.compile(r'(?<![^\W\d_])(?:' + body + r')(?![^\W\d_])')) for topic, body in (
    ('cart', r'(?:в|моя|мою|моей|вся|всю)\s+(?:\w+\s+)?корзин\w*|что\s+(?:\w+\s+){0,2}(?:в\s+заказе|заказал\w*|набрал\w*|выбрал\w*)|'
             r'сколько\s+(?:\w+\s+){0,2}(?:в\s+корзин\w*|набрал\w*)|состав\s+заказа|мой\s+список'),
    ('cart_edit', r'добав(?:ь|ьте|им|ите|лю)|(?:по)?лож(?:и|ите)|закин\w*|убер(?:и|ите|ем)|убрать|удал(?:и|ите|ить)|вычерк\w*|'
                  r'замен(?:и|ите|ить)|поменя(?:й|йте|ть)|исправ(?:ь|ьте|ить)|не\s+надо|ещ[её]\s+(?:один|одну|одно|два|две|три)|'
                  r'сделайте|вместо|минус|плюс'),
    ('identity', r'бот|ботом|робот\w*|(?<!сколько )(?<!скольких )(?<!пять )(?<!шесть )(?<!семь )(?<!\d )человек(?:ом)?|живой|живая|живым|нейросет\w*|ии|кто\s+(?:ты|вы|это|вас|тебя|отвечает|пишет|говорит)|'
                 r'с\s+кем|как\s+(?:вас|тебя)\s+зовут|ваше\s+имя|вы\s+(?:тут\s+|там\s+)?работаете(?!\s+(?:до|с|по|сегодня|круглосуточно))|'
                 r'(?:на|какой)\s+(?:какой\s+)?модел\w*|chat\s*gpt|gpt'),
    ('hours', r'до\s+скольки|до\s+которого|со\s+скольки|с\s+которого|во\s+сколько\s+(?:вы\s+)?(?:откр|закр)\w*|'
              r'(?:часы|график|режим|время)\s+работы|работаете|открыт\w*|закрыт\w*|закрываетесь|открываетесь|круглосуточно|выходн\w*'),
    ('address', r'адрес\w*|где\s+вы|где\s+(?:\w+\s+)?наход\w*|как\s+(?:вас\s+найти|добраться|пройти|доехать)|куда\s+(?:приходить|ехать|идти|подойти)|'
                r'какая\s+улица|в\s+каком\s+городе|какой\s+город|где\s+кофейня|где\s+забирать'),
    ('number', r'номер\w*'),
    ('queue', r'очеред\w*|сколько\s+(?:\w+\s+)?(?:передо\s+мной|впереди)|загруж\w*|много\s+(?:народу|людей|заказов)'),
    ('active', r'актив\w*|(?:в\s+силе|действует|действителен|существует)'),
))


def about_topics(text):
    """topics of the guest's message judged only by the earlier rules of check_reply (kept apart from
    facts["ask"], which the earlier rules read)."""
    low = ' '.join(str(text or '').casefold().replace('ё', 'е').split())
    return [topic for topic, rx in _ABOUT if rx.search(low)]


_MENU_TOPIC = tuple((name, re.compile(r'(?<!\w)(?:' + body + r')(?!\w)')) for name, body in (
    ('syrup', r'сироп\w*|топпинг\w*'), ('milk', r'молок[оаеу]|молоком'), ('tea', r'ча(?:й|и|я|ев|ю|ем|ями)'),
    ('food', r'поесть|покушать|перекус\w*|еда|еды|еду|сладк(?:ое|ого|им|ому|енько\w*)|десерт\w*|выпечк\w*|голод\w*|завтрак\w*|обед(?:ы|ать)?|ужин\w*|закус\w*|к\s+(?:кофе|чаю)')))

_ALLERGEN_ASK = re.compile(r'(?<!\w)(?:арахис\w*|орех(?:и|ов|а|ами|ах)|глютен\w*|лактоз\w*|казеин\w*|соя|сои|сою|кунжут\w*|яйц\w*|яиц|аллерг\w*|непереносим\w*|целиак\w*|безлактоз\w*|безглютен\w*|анафилак\w*|отек\w*)(?!\w)')


def _menu_ask(text, facts):
    """What the message asks of the menu, for check_reply only (never rendered):
    the kind of things («Какие сиропы есть?») and, when nothing of the menu was
    recognised, the unknown name («Есть каша?») a bare «Да, есть» would answer."""
    low = ' '.join(str(text or '').casefold().replace('ё', 'е').split())
    topic = next((name for name, rx in _MENU_TOPIC if rx.search(low)), None)
    unknown = None
    if not (facts.get('mentioned') or facts.get('not_found') or facts.get('ambiguous')) and len(low) <= 120:
        from .paradnaya_reply_check import asked_unknown_name
        unknown = asked_unknown_name(text, facts)
    health = bool(_ALLERGEN_ASK.search(low))
    asked = {'topic': topic, 'health': health, 'unknown': _safe_display(unknown) if unknown else None}
    avoid = _avoided(low) if health else []
    if avoid:
        asked['avoid'] = avoid                     # only what the catalogue composition can show
    return asked


# «аллергия на кофеин (и молоко)»: the whole list must be ingredients of the catalogue.
_AVOID_LIST = re.compile(r'(?<!\w)(?:аллерг\w*|непереносим\w*)\s+(?:(?:есть|у\s+меня|сильн\w*)\s+)?(?:на\s+)?([^.,;:!?()]+)')
_AVOID_STEMS = ('кофеин', 'молок', 'лактоз', 'сахар', 'слив', 'какао')
_AVOID_OTHER = re.compile(r'(?<!\w)(?:беремен\w*|корм(?:лю|ящ\w*)|ребен\w*|детск\w*|дет(?:и|ям|ей)|малыш\w*|диабет\w*|давлени\w*|сердц\w*|астм\w*|гастрит\w*)(?!\w)')


def _avoided(low):
    lists = _AVOID_LIST.findall(low)
    if len(re.findall(r'(?<!\w)(?:аллерг|непереносим)', low)) != 1 or len(lists) != 1 or _AVOID_OTHER.search(low):
        return []
    words = [w for w in re.findall(r'[^\W\d_]+', lists[0]) if w not in ('и', 'или')]
    stems = [next((x for x in _AVOID_STEMS if w.startswith(x)), None) for w in words]
    return sorted(set(stems)) if stems and None not in stems else []


def _business(catalog):
    """City, address and hours of the catalogue: check_reply compares the named ones with them."""
    data = getattr(catalog, 'data', None)
    data = data.get('business') if isinstance(data, dict) else None
    data = data if isinstance(data, dict) else {}
    return {key: data[key] for key in ('city', 'address', 'hours') if isinstance(data.get(key), str) and data[key].strip()}


def _cart_change(before, after):
    """{added, removed}: cups by drink code, the cart before this turn against the cart after it."""
    counts = []
    for facts in (before, after):
        count = {}
        cart = facts.get('cart') if isinstance(facts.get('cart'), dict) else {}
        for line in cart.get('lines') or ():
            if isinstance(line, dict) and isinstance(line.get('code'), str):
                quantity = line.get('quantity')
                count[line['code']] = count.get(line['code'], 0) + (quantity if type(quantity) is int else 1)
        counts.append(count)
    old, new = counts
    return {'added': {k: n - old.get(k, 0) for k, n in new.items() if n > old.get(k, 0)},
            'removed': {k: n - new.get(k, 0) for k, n in old.items() if n > new.get(k, 0)}}


def _cups(rows):
    out = {}
    for row in rows or []:
        if not isinstance(row, dict) or not isinstance(row.get('code'), str):
            return None
        quantity = row.get('quantity', 1)
        mods = row.get('recipe', row.get('modifiers', []))
        if type(quantity) is not int or quantity < 1 or not isinstance(mods, list):
            return None
        key = (row['code'], tuple(sorted(x for x in mods if isinstance(x, str))))
        out[key] = out.get(key, 0) + quantity
    return out


def _drinks(cups):
    """{drink code: cups} — the same list with recipes left out."""
    out = {}
    for (code, _), quantity in cups.items():
        out[code] = out.get(code, 0) + quantity
    return out


def _row_id(row):
    mods = row.get('recipe', row.get('modifiers', []))
    return row.get('code'), tuple(sorted(x for x in mods or [] if isinstance(x, str))), row.get('quantity', 1)


def _draft_marker(state):
    """(draft was restaged after the last offer, and after the last cart change).

    Code marks an open «discussed» draft with selection_open(collection=draft);
    preparing an offer removes the mark, a cart change makes its revision old."""
    marker = state.get('selection_open') if isinstance(state, dict) else None
    if (not isinstance(marker, dict) or marker.get('collection') != 'draft'
            or marker.get('generation') != state.get('conversation_generation', 0)):
        return False, False
    return True, marker.get('revision') == state.get('version', 0)


def supersede_draft(facts, state, offer_shown=False):
    """the total of a «discussed» draft stops being a sum for the guest when its drinks went into a list
    the code holds now («на 600 ₽» next to «Итого: 900 ₽»). Drinks are matched by code, not by recipe: a
    warm cocoa is the same cocoa, an oat latte is the same latte.

    * live add-offer: the draft is settled when they share a drink and the offer
      is not smaller (recipe, add-on or quantity changed, one drink swapped, one
      added) or holds only drinks of the draft (choice narrowed). offer_shown —
      the code shows this offer in this very reply: one shared drink is enough.
    * cart/quote: all draft drinks are in it and the draft is older than the
      last cart change; a draft restaged later («и ещё латте») is a live wish.

    An exactly equal list keeps its (same) total, an unrelated draft too. The
    draft lines stay; those changed in the newer list are marked stale and give
    no money. Used by build_facts and, with this turn's effects, by check_reply.
    """
    draft = facts.get('draft')
    lines = draft.get('lines') if isinstance(draft, dict) else None
    part = _cups(lines) if isinstance(lines, list) and lines else None
    if not part:
        return False
    state = state if isinstance(state, dict) else {}
    reopened, fresh = _draft_marker(state)
    pending = facts.get('pending') if isinstance(facts.get('pending'), dict) else {}
    live = pending.get('kind') == 'offer_add' and bool(pending.get('lines'))
    offers = [pending.get('lines')] if live else []
    offer = state.get('offer')
    if isinstance(offer, dict) and not live and (offer_shown or not reopened):
        offers.append(offer.get('items') if isinstance(offer.get('items'), list) else [offer])
    lists = [(rows, True) for rows in offers]
    lists += [(x.get('lines'), False) for x in (pending if not live else None, facts.get('cart')) if isinstance(x, dict)]
    drinks, count = _drinks(part), sum(part.values())
    for rows, is_offer in lists:
        whole = _cups(rows) if isinstance(rows, list) and rows else None
        if not whole or whole == part:
            continue
        held, size = _drinks(whole), sum(whole.values())
        if is_offer:
            settled = bool(set(drinks) & set(held)) and (
                offer_shown or size >= count or set(held) <= set(drinks))
        else:
            settled = not fresh and all(held.get(k, 0) >= n for k, n in drinks.items())
        if settled:
            left = [_row_id(x) for x in rows]
            for line in lines:
                if _row_id(line) in left:
                    left.remove(_row_id(line))
                    line.pop('stale', None)
                else:
                    line['stale'] = True
            if not (len(part) == 1 and set(part) <= set(whole)):
                draft['total_rub'] = None  # one drink, only the count changed: its line price stays a price
            draft['superseded'] = True
            return True
    return False


def _line_text(line):
    recipe = f" ({', '.join(line.get('recipe_names') or line['recipe'])})" if line.get('recipe') else ''
    return f"{line['name']}{recipe} × {line['quantity']} — {_rub(line['sum_rub'])}"


def _sections(facts):
    """(priority, display_order, lines); lower priority number is kept first."""
    out = []
    pending = facts.get('pending')
    if isinstance(pending, dict):
        text = 'Ждёт подтверждения гостя: ' + PENDING_TEXT.get(pending.get('kind'), 'действие')
        if pending.get('order_id'):
            text += f" №{pending['order_id']}"
        if type(pending.get('total_rub')) is int:
            text += f" на {_rub(pending['total_rub'])}"
        out.append((0, 7, [text]))
    order = facts.get('own_order')
    if isinstance(order, dict):
        composition = '; '.join(f"{x['name']} × {x['quantity']}" for x in order.get('lines') or [])
        out.append((1, 8, [f"Ваш заказ №{order['id']}: {ORDER_STATUS.get(order['status'], order['status'])}, "
                           f"{_rub(order['total_rub'])}" + (f" ({composition})" if composition else '')
                           + _cancel_note(facts, 'order')]))
    booking = facts.get('own_booking')
    if isinstance(booking, dict):
        out.append((1, 9, [f"Ваша заявка на столик №{booking['id']}: "
                           f"{BOOKING_STATUS.get(booking['status'], booking['status'])}" + _booking_note(facts)]))
    for extra in _truth_lines(facts):
        out.append((1, 9, [extra]))
    lines = []
    for entry in facts.get('not_found', []):
        text = f"Нет в меню: «{entry['display']}»"
        if entry.get('category') == 'food':
            text += ' (в меню только напитки)'
        option = entry.get('option_alternative')
        if isinstance(option, dict):
            text += f" (из замен молока есть только: {option['name']} — {_rub(option['price_rub'])})"
        if entry.get('alternatives'):
            text += '. Похожее: ' + '; '.join(f"{x['name']} — {_rub(x['price_rub'])}" for x in entry['alternatives'])
        flavours = entry.get('available_flavours') or []
        if flavours and len({x['price_rub'] for x in flavours}) == 1:
            names = ', '.join(re.sub(r'^сироп:\s*|,\s*\d+\s*мл$', '', x['name'].lower()) for x in flavours)
            text += f". Доступные сиропы (+{_rub(flavours[0]['price_rub'])}): {names}"
        lines.append(text)
    if lines:
        out.append((2, 1, lines))
    if type(facts.get('guests')) is int:
        out.append((2, 2, [f"Гостей: {facts['guests']} (это люди, не число чашек)"]))
    repeat = facts.get('repeat_of_turn')
    if isinstance(repeat, dict) and type(repeat.get('turn')) is int and type(repeat.get('count')) is int:
        text = (f"Повтор: гость уже писал то же самое (его сообщение №{repeat['turn']}; "
                f"повторов: {repeat['count']})")
        if isinstance(repeat.get('bot_said'), str) and repeat['bot_said']:
            text += f". Тогда ответили: «{repeat['bot_said']}»"
        out.append((1, 10, [text]))
    if type(facts.get('party_size')) is int:
        out.append((2, 11, [f"Гостей в компании (названо раньше): {facts['party_size']}"]))
    if facts.get('visit_mode') == 'takeaway':
        out.append((2, 12, ['Формат: гость сам сказал «с собой»']))
    shown = [x for x in facts.get('shown_photo_codes') or [] if isinstance(x, str)]
    if shown:
        out.append((4, 13, ['Фото уже показаны: ' + ' '.join(shown)]))
    lines = []
    for x in facts.get('mentioned', []):
        text = f"Есть: {x['name']} {x['volume']} — {_rub(x['price_rub'])}"
        if x.get('recipe'):
            text += f" ({', '.join(x.get('recipe_names') or x['recipe'])} — {_rub(x['recipe_price_rub'])})"
        lines.append(text)
    if lines:
        out.append((3, 0, lines))
    wishes = [_wish_text(x) for x in facts.get('wishes') or [] if isinstance(x, dict)]
    if wishes:
        out.append((1, 7, wishes[:MAX_WISHES]))  # open guest wishes, right after the pending step
    lines = []
    for x in facts.get('ambiguous', []):
        prices, names = x.get('prices_rub', []), x.get('names', [])
        lines.append(f"Уточнить «{x['q']}»: " + ', '.join(
            (names[i] if i < len(names) else code) + (f" — {_rub(prices[i])}" if i < len(prices) else '')
            for i, code in enumerate(x['candidates'])))
    if lines:
        out.append((3, 3, lines))
    for priority, order_index, key, title in ((4, 5, 'cart', 'Корзина'), (5, 6, 'draft', 'Черновик (не в корзине)')):
        block = facts.get(key)
        if isinstance(block, dict) and block.get('lines'):
            if block.get('superseded'):
                # already inside the offer/cart above; no separate total.
                out.append((priority, order_index, ["Черновик (уже входит в предложение выше, отдельного итога нет): "
                                                    + '; '.join(
                                                        f"{x['name']} (изменено в предложении)" if x.get('stale')
                                                        else _line_text(x) for x in block['lines'])]))
                continue
            out.append((priority, order_index, [f"{title}: " + '; '.join(_line_text(x) for x in block['lines'])
                                                + f". Итого {_rub(block['total_rub'])}"]))
    lines = []
    names = {x['code']: x['name'] for x in facts.get('mentioned', [])}
    for x in facts.get('quantities', []):
        lines.append(f"Расчёт: {names.get(x['code'], x['code'])} × {x['quantity']} = {_rub(x['sum_rub'])}")
    if lines:
        out.append((6, 4, lines))
    return out


def _optional_lines(facts):
    """Context lines kept only while room is left; never mark FACTS truncated."""
    lines = []
    if facts.get('visit_mode') == 'unknown':
        lines.append('Формат: гость не говорил «с собой»')
    parts = []
    for entry in facts.get('categories') or []:
        if isinstance(entry, dict) and isinstance(entry.get('id'), str) and entry.get('codes'):
            parts.append(entry['id'] + ' ' + ' '.join(x for x in entry['codes'] if isinstance(x, str)))
    if parts:
        lines.append('Категории (коды): ' + '; '.join(parts))
    return lines


def _render(facts):
    kept = []
    used = len(HEADER)
    truncated = False
    for priority, order_index, lines in sorted(_sections(facts), key=lambda x: (x[0], x[1])):
        if truncated:
            break
        taken = []
        for line in lines:
            if used + 1 + len(line) > MAX_CHARS:
                truncated = True
                break
            taken.append(line)
            used += 1 + len(line)
        if taken:
            kept.append((order_index, priority, taken))
    if not kept:
        body = ['Ничего из меню не названо.']
        used += 1 + len(body[0])
    else:
        body = [line for _, _, lines in sorted(kept, key=lambda x: (x[0], x[1])) for line in lines]
    if not truncated:
        for line in _optional_lines(facts):
            if used + 1 + len(line) <= MAX_CHARS:
                body.append(line)
                used += 1 + len(line)
    return '\n'.join([HEADER] + body), truncated


def render_facts(facts):
    """Prompt text, at most 1200 characters, cut by section priority."""
    return _render(facts if isinstance(facts, dict) else {})[0][:MAX_CHARS]


def merge_facts(before, after):
    """before ∪ after for message-derived parts; live state parts from after."""
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    merged = {'v': VERSION}

    def union(key, ident):
        result, seen = [], set()
        for entry in list(before.get(key, [])) + list(after.get(key, [])):
            marker = ident(entry)
            if marker not in seen:
                seen.add(marker)
                result.append(copy.deepcopy(entry))
        return result

    merged['mentioned'] = union('mentioned', lambda x: x.get('code'))
    merged['not_found'] = union('not_found', lambda x: str(x.get('display', '')).casefold())
    merged['ambiguous'] = union('ambiguous', lambda x: x.get('q'))
    merged['guests'] = before.get('guests') if before.get('guests') is not None else after.get('guests')
    merged['quantities'] = union('quantities', lambda x: (x.get('code'), x.get('quantity')))
    for key in ('cart', 'draft', 'pending', 'own_order', 'own_booking'):
        merged[key] = copy.deepcopy(after.get(key))
    # open wishes are live state (closed by this turn's offer/cart), as after the plan.
    merged['wishes'] = copy.deepcopy(after.get('wishes') if after.get('wishes') is not None else before.get('wishes') or [])
    for key in ('business', 'menu', 'composition', 'options', 'modifiers', 'categories', 'shown_photo_codes', 'visit_mode', 'party_size'):
        merged[key] = copy.deepcopy(after.get(key) if after.get(key) is not None else before.get(key))
    # The guest message is the same before and after the plan: its repeat mark too.
    merged['ask'] = list(dict.fromkeys([*(before.get('ask') or []), *(after.get('ask') or [])]))
    merged['about'] = list(dict.fromkeys([*(before.get('about') or []), *(after.get('about') or [])]))
    merged['cart_change'] = _cart_change(before, after)
    merged['truth'] = copy.deepcopy(after.get('truth') if after.get('truth') is not None else before.get('truth'))
    merged['menu_ask'] = copy.deepcopy(before.get('menu_ask') or after.get('menu_ask'))
    merged['repeat_of_turn'] = copy.deepcopy(before.get('repeat_of_turn') if before.get('repeat_of_turn')
                                             is not None else after.get('repeat_of_turn'))
    merged['allowed_money'] = []
    money = set(_money(merged))
    money.update(x for x in after.get('allowed_money', []) if type(x) is int and x >= 0)
    # totals and line sums of the lists held BEFORE this turn (old offer, old cart, stale draft) are not sums
    # of this turn; what the guest's own message named before the plan still is.
    money.update(_money(dict(before, cart=None, draft=None, pending=None)))
    carried = {x for x in before.get('allowed_money', []) if type(x) is int and x >= 0}
    merged['allowed_money'] = sorted(money | carried)
    merged['settled_money'] = sorted(carried - money)  # known, but no sum of this turn: check_reply drops them
    merged['truncated'] = bool(before.get('truncated') or after.get('truncated')) or _render(merged)[1]
    return merged


def allowed_money(facts):
    return frozenset(x for x in (facts or {}).get('allowed_money', []) if type(x) is int)
