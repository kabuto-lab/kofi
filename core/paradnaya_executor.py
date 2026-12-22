"""Execute a validated understanding intent; Python owns every durable fact.

Free text is never sent back through the legacy router here.  The complete
proposed cart, notes and pickup time are checked before one session write, so a
bad second item or bad time cannot leave a half-applied purchase behind.
"""
import copy
import re
from datetime import datetime

from .paradnaya_language import mentioned_codes, photo_intent, no_photos, claims_photo
from .paradnaya_time import pickup_time, TimeRequestError, ZONE
from .paradnaya_gate import classify
from .paradnaya_wording import ready_line
from .paradnaya_state import visit_mode


READ_ONLY = {'smalltalk', 'question', 'challenge', 'complaint', 'decline', 'unclear'}
CART_ACTS = {'choose', 'modify', 'remove', 'set_quantity'}
EFFECT_ACTS = CART_ACTS | {'set_time', 'notes', 'checkout', 'book_table', 'cancel_order', 'cancel_booking'}
_CLAIM = re.compile(
    r'\b(?:добав(?:ил\w*|лен\w*|лю|им)|полож(?:ил\w*|ен\w*|у)|убра(?:л\w*|но)|'
    r'удал(?:ил\w*|ен\w*)|замен(?:ил\w*|ен\w*)|измен(?:ил\w*|ен\w*)|'
    r'сохран(?:ил\w*|ен\w*)|уч(?:ла|ли|ел|ёл)|оформ(?:ил\w*|лен\w*|лю)|'
    r'зарегистрир\w*|отмен(?:ил\w*|ен\w*|ю)|подтвержд(?:ен\w*|ён\w*)|'
    r'отправ(?:ил\w*|лен\w*|лю)|переда(?:л\w*|н\w*|м)|приготов(?:ил\w*|лен\w*)|'
    r'заброниров\w*|запис(?:ал\w*|ан\w*))\b|'
    r'\b(?:заказ|напиток|столик|оплата|бронь)\b[^.!?\n]*\b(?:готов\w*|принят\w*|оплачен\w*|ваш|закреплен\w*)\b|'
    r'\bвы\s+(?:выбрали|заказали|подтвердили)\b|\bномер\s+(?:вашего\s+)?заказа\b|'
    r'\b(?:в (?:вашей )?корзине|ваша корзина)\b|\b(?:добавить|положить)\s+в\s+корзин\w*|'
    r'\b(?:отправить|подтвердить|оформить|отменить)\s+(?:ваш\w*\s+)?(?:заказ|заявк\w*|бронь)\b|'
    r'\b(?:добавить|положить|подтвердите|подтвердить|оформить|приготовить)\b[^.!?\n]*\?|'+
    r'\b(?:столик|место|стол)\b[^.!?\n]*\b(?:свобод\w*|есть|ваш\w*)\b', re.I)
_MONEY = re.compile(r'(?:₽|\bрубл\w*|\d[\d\s.,]*\s*(?:руб\w*|р\.)|\$\s*\d|\b\d+\s*(?:usd|доллар\w*))', re.I)
_UNTRUSTED_FINANCE = re.compile(r'https?://|\b(?:скидк\w*|бесплатн\w*|эквайринг\w*|реквизит\w*|cvc|cvv)\b', re.I)
_UNSAFE_HEALTH = re.compile(r'\b(?:безопас\w*|гарантир\w*|гипоаллерген\w*|не содержит аллерген\w*|можно (?:ребенк\w*|ребёнк\w*|беремен\w*))\b', re.I)
_NUMBERED_STATE = re.compile(r'№\s*\d+|\b\d{1,2}:\d{2}\b')
_FALSE_HUMAN = re.compile(r'\bя\s+(?:(?:настоящ\w*|жив\w*|реальн\w*)\s+)(?:человек|хозяйк\w*|сотрудни\w*|бариста)|\bя\s+не\s+(?:бот|ии|нейросет\w*)',re.I)


def _value(intent, name, default=None):
    return getattr(intent, name, default)


def _offer_again(op,customer,result):
    """«ну норм тогда обычный» over a waiting add-offer. The model only promised a summary: the same offer
    is asked again; nothing is added without its own «да»."""
    state=op.store.get_session(customer);items=(state.get('offer') or {}).get('items')
    if (not (getattr(op,'_voice_turn',None) or {}).get('quote_ahead') or state.get('last_action')!='offer_add' or not items
            or 'step_parked' in state or not op._offer_live(state) or result.get('reply_markup')):return result
    lines=[op.catalog.price_line(x['code'],x.get('quantity',1),x.get('modifiers',[])) for x in items]
    op._trace['offer_kept']={'reason':'promised_summary'}
    return dict(result,text=result['text'].rstrip()+'\n\n'+'\n'.join(op.line_text(x) for x in lines)+f'\nИтого: {op.total(lines)} ₽.\nДобавить в корзину?',
                _pending_kind='offer_add',_offer_button=f'Добавить · {op.total(lines)} ₽')


# «Вишнёвый, он сладкий?» asks about the drink and orders nothing.
_ASK_GLUE=set('а и ну или да нет же вот так тогда еще ещё привет прив здравствуйте здрасте добрый доброе день утро вечер ок окей ладно хорошо спасибо '
              'с со собой на в вынос навынос месте чай чая кофе напиток'.split())
_ASK_REQUEST=re.compile(r'(?<!\w)(?:\d+|можн\w*|мож(?:ете|ешь)|мне|нам|пожалуйста|плиз|пж|please|one|two|дай\w*|дадите|сдела\w*|приготов\w*|давай\w*|добав\w*|'
                        r'полож\w*|хочу|хотим|хотел\w*|хочется|бер\w+|возьм\w*|взять|закаж\w*|заказ\w*|оформ\w*|куп\w*|буду|будем|нужен|нужно|нужна|надо|вместо|замен\w*|'
                        r'один|одну|одна|одно|два|две|три|четыре|пять|шесть|пара|пару|двойн\w*|лучше|тоже|через|успе\w*)(?!\w)')
_ASK_ABOUT=re.compile(r'(?:а\s+)?(?:он[аои]?|это|этот|эта|там|в\s+н[её]м|в\s+ней|в\s+них|у\s+него|у\s+не[её]|не[её]|его)(?!\w)')


def _asks_about_drink(text,recipe=False):
    """The whole message is one question about the named drink itself: the clauses that only
    name a drink are followed by «он …?», any other clause says something of the drink, and
    there is no word of a request, number or choice. «Латте и какой сироп?» chooses the drink
    and asks of the syrup. In doubt the answer is False.
    recipe: the choice names a recipe («Латте на овсяном?»): only «он …?» makes it a question."""
    from .paradnaya_language import drink_spans, normalized
    from .paradnaya_gate import classify
    if not isinstance(text,str) or not re.search(r'[?？]\s*$',text) or re.search(r'[.!…\n;][^\w]*\w',text) or classify(text)!='question':return False
    if _ASK_REQUEST.search(normalized(text)):return False
    kinds=[]
    for part in re.split(r'[,:?？—–]|\s-\s|\sи\s',text):
        low=normalized(part)
        if not low:continue
        spans=drink_spans(part);rest=low
        for a,b,_ in sorted(spans,reverse=True):rest=rest[:a]+' '+rest[b:]
        said=[w for w in rest.split() if w not in _ASK_GLUE]
        if not spans and not said:continue                              # «ну», «привет»
        kinds.append(('drink' if spans else '')+('about' if said else '')+('!' if not spans and _ASK_ABOUT.match(low) else ''))
    if not any('drink' in k for k in kinds) or recipe and 'about!' not in kinds:return False
    return all('drink' in k and 'about' in k or k=='about!' or k=='drink' and next((x for x in kinds[i+1:] if x!='drink'),'')=='about!' for i,k in enumerate(kinds))


def _photos(op, intent):
    from .paradnaya_plan import MAX_PHOTOS
    values = _value(intent, 'photo_codes', []) or []
    return list(dict.fromkeys(code for code in values if isinstance(code, str) and code in op.catalog.items))[:MAX_PHOTOS]


def _verified(op):
    """KOFE_REPLY_MODE=verified turn (observe + voice). code/enforce keep the baseline."""
    return isinstance(getattr(op, '_voice_turn', None), dict)


def _browse_prepare(op, customer, text, intent):
    """photos of a browsed category (read-only).

    Category codes come only from catalogue data (paradnaya_facts_context.
    browse_categories); photos already delivered in this conversation
    (state shown_photo_codes) are skipped; at most MAX_PHOTOS. The intent's
    photo_codes are replaced in memory only: no cart, pending or order write.

    The executor is the single decider: a browse it rejects is removed from
    the intent (browse_category=None), so no later renderer can turn it into
    a showcase on its own."""
    category = _value(intent, 'browse_category')
    if not isinstance(category, str):
        return None
    if no_photos(text):
        return _drop_browse(op, intent, 'no_photos')
    # Browsing is a question. «Хочу кофе» (a request, a clarification of the
    # choice or any effect) never becomes a showcase, even if the model set
    # browse_category by mistake.
    operations = _value(intent, 'operations', []) or []
    if (_value(intent, 'speech_act') not in {None, 'question', 'smalltalk'} or _value(intent, 'unresolved', [])
            or _value(intent, 'act', 'plan') not in {'plan', 'question', 'smalltalk'}
            or any(getattr(x, 'op', None) not in _READ_OPS for x in operations)):
        return _drop_browse(op, intent, 'not_a_question')
    from .paradnaya_plan import MAX_PHOTOS, _categories
    from .paradnaya_state import shown_photo_codes
    entry = _categories(op.catalog).get(category)
    if not isinstance(entry, dict):
        return _drop_browse(op, intent, 'unknown_category')
    codes = list(dict.fromkeys(c for c in entry.get('codes', []) or [] if isinstance(c, str) and c in op.catalog.items))
    shown = set(shown_photo_codes(op.store.get_session(customer)))
    model = _photos(op, intent)
    queue = model + [c for c in codes if c not in shown and c not in model]
    chosen = queue[:MAX_PHOTOS]
    info = {'category': category, 'title': entry.get('title'), 'codes': chosen,
            'more': [op.catalog.items[c].get('name', c) for c in queue[MAX_PHOTOS:]],
            'all_shown': bool(codes) and not chosen}
    try:
        intent.photo_codes = chosen
        intent.browse_photos = info
    except AttributeError:
        return None
    return info


def _drop_browse(op, intent, reason):
    """Withdraw a rejected browse_category from the intent (in memory only)."""
    try:
        intent.browse_category = None
    except AttributeError:
        pass
    if isinstance(getattr(op, '_trace', None), dict):
        op._trace['browse_suppressed'] = reason
    return None


def _party_guests(op, state, form, intent, text):
    """a book_table without a guest count inherits the party size known in this conversation (with
    provenance); different known values are confirmed, never guessed. Returns a question or None.
    Mutates only ``state['party_size']``/``form['guests']`` of the caller's single write."""
    from .paradnaya_state import known_party_size, note_party_size
    turn = state.get('dialogue_state', {}).get('current_turn')
    slot = state.get('party_size') if isinstance(state.get('party_size'), dict) else {}
    history = len(state.get('history', []) if isinstance(state.get('history'), list) else [])
    asked = slot.get('confirm_asked_at')
    answered = type(asked) is int and 0 <= history - asked <= 2
    if intent.guests is not None:
        # A new explicit count that differs from the party size the guest gave
        # earlier in this conversation is confirmed first (no ready request).
        # The answer to that question, or a count for an open form, is taken.
        earlier = None if (answered or (state.get('booking_form') or {}).get('guests') or not _verified(op)) else known_party_size(
            {'history': state.get('history'), 'conversation_boundary': state.get('conversation_boundary', 0)})
        if earlier and earlier['value'] != intent.guests:
            form.pop('guests', None)
            state['party_size'] = {'value': intent.guests, 'source_turn': turn,
                                   'evidence': (getattr(intent, 'guests_evidence', None) or '')[:120],
                                   'conflict': True, 'previous': earlier['value'], 'confirm_asked_at': history}
            op._trace['party_size'] = {'source': 'conflict', 'source_turn': earlier.get('source_turn')}
            return ('Гостей будет ' + str(intent.guests) + ', верно? Раньше вы писали, что вас ' + str(earlier['value'])
                    + '. Напишите число гостей для заявки.')
        note_party_size(state, intent.guests, turn, getattr(intent, 'guests_evidence', None) or '', confirmed=True)
        return None
    if form.get('guests') or not _verified(op):
        return None
    if answered and type(slot.get('value')) is int:
        from .paradnaya_dialogue import consent
        agreed = consent(text)
        if agreed and agreed[0] is True and agreed[1] != 'cancel':
            form['guests'] = slot['value']
            note_party_size(state, slot['value'], turn, text, confirmed=True)
            op._trace['party_size'] = {'source': 'confirmed', 'source_turn': turn}
            return None
    known = known_party_size(state, text)
    if not known:
        return None
    if known.get('conflict'):
        state['party_size'] = {'value': known['value'], 'source_turn': known.get('source_turn'),
                               'evidence': known.get('evidence', ''), 'conflict': True,
                               'confirm_asked_at': history}
        op._trace['party_size'] = {'source': 'conflict', 'source_turn': known.get('source_turn')}
        return 'Гостей будет ' + str(known['value']) + ', верно? Если нет, напишите число гостей.'
    form['guests'] = known['value']
    note_party_size(state, known['value'], known.get('source_turn'), known.get('evidence', ''), confirmed=True)
    op._trace['party_size'] = {'source': known['source'], 'source_turn': known.get('source_turn')}
    return None


def _clean_reply(reply):
    """Keep the conversational draft, discard claims requiring code evidence.

Financial figures are rendered from price_line below, including when a model's
figure happened to be right.  This prevents a fluent but false success from
surviving a veto.  Real effects are always shown by the canonical result.
"""
    if not isinstance(reply, str):
        return ''
    parts = re.split(r'(?<=[.!?])\s+|\n+', reply.strip())
    return ' '.join(part for part in parts
                    if not (_CLAIM.search(part) or _MONEY.search(part)
                            or _UNTRUSTED_FINANCE.search(part) or _UNSAFE_HEALTH.search(part)
                            or _NUMBERED_STATE.search(part) or _FALSE_HUMAN.search(part)))


def _facts_guard(op, text, reply):
    """Narrow factual safety guards, not a second language-understanding router."""
    low = text.casefold().replace('ё', 'е')
    if (re.search(r'\b(?:ты|вы|это)\s+(?:бот|ии|нейросет\w*|человек)\b|\b(?:живой человек|искусственн\w* интеллект)\b', low)
            or (re.search(r'\b(?:бот|ии|нейросет\w*)\b',low)
                and re.search(r'\b(?:ты|вы|это|кто|кем|хозяйк\w*|сотрудни\w*|человек)\b',low))):
        return 'Да, я автоматический помощник «Парадной». Помогу выбрать напиток и оформить заказ.'
    if re.search(r'\b(?:оплат\w*|наличн\w*|картой|сбп|платеж\w*)\b', low):
        return 'Оплатить можно наличными или банковской картой на месте в кофейне.'
    if 'аллерг' in low or (re.search(r'беремен|ребен|ребён', low) and
                           re.search(r'\?|можно|безопас|вред|подойд|разреш', low)):
        codes = mentioned_codes(text)
        lines = [op.catalog.price_line(code) for code in codes[:2]]
        ingredients = ' '.join(f'{line["name"]}: {", ".join(line["ingredients"])}.' for line in lines)
        guard = ('При аллергии нельзя гарантировать отсутствие следов аллергенов; состав и возможность приготовления уточните у бариста.'
                 if 'аллерг' in low else
                 'Состав известен по меню; медицинскую безопасность для ребёнка или при беременности не оцениваю. Эспрессо содержит кофеин.')
        # A safety disclaimer cannot make an earlier medical assurance true.
        # This narrow answer uses facts instead of preserving any unsupported
        # medical opinion in the model's draft.
        return ' '.join(x for x in (ingredients, guard) if x)
    return reply


def _priced(op, items):
    if not isinstance(items, list) or len(items) > 20:
        raise ValueError('Уточните напитки и количество.')
    if not all(isinstance(item, dict) for item in items):
        raise ValueError('Уточните напитки и количество.')
    return [op.catalog.price_line(item.get('code'), item.get('quantity', 1), item.get('modifiers', []))
            for item in items]


def _line_index(item, state):
    index = item.get('line_index')
    if type(index) is not int or not 1 <= index <= len(state['cart']):
        raise ValueError('Какую позицию в корзине изменить?')
    if item.get('code') != state['cart'][index-1]['code']:
        raise ValueError('Напиток и номер позиции не совпали. Какую позицию изменить?')
    return index


def _compose(op, customer, text, intent, canonical=None, *, extra='', effects=False):
    if getattr(op,'semantic_guards','enforce')=='observe':
        return _compose_observe(op,customer,text,intent,canonical,extra=extra,effects=effects)
    reply = _facts_guard(op, text, _clean_reply(_value(intent, 'reply', '')))
    state_now=op.store.get_session(customer)
    if (not state_now['cart'] and re.search(r'крышк|салфет|трубоч|держател|размеш',text.casefold())
            and re.search(r'полож|добав|выдай|дайте',text.casefold())
            and any(o['status'] in {'pending','accepted','preparing','ready'} for o in op.store.list_orders(customer))):
        reply='Заказ уже оформлен, изменить его через чат нельзя. Пожелание к комплектации можно передать бариста при выдаче.'
    if _value(intent, 'veto') == 'injection':
        reply = 'Цены берём из меню, а заказ оформляем только после вашего подтверждения. Чем помочь с напитками?'
    if _value(intent, 'veto') == 'vague' and reply and '?' not in reply:
        reply += ' Что вам ближе по вкусу?'
    photos = _photos(op, intent)
    if not photos and photo_intent(text) and not no_photos(text):
        # A catalogue photograph has no purchase effect. A missing model field
        # cannot turn a promised, specifically requested photo into empty text.
        photos = mentioned_codes(text)[:3]
    if not photos and claims_photo(reply):
        reply = 'Какой напиток вам показать на фото?'
    # A model's clarification is preferable to a generic form when it is safe.
    if not reply and canonical is None and not extra:
        reply = ('Подскажите, какой напиток и сколько чашек приготовить?'
                 if _value(intent, 'needs_clarification', False) else 'Подскажу с выбором. Что вас интересует?')
    result = dict(canonical) if canonical else op.result('')
    pieces = [value for value in (reply, result.get('text', ''), extra) if value]
    result['text'] = '\n\n'.join(dict.fromkeys(pieces))
    if photos:
        result['photo_ids'] = list(dict.fromkeys(result.get('photo_ids', []) + photos))[:3]
        state = op.store.get_session(customer)
        state['presented_codes'] = photos
        if len(photos) == 1:
            state['focus_code'] = photos[0]
        op.store.save_session(customer, state, expected_version=state['version'])
        # A requested photo is accompanied by trusted facts without erasing the
        # actual answer (e.g. ingredients or the group-price calculation).
        if not effects and not _value(intent, 'estimate', []) and not _value(intent, 'offer', []):
            details = op.drink_details([op.catalog.price_line(code) for code in photos], photos=False)
            result['text'] += '\n\n' + details['text']
    if len(result['text']) > 600:
        op._trace['reply_length'] = len(result['text'])
    return result


def _clarify(op, intent, error=None):
    # No model prose here: it may be the very false success we are rejecting.
    if isinstance(error, TimeRequestError):
        return op.result(str(error))
    return op.result('Не изменила заказ. Уточните напиток, количество и нужные добавки — что именно приготовить?')


_QUESTION_MARK = re.compile(r'[?？﹖⁇⁈⁉]')
_COMPATIBLE_PENDING = {'checkout_quote', 'offer_add'}
# A waiting consent that an explicit new request (checkout, cart change)
# withdraws: the client moved on, so a later short "Да" must not commit it.
# Code-owned notice -> (session step, scoped keys, store invalidation).
_WITHDRAWN = {
    'cancel_quote': ('Отмену не выполняю.', 'cancel_quote', ('cancel_key',), 'invalidate_customer_cancellations'),
    'cancel_booking_quote': ('Отмену заявки на столик не выполняю.', 'cancel_booking_quote', ('cancel_booking_key',),
                             'invalidate_booking_cancellations'),
    'booking_quote': ('Заявку на столик пока не отправляю.', 'booking_quote', ('booking_key',), 'invalidate_booking_quotes'),
    'recipe_offer': ('Изменение рецепта не применено.', 'offer_recipe', (), None),
}


def _legacy_source(source):
    """A plan/intent from the pre-answers schema: no typed answers or workflow."""
    if hasattr(source,'legacy_workflow'):return bool(source.legacy_workflow)
    workflow=_value(source,'workflow',None)
    return _value(source,'answers',None) is None and (workflow is None or workflow=={'ready_to_checkout':False,'open_question':False})


def _model_ready(source):
    workflow=_value(source,'workflow',None)
    return (isinstance(workflow,dict) and workflow.get('ready_to_checkout') is True
            and workflow.get('open_question') is False)


def _open_signals(source,*,workflow_flag=True):
    """Typed signals that a choice is still open; malformed data is fail-safe.

    ``workflow_flag=False`` ignores only the bare workflow.open_question flag
    (the schema defaults it to true whenever answers come without workflow);
    typed clarify blocks, invalid answers/workflow and unresolved still count.
    It is used where a closed client consent/request, not the model's
    readiness, is the trigger.
    """
    reasons=[]
    if _value(source,'errors',[]):reasons.append('plan_errors')
    if _value(source,'unresolved',[]):reasons.append('unresolved')
    if _value(source,'render_errors',[]):reasons.append('render_errors')
    answers=_value(source,'answers',None)
    if answers is not None and (not isinstance(answers,list)
            or any(not isinstance(x,dict) or x.get('kind')=='clarify' for x in answers)):
        reasons.append('open_question')
    workflow=_value(source,'workflow',None)
    if workflow_flag and workflow is not None and (not isinstance(workflow,dict) or workflow.get('open_question') is True
            or (not _legacy_source(source) and workflow.get('open_question') is not False)):
        reasons.append('open_question')
    return list(dict.fromkeys(reasons))


def _gate_trace(op,path,reasons):
    op._trace.setdefault('quote_gate',[]).append({'path':path,'allowed':not reasons,'reasons':reasons})


def _consent_gate(op,source,*,path):
    """Shared open-question check for non-checkout consent steps (table/cancel)."""
    if getattr(op,'semantic_guards','enforce')!='observe':return True
    reasons=_open_signals(source,workflow_flag=False)
    _gate_trace(op,path,reasons)
    return not reasons


_DRINK_SLOTS={'drink','quantity','milk','syrup','selection','replacement'}


def _without_drink_questions(source):
    """«Какие пять напитков выберете?» leaves the drinks open, not the table. The same source without its
    typed questions about drinks; a question about the guests, the time or anything else still closes
    the gate."""
    from types import SimpleNamespace
    answers=_value(source,'answers',None);rows=_value(source,'unresolved',[])
    if isinstance(answers,list):
        answers=[x for x in answers if not (isinstance(x,dict) and x.get('kind')=='clarify' and x.get('slot') in _DRINK_SLOTS)]
    if isinstance(rows,list):rows=[x for x in rows if not (isinstance(x,dict) and x.get('slot') in _DRINK_SLOTS)]
    return SimpleNamespace(answers=answers,unresolved=rows,errors=_value(source,'errors',[]),
                           render_errors=_value(source,'render_errors',[]),workflow=_value(source,'workflow',None))


def _quote_ready(op,state,cart,source,*,trigger,path,check_pending=True):
    """The single readiness check before any NEW checkout quote is prepared.

    A financial quote needs a non-empty cart, no unresolved/open question, no
    incompatible pending step and a complete valid workflow.  ``trigger`` is
    the meaning that asks for the quote: 'checkout' (explicit request),
    'consent' (closed client consent to order a live offer), 'ready' (model
    workflow) or 'legacy' (pre-answers schema).  Code checks facts and state;
    readiness itself is never inferred from the cart alone.
    """
    reasons=[]
    if not cart:reasons.append('empty_cart')
    reasons.extend(_open_signals(source,workflow_flag=trigger!='consent'))
    if trigger=='ready' and not _model_ready(source):reasons.append('not_ready')
    if trigger=='legacy':
        if not _legacy_source(source):reasons.append('not_ready')
        # Legacy plans carry no typed open question; a question in their own
        # reply is the only signal, used solely to withhold (fail-safe).
        elif _QUESTION_MARK.search(_value(source,'reply','') or ''):reasons.append('legacy_reply_question')
    if trigger not in {'checkout','consent','ready','legacy'}:reasons.append('not_ready')
    pending=state.get('dialogue_state',{}).get('pending_action') if isinstance(state,dict) else None
    if check_pending and isinstance(pending,dict) and pending.get('kind') not in _COMPATIBLE_PENDING:
        reasons.append('incompatible_pending')
    reasons=list(dict.fromkeys(reasons))
    _gate_trace(op,path,reasons)
    return not reasons


def _withdraw_pending(op,customer,action):
    """Withdraw a superseded consent after this turn's own write.

    Returns the code-owned notice for the reply ('' when nothing to say).
    """
    notice,step,keys,invalidate=_WITHDRAWN[action['kind']]
    if invalidate:getattr(op.store,invalidate)(customer)
    state=op.store.get_session(customer)
    current=state.get('dialogue_state',{}).get('pending_action')
    if isinstance(current,dict) and current.get('id')==action['id']:
        op.store.invalidate_pending_action(customer,'withdrawn')
        state=op.store.get_session(customer)
    dirty=False
    if state.get('last_action')==step:state['last_action']='conversation';dirty=True
    for key in keys:
        if key in state:state.pop(key);dirty=True
    hold=state.get('consent_hold')
    if isinstance(hold,dict) and hold.get('id')==action['id']:state.pop('consent_hold');dirty=True
    if dirty:state=op.store.save_session(customer,state,expected_version=state['version'])
    op._trace['pending_withdrawn']=action['kind']
    if action['kind']=='recipe_offer':
        # The same edit made by this turn's own request is applied, not refused.
        payload=action.get('payload') or {}
        line=next((x for x in state.get('dialogue_state',{}).get('cart',[]) if x.get('line_id')==payload.get('target')),None)
        item=payload.get('item') or {}
        if line is not None and sorted(line.get('modifiers',[]))==sorted(item.get('modifiers',[])):return ''
    return notice


def _reply_edit(op,kind,reason):
    from .paradnaya_semantic import projection
    guard=op._trace.setdefault('semantic_guard',projection())
    events=guard.setdefault('reply_edits',[]);value={'kind':kind,'reason':reason}
    if value not in events and len(events)<50:events.append(value)


_EFFECT_OF={'add_items':'cart:add','change_quantity':'cart:quantity','replace_item':'cart:replace',
            'modify_recipe':'cart:modify','remove_item':'cart:remove','set_pickup':'pickup:set',
            'accept_pending':'cart:add'}
_PENDING_OF={'offer_add':'offer:prepare','offer_recipe':'recipe:prepare','checkout_request':'quote:prepare',
             'cancel_request':'cancel:prepare'}
_READ_OPS={'catalog_question','cart_total','order_status'}


def _turn_anchor(op):
    """relative times count from the received turn, not model latency."""
    value=getattr(op,'_turn_received_at',None)
    if isinstance(value,datetime) and value.utcoffset() is not None:return value
    return None


def _outcomes(op,source,effects,status=None):
    """per-operation outcomes; closed codes only, no customer text."""
    effects=list(effects or [])
    turn=getattr(source,'source_turn',None)
    turn=None if turn is None else str(turn)[:100]
    errors=list(dict.fromkeys(_value(source,'errors',[]) or []))
    result=[]
    rows=getattr(source,'op_results',None)
    if isinstance(rows,list) and _value(source,'act')=='plan':
        rejected=bool(errors) or status=='rejected'
        unresolved=bool(_value(source,'unresolved',[]))
        for row in rows:
            kind=row.get('op') or 'unknown';item={'op':kind,'status':'skipped','reason':None,'field':None,'source_turn':turn}
            if row.get('status')!='valid':item.update(status='rejected',reason=row.get('reason') or (errors[0] if errors else 'plan_contract'),field=row.get('field'))
            elif rejected:item['reason']='batch_rejected'
            elif unresolved:item['reason']='unresolved'
            elif kind in _READ_OPS:item['status']='applied'
            elif _PENDING_OF.get(kind) in effects:item['status']='pending_confirmation'
            elif _EFFECT_OF.get(kind) in effects:item['status']='applied'
            elif 'offer:prepare' in effects and kind in _EFFECT_OF:item['status']='pending_confirmation'
            else:item['reason']='no_effect'
            result.append(item)
        if errors or status=='rejected':
            result.append({'op':'plan','status':'rejected','reason':errors[0] if errors else 'plan_execution_conflict',
                           'field':next((x['field'] for x in result if x.get('field')),None),'source_turn':turn})
    else:
        act=_value(source,'act')
        if errors:
            name=getattr(source,'proposed_act',None) or act or 'intent'
            field=getattr(source,'rejected_field',None)
            result=[{'op':name,'status':'rejected','reason':errors[0],'field':field,'source_turn':turn},
                    {'op':'plan','status':'rejected','reason':errors[0],'field':field,'source_turn':turn}]
        elif act=='book_table':
            time=_value(source,'time') or {}
            result=[{'op':'book_table','status':'pending_confirmation' if 'booking:prepare' in effects else 'skipped',
                     'reason':None if 'booking:prepare' in effects else 'booking_incomplete','field':None,
                     'source_turn':time.get('source_turn') if isinstance(time,dict) and time.get('slot') else turn}]
        elif act=='notes':
            result=[{'op':'notes','status':'applied' if 'notes:set' in effects else 'skipped','reason':None if 'notes:set' in effects else 'no_effect','field':None,'source_turn':turn}]
    op._turn_outcomes=result
    trace=getattr(op,'_trace',None)
    if isinstance(trace,dict):
        trace['outcomes']=[dict(x) for x in result]
        failed=[{'field':row.get('field'),'op_index':row.get('index'),'source_turn':turn}
                for row in (rows if isinstance(rows,list) else []) if row.get('reason')=='plan_evidence']
        if 'plan_evidence' in errors and not failed:
            failed=[{'field':getattr(source,'rejected_field',None),'op_index':None,'source_turn':turn}]
        if failed:trace['plan_evidence']=failed[:12]
    return result


def _compose_observe(op,customer,text,intent,canonical=None,*,extra='',effects=False):
    from .paradnaya_render import compose
    try:_outcomes(op,intent,list(op._trace.get('effects',[]))+list(getattr(op,'_plan_effects',None) or []))
    except Exception:op._turn_outcomes=[]
    turn=getattr(op,'_voice_turn',None)
    if isinstance(turn,dict) and turn.get('intent') is intent and not turn.get('used'):
        # verified: the model's customer_reply is checked against the facts and the effects this turn actually
        # had. Effects of a running plan are still local to execute_plan at this point.
        from .paradnaya_understanding import build_voice
        values=list(op._trace.get('effects',[]))+list(getattr(op,'_plan_effects',None) or [])
        voice=build_voice(op,customer,text,intent,values)
        try:return compose(op,customer,intent,canonical,extra=extra,effects=effects,voice=voice)
        except Exception:
            # The plan is already executed: a voice rendering error must not turn into "could not apply". The
            # guest gets the baseline code reply.
            result=compose(op,customer,intent,canonical,extra=extra,effects=effects)
            op._trace.setdefault('render',{})['voice_render_error']=True
            return result
    return compose(op,customer,intent,canonical,extra=extra,effects=effects)


def _cancel_factual(op,customer,*,order_id=None,booking=False):
    # A new cancellation target withdraws a previous confirmation even when
    # the new target is unavailable. A later "yes" cannot act on the old one.
    op._revoke_pending(customer)
    rows=op.store.list_bookings(customer) if booking else op.store.list_orders(customer)
    rows=[x for x in rows if x['status'] in {'pending','accepted'} and (order_id is None or x['id']==order_id)]
    noun='заявки на столик' if booking else 'заказа'
    if not rows:return op.result('У вас нет '+noun+', доступного для отмены.')
    if len(rows)>1:return op.result('Уточните номер '+noun+': '+', '.join('№'+str(x['id']) for x in rows)+'.')
    row=rows[0]
    try:
        key=(op.store.prepare_booking_cancel if booking else op.store.prepare_customer_cancel)(customer,row['id'],policy='within_5_minutes')
    except ValueError:return op.result('Самостоятельная отмена доступна в первые 5 минут после оформления, пока заявку не начали выполнять.')
    state=op.store.get_session(customer);field='cancel_booking_key' if booking else 'cancel_key'
    state[field]=key;state['last_action']='cancel_booking_quote' if booking else 'cancel_quote'
    op.store.save_session(customer,state,expected_version=state['version'])
    prefix='p:bookcancel:' if booking else 'p:cancel:'
    return op.result(('Отменить заявку на столик №' if booking else 'Отменить весь заказ №')+str(row['id'])+'?',
        [[{'text':'Да, отменить заявку' if booking else 'Да, отменить заказ','callback_data':prefix+key}]])


def _execute_factual_intent(op,customer,text,intent):
    """Execute factual-only table/notes compatibility and read views."""
    from .paradnaya_factual import structured_time
    if _value(intent,'errors',[]) or _value(intent,'needs_clarification',False):
        if _value(intent,'errors',[]):op._revoke_pending(customer)
        return _compose(op,customer,text,intent)
    act=_value(intent,'act');state=op.store.get_session(customer)
    try:
        if act=='book_table':
            # «А столик?» beside a shown order keeps that order; the table request waits as its own step with
            # its own button.
            parallel=_verified(op) and _live_checkout(state) and bool(state.get('cart'))
            if not parallel:op._revoke_pending(customer)
            state=op.store.get_session(customer)
            form=copy.deepcopy(state.get('booking_form') or {})
            if intent.guests is not None:form['guests']=intent.guests
            party_question=_party_guests(op,state,form,intent,text)
            if intent.time:form['starts_at']=structured_time(intent.time['value'],now=_turn_anchor(op))
            if intent.notes:form['notes']=intent.notes['text']
            if not intent.time and not form.get('starts_at') and _verified(op):
                # «Нас пятеро, зайдём через час», then «И столик оставьте»: the arrival time the guest named
                # in this conversation; another time in this text is asked.
                from .paradnaya_state import visit_time
                from .paradnaya_time import has_time_request
                known=visit_time(state) if not has_time_request(text) else None
                if known:form['starts_at']=known
            key=None
            if form.get('guests') and form.get('starts_at') and _consent_gate(op,_without_drink_questions(intent) if _verified(op) else intent,path='booking_quote'):
                key=op.store.prepare_booking(customer,form['guests'],form['starts_at'],form.get('notes',''),force_new=not parallel)
            if parallel:
                state['booking_form']=form;state.pop('booking_key',None)
                if key:
                    from .paradnaya_state import propose_side
                    state['booking_key']=key;state=propose_side(state,'booking_quote',{'booking_key':key})
                op.store.save_session(customer,state,expected_version=state['version'])
                op._trace['effects'].append('booking:prepare' if key else 'booking:form')
                if key:
                    op._trace['booking_side']='book_table'
                    return _compose(op,customer,text,intent,op.dialogue.table_beside_order(customer))
            if not parallel:
                state['booking_form']=form;state.pop('booking_key',None);state['last_action']='booking_quote' if key else 'conversation'
                if key:state['booking_key']=key
                op.store.save_session(customer,state,expected_version=state['version'])
                op._trace['effects'].append('booking:prepare' if key else 'booking:form')
                if key and _verified(op) and _open_signals(intent,workflow_flag=False):op._trace['drinks_open']=True
            if not form.get('guests'):result=op.result(party_question or 'На сколько гостей нужна заявка на столик?')
            elif not form.get('starts_at'):result=op.result('На какую дату и время нужен столик?')
            elif not key:
                # An open question keeps the form; no registrable table request.
                result=op.result('Заявку на столик пока не отправляю: сначала уточним детали.')
            else:
                stamp=datetime.fromisoformat(form['starts_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
                from .paradnaya_wording import count_ru
                result=op.result(f'Заявка на столик: {count_ru(form["guests"],"гость")}, {stamp}, по Петербургу. Наличие места подтвердит кофейня. Отправить заявку?',
                    [[{'text':'Подтвердить заявку','callback_data':'p:bookconfirm:'+key}]])
            if intent.time and intent.time.get('slot'):op._trace['time_slot']={'slot':'pickup','source_turn':intent.time.get('source_turn')}
            return _compose(op,customer,text,intent,result)
        if act=='cancel_booking':
            if not _consent_gate(op,intent,path='cancel_booking_quote'):return _compose(op,customer,text,intent)
            return _compose(op,customer,text,intent,_cancel_factual(op,customer,order_id=_value(intent,'booking_id'),booking=True))
        if act=='notes':
            target=intent.notes['target']
            if target!='cart':
                # Existence and ownership are checked even though registered
                # orders remain immutable to the model.
                order=op.store.get_order(customer,int(target.split(':')[1]))
                return _compose(op,customer,text,intent,op.result('Уже оформленный заказ нельзя изменить в чате. Пожелание можно передать бариста при выдаче.' if order else 'Такой заказ недоступен. Можно посмотреть только свои заказы.'))
            if not state['cart']:
                offered=(state.get('offer') or {}).get('items') if _verified(op) and state.get('last_action')=='offer_add' else None
                if offered:
                    # the wish comes while the offer waits: the offer's own question stays the only one.
                    lines=[op.catalog.price_line(x['code'],x.get('quantity',1),x.get('modifiers',[])) for x in offered]
                    result=op.result('Пожелание пока не записала: напитки ещё не в корзине.\n'+'\n'.join(op.line_text(x) for x in lines)+f'\nИтого: {op.total(lines)} ₽.\nДобавить в корзину?')
                    result['_pending_kind']='offer_add';result['_offer_button']=f'Добавить · {op.total(lines)} ₽'
                    return _compose(op,customer,text,intent,result)
                return _compose(op,customer,text,intent,op.result('В корзине пока нет напитков. К какому заказу относится пожелание?'))
            if state.get('notes','')==intent.notes['text']:
                return _compose(op,customer,text,intent,op.result('Это пожелание уже указано в заказе.'))
            # A changed note in a shown quote changes its terms: a fresh summary
            # and separate consent, but only through the shared readiness gate.
            # Otherwise the change withdraws the old quote and waits.
            requote=(state.get('last_action')=='quote' and state.get('notes','')!=intent.notes['text']
                     and _quote_ready(op,state,state['cart'],intent,path='notes_requote',
                                      trigger='legacy' if _legacy_source(intent) else 'ready'))
            state['notes']=intent.notes['text'];state['last_action']='cart'
            state.get('dialogue_state',{})['pending_action']=None
            key=None
            if requote:
                _,key=op.store.save_plan_with_quote(customer,state,state['version'],state['dialogue_state']['revision'],force_new=True)
            else:op.store.save_session(customer,state,expected_version=state['version'])
            op._trace['effects'].append('notes:set')
            if key:op._trace['effects'].append('quote:prepare')
            return _compose(op,customer,text,intent,op._cart(customer,'Проверьте обновлённый заказ:' if key else 'Текущая корзина:',quote=bool(key),prepared_key=key),effects=True)
        view=_value(intent,'view')
        if view=='menu':result=op._menu()
        elif view=='cart':result=op._cart(customer)
        elif view=='orders':result=op._orders(customer)
        elif view=='bookings':result=op.result('\n'.join(op.dialogue.booking_result(x)['text'] for x in op.store.list_bookings(customer)[:10]) or 'У вас пока нет заявок на столик.')
        elif view=='info':result=op.result('«Парадная»: Санкт-Петербург, наб. канала Грибоедова, 106. Работаем круглосуточно. Доставки нет.')
        elif view=='identity':result=op.result('Да, я автоматический помощник «Парадной». Помогу с выбором и заказом.')
        else:result=None
        return _compose(op,customer,text,intent,result)
    except (ValueError,KeyError,TypeError) as error:
        intent.errors.append(getattr(error,'reason','plan_execution_conflict'))
        op._trace['semantic_guard']['fact_errors']=list(dict.fromkeys(intent.errors))[:20]
        return op.result('Не удалось применить действие. Проверьте текущий состав и уточните нужную часть.')


def _booking(op, customer, text, intent):
    state = op.store.get_session(customer)
    form = copy.deepcopy(state.get('booking_form') or {})
    guests = _value(intent, 'guests')
    if guests is not None:
        if type(guests) is not int or not 1 <= guests <= 20:
            raise ValueError('Неверное число гостей')
        form['guests'] = guests
    time = _value(intent, 'time')
    if time:
        if time.get('kind') != 'table':
            raise ValueError('Уточните время столика')
        time_text = time['text']
        if form.get('day') and not re.search(r'завтра|сегодня|через|\b\d{1,2}[./]\d{1,2}\b', time_text.casefold()):
            time_text = form['day'] + (' в ' if re.fullmatch(r'\d{1,2}:\d{2}', time_text.strip()) else ' ') + time_text
        when = pickup_time(time_text)
        if when is not None:
            form['starts_at'] = when
        else:
            day = re.search(r'\b(?:сегодня|завтра)\b|\b\d{1,2}[./]\d{1,2}(?:[./]\d{4})?\b', time['text'].casefold())
            if day:
                form['day'] = day[0]
            else:
                raise ValueError('Уточните дату и время')
    # Reuse the repository booking primitives: this only PREPARES a request.
    key = None
    if form.get('guests') and form.get('starts_at'):
        key = op.store.prepare_booking(customer, form['guests'], form['starts_at'], form.get('notes', ''))
    elif form != (state.get('booking_form') or {}):
        op.store.invalidate_booking_quotes(customer)
    state['booking_form'] = form
    state.pop('booking_key', None)
    state['last_action'] = 'booking_quote' if key else 'conversation'
    if key:
        state['booking_key'] = key
    op.store.save_session(customer, state, expected_version=state['version'])
    op._trace['effects'].append('booking:prepare' if key else 'booking:form')
    if not form.get('guests'):
        return op.result('На сколько гостей нужна заявка на столик?')
    if not form.get('starts_at'):
        return op.result('На какую дату и время нужен столик?')
    stamp = datetime.fromisoformat(form['starts_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
    from .paradnaya_wording import count_ru
    return op.result(f'Заявка на столик: {count_ru(form["guests"], "гость")}, {stamp}, по Петербургу. Наличие места подтвердит кофейня. Отправить заявку?',
                     [[{'text': 'Подтвердить заявку', 'callback_data': 'p:bookconfirm:' + key}]])


def execute(op, customer, text, intent):
    """Apply one typed intent and compose a truthful standard Operator result."""
    events=getattr(intent,'plan_events',None)
    if events and isinstance(getattr(op,'_trace',None),dict):
        op._trace.setdefault('plan_field_events',[]).extend(x for x in events[:10] if isinstance(x,dict))
    browse=_browse_prepare(op,customer,text,intent) if getattr(op,'semantic_guards','enforce')=='observe' else None
    result=_execute(op,customer,text,intent)
    if _verified(op) and isinstance(result,dict):
        # a table request waiting beside the order stays visible; the visit time the guest named is kept for a
        # later preorder.
        try:result=op.dialogue.table_followup(customer,text,result)
        except (ValueError,KeyError,TypeError):pass
        _note_visit_time(op,customer,text)
        result=_no_repeat_disclaimer(op,customer,result)
    if browse and browse['more'] and isinstance(result,dict) and result.get('photo_ids'):
        result['album_more']=list(browse['more'])
    if browse and isinstance(getattr(op,'_trace',None),dict):
        op._trace['browse']={'category':browse['category'],'photos':len(browse['codes']),
                             'more':len(browse['more']),'all_shown':browse['all_shown']}
    return result


# «Заказ ещё/пока не оформлен» at most once in a row. The previous delivered reply of this conversation
# already said it -> the sentence (or the clause) is dropped now; the summary and buttons stay code facts.
_DISCLAIMER=re.compile(r'заказ\w*\s+(?:ещё|еще|пока)\s+не\s+оформлен\w*',re.I)


def _previous_reply(state):
    history=state.get('history') if isinstance(state.get('history'),list) else []
    boundary=state.get('conversation_boundary',0)
    boundary=boundary if type(boundary) is int and 0<=boundary<=len(history) else 0
    last=history[-1] if len(history)>boundary else None
    return last.get('content') if isinstance(last,dict) and last.get('role')=='assistant' and isinstance(last.get('content'),str) else None


def _drop_disclaimer(text):
    lines=[]
    for line in text.split('\n'):
        kept=[]
        for sentence in re.split(r'(?<=[.!?…])\s+',line):
            m=_DISCLAIMER.search(sentence)
            if not m:kept.append(sentence);continue
            head=sentence[:m.start()]
            cut=max(head.rfind(x) for x in (',',':',';',' —',' –'))
            if cut<=0 or not head[:cut].strip():continue
            head=re.sub(r'(?:\s+(?:но|а|и))?\s*$','',head[:cut].rstrip(' ,:;—–'))
            if head.strip():kept.append(head.rstrip()+('.' if sentence.rstrip()[-1:] not in '?!' else sentence.rstrip()[-1]))
        if kept or not line.strip():lines.append(' '.join(kept))
    return re.sub(r'\n{3,}','\n\n','\n'.join(lines)).strip()


def _no_repeat_disclaimer(op,customer,result):
    text=result.get('text') if isinstance(result,dict) else None
    if not isinstance(text,str) or not _DISCLAIMER.search(text):return result
    try:previous=_previous_reply(op.store.get_session(customer))
    except (ValueError,KeyError,TypeError):return result
    if not previous or not _DISCLAIMER.search(previous):return result
    shown=_drop_disclaimer(text)
    if not shown or shown==text:return result
    if isinstance(getattr(op,'_trace',None),dict):op._trace['disclaimer_repeat']='dropped'
    return dict(result,text=shown)


def _note_visit_time(op,customer,text):
    """the guest's own arrival time («посидеть через час»), verified only."""
    from .paradnaya_state import note_visit_time
    try:
        state=op.store.get_session(customer);before=copy.deepcopy(state.get('visit_time'))
        turn=getattr(op,'current_turn_id',None) or state.get('dialogue_state',{}).get('current_turn')
        note_visit_time(state,text,turn,now=_turn_anchor(op))
        if state.get('visit_time')!=before:op.store.save_session(customer,state,expected_version=state['version'])
    except (ValueError,KeyError,TypeError):pass


def _preorder_time(op,state):
    """a preorder without its own time gets the known visit time: the prepared table request first, else
    the arrival time the guest named."""
    from datetime import timedelta, timezone as _tz
    from .paradnaya_state import visit_time
    now=datetime.now(_tz.utc)+timedelta(minutes=1)
    form=state.get('booking_form') if isinstance(state.get('booking_form'),dict) else {}
    for value,source in ((form.get('starts_at'),'table'),(visit_time(state),'visit')):
        if not isinstance(value,str):continue
        try:when=datetime.fromisoformat(value.replace('Z','+00:00'))
        except ValueError:continue
        if when.utcoffset() is not None and when>now:return {'value':when.astimezone(_tz.utc).isoformat(),'source':source}
    return None


def _live_checkout(state):
    """A shown checkout quote that is the current primary consent step."""
    pending=state.get('dialogue_state',{}).get('pending_action') if isinstance(state,dict) else None
    if (state.get('last_action')!='quote' or not state.get('quote_key') or not isinstance(pending,dict)
            or pending.get('kind')!='checkout_quote' or (pending.get('payload') or {}).get('quote_key')!=state.get('quote_key')):
        return False
    from .paradnaya_state import _pending
    try:_pending(state,pending['id'])
    except (ValueError,KeyError,TypeError):return False
    return True


def _execute(op, customer, text, intent):
    if getattr(op,'semantic_guards','enforce')=='observe':
        from .paradnaya_semantic import projection
        op._trace.setdefault('semantic_guard',projection())['fact_errors']=list(dict.fromkeys(_value(intent,'errors',[])))[:20]
    op._turn_outcomes=[]
    if _value(intent,'plan_version')==1:
        return execute_plan(op,customer,text,intent)
    if getattr(op,'semantic_guards','enforce')=='observe':
        result=_execute_factual_intent(op,customer,text,intent)
        try:_outcomes(op,intent,op._trace.get('effects',[]))
        except Exception:op._turn_outcomes=[]
        return result
    act = _value(intent, 'act', 'unclear')
    state = op.store.get_session(customer)
    if act=='decline' and state.get('dialogue_state'):
        from .paradnaya_state import invalidate_on
        clean=invalidate_on(state,'refusal')
        op.store.save_session(customer,clean,expected_version=state['version'],expected_dialogue_revision=state['dialogue_state']['revision'])
        state=op.store.get_session(customer)
    if act=='decline' or _value(intent,'veto') in {'negation','injection'}:
        if state.pop('selection_draft',None) is not None:
            op.store.save_session(customer,state,expected_version=state['version'])
    if _value(intent, 'errors', []):
        return _clarify(op, intent)
    try:
        draft = _value(intent,'draft_items',[]) or []
        if draft:
            # Non-executable user-origin slots, never an offer/quote/order.
            lines=op._validated_cart(_priced(op,draft))
            state=op.store.get_session(customer)
            previous=state.get('selection_draft',{})
            merged={}
            if previous.get('generation')==state.get('conversation_generation',0):
                merged={(x['code'],tuple(x.get('modifiers',[]))):x for x in previous.get('items',[])}
            for x in lines:merged[(x['code'],tuple(x.get('modifiers',[])))]=x
            lines=op._validated_cart(_priced(op,list(merged.values())))
            state['selection_draft']={'generation':state.get('conversation_generation',0),'items':[
                {'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in lines]}
            op.store.save_session(customer,state,expected_version=state['version'])
            op._trace['effects'].append('selection:draft')
            return _compose(op,customer,text,intent,extra='Обсуждаемые позиции (ещё не в корзине):\n'+'\n'.join(op.line_text(x) for x in lines))
        saved=state.get('selection_draft')
        if (act=='choose' and isinstance(saved,dict) and saved.get('generation')==state.get('conversation_generation',0)
                and not _value(intent,'needs_clarification',False) and not _value(intent,'veto')):
            latest=op._validated_cart(_priced(op,_value(intent,'items',[]) or [])) if _value(intent,'items',[]) else []
            merged={(x['code'],tuple(x.get('modifiers',[]))):x for x in saved['items']}
            for x in latest:merged[(x['code'],tuple(x.get('modifiers',[])))]=x
            lines=_priced(op,list(merged.values()));op._validated_cart(state['cart']+lines)
            state=op.store.get_session(customer)
            state.pop('selection_draft',None)
            when=pickup_time(intent.time['text']) if intent.time else None
            state['offer']={'items':[{'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in lines]}
            if when:state['offer']['requested_pickup_at']=when
            state['last_action']='offer_add'
            op.store.save_session(customer,state,expected_version=state['version'])
            op._trace['effects'].append('offer:from_draft')
            return _compose(op,customer,text,intent,extra='Проверьте весь состав:\n'+'\n'.join(op.line_text(x) for x in lines)+f'\nИтого: {op.total(lines)} ₽.'+(('\nСамовывоз: '+datetime.fromisoformat(when).astimezone(ZONE).strftime('%d.%m %H:%M')) if when else '')+'\nДобавить эти напитки в корзину?')
    except (ValueError,KeyError,TypeError) as error:
        return _clarify(op,intent,error)
    veto = _value(intent, 'veto')
    if veto and act in EFFECT_ACTS:
        return _compose(op, customer, text, intent)
    if _value(intent, 'needs_clarification', False) and act in EFFECT_ACTS:
        return _compose(op, customer, text, intent)
    try:
        # Confirmation is exclusively Dialogue.pending / nonce callbacks.
        if act == 'confirm':
            return op.result('Для отправки заказа нужно подтвердить показанный состав. Напишите «Оформите заказ», чтобы его проверить.')
        if act == 'cancel_order':
            return _compose(op, customer, text, intent, op.dialogue.cancel(customer, text))
        if act == 'cancel_booking':
            return _compose(op, customer, text, intent, op.dialogue.cancel_booking(customer, text))
        if act == 'book_table':
            return _compose(op, customer, text, intent, _booking(op, customer, text, intent))

        state = op.store.get_session(customer)
        proposed = copy.deepcopy(state)
        effects = []
        items = _value(intent, 'items', []) or []
        if act in CART_ACTS:
            if not items:
                raise ValueError('Нет напитка')
            if act == 'choose':
                priced = _priced(op, items)
                index = _value(intent, 'replace_index')
                if index is not None:
                    if type(index) is not int or not 1 <= index <= len(state['cart']):
                        raise ValueError('Нет такой позиции')
                    proposed['cart'].pop(index-1)
                proposed['cart'] = op._validated_cart(proposed['cart'] + priced)
                effects.append('cart:replace' if index is not None else 'cart:add')
                proposed['focus_code'] = priced[-1]['code']
            elif act == 'remove':
                indices = [_line_index(item, state) for item in items]
                if len(set(indices)) != len(indices):
                    raise ValueError('Повторная позиция')
                for index in sorted(indices, reverse=True):
                    proposed['cart'].pop(index-1)
                effects.append('cart:remove')
            else:
                indices = set()
                for item in items:
                    index = _line_index(item, state)
                    if index in indices:
                        raise ValueError('Повторная позиция')
                    indices.add(index)
                    old = state['cart'][index-1]
                    quantity = item.get('quantity', old['quantity']) if act == 'set_quantity' else old['quantity']
                    mods = item.get('modifiers', old['modifiers']) if act == 'modify' else old['modifiers']
                    proposed['cart'][index-1] = op.catalog.price_line(old['code'], quantity, mods)
                effects.append('cart:modify' if act == 'modify' else 'cart:quantity')
            proposed['cart'] = op._validated_cart(proposed['cart'])
            proposed['last_action'] = 'cart'
            proposed.pop('offer', None)
            if not proposed['cart']:
                proposed['notes'] = ''
                proposed['requested_pickup_at'] = None

        time = _value(intent, 'time')
        when = None
        if time and act in EFFECT_ACTS:
            if time.get('kind') != 'pickup':
                raise ValueError('Неверная цель времени')
            when = pickup_time(time['text'])
            if when is None:
                raise ValueError('Не распознано время')
            if proposed['cart'] or act != 'set_time' or not op.store.list_orders(customer):
                proposed['requested_pickup_at'] = when
                effects.append('pickup:set')

        notes = _value(intent, 'notes')
        if notes and act in EFFECT_ACTS:
            if notes.get('target') != 'cart' or not proposed['cart']:
                return op.result('Уже оформленный заказ нельзя изменить в чате. Пожелание можно передать бариста; к новому заказу его не добавляю.')
            if not isinstance(notes.get('text'), str) or not 0 < len(notes['text']) <= 2000:
                raise ValueError('Некорректное пожелание')
            proposed['notes'] = notes['text']
            effects.append('notes:set')

        # A read-only act ignores every purchase/time/notes field, even when a
        # malicious model supplies a perfectly valid-looking payload.
        if act in READ_ONLY or act not in EFFECT_ACTS:
            effects = []
            proposed = state
        if effects:
            op.store.save_session(customer, proposed, expected_version=state['version'])
            op._trace['effects'].extend(effects)

        if act == 'checkout':
            current = op.store.get_session(customer)
            ready = _quote_ready(op, current, current['cart'], intent, trigger='checkout', path='intent_checkout', check_pending=False)
            return _compose(op, customer, text, intent, op._cart(customer, 'Проверьте заказ:', quote=ready), effects=bool(effects))
        if act == 'set_time' and when and not effects:
            canonical = op.dialogue.apply_time(customer, text, when, target='pickup')
            op._trace['effects'].append('arrival:notice')
            return _compose(op, customer, text, intent, canonical)
        if effects:
            canonical = op._cart(customer, 'Текущая корзина:') if proposed['cart'] else op.result('Корзина пуста. Уже оформленные заказы сохранены.')
            if when and not proposed['cart']:
                stamp = datetime.fromisoformat(when).astimezone(ZONE).strftime('%d.%m в %H:%M')
                canonical = op.result(f'Время предзаказа: {stamp}, по Петербургу. Какой напиток приготовить?')
            return _compose(op, customer, text, intent, canonical, effects=True)

        view = _value(intent, 'view')
        if view == 'menu':
            return _compose(op, customer, text, intent, op._menu())
        if view == 'cart':
            return _compose(op, customer, text, intent, op._cart(customer))
        if view == 'orders':
            return _compose(op, customer, text, intent, op._orders(customer))
        if view == 'bookings':
            bookings = op.store.list_bookings(customer)
            lines = [op.dialogue.booking_result(item)['text'] for item in bookings[:10]]
            return _compose(op, customer, text, intent, op.result('\n'.join(lines) if lines else 'У вас пока нет заявок на столик.'))
        if view == 'info':
            return _compose(op, customer, text, intent, op.result('«Парадная»: Санкт-Петербург, наб. канала Грибоедова, 106. Работаем круглосуточно. Доставки нет.'))
        if view == 'identity':
            return op.result('Да, я автоматический помощник «Парадной». Помогу с выбором и заказом.')

        estimate = _value(intent, 'estimate', []) or []
        extra = ''
        if estimate:
            lines = _priced(op, estimate)
            extra = '\n'.join(op.line_text(line) for line in lines) + f'\nИтого: {op.total(lines)} ₽.'
            op._trace['effects'].append('estimate')
        offer = _value(intent, 'offer', []) or []
        # A shown, validated group calculation is a concrete proposal, never a
        # purchase. Bind the follow-up "да, добавьте" to exactly these lines.
        if estimate and not offer and act=='question' and veto in {None,'question'}:
            offer=estimate
        if offer and veto in {None,'question'} and act in {'question', 'choose', 'unclear'} and not _value(intent, 'needs_clarification', False):
            lines = _priced(op, offer)
            try:op._validated_cart(state['cart'] + lines)
            except ValueError:
                lines=[]  # Price consultation remains valid when the cart is full.
            if lines:
                state['offer'] = {'items': [{'code': item['code'], 'quantity': item['quantity'], 'modifiers': item['modifiers']} for item in lines]}
                state['last_action'] = 'offer_add'
                state['presented_codes'] = list(dict.fromkeys(item['code'] for item in lines))
                op.store.save_session(customer, state, expected_version=state['version'])
                if not estimate:
                    extra = '\n'.join(op.line_text(line) for line in lines) + f'\nИтого: {op.total(lines)} ₽.'
                extra += '\nДобавить в корзину?'
        # If the draft contained a price but no explicit estimate, replace it
        # with the relevant catalog price rather than letting it disappear.
        if not extra and _MONEY.search(_value(intent, 'reply', '')):
            codes = mentioned_codes(text)
            if codes:
                extra = '\n'.join(op.line_text(op.catalog.price_line(code)) for code in codes[:3])
        return _compose(op, customer, text, intent, extra=extra)
    except (ValueError, KeyError, TypeError, IndexError) as error:
        return _clarify(op, intent, error)


def _plural_drinks(n):
    if n%10==1 and n%100!=11:return 'напиток'
    if 2<=n%10<=4 and not 12<=n%100<=14:return 'напитка'
    return 'напитков'


def _keep_offer_with_time(op,customer,text,plan,state,proposed,effects):
    """a time for a live delivered add-offer is compatible with it.

    The time is saved, the SAME composition is offered again with the time
    (a fresh pending offer, a fresh delivery ACK and a scoped button); nothing
    is added without a later consent. Any other mutation, a refusal or an
    unrelated request keeps the old behaviour (offer withdrawn or rebuilt).
    """
    if getattr(op,'semantic_guards','enforce')!='observe':return None
    live=state.get('dialogue_state',{}).get('pending_action')
    operations=plan.operations
    if (not isinstance(live,dict) or live.get('kind')!='offer_add' or not live.get('delivered_ack')
            or plan.requires_offer or plan.speech_act=='decline'
            or [x.op for x in operations if x.op not in _READ_OPS]!=['set_pickup']):return None
    from .paradnaya_state import _pending
    try:_pending(state,live['id'])
    except (ValueError,KeyError,TypeError):return None
    items=(live.get('payload') or {}).get('items')
    when=proposed.get('requested_pickup_at')
    if not isinstance(items,list) or not items or not when or proposed.get('cart')!=state.get('cart'):return None
    lines=[op.catalog.price_line(x.get('code'),x.get('quantity',1),x.get('modifiers',[])) for x in items]
    op._validated_cart(state['cart']+lines)
    prepared=copy.deepcopy(proposed)
    when=op.store._requested_pickup(when);prepared['requested_pickup_at']=when
    prepared['offer']={'items':[{'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in lines],
                       'requested_pickup_at':when}
    prepared['last_action']='offer_add';prepared['dialogue_state']['pending_action']=None
    op.store.save_session(customer,prepared,expected_version=state['version'],expected_dialogue_revision=plan.base_dialogue_revision)
    effects.extend(['pickup:set','offer:prepare'])
    cups=sum(x['quantity'] for x in lines);total=op.total(lines)
    stamp=datetime.fromisoformat(when).astimezone(ZONE).strftime('%d.%m в %H:%M')
    extra=(ready_line(visit_mode(state),stamp)+'\n\n'
           'Проверьте весь состав:\n'+'\n'.join(op.line_text(x) for x in lines)+f'\nИтого: {total} ₽.\n'
           +(f'Добавить этот напиток на {total} ₽?' if cups==1 else f'Добавить эти {cups} {_plural_drinks(cups)} на {total} ₽?'))
    result=_compose(op,customer,text,plan,extra=extra)
    result['_pending_kind']='offer_add';result['_offer_button']=f'Добавить · {total} ₽'
    op._trace['offer_kept']={'reason':'compatible_time'}
    return result


def execute_plan(op, customer, text, plan):
    """Commit a validated proposed session once; quote/consent stay separate."""
    from .paradnaya_state import (ensure_state, stage_draft, repair_prompt, shown,
                                 public_snapshot, StateConflict)
    from .paradnaya_plan import trace_record
    state=op.store.get_session(customer);effects=[]
    op._plan_effects=effects  # read by _compose_observe in verified mode
    def finish(result,status):
        after=op.store.get_session(customer)
        op._trace['plan']=trace_record(plan,revision_after=after['version'],status=status,effects=effects)
        try:_outcomes(op,plan,effects,status)
        except Exception:op._turn_outcomes=[]
        op._trace['effects'].extend(x for x in effects if x not in op._trace['effects'])
        if getattr(op,'semantic_guards','enforce')=='observe':
            op._trace['semantic_guard']['fact_errors']=list(dict.fromkeys(plan.errors))[:20]
        return result
    if (state['version']!=plan.base_revision or state.get('conversation_generation',0)!=plan.generation
            or state.get('dialogue_state',{}).get('revision',0)!=plan.base_dialogue_revision):
        plan.errors.append('plan_stale_revision')
        return finish(op.result('Состав изменился. Проверьте текущую корзину и повторите изменение.'),'rejected')
    from .paradnaya_dialogue import declined
    observe=getattr(op,'semantic_guards','enforce')=='observe'
    refused=plan.speech_act=='decline' or (not observe and not plan.operations and declined(text))
    if refused:
        if observe:op._revoke_pending(customer)
        op.store.invalidate_pending_action(customer,'whole_order_refusal')
        state=op.store.get_session(customer)
        if plan.errors or plan.unresolved or not plan.operations:
            return finish(_compose(op,customer,text,plan),'question')
    if plan.errors or plan.unresolved:
        # No business effect survives an invalid or unresolved plan. A bounded
        # user-origin draft can preserve the safe part without masquerading as
        # a cart, quote or registered order.
        try:
            prepared=stage_draft(state,plan.draft_lines,plan.unresolved,source_turn=plan.source_turn)
            if observe:
                from .paradnaya_state import mark_selection_open
                prepared=mark_selection_open(prepared,collection='draft')
            if plan.draft_lines:
                prepared=shown(prepared,collection='draft');effects.append('selection:draft')
            op.store.save_session(customer,prepared,expected_version=state['version'],
                                  expected_dialogue_revision=state.get('dialogue_state',{}).get('revision',0))
            question=repair_prompt(op.store.get_session(customer))
            lines=op.store.get_session(customer)['dialogue_state']['draft']
            if observe:
                # unresolved.question is model prose, not a verified fact. New
                # replies have typed clarification blocks; old plans receive a
                # complete code question rather than an untrusted assertion.
                from .paradnaya_render import CLARIFY
                if any(x['kind']=='clarify' for x in getattr(plan,'answers',[]) or []):question=''
                else:
                    slot=plan.unresolved[-1].get('slot') if plan.unresolved else 'selection'
                    question=CLARIFY.get(slot,CLARIFY['selection'])
            if lines:
                summary='Обсуждаемые позиции (ещё не в корзине):\n'+'\n'.join(op.line_text(op.catalog.price_line(x['code'],x['quantity'],x['modifiers'])) for x in lines)
                question=('\n\n'.join(x for x in (question,summary) if x))
            if observe:
                return finish(_compose(op,customer,text,plan,extra=question),'draft' if lines else 'rejected')
            return finish(op.result(question),'draft' if lines else 'rejected')
        except (ValueError,TypeError,KeyError):
            return finish(op.result('Уточните, какую позицию и как изменить. Корзина не изменена.'),'rejected')
    try:
        proposed=plan.proposed_state
        if proposed is None:return finish(op.result('Корзина не изменена. Уточните нужное действие.'),'rejected')
        operations=plan.operations
        anchor=_turn_anchor(op)
        for item in operations:
            # one fixed anchor per turn; a re-read never shifts the time.
            spec=item.data.get('time') if item.op=='set_pickup' else None
            if anchor is not None and isinstance(spec,dict) and spec.get('kind')=='relative' and type(spec.get('minutes')) is int:
                from datetime import timedelta, timezone as _tz
                when=(anchor+timedelta(minutes=spec['minutes'])).astimezone(_tz.utc).isoformat()
                item.data['requested_pickup_at']=when;proposed['requested_pickup_at']=when
                if isinstance(proposed.get('pickup_provenance'),dict):proposed['pickup_provenance']['value']=when
        if observe and any(x.op=='accept_pending' for x in operations):
            accepted=[x for x in operations if x.op=='accept_pending'];times=[x for x in operations if x.op=='set_pickup']
            if len(accepted)!=1 or len(times)>1 or len(operations)!=1+len(times):raise ValueError('Conflicting pending operation')
            from .paradnaya_factual import action_reference
            pending=state.get('dialogue_state',{}).get('pending_action')
            if not isinstance(pending,dict) or pending.get('kind')!='offer_add' or action_reference(pending)!=accepted[0].data.get('action_ref'):
                raise ValueError('Pending changed')
            from .paradnaya_dialogue import consent
            checkout=(consent(text)==(True,'order')
                and _quote_ready(op,state,proposed['cart'],plan,trigger='consent',path='offer_accept_checkout'))
            if times:
                # «Да, будем через час»: accept exactly the delivered offer,
                # then record this turn's own pickup time. Never a checkout
                # quote here: a closed order consent has no time words.
                saved=op.store.consume_pending_offer(customer,pending['id'],proposed['cart'],None,
                    expected_version=state['version'],prepare_checkout=False)
                effects.append('cart:add')
                try:
                    after=op.store.get_session(customer)
                    after['requested_pickup_at']=proposed['requested_pickup_at']
                    after['pickup_provenance']=copy.deepcopy(proposed.get('pickup_provenance'))
                    op.store.save_session(customer,after,expected_version=after['version'],
                        expected_dialogue_revision=after.get('dialogue_state',{}).get('revision',0))
                    effects.append('pickup:set')
                except (ValueError,KeyError,TypeError):
                    plan.op_results=[dict(x,status='rejected',reason='plan_execution_conflict') if x.get('op')=='set_pickup' else x for x in plan.op_results]
                return finish(_compose(op,customer,text,plan,op._cart(customer,'Текущая корзина:'),effects=True),'applied')
            saved=op.store.consume_pending_offer(customer,pending['id'],proposed['cart'],
                proposed.get('requested_pickup_at'),expected_version=state['version'],prepare_checkout=checkout)
            effects.append('cart:add')
            if checkout:
                effects.append('quote:prepare')
                return finish(_compose(op,customer,text,plan,op._cart(customer,'Проверьте заказ:',quote=True,prepared_key=saved['quote_key']),effects=True),'applied')
            return finish(_compose(op,customer,text,plan,op._cart(customer,'Текущая корзина:'),effects=True),'applied')
        kept=_keep_offer_with_time(op,customer,text,plan,state,proposed,effects)
        if kept is not None:return finish(kept,'draft')
        # A bare closed-lexicon consent ("Да", "Давай") names no drink. Without a
        # live add-offer it cannot be evidence for a cart mutation: at most it
        # yields a concrete add-offer that only the NEXT consent may add.
        bare_offer=False
        mutating=[x.op for x in operations if x.op in {'add_items','change_quantity','replace_item','modify_recipe','remove_item'}]
        if observe and mutating:
            from .paradnaya_dialogue import consent
            live=state.get('dialogue_state',{}).get('pending_action')
            if consent(text) is not None and not (isinstance(live,dict) and live.get('kind')=='offer_add'):
                from .paradnaya_semantic import event
                event(op._trace,'consent_lexicon','bare_consent_without_offer',effect_kind='cart')
                if set(mutating)!={'add_items'}:
                    return finish(_compose(op,customer,text,plan,extra='Корзина не изменена. Уточните, что именно изменить.'),'rejected')
                bare_offer=True
            # a question about a property is not a choice either: the drink is offered, the cart waits for the
            # guest's own «да».
            elif (_verified(op) and set(mutating)=={'add_items'} and not any(x.op=='set_pickup' for x in operations)
                    and _asks_about_drink(text,any(y.get('recipe') or y.get('modifiers') for x in operations if x.op=='add_items' for y in x.data.get('items') or []))):
                op._trace['offer_kept']={'reason':'question_about_drink'}
                bare_offer=True
        # References to a non-executable user draft produce an exact offer,
        # never a silent purchase or automatic order registration.
        if plan.requires_offer or bare_offer:
            if observe and not any(x.op in {'add_items','offer_add'} for x in operations):
                # A draft edit is still a draft. Do not silently carry any
                # unreferenced slots into a purchase or invent a consent step.
                proposed['selection_draft']={'generation':plan.generation,'items':[
                    {'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in proposed['dialogue_state']['draft']]}
                proposed['last_action']='conversation';proposed.pop('offer',None);proposed['dialogue_state']['pending_action']=None
                op.store.save_session(customer,proposed,expected_version=state['version'],expected_dialogue_revision=plan.base_dialogue_revision)
                effects.append('selection:draft')
                lines=proposed['dialogue_state']['draft']
                summary='Обсуждаемые позиции (ещё не в корзине):\n'+'\n'.join(op.line_text(op.catalog.price_line(x['code'],x['quantity'],x['modifiers'])) for x in lines)
                return finish(_compose(op,customer,text,plan,extra=summary),'draft')
            before=state['cart'];before_map={}
            for x in before:
                key=(x['code'],tuple(x['modifiers']));before_map[key]=before_map.get(key,0)+x['quantity']
            if not observe:before_map={(x['code'],tuple(x['modifiers'])):x['quantity'] for x in before}
            offer=[]
            for x in proposed['cart']:
                key=(x['code'],tuple(x['modifiers']))
                if observe:
                    kept=min(x['quantity'],before_map.get(key,0));before_map[key]=before_map.get(key,0)-kept;q=x['quantity']-kept
                else:q=x['quantity']-before_map.get(key,0)
                if q>0:offer.append(op.catalog.price_line(x['code'],q,x['modifiers']))
            if not offer:
                return finish(op.result('Изменение черновика не добавляет напитков. Уточните итоговый состав.'),'rejected')
            op._validated_cart(state['cart']+offer)
            prepared=ensure_state(state)
            prepared['selection_draft']={'generation':plan.generation,'items':[
                {'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in offer]}
            prepared['offer']={'items':prepared['selection_draft']['items']}
            if proposed.get('requested_pickup_at')!=state.get('requested_pickup_at'):
                prepared['offer']['requested_pickup_at']=proposed['requested_pickup_at']
            prepared['last_action']='offer_add'
            if observe:prepared.pop('selection_open',None)
            op.store.save_session(customer,prepared,expected_version=state['version'],expected_dialogue_revision=plan.base_dialogue_revision)
            effects.append('offer:prepare')
            extra='Проверьте весь состав:\n'+'\n'.join(op.line_text(x) for x in offer)+f'\nИтого: {op.total(offer)} ₽.\nДобавить эти напитки в корзину?'
            result=_compose(op,customer,text,plan,extra=extra)
            if observe:result['_pending_kind']='offer_add'
            if bare_offer and (op._trace.get('offer_kept') or {}).get('reason')=='question_about_drink':
                result['_offer_button']=f'Добавить · {op.total(offer)} ₽'
            return finish(result,'draft')
        verified=observe and _verified(op)
        if (verified and any(x.op=='add_items' for x in operations) and plan.speech_act!='decline'
                and not proposed.get('requested_pickup_at') and not state.get('requested_pickup_at')):
            # «заказать заранее» to a named visit or table time.
            preorder=_preorder_time(op,proposed)
            if preorder:
                proposed['requested_pickup_at']=preorder['value']
                proposed['pickup_provenance']={'value':preorder['value'],'source_turn':plan.source_turn,'generation':plan.generation}
                op._trace['preorder_time']=preorder['source']
        changed=(proposed['cart']!=state['cart'] or proposed.get('requested_pickup_at')!=state.get('requested_pickup_at')
                 or proposed.get('notes','')!=state.get('notes',''))
        if observe and any(x.op=='offer_recipe' for x in operations):
            item=next(x for x in operations if x.op=='offer_recipe')
            # Its acceptance prepares a checkout quote, so an open question
            # withholds the proposal itself.
            if not _consent_gate(op,plan,path='recipe_offer'):
                return finish(_compose(op,customer,text,plan),'question')
            prepared=op._recipe_offer(customer,item.data['target'],item.data['item'])
            effects.append('recipe:prepare')
            return finish(_compose(op,customer,text,plan,prepared),'draft')
        quote_key=None
        explicit=any(x.op=='checkout_request' for x in operations)
        workflow=getattr(plan,'workflow',{}) or {}
        purchase_change=any(x.op in {'add_items','change_quantity','replace_item','modify_recipe','remove_item','set_pickup'} for x in operations)
        from .paradnaya_state import has_selection_open,mark_selection_open
        readonly_turn=any(x.op in {'catalog_question','cart_total','order_status'} for x in operations) or any(x['kind'] not in {'social'} for x in getattr(plan,'answers',[]) or [])
        closing=(has_selection_open(state) and not readonly_turn and plan.speech_act in {None,'request'}
                 and not proposed.get('dialogue_state',{}).get('draft') and not proposed.get('dialogue_state',{}).get('unresolved'))
        # An explicit new request (coffee checkout of a non-empty basket or a
        # cart change) supersedes a waiting incompatible consent: the client
        # left that question. It is withdrawn first, so the shared readiness
        # gate never sees it and no stale "Да" can commit it later. Only the
        # client's explicit checkout then gets a fresh quote; model readiness
        # alone never quotes in the turn that withdrew another consent.
        withdrawn=None
        live=state.get('dialogue_state',{}).get('pending_action')
        if (observe and isinstance(live,dict) and live.get('kind') in _WITHDRAWN
                and ((explicit and proposed.get('cart')) or purchase_change)):
            withdrawn=copy.deepcopy(live)
        # drinks added to a prepared table request («и заказать заранее…») are a preorder for that visit, not
        # a change of mind: the table request is kept and waits beside the order.
        keep_booking=None
        if (verified and withdrawn and withdrawn.get('kind')=='booking_quote'
                and any(x.op=='add_items' for x in operations) and proposed.get('cart')):
            form=state.get('booking_form') if isinstance(state.get('booking_form'),dict) else {}
            key=state.get('booking_key')
            if form.get('guests') and form.get('starts_at') and key and (withdrawn.get('payload') or {}).get('booking_key')==key:
                keep_booking=key;withdrawn=None
        # What asks for a quote is a meaning (explicit request, model workflow
        # or the legacy requote of a changed quoted basket); whether one may be
        # prepared is decided only by the shared readiness gate.
        trigger='checkout' if explicit else None
        if observe and trigger is None:
            if proposed.get('cart') and ((changed and purchase_change) or closing) and _model_ready(plan):trigger='ready'
            elif changed and state.get('last_action')=='quote':
                # Changing a quoted basket prepares a new quote; it never consumes
                # either the old consent or the model's extended "yes". An open
                # choice instead withdraws the old scope and waits for completion.
                trigger='ready' if _model_ready(plan) else 'legacy' if _legacy_source(plan) else None
                # only a new pickup time for a live quoted basket (same cart) re-quotes with the new time,
                # independent of the model's readiness flag; an open question still withholds it (shared gate,
                # 'checkout' trigger). Never commits here.
                quoted=state.get('dialogue_state',{}).get('pending_action')
                if (trigger is None and isinstance(quoted,dict) and quoted.get('kind')=='checkout_quote'
                        and proposed.get('cart')==state.get('cart')
                        and [x.op for x in operations if x.op not in _READ_OPS]==['set_pickup']):
                    trigger='checkout';op._trace['time_requote']=True
        if keep_booking and trigger is None and changed and not _open_signals(plan):
            # A closed preorder beside the table request is shown as a send
            # summary at once (quote, never a commit).
            trigger='checkout'
        checkout=trigger is not None and _quote_ready(op,state,proposed.get('cart'),plan,trigger=trigger,
                                                      path='plan_'+trigger,check_pending=observe and not keep_booking and (withdrawn is None or trigger!='checkout'))
        if changed or checkout:
            # a pickup time alone is compatible with an open user draft and its question; only a composition
            # change or a quote closes it.
            time_only=(observe and not checkout and changed
                       and not any(x.op in {'add_items','change_quantity','replace_item','modify_recipe','remove_item'} for x in operations)
                       and bool(state.get('dialogue_state',{}).get('draft')))
            if observe:
                if checkout:proposed.pop('selection_open',None)
                elif purchase_change and workflow.get('open_question') and not time_only:
                    proposed=mark_selection_open(proposed,version=state['version']+int(changed))
                if time_only and isinstance(proposed.get('selection_open'),dict) and has_selection_open(state):
                    proposed['selection_open']['revision']=state['version']+1
            proposed['last_action']='cart';proposed.pop('offer',None)
            if not time_only:
                proposed.pop('selection_draft',None)
                proposed['dialogue_state']['draft']=[];proposed['dialogue_state']['unresolved']=[]
            proposed['dialogue_state']['pending_action']=None
            if checkout:
                if observe:
                    _,quote_key=op.store.save_plan_with_quote(customer,proposed,state['version'],plan.base_dialogue_revision,force_new=True)
                else:_,quote_key=op.store.save_plan_with_quote(customer,proposed,state['version'],plan.base_dialogue_revision)
            else:
                op.store.save_session(customer,proposed,expected_version=state['version'],expected_dialogue_revision=plan.base_dialogue_revision)
            if keep_booking:
                # The table request keeps its quote: beside a fresh send summary
                # it is a side step; otherwise it stays the step to confirm.
                kept=op.store.get_session(customer)
                if checkout:
                    from .paradnaya_state import propose_side
                    kept=propose_side(kept,'booking_quote',{'booking_key':keep_booking})
                else:kept['last_action']='booking_quote';kept['booking_parallel']=True
                kept['booking_key']=keep_booking
                op.store.save_session(customer,kept,expected_version=kept['version'])
                op._trace['booking_side']='kept' if checkout else 'primary'
            if changed:
                names={'add_items':'cart:add','change_quantity':'cart:quantity','replace_item':'cart:replace',
                       'modify_recipe':'cart:modify','remove_item':'cart:remove','set_pickup':'pickup:set'}
                effects.extend(names[x.op] for x in operations if x.op in names)
        notice=_withdraw_pending(op,customer,withdrawn) if withdrawn else ''
        lead=lambda text:(notice+' '+text) if notice else text
        extra=[]
        for item in operations:
            if item.op=='cart_total':
                lines=op.store.get_session(customer)['cart']
                extra.append(('\n'.join(op.line_text(x) for x in lines)+'\nИтого: '+str(op.total(lines))+' ₽.') if lines else 'В корзине пока нет напитков.')
            elif item.op=='order_status':
                from .paradnaya_render import status_text
                extra.append(status_text(op,customer,item.data.get('order_id'),details=True))
            if item.op=='catalog_question':
                if item.data['topic']=='desserts':extra.append('Десертов в предоставленном меню нет.')
                if item.data.get('items'):
                    lines=[op.catalog.price_line(x['code'],x['quantity'],x.get('recipe',[])) for x in item.data['items']]
                    extra.append('\n'.join(op.line_text(x) for x in lines)+f'\nИтого: {op.total(lines)} ₽.')
                    effects.append('estimate')
                    if (not observe and not changed and not refused and item.data['topic']=='price' and classify(text) in {None,'question'}):
                        result=op._offer_unapplied(customer,{'items':lines})
                        if result:return finish(_compose(op,customer,text,plan,result,extra='\n'.join(extra)),'question')
        for item in operations:
            if item.op=='checkout_request' and checkout:
                effects.append('quote:prepare')
                return finish(_compose(op,customer,text,plan,op._cart(customer,lead('Проверьте заказ:'),quote=True,prepared_key=quote_key),extra='\n'.join(extra),effects=changed),'applied')
            elif item.op=='cancel_request':
                if observe and not _consent_gate(op,plan,path='cancel_quote'):
                    # An open question is not a closed cancellation request.
                    return finish(_compose(op,customer,text,plan,extra='\n'.join(extra)),'question')
                order=item.data.get('order_id')
                request='Отмените заказ'+(' №'+str(order) if order else '')
                result=_cancel_factual(op,customer,order_id=order) if observe else op.dialogue.cancel(customer,request)
                if op.store.get_session(customer).get('last_action')=='cancel_quote':effects.append('cancel:prepare')
                return finish(_compose(op,customer,text,plan,result,extra='\n'.join(extra)),'applied')
        if observe and checkout:
            effects.append('quote:prepare')
            return finish(_compose(op,customer,text,plan,op._cart(customer,lead('Проверьте обновлённый заказ:'),quote=True,prepared_key=quote_key),extra='\n'.join(extra),effects=changed),'applied')
        if changed:
            current=op.store.get_session(customer)
            draft=current.get('dialogue_state',{}).get('draft') if observe else None
            if not current['cart'] and draft and current.get('requested_pickup_at'):
                stamp=datetime.fromisoformat(current['requested_pickup_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
                result=op.result(lead(ready_line(visit_mode(current),stamp)+'\n\n'
                    'Обсуждаемые позиции (ещё не в корзине):\n'+'\n'.join(op.line_text(op.catalog.price_line(x['code'],x['quantity'],x['modifiers'])) for x in draft)))
            else:
                result=op._cart(customer,lead('Текущая корзина:')) if current['cart'] else op.result(lead('Корзина пуста. Уже зарегистрированные заказы сохранены.'))
            return finish(_compose(op,customer,text,plan,result,extra='\n'.join(extra),effects=True),'applied')
        if notice:extra.insert(0,notice)
        if plan.view:
            from types import SimpleNamespace
            fallback=SimpleNamespace(act='question',reply='' if observe else plan.reply,view=plan.view,photo_codes=[] if observe else plan.photo_codes)
            viewed=execute(op,customer,text,fallback)
            if observe:return finish(_compose(op,customer,text,plan,viewed,extra='\n'.join(extra)),'question')
            return finish(viewed,'question')
        result=_compose(op,customer,text,plan,extra='\n'.join(extra))
        return finish(_offer_again(op,customer,result) if observe and _verified(op) else result,'question')
    except (ValueError,KeyError,TypeError,StateConflict) as error:
        plan.errors.append(getattr(error,'reason','plan_execution_conflict'))
        return finish(op.result('Не удалось применить изменение. Проверьте текущий состав и уточните нужную позицию.'),'rejected')
