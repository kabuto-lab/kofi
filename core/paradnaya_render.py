"""Observe reply facts are code-owned blocks, never fragments of model prose.

New plans select typed answers. A plan without typed answers (old plan shape or
IntentJSON) never shows model prose to the guest: the reply is built by code
from executed operations, the stored cart/draft/quote/order and the open slot
(trace.render.render_path == 'legacy_no_answers').
It never changes a cart or authorizes a transaction.

compose(..., voice=None) keeps the behaviour above byte for byte (code mode, enforce, turns without
a model). With a verified voice from the integration layer the guest sees the checked customer_reply
(or a code fallback built from answer kinds and FACTS) followed only by structural code blocks; the
reply never authorizes anything.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from .paradnaya_time import ZONE

STATUS = {'pending':'ожидает подтверждения кофейней','accepted':'принят кофейней',
          'preparing':'готовится','ready':'готов к выдаче','issued':'выдан','cancelled':'отменён'}
BOOKING_STATUS = {'pending':'ожидает подтверждения','accepted':'принята кофейней',
                  'issued':'завершена','cancelled':'отменена'}
SOCIAL = {'greeting':'Здравствуйте! Помогу выбрать напиток и оформить заказ.',
          'thanks':'Пожалуйста! Буду рада помочь ещё.',
          'acknowledge':'Хорошо, давайте разберёмся.',
          'apology':'Понимаю, это неудобно. Давайте проверим по порядку.',
          'help':'Подскажу с выбором. Что вам ближе по вкусу?',
          'reassure':'Не торопитесь — можно спокойно выбрать или уточнить детали.'}
CLARIFY = {'drink':'Какой напиток вы хотите?', 'quantity':'Сколько чашек приготовить?',
           'milk':'Какое молоко выбрать: обычное или овсяный напиток?',
           'syrup':'Какой сироп вы хотите добавить?', 'time':'К какому времени вы хотите забрать напитки?',
           'target':'Какую позицию вы имеете в виду?',
           'intent':'Вы хотите добавить напиток в корзину или только узнать стоимость?',
           'replacement':'Чем заменить эту позицию?', 'selection':'Что уточним в составе заказа?',
           'booking_guests':'На сколько гостей нужна заявка на столик?',
           'booking_time':'На какую дату и время нужен столик?',
           # closed cup-limit reason (factual slot), honest in both reply modes.
           'cups_limit':'Через бот за один раз можно заказать до 40 напитков — и в одной позиции, и всего. Напишите количество до 40.'}

# A live consent is the one fact a withheld sentence most often contradicts.
_PENDING_FACT={'checkout_quote':'Заказ ещё не отправлен.','cancel_quote':'Заказ пока не отменён.',
               'booking_quote':'Заявка на столик ещё не отправлена.','cancel_booking_quote':'Заявка на столик пока не отменена.',
               'recipe_offer':'Рецепт пока не изменён.'}


def active_pending(state):
    value=state.get('dialogue_state',{}).get('pending_action')
    if not isinstance(value,dict):return None
    try:
        from .paradnaya_state import _pending
        _pending(state,value['id'])
    except (ValueError,TypeError,KeyError):return None
    return value


def status_text(op,customer,number=None,*,booking=False,details=False):
    getter=op.store.get_booking if booking else op.store.get_order
    listing=op.store.list_bookings if booking else op.store.list_orders
    if number is not None:
        row=getter(customer,number)
        if not row:return 'Такой заказ недоступен. Можно посмотреть только свои заказы.' if not booking else 'Такая заявка недоступна. Можно посмотреть только свои заявки.'
        rows=[row]
    else:rows=listing(customer,limit=5)
    if not rows:return 'У вас пока нет заявок на столик.' if booking else 'У вас пока нет оформленных заказов.'
    parts=[]
    for row in rows:
        labels=BOOKING_STATUS if booking else STATUS
        label=labels.get(row.get('status'))
        if label is None:continue
        text=('Заявка на столик №' if booking else 'Заказ №')+str(row['id'])+' '+label+'.'
        if details and not booking and row.get('status')=='preparing':text+=' До завершения приготовления самостоятельная отмена недоступна.'
        for field,title in [('accepted_at','Время принятия'),('pickup_at','Ориентир выдачи')]:
            value=row.get(field)
            if not value or not details:continue
            try:stamp=datetime.fromisoformat(value).astimezone(ZONE).strftime('%d.%m в %H:%M')
            except (TypeError,ValueError):continue
            text+=' '+title+': '+stamp+' по Петербургу.'
        parts.append(text)
    return '\n'.join(parts) or 'Статус сейчас недоступен. Уточните номер своего заказа.'


def policy_text(op,topic):
    business=op.catalog.data['business'];rules=business.get('service_rules',{})
    texts={
        'identity':'Да, я автоматический помощник «'+business['name']+'». Помогу с выбором и заказом.',
        'availability':'Напитки есть в меню; окончательное принятие заказа подтверждает кофейня.',
        'orders':'После подтверждения заказ получает номер и ожидает кофейню. Принятие, приготовление и готовность — отдельные статусы.',
        'table_requests':'Можно оставить заявку на столик. Число свободных мест не подтверждено; наличие места подтвердит кофейня.',
        'pickup':'После принятия сотрудником ориентир приготовления — '+str(business.get('standard_pickup_minutes_after_acceptance',15))+' минут. Желаемое время можно указать заранее; готовность подтверждает кофейня.',
        'payment':'Оплатить можно наличными и картой на месте. Онлайн-оплата не подключена.',
        'changes':'До оформления корзину можно изменить. Отмена оформленного заказа доступна в первые 5 минут, пока приготовление не началось, с отдельным подтверждением. Возврат денег автоматически не выполняется.',
        'allergens':'Состав есть в меню, но точные техкарты и перекрёстный контакт не подтверждены. Замена молока не гарантирует отсутствия аллергенов.',
        'nutrition':'КБЖУ ориентировочные для базового рецепта. Для изменённого напитка точный пересчёт не подтверждён.',
        'discounts':'Скидки в этой версии не применяются: подтверждённых условий нет.',
        'photos':'Могу показать изображения напитков из предоставленного меню.',
        'children':'Подскажите возраст и ограничения. Кофе, какао, матча, чёрный и зелёный чай содержат кофеин; медицинскую безопасность для ребёнка или при беременности не оцениваю.',
        'source_material':'Ориентируюсь на предоставленное меню и подтверждённые условия кофейни.',
        'reheat':'Остывший напиток можно попросить подогреть у бариста. Способ и температуру определяет бариста.',
        'lateness':'Если задержаться больше чем на '+str(rules.get('late_cooling_after_minutes',10))+' минут, напиток может остыть. Можно попросить подогрев у бариста; новую порцию из-за опоздания не готовим.',
        'packing':'Трубочки, салфетки, сахар, размешиватель, крышка и держатель доступны по просьбе. В свой стакан не наливаем.',
        'takeaway':'Напитки навынос, доставки нет. '+business['city']+', '+business['address']+'. Работаем '+business['hours']+'. Можно оставить заявку на столик, наличие места подтвердит кофейня.',
        'facilities':'Есть Wi-Fi, розетки и уборная. Можно с питомцем и коляской; наличие пандуса не подтверждено.',
        'parking':'Своей парковки нет, только городская. Свободные места и тарифы не подтверждены.',
        'seasonal':'Меню постоянное, сезонных напитков нет. Данных продаж, чтобы назвать хит, у меня нет.',
        'complaint':'Расскажите, что случилось, и подскажите номер заказа или время покупки. Фото необязательно; компенсацию без решения кофейни обещать не могу.'}
    if topic=='taste':
        return next((x['text'] for x in op.catalog.data.get('consultation_guidance',[]) if x['id']=='taste'),'Подскажите, какой вкус вам нравится?')
    return texts.get(topic,'Подскажите, какое условие вы хотите уточнить?')


def catalog_text(op,items,details,*,total=True):
    parts=[]
    for item in items:
        line=op.catalog.price_line(item['code'],item.get('quantity',1),item.get('modifiers',item.get('recipe',[])))
        text=op.line_text(line) if 'price' in details else line['name']+' · '+str(line['volume_ml'])+' мл'
        if 'composition' in details:text+='\nСостав: '+', '.join(line['ingredients'])+'.'
        if 'no_added_sugar' in line['modifiers']:text+='\nБез добавленного сахара и сиропа; естественные сахара ингредиентов могут сохраняться.'
        if 'no_syrup' in line['modifiers']:text+='\nБез сиропа; базовая цена не меняется.'
        removed=[x for x in op.catalog.items[line['code']]['ingredients'] if x not in line['ingredients'] and 'сироп' in x.casefold()]
        if removed:text+='\nИсключён базовый сироп: '+', '.join(removed)+'. Напиток будет без вкуса этого сиропа.'
        if 'nutrition' in details:
            if line['modifiers']:text+='\nКБЖУ изменённого рецепта не подтверждены.'
            else:
                values=op.catalog.items[line['code']].get('nutrition_approximate',{})
                kcal=values.get('kcal')
                if isinstance(kcal,(int,float)):text+='\nОриентировочно '+str(kcal)+' ккал по базовой рецептуре.'
                else:text+='\nТочные КБЖУ не подтверждены.'
        if 'taste' in details:text+='\n'+policy_text(op,'taste')
        parts.append(text)
    if total and len(items)>1 and 'price' in details:parts.append('Итого: '+str(op.total(items))+' ₽.')
    return '\n\n'.join(parts)


def answer_blocks(op,customer,intent,*,facts=None,edits=None):
    """the baseline typed answer blocks. With facts (voice fallback only) a catalogue block follows: no
    «Итого» unless it is an explicit calculation, and «Название, N мл» instead of the baseline « · »
    separator."""
    blocks=[]
    for value in getattr(intent,'answers',[]) or []:
        kind=value['kind']
        if kind=='social':blocks.append(SOCIAL[value['style']])
        elif kind=='policy':blocks.extend(policy_text(op,x) for x in value['topics'])
        elif kind=='catalog':
            text=catalog_text(op,value['items'],value['details'])
            if facts is not None:
                fixed=catalog_text(op,value['items'],value['details'],total=_explicit_calc(value['items'],facts)).replace(' · ',', ')
                if fixed!=text and edits is not None:edits.append('catalog_format')
                text=fixed
            blocks.append(text)
        elif kind=='recipe_preview':blocks.append('Так будет выглядеть вариант:\n'+catalog_text(op,[value['item']],['price','composition']))
        elif kind=='cart_total':
            state=op.store.get_session(customer)
            blocks.append('В корзине пока нет напитков.' if not state['cart'] else '\n'.join(op.line_text(x) for x in state['cart'])+'\nИтого: '+str(op.total(state['cart']))+' ₽.')
        elif kind=='order_status':blocks.append(status_text(op,customer,value.get('order_id'),details=True))
        elif kind=='clarify':
            text=CLARIFY[value['slot']]
            if value.get('code'):text=op.catalog.items[value['code']]['name']+': '+text[0].lower()+text[1:]
            options=value.get('options',[])
            if options:text+=' Варианты: '+', '.join(op.catalog.items[x]['name'] if x in op.catalog.items else op.catalog.modifiers[x]['name'] for x in options)+'.'
            blocks.append(text)
    return blocks


def _code_reply_kind(op,customer,state,intent,*,effects=False):
    """Which stored state the code-owned reply of a no-answers turn follows."""
    data=state.get('dialogue_state') or {}
    pending=active_pending(state)
    cart=state.get('cart') or []
    draft=data.get('draft') or (state.get('selection_draft') or {}).get('items') or []
    if pending is not None and not effects and pending.get('kind') in _PENDING_FACT:return 'pending:'+pending['kind']
    if data.get('unresolved'):return 'unresolved'
    if draft:return 'draft'
    if getattr(intent,'errors',[]) and cart:return 'errors'
    if cart:return 'cart'
    # An own order is not re-announced here: its status is shown only when
    # asked (typed order_status), never next to a withheld model claim.
    if op.store.list_orders(customer,limit=1):return 'after_order'
    return 'empty'


def _code_reply(op,customer,state,kind):
    """Code-owned reply for a turn without typed answers and without any
    executed result: what is stored (live quote, open slot, draft, cart with
    its total) and one question for the next step. Never derived from model
    prose."""
    data=state.get('dialogue_state') or {}
    cart=state.get('cart') or []
    def lines(values,*,priced=False):
        shown=[op.line_text(x if priced else op.catalog.price_line(x['code'],x.get('quantity',1),x.get('modifiers',[]))) for x in values[:5]]
        return '; '.join(shown)+('; ещё позиций: '+str(len(values)-5) if len(values)>5 else '')
    try:
        if kind.startswith('pending:'):
            # compose appends the stored quote summary and the consent prompt.
            return [_PENDING_FACT[kind.split(':',1)[1]]]
        if kind=='unresolved':
            question=CLARIFY.get(data['unresolved'][-1].get('slot'),CLARIFY['selection'])
            draft=data.get('draft') or []
            return [question+('\nОбсуждаемые позиции (ещё не в корзине): '+lines(draft)+'.' if draft else '')]
        if kind=='draft':
            draft=data.get('draft') or (state.get('selection_draft') or {}).get('items') or []
            return ['Обсуждаемые позиции (ещё не в корзине): '+lines(draft)+'.\n'+CLARIFY['selection']]
        if kind=='errors':return ['Уточните нужную часть заказа — остальные выбранные позиции сохранены.']
        if kind=='cart':
            return ['В корзине: '+lines(cart,priced=True)+'. Итого: '+str(op.total(cart))+' ₽.\nЧто-нибудь добавить или перейти к оформлению?']
        if kind=='after_order':return ['Чем ещё помочь? Могу подсказать с выбором напитка.']
    except (KeyError,TypeError,ValueError,IndexError,AttributeError):
        pass
    return [SOCIAL['help']]


_CONSENT_PREFIXES=('p:confirm:','p:cancel:','p:bookconfirm:','p:bookcancel:')


def _quote_summary(op,customer,key):
    """Short composition of the live quote from its stored record, not prose."""
    import json
    try:
        row=op.store._row_session(customer)
        if row is None or row['quote_key']!=key or not row['quote']:return ''
        quote=json.loads(row['quote'])
        lines=[op.line_text(x) for x in quote['lines']]
        total=int(quote['total_rub'])
    except (AttributeError,KeyError,TypeError,ValueError,IndexError):return ''
    if not lines:return ''
    # verified mode words the time by the guest's visit_mode and counts positions; code mode keeps the
    # baseline line byte for byte.
    wording=_wording() if _verified_mode(op) else None
    more=len(lines)-5
    if more>0:shown='; '.join(lines[:5])+('; ещё '+wording.count_ru(more,'позиция') if wording else '; ещё позиций: '+str(more))
    else:shown='; '.join(lines)
    text='Состав к подтверждению: '+shown+'. Итого: '+str(total)+' ₽.'
    notes=quote.get('notes')
    if isinstance(notes,str) and notes.strip():text+=' Пожелания: '+' '.join(notes.split())[:200]+'.'
    # «Да» commits the requested pickup time stored in this quote, so it is
    # repeated from the quote record (never from model prose).
    pickup=quote.get('requested_pickup_at')
    if pickup:
        try:when=datetime.fromisoformat(pickup)
        except (TypeError,ValueError):when=None
        if when is not None and when.tzinfo is not None:
            stamp=when.astimezone(ZONE).strftime('%d.%m в %H:%M')
            mode=_visit_mode(op.store.get_session(customer)) if wording else 'takeaway'
            if when<=datetime.now(when.tzinfo):
                text+=('\nЖелаемое время самовывоза ('+stamp+') уже прошло — укажите новое время.' if mode=='takeaway' else
                       '\nУказанное время ('+stamp+') уже прошло — укажите новое время.')
            elif wording:text+='\n'+((wished_line(when) if mode!='takeaway' else '') or wording.ready_line(mode,stamp))
            else:text+='\nЖелаемое время самовывоза: '+stamp+' по Петербургу; подтверждает кофейня.'
    return text


def wished_line(when):
    """a time earlier than the 15-minute guideline is the guest's wish, not our promise: «за 10 минут не
    обещаем» never stands beside it. '' otherwise. One minute of slack keeps «через 15 минут» an
    ordinary time."""
    if when-datetime.now(timezone.utc)>=timedelta(minutes=14):return ''
    return 'Вы просили к '+when.astimezone(ZONE).strftime('%d.%m в %H:%M')+' по Петербургу; успеем ли, подтвердит кофейня.'


# «Стоимость трёх латте пока не могу уточнить» beside the shown total.
_NO_PRICE=re.compile(r'(?i)(?!.*\b(?:доставк|скидк|десерт))(?=.*\b(?:стоимост|цен[аыу]|сумм|итог))(?=.*\bне\s+(?:могу|можем|получается|получится)\b)(?=.*\b(?:уточнить|назвать|посчитать|рассчитать|подсказать|сказать)\b)')


def _without_no_price(text):
    """The checked reply without its sentences that the shown total has refuted."""
    lines=[' '.join(x for x in re.split(r'(?<=[.!?…])\s+',line) if not _NO_PRICE.match(x)) for line in text.split('\n')]
    return re.sub(r'\n{3,}','\n\n','\n'.join(lines)).strip()


def _append_pending(op,customer,state,result,effects):
    """Live consent prompt and its scoped button (shared by every path)."""
    pending=active_pending(state)
    if isinstance(pending,dict) and not effects:
        prompts={'checkout_quote':('Подтвердите заказ: «да» или кнопкой.','quote_key','Подтвердить заказ','p:confirm:'),
                 'cancel_quote':('Подтвердите отмену заказа: «да» или кнопкой.','cancel_key','Да, отменить заказ','p:cancel:'),
                 'booking_quote':('Подтвердите заявку на столик: «да» или кнопкой.','booking_key','Подтвердить заявку','p:bookconfirm:'),
                 'cancel_booking_quote':('Подтвердите отмену заявки: «да» или кнопкой.','cancel_booking_key','Да, отменить заявку','p:bookcancel:')}
        rows=(result.get('reply_markup') or {}).get('inline_keyboard',[])
        consent=any(str(b.get('callback_data','')).startswith(_CONSENT_PREFIXES) for row in rows for b in row)
        if pending.get('kind') in prompts and not consent:
            # A live consent stays visible even when this answer has its own
            # buttons: the scoped button is merged first, view buttons follow.
            prompt,field,label,prefix=prompts[pending['kind']];key=state.get(field)
            if key:
                summary=_quote_summary(op,customer,key) if pending['kind']=='checkout_quote' else ''
                result['text']+='\n\n'+(summary+'\n' if summary else '')+prompt
                merged=[[{'text':label,'callback_data':prefix+key}]];count=1
                for row in rows:
                    if len(merged)>=25 or count+len(row)>100:break
                    merged.append(row);count+=len(row)
                result['reply_markup']={'inline_keyboard':merged}
        elif pending.get('kind')=='recipe_offer' and not result.get('reply_markup'):
            result['text']+='\n\nИзменить рецепт по показанному варианту? Подтвердите «да» или кнопкой.'
            result['reply_markup']={'inline_keyboard':[[{'text':'Изменить рецепт','callback_data':'p:recipe:'+pending['id']}]]}


def _append_photos(op,customer,intent,result,*,caption_total=True,facts=None):
    """Catalogue photographs and their code caption (shared by every path)."""
    from .paradnaya_executor import _photos
    if _verified_mode(op):return _append_album(op,customer,intent,result,facts,caption_total=caption_total)
    photos=_photos(op,intent)
    if photos:
        result['photo_ids']=list(dict.fromkeys(result.get('photo_ids',[])+photos))[:3]
        if not any(x['kind']=='catalog' for x in (getattr(intent,'answers',None) or [])):
            result['text']+='\n\nВот фото:\n'+catalog_text(op,[op.catalog.price_line(x) for x in photos],['price','composition'],total=caption_total)
        state=op.store.get_session(customer);state['presented_codes']=photos
        if len(photos)==1:state['focus_code']=photos[0]
        op.store.save_session(customer,state,expected_version=state['version'])


def compose(op,customer,intent,canonical=None,*,extra='',effects=False,voice=None):
    verified=_verified_mode(op)
    if verified:
        guest=voice.get('guest') if isinstance(voice,dict) and isinstance(voice.get('guest'),dict) else None
        op._oc_notes={'customer':customer,'variants':{},'identity':[],'guest':guest}
    if isinstance(voice,dict) and voice.get('mode')=='verified':
        result=_compose_voice(op,customer,intent,canonical,extra=extra,effects=effects,voice=voice)
    else:result=_compose_f6(op,customer,intent,canonical,extra=extra,effects=effects)
    if verified:_finish_verified(op,customer,result)
    return result


# Only in the verified reply mode (observe and KOFE_REPLY_MODE verified); KOFE_REPLY_MODE=code and enforce
# keep the baseline text byte for byte. Wording comes from core/paradnaya_wording.py; when a variant does not
# fit (placeholder, question form) the baseline line stays.

ALBUM_MAX=6
_CAPTION_MAX=1024
_PHOTOS_ABOVE='Фото — выше в переписке.'
_IDENTITY_KINDS=frozenset({'is_bot','is_human','who_made','which_model','name','memory'})
# A model sentence about the assistant itself; on an about_bot turn the pool
# answer replaces it (the rest of the checked reply stays).
_IDENTITY_SENTENCE=re.compile(r'(?<![^\W\d_])(?:бот\w*|ии|нейросет\w*|нейронк\w*|искусственн\w*|робот\w*|человек\w*|живой|живая|'
    r'помощни\w*|ассистент\w*|модел\w*|gpt|гпт|chatgpt|openai|claude|anthropic|gemini|llm|разработ\w*|создал\w*|сделал\w*|'
    r'запомн\w*|помню|помнить|зовут|имя|о\s+себе|технически\w*\s+подробност\w*)(?![^\W\d_])',re.I)
_VERIFIED_ERRORS=(KeyError,IndexError,ValueError,TypeError,AttributeError,OSError)


def _verified_mode(op):
    """observe + KOFE_REPLY_MODE verified; code mode and enforce are the baseline."""
    if getattr(op,'semantic_guards','enforce')!='observe':return False
    from .paradnaya_understanding import reply_mode
    return reply_mode()[0]=='verified'


def _wording():
    try:
        from . import paradnaya_wording
    except ImportError:return None
    return paradnaya_wording


def _visit_mode(state):
    """'takeaway' only from the guest's own words, else 'unknown'."""
    try:
        from .paradnaya_state import visit_mode
        value=visit_mode(state)
    except ImportError:
        raw=state.get('visit_mode') if isinstance(state,dict) else None
        value=raw.get('value') if isinstance(raw,dict) else None
    except _VERIFIED_ERRORS:value=None
    return 'takeaway' if value=='takeaway' else 'unknown'


def _notes(op):
    notes=getattr(op,'_oc_notes',None)
    if not isinstance(notes,dict):notes=op._oc_notes={'customer':None,'variants':{},'identity':[]}
    return notes


def _turn_seed(op,customer,state):
    data=state.get('dialogue_state') if isinstance(state.get('dialogue_state'),dict) else {}
    turn=getattr(op,'current_turn_id',None) or data.get('current_turn') or 'r'+str(data.get('revision',0))+'v'+str(state.get('version',0))
    return str(customer)+':'+str(turn)


def _variant_ok(value,default,check):
    if not isinstance(value,str) or not value.strip() or len(value)>300 or '{' in value or '}' in value:return False
    # A question stays a question (a variant may add a short note after it).
    if ('?' in value)!=('?' in default):return False
    return check is None or bool(check(value))


def _variant(op,state,key,default,*,check=None,**fmt):
    """pick(key) for a code phrase: deterministic by conversation+turn, never the variant used last time
    for this key; the baseline line when it does not fit."""
    wording=_wording()
    if wording is None:return default
    notes=_notes(op)
    if key in notes['variants']:return notes['variants'][key]
    last=state.get('last_variant') if isinstance(state.get('last_variant'),dict) else {}
    avoid=last.get(key) if isinstance(last.get(key),str) else None
    seed=_turn_seed(op,notes.get('customer'),state);text=None
    for attempt in range(4):
        try:value=wording.pick(key,seed=seed if not attempt else seed+':'+str(attempt),avoid=avoid,**fmt)
        except _VERIFIED_ERRORS:return default
        if not _variant_ok(value,default,check):return default
        text=value.strip()
        if text!=avoid:break
    notes['variants'][key]=text
    return text


def _count_ru(count,noun,fallback):
    wording=_wording()
    try:return wording.count_ru(count,noun) if wording else fallback
    except _VERIFIED_ERRORS:return fallback


def _guests_on(guests):
    """«столик на N гостей»: accusative of an animate noun (1, 21 -> «гостя», otherwise the genitive plural
    for 1..20); the baseline text for 1..20."""
    if guests%10==1 and guests%100!=11:return str(guests)+' гостя'
    if guests%10 in (2,3,4) and guests>20 and guests%100 not in (12,13,14):return _count_ru(guests,'гость',str(guests)+' гостя')
    return str(guests)+' гостей'


def _browse_category(intent):
    value=getattr(intent,'browse_category',None)
    return value if isinstance(value,str) and _TRACE_CODE.fullmatch(value) else None


def _category_list(op,category):
    """Catalogue codes of a browse category; None when unknown. Only a filter for the executor's choice:
    render never starts a browse."""
    if not isinstance(category,str):return None
    for name,attr in (('paradnaya_facts_context','browse_categories'),('paradnaya_plan','_categories')):
        try:
            module=__import__(__package__+'.'+name,fromlist=[attr])
            entry=getattr(module,attr)(op.catalog).get(category)
        except (ImportError,)+_VERIFIED_ERRORS:continue
        if isinstance(entry,dict) and isinstance(entry.get('codes'),(list,tuple)):
            return [x for x in entry['codes'] if isinstance(x,str)]
    return None


def _has_photo(op,code):
    photos=getattr(op.catalog,'photos',None)
    item=op.catalog.items.get(code) or {}
    return not isinstance(photos,dict) or item.get('photo_id',code) in photos


def _shown_codes(state,facts):
    values=[]
    for source in ((facts or {}).get('shown_photo_codes'),state.get('shown_photo_codes')):
        if isinstance(source,(list,tuple)):values+=[x for x in source if isinstance(x,str)]
    return set(values)


def _album_caption(op,codes,more):
    """«Название — цена ₽» per photo (price_line), then «есть ещё: …»; ≤1024."""
    lines=[]
    for code in codes:
        line=op.catalog.price_line(code)
        lines.append(line['name']+' — '+str(line['unit_price_rub'])+' ₽')
    text='\n'.join(lines)
    if more:text+='\nесть ещё: '+', '.join(more)
    if len(text)>_CAPTION_MAX:text=text[:_CAPTION_MAX-1].rstrip(' ,')+'…'
    return text


def _append_album(op,customer,intent,result,facts,*,caption_total=True):
    """up to six photos as one album, verified mode only.

    * Browse: only photos of that category, minus photos already shown in this conversation; foreign model
      photo_codes are dropped; nothing new -> no photos, «фото выше». A guest message that is no question
      («хочу кофе») gets no showcase even with browse_photos.
    * A browse the executor withdrew (trace browse_suppressed, or no
      browse_photos) adds no photos.
    * Other photos (model photo_codes, canonical photo_ids) never repeat a
      code from shown_photo_codes, unless the guest explicitly asks to see a
      drink («покажите…», «как выглядит…»).
    The list goes into album_caption; the text repeats it only for a single photo."""
    from .paradnaya_executor import _photos
    state=op.store.get_session(customer)
    trace=op._trace if isinstance(getattr(op,'_trace',None),dict) else {}
    render=trace.setdefault('render',{}) if trace else {}
    guest=_notes(op).get('guest')
    request=bool(guest and guest.get('photo_request'))
    shown=_shown_codes(state,facts)
    info=getattr(intent,'browse_photos',None)
    more=[];above=False
    # an explicit request («как выглядит чёрный чай?») may show ONE drink from an album again as its own
    # photo, once; a repeated «Как выглядят?» of the same album or of that single photo is «фото выше».
    try:
        from .paradnaya_state import single_photo_codes
        singles=set(single_photo_codes(state))
    except ImportError:singles=set()
    def again(codes):
        codes=[x for x in codes if isinstance(x,str)]
        return {x for x in codes if request and len(set(codes))==1 and x not in singles}
    asked=[x for x in result.get('photo_ids') or [] if isinstance(x,str)]
    canonical=[x for x in asked if x not in shown or x in again(asked)]
    if isinstance(info,dict):
        if guest is not None and not guest.get('browse_question'):
            fresh=[];render['browse_intent']=True
        else:
            # Exactly the executor's choice, minus foreign codes (model photo_codes outside the browsed
            # category) and photos the guest has already seen.
            category=_category_list(op,info.get('category') or _browse_category(intent))
            codes=[x for x in info.get('codes') or [] if isinstance(x,str)]
            fresh=[x for x in dict.fromkeys(codes) if x in op.catalog.items and _has_photo(op,x) and x not in shown
                   and (category is None or x in category)][:ALBUM_MAX]
            more=[x for x in info.get('more') or [] if isinstance(x,str)][:20]
            if len(fresh)!=len(codes):
                render['browse_filtered']=len(codes)-len(fresh)
                if category is not None:
                    # Dropped slots are refilled from the same category only
                    # (never already shown); «есть ещё» follows the category.
                    queue=fresh+[x for x in category if x in op.catalog.items and _has_photo(op,x)
                                 and x not in shown and x not in fresh]
                    fresh=queue[:ALBUM_MAX]
                    more=[op.catalog.items[x]['name'] for x in queue[ALBUM_MAX:]]
            above=not fresh and (info.get('all_shown') is True or category is None
                                 or all(x in shown for x in category if _has_photo(op,x)))
    elif trace.get('browse_suppressed') or _browse_category(intent):
        fresh=[]
    else:
        wanted=[x for x in dict.fromkeys(_photos(op,intent)) if _has_photo(op,x)]
        repeat=again(wanted)
        fresh=[x for x in wanted if x not in shown or x in repeat]
        above=bool(wanted) and not fresh and (guest is None or request)
    if isinstance(info,dict):
        # The executor copies browse_photos['more'] into album_more after
        # compose: it gets what is really shown and what really remains.
        try:info['codes']=list(fresh);info['more']=list(more);info['all_shown']=bool(above)
        except TypeError:pass
    if above:
        if 'выше' not in (result.get('text') or ''):result['text']=(result.get('text') or '').rstrip()+'\n\n'+_PHOTOS_ABOVE
        render['photos_above']=True
    if result.get('photo_ids') and len(canonical)!=len(result['photo_ids']):
        result['photo_ids']=canonical;render['photos_shown_dropped']=True
    codes=list(dict.fromkeys(canonical+fresh))
    if not codes:return
    sent=codes[:ALBUM_MAX]
    more=[op.catalog.items[x]['name'] for x in codes[ALBUM_MAX:] if x in op.catalog.items]+[x for x in more if x]
    result['photo_ids']=sent
    result['album_caption']=_album_caption(op,[x for x in sent if x in op.catalog.items],more)
    result['album_more']=more
    render['album']={'photos':len(sent),'more':len(more)}
    if fresh:
        if len(fresh)==1 and len(sent)==1 and not any(x['kind']=='catalog' for x in (getattr(intent,'answers',None) or [])):
            result['text']+='\n\nВот фото:\n'+catalog_text(op,[op.catalog.price_line(x) for x in fresh],['price','composition'],total=caption_total)
        state['presented_codes']=fresh[:ALBUM_MAX]
        if len(fresh)==1:state['focus_code']=fresh[0]
    # The album codes go into the slot in the same session save as presented_codes: a repeated browse is «фото
    # выше».
    _note_shown(state,sent)
    if len(sent)==1:
        try:
            from .paradnaya_state import note_single_photo
            note_single_photo(state,sent)
        except ImportError:pass
    op.store.save_session(customer,state,expected_version=state['version'])


def _note_shown(state,codes):
    try:
        from .paradnaya_state import note_shown_photos
    except ImportError:
        values=[x for x in state.get('shown_photo_codes') or [] if isinstance(x,str)] if isinstance(state.get('shown_photo_codes'),list) else []
        state['shown_photo_codes']=(values+[x for x in codes if x not in values])[-100:]
        return
    try:note_shown_photos(state,list(codes))
    except _VERIFIED_ERRORS:pass


# Guest-text flags (computed in build_voice from the guest's own words).
_ABOUT_SELF=re.compile(r'(?<![^\W\d_])(?:бот\w*|нейросет\w*|нейронк\w*|ии|chatgpt|gpt|гпт|робот\w*|'
    r'кто\s+(?:ты|вы|тебя|вас)|(?:ты|вы)\s+(?:живой|живая|живые|человек|робот|модел\w*)|живой\s+человек|'
    r'(?:какая|что\s+за)\s+(?:ты\s+|вы\s+)?модел\w*)(?![^\W\d_])')
_PHOTO_REQUEST=re.compile(r'(?<![^\W\d_])(?:покаж\w*|показат\w*|как\s+выгляд\w*|фото\w*|фотк\w*|картинк\w*|изображени\w*)')
_PHOTO_REFUSAL=re.compile(r'(?<![^\W\d_])(?:не|без)\s+(?:\w+\s+){0,2}(?:фото|фотк|картин|изображ|показ)')
_BROWSE_QUESTION=re.compile(r'\?|(?<![^\W\d_])(?:что|какой|какая|какое|какие|каких|чем|есть|покаж\w*|посмотр\w*|меню|ассортимент\w*|выбор)(?![^\W\d_])')


def guest_flags(text):
    """Code flags from the guest's own message (no meaning parse beyond them): about_self (a question about
    the assistant), about_kind (its pool kind, only when there is one: a net when the model gives no
    about_bot), photo_request (an explicit request to see a drink), browse_question (a question, not
    «хочу кофе»)."""
    low=' '.join(str(text if isinstance(text,str) else '').casefold().replace('ё','е').split())
    wording=_wording();kind=wording.identity_kind(text) if wording else None
    about=bool(_ABOUT_SELF.search(low)) or bool(wording and wording.about_self(text))
    return {**({'about_kind':kind} if kind else {}),'about_self':about,
            **({'table':True} if re.search(r'(?<![^\W\d_])(?:стол(?:ик\w*|а|у|ом|е)?|брон\w*)(?![^\W\d_])',low) else {}),
            'photo_request':bool(_PHOTO_REQUEST.search(low)) and not _PHOTO_REFUSAL.search(low),
            'browse_question':bool(_BROWSE_QUESTION.search(low))}


_IDENTITY_HELP='Помогу выбрать напиток и оформить заказ.'
_IDENTITY_CUT=frozenset({'identity_claim'})


def _self_context(op,intent,voice):
    """The turn is about the assistant: about_bot, a cut claim about itself,
    or the guest's own question about a bot/human/model."""
    if getattr(intent,'about_bot',None) in _IDENTITY_KINDS:return True
    trace=voice.get('trace') if isinstance(voice,dict) and isinstance(voice.get('trace'),dict) else {}
    for key in ('violations','violations_after_repair','soft_violations'):
        if _IDENTITY_CUT&set(x for x in trace.get(key) or [] if isinstance(x,str)):return True
    guest=voice.get('guest') if isinstance(voice,dict) else None
    return bool(isinstance(guest,dict) and guest.get('about_self'))


def _neutral_lines(op):
    try:name=str(op.catalog.data['business']['name']).strip()
    except (AttributeError,KeyError,TypeError):name=''
    lines=['Я цифровой помощник кофейни «'+name+'».','Это автоматический помощник кофейни «'+name+'».'] if name else \
          ['Я цифровой помощник кофейни.','Это автоматический помощник кофейни.']
    return lines+['Отвечает цифровой помощник кофейни.']


def _previous_reply(state):
    """The bot's previous delivered reply in this conversation (history)."""
    history=state.get('history') if isinstance(state.get('history'),list) else []
    for entry in reversed(history):
        if isinstance(entry,dict) and entry.get('role')=='assistant' and isinstance(entry.get('content'),str):
            return '\n'.join(x for x in entry['content'].split('\n') if not (x.startswith('[') and x.endswith(']'))).strip()
    return ''


def _neutral_identity(op,state,avoid=None):
    """An honest neutral line (no name, no model): not the one of the previous reply."""
    import hashlib
    lines=_neutral_lines(op)
    previous=_previous_reply(state) if avoid is None else avoid
    start=int(hashlib.sha256(_turn_seed(op,_notes(op).get('customer'),state).encode('utf-8')).hexdigest(),16)%len(lines)
    for step in range(len(lines)):
        line=lines[(start+step)%len(lines)]
        if line not in previous:return line
    return lines[start]


# A repeated reply is rephrased only when it is plain speech, never a code
# block (cart, quote, order/booking status, consent prompt).
_CODE_BLOCK=re.compile(r'₽|№|Итого|Состав|[Кк]орзин|[Зз]аявк|[Пп]одтверд|«да»|\d')
def _social_alt():
    # Only the stub the guest saw several times in a row; the code-owned help/ask lines stay exact (fallback
    # contract).
    return {SOCIAL['acknowledge']:('Поняла. Давайте по порядку.','Хорошо, разберёмся вместе.')}


def _unrepeated(op,state,text):
    """the same speech as the previous bot reply is said differently (identity -> another neutral line,
    social -> another wording)."""
    previous=_previous_reply(state)
    if not previous or text.strip()!=previous or _CODE_BLOCK.search(text):return text
    render=op._trace.setdefault('render',{}) if isinstance(getattr(op,'_trace',None),dict) else {}
    sentences=[x for x in re.split(r'(?<=[.!?…])\s+',text.strip()) if x]
    if any(_said_identity(x,'memory') or x in _neutral_lines(op) for x in sentences):
        rest=[x for x in sentences if not (_said_identity(x,'memory') or x in _neutral_lines(op))]
        render['repeat_rephrased']='identity'
        return ' '.join([_neutral_identity(op,state,avoid=previous)]+rest)
    for line,options in _social_alt().items():
        if text.strip()==line:
            render['repeat_rephrased']='social'
            return next(x for x in options if x!=previous)
    return text


def _identity_kind(op,intent):
    """about_bot of the model, else the kind read from the guest's own words."""
    kind=getattr(intent,'about_bot',None)
    if kind in _IDENTITY_KINDS:return kind
    guest=_notes(op).get('guest')
    kind=guest.get('about_kind') if isinstance(guest,dict) else None
    return kind if kind in _IDENTITY_KINDS else None


def _identity_reply(op,state,intent,text,*,ask=True):
    """(text, kind) — the approved pool answer first, then the rest of the checked reply without its own
    sentences about the assistant, then at most one question (ask=False or a live step leaves none of
    the pool's, so «да» answers only that step). The pool is off, exhausted or the turn is not about the
    assistant -> (text, None)."""
    kind=_identity_kind(op,intent)
    if kind is None:return text,None
    wording=_wording();notes=_notes(op)
    if wording is None:return text,None
    used=[x for x in state.get('identity_used') or [] if isinstance(x,str)] if isinstance(state.get('identity_used'),list) else []
    try:
        if not wording.identity_pool_enabled():return text,None
        answer=wording.identity_answer(kind,seed=_turn_seed(op,notes.get('customer'),state),used=used+notes['identity'])
    except _VERIFIED_ERRORS:return text,None
    if not isinstance(answer,str) or not answer.strip():
        # Exhausted: the model's own checked words, but not a pool phrase
        # copied from the history (no repeat in one conversation).
        return wording.without_used(text,used),None
    notes['identity'].append(answer)
    ask=ask and active_pending(state) is None
    return wording.identity_join(answer,wording.without_self_talk(text,kind),ask=ask),kind


def _said_identity(text,kind=None):
    """The reply itself says what the assistant is («на 4 человек» does not)."""
    wording=_wording()
    return wording.is_self_talk(text,kind) if wording else bool(_IDENTITY_SENTENCE.search(text))


# net for code templates outside this file (executor, Operator, dialogue modes) and model prose: with
# visit_mode unknown nothing says «самовывоз».
_PICKUP_READY=re.compile(r'Желаемое время самовывоза: ([^\n]+?) по Петербургу; подтверждает кофейня\.')
_PICKUP_PAST=re.compile(r'Желаемое время самовывоза \(([^)\n]+)\)')
_PICKUP_STAMP=re.compile(r'(?m)^Самовывоз: (\d{1,2}\.\d{1,2}(?: в)? \d{1,2}:\d{2})\.?$')
_PICKUP_ADDRESS=re.compile(r'(?m)^Самовывоз: ([^\n]+?)\.?$')
_PICKUP_CLOCK=re.compile(r', самовывоз([^,.;:\n]{0,20}?) к (\d{1,2}:\d{2})')
_PICKUP_TIME=re.compile(r'([Вв])ремя самовывоза')
_PICKUP_WORD=re.compile(r'самовывоз',re.I)
# «5 гостя» in a nominative position (not after a preposition).
_PLURAL=re.compile(r'(?<![\d.,:])(?<!на )(?<!для )(?<!из )(?<!от )(?<!до )(?<!без )(\d+) '
                   r'(гост(?:ь|я|ей)|напит(?:ок|ка|ков)|позици(?:я|и|й)|порци(?:я|и|й))(?![^\W\d_])')
_NOUNS={'гост':'гость','напит':'напиток','позици':'позиция','порци':'порция'}
_MORE_POSITIONS=re.compile(r'ещё позиций: (\d+)')


def _neutral_pickup(text,mode,wording):
    if mode=='takeaway' or not _PICKUP_WORD.search(text):return text
    text=_PICKUP_READY.sub(lambda m:wording.ready_line(mode,m[1]),text)
    text=_PICKUP_PAST.sub(lambda m:'Указанное время ('+m[1]+')',text)
    text=_PICKUP_STAMP.sub(lambda m:wording.ready_line(mode,m[1]),text)
    text=_PICKUP_ADDRESS.sub(lambda m:wording.address_line(mode,m[1]),text)
    text=_PICKUP_CLOCK.sub(lambda m:', приготовим'+m[1]+' к '+m[2],text)
    return _PICKUP_TIME.sub(lambda m:m[1]+'ремя',text)


def _plurals(text,wording):
    def noun(m):
        lemma=next(v for k,v in _NOUNS.items() if m[2].startswith(k))
        return wording.count_ru(int(m[1]),lemma)
    text=_PLURAL.sub(noun,text)
    return _MORE_POSITIONS.sub(lambda m:'ещё '+wording.count_ru(int(m[1]),'позиция'),text)


# Code questions with variants: exact the baseline lines only. The consent hint («да» или кнопкой) and the
# scoped button stay separate code lines/markup.
_VARIANT_LINES={'Добавить эти напитки в корзину?':'offer_add_q','Добавить в корзину?':'offer_add_q',
                'Отправить заказ?':'send_order_q','Добавлено. Текущая корзина:':'added_to_cart'}
_SUFFIXES=((' Отправить заявку?','table_request_q',lambda v:'заявк' in v.casefold()),
           (' Добавить в корзину?','offer_add_q',lambda v:'корзин' in v.casefold()))
_PLACE_NOTE='Наличие места подтвердит кофейня.'


def _vary(op,state,text):
    lines=text.split('\n')
    for index,line in enumerate(lines):
        if line in _VARIANT_LINES:
            check=(lambda v:v.rstrip().endswith(':')) if line.endswith(':') else None
            lines[index]=_variant(op,state,_VARIANT_LINES[line],line,check=check)
            continue
        for suffix,key,check in _SUFFIXES:
            if line.endswith(suffix) and line!=suffix.strip():
                head=line[:-len(suffix)]
                value=_variant(op,state,key,suffix.strip(),check=check)
                if _PLACE_NOTE in head:value=' '.join(value.replace(_PLACE_NOTE,'').split()) or suffix.strip()
                lines[index]=head+' '+value
                break
    return '\n'.join(lines)


def _finish_verified(op,customer,result):
    """Verified-mode wording over the whole reply, then the turn's variant and identity notes are stored
    (slots last_variant / identity_used)."""
    wording=_wording()
    try:state=op.store.get_session(customer)
    except _VERIFIED_ERRORS:return
    text=result.get('text')
    if wording is not None and isinstance(text,str) and text:
        mode=_visit_mode(state)
        try:
            text=_plurals(_neutral_pickup(text,mode,wording),wording)
            early=state.get('requested_pickup_at') if mode!='takeaway' else None
            if early:
                # the lines of the executor (offer, draft) carry the same time.
                when=datetime.fromisoformat(early);wish=wished_line(when)
                if wish:text=text.replace(wording.ready_line(mode,when.astimezone(ZONE).strftime('%d.%m в %H:%M')),wish)
            text=_vary(op,state,text)
        except _VERIFIED_ERRORS:text=result['text']
        if mode!='takeaway' and _PICKUP_WORD.search(text) and isinstance(getattr(op,'_trace',None),dict):
            op._trace.setdefault('render',{})['pickup_word_left']=True
        result['text']=_unrepeated(op,state,text)
    if result.get('photo_ids') and 'album_caption' not in result:
        codes=[x for x in result['photo_ids'] if isinstance(x,str) and x in op.catalog.items]
        if codes:result['album_caption']=_album_caption(op,codes[:ALBUM_MAX],[]);result.setdefault('album_more',[])
    _save_notes(op,customer)


def _save_notes(op,customer):
    notes=_notes(op)
    if not notes['variants'] and not notes['identity'] and not notes.get('table_said'):return
    try:
        state=op.store.get_session(customer)
        try:from .paradnaya_state import note_variant
        except ImportError:note_variant=None
        for key,text in notes['variants'].items():
            if note_variant is not None:
                try:
                    value=note_variant(state,key,text)
                    if isinstance(value,dict):state=value
                    continue
                except _VERIFIED_ERRORS:pass
            last=state.get('last_variant') if isinstance(state.get('last_variant'),dict) else {}
            last[key]=text;state['last_variant']=last
        if notes['identity']:
            used=[x for x in state.get('identity_used') or [] if isinstance(x,str)] if isinstance(state.get('identity_used'),list) else []
            state['identity_used']=(used+notes['identity'])[-20:]
        if notes.get('table_said'):state['table_reminded']=_table_mark(state)
        op.store.save_session(customer,state,expected_version=state['version'])
    except _VERIFIED_ERRORS:pass
    notes['variants']={};notes['identity']=[];notes['table_said']=False


def _compose_f6(op,customer,intent,canonical=None,*,extra='',effects=False,facts=None,edits=None):
    """The baseline compose body, unchanged (facts=None); also the base of the voice fallback, where facts
    switches catalogue format (answer_blocks)."""
    from .paradnaya_executor import _reply_edit
    state=op.store.get_session(customer)
    typed=getattr(intent,'answers',None) is not None
    op._trace['render']={'schema':1,'render_path':'typed' if typed else 'legacy_no_answers','typed':typed,
        'answer_kinds':[x['kind'] for x in getattr(intent,'answers',[]) or []],
        'answer_errors':list(dict.fromkeys(getattr(intent,'render_errors',[])))[:8],
        'canonical_result':bool(canonical),'raw_reply_used':False}
    if typed:blocks=answer_blocks(op,customer,intent,facts=facts,edits=edits)
    else:
        # No typed answers: model prose is never shown; the guest sees the
        # same code-owned blocks as a typed empty answer.
        blocks=[]
    result=dict(canonical) if canonical else op.result('')
    if result.get('text'):blocks.append(result['text'])
    if extra:blocks.append(extra)
    blocks=list(dict.fromkeys(x.strip() for x in blocks if isinstance(x,str) and x.strip()))
    if not blocks and not typed:
        kind=_code_reply_kind(op,customer,state,intent,effects=effects)
        op._trace['render']['code_reply']=kind
        blocks=_code_reply(op,customer,state,kind)
    if not blocks:
        if getattr(intent,'errors',[]):blocks=['Уточните нужную часть заказа — остальные выбранные позиции сохранены.']
        elif state.get('cart'):blocks=['Корзина сохранена. Можно уточнить состав или перейти к оформлению.']
        else:blocks=[SOCIAL['help']]
    result['text']='\n\n'.join(blocks)
    _append_pending(op,customer,state,result,effects)
    # A photo save changes only presented/focus codes, never last_action.
    _append_photos(op,customer,intent,result,facts=facts)
    if canonical and canonical.get('text'):_reply_edit(op,'append_quote' if state.get('last_action')=='quote' else 'append_cart','canonical_result')
    return result


# The integration layer has already checked, repaired or trimmed customer_reply against FACTS and the effects
# of this turn; here it is only placed in front of the structural code blocks. Nothing below changes a cart, a
# pending action or an order.

_VOICE_PATHS=('verified','repaired','trimmed')
_DRAFT_MARK='Обсуждаемые позиции (ещё не в корзине):'
_DESSERTS='Десертов в предоставленном меню нет.'
_GENERAL_QUESTION='Что ещё добавить или что изменить?'
_ASK_DRINK='Какой напиток подсказать? Назовите его — проверю по меню и подскажу цену.'
_CLARIFY_SLOTS={text:slot for slot,text in CLARIFY.items()}
_TRACE_CODE=re.compile(r'[a-z][a-z0-9_]{0,39}')


def _voice_effects(value):
    if isinstance(value,(set,frozenset,list,tuple)):return frozenset(x for x in value if isinstance(x,str))
    return frozenset()


def _count(value):
    return value if type(value) is int and value>=0 else None


def _codes(value):
    if not isinstance(value,(list,tuple)):return []
    return list(dict.fromkeys(x for x in value if isinstance(x,str) and _TRACE_CODE.fullmatch(x)))[:20]


def _numbers(value,depth=0):
    """Usage/cost numbers only (token counts, cost); text never reaches trace."""
    if value is None or isinstance(value,bool):return value
    if isinstance(value,(int,float)):return value
    if depth>=3:return None
    if isinstance(value,dict):
        out={}
        for key,item in list(value.items())[:20]:
            if isinstance(key,str) and _TRACE_CODE.fullmatch(key):
                item=_numbers(item,depth+1)
                if item is not None:out[key]=item
        return out
    if isinstance(value,(list,tuple)):
        return [x for x in (_numbers(item,depth+1) for item in value[:10]) if x is not None]
    return None


def _voice_trace(voice,path,facts):
    """trace.render schema 2: codes and numbers only, no guest or model text.

    render_path keeps its baseline meaning (typed | legacy_no_answers, set by the caller); the voice
    path is voice_path."""
    raw=voice.get('trace') if isinstance(voice.get('trace'),dict) else {}
    latency=raw.get('latency_ms') if isinstance(raw.get('latency_ms'),dict) else {}
    render={'schema':2,'reply_mode':'verified','voice_path':path,
            'violations':_codes(raw.get('violations')),
            'violations_after_repair':_codes(raw.get('violations_after_repair')),
            'repair_called':raw.get('repair_called') is True,'repair_ok':raw.get('repair_ok') is True,
            'trimmed_sentences':_count(raw.get('trimmed_sentences')) or 0,'fallback_kinds':[],
            'latency_ms':{'understanding':_count(latency.get('understanding')) or 0,'repair':_count(latency.get('repair'))},
            'facts_chars':_count(raw.get('facts_chars')) or 0,
            'facts_truncated':raw.get('facts_truncated') is True or facts.get('truncated') is True}
    usage=_numbers(raw.get('usage'))
    if usage:render['usage']=usage
    if voice.get('voice_path',voice.get('render_path'))!=path:render['voice_path_coerced']=True
    return render


def _display(value):
    """Name of an absent item: letters, spaces and hyphens only, at most 40."""
    text=' '.join(re.sub(r'[^A-Za-zА-Яа-яЁё \-]',' ',value if isinstance(value,str) else '').split())[:40].strip(' -')
    return text[:1].upper()+text[1:]


def _not_found(facts):
    return [x for x in (facts.get('not_found') or []) if isinstance(x,dict)][:3]


def _option_line(op,option):
    """A real modifier named by FACTS (milk replacement), priced by the catalogue."""
    if not isinstance(option,dict) or not isinstance(option.get('name'),str):return ''
    wanted=option['name'].strip().casefold()
    for value in op.catalog.modifiers.values():
        name=str(value.get('name','')) if isinstance(value,dict) else ''
        if name.strip().casefold()==wanted and type(value.get('price_rub')) is int:
            return name[:1].lower()+name[1:]+' — +'+str(value['price_rub'])+' ₽'
    return ''


def not_in_menu_text(op,facts):
    """Answer kind not_in_menu: «<display> у нас нет. Из похожего: A — N ₽, B — M ₽. Что выберете?».

    Names come from FACTS (already sanitised there, re-sanitised here); every
    alternative must be a catalogue code and is priced only by price_line."""
    sentences=[];seen=set()
    for entry in _not_found(facts):
        name=_display(entry.get('display'))
        if not name or name.casefold() in seen:continue
        seen.add(name.casefold())
        similar={}
        for alt in entry.get('alternatives') or []:
            code=alt.get('code') if isinstance(alt,dict) else None
            if isinstance(code,str) and code in op.catalog.items and code not in similar:
                line=op.catalog.price_line(code);similar[code]=line['name']+' — '+str(line['unit_price_rub'])+' ₽'
            if len(similar)>=3:break
        text=name+' у нас нет.'
        option=_option_line(op,entry.get('option_alternative')) if not similar else ''
        if similar:text+=' Из похожего: '+', '.join(similar.values())+'.'
        elif option:text+=' Из похожего: '+option+'.'
        elif entry.get('category')=='food':text+=' В меню только напитки.'
        sentences.append(text)
    return ' '.join(sentences)+' Что выберете?' if sentences else ''


def _fold(value):
    """Case, ё and doubled letters folded («Фрапучино» ~ «фраппучино»)."""
    return re.sub(r'(.)\1+',r'\1',(value if isinstance(value,str) else '').casefold().replace('ё','е'))


def _stems(value):
    words=[x for x in re.findall(r'[a-zа-я]+',_fold(value)) if len(x)>=4]
    return [x[:max(4,len(x)-3)] for x in words[:1]]


def _unanswered(facts,text):
    """not_found entries the checked reply does not mention at all."""
    low=_fold(text)
    return [x for x in _not_found(facts)
            if not any(stem in low for stem in _stems(x.get('display'))+_stems(x.get('q')))]


_NOT_A_QUESTION=frozenset({'decline','smalltalk','challenge'})


def _catalog_ops(intent):
    return [x for x in getattr(intent,'operations',None) or []
            if getattr(x,'op',None)=='catalog_question' and isinstance(getattr(x,'data',None),dict)]


def _is_question(intent):
    """The guest asks something, as far as code knows without the text: the
    plan marks the turn as a question, or a catalogue question has a
    price/composition topic. Consent («да»), refusal and thanks are not
    questions: declined/smalltalk, or no such mark (a bare catalogue operation
    with topic «other» is no evidence — gate plans put it on «Да»)."""
    act=getattr(intent,'speech_act',None)
    if act=='question':return True
    if act in _NOT_A_QUESTION:return False
    return any(x.data.get('topic') in {'price','composition'} for x in _catalog_ops(intent))


def _menu_question(intent,facts):
    """An availability/price question that names no existing item: a question with an item-less catalogue
    operation («есть?», «сколько стоит?»), or a question about items carried from the previous turn."""
    if not _is_question(intent) or _fresh_mentioned(facts):return False
    if any(not x.data.get('items') for x in _catalog_ops(intent)):return True
    return any(isinstance(x,dict) and x.get('carried') is True for key in ('mentioned','not_found') for x in facts.get(key) or [])


_SUBSTITUTED=frozenset({'cart_changed','draft_changed'})


def _shown_absent(facts,intent,tokens=frozenset()):
    """Absent items to name. On a question: all of them. Otherwise only this message's own ones (a carried
    item is never repeated after «да», a refusal or thanks), and none when the cart or draft changed on
    this turn with nothing left open — the guest already chose instead («Тогда какао вместо фрапучино»).
    A first mention leaves the absent item unresolved («Латте и фрапучино»: draft changed, replacement
    open) and is named."""
    if _is_question(intent):return _not_found(facts)
    if tokens&_SUBSTITUTED and not getattr(intent,'unresolved',None) and not getattr(intent,'needs_clarification',False):return []
    return [x for x in _not_found(facts) if x.get('carried') is not True]


def _explicit_calc(items,facts):
    """«Итого» outside a cart/quote only for an explicit calculation: more than
    one cup of a position, or exactly the positions the guest counted."""
    try:
        if any(int(x.get('quantity',1))>1 for x in items):return True
        counted={x.get('code') for x in facts.get('quantities') or [] if isinstance(x,dict)}
        return bool(items) and all(x.get('code') in counted for x in items)
    except (TypeError,ValueError,AttributeError):return False


def _take(text,block):
    index=text.find(block) if block else -1
    if index<0:return text,False
    return text[:index]+text[index+len(block):],True


def _cart_total_text(op,customer):
    lines=op.store.get_session(customer)['cart']
    return ('\n'.join(op.line_text(x) for x in lines)+'\nИтого: '+str(op.total(lines))+' ₽.') if lines else 'В корзине пока нет напитков.'


def _extra_parts(op,customer,intent,extra,facts):
    """Split the executor's extra text into the blocks it was built from.

    Known blocks are recomputed with the same code and taken out exactly; the
    draft summary always closes extra; a CLARIFY line is a code question. The
    remainder (withdrawal notice, add-offer, refusals) stays as is."""
    text=extra if isinstance(extra,str) else ''
    parts={'draft':False,'cart':[],'status':[],'calc':[],'catalog':[],'desserts':False,'clarify':[],'misc':[]}
    index=text.find(_DRAFT_MARK)
    if index>=0:text=text[:index];parts['draft']=True
    for operation in getattr(intent,'operations',None) or []:
        name=getattr(operation,'op',None);data=getattr(operation,'data',None)
        if not isinstance(data,dict):continue
        try:
            if name=='cart_total':
                block=_cart_total_text(op,customer);text,found=_take(text,block)
                if found:parts['cart'].append(block)
            elif name=='order_status':
                block=status_text(op,customer,data.get('order_id'),details=True);text,found=_take(text,block)
                if found:parts['status'].append(block)
            elif name=='catalog_question':
                if data.get('topic')=='desserts':
                    text,found=_take(text,_DESSERTS);parts['desserts']=parts['desserts'] or found
                if data.get('items'):
                    lines=[op.catalog.price_line(x['code'],x['quantity'],x.get('recipe',[])) for x in data['items']]
                    shown='\n'.join(op.line_text(x) for x in lines);block=shown+'\nИтого: '+str(op.total(lines))+' ₽.'
                    text,found=_take(text,block)
                    if found:(parts['calc'].append(block) if _explicit_calc(data['items'],facts) else parts['catalog'].append(shown))
        except (KeyError,TypeError,ValueError,AttributeError):continue
    for paragraph in text.split('\n\n'):
        kept=[]
        for line in paragraph.split('\n'):
            slot=_CLARIFY_SLOTS.get(line.strip())
            if slot:parts['clarify'].append(slot)
            elif line.strip():kept.append(line.strip())
        if kept:parts['misc'].append('\n'.join(kept))
    return parts


def _catalog_extra(op,intent,extra,facts):
    """for the executor's catalogue-question block in fallback: the lines stay, «Итого» only for an
    explicit calculation. Returns (extra, changed)."""
    text=extra if isinstance(extra,str) else ''
    changed=False
    for operation in getattr(intent,'operations',None) or []:
        data=getattr(operation,'data',None)
        if getattr(operation,'op',None)!='catalog_question' or not isinstance(data,dict) or not data.get('items'):continue
        try:
            if _explicit_calc(data['items'],facts):continue
            lines=[op.catalog.price_line(x['code'],x['quantity'],x.get('recipe',[])) for x in data['items']]
            shown='\n'.join(op.line_text(x) for x in lines);block=shown+'\nИтого: '+str(op.total(lines))+' ₽.'
        except (KeyError,TypeError,ValueError,AttributeError):continue
        if block in text:text=text.replace(block,shown,1);changed=True
    return (text if changed else extra),changed


def _draft_line(op,state):
    data=state.get('dialogue_state') or {}
    draft=data.get('draft') or (state.get('selection_draft') or {}).get('items') or []
    try:
        shown=[op.line_text(op.catalog.price_line(x['code'],x.get('quantity',1),x.get('modifiers',[]))) for x in draft[:5]]
    except (KeyError,TypeError,ValueError,AttributeError):return ''
    if not shown:return ''
    return _DRAFT_MARK+' '+'; '.join(shown)+('; ещё позиций: '+str(len(draft)-5) if len(draft)>5 else '')+'.'


_AVAILABILITY_POLICY='Напитки есть в меню; окончательное принятие заказа подтверждает кофейня.'


def _fresh_mentioned(facts):
    return [x for x in facts.get('mentioned') or [] if isinstance(x,dict) and x.get('carried') is not True]


def _asked_price(facts):
    """the guest asked «сколько стоит …» and the reply was cut — name the catalogue price
    (facts['mentioned']) instead of a generic line."""
    facts=facts if isinstance(facts,dict) else {}
    truth=facts.get('truth') if isinstance(facts.get('truth'),dict) else {}
    rows=[x for x in facts.get('mentioned') or () if isinstance(x,dict) and type(x.get('price_rub')) is int and x.get('name')]
    if not truth.get('cost') or not 1<=len(rows)<=3:return ''
    return '. '.join(f"{x['name']} — {x['price_rub']} ₽" for x in rows)+'.'


def _fallback_edit(op,intent,facts,text,tokens=frozenset()):
    """The baseline reply with exactly the fixes and nothing else: (1) a nameless «Чем заменить эту
    позицию?» becomes a general question, or goes when not_in_menu names the absent item; (2)
    not_in_menu first for the absent items of this message (carried ones only on a question), replacing
    the generic baseline «Напитки есть в меню…» next to it; (3) no taste prompt on an availability
    question that names no existing item — not_in_menu or «Какой напиток подсказать?…» instead. Cart,
    pending, draft, photos and every other the baseline line stay byte for byte. Returns (text, edits)."""
    absent=not_in_menu_text(op,{'not_found':_shown_absent(facts,intent,tokens)})
    availability=bool(absent) or _menu_question(intent,facts)
    edits=[];lines=[]
    replacement=CLARIFY['replacement']
    price=_asked_price(facts) if text.strip() in _GENERIC_LINES else ''
    for line in text.split('\n'):
        if price and line in _GENERIC_LINES:
            edits.append('asked_price');lines.append(price);price='';continue
        if line==SOCIAL['help'] and availability:
            edits.append('ask_drink' if not absent else 'help_dropped')
            if absent:continue
            line=_ASK_DRINK
        elif line==_AVAILABILITY_POLICY and absent:
            edits.append('availability_dropped');continue
        elif line.startswith(replacement):
            edits.append('nameless_clarify')
            line=(('' if absent else _GENERAL_QUESTION)+line[len(replacement):]).strip()
            if not line:continue
        lines.append(line)
    if edits:text=re.sub(r'\n{3,}','\n\n','\n'.join(lines)).strip()
    if absent:
        text=absent+('\n\n'+text if text else '');edits.insert(0,'not_in_menu')
    return text or _ASK_DRINK,edits


# Success of the speech is not success of an operation: a rejected or skipped operation gets a concrete next
# step from code (never a trace code, never «Подскажу с выбором» or a nameless replacement question), and an
# unfinished cart or table request the reply is silent about gets one «Ещё не оформлено» line. voice=None
# never reaches this code.

_NOT_APPLIED=frozenset({'rejected','skipped'})
_ITEM_OPS=frozenset({'add_items','change_quantity','replace_item','modify_recipe','remove_item','accept_pending'})
_TABLE_FIELDS=frozenset({'guests','starts_at','booking','booking_form','table'})
_TIME_FIELDS=frozenset({'time','pickup','pickup_at','requested_pickup_at'})
_ITEM_FIELDS=frozenset({'items','item','code','quantity','recipe','modifiers'})
# The reply already says that something is NOT done («ещё не оформлен», «не смогла записать»).
_NOT_DONE=re.compile(r'\b(?:ещё|еще|пока)\s+не\b|\bне\s+(?:смог\w*|удал\w*|получил\w*|успел\w*|оформ\w*|отправ\w*|'
                     r'созда\w*|зарегистр\w*|подтвержд\w*|записа\w*|сохран\w*|добав\w*|измен\w*|приня\w*|меня\w*)',re.I)
_OBJECT_WORDS={'order':re.compile(r'заказ|корзин|напит',re.I),'table':re.compile(r'стол|заявк|брон',re.I)}
# Generic the baseline lines that give no concrete step; dropped when code names the step.
_GENERIC_LINES=frozenset({SOCIAL['help'],CLARIFY['replacement'],CLARIFY['selection'],_GENERAL_QUESTION,
                          'Уточните нужную часть заказа — остальные выбранные позиции сохранены.',
                          'Корзина сохранена. Можно уточнить состав или перейти к оформлению.',
                          'Не удалось применить действие. Проверьте текущий состав и уточните нужную часть.',
                          'Чем ещё помочь? Могу подсказать с выбором напитка.'})
_CHECKOUT_STEP='напишите «оформить заказ» — покажу состав, и вы его подтвердите'


def _outcomes(value):
    """Per-operation outcomes, codes only (op, status, reason, field)."""
    if not isinstance(value,(list,tuple)):return []
    out=[]
    for item in value[:30]:
        if not isinstance(item,dict):continue
        name=item.get('op');status=item.get('status')
        if not isinstance(name,str) or not isinstance(status,str):continue
        field=item.get('field');reason=item.get('reason')
        out.append({'op':name,'status':status,'reason':reason if isinstance(reason,str) else None,
                    'field':field if isinstance(field,str) else None})
    return out


# Deferred, not failed: the operation was staged (draft) behind an open
# clarification; the code question of that slot is already the next step.
_DEFERRED_REASONS=frozenset({'unresolved','needs_clarification','clarify','draft','staged'})


def _not_applied(outcomes,tokens=frozenset()):
    return [x for x in outcomes if x['status'] in _NOT_APPLIED and x.get('reason') not in _DEFERRED_REASONS
            and not (_topic(x)=='items' and 'draft_changed' in tokens)]


def _topic(outcome):
    name=outcome['op'].casefold();field=(outcome.get('field') or '').casefold()
    # a closed cup-limit reason is an honest limit, not «не поняла».
    if outcome.get('reason')=='plan_cups_limit':return 'limit'
    if 'book' in name or 'table' in name or field in _TABLE_FIELDS:return 'table'
    if name=='set_pickup' or field in _TIME_FIELDS:return 'time'
    if name in _ITEM_OPS or field in _ITEM_FIELDS:return 'items'
    if name=='checkout_request':return 'checkout'
    if name=='cancel_request':return 'cancel'
    return 'plan'


def _drinks(count):
    if count%10==1 and count%100!=11:return 'напиток'
    if count%10 in (2,3,4) and count%100 not in (12,13,14):return 'напитка'
    return 'напитков'


def _cart_phrase(op,cart):
    try:
        count=sum(int(x.get('quantity',1)) for x in cart)
        return _count_ru(count,'напиток',str(count)+' '+_drinks(count))+' на '+str(op.total(cart))+' ₽'
    except (TypeError,ValueError,AttributeError,KeyError):return ''


def _pickup_stamp(state):
    """Stored future pickup time as «10.12 в 01:34»; None when absent or past."""
    try:when=datetime.fromisoformat(state.get('requested_pickup_at'))
    except (TypeError,ValueError):return None
    if when.tzinfo is None or when<=datetime.now(when.tzinfo):return None
    return when.astimezone(ZONE).strftime('%d.%m в %H:%M')


def _table_step(form,guests=None,stamp=None):
    guests=form.get('guests') or guests
    if not guests:return 'Напишите, на сколько гостей нужен столик и к какому времени.'
    people=_guests_on(guests)
    if not form.get('starts_at'):
        example='«столик на '+people+' к '+stamp.split(' в ')[-1]+'»' if stamp else '«столик на '+people+' сегодня в 19:00»'
        return 'Напишите время для столика, например '+example+', — покажу заявку, и вы её подтвердите.'
    return 'Напишите «оставить заявку на столик» — покажу заявку, и вы её подтвердите.'


def _said_not_done(text,kind):
    """The reply itself says the object is not done yet (same sentence)."""
    for sentence in re.split(r'(?<=[.!?…])\s+|\n+',text or ''):
        if _OBJECT_WORDS[kind].search(sentence) and _NOT_DONE.search(sentence):return True
    return False


def _outcome_sentences(op,state,failed,facts):
    """One plain sentence with the next step per topic (at most two topics)."""
    cart=state.get('cart') or []
    form=state.get('booking_form') if isinstance(state.get('booking_form'),dict) else {}
    guests=facts.get('guests') if type(facts.get('guests')) is int else None
    out=[]
    for topic in list(dict.fromkeys(_topic(x) for x in failed))[:2]:
        if topic=='table':
            out.append('Заявку на столик пока не создала. '+_table_step(form,guests,_pickup_stamp(state)))
        elif topic=='time':
            stamp=_pickup_stamp(state)
            if _verified_mode(op) and _visit_mode(state)!='takeaway':
                # no «самовывоз» unless the guest said «с собой».
                out.append(('Время не меняла: напитки приготовим к '+stamp+'. Если нужно другое, напишите его, например «к 15:30».') if stamp else
                           'Время пока не записала. Напишите, к какому времени приготовить напитки, например «к 15:30» или «через 30 минут».')
            else:
                out.append(('Время самовывоза не меняла: остаётся '+stamp+'. Если нужно другое, напишите его, например «к 15:30».') if stamp else
                           'Время самовывоза пока не записала. Напишите его, например «к 15:30» или «через 30 минут».')
        elif topic=='items':
            phrase=_cart_phrase(op,cart) if cart else ''
            out.append('Состав заказа не изменился'+(': в корзине '+phrase if phrase else '')+'. Назовите напиток и количество ещё раз — проверю по меню.')
        elif topic=='limit':
            phrase=_cart_phrase(op,cart) if cart else ''
            out.append('Через бот за один раз можно заказать до 40 напитков — и в одной позиции, и всего. '
                       'Состав заказа не изменился'+(': в корзине '+phrase if phrase else '')+'. Напишите количество до 40.')
        elif topic=='checkout':
            out.append(('Заказ пока не отправлен кофейне. Чтобы отправить, '+_CHECKOUT_STEP+'.') if cart else
                       'Заказ пока не отправлен: корзина пуста. Назовите напиток — добавлю его.')
        elif topic=='cancel':
            out.append('Отмену пока не выполнила. Напишите номер заказа или заявки, которую отменить, — попрошу подтвердить отмену.')
        else:
            out.append('Не смогла точно понять последнее сообщение, поэтому ничего не меняла.')
    return out


def _unfinished(op,state,tokens,failed):
    """Unfinished objects from the Store: the cart is not sent; a table was
    named (form or a rejected table operation) but no request is prepared.
    None while a consent prompt is live — that prompt is the next step."""
    if active_pending(state) is not None:return []
    out=[]
    cart=state.get('cart') or []
    if cart and 'quote_prepared' not in tokens:out.append('order')
    form=state.get('booking_form')
    # a prepared request whose question is gone (the guest went on with the drinks) is not registered either.
    dropped=state.get('booking_key') and 'booking_prepared' not in tokens and op.dialogue.side_booking(_notes(op)['customer'],state) is None
    if (isinstance(form,dict) and (not state.get('booking_key') or dropped)) or any(_topic(x)=='table' for x in failed):
        out.append('table')
    return out


def _unfinished_line(op,state,kinds,facts):
    cart=state.get('cart') or []
    form=state.get('booking_form') if isinstance(state.get('booking_form'),dict) else {}
    guests=facts.get('guests') if type(facts.get('guests')) is int else None
    names=[]
    if 'order' in kinds:
        phrase=_cart_phrase(op,cart)
        names.append('заказ'+(' — '+phrase if phrase else ''))
    if 'table' in kinds:names.append('заявка на столик')
    if not names:return ''
    line='Ещё не оформлено: '+' и '.join(names)+'.'
    if _verified_mode(op) and kinds==['order']:
        # a variant of the order notice (sentences name no amount), then the cart phrase from code; with a
        # table too the baseline line stays.
        phrase=_cart_phrase(op,cart)
        lead=_variant(op,state,'not_registered','',check=lambda v:bool(re.search(r'заказ|корзин',v,re.I)))
        if lead:line=lead.rstrip()+(' В корзине: '+phrase+'.' if phrase else '')
    if 'order' in kinds:line+=' Чтобы отправить заказ кофейне, '+_CHECKOUT_STEP+'.'
    else:line+=' '+_table_step(form,guests,_pickup_stamp(state))
    return line


# the same line twelve replies in a row. It is said when the table request appears or changes, when the guest
# speaks about the table, when a table operation failed, beside a summary of the order, and otherwise once in
# _REMIND replies.
_REMIND=6


def _table_due(op,state,tokens,failed):
    slot=state.get('table_reminded');guest=_notes(op).get('guest')
    if (not isinstance(slot,dict) or any(_topic(x)=='table' for x in failed) or 'quote_prepared' in tokens
            or (isinstance(guest,dict) and guest.get('table'))):return True
    now=_table_mark(state)
    return slot.get('form')!=now['form'] or slot.get('from')!=now['from'] or not 0<=now['at']-slot.get('at',0)<2*_REMIND


def table_open(op,customer,*,step=False):
    """The table the guest named is not registered: said in the order summary and, with
    the next step, under the registered order. '' when a request waits or none was named."""
    state=op.store.get_session(customer);form=state.get('booking_form')
    if not _verified_mode(op) or not isinstance(form,dict) or op.dialogue.side_booking(customer,state) is not None:return ''
    return 'Заявка на столик ещё не оформлена.'+(' '+_table_step(form) if step else '')


def _table_mark(state):
    form=state.get('booking_form') if isinstance(state.get('booking_form'),dict) else {}
    return {'at':len(state.get('history') or []),'from':state.get('conversation_boundary',0),'form':[form.get('guests'),form.get('starts_at')]}


def _outcome_reply(op,state,voice,facts,tokens,text,*,step,canonical=False):
    """(lines to add after the reply, trace codes). step=True adds the next step
    for not-applied operations; the unfinished line follows only for an object
    the reply (with those lines) does not already call not done."""
    # a wish without a cart already has the code's answer in this reply.
    failed=[x for x in _not_applied(_outcomes(voice.get('outcomes')),tokens) if x['op']!='notes' or not canonical]
    added=_outcome_sentences(op,state,failed,facts) if failed and step else []
    kinds=[]
    table='table' in _unfinished(op,state,tokens,failed)
    if failed or 'pickup_set' in tokens or (table and _table_due(op,state,tokens,failed)):
        said=' '.join([text or '']+added)
        kinds=[x for x in _unfinished(op,state,tokens,failed) if not _said_not_done(said,x)]
        if table:_notes(op)['table_said']=True
        line=_unfinished_line(op,state,kinds,facts)
        if line:added.append(line)
    if failed and step and not kinds and all(_topic(x)=='plan' for x in failed):
        added.append('Напишите, что сделать: выбрать напиток, указать время или оставить заявку на столик.')
    codes={}
    if failed:codes['outcomes_not_applied']=_codes([x['op'] for x in failed])
    if kinds:codes['unfinished']=kinds
    return added,codes


# a status question about a specific order starts with that order. The code status block of the requested
# number goes first; a model sentence that names another order number is not shown on such a turn.
_ORDER_NUMBER=re.compile(r'(?:№|#)\s*(\d+)|(?<![^\W\d_])заказ\w*\s+(?:номер\s*)?(\d+)(?!\s*(?:₽|руб|мл|шт|мин|час|:|\d))',re.I)


def _requested_orders(intent,answers):
    """Order numbers the guest asked the status of on this turn (code-validated plan fields)."""
    ids=[x.get('order_id') for x in answers if x.get('kind')=='order_status']
    for operation in getattr(intent,'operations',None) or []:
        data=getattr(operation,'data',None)
        if getattr(operation,'op',None)=='order_status' and isinstance(data,dict):ids.append(data.get('order_id'))
    return [x for x in dict.fromkeys(ids) if type(x) is int and x>0]


def _without_other_orders(text,requested):
    """(text without sentences naming an order number outside requested, dropped count)."""
    kept_lines=[];dropped=0
    for line in (text or '').split('\n'):
        kept=[]
        for sentence in re.split(r'(?<=[.!?…])\s+',line):
            numbers={int(m[1] or m[2]) for m in _ORDER_NUMBER.finditer(sentence)}
            if numbers-set(requested):dropped+=1;continue
            kept.append(sentence)
        if kept or not line.strip():kept_lines.append(' '.join(kept))
    return re.sub(r'\n{3,}','\n\n','\n'.join(kept_lines)).strip(),dropped


def _compose_voice(op,customer,intent,canonical=None,*,extra='',effects=False,voice):
    from .paradnaya_executor import _reply_edit
    state=op.store.get_session(customer)
    facts=voice.get('facts') if isinstance(voice.get('facts'),dict) else {}
    tokens=_voice_effects(voice.get('effects'))
    text=voice.get('text');path=voice.get('voice_path',voice.get('render_path'))
    if path in _VOICE_PATHS and isinstance(text,str) and text.strip():text=text.strip()
    else:path='fallback';text=None
    if text is None:
        # Fallback: the baseline reply itself — same blocks, cart and pending reminders, trace — plus only the
        # three targeted fixes.
        extra,changed=_catalog_extra(op,intent,extra,facts)
        catalog=['catalog_format'] if changed else []
        result=_compose_f6(op,customer,intent,canonical,extra=extra,effects=effects,facts=facts,edits=catalog)
        shown,edits=_fallback_edit(op,intent,facts,result.get('text') or '',tokens)
        edits+=list(dict.fromkeys(catalog))
        codes={}
        if 'outcomes' in voice:
            # a not-applied operation gets its concrete next step instead of the generic baseline lines; an
            # unfinished object gets one line.
            rest=shown
            if _not_applied(_outcomes(voice.get('outcomes')),tokens):
                rest=re.sub(r'\n{3,}','\n\n','\n'.join(x for x in shown.split('\n') if x.strip() not in _GENERIC_LINES)).strip()
            added,codes=_outcome_reply(op,op.store.get_session(customer),voice,facts,tokens,rest,step=True)
            if added:
                shown='\n'.join(added)+('\n\n'+rest if rest else '');edits.append('outcome_step')
        if _verified_mode(op):
            now=op.store.get_session(customer)
            pool,identity=_identity_reply(op,now,intent,'',ask='?' not in shown and not effects)
            if identity or _self_context(op,intent,voice):
                # the pool answer, or an honest neutral line when the pool is off/exhausted or the verifier
                # cut a claim about itself; never the generic «Хорошо, давайте разберёмся.» next to it.
                rest=re.sub(r'\n{3,}','\n\n','\n'.join(x for x in shown.split('\n') if x.strip()!=SOCIAL['acknowledge'])).strip()
                lead=pool if identity else _neutral_identity(op,now)
                if not identity and not rest:lead+=' '+_IDENTITY_HELP
                shown=lead+('\n\n'+rest if rest else '');edits.append('identity_pool' if identity else 'identity_neutral')
        if shown!=result.get('text'):result=dict(result,text=shown)
        render=dict(op._trace.get('render') or {})
        render.update(_voice_trace(voice,path,facts));render['schema']=2
        render.update(codes)
        render.update(fallback_kinds=['f6']+edits,customer_reply_used=False)
        order=('schema','render_path','typed','answer_kinds','answer_errors','canonical_result','raw_reply_used',
               'code_reply','reply_mode','voice_path')
        op._trace['render']={**{k:render[k] for k in order if k in render},**{k:v for k,v in render.items() if k not in order}}
        return result
    answers=getattr(intent,'answers',None);typed=answers is not None
    answers=[x for x in answers or [] if isinstance(x,dict)]
    render=_voice_trace(voice,path,facts)
    render.update({'render_path':'typed' if typed else 'legacy_no_answers','typed':typed,'answer_kinds':[x.get('kind') for x in answers],
                   'answer_errors':list(dict.fromkeys(getattr(intent,'render_errors',[]) or []))[:8],
                   'canonical_result':bool(canonical),'raw_reply_used':False,'customer_reply_used':text is not None})
    op._trace['render']=render
    parts=_extra_parts(op,customer,intent,extra,facts)
    result=dict(canonical) if canonical else op.result('')
    # Structural blocks: executed result, cart on change/request, explicit calculation, changed draft (one
    # line), own order status.
    structural=[result.get('text','')]+parts['misc']
    if parts['desserts'] and (text is None or 'десерт' not in text.casefold()):structural.append(_DESSERTS)
    if any(x.get('kind')=='cart_total' for x in answers):structural.append(_cart_total_text(op,customer))
    structural+=parts['cart']+parts['calc']
    if 'draft_changed' in tokens:structural.append(_draft_line(op,state))
    status=[status_text(op,customer,value.get('order_id'),details=True) for value in answers if value.get('kind')=='order_status']
    status+=parts['status']
    requested=_requested_orders(intent,answers)
    first=[]
    if requested:
        # the requested order first; another order's sentence is not shown.
        first=status;text,dropped=_without_other_orders(text,requested)
        render['status_first']=True
        if dropped:render['other_order_sentences']=dropped
    else:structural+=status
    if _verified_mode(op):
        # the owner-approved pool answer first (pool off -> the model text).
        text,identity=_identity_reply(op,state,intent,text,ask=not canonical and not effects and not any('?' in x for x in structural))
        if identity:render['identity_pool']=identity
        elif _self_context(op,intent,voice) and not _said_identity(text,_identity_kind(op,intent)):
            # The verifier cut the model's claim about itself (or never had
            # one): the guest still gets an honest answer about the assistant.
            text=(_neutral_identity(op,state)+' '+text).strip();render['identity_neutral']=True
    if _verified_mode(op) and any('Итого: ' in x for x in structural if isinstance(x,str)):text=_without_no_price(text)
    wish=getattr(intent,'notes',None)
    if _verified_mode(op) and canonical and getattr(intent,'act',None)=='notes' and not effects and '?' in canonical.get('text','') and isinstance(wish,dict):
        # «Поняла вас: к латте больше сахара» beside «пожелание пока не записала».
        stems={w[:5] for w in re.findall(r'[^\W\d_]{4,}',str(wish.get('text','')).casefold())}
        text=' '.join(x for x in re.split(r'(?<=[.!?…])\s+',text) if '?' not in x and 'пожелани' not in x.casefold()
                      and not stems&{w[:5] for w in re.findall(r'[^\W\d_]{4,}',x.casefold())}).strip()
    reply=[text]
    missing=_unanswered({'not_found':_shown_absent(facts,intent,tokens)},text)
    if missing:
        # The checked reply skipped an absent item: the code fact is added.
        absent=not_in_menu_text(op,{'not_found':missing})
        if absent:reply.append(absent);render['not_in_menu_appended']=True
    if 'outcomes' in voice:
        # the checked reply passed, but a trimmed reply, or one that neither asks nor says what is not done,
        # gets the code next step.
        failed=_not_applied(_outcomes(voice.get('outcomes')),tokens)
        step=bool(failed) and (path=='trimmed' or '?' not in text) and not _NOT_DONE.search(text)
        # the cup limit is a code fact the prose cannot replace.
        step=step or any(_topic(x)=='limit' for x in failed)
        added,codes=_outcome_reply(op,state,voice,facts,tokens,'\n'.join(reply),step=step,canonical=bool(canonical))
        reply+=added;render.update(codes)
    blocks=list(dict.fromkeys(x.strip() for x in first+reply+structural if isinstance(x,str) and x.strip()))
    result['text']='\n\n'.join(blocks or [_ASK_DRINK])
    # the baseline keys first: the audit journal keeps only the first 12 keys of a trace dict.
    order=('schema','render_path','typed','answer_kinds','answer_errors','canonical_result','raw_reply_used',
           'code_reply','reply_mode','voice_path')
    op._trace['render']={**{k:render[k] for k in order if k in render},**{k:v for k,v in render.items() if k not in order}}
    _append_pending(op,customer,state,result,effects)
    # Photo caption without «Итого»: a shown photo is not a calculation.
    _append_photos(op,customer,intent,result,caption_total=False,facts=facts)
    if canonical and canonical.get('text'):_reply_edit(op,'append_quote' if state.get('last_action')=='quote' else 'append_cart','canonical_result')
    return result
