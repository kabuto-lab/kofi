"""Deterministic dialogue intentions: selected products and real actions, not model promises."""
import re
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from .paradnaya_language import photo_intent, generic_photo_target, starts_with_drink, consultation_intent, no_photos, generic_consultation_target, cancel_negated
from .paradnaya_time import pickup_time, has_time_request, strip_time_expressions, TimeRequestError, _low, _relative, _with_period
from .paradnaya_state import _COLLECTIVE, _FOR, _TOGETHER
from . import paradnaya_estimate
from .paradnaya_wording import count_ru

ZONE=ZoneInfo('Europe/Moscow')
FLAVORS={'vanilla':r'ванил','caramel':r'карамел','salted_caramel':r'солен.{0,15}карамел','hazelnut':r'орех','coconut':r'кокос','chocolate':r'шоколад'}
FLAVOR_WORD=r'(?:кокос|карамел|ванил|шоколад|орех|солен\w*\s+карамел)'
FLAVOR_CUE=(r'сироп|\bс\s+'+FLAVOR_WORD+r'|\bкажд\w*\s+(?:по\s+)?'+FLAVOR_WORD+r'|\b(?:первому|второму|третьему)\s+'+FLAVOR_WORD+
            r'|\bа\s+с\s+'+FLAVOR_WORD)
YES={'да','давай','давайте','подтверждаю','все верно','отправить','согласен','согласна','оформляйте','оформляй'}

def norm(text):return re.sub(r'[^\w]+',' ',text.casefold().replace('ё','е')).strip()

# Consent is a whole short reply built only from these words; anything else is a new request.
_CONSENT={'да','давай','давайте','ок','окей','ok','okay','ага','угу','хорошо','конечно','подтверждаю',
          'подтверждаем','согласен','согласна','верно','точно','отлично','yes'}
_ORDER_ACT={'оформляйте','оформляй','оформите','оформи','оформить','оформляем','отправляйте','отправляй',
            'отправьте','отправь','заказывайте','подтвердите','подтвердить','бронируйте','бронируй',
            'забронируйте','забронировать','отправить'}
_CANCEL_ACT={'отмените','отмени','отменить','отменяйте','отменяй','отмена','отменяем','отменяю'}
_FILLER={'пожалуйста','спасибо','все','так','ну','тогда','уже','сразу','можно','можете','только','просто'}
# Acceptance of a concrete offer to add drinks; never consent to checkout or cancellation.
_ADD={'добавьте','добавь','добавляйте','добавим','добавить','беру','берем','возьму','возьмем','их','всех'}
_OBJECT={'заказ','заказа','заявку','заявка','бронь','его','ее','это','их','мой','мою','мне','на','столик','отмену'}
_DECLINE={'нет','не','передумал','передумала','стоп','пока','надо','нужно','рано','подожду','подождите',
          'погодите','позже','потом','отправлять','оформлять','отменять','спросил','спросила','спрашиваю',
          'интересуюсь','узнать','добавлять','я','для','информации'}

def ironic_consent(text):
    """irony or doubt that only looks like consent is never consent, in any case or punctuation: «да ну»,
    «ну да», «ну конечно», «ага, конечно», «да ладно», «конечно-конечно»; any «ну» beside a consent
    word; «да» with «ну» or «ладно» in one message. The caller asks again with the same button."""
    if not isinstance(text,str):return False
    words=norm(text).split()
    found=set(words)
    if not found&(_CONSENT|_ORDER_ACT|_CANCEL_ACT|_ADD|_BOTH_WORDS|{'ладно','заказываю','беру'}):return False
    return ('ну' in found or ('да' in found and 'ладно' in found) or {'ага','конечно'}<=found
            or words.count('конечно')>1)

def consent(text):
    """Return (True, kind) for a pure consent reply; kind is 'order', 'cancel' or None."""
    words=norm(text).split()
    if not words or len(words)>8 or {'не','нет'}&set(words):return None
    if ironic_consent(text):return None
    known=_CONSENT|_ORDER_ACT|_CANCEL_ACT|_FILLER|_OBJECT|_ADD
    if any(w not in known for w in words):return None
    bearing=set(words)&(_CONSENT|_ORDER_ACT|_CANCEL_ACT|_ADD)
    if not bearing:return None
    cancel=bool(set(words)&(_CANCEL_ACT|{'отмену'}))
    order=bool(set(words)&_ORDER_ACT) or (not cancel and bool(set(words)&{'заказ','заказа','заявку','заявка','бронь','столик'}))
    add=bool(set(words)&(_ADD-{'их','всех'}))
    if (order and cancel) or (add and (order or cancel)):return None
    return (True,'cancel' if cancel else 'order' if order else 'add' if add else None)

def declined(text):
    """A short refusal of the pending step ("Нет", "Не оформляйте пока", "Передумал")."""
    words=norm(text).split()
    if not words or len(words)>8:return False
    if not ({'нет','не','передумал','передумала','стоп'}&set(words)):return False
    return all(w in (_DECLINE|_CONSENT|_ORDER_ACT|_CANCEL_ACT|_FILLER|_OBJECT) for w in words)

def affirmative(text):
    return consent(text) is not None

# Closed consent is judged on the raw text BEFORE norm(): norm() silently drops
# every non-word character, so "Да❓"/"Да‽"/"Да🤔" would read as "Да". Besides
# word characters (checked against the closed lexicon by consent()) a closed
# reply may contain only whitespace and this whitelist. Anything else - any
# other punctuation (every question-mark variant, ';', ':', '-', brackets),
# emoji/symbols, zero-width/format characters, combining marks - is not a
# closed reply and goes the ordinary (non-committing) model path.
# Whitespace: ASCII space/tab/newline and Unicode space separators (Zs: NBSP,
# U+2000..U+200A, narrow/medium/ideographic). Zero-width/format characters
# (U+200B..U+200F, U+2060..U+2064, U+FEFF) are not whitespace here.
_CLOSED_FORM=re.compile('[\\w \t\n\r\u00a0\u2000-\u200a\u202f\u205f\u3000.,!\u2026]*')

def closed_form(text):
    return isinstance(text,str) and _CLOSED_FORM.fullmatch(text) is not None

def closed_consent(text):
    """The single gate for closed-lexicon consent that may commit a pending step."""
    return consent(text) if closed_form(text) else None

# a table request may wait beside the order. Its scoped side button.
SIDE_PREFIX='p:bookside:'
_TABLE_WORDS={'столик','столика','заявку','заявка','заявки','бронь','стол'}
_ORDER_WORDS={'заказ','заказа','напитки'}
_BOTH_WORDS={'оба','обе','обоих'}
_BOTH_LEXICON=(_CONSENT|_ORDER_ACT|_FILLER|_TABLE_WORDS|_ORDER_WORDS|_BOTH_WORDS|
               {'и','то','другое','вместе','тоже','отправляйте','передайте','передавайте','подтвердите','на'})

def both_steps(text):
    """A closed reply that explicitly names both waiting steps («оба», «и то и другое»,
    «да, и заказ, и столик»). Questions and anything else are not."""
    if not closed_form(text) or ironic_consent(text):return False
    words=norm(text).split()
    if not words or len(words)>10 or {'не','нет'}&set(words) or any(w not in _BOTH_LEXICON for w in words):return False
    found=set(words)
    return bool(found&_BOTH_WORDS or {'то','другое'}<=found or (found&_ORDER_WORDS and found&_TABLE_WORDS and 'и' in found))

def only_step(text):
    """«Только заказ», «Нет, только столик»: the answer that takes one of the two
    waiting steps and leaves the other. -> 'order', 'table' or None."""
    words=set(norm(text).split())
    if not closed_form(text) or 'только' not in words or ironic_consent(text) or words-(
            _CONSENT|_ORDER_ACT|_FILLER|_TABLE_WORDS|_ORDER_WORDS|{'нет','на','пока','сейчас','один','одну'}):return None
    table,order=bool(words&_TABLE_WORDS),bool(words&_ORDER_WORDS)
    return None if table==order else 'table' if table else 'order'

# the only details a table echo may carry (guests, clock, date, period). The text is read left to right; a
# number or a word no rule reads is not consent.
_COUNT_WORDS={w:n for n,ws in enumerate(('один одна одно одного одну','два две двух','три трех','четыре четырех','пять пяти',
    'шесть шести','семь семи','восемь восьми','девять девяти','десять десяти'),1) for w in ws.split()}
_PEOPLE_WORDS={**_COLLECTIVE,**_FOR,**_TOGETHER}
_MONTHS={w:n for n,w in enumerate('января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split(),1)}
_ECHO_DAYS={'сегодня':0,'завтра':1,'послезавтра':2}
_ECHO_REST=_CONSENT|_TABLE_WORDS|_FILLER|{'нас','будет','будем','на','для','к','ко','в','во','и','пожалуйста'}
_END=r'(?![\w:]|[.,]\d)'
_PERIOD_END=r'(?:\s+(?P<period>утра|дня|вечера|ночи))?'+_END
_NOUN=r'\s+(?:человек|человека|гость|гостя|гостей|персона|персону|персоны|персон)'+_END
_COUNT=r'(?P<count>\d{1,2}|'+'|'.join(_COUNT_WORDS)+')'
_ECHO_RULES=tuple((kind,re.compile(rule)) for kind,rule in (
    # «15.12», «15 декабря» are dates; «19.30», «20.00», «в 18.05» are clocks (as in paradnaya_time).
    ('date',r'(?:на\s+)?(?P<day>\d{1,2})\.(?P<month>0?[1-9]|1[0-2])(?:\.(?P<year>\d{4}|\d{2}))?'+_END),
    ('date',r'(?:на\s+)?(?P<day>\d{1,2})\s+(?P<month>'+'|'.join(_MONTHS)+')'+_END),
    ('day',r'(?:на\s+)?(?P<word>'+'|'.join(_ECHO_DAYS)+')'+_END),
    ('clock',r'(?:(?:в|к|ко|на)\s+)?(?P<hour>\d{1,2})[:.](?P<minute>\d{2})'+_PERIOD_END),
    ('clock',r'(?:в|к|ко)\s+(?P<hour>\d{1,2})[ ,]+(?P<minute>\d{2})'+_PERIOD_END),
    ('clock',r'(?:в|к|ко|на)\s+(?P<hour>\d{1,2})\s+(?:час|часа|часов|часам)'+_PERIOD_END),
    ('clock',r'(?:в|к|ко)\s+(?P<hour>\d{1,2})'+_PERIOD_END),
    ('party',r'(?P<people>'+'|'.join(_PEOPLE_WORDS)+')'+_END+'(?:'+_NOUN+')?'),
    ('party',_COUNT+_NOUN),
    ('party',r'(?:на|для|нас|нас\s+будет)\s+'+_COUNT+_END+'(?:'+_NOUN+r')?(?!\s+(?:столика|стола|заявки))'),
))

def booking_echo(text,guests,starts_at,now=None,shown_at=None):
    """«Да, на двоих через час» repeats the shown table request.

    A consent word first, then only that request's own details: EVERY guest
    count, clock, date and period the guest names must equal the shown request
    and nothing may stay unread. Otherwise it is not consent (model path).
    now: when the guest wrote it («сегодня»); shown_at: when the request was
    prepared, «через час» is the period counted from there in whole minutes."""
    if not isinstance(text,str) or ironic_consent(text):return False
    words=norm(text).split()
    if len(words)<2 or len(words)>16 or words[0] not in _CONSENT:return False
    now=now or datetime.now(ZONE)
    try:
        shown=datetime.fromisoformat(str(starts_at).replace('Z','+00:00')).astimezone(ZONE)
        base=datetime.fromisoformat(str(shown_at or now.isoformat()).replace('Z','+00:00'))
        ahead=-(-(shown-base).total_seconds()//60)
    except (TypeError,ValueError):return False
    def same(kind,match):
        if kind=='party':
            word=match.groupdict().get('people') or match['count']
            return guests==(_PEOPLE_WORDS.get(word) or _COUNT_WORDS.get(word) or int(word))
        if kind=='day':return shown.date()==now.astimezone(ZONE).date()+timedelta(days=_ECHO_DAYS[match['word']])
        part=match.groupdict()
        if kind=='date':
            return ((int(part['day']),_MONTHS.get(part['month']) or int(part['month']))==(shown.day,shown.month)
                    and part.get('year') in {None,str(shown.year),str(shown.year)[2:]})
        hour=int(part['hour'])
        if part['period']:hour=_with_period(hour,part['period']) if 1<=hour<=12 else -1
        return (hour,int(part.get('minute') or 0))==(shown.hour,shown.minute)
    low=_low(text);pos=0;named=[];rest=set()
    while True:
        pos+=len(low[pos:])-len(low[pos:].lstrip(' .,!\u2026'))
        if pos==len(low):break
        if low.startswith('через ',pos):
            try:found=_relative(low[pos:])
            except ValueError:return False
            if found is None or found[1][0]!=0 or found[0]!=ahead:return False
            named.append('period');pos+=found[1][1];continue
        kind,match=next(((k,m) for k,rule in _ECHO_RULES for m in [rule.match(low,pos)] if m),(None,None))
        if kind:
            if not same(kind,match):return False
            named.append(kind);pos=match.end();continue
        match=re.compile(r'\w+').match(low,pos)
        if match is None or match[0] not in _ECHO_REST:return False
        rest.add(match[0]);pos=match.end()
    # «двое и двое» is not two guests.
    if named.count('party')>1 and 'и' in rest:return False
    return bool(named) or bool(rest&_TABLE_WORDS)

# when a bare «да» may act on the live step (verified mode).
_DECORATION=re.compile(r'(?:\)+|👍[🏻-🏿]?)[)\s.!👍🏻-🏿]*$')

def undecorated(text):
    """«Да)», «Да 👍», «Да!)», «Да-да» -> the same closed form without its trailing
    decoration; any other text unchanged (a lone «👍» stays what it is)."""
    if not isinstance(text,str) or closed_form(text):return text
    plain=re.sub(r'(?i)\bда(?:-да)+\b','да',_DECORATION.sub('',text.strip())).strip()
    words=norm(plain).split()
    return plain if words and closed_form(plain) and (words[0] in _CONSENT or consent(plain) is not None or both_steps(plain) or ironic_consent(plain)) else text

def polite(text):
    """«Хорошо, спасибо», «Спасибо, всё хорошо», «Хорошо»: thanks, never a consent to a
    cancellation; to an order or table only right after the full step."""
    if consent(text) is None:return False
    bearing=set(norm(text).split())&(_CONSENT|_ORDER_ACT|_CANCEL_ACT|_ADD)-{'хорошо','отлично','их','всех'}
    return not bearing or ('спасибо' in norm(text).split() and not bearing-{'ок','окей','ok','okay','ага','угу'})

_QUESTION_MARKS='?？﹖⁇⁈⁉❓❔‽¿؟⸮︖'
_ASKS={'есть','где','какой','какая','какое','какие','сколько','когда','как','кто','что','чем','почему','зачем','куда','откуда','ли',
       'можно','подскажите','подскажете','расскажите','скажите','скажете','далеко','долго'}
_CHAT=_CONSENT|_ORDER_ACT|_CANCEL_ACT|_FILLER|_OBJECT|_TABLE_WORDS|_ORDER_WORDS|_BOTH_WORDS|{'понятно','ясно','понял','поняла','большое',
       'огромное','благодарю','здравствуйте','привет','добрый','доброе','день','вечер','утро','ладно','круто','класс','супер','здорово','и','то','другое','нас','будет','на'}
# The guest touches the step itself: a refusal, doubt or edit, in a question or not.
_STEP_EDIT=re.compile(r'\b(?:нет|остав\w*|передума\w*|помен\w*|измен\w*|замен\w*|исправ\w*|перен[ео]с\w*|сдвин\w*|убер\w*|убра\w*|удал\w*|'
    r'добав\w*|вместо|лучше|подожд\w*|погод\w*|стоп|отмен\w*|рано|раньше|поз(?:же|днее)|попозже|опозд\w*|задерж\w*|ошиб\w*|неправильн\w*|неверн\w*|'
    r'сомнева\w*|подума\w*|больше|меньше|плюс|ребен\w*|верн(?:и|ите)|не\s+(?:надо|нужн\w*|хоч\w*|хотим|буд\w*|отправл\w*|оформл\w*|так|то))\b')
_STEP_DETAIL=re.compile(r'\d|\b(?:'+'|'.join([*_PEOPLE_WORDS,*_COUNT_WORDS,*_MONTHS,*_ECHO_DAYS])+
    r'|полчаса|час\w*|минут\w*|утр\w*|вечер\w*|полдень|пол\w+(?:го|ого)|двойн\w*|персон\w*|гост\w*)\b')
_STEP_RECIPE=re.compile(r'\b(?:сироп|молок|овсян|кокос|миндал|сахар|холодн|горяч|тепл|льд|покрепче|ванил|карамел|шоколад|эспрессо|шот|кофеин)\w*')
_STEP_WISH={'можно','сделать','сделаете','сделайте','если','давайте','могу','можете','хочу'}
_FACT_WORDS=re.compile(r'\b(?:сколько\s+(?:будет|выйдет|получится)|сто[ия]т\w*|цен\w*|почем|работа\w*|открыт\w*|закрыва\w*|закрыт\w*|состав\w*|калори\w*|идти|ехать|метро|объем\w*|парков\w*|готов\w*)\b')

def number_said(text):
    return bool(_STEP_DETAIL.search(norm(text)))

def other_party(text,details):
    """The guest counted people differently from the shown table request."""
    shown=set(norm(details).split());words=norm(text).split()
    if any(w in _PEOPLE_WORDS and str(_PEOPLE_WORDS[w]) not in shown for w in words):return True
    return bool(re.search(r'\b(?:нас|человек\w*|гост\w*|персон\w*)\b',norm(text)) and any(
        (w.isdigit() or w in _COUNT_WORDS) and str(_COUNT_WORDS.get(w,w)) not in shown for w in words))

def step_remark(text,details=''):
    """Whether the guest spoke about the waiting step itself (refusal, doubt, edit,
    another count/time/recipe). A plain information question or thanks is not."""
    words=norm(text).split()
    if not words or consent(text) is not None:return False
    low=' '.join(words)
    if _STEP_EDIT.search(low):return True
    if any(m in text for m in _QUESTION_MARKS) or set(words)&_ASKS:
        if _FACT_WORDS.search(low) and not set(words)&(_STEP_WISH|set(_PEOPLE_WORDS)):return False
        return bool(_STEP_DETAIL.search(low) or (_STEP_RECIPE.search(low) and set(words)&_STEP_WISH))
    if set(words)&{'спасибо','благодарю'} and not _STEP_DETAIL.search(low) and not _STEP_RECIPE.search(low) and len(words)<5:return False
    # Words that only repeat what the step already shows are not an edit of it.
    shown=set(norm(details).split())
    return any(w not in _CHAT and w not in shown and str(_PEOPLE_WORDS.get(w) or _COUNT_WORDS.get(w)) not in shown for w in words)

# words that may stand beside a repetition of what the step already shows.
_SAME_WORDS=_TABLE_WORDS|_ORDER_WORDS|{'же','тоже','да','и','а','то','это','все','верно','правильно','так','самое','к','на','в','для','мне','нам','нас','будет',
    'там','туда','здесь','тут','у','вас','грибоедова','канал','канала','набережная','набережной','парадная','парадной','парадную'}
_HESITATION={'угу','ага','ну','может','быть','нет','лучше','все-таки','таки','тогда','пусть','давайте','хорошо','ладно'}

def same_choice(text,parts):
    """«угу, а может... нет, лучше вишнёвый» over an order of this one drink ends at what is shown: no
    table request beside it, the drink is named and nothing but hesitation stands around it."""
    order=parts.get('order') or ''
    # One plain drink: «лучше вишнёвый» may also drop a second drink, a recipe or a second cup.
    if len(parts)!=1 or '× 1 ' not in order or re.search(r'[;(]',order.split('Итого:')[0]):return False
    line=re.findall(r'[^\W\d_]+',_low(order.split('Итого:')[0].replace('Состав к подтверждению:','')))
    # «чай» is too short for the stems of same_as_shown.
    words=[w for w in re.findall(r'[^\W_]+(?:-[^\W_]+)*',_low(text)) if w not in _HESITATION and not (len(w)<4 and w in line)]
    stems={w[:4] for w in line if len(w)>3}
    return bool(words) and any(len(w)>3 and w[:4] in stems for w in words) and same_as_shown(' '.join(words),parts)

# «А кофеина в нём точно нет?» over a waiting order. «Нет» is the predicate of the ingredient here. A closed
# form: any other word, sentence, number or sign keeps the remark, and so does an ingredient that the drink of
# the order has or the menu says nothing about.
_ABSENT_IN={'кофеина':('эспрессо','кофе','матча','какао','шоколад','черный чай','зеленый чай'),'кофе':('эспрессо','кофе'),'молока':('молоко','сливки'),
    'лактозы':('молоко','сливки'),'сливок':('сливки',),'сахара':('сахар','сироп'),'сиропа':('сироп',),'какао':('какао','шоколад')}
_ABSENT_WHAT='(?P<what>'+'|'.join(_ABSENT_IN)+')'
_ABSENT_WHERE=r'(?:(?:в\s+(?:нем|ней|них|этом|составе|напитке|чае|лимонаде)|там|тут|здесь|точно|вообще|совсем|правда|же|ведь)\s+){0,3}'
_ABSENT_ASK=re.compile(r'(?:(?:а|и|ну|но|скажите|подскажите)\s+){0,2}'+_ABSENT_WHERE+_ABSENT_WHAT+r'\s+'+_ABSENT_WHERE+r'нет(?:\s+(?:точно|там|в\s+(?:нем|ней|составе)))?')

def absence_question(text,composition):
    """One plain question whether an ingredient is absent, and by the menu it is absent from
    every drink of the order: not an edit. composition: ingredients and recipe names in one list."""
    body=text.strip();made=_low(' '.join(composition))
    if not made or not body.endswith('?') or re.search(r'[.!;:\n—–?]',body[:-1]):return False
    asked=_ABSENT_ASK.fullmatch(' '.join(norm(body).split()))
    return bool(asked) and not any(x in made for x in _ABSENT_IN[asked['what']])

_WAIT=re.compile(r'\b(?:успе(?:ете|ешь|ют|ем|ваете|вают)|ждать|долго|быстро)\b')
_PERIOD_SAID=re.compile(r'\b(?:через|за)\s+(?:(?:\d+|'+'|'.join(_COUNT_WORDS)+r')\s+)?(?:минут\w*|час\w*|полчаса)\b|\b(?:через|за)\s+\d+(?=\s*(?:\w*успе|$))')

def same_as_shown(text,parts,now=None):
    """The guest only repeats what the waiting steps show: the same drink, time, date,
    number of guests or place («К 19:00 же», «Тоже капучино»). Anything else, «ещё»,
    another value or a number no rule reads, may be an edit. parts: {'order': details, 'table': details}."""
    low=' '.join(re.sub('['+_QUESTION_MARKS+']',' ',_low(text)).split());words=set(norm(text).split());now=now or datetime.now(ZONE)
    named=[k for k,row in (('table',_TABLE_WORDS),('order',_ORDER_WORDS)) if words&row and parts.get(k)]
    shown=[_low(v) for k,v in parts.items() if v and (not named or k in named)]
    facts=[{'clock':{(int(h),int(m)) for h,m in re.findall(r'\bв (\d\d):(\d\d)\b',x)},'date':{(int(d),int(m)) for d,m in re.findall(r'\b(\d\d)\.(\d\d)\b',x)},
            'party':{int(n) for n in re.findall(r'\b(\d+) гост',x)}} for x in shown]
    stems={w[:4] for x in shown for w in re.findall(r'[^\W\d_]{4,}',x)};pos=0;found=False
    while True:
        pos+=len(low[pos:])-len(low[pos:].lstrip(' .,!\u2026'))
        if pos==len(low):return found
        kind,match=next(((k,m) for k,rule in _ECHO_RULES for m in [rule.match(low,pos)] if m),(None,None))
        if kind:
            part=match.groupdict()
            if kind=='party':
                word=part.get('people') or match['count'];value=_PEOPLE_WORDS.get(word) or _COUNT_WORDS.get(word) or int(word)
            elif kind=='day':
                day=now.astimezone(ZONE).date()+timedelta(days=_ECHO_DAYS[match['word']]);kind='date';value=(day.day,day.month)
            elif kind=='date':value=(int(part['day']),_MONTHS.get(part['month']) or int(part['month']))
            else:
                hour=int(part['hour'])
                if part['period']:hour=_with_period(hour,part['period']) if 1<=hour<=12 else -1
                value=(hour,int(part.get('minute') or 0))
            known=[f[kind] for f in facts if f[kind]]
            if not known or any(value not in x for x in known):return False
            found=True;pos=match.end();continue
        match=re.compile(r'[^\W\d_]+').match(low,pos)
        if match is None:return False
        word=match[0]
        if word not in _SAME_WORDS:
            if len(word)<3 or word[:4] not in stems or word in _COUNT_WORDS:return False
        found=found or word not in _SAME_WORDS or word in {'там','туда','здесь','тут','грибоедова','парадная','парадной','парадную'};pos=match.end()

def wait_question(text,parts):
    """«Через 5 минут успеете?», «Долго ждать?»: how long it takes, not an edit. Another
    clock time, or a period beside a time the order already shows, may be one."""
    low=' '.join(norm(text).split())
    if not (any(m in text for m in _QUESTION_MARKS) or set(low.split())&_ASKS) or not _WAIT.search(low):return False
    if _STEP_EDIT.search(low) or _STEP_RECIPE.search(low) or set(low.split())&(_STEP_WISH|{'еще'}):return False
    rest=_PERIOD_SAID.sub(' ',low)
    return not _STEP_DETAIL.search(rest) and (rest==low or not any(re.search(r'\d\d:\d\d',v or '') for v in parts.values()))

def asked_before(text,earlier):
    """The question of this reply was already asked in one of the earlier ones."""
    stems=lambda x:{w[:5] for w in norm(x).split() if len(w)>3}
    asks=lambda x:[q for q in re.split(r'(?<=[.!?…])\s+|\n',x) if any(m in q for m in _QUESTION_MARKS)]
    before=[stems(q) for x in earlier for q in asks(x)]
    return any(len(now&old)>=max(2,.6*len(now)) for now in map(stems,asks(text)) for old in before)

_STEP_ASK={'order':({'заказ','предзаказ','заказа'},{'отправить','отправляем','отправим','отправляю','отправлять','оформить','оформляем','оформим',
                    'оформляю','оформлять','подтверждаете','подтвердить','передать','передаем'}),
           'table':({'заявку','заявка','заявки','столик','столика','бронь'},{'отправить','отправляем','отправим','отправляю','отправлять','оформить',
                    'оформляем','оформляю','подтверждаете','подтвердить','передать','передаем','оставить','оставляем','забронировать','бронируем'}),
           'cancel':({'заказ','заказа','заявку','заявки','столик','столика','бронь','брони','отмену'},{'отменить','отменяем','отменим','отменяю',
                    'отменять','подтверждаете','подтвердить'})}
_ASK_PLAIN={'все','верно','правильно','так','ли','его','ее','ваш','вашу','этот','эту','весь','кофейне','в','на','к','кофейню','сейчас','можно','я','мы','вы',
            'хотите','готовы','точно','пожалуйста','ну','и','да','проверьте','тогда','итак','сумму','итого','действительно','руб','рублей','человек','персон','персоны',*_MONTHS,*_ECHO_DAYS}

# An offer or a request without a question mark: «да» would answer it as well.
_OFFER_SAID=re.compile(r'\b(?:(?:уточните|подскажите|скажите)\b.*\b(?:ли|вам|вы|\w+[еи]м)|хотите|мо(?:гу|жем)\s+(?:\w+\s+)?'
    r'(?:помен|замен|сдел|добав|перен|измен|остав|предлож|убра|отмен|оформ)\w*)\b',re.I)

# «да» asked for in words («скажите «да», и поменяю», «если да, поменяю») is a question too, with or without a
# question mark.
_YES_SAID=re.compile(r'[«"„“]\s*да\s*[»"”“]|\b(?:если|скажите|скажете|скажи|напишите|напишете|ответьте|ответите|отвечайте|пишите|жду|достаточно|нужно|хватит|'
    r'подтвердите|просто|кивните|одно|одного)\b[^.!?…\n]{0,40}\bда\b|\bда\b\s*[,—–-]\s*и\s+(?:я\s+)?\w+[юу]\b|'
    r'\bесли\s+(?:вы\s+)?(?:согласн\w*|не\s+против|устро\w*|устраива\w*|ок)\b|\b(?:подтвердите|дайте\s+знать|только\s+скажите)\b',re.I)
_YES_PLAIN={'чтобы','если','напишите','ответьте','скажите','скажете','или','словом','слово','просто','одно','кнопкой','кнопку','нажмите','ниже','для',
    'подтверждения','готов','готова','заявка','вот','состав','отправки','отправке'}
_YES_VERBS={'подтвердите','отправлю','оформлю','передам','отправить','передать'}
# «Чем ещё помочь?» asks nothing that «да» could answer.
_HELP_SAID=re.compile(r'(?:^|(?<=[.!?…\n)])|(?<=[.!?…)] ))[^.!?…\n]{0,25}\b(?:чем|что)\s+(?:(?:я|вам|ещё|еще|могу|можем|смогу)\s+){0,4}(?:помочь|подсказать|быть\s+полезн\w*)\s*\?+(?: Могу подсказать с выбором напитка\.)?',re.I|re.M)
_WHAT={'чем','что','чего','какой','какая','какое','какие','каком','какую','каким','сколько','скольки','когда','где','куда','откуда','кто','кому','как','почему','зачем'}
_BEFORE_WHAT={'а','и','но','хорошо','ну','тогда','на','к','ко','в','во','до','с','со','по','для','из','от','о','об','подскажите','уточните','скажите','пожалуйста','вам','да','конечно'}

def without_help(text):
    return re.sub(r'\n{3,}','\n\n',re.sub(r'[ \t]+\n','\n',_HELP_SAID.sub('',text))).strip()

def open_question(sentence):
    """«На какое время?», «С карамелью или ванилью?»: «да» is no answer to it."""
    words=norm(sentence).split()
    while words and words[0] in _BEFORE_WHAT:words=words[1:]
    return bool(words) and (words[0] in _WHAT or 'или' in words)

_OFFER_ASKED=re.compile(r'корзин|рецепт|^\s*добавить\s+эт',re.I)

def offer_question_only(text):
    """(found, text): the reply of an offer with the one question «да» acts on (the
    code's own, the last one); every other question is dropped."""
    lines=[re.split(r'(?<=[.!?…])\s+',line) for line in text.split('\n')]
    asks=[(i,j) for i,row in enumerate(lines) for j,x in enumerate(row) if any(m in x for m in _QUESTION_MARKS)]
    kept=next((x for x in reversed(asks) if _OFFER_ASKED.search(lines[x[0]][x[1]])),None)
    drop=set(asks)-{kept}|{(i,j) for i,row in enumerate(lines) for j,x in enumerate(row) if (i,j)!=kept and _YES_SAID.search(x)}
    out=[' '.join(x for j,x in enumerate(row) if (i,j) not in drop) for i,row in enumerate(lines)]
    out=[x for i,x in enumerate(out) if x.strip() or not any(a==i for a,_ in drop)]
    return kept is not None,re.sub(r'\n{3,}','\n\n','\n'.join(out)).strip()

def step_questions(text,kinds,details,offers=False):
    """(foreign, rest): the first question of a reply that asks for something other
    than the confirmation of the live step with its own details (None when «да» can
    only mean that step), and the reply without its confirmation questions.
    ``offers``: a spoken offer («Могу сделать на овсяном») counts as a question too."""
    objects=set().union(*(_STEP_ASK[k][0] for k in kinds));verbs=set().union(*(_STEP_ASK[k][1] for k in kinds))
    shown=norm(details).split();stems={w[:4] for w in shown if len(w)>3};foreign=None;lines=[]
    def confirms(sentence,yes=False):
        words=norm(sentence).split();said=set(words);more=set()
        if yes:more=_YES_PLAIN|({'подтвердите','отменю'} if 'отменить' in verbs else _YES_VERBS)
        return bool(said&(verbs|more-_YES_PLAIN) or said&{'верно','правильно'} or said=={'все','так'}) and all(
            w in objects|verbs|_ASK_PLAIN|more or w in shown or str(_PEOPLE_WORDS.get(w) or _COUNT_WORDS.get(w)) in shown
            or (len(w)>4 and w[:4] in stems) for w in words)
    for line in text.split('\n'):
        kept=[]
        for sentence in re.split(r'(?<=[.!?…])\s+',line):
            if any(m in sentence for m in _QUESTION_MARKS):
                if confirms(sentence):continue
                foreign=foreign or sentence
            elif _YES_SAID.search(sentence):
                if confirms(sentence,True):continue
                foreign=foreign or sentence
            elif offers and _OFFER_SAID.search(sentence) and not re.search(r'(?i)\bесли\s+(?!хотите)',sentence):
                foreign=foreign or sentence
            kept.append(sentence)
        if kept or not line.strip():lines.append(' '.join(kept))
    return foreign,re.sub(r'\n{3,}','\n\n','\n'.join(lines)).strip()

class Dialogue:
    def __init__(self,operator):self.op=operator
    def step_details(self,c,kind,key):
        """Every detail of the live step from its stored record, never from prose."""
        store=self.op.store
        if kind=='checkout_quote':
            from .paradnaya_render import _quote_summary
            return _quote_summary(self.op,c,key)
        if kind=='booking_quote':return self.booking_text(c,key,question=False)
        table=kind=='cancel_booking_quote'
        row=store.db.execute('SELECT '+('booking_id' if table else 'order_id')+' AS id FROM '+
            ('booking_cancellations' if table else 'customer_cancellations')+' WHERE token=? AND customer_id=?',(key,store._customer(c))).fetchone()
        if row is None:return ''
        if table:
            b=store.get_booking(c,row['id'])
            when=datetime.fromisoformat(b['starts_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
            return f'Заявка на столик №{b["id"]}: {count_ru(b["guests"],"гость")}, {when}.'
        order=store.get_order(c,row['id'])
        return f'Заказ №{order["id"]}: '+'; '.join(self.op.line_text(x) for x in order['lines'])+f'. Итого: {order["total_rub"]} ₽.'
    def state(self,c):return self.op.store.get_session(c)
    def save(self,c,s):return self.op.store.save_session(c,s,expected_version=s['version'])
    def chosen(self,s):
        if len(s.get('presented_codes',[]))>1:return None
        return s.get('focus_code') or (s['cart'][-1]['code'] if s['cart'] else None)
    def focus(self,c,code):
        s=self.state(c);s['focus_code']=code;s['presented_codes']=[code];self.save(c,s)
    def line(self,s,code):
        return next((x for x in reversed(s['cart']) if x['code']==code),None) or self.op.catalog.price_line(code)
    def details(self,c,codes,ingredients=False,photos=True):
        s=self.state(c);codes=codes[:3]
        s['presented_codes']=codes;self.save(c,s)
        return self.op.drink_details([self.line(s,code) for code in codes],photos=photos,ingredients=ingredients)
    def modifiers(self,text,base=None):
        low=norm(text);mods=list(base or [])
        if re.search(r'овсян',low):mods=[x for x in mods if x!='oat_milk']+['oat_milk']
        if re.search(r'дополнител\w*\s+(?:эспрессо|шот)|еще\s+(?:шот|эспрессо)',low):mods.append('extra_espresso')
        if 'без сироп' in low:mods=[x for x in mods if not x.startswith('syrup:')]+['no_syrup']
        if re.search(r'без (?:добавления |добавленного )?сахар',low):mods=[x for x in mods if not x.startswith('syrup:')]+['no_added_sugar']
        if re.search(r'\bтепл\w*|не горяч',low):mods.append('warm')
        if re.search(FLAVOR_CUE,low) and 'без сироп' not in low:
            # "не с карамелью, а с ванилью": the negated flavour is dropped before scanning.
            positive=re.sub(r'\bне\s+(?:с\s+)?\w+',' ',low)
            segment=re.split(r'\bс\s+',positive,maxsplit=1)[-1]
            flavors=[x.split(':',1)[1] for x in paradnaya_estimate._flavors(segment)]
            if flavors:
                mods=[x for x in mods if x not in {'no_syrup','no_added_sugar'}]
                mods += ['syrup:'+flavor for flavor in flavors]
        return sorted(set(mods))
    def edit_modifiers(self,text,base):
        """Change flavours of one existing line: replace, remove or add — never only accumulate."""
        low=norm(text);mods=list(base or [])
        flavours=lambda part:paradnaya_estimate._flavors(part)
        swap=re.search(r'(?:замен\w*|поменя\w*)\s+(.+?)\s+на\s+(.+)',low)
        if swap and (flavours(swap[1]) or flavours(swap[2])):
            old,new=flavours(swap[1]),flavours(swap[2])
            mods=[x for x in mods if x not in old]+new
            if new:mods=[x for x in mods if x not in {'no_syrup','no_added_sugar'}]
            return sorted(set(mods))
        if re.search(r'\b(?:убер\w*|убрат\w*|удал\w*|без|уберите)\b',low):
            gone=[x for x in flavours(re.sub(r'\bбез\s+сироп\w*',' ',low))]
            if gone:return sorted(x for x in mods if x not in gone)
        positive=re.sub(r'\bне\s+(?:с\s+)?\w+',' ',low)
        added=flavours(positive)
        if added and not re.search(r'\bбез\s+сироп',low):
            return sorted(set([x for x in mods if x not in {'no_syrup','no_added_sugar'}]+added))
        return self.modifiers(text,base)
    def quantity(self,text):
        words=paradnaya_estimate.CARDINAL
        number=r'(?:\d+|'+'|'.join(sorted(words,key=len,reverse=True))+r')'
        text=re.sub(number+r'\s+(?:порци\w*\s+)?сироп\w*',' ',strip_time_expressions(text),flags=re.I)
        low=norm(text)
        for word,value in words.items():
            if re.search(r'\b'+word+r'\b',low):return value
        clean=re.sub(r'\b\d{1,2}[./]\d{1,2}(?:[./]\d{4})?\b','',text)
        clean=re.sub(r'\b\d{1,2}:\d{2}\b','',clean)
        clean=norm(clean)
        clean=re.sub(r'\b\d+\s*(?:мл|ml|руб|р)\b','',clean)
        clean=re.sub(r'\b(?:к|в|на)\s*\d+','',clean)
        clean=re.sub(r'\bd\d{2}\b','',clean)
        number=re.search(r'\b(\d+)\b',clean)
        return int(number[1]) if number else 1
    def apply_time(self,c,text,when,codes=(),target=None):
        """Arrival is a notice; only an unsubmitted cart gets a pickup schedule."""
        s=self.state(c);low=norm(text)
        orders=[o for o in self.op.store.list_orders(c) if o['status'] in {'pending','accepted','preparing','ready'}]
        bookings=[b for b in self.op.store.list_bookings(c) if b['status'] in {'pending','accepted'}]
        pickup=target=='pickup' or bool(re.search(r'забер|самовывоз|напит|кофе|заказ',low)) or bool(codes)
        table=target=='booking' or bool(re.search(r'столик|бронь|заявк',low))
        # the bot never asks where the guest will get the drinks; with an unsubmitted cart a bare time is the
        # drinks' ready time, a table booking changes only on explicit words.
        # KOFE_REPLY_MODE=code/enforce/legacy keep the baseline question (rollback).
        verified=getattr(self.op,'_verified',None)
        if s['cart'] and bookings and not pickup and not table and not (callable(verified) and verified()):
            s['pending_time_target']=when;self.save(c,s)
            return self.op.result('К этому времени хотите забрать напитки или прийти к столику?')
        s.pop('pending_time_target',None)
        stamp=datetime.fromisoformat(when).astimezone(ZONE).strftime('%d.%m в %H:%M')
        if bookings and (table or (not s['cart'] and not pickup and not orders)):
            booking=next((b for b in bookings if b['id']==s.get('last_booking_id')),bookings[0])
            s['arrival_notice']={'kind':'booking','id':booking['id'],'at':when};self.save(c,s)
            return self.op.result('Желаемое время вашего прихода: '+stamp+' по Петербургу.\n'+self.booking_result(booking)['text']+'\nВремя самой заявки не изменено; перенос подтверждает кофейня.')
        if orders and not s['cart']:
            order=next((o for o in orders if o['id']==s.get('last_order_id')),orders[0])
            s['arrival_notice']={'kind':'order','id':order['id'],'at':when};self.save(c,s)
            return self.op.result('Желаемое время вашего прихода: '+stamp+' по Петербургу.\n'+self.op._order_result(order)['text']+'\nЕсли задержитесь больше чем на 10 минут, напиток может остыть. Бариста сможет подогреть его; новую порцию при опоздании не готовим.')
        s['requested_pickup_at']=when;self.save(c,s)
        if codes:return None
        # «самовывоз» only after the guest's own takeaway words.
        if s['cart']:return self.op._cart(c,'Желаемое время самовывоза сохранено:' if self.op._wording_visit(s)=='takeaway' else 'Желаемое время сохранено:')
        return self.op.result('Время предзаказа сохранила: '+stamp+' по Петербургу. Какой напиток приготовить?')
    def booking(self,c,text,begin=False):
        s=self.state(c);form=dict(s.get('booking_form') or {})
        if form:
            self.op.store.invalidate_booking_quotes(c)
            s.pop('booking_key',None)
        low=norm(text)
        guests=re.search(r'(?:на|для)\s*(\d+)(?![\d:./])\b(?:\s*(?:чел\w*|гост\w*|персон\w*))?',text.casefold())
        # Do not interpret 'на 18:30' as guests.
        if guests:form['guests']=int(guests[1])
        if re.fullmatch(r'\d+',low) and not form.get('guests'):form['guests']=int(low)
        time_text=text
        if form.get('day') and not re.search(r'завтра|сегодня|через|\b\d{1,2}[./]\d{1,2}\b',text.casefold()):
            if re.fullmatch(r'\d{1,2}:\d{2}',text.strip()):time_text=form['day']+' в '+text
            elif has_time_request(text):time_text=form['day']+' '+text
        when=pickup_time(time_text)
        day=re.search(r'\b(?:завтра|сегодня)\b|\b\d{1,2}[./]\d{1,2}(?:[./]\d{4})?\b',text.casefold())
        if when is None and day:
            form['day']=day[0]
            if form.get('starts_at'):
                # A date correction keeps the time already explicitly chosen.
                clock=datetime.fromisoformat(form['starts_at']).astimezone(ZONE).strftime('%H:%M')
                when=pickup_time(day[0]+' в '+clock)
        if when:form['starts_at']=when
        if not form.get('starts_at') and 'завтра' in low:form['day']='завтра'
        if not form.get('starts_at') and 'сегодня' in low:form['day']='сегодня'
        if not form.get('starts_at'):
            date_text=re.search(r'\b\d{1,2}[./]\d{1,2}(?:[./]\d{4})?\b',text)
            if date_text:form['day']=date_text[0]
        if not form.get('guests') and re.search(r'двоих|двух',low):form['guests']=2
        if form.get('guests') and not 1<=form['guests']<=20:return self.op.result('На сколько гостей нужна заявка? Можно указать от 1 до 20; наличие мест подтвердит кофейня.')
        s['booking_form']=form;self.save(c,s)
        if not form.get('guests'):return self.op.result('На сколько гостей нужна заявка на столик?')
        if not form.get('starts_at'):return self.op.result('На какую дату и время нужен столик? Например: «завтра в 18:30».')
        if getattr(self.op,'semantic_guards','enforce')=='observe':
            key=self.op.store.prepare_booking(c,form['guests'],form['starts_at'],form.get('notes',''),force_new=True)
        else:key=self.op.store.prepare_booking(c,form['guests'],form['starts_at'],form.get('notes',''))
        s=self.state(c);s['booking_key']=key;s['last_action']='booking_quote'
        question=self.op._variant(c,s,'table_request_q','Отправить заявку?') if hasattr(self.op,'_variant') else 'Отправить заявку?'
        self.save(c,s)
        when=datetime.fromisoformat(form['starts_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
        confirm='' if 'Наличие места' in question else ' Наличие места подтвердит кофейня.'
        return self.op.result(f'Заявка на столик: {count_ru(form["guests"],"гость")}, {when}, по Петербургу. Адрес: наб. канала Грибоедова, 106.{confirm} {question}',[[{'text':'Подтвердить заявку','callback_data':'p:bookconfirm:'+key}]])
    def booking_result(self,b,staff=False):
        when=datetime.fromisoformat(b['starts_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
        status={'pending':'Ожидает подтверждения кофейней','accepted':'Подтверждена кофейней','issued':'Завершена','cancelled':'Отменена'}.get(b['status'],b['status'])
        rows=[[{'text':'Обновить статус заявки','callback_data':f'p:booking:{b["id"]}'}]]
        if staff:
            transitions={'pending':[('Подтвердить столик','accepted'),('Отклонить','cancelled')],'accepted':[('Завершить','issued'),('Отменить','cancelled')]}
            rows=[[{'text':label,'callback_data':f'p:staffbooking:{b["id"]}:{value}'} for label,value in transitions.get(b['status'],[])]]
            rows=[row for row in rows if row]
        return self.op.result(f'Заявка на столик №{b["id"]}. Гостей: {b["guests"]}. Время: {when}, по Петербургу. Статус: {status}.',rows)
    def cancel(self,c,text):
        active=[o for o in self.op.store.list_orders(c) if o['status'] in {'pending','accepted'}]
        number=re.search(r'(?:№|заказ\w*\s+)(\d+)',text.casefold())
        if number:active=[o for o in active if o['id']==int(number[1])]
        if not active:return self.op.result('У вас нет заказа, доступного для отмены. Зарегистрированные заказы — /orders; текущая корзина — /cart.')
        if len(active)>1:
            s=self.state(c);s['cancel_selection']={'kind':'order','ids':[o['id'] for o in active]};self.save(c,s)
            return self.op.result('Какой заказ отменить? Напишите его номер: '+', '.join('№'+str(o['id']) for o in active)+'.')
        order=active[0]
        try:key=self.op.store.prepare_customer_cancel(c,order['id'],policy='within_5_minutes')
        except ValueError:return self.op.result('Самостоятельная отмена доступна в первые 5 минут после оформления, пока заказ не начали готовить. Сейчас отменить его автоматически нельзя.')
        s=self.state(c);s['cancel_key']=key;s['last_action']='cancel_quote';self.save(c,s)
        return self.op.result(f'Отменить весь заказ №{order["id"]}?',[[{'text':'Да, отменить заказ','callback_data':'p:cancel:'+key}]])
    def cancel_booking(self,c,text):
        bookings=[b for b in self.op.store.list_bookings(c) if b['status'] in {'pending','accepted'}]
        number=re.search(r'(?:№|заявк\w*\s+|бронь\s+)(\d+)',text.casefold())
        if number:bookings=[b for b in bookings if b['id']==int(number[1])]
        if not bookings:return self.op.result('У вас нет заявки на столик, доступной для отмены. Ваши заявки — /bookings.')
        if len(bookings)>1:
            s=self.state(c);s['cancel_selection']={'kind':'booking','ids':[b['id'] for b in bookings]};self.save(c,s)
            return self.op.result('Уточните номер заявки на столик: '+', '.join('№'+str(b['id']) for b in bookings)+'.')
        try:key=self.op.store.prepare_booking_cancel(c,bookings[0]['id'],policy='within_5_minutes')
        except ValueError:return self.op.result('Самостоятельная отмена заявки доступна в первые 5 минут после её оформления.')
        state=self.state(c);state['cancel_booking_key']=key;state['last_action']='cancel_booking_quote';self.save(c,state)
        return self.op.result(f'Отменить заявку на столик №{bookings[0]["id"]}?',[[{'text':'Да, отменить заявку','callback_data':'p:bookcancel:'+key}]])
    def _booking_row(self,c,key):
        """The active, unconsumed table quote of this customer, else None."""
        store=self.op.store
        try:
            return store.db.execute('SELECT guests,starts_at,created_at FROM booking_quotes WHERE token=? AND customer_id=? '
                                    'AND active=1 AND consumed_at IS NULL',(key,store._customer(c))).fetchone()
        except Exception:return None
    def _echo(self,text,row):
        """Whether the guest's text repeats exactly the shown table request."""
        return row is not None and booking_echo(text,row['guests'],row['starts_at'],
            now=datetime.fromtimestamp(self.op._written_at(),ZONE),shown_at=row['created_at'])
    def answers_both(self,c,text,s):
        """«Оба» or a table echo while the order and the table request wait."""
        side=self.side_booking(c,s) if self._live_checkout(s) else None
        return side is not None and (both_steps(text) or self._echo(text,self._booking_row(c,side['payload']['booking_key'])))
    def side_booking(self,c,s=None,*,delivered=False):
        """The table request waiting beside the order, while its quote is live."""
        from .paradnaya_state import side_action
        s=s if s is not None else self.state(c)
        row=side_action(s,'booking_quote',delivered=delivered)
        key=(row or {}).get('payload',{}).get('booking_key')
        if not row or not key or s.get('booking_key')!=key or self._booking_row(c,key) is None:return None
        return row
    def booking_text(self,c,key,*,question=True):
        row=self._booking_row(c,key)
        if row is None:return ''
        when=datetime.fromisoformat(row['starts_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
        text=f'Заявка на столик: {count_ru(row["guests"],"гость")}, {when}, по Петербургу. Наличие места подтвердит кофейня.'
        return text+(' Передать заявку на столик в кофейню?' if question else '')
    @staticmethod
    def _join(result,text,rows=()):
        result=dict(result)
        result['text']='\n\n'.join(x for x in (result.get('text',''),text) if x)
        if rows:
            markup=dict(result.get('reply_markup') or {})
            markup['inline_keyboard']=list(markup.get('inline_keyboard') or [])+[list(r) for r in rows]
            result['reply_markup']=markup
        return result
    @staticmethod
    def _datas(result):
        return [b.get('callback_data','') for row in (result.get('reply_markup') or {}).get('inline_keyboard',[]) for b in row]
    def _live_checkout(self,s):
        from .paradnaya_executor import _live_checkout
        return _live_checkout(s)
    def table_beside_order(self,c):
        """Both waiting steps, each with its own scoped button (no commit)."""
        s=self.state(c);side=self.side_booking(c,s);op=self.op
        if side is None:return op.result('Заявку на столик пока не отправляю: сначала уточним детали.')
        text=self.booking_text(c,side['payload']['booking_key'])
        rows=[[{'text':'Подтвердить заявку','callback_data':SIDE_PREFIX+side['id']}]]
        if self._live_checkout(s):
            from .paradnaya_render import _cart_phrase
            phrase=_cart_phrase(op,s['cart'])
            text+='\n\nЗаказ напитков'+(' ('+phrase+')' if phrase else '')+' тоже ждёт подтверждения — у каждого своя кнопка.'
            rows.append([{'text':'Подтвердить заказ','callback_data':'p:confirm:'+s['quote_key']}])
        return op.result(text,rows)
    def table_followup(self,c,text,result):
        """After a model turn: a side table request stays reachable (verified).

        Beside the shown order it gets its block and button when the guest
        asks about the table or the send summary is shown again; without a
        live order quote it becomes the ordinary table step."""
        from .paradnaya_state import side_action,drop_side,propose_side
        s=self.state(c);row=side_action(s,'booking_quote')
        if row is None:return result
        key=row['payload'].get('booking_key')
        if self.side_booking(c,s) is None:
            self.save(c,drop_side(s,'booking_quote'));return result
        datas=self._datas(result)
        if any(d.startswith((SIDE_PREFIX,'p:bookconfirm:')) for d in datas):return result
        op=self.op
        if self._live_checkout(s):
            asked=bool(set(norm(text).split())&_TABLE_WORDS) if isinstance(text,str) else False
            kept=op._trace.get('booking_side') if isinstance(getattr(op,'_trace',None),dict) else None
            if not (asked or kept or any(d.startswith('p:confirm:') for d in datas)):return result
            s=propose_side(s,'booking_quote',{'booking_key':key});self.save(c,s)
            row=side_action(s,'booking_quote')
            block=self.booking_text(c,key,question=bool(asked or kept)) if (asked or kept) else \
                'Заявка на столик тоже ждёт подтверждения: '+self.booking_text(c,key,question=False)[len('Заявка на столик: '):]
            return self._join(result,block,[[{'text':'Подтвердить заявку','callback_data':SIDE_PREFIX+row['id']}]])
        if s.get('last_action') in {'quote','cancel_quote','booking_quote','cancel_booking_quote','offer_add','offer_recipe'}:return result
        s=drop_side(s,'booking_quote');s['last_action']='booking_quote';self.save(c,s)
        return self._join(result,self.booking_text(c,key),[[{'text':'Подтвердить заявку','callback_data':'p:bookconfirm:'+key}]])
    def commit_side(self,c,action_id):
        """Register the side table request by its own delivered consent.
        -> (booking or None, result on failure). The order quote is kept."""
        from .paradnaya_state import promote_side,restore_primary
        # Like the order button: where the adapter checks delivery (Telegram),
        # the side step must have been delivered; a direct call has no receipt.
        op=self.op;s=self.state(c);row=self.side_booking(c,s,delivered=getattr(op,'delivery_guard',None) is not None)
        if row is None or row['id']!=action_id:
            return None,op.result('Эта кнопка устарела. Попросите показать заявку на столик ещё раз.')
        promoted,previous=promote_side(s,action_id)
        self.save(c,promoted)
        try:booking=op.store.create_booking(c,row['payload']['booking_key'])
        except (ValueError,KeyError):
            s=self.state(c);s['dialogue_state']['pending_action']=None
            self.save(c,restore_primary(s,previous))
            return None,op.result('Подтверждение заявки недоступно. Попросите показать заявку на столик ещё раз.')
        s=restore_primary(self.state(c),previous)
        s.pop('booking_form',None);s.pop('booking_key',None);s.pop('booking_parallel',None);s['last_booking_id']=booking['id']
        primary=s.get('dialogue_state',{}).get('pending_action')
        order=(isinstance(primary,dict) and primary.get('kind')=='checkout_quote' and s.get('quote_key')
               and (primary.get('payload') or {}).get('quote_key')==s['quote_key'])
        s['last_action']='quote' if order else 'booking'
        self.save(c,s)
        op._trace['effects'].append('booking:'+str(booking['id']))
        return booking,None
    def _side_then_order(self,c,action_id):
        booking,failed=self.commit_side(c,action_id)
        if booking is None:return failed
        result=self.booking_result(booking);s=self.state(c)
        if self._live_checkout(s):
            try:
                order=self.op._cart(c,'Заказ напитков ещё ждёт подтверждения:',quote=True,prepared_key=s['quote_key'])
                result=self._join(result,order['text'],(order.get('reply_markup') or {}).get('inline_keyboard',[]))
            except (ValueError,KeyError,TypeError):pass
        return result
    def _order_then_side(self,c,key):
        """Register the order by its own consent; the side table request then
        becomes the ordinary step with its own button."""
        op=self.op;result=op._confirm(c,key);s=self.state(c)
        side=self.side_booking(c,s)
        if side is None or s.get('last_action')!='order':return result
        from .paradnaya_state import drop_side
        booking_key=side['payload']['booking_key']
        s=drop_side(s,'booking_quote');s['last_action']='booking_quote';s['booking_key']=booking_key;self.save(c,s)
        return self._join(result,'Заявка на столик ещё ждёт подтверждения. '+self.booking_text(c,booking_key),
                          [[{'text':'Подтвердить заявку','callback_data':'p:bookconfirm:'+booking_key}]])
    def _which_step(self,c,s,side):
        """both steps with their details and ONE closed question; «Да» answers it."""
        from .paradnaya_state import propose_side
        op=self.op
        self.save(c,propose_side(s,'booking_quote',side['payload']))
        op._set_step_mode(c,'again',call='both')
        text=('Ждут подтверждения два шага.\n\n'+self.step_details(c,'checkout_quote',s['quote_key'])+'\n\n'+
              self.booking_text(c,side['payload']['booking_key'],question=False)+
              '\n\nОтправить и заказ, и заявку на столик? Можно ответить «да» или «оба», «только заказ», «только столик».')
        op._trace['effects'].append('consent:which')
        return op.result(text,[[{'text':'Отправить заказ','callback_data':'p:confirm:'+s['quote_key']}],
                               [{'text':'Передать заявку','callback_data':SIDE_PREFIX+side['id']}]])
    def _one_of_two(self,c,s,side,only):
        """«Только заказ» / «Только столик»: that step alone; the other is withdrawn."""
        from .paradnaya_state import drop_side
        op=self.op
        if only=='order':
            result=op._confirm(c,s['quote_key']);s=self.state(c)
            if s.get('last_action')!='order':return result
            self.save(c,drop_side(s,'booking_quote'))
            return self._join(result,'Заявку на столик не отправляю.')
        booking,failed=self.commit_side(c,side['id'])
        if booking is None:return failed
        op.store.invalidate_confirmation(c);s=self.state(c);s['last_action']='booking';self.save(c,s)
        return self._join(self.booking_result(booking),'Заказ напитков не отправляю. Корзина сохранена.')
    def _pending_two(self,c,text):
        """«Да» while the order AND the table request wait: never a guess. It means the one question of the
        last reply; after two questions it is asked as one closed question about both."""
        s=self.state(c)
        if not self._live_checkout(s):return None
        side=self.side_booking(c,s)
        if side is None:return None
        op=self.op;words=set(norm(text).split());call=op._step_call(s,side)
        stale='Подтверждение устарело. Попросите показать его ещё раз.'
        only=only_step(text) if call=='both' else None
        if only:return op.result(stale) if not op._delivery_ready(c,'quote') else op.consent_gate(c) or self._one_of_two(c,s,side,only)
        if declined(text):
            from .paradnaya_state import drop_side
            op._revoke_pending(c)
            self.save(c,drop_side(self.state(c),'booking_quote'))
            return op.result('Хорошо, не отправляю ни заказ, ни заявку на столик. Корзина сохранена.')
        yes=closed_consent(text);table=bool(words&_TABLE_WORDS);order=bool(words&_ORDER_WORDS)
        plain=yes is not None and yes[1] in (None,'order') and not table and not order
        if both_steps(text) or (plain and call=='both'):
            # «оба» is not in the closed lexicon the caller pre-checks: the
            # shown order step must still be the visible one (Telegram guard).
            if not op._delivery_ready(c,'quote'):return op.result(stale)
            # written after BOTH steps were delivered.
            gate=op.consent_gate(c)
            if gate is not None:return gate
            booking,failed=self.commit_side(c,side['id'])
            if booking is None:return failed
            order=op._confirm(c,s['quote_key'])
            return self._join(order,self.booking_result(booking)['text'],
                              (self.booking_result(booking).get('reply_markup') or {}).get('inline_keyboard',[]))
        if self._echo(text,self._booking_row(c,side['payload']['booking_key'])):
            if not op._delivery_ready(c,'quote'):return op.result(stale)
            return op.consent_gate(c) or self._side_then_order(c,side['id'])
        if yes is None:return None
        if yes[1]=='cancel' or (yes[1]=='add' and call):return None
        if plain and call:table,order=call=='table',call=='order'
        if (table or order) and not op._delivery_ready(c,'quote'):return op.result(stale)
        if table and not order:return op.consent_gate(c) or self._side_then_order(c,side['id'])
        if order and not table:return op.consent_gate(c) or self._order_then_side(c,s['quote_key'])
        return self._which_step(c,s,side)
    def _pending_table_cart(self,c,text,s):
        """The table request is the step, but an unsent cart was shown beside it."""
        op=self.op;key=s.get('booking_key')
        from .paradnaya_render import _verified_mode
        if not _verified_mode(op):return None
        if self._echo(text,self._booking_row(c,key) if key else None):
            if not op._delivery_ready(c,'booking_quote'):return op.result('Подтверждение устарело. Попросите показать его ещё раз.')
            # the echo is consent only after the request was delivered.
            return op.consent_gate(c) or self.callback(c,'p:bookconfirm:'+key)
        yes=closed_consent(text)
        if yes is None or yes[1]=='cancel' or not s.get('cart') or not s.get('booking_parallel'):return None
        words=set(norm(text).split())
        if words&_TABLE_WORDS:return None
        from .paradnaya_render import _cart_phrase
        phrase=_cart_phrase(op,s['cart'])
        return op.result('Что сейчас отправить: заявку на столик или заказ напитков'+(' ('+phrase+')' if phrase else '')+'?',
                         [[{'text':'Передать заявку','callback_data':'p:bookconfirm:'+key}],
                          [{'text':'Сводка заказа','callback_data':'p:checkout'}]])
    def pending(self,c,text):
        """Resolve consent/refusal for the step the customer is confirming right now."""
        two=self._pending_two(c,text)
        if two is not None:return two
        state=self.state(c)
        if state.get('last_action')=='booking_quote' and state.get('booking_key'):
            mixed=self._pending_table_cart(c,text,state)
            if mixed is not None:return mixed
        yes=closed_consent(text);no=declined(text)
        if yes is None and not no:return None
        s=self.state(c);step=s.get('last_action');kind=yes[1] if yes else None;op=self.op
        words=set(norm(text).split())
        order_step=step in {'quote','cancel_quote'}
        table_step=step in {'booking_quote','cancel_booking_quote'}
        if yes and ((order_step and words&{'столик','заявку','заявка','бронь'}) or
                    (table_step and words&{'заказ','заказа'})):
            if op._verified() and op._live_step(s):
                return op._show_step(c,'Действие не выполнено. Сейчас подтверждаем '+(('отмену заявки на столик' if table_step else 'отмену заказа')
                    if 'cancel' in step else 'заявку на столик' if table_step else 'заказ напитков')+'.')
            return op.result('Действие не выполнено. Сейчас подтверждаем '+
                             ('заявку на столик' if table_step else 'заказ напитков')+
                             '. Ответьте на предыдущий вопрос «Да» или «Нет».')
        # every text commit below passes the shared delivery rule first.
        if step=='quote' and s.get('quote_key'):
            if yes and kind in (None,'order'):return op.consent_gate(c) or op._confirm(c,s['quote_key'])
            if no or kind=='cancel':
                op.store.invalidate_confirmation(c)
                s=self.state(c)
                s['last_action']='conversation';self.save(c,s)
                return op.result('Хорошо, заказ не отправляю. Корзина сохранена — когда будете готовы, напишите «Оформите заказ».')
        if step=='cancel_quote' and s.get('cancel_key'):
            if yes and kind in (None,'cancel'):return op.consent_gate(c) or self.callback(c,'p:cancel:'+s['cancel_key'])
            if no:
                op.store.invalidate_customer_cancellations(c)
                s['last_action']='conversation';s.pop('cancel_key',None);self.save(c,s)
                return op.result('Хорошо, заказ не отменяю. Статус можно проверить в /orders.')
        if step=='booking_quote' and s.get('booking_key'):
            if yes and kind in (None,'order'):return op.consent_gate(c) or self.callback(c,'p:bookconfirm:'+s['booking_key'])
            if no or kind=='cancel':
                op.store.invalidate_booking_quotes(c)
                s.pop('booking_form',None);s.pop('booking_key',None);s['last_action']='conversation';self.save(c,s)
                return op.result('Хорошо, заявку на столик не отправляю.')
        if step=='cancel_booking_quote' and s.get('cancel_booking_key'):
            if yes and kind in (None,'cancel'):return op.consent_gate(c) or self.callback(c,'p:bookcancel:'+s['cancel_booking_key'])
            if no:
                op.store.invalidate_booking_cancellations(c)
                s['last_action']='conversation';s.pop('cancel_booking_key',None);self.save(c,s)
                return op.result('Хорошо, заявку на столик не отменяю. Ваши заявки — /bookings.')
        if step=='offer_add' and isinstance(s.get('offer'),dict):
            if yes and kind in (None,'add'):
                gate=op.consent_gate(c)
                if gate is not None:return gate
                offer=s.pop('offer');self.save(c,s)
                return op._add(c,offer['items'] if 'items' in offer else [offer],pickup=offer.get('requested_pickup_at'))
            if no:
                s.pop('offer',None);s['last_action']='conversation';self.save(c,s)
                return op.result('Хорошо, не добавляю. Корзина без изменений.')
        if yes and step in {'cancel_quote','cancel_booking_quote','offer_add'}:
            # A different explicit action is not consent to the pending operation.
            # Consume it here so legacy routing can never reinterpret it as a bare yes.
            if op._verified() and op._live_step(s):return op._show_step(c,'Действие не выполнено.')
            prompt = ('Добавить предложенный напиток в корзину?' if step=='offer_add' else
                      'Отменить заявку на столик?' if step=='cancel_booking_quote' else
                      'Отменить заказ?')
            return op.result('Действие не выполнено. '+prompt+' Ответьте «Да» или «Нет».')
        return None
    def callback(self,c,data):
        if data.startswith(SIDE_PREFIX):
            return self._side_then_order(c,data[len(SIDE_PREFIX):])
        if data.startswith('p:confirm:') and self.side_booking(c) is not None:
            return self._order_then_side(c,data[len('p:confirm:'):])
        if data.startswith('p:staffbookingview:'):
            actor=self.op.actor(c)
            if actor not in self.op.staff_ids:return self.op.result('Доступ сотрудника не настроен для вашего ID.')
            bid=int(data.rsplit(':',1)[1]);booking=next((x for x in self.op.store.list_booking_queue(actor) if x['id']==bid),None)
            return self.booking_result(booking,staff=True) if booking else self.op.result('Заявка не найдена в активной очереди.')
        if data.startswith('p:staffbooking:'):
            parts=data.split(':');actor=self.op.actor(c)
            if actor not in self.op.staff_ids:return self.op.result('Доступ сотрудника не настроен для вашего ID.')
            return self.booking_result(self.op.store.set_booking_status(actor,int(parts[2]),parts[3]),staff=True)
        if data.startswith('p:bookcancel:'):
            if getattr(self.op,'semantic_guards','enforce')=='observe' and not self.op._commit_ready(c,'cancel_booking_quote','cancel_booking_key',data.split(':',2)[2]):
                return self.op.result('Подтверждение отмены устарело. Запросите его заново.')
            try:return self.booking_result(self.op.store.confirm_booking_cancel(c,data.split(':',2)[2],policy='within_5_minutes'))
            except ValueError:return self.op.result('Отмена заявки недоступна: истекли первые 5 минут или её статус изменился. Ваши заявки — /bookings.')
        if data.startswith('p:identity:'):
            value=data.rsplit(':',1)[1]
            if value not in {'on','off'}:return self.op.result('Выберите режим через /hide_ai.')
            s=self.state(c);s['hide_ai']=value=='on';self.save(c,s)
            return self.op.result('«Скрыть ИИ»: '+('включено. Общаюсь без лишнего представления.' if value=='on' else 'выключено. Представляюсь цифровым помощником.'))
        if data.startswith('p:bookconfirm:'):
            if getattr(self.op,'semantic_guards','enforce')=='observe' and not self.op._commit_ready(c,'booking_quote','booking_key',data.split(':',2)[2]):
                return self.op.result('Подтверждение заявки устарело. Запросите его заново.')
            try:
                booking=self.op.store.create_booking(c,data.split(':',2)[2]);s=self.state(c);s.pop('booking_form',None);s.pop('booking_parallel',None);s['last_booking_id']=booking['id'];s['last_action']='booking';self.save(c,s)
                return self.booking_result(booking)
            except (ValueError,KeyError):return self.op.result('Подтверждение заявки недоступно. Начните заново: /book_table.')
        if data.startswith('p:booking:'):
            try:b=self.op.store.get_booking(c,int(data.rsplit(':',1)[1]))
            except ValueError:b=None
            return self.booking_result(b) if b else self.op.result('Эта заявка вам недоступна.')
        if data.startswith('p:cancel:'):
            if getattr(self.op,'semantic_guards','enforce')=='observe' and not self.op._commit_ready(c,'cancel_quote','cancel_key',data.split(':',2)[2]):
                return self.op.result('Подтверждение отмены устарело. Запросите его заново.')
            try:return self.op._order_result(self.op.store.confirm_customer_cancel(c,data.split(':',2)[2],policy='within_5_minutes'))
            except ValueError:return self.op.result('Отмена больше недоступна: истекли первые 5 минут или изменился статус заказа. Проверьте /orders.')
        return None
    def estimate(self,c,text):
        """A price question for several cups/people: canonical total and a concrete offer, no purchase."""
        op=self.op;s=self.state(c)
        if not op._mentioned_codes(text) and self.chosen(s):
            # "Сколько будет 3 таких?" refers to the one drink being discussed.
            text=re.sub(r'\b(?:таких|такой|такую|такие|этих|их)\b',op.catalog.items[self.chosen(s)]['name'].lower(),text,flags=re.I)
        plan=paradnaya_estimate.parse(text)
        if plan is None:return None
        from .paradnaya import MOD_NAMES
        if 'question' in plan:return op.result(plan['question'])
        priced=[]
        for group in plan['groups']:
            item=op.catalog.items[group['code']]
            requested=[m for m in group['modifiers'] if m!='no_syrup' or m in item['allowed_modifiers']
                       or any('сироп' in ingredient for ingredient in item['ingredients'])]
            mods=[m for m in requested if m in item['allowed_modifiers']]
            if len(mods)!=len(requested):
                return op.result(f'К напитку «{item["name"]}» такой сироп не добавляем. Посчитать без него или выбрать другой напиток?')
            priced.append((op.catalog.price_line(group['code'],1,mods),group['cups']))
        total=sum(line['unit_price_rub']*cups for line,cups in priced)
        rows=[]
        for line,cups in priced:
            suffix=' ('+', '.join(MOD_NAMES.get(m,m) for m in line['modifiers'])+')' if line['modifiers'] else ''
            rows.append(f'{line["name"]}, {line["volume_ml"]} мл{suffix}: {cups} × {line["unit_price_rub"]} ₽ = {paradnaya_estimate.money(cups*line["unit_price_rub"])} ₽')
        lead=(plan['assumption']+':\n') if plan.get('assumption') else ''
        text_out=lead+'\n'.join(rows)
        cups_total=sum(cups for _,cups in priced)
        if len(priced)>1:text_out+=f'\nИтого: {paradnaya_estimate.money(total)} ₽ за {count_ru(cups_total,"напиток")}.'
        s=self.state(c)
        if all(cups<=40 for _,cups in priced) and cups_total<=40 and len(priced)<=20:
            s['offer']={'items':[{'code':line['code'],'quantity':cups,'modifiers':line['modifiers']} for line,cups in priced]}
            s['last_action']='offer_add'
            name=priced[0][0]['name'].lower() if len(priced)==1 and not priced[0][0]['modifiers'] else None
            text_out+=('\nДобавить '+(f'{cups_total} × {name}' if name else 'эти напитки')+' в корзину?')
        else:
            s.pop('offer',None)
            text_out+='\nЧерез бот за один раз можно заказать до 40 напитков — и в одной позиции, и всего.'
        codes=list(dict.fromkeys(line['code'] for line,_ in priced))
        s['presented_codes']=codes[:3]
        if len(codes)==1:s['focus_code']=codes[0]
        self.save(c,s)
        op._trace['effects'].append('estimate')
        return op.result(text_out,photos=[] if no_photos(text) else codes[:3])
    def compound(self,c,text,codes):
        """Several drinks in one message: each clause keeps its own role (show, buy, past, negated)."""
        if len(codes)<2:return None
        op=self.op;raw=text.casefold().replace('ё','е')
        if paradnaya_estimate.unknown_syrup(text):
            return op.result('Такой сироп в меню не нашла. Уточните вкусы для каждого напитка; корзина пока не изменена.')
        fix=re.match(r'^\s*не\s+(.+?)\s*,?\s+а\s+(.+?)[.!]?\s*$',raw)
        if fix:
            old,new=op._mentioned_codes(fix[1]),op._mentioned_codes(fix[2])
            if len(old)==1 and len(new)==1 and old!=new:
                cart=self.state(c)['cart']
                index=next((i for i,x in enumerate(cart,1) if x['code']==old[0]),None)
                quantity=cart[index-1]['quantity'] if index else 1
                return op._replace(c,index,{'code':new[0],'quantity':quantity,'modifiers':self.modifiers(fix[2])})
            return None
        parts=[]
        for part in re.split(r'[,;.!?:]|\s(?:а|но|и|потом|затем)\s',raw):
            if not part.strip():continue
            # A conjunction between syrup flavours belongs to the preceding drink.
            if parts and not op._mentioned_codes(part) and paradnaya_estimate._flavors(part):
                parts[-1]+=' и '+part
            else:parts.append(part)
        owner={}
        for part in parts:
            for code in op._mentioned_codes(part):owner.setdefault(code,[]).append(part)
        if set(owner)!=set(codes) or any(len(v)!=1 for v in owner.values()):return None
        buys=[];shows=[];intent=None
        for part in parts:
            low=norm(part);found=op._mentioned_codes(part)
            if not found:continue
            past=re.search(r'вкусн|\bбыл\w*\b|нрав\w*|\bпил\w*\b|\bвчера\b|в прошл',low)
            refused=re.match(r'\s*не\s',low) or re.search(r'\bне\s+(?:надо|нуж\w*|добав\w*|хочу|беру|возьму|заказ\w*|буду|оформ\w*)',low)
            if refused or past:intent=None;continue
            if re.search(r'покаж|фото|посмотр|как выгляд',low):intent='show'
            elif re.search(r'сколько|цен\w*|стоим\w*|стоит|состав|ингредиент|можно ли|есть ли|расскаж|подскаж|сравн|разниц|отлич|узна\w*',low):intent=None
            elif re.search(r'\b(?:хочу|возьм\w*|беру|берем|закаж\w*|закажи\w*|добав\w*)\b',low):intent='buy'
            if intent=='buy':buys+=[(code,part) for code in found]
            elif intent=='show':shows+=found
        if not buys or set(code for code,_ in buys)&set(shows):return None
        for code,part in buys:
            if re.search(r'сироп',part) and not re.search(r'без\s+сироп',part) and not paradnaya_estimate._flavors(part):
                return op.result(f'Какой сироп добавить в напиток «{op.catalog.items[code]["name"]}»? Корзина пока не изменена.')
        result=op._add(c,[{'code':code,'quantity':self.quantity(part),'modifiers':self.modifiers(part)} for code,part in buys])
        if shows:
            names=', '.join(op.catalog.items[x]['name'] for x in shows[:3])
            result['text']=f'Вот фото: {names}.\n'+result['text'];result['photo_ids']=shows[:3]
        s=self.state(c);s['presented_codes']=[code for code,_ in buys][:3]
        if len(buys)==1:s['focus_code']=buys[0][0]
        self.save(c,s)
        return result
    def nutrition(self,c,code,text):
        item=self.op.catalog.items[code];value=item.get('nutrition_approximate') or {}
        self.focus(c,code)
        if not value.get('kcal'):
            return self.op.result(f'Ориентировочных КБЖУ для напитка «{item["name"]}» в материалах кофейни нет.')
        reply=(f'{item["name"]}, {item["volume_ml"]} мл — ориентировочно {value["kcal"]} ккал; белки {value.get("protein_g_source","—")} г, '
               f'жиры {value.get("fat_g_source","—")} г, углеводы {value.get("carbs_g_source","—")} г. '
               'Это расчёт по базовой рецептуре меню, а не подтверждённая техкарта; сиропы и замена молока меняют значения.')
        return self.op.result(reply,photos=[] if no_photos(text) or not photo_intent(text) else [code])
    def compare(self,c,codes,text):
        items=[self.op.catalog.items[x] for x in codes[:2]]
        rows=[f'{x["name"]} — {x["volume_ml"]} мл, {x["base_price_rub"]} ₽; состав: {", ".join(x["ingredients"])}.' for x in items]
        same=items[0]['ingredients']==items[1]['ingredients']
        tail='Состав по меню одинаковый — отличаются объём порции и цена.' if same else 'Отличия видны по составу и объёму выше.'
        s=self.state(c);s['presented_codes']=codes[:2];self.save(c,s)
        return self.op.result('По меню:\n'+'\n'.join(rows)+'\n'+tail,photos=[] if no_photos(text) else codes[:2])
    def route(self,c,text):
        low=norm(text);s=self.state(c);op=self.op
        selection=s.get('cancel_selection')
        if isinstance(selection,dict):
            number=re.fullmatch(r'\s*(?:(?:заказ|заявк\w*|бронь)\s*)?№?\s*(\d+)\s*[.!]?\s*',text.casefold())
            if number:
                if int(number[1]) not in selection['ids']:
                    return op.result('Выберите один из указанных номеров: '+', '.join('№'+str(i) for i in selection['ids'])+'.')
                s.pop('cancel_selection',None);self.save(c,s)
                return self.cancel_booking(c,'№'+number[1]) if selection['kind']=='booking' else self.cancel(c,'№'+number[1])
            s.pop('cancel_selection',None);self.save(c,s)
        if s.get('pending_time_target'):
            target={'напитки':'pickup','кофе':'pickup','заказ':'pickup','самовывоз':'pickup','забрать напитки':'pickup','столик':'booking','к столику':'booking','бронь':'booking'}.get(low)
            if target:return self.apply_time(c,text,s['pending_time_target'],target=target)
            # A different request abandons this clarification, never a later stray yes.
            s.pop('pending_time_target',None);self.save(c,s)
        if re.match(r'^/(?:add|remove)(?:\s|$)',text):return None
        if re.search(r'(?:вы|ты|это)\s+(?:ии|бот|нейросет|человек)|искусственн\w*\s+интеллект|с кем (?:я )?общаюсь',low):
            return op.result('Я цифровой помощник кофейни «Парадная». Помогу с напитками, заказом и заявкой на столик.')
        if low.startswith('hide_ai') or low.startswith('hide ai'):
            value=low.split()[-1]
            if value in {'on','off','вкл','выкл'}:
                s['hide_ai']=value in {'on','вкл'};self.save(c,s)
                return op.result('«Скрыть ИИ»: '+('включено.' if s['hide_ai'] else 'выключено. Я цифровой помощник «Парадной».'))
            return op.result('Переключатель «Скрыть ИИ» меняет обычное представление. На прямой вопрос об автоматизации ответ всегда честный.',[[{'text':'Скрыть ИИ: вкл','callback_data':'p:identity:on'},{'text':'Скрыть ИИ: выкл','callback_data':'p:identity:off'}]])
        if low in {'start','help','привет','здравствуйте','добрый день'} and s.get('hide_ai',True) is False:
            return op.result('Здравствуйте! Я цифровой помощник кофейни «Парадная». Помогу выбрать напиток, оформить заказ или заявку на столик. Меню — /menu.')
        if re.search(r'отмен',low) and cancel_negated(text):
            # "Не хочу отменять заказ" refuses cancellation; it must never prepare one.
            op.store.invalidate_customer_cancellations(c)
            op.store.invalidate_booking_cancellations(c)
            for key in ('cancel_key','cancel_booking_key'):s.pop(key,None)
            if s.get('last_action') in {'cancel_quote','cancel_booking_quote'}:s['last_action']='conversation'
            self.save(c,s)
            what='заявку на столик' if re.search(r'бронь|заявк|столик',low) else 'заказ'
            return op.result(f'Хорошо, {what} не отменяю. Статус можно проверить в /orders.' if what=='заказ' else f'Хорошо, {what} не отменяю. Ваши заявки — /bookings.')
        if re.search(r'отмен\w*.*(?:бронь|заявк|столик)|^cancel_booking',low):return self.cancel_booking(c,text)
        if re.search(r'(?<!не )\bотмен\w*(?:\s+\w+){0,3}?\s+(?:заказ\w*|его|все)\b|(?<!не )хочу отменить|^cancel(?:\s|$)',low):return self.cancel(c,text)
        estimated=self.estimate(c,text)
        if estimated is not None:return estimated
        # Service facts must not pass through a model's transaction-claim filter.
        if re.search(r'опозд|задерж|заберу позже|приду позже',low):
            suffix='' if re.search(r'\d+|полчас|час',low) else ' Примерно к какому времени вас ждать?'
            return op.result('Если задержитесь больше чем на 10 минут, напиток может остыть. Вы сможете забрать заказ, а по вашему пожеланию бариста подогреет напиток. Новую порцию при опоздании не готовим.'+suffix)
        if re.search(r'остын|остыв|остыл|подогре|разогре',low):return op.result('Да, если напиток остыл, подойдите с ним к бариста — подогреем.')
        if re.search(r'оплат|наличн|картой|картою|банковск\w* карт',low):return op.result('Оплатить можно наличными или банковской картой на месте в кофейне.')
        if re.search(r'трубоч|держател|салфет|размеш|крышк|свой стакан',low):
            if re.search(r'положи|положите|дайте|добавьте|добавь',low) and '?' not in text:
                if not s['cart']:
                    active=[o for o in op.store.list_orders(c) if o['status'] in {'pending','accepted','preparing','ready'}]
                    if active:
                        # A registered order is not edited by chat; never park the wish for the next order.
                        number=next((o['id'] for o in active if o['id']==s.get('last_order_id')),active[0]['id'])
                        return op.result(f'Заказ №{number} уже оформлен, через бот изменить его комплектацию нельзя. '
                                         'Скажите бариста при выдаче — крышки, салфетки, трубочки, сахар, размешиватели и держатели есть.')
                s['notes']=((s.get('notes','')+'; ' if s.get('notes') else '')+text.strip())[-600:];self.save(c,s)
                return op._cart(c,'Пожелания к комплектации сохранены:') if s['cart'] else op.result('Пожелания к комплектации сохранила: добавлю их к заказу, который вы сейчас соберёте.')
            if re.search(r'свой стакан|свою круж',low):return op.result('В свой стакан не наливаем — выдадим напиток в нашем стаканчике. Салфетки, сахар, размешиватель, крышка, трубочка и держатель есть.')
            return op.result('Да, трубочки, салфетки, сахар, размешиватели, крышки и держатели есть. Что положить к вашему напитку?')
        if re.search(r'где.{0,20}корзин|как.{0,20}корзин|покаж\w*.{0,15}корзин|откр\w*.{0,15}корзин',low):return op._cart(c)
        if low in {'bookings','мои брони','мои заявки','заявки на столик'}:
            bookings=op.store.list_bookings(c)
            return op.result('Ваши заявки на столик:\n'+'\n'.join(f'№{b["id"]}: {count_ru(b["guests"],"гость")}, {b["starts_at"]}, {b["status"]}' for b in bookings)) if bookings else op.result('У вас пока нет заявок на столик.')
        if 'booking_form' in s and low in {'нет','не надо','передумал','передумала','отмена','стоп','не хочу','отменить заявку'}:
            op.store.invalidate_booking_quotes(c)
            s.pop('booking_form',None);s.pop('booking_key',None);self.save(c,s)
            return op.result('Заявку на столик не отправляем. Можно продолжить с напитками: /menu.')
        table=bool(re.search(r'столик|стол на|бронь стол|book_table',low))
        arrival=bool(re.search(r'\b(?:приду|подойду|буду|приеду|подъеду|заберу)\b',low))
        if table and arrival and 'booking_form' not in s and has_time_request(text) and op.store.list_bookings(c):
            return self.apply_time(c,text,pickup_time(text),target='booking')
        if not table and 'booking_form' in s and op._mentioned_codes(text) and re.search(r'добав|хочу|возьму|беру|мне',low):
            op.store.invalidate_booking_quotes(c)
            s.pop('booking_form',None);s.pop('booking_key',None);self.save(c,s)
        if table or 'booking_form' in s:
            if table or re.search(r'завтра|сегодня|\d|двоих|двух',low) or has_time_request(text):return self.booking(c,text,begin=table)
        codes=op._mentioned_codes(text)
        if paradnaya_estimate.unknown_syrup(text):
            return op.result('Такой сироп в меню не нашла. Есть ваниль, карамель, солёная карамель, лесной орех, кокос и шоколад. Какие вкусы выбрать? Корзина пока не изменена.')
        negative=bool(re.search(r'\bне (?:хочу|надо|добав|заказы|беру|возьму|нуж|буду|показыв|присыл|отправл|оформ)|без заказа',low))
        if not codes and consultation_intent(text) and not generic_consultation_target(text) and re.search(r'расскаж\w* (?:о|об|про) |узнать (?:о|об|про) |сколько стоит |какой состав |какая цена ',low):
            return op.result('Такую позицию в меню не нашла. Какой напиток вас интересует?')
        take=bool(re.search(r'\b(?:давай\w*|возьм\w*|беру|берем|добав\w*|хочу|закаж\w*)\b',low)) and not negative and '?' not in text
        presented=s.get('presented_codes',[])
        if not codes and take and len(presented)>1 and re.search(r'\b(?:их|оба|обе|обоих|всех|все)\b',low):
            # "Да, я их возьму" after several cards: exactly the shown group, never an older focus.
            return op._add(c,[{'code':code,'quantity':1,'modifiers':self.line(s,code)['modifiers']} for code in presented[:3]])
        if (not codes and take and len(presented)<=1 and len(low.split())<=5
                and re.search(r'\b(?:его|ее|такой|такую|этот|эту|это)\b',low) and self.chosen(s)):
            return op._add(c,[{'code':self.chosen(s),'quantity':self.quantity(text),'modifiers':self.line(s,self.chosen(s))['modifiers']}])
        combined=self.compound(c,text,codes)
        if combined is not None:return combined
        if len(codes)==1 and not negative:self.focus(c,codes[0]);s=self.state(c)
        focus=self.chosen(s)
        # A firm choice ("хочу эспрессо-тоник, через час заберу?") is not a consultation even with "?".
        firm=bool(len(codes)==1 and not negative and re.search(r'\b(?:хочу|возьму|беру|буду|закаж\w*|закажи\w*|добав\w*)\b',low)
                  and not re.search(r'узна\w*|информаци\w*|расскаж\w*|подскаж\w*|посовет\w*|спрос\w*|интерес\w*|попробова\w*|подума\w*',low)
                  # "С чего ты взяла, что я хочу эспрессо?" quotes a choice, it does not make one.
                  and not re.search(r'^(?:а\s+|и\s+|ну\s+)?(?:с чего|почему|зачем|откуда|кто|как так)\b|\bразве\b|\bнеужели\b|\bчто\s+(?:я\s+|мы\s+)?(?:хочу|хотим|беру|возьму|буду)|\bбудто\b|\bякобы\b|\bвзял[аи]?\b|\bрешил[аи]?\b',low)
                  and not re.search(r'сколько|цен\w*|стоит|стоим|состав|калор|отлич|разниц|можно ли|есть ли|\bкак(?:ой|ая|ие|ое)\b|покаж|фото|посмотр',
                                    re.sub(r'сколько (?:будет|выйдет|получится|это будет|с меня)|какая (?:будет )?сумма|какой (?:будет )?итог',' ',low)))
        if photo_intent(text) and not negative and not firm and not re.search(r'добавь|возьму|беру',low):
            targets=codes[:3]
            if not targets and generic_photo_target(text):
                targets=[focus] if focus else (['D04'] if re.search(r'\bкофе\b',low) else [])
            if not targets:return op.result('Какой напиток показать? Напишите его название из меню.')
            return self.details(c,targets,ingredients=True,photos=not no_photos(text))
        if not firm and (codes or focus) and re.search(r'ребен\w*|ребенк\w*|дет(?:ям|ей|и|ск\w*)|беремен\w*|кормящ\w*|\bлет\b.*можно|можно.*\bлет\b',low):
            code=(codes or [focus])[0];item=op.catalog.items[code];self.focus(c,code)
            coffee='эспрессо' in ' '.join(item['ingredients'])
            reply=(f'В составе напитка «{item["name"]}»: {", ".join(item["ingredients"])}. '
                   +('Эспрессо содержит кофеин. ' if coffee else '')
                   +'Подходит ли напиток ребёнку или при беременности, мы оценить не можем — лучше уточнить у врача.')
            return op.result(reply)
        if not firm and (codes or focus) and re.search(r'калор|ккал|кбжу|\bбелк|\bжир|углевод',low):
            return self.nutrition(c,(codes or [focus])[0],text)
        if not firm and len(codes)==2 and re.search(r'отлич|разниц|сравн',low):
            return self.compare(c,codes,text)
        if not firm and consultation_intent(text) and (not negative or no_photos(text)) and (codes or focus) and not re.search(r'сироп|овсян|добав\w*|замен\w*|убер\w*',low):
            # A broad request for more alternatives still goes to recommendation.
            broad=bool(re.search(r'еще вариант|другие вариант|посовет|порекоменду',low)) and not codes
            if not broad and (codes or generic_consultation_target(text)):
                return self.details(c,codes or [focus],ingredients=True,photos=not no_photos(text))
        time_query=bool(re.search(r'сколько|цен|стоим|состав|ингредиент|\bне (?:приду|буду|подойду|заберу)',low)) and not firm
        when=pickup_time(text) if not negative and not time_query and has_time_request(text) else None
        if when:
            timed=self.apply_time(c,text,when,codes=codes)
            if timed is not None:return timed
        checkout=bool(re.search(r'\b(?:оформ\w*|подтвержда\w*)\b',low)) and not negative
        if checkout:
            if not self.state(c)['cart'] and len(codes)==1:
                op._add(c,[{'code':codes[0],'quantity':self.quantity(text),'modifiers':self.modifiers(text)}])
            return op._cart(c,'Проверьте заказ:',quote=True)
        question=(consultation_intent(text) or bool(re.search(r'\b(?:почему|можно ли|покажи|покажите)\b',low))) and not firm
        edit=bool(re.search(r'добав\w*|замен\w*|убер\w*|убрат\w*|поменя\w*|сдела\w*',low))
        modifier_request=bool(re.search(r'сироп|овсян|без сахар|без сироп|покреп|теплым',low)) or bool(
            re.search(FLAVOR_WORD,low) and not codes and (edit or re.match(r'и\s',low) or re.search(r'\bбез\b',low) or len(low.split())<=2))
        polite_edit=bool(re.match(r'^(?:а )?(?:можно(?: ли)?|можете(?: ли вы)?|не могли бы вы|могли бы вы|пожалуйста) (?:добавить|добавьте|добавь|заменить|замените|убрать)',low))
        recount=re.fullmatch(r'(?:а\s+)?(?:мне|давайте|пусть будет|сделайте|нужно|надо|можно)\s+(одну|один|два|две|три|четыре|пять|\d{1,2})(?:\s+(?:штуки|штук|шт|порции|чашки|таких))?',low)
        if recount and not codes and focus:
            cart=self.state(c)['cart'];index=next((i for i in range(len(cart),0,-1) if cart[i-1]['code']==focus),None)
            if index:
                count=self.quantity(recount[1])
                return op._set_quantity(c,index,count)
        if modifier_request and (not question or polite_edit) and not negative and focus:
            candidates=[(i,x) for i,x in enumerate(self.state(c)['cart'],1) if x['code']==focus]
            if candidates and (not codes or edit):
                i,line=candidates[-1];mods=self.edit_modifiers(text,line['modifiers'])
                if 'без сироп' in low:
                    mods=[x for x in line['modifiers'] if not x.startswith('syrup:')]
                    if 'no_syrup' in op.catalog.items[line['code']]['allowed_modifiers']:mods.append('no_syrup')
                    mods=sorted(set(mods))
                    if mods==line['modifiers']:return op._cart(c,'Сиропа в этой позиции и так нет:')
                if mods==line['modifiers']:
                    if any(re.search(pattern,low) for pattern in FLAVORS.values()):return op._cart(c,'Эти добавки уже учтены в корзине:')
                    return op.result('Какой сироп добавить: ваниль, карамель, солёную карамель, лесной орех, кокос или шоколад? Дополнительная порция10мл — 30 ₽.')
                return op._modify(c,i,mods)
        explicit_choice=bool(re.search(r'\b(?:тогда|хочу|мне|возьму|беру|добав\w*|закаж\w*)\b',low))
        feedback=bool(re.search(r'спасибо|вкусн|\bбыл\w*\b|нрав\w*|\bлюблю\b|\bпил\w*\b|\bвчера\b|в прошл',low))
        bare_choice=bool(len(codes)==1 and len(low.split())<18 and not question and starts_with_drink(text,codes[0]))
        if len(codes)==1 and not negative and not question and not feedback and (explicit_choice or bare_choice):
            code=codes[0];name=op.catalog.items[code]['name'].lower();mods=self.modifiers(text)
            wanted=[m for m in paradnaya_estimate._modifiers(low) if m.startswith('syrup:')]
            pair=re.split(r'\s+(?:и\s+)?еще\s+(?=(?:один|одну|одно|два|две|три)\b)',low)
            if len(pair)==2:
                allowed=op.catalog.items[code]['allowed_modifiers']
                items=[]
                for part in pair:
                    flavours=[m for m in paradnaya_estimate._modifiers(part) if m.startswith('syrup:')]
                    items.append({'code':code,'quantity':self.quantity(part),'modifiers':[x for x in flavours if x in allowed]})
                return op._add(c,items)
            ordinals=re.findall(r'\b(?:первому|второму|третьему|первый|второй|третий)\b\s+([^,;]+)',text.casefold().replace('ё','е'))
            if ordinals and wanted:
                items=[{'code':code,'quantity':1,'modifiers':paradnaya_estimate._flavors(part)} for part in ordinals]
                if len(items)==self.quantity(text) and all(x['modifiers'] for x in items):return op._add(c,items)
                return op.result(f'Уточните, сколько {name} и какой сироп в каждый. Корзина пока не изменена.')
            if (re.search(r'сироп',low) and not wanted and 'без сироп' not in low) or not set(wanted)<=set(mods):
                return op.result(f'Какие сиропы добавить в {name}? Есть ваниль, карамель, солёная карамель, лесной орех, кокос и шоколад; '
                                 'каждая порция 10 мл — 30 ₽. Корзина пока не изменена.')
            return op._add(c,[{'code':code,'quantity':self.quantity(text),'modifiers':mods}])
        if re.search(r'какие.*сироп|какие.*вкус|сиропы есть',low):return op.result('Есть ваниль, карамель, солёная карамель, лесной орех, кокос и шоколад. Дополнительная порция каждого сиропа 10 мл — 30 ₽.')
        return None
