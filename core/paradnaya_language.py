"""Shared drink mentions and visual intent for every Paradnaya conversation path.

Whole-word forms and longest-span matching keep a flavoured/iced latte from
silently becoming the plain latte. Unknown explicit visual targets are never
resolved to the previously selected drink.
"""
import re


def normalized(text):
    return re.sub(r'[^\w]+', ' ', text.casefold().replace('ё', 'е')).strip()


ADJ = r'(?:ый|ий|ого|ому|ым|им|ом|ем|ая|ой|ую|ое|ые|ых|ыми)'
TEA = r'(?:чай|чая|чаю|чаем|чае)'
RAF = r'раф(?:а|у|ом|е|ы|ов)?'
PATTERNS = {
    'D01': [r'(?:двойн'+ADJ+r' )?эспрессо'],
    'D02': [r'американо'],
    'D03': [r'фильтр(?: кофе)?'],
    'D04': [r'капучино', r'капуч', r'cappuccino'],
    'D05': [r'латт?е', r'latte'],
    'D06': [r'фл[эе]т уайт(?:а|у|ом|е|ы|ов)?', r'flat ?white'],
    'D07': [r'ванильн'+ADJ+r' '+RAF, RAF],
    'D08': [r'карамельн'+ADJ+r' латт?е', r'caramel latte'],
    'D09': [r'мокк(?:а|и|у|ой|е|ою|о)'],
    'D10': [r'какао'],
    'D11': [r'матч(?:а|и|у) латт?е', r'матча', r'matcha latte'],
    'D12': [r'черн'+ADJ+r' '+TEA],
    'D13': [r'зелен'+ADJ+r' '+TEA],
    'D14': [r'облепихов'+ADJ+r'(?: '+TEA+r'(?: с имбир(?:ем|я|ю|ь))?)?'],
    'D15': [r'вишнев'+ADJ+r'(?: '+TEA+r')?'],
    'D16': [r'айс латт?е', r'iced? latte'],
    'D17': [r'айс матч(?:а|и|у) латт?е', r'iced? matcha latte'],
    'D18': [r'эспрессо тоник(?:а|у|ом|е)?'],
    'D19': [r'колд брю'],
    'D20': [r'(?:цитрусов'+ADJ+r' )?лимонад(?:а|у|ом|е|ы|ов)?'],
}


def drink_spans(text):
    """(start, end, code) of each drink mention in normalized(text), longest span wins."""
    low = normalized(text)
    matches = []
    for code, patterns in PATTERNS.items():
        for pattern in [code.lower(), *patterns]:
            for match in re.finditer(r'(?<!\w)(?:'+pattern+r')(?!\w)', low):
                matches.append((match.start(), match.end(), code))
    selected = []
    for start, end, code in sorted(matches, key=lambda x: -(x[1]-x[0])):
        if not any(start < b and end > a for a, b, _ in selected):
            selected.append((start, end, code))
    return sorted(selected)


def mentioned_codes(text):
    low = normalized(text)
    matches = []
    for code, patterns in PATTERNS.items():
        for pattern in [code.lower(), *patterns]:
            for match in re.finditer(r'(?<!\w)(?:'+pattern+r')(?!\w)', low):
                matches.append((match.start(), match.end(), code))
    selected = []
    for start, end, code in sorted(matches, key=lambda x: -(x[1]-x[0])):
        if not any(start < b and end > a for a, b, _ in selected):
            selected.append((start, end, code))
    return list(dict.fromkeys(code for _, _, code in sorted(selected)))


def starts_with_drink(text, code):
    low = normalized(text)
    quantity = r'(?:(?:\d+|один|одно|одну|одного|два|две|три|четыре|пять)\s+)?'
    names = '|'.join([code.lower(), *PATTERNS.get(code, [])])
    return bool(re.match(r'^'+quantity+r'(?:'+names+r')(?!\w)', low))


def photo_intent(text):
    low = normalized(text)
    if re.search(r'\b(?:не (?:надо|нужно|хочу|показыв\w*|присыл\w*|отправл\w*)|без фото)', low):
        return False
    explicit = bool(re.search(r'фото|фотограф|изображ|картинк|как выглядит|как выглядят', low))
    show = bool(re.search(r'\b(?:покаж(?:и|ите|ешь|ете|у)|посмотр(?:еть|ю))\b', low))
    # Showing the menu, a price/composition or an order is not a request for a photo.
    informational = bool(re.search(r'\b(?:меню|корзин\w*|заказ\w*|брон\w*|состав|цен\w*|стоимост\w*|статус)\b', low))
    return explicit or (show and not informational)


def no_photos(text):
    low = normalized(text)
    return bool(re.search(r'без (?:фото|картин|изображ)|не (?:надо|нужно|хочу|показыв\w*|присыл\w*|отправл\w*).{0,30}(?:фото|картин|изображ)|(?:фото|картин\w*|изображ\w*) не (?:надо|нужно|показыв\w*)|только текст', low))


def consultation_intent(text):
    low = normalized(text)
    if re.search(r'\b(?:спасибо|вкусн\w*|был\w*|вчера|заказ|корзин\w*|отмен\w*|оформ\w*|готов\w*)\b', low):
        return False
    return photo_intent(text) or bool(re.search(r'\b(?:какой|какая|какие|какое|сколько|почем|цен\w*|стоим\w*|состав|ингредиент\w*|объем|расскаж\w*|подскаж\w*|посовет\w*|порекоменд\w*|вариант\w*|отлич\w*|разниц\w*|сравн\w*|лучше|поподробнее|узнать|информаци\w*)\b|\bчто за\b|\bесть ли\b', low) or '?' in text)


def generic_consultation_target(text):
    """Only a deictic question may inherit a previously named drink."""
    neutral = (r'а|и|да|мне|можно|ли|можете|хочу|какой|какая|какие|какое|как|'
               r'сколько|что|это|этот|эта|такой|во|в|у|о|об|про|из|с|он|она|'
               r'его|ее|него|ней|нем|пожалуйста|подробн\w*|поподробнее|'
               r'расскаж\w*|подскаж\w*|узнать|информаци\w*|цен\w*|стоим\w*|'
               r'стоит|почем|состав\w*|ингредиент\w*|объем|напит\w*|кофе|'
               r'без|не|только|текст\w*|фото\w*|картин\w*|изображ\w*|'
               r'присыл\w*|показыв\w*|нужно|надо')
    return not re.sub(r'\b(?:'+neutral+r')\b', '', normalized(text)).strip()


def generic_photo_target(text):
    """True only for a generic/deictic request, never an unknown named drink."""
    low = normalized(text)
    neutral = (r'покаж\w*|посмотр\w*|пришл\w*|пришли|пришлите|пришлешь|'
               r'отправ\w*|фот\w*|картин\w*|изображ\w*|как|выгляд\w*|'
               r'хочу|можно|ли|пожалуйста|да|а|мне|его|ее|это|этот|эту|он|она|'
               r'кофе|напиток|напитка|напитки|ваш|вашего|вы|можете|увидеть')
    return not re.sub(r'\b(?:'+neutral+r')\b', '', low).strip()


# One negation lexicon for purchase decisions ("не нужен", "не оформляйте", ...).
NEGATION = (r'\b(?:не|нет)\s+(?:хочу|хотим|хотелось|надо|нужно|нужен|нужна|нужны|буду|будем|беру|'
            r'возьму|добав\w*|заказ\w*|оформ\w*|клад\w*|полож\w*|отправл\w*)\b|\bне\s+нуж\w*|\bбез заказа\b')
# Words that point back to the drink already shown or chosen.
REFERENCE = r'\b(?:его|ее|него|такой|такую|такое|этот|эту|это|ещ[её]|еще|давай\w*|тоже|того же)\b'


# A refusal of the cancellation itself: "не хочу отменять заказ", "отменять не надо".
CANCEL_NEGATION = (r'\bне\s+(?:(?:хочу|хотим|хотел\w*|надо|нужно|стоит|прошу|просил\w*|буду|будем|'
                   r'собираюсь|собираемся|планирую|пока|сейчас|нужно|давайте|будете)\s+){0,2}(?:от)?мен\w*'
                   r'|\bотмен\w*(?:\s+\w+){0,3}?\s+не\s+(?:надо|нужно|стоит|нуж\w*|хочу|хотим|будем|буду)\b')


def cancel_negated(text):
    return bool(re.search(CANCEL_NEGATION, normalized(text)))


def negated(text):
    return bool(re.search(NEGATION, normalized(text)))


def refers_back(text):
    return bool(re.search(REFERENCE, normalized(text)))


def claims_photo(text):
    return bool(re.search(r'(?:вот|покажу|отправляю|присылаю|прикрепил\w*).{0,35}(?:фото|картинк|изображ)|фото.{0,15}(?:ниже|прилага)', text.casefold()))
