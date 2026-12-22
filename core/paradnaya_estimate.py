"""Price estimates for several cups or people: a question, never a purchase.

The parser assigns a role to each number (cups of a named drink, people,
cups per person, people who will actually drink coffee). Numbers in times,
volumes, ages, percentages, budgets and names such as "3 в 1" are ignored.
Money always comes from ParadnayaCatalog.price_line, never from the model.
"""
import re

from .paradnaya_language import drink_spans, normalized

CARDINAL = {
    'ноль': 0, 'нуль': 0,
    'один': 1, 'одна': 1, 'одно': 1, 'одну': 1, 'одного': 1,
    'два': 2, 'две': 2, 'двух': 2, 'три': 3, 'трех': 3, 'четыре': 4, 'четырех': 4,
    'пять': 5, 'пяти': 5, 'шесть': 6, 'шести': 6, 'семь': 7, 'семи': 7,
    'восемь': 8, 'восьми': 8, 'девять': 9, 'девяти': 9, 'десять': 10, 'десяти': 10,
    'одиннадцать': 11, 'двенадцать': 12, 'тринадцать': 13, 'четырнадцать': 14,
    'пятнадцать': 15, 'шестнадцать': 16, 'семнадцать': 17, 'восемнадцать': 18,
    'девятнадцать': 19, 'двадцать': 20,
}
COLLECTIVE = {
    'двое': 2, 'двоих': 2, 'трое': 3, 'троих': 3, 'четверо': 4, 'четверых': 4,
    'пятеро': 5, 'пятерых': 5, 'шестеро': 6, 'шестерых': 6, 'семеро': 7, 'семерых': 7,
    'восьмеро': 8, 'восьмерых': 8, 'девятеро': 9, 'девятерых': 9, 'десятеро': 10, 'десятерых': 10,
}
TOGETHER = {'вдвоем': 2, 'втроем': 3, 'вчетвером': 4, 'впятером': 5, 'вшестером': 6,
            'всемером': 7, 'ввосьмером': 8, 'вдевятером': 9, 'вдесятером': 10}
NUM = r'(?:\d{1,3}|' + '|'.join(sorted(CARDINAL, key=len, reverse=True)) + r')'
COLL = r'(?:' + '|'.join(sorted(COLLECTIVE, key=len, reverse=True)) + r')'
PRICE_QUESTION = (r'\b(?:сколько|стоим\w*|стоит|стоят|стоить|цен\w*|сумм\w*|заплат\w*|обойд\w*|'
                  r'выйд\w*|посчита\w*|подсчита\w*|рассчита\w*|итог\w*|почем)\b')
CHOICE = r'\b(?:хочу|хотим|возьму|возьмем|беру|берем|закажи\w*|закаж\w*|добав\w*|оформ\w*)\b'
FLAVORS = {'salted_caramel': r'солен\w*\s+карамел', 'vanilla': r'ванил', 'caramel': r'карамел',
           'hazelnut': r'(?:лесн\w*\s+)?орех', 'coconut': r'кокос', 'chocolate': r'шоколад'}


def _value(word):
    if word is None:
        return None
    if word.isdigit():
        return int(word)
    return CARDINAL[word] if word in CARDINAL else COLLECTIVE.get(word)


def _people(low):
    patterns = [
        r'\b(?:на|для)\s+(' + NUM + r')\s+(?:человек\w*|чел|гост\w*|персон\w*)\b',
        r'\b(?:на|для)\s+(' + COLL + r')\b',
        r'\bдля\s+(' + NUM + r')\b(?!\s*(?:мл|руб|р|%|лет|год))',
        r'\bнас\s+(' + COLL + r'|' + NUM + r')\b',
        r'\b(?:каждому|каждого|всем)\s+из\s+(' + NUM + r'|' + COLL + r')\b',
        r'\bкомпани\w*\s+из\s+(' + NUM + r')\b',
        r'\b(' + NUM + r')\s+(?:человек\w*|гост\w*|персон\w*)\b',
    ]
    for pattern in patterns:
        match = re.search(pattern, low)
        if match:
            return _value(match[1])
    for word, value in TOGETHER.items():
        if re.search(r'\b' + word + r'\b', low):
            return value
    return None


def _consumers(low):
    match = re.search(r'\bбудут\s+(?:пить\s+)?(?:только\s+)?(' + COLL + r'|' + NUM + r')\b', low)
    return _value(match[1]) if match else None


def _per_person(low):
    if not re.search(r'\bкажд\w*|\bна человека\b|\bна каждого\b', low):
        return None
    match = re.search(r'\bпо\s+(' + NUM + r')\b', low)
    return _value(match[1]) if match else None


def _flavors(segment):
    # "не с карамелью, а с ванилью": a negated flavour is not ordered.
    segment = re.sub(r'\bне\s+(?:с\s+)?\w+', ' ', segment)
    found = []
    if re.search(FLAVORS['salted_caramel'], segment):
        found.append('syrup:salted_caramel')
        segment = re.sub(FLAVORS['salted_caramel'], ' ', segment)
    for key, pattern in FLAVORS.items():
        if key != 'salted_caramel' and re.search(pattern, segment):
            found.append('syrup:' + key)
    return found


def _drink_spans(text):
    """An extra espresso shot is an option on the drink, not another cup."""
    low = normalized(text)
    return [(a, b, code) for a, b, code in drink_spans(text)
            if not (code == 'D01' and re.search(r'(?:дополнительн\w*|еще)\s+$', low[:a]))]


def unknown_syrup(text):
    """Explicit syrup descriptors must consist of supported flavours/options.

    A known flavour in a list must not conceal an unsupported second flavour.
    This validates the complete descriptor rather than naming a few bad words.
    """
    low = text.casefold().replace('ё', 'е')
    descriptors = [m[1] for m in re.finditer(r'\bс\s+([^,;.!?]+?)\s+сироп\w*\b', low)]
    for match in re.finditer(r'\bс\s+сироп(?:ом|ами)\s+([^,;.!?]+)', low):
        descriptor = normalized(match[1])
        following_drinks = _drink_spans(descriptor)
        if following_drinks:
            descriptor = descriptor[:following_drinks[0][0]]
        descriptors.append(descriptor)
    for descriptor in descriptors:
        # A following cup group owns its own options. Do not validate
        # "coconut and three without" as the name of one syrup.
        descriptor = re.split(r'\b(?:и|а|но)\s+(?:еще\s+)?' + NUM + r'\b', descriptor, maxsplit=1)[0]
        for pattern in FLAVORS.values():
            descriptor = re.sub(pattern + r'\w*', ' ', descriptor)
        descriptor = re.sub(r'(?:дополнительн\w*\s+(?:эспрессо|шот\w*)|(?:овсян|обычн)\w*\s+молок\w*)', ' ', descriptor)
        descriptor = re.sub(r'\b(?:и|или|с|без|не|добавлением|дополнительн\w*|\d+|мл)\b', ' ', descriptor)
        if normalized(descriptor):
            return True
    return False


def _modifiers(segment):
    # A flavour in the product name is already paid for in the base recipe.
    # Mask identities before reading extra options: caramel latte + coconut
    # means one coconut dose, not another dose of the included caramel.
    chars = list(segment)
    included_flavours = set()
    for a, b, _ in _drink_spans(segment):
        included_flavours.update(_flavors(segment[a:b]))
        chars[a:b] = ' ' * (b - a)
    options = ''.join(chars)
    without_syrup = bool(re.search(r'\bбез\s+(?:(?:любого|добавленного)\s+)?сироп\w*', options))
    # A rejected flavour must not turn into a paid addition. The scope ends
    # at an explicit positive contrast, allowing "без карамели, но с кокосом".
    negative_pattern = r'\b(?:без|не\s+(?:с|на))\s+[^,;]+?(?=\s+(?:(?:а|но|и)\s+)?(?:с|на)\s+|$)'
    rejected_flavours = {flavour for match in re.finditer(negative_pattern, options)
                         for flavour in _flavors(match[0])}
    without_syrup = without_syrup or bool(included_flavours & rejected_flavours)
    positive = re.sub(negative_pattern, ' ', options)
    mods = _flavors(positive)
    if without_syrup:
        mods.append('no_syrup')
    if re.search(r'овсян', positive):
        mods.append('oat_milk')
    if re.search(r'дополнительн\w*\s+(?:эспрессо|шот)|еще\s+(?:шот|эспрессо)', positive):
        mods.append('extra_espresso')
    if re.search(r'без\s+(?:добавленн\w*\s+)?сахар', options):
        mods.append('no_added_sugar')
    if re.search(r'\bтепл\w*|не\s+горяч', options):
        mods.append('warm')
    return sorted(set(mods))


def parse(text):
    """Return None (not an estimate), or a dict with groups/people/assumption or a clarifying question."""
    low = normalized(text)
    if not re.search(PRICE_QUESTION, low) or re.search(CHOICE, low):
        return None
    if unknown_syrup(text):
        return {'question': 'Уточните сиропы: есть ваниль, карамель, солёная карамель, лесной орех, кокос и шоколад. Неизвестный вкус не включён в расчёт.'}
    spans = _drink_spans(text)
    people = _people(low)
    consumers = _consumers(low)
    per_person = _per_person(low)
    if any(value == 0 for value in (people, consumers, per_person)):
        return {'question': 'Укажите положительное количество гостей и чашек для расчёта.'}
    if not spans:
        if people or consumers:
            return {'question': 'Подскажите, какой напиток и сколько чашек посчитать? '
                                'Например: «пять латте» или «три капучино и два раф».'}
        return None
    # Separate coordinated drinks even when the next drink has no written
    # numeral. Otherwise "два латте с кокосом и какао" broadcasts coconut to
    # both drinks, and "какао и два латте" cannot represent its singular cup.
    # Conjunctions within one recipe (coconut AND caramel) have no next drink
    # span and therefore remain inside that recipe. Keep the existing numeric
    # boundary too: "два латте с кокосом и три без" inherits the drink identity.
    cuts = {m.start() for m in re.finditer(r'(?:\s|^)(?:и|а|плюс|еще)\s+(?=' + NUM + r'\b)', low)}
    # normalized() has already made punctuation into whitespace, so adjacent
    # named drinks separated by a comma appear as a plain whitespace gap.
    additive = (r'(?:,\s*(?:(?:и|а|плюс|еще)\s+)?|\s+(?:и|а|плюс|еще)\s+)'
                r'(?:(?:еще\s+)?' + NUM + r'\s+|еще\s+)?$')
    for previous, following in zip(spans, spans[1:]):
        gap = low[previous[1]:following[0]]
        conjunction = (re.search(additive, gap)
                       or re.fullmatch(r'\s+(?:' + NUM + r'\s+)?', gap))
        if conjunction:
            cuts.add(previous[1] + conjunction.start())
    bounds = [0] + sorted(cuts - {0}) + [len(low)]
    raw = []
    for left, right in zip(bounds, bounds[1:]):
        segment = low[left:right]
        codes = [code for start, end, code in spans if left <= start < right]
        count = None
        if codes:
            first = next(start for start, end, code in spans if left <= start < right)
            before = low[left:first].split()
            if before and _value(before[-1]) is not None and not (len(before) > 1 and before[-2] == 'по'):
                count = _value(before[-1])
        else:
            lead = re.match(r'\s*(?:и|а|плюс|еще)?\s*(' + NUM + r')\b', segment)
            count = _value(lead[1]) if lead else None
            if count is not None and re.match(r'\s*(?:и|а|плюс|еще)?\s*' + NUM + r'\s+сироп', segment):
                return {'question': 'Какие сиропы и к каким чашкам добавить? Доступны ваниль, карамель, '
                                    'солёная карамель, лесной орех, кокос и шоколад; каждая порция 10 мл — 30 ₽.'}
        raw.append({'codes': codes, 'count': count, 'segment': segment})
    groups = []
    for index, item in enumerate(raw):
        codes = item['codes'] or ([groups[-1]['code']] if groups else [])
        if not codes:
            continue
        for code in codes:
            groups.append({'code': code, 'cups': item['count'] if len(codes) == 1 else None,
                           'modifiers': _modifiers(item['segment']), 'segment': item['segment']})
    if len(groups) == 1:
        # "Пять латте: два на овсяном, три на обычном" describes two
        # recipes, not five oat drinks. Keep each price and accepted line.
        group = groups[0]
        portions = list(re.finditer(r'\b(' + NUM + r')\s+на\s+((?:овсян|обычн)\w*)(?:\s+молок\w*)?', low))
        if len(portions) > 1:
            counts = [_value(m[1]) for m in portions]
            if (group['cups'] is None or sum(counts) != group['cups'] or not all(counts)
                    or any(m.startswith('syrup:') for m in group['modifiers'])):
                return {'question': 'Уточните количество и добавки для каждой части заказа — сколько на овсяном и сколько на обычном молоке?'}
            common = [m for m in group['modifiers'] if m != 'oat_milk']
            groups = [dict(group, cups=count, modifiers=common + (['oat_milk'] if m[2].startswith('овсян') else []))
                      for m, count in zip(portions, counts)]
        else:
            individual = list(re.finditer(r'\b(?:один|одну|одна|другой|другую|первый|первую|второй|вторую)\s+(?=(?:без|с|на)\b)', low))
            if individual:
                if group['cups'] != len(individual):
                    return {'question': 'Уточните количество и добавки для каждой чашки.'}
                groups = [dict(group, cups=1, modifiers=_modifiers(low[m.end():individual[i+1].start() if i+1<len(individual) else len(low)]))
                          for i,m in enumerate(individual)]
    if any(g['cups'] == 0 for g in groups):
        return {'question': 'Укажите положительное количество чашек для расчёта.'}
    if (re.search(r'сироп', low)
            and not any(m.startswith('syrup:') or m == 'no_syrup' for g in groups for m in g['modifiers'])
            and not re.search(r'без\s+(?:\w+\s+){0,2}сироп', low)):
        return {'question': 'Какие сиропы добавить и в какие чашки? Доступны ваниль, карамель, солёная карамель, '
                            'лесной орех, кокос и шоколад; каждая порция 10 мл — 30 ₽.'}
    explicit = any(g['cups'] for g in groups)
    assumption = None
    if not explicit:
        if len(groups) != 1:
            if not (people or consumers):
                return None
            return {'question': 'Сколько чашек каждого напитка посчитать?'}
        drinkers = consumers or people
        if not drinkers:
            return None
        per = per_person or 1
        groups[0]['cups'] = drinkers * per
        if consumers:
            assumption = f'Если кофе будут {drinkers} чел. и каждому по {per}'
        elif per > 1:
            assumption = f'Если по {per} на каждого из {drinkers}'
        else:
            assumption = 'Если по одному каждому'
    elif any(g['cups'] is None for g in groups):
        # A mixed additive enumeration has a conventional singular default:
        # "какао и два латте" is one cocoa, two lattes. Do not invent a
        # distribution for "нас пятеро, латте и какао", alternatives, or an
        # unresolved multi-drink segment. A stated group size must agree with
        # the completed enumeration before using the implicit singulars.
        implicit = [g for g in groups if g['cups'] is None]
        target = consumers or people
        completed = sum(g['cups'] if g['cups'] is not None else 1 for g in groups)
        ambiguous = (any(len(_drink_spans(g['segment'])) != 1 for g in implicit)
                     or bool(re.search(r'\b(?:или|либо)\b', low))
                     or bool(target and completed != target * (per_person or 1)))
        if ambiguous:
            return {'question': 'Сколько чашек каждого напитка посчитать?'}
        for group in implicit:
            group['cups'] = 1
    return {'groups': [{'code': g['code'], 'cups': g['cups'], 'modifiers': sorted(set(g['modifiers']))} for g in groups],
            'people': people, 'assumption': assumption}


def money(value):
    return f'{value:,}'.replace(',', ' ')
