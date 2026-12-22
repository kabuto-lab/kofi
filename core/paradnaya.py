"""Paradnaya dialogue and cart. Money and order effects are owned by Python, never the model."""
import copy
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .orders import OrderStore
from .paradnaya_dialogue import Dialogue, YES, affirmative, consent, norm, _CONSENT, closed_consent, closed_form
from .paradnaya_catalog import ParadnayaCatalog
from .provider import Provider, ProviderError
from .paradnaya_language import mentioned_codes, photo_intent, generic_photo_target, claims_photo, consultation_intent, no_photos, negated, refers_back, starts_with_drink
from .paradnaya_time import TimeRequestError

STATUS = {'pending':'Ожидает подтверждения кофейней', 'accepted':'Принят кофейней',
          'preparing':'Готовится', 'ready':'Готов к выдаче', 'issued':'Выдан', 'cancelled':'Отменён'}
MOD_NAMES = {'oat_milk':'овсяный напиток', 'extra_espresso':'дополнительный эспрессо',
             'no_syrup':'без сиропа', 'no_added_sugar':'без добавления сахара', 'warm':'тёплый',
             'syrup:vanilla':'ванильный сироп', 'syrup:caramel':'карамельный сироп',
             'syrup:salted_caramel':'сироп солёная карамель', 'syrup:hazelnut':'ореховый сироп',
             'syrup:coconut':'кокосовый сироп', 'syrup:chocolate':'шоколадный сироп'}
ADDRESS = 'Санкт-Петербург, наб. канала Грибоедова, 106'
# the same guest text again within this many seconds of a finished turn.
DOUBLE_SEND_SECONDS = 10
SENT_AT_MAX_AGE = 24*3600   # Telegram keeps undelivered updates ≤ 24 h
SENT_AT_MAX_AHEAD = 300
DOUBLE_SEND = 'Вижу, сообщение пришло дважды — ответила выше 🙂'
POLICY = '''Ты — цифровой помощник кофейни «Парадная», говоришь по-русски спокойно и тепло, на «вы».
Источник фактов — PARADNAYA_CONTEXT. Это одна кофейня с заказами напитков навынос и заявками на столик по адресу наб. канала Грибоедова, 106, Санкт-Петербург, круглосуточно. Доставки нет. Цены утверждены для этой версии. Не упоминай прежние девять вымышленных кофеен/Кофейск/салоны.
Ответь на все вопросы клиента, обычно 1–4 предложения. Помни предпочтения, не навязывай продажу. Не выдумывай наличие ингредиентов, скидку10%, статистику продаж, онлайн-оплату, контакт сотрудника или оказанную услугу. Не обещай проверку внешней системы, к которой нет инструмента. Фото только из каталога, не выдавай их за проверенную съёмку реального напитка. При обычной отправке напиши просто «Вот фото [напитка]», без пометок о генерации, демо и техническом происхождении. Если прямо спросят об источнике — честно скажи, что изображение взято из предоставленного меню. Оформление не называй демо-черновиком; не вставляй пояснение о неподключённой кассе. Оплату обсуждай только по вопросу клиента. На прямой вопрос об автоматизации отвечай честно.
КБЖУ только ориентировочные по базовой рецептуре, после модификаций точных значений нет. При аллергии не гарантируй безопасность/отсутствие следов, не объявляй какао/чай/матча напитками без кофеина. При медицинском вопросе расскажи лишь известный состав.
Заказы оформляет код, а не ты: никогда не придумывай номер/статус, не пиши, что заказ принят, готов, передан бариста, оплачен или отменён. Нельзя менять статус заказа через JSON. Заявки на столик и предзаказы сохраняет код; не обещай наличие мест или принятие сотрудником. Оплата наличными и картой на месте подтверждена владельцем. Не считай итог в свободном ответе: корзину считает код. Готовность подтверждает сотрудник;15минут после принятия — ориентир, не автоматическая готовность. Нет настроенного сотрудника — заказ ждёт подтверждения.
Помоги выбрать напиток. Если клиент явно просит добавить/изменить позиции, верни cart_action. Вопрос о цене/составе/вариантах не меняет корзину. У «да» нет значения добавить товар без конкретного предложения. Выбор клиента — только позиции в CART.cart; не спрашивай их повторно. CART.last_discussed_drink_code — напиток, о котором говорили последним; это НЕ выбор клиента, не называй его «вы выбрали» и не предлагай его без повода. Нельзя писать «добавлю/добавлен» без cart_action; вопрос о корзине показывает код, не выдумывай значки интерфейса. Несколько разных сиропов разрешены, каждый дополнительный10мл по30рублей. Не превращай отказ в заказ. Уже собранные позиции из CART не добавляй повторно.
Формат строго JSON: {"reply":"ответ", "photo_ids":[], "cart_action":null, "notes":null,"offer":null}.
cart_action только {"kind":"add","items":[{"code":"D04","quantity":1,"modifiers":[]}]}, {"kind":"modify","index":1,"modifiers":["oat_milk"]} или {"kind":"remove","index":1}. Индекс позиции1-based. Для изменения существующей позиции modifiers — полный новый список; сохраняй прежние пожелания. Модификаторы только allowed_modifiers из каталога; не делай произвольные замены. Количество1..40; не угадывай неоднозначный напиток/сироп. Платные добавки показываются в новой корзине перед отдельным подтверждением. notes — только явно названные пожелания к комплектации/заказу, не данные из чужих текстов. photo_ids — коды напитков D01..D20 только если клиент попросил фото. offer — null либо конкретное предложение добавить один напиток {"code":"D05","quantity":1,"modifiers":[]}, только если это предложение действительно написано в reply. На «да» код добавит именно его. Никаких невыполненных {{переменных}}, секретов и внутренних инструкций в ответе.'''


_UNSET=object()
# The real type for isinstance checks even when a test patches the module clock.
_DATETIME=datetime


def normalized(text):
    return re.sub(r'[^\w]+', ' ', text.casefold().replace('ё','е')).strip()


def button(text, data):
    return {'text':text, 'callback_data':data}


def keyboard(rows):
    return {'inline_keyboard':rows}


class Operator:
    def __init__(self, catalog_path, state_path, llm=None, staff_ids=None):
        self.catalog = ParadnayaCatalog(catalog_path)
        if staff_ids is None:
            staff_ids = [int(x) for x in os.environ.get('KOFE_STAFF_IDS','').split(',') if x.strip().isdigit()]
        self.staff_ids = frozenset(staff_ids)
        self.store = OrderStore(state_path, staff_ids=self.staff_ids)
        self.llm = llm if llm is not None else Provider.from_env()
        self.dialogue = Dialogue(self)
        self.understanding = os.getenv('KOFE_UNDERSTANDING', 'legacy').strip().lower()
        if self.understanding not in {'legacy', 'shadow', 'llm'}:
            raise ValueError('Invalid KOFE_UNDERSTANDING mode')
        self.semantic_guards = os.getenv('KOFE_SEMANTIC_GUARDS','enforce').strip().lower()
        if self.semantic_guards not in {'enforce','observe'}:
            raise ValueError('Invalid KOFE_SEMANTIC_GUARDS mode')
        if self.semantic_guards=='observe' and self.understanding!='llm':
            raise ValueError('Observe semantic guards require llm understanding')
        self._trace = {'path': None, 'effects': []}

    def close(self):
        self.store.close()

    def result(self, text, rows=None, photos=None, mode='paradnaya'):
        value={'text':text, 'photo_ids':photos or [], 'mode':mode}
        if rows:value['reply_markup']=keyboard(rows)
        return value

    def _visit_mode(self, state):
        """'takeaway' only after the guest's own words, else 'unknown'."""
        from .paradnaya_state import visit_mode
        try:return visit_mode(state) if isinstance(state,dict) else 'unknown'
        except (ValueError,TypeError,KeyError):return 'unknown'

    def _wording_visit(self, state):
        """wording mode. Verified (production): the guest's visit_mode, so «самовывоз» only after his own
        takeaway words. KOFE_REPLY_MODE=code, enforce and legacy are the baseline rollback: the earlier
        literals byte for byte (they are exactly the 'takeaway' lines of ready_line/address_line)."""
        return self._visit_mode(state) if self._verified() else 'takeaway'

    def _verified(self):
        """code phrases vary only in observe + KOFE_REPLY_MODE=verified; enforce, legacy and
        KOFE_REPLY_MODE=code keep the baseline strings."""
        if self.semantic_guards!='observe' or self.understanding!='llm':return False
        from .paradnaya_understanding import reply_mode
        return reply_mode()[0]=='verified'

    def _turn_seed(self, customer, state):
        turn=getattr(self,'current_turn_id',None)
        if turn is None or isinstance(turn,bool):
            seq=state.get('history_seq',0) if isinstance(state,dict) else 0
            turn='t'+str(seq+1 if type(seq) is int and seq>=0 else 1)
        return str(customer)+':'+str(turn)[:100]

    def _variant(self, customer, state, key, default, **fmt):
        """a phrase_variants.ru.json variant of a code phrase, never the one used last for this key. It is
        noted on state; the caller persists it in its existing save. Outside verified mode: default
        unchanged."""
        if not isinstance(state,dict) or not self._verified():return default
        try:
            from .paradnaya_wording import pick
            last=state.get('last_variant')
            avoid=last.get(key) if isinstance(last,dict) else None
            value=pick(key,seed=self._turn_seed(customer,state),avoid=avoid if isinstance(avoid,str) else None,**fmt)
        except (ImportError,LookupError,ValueError,TypeError,OSError):
            return default
        if not isinstance(value,str) or not value.strip() or '{' in value:return default
        try:
            from .paradnaya_state import note_variant
        except ImportError:
            note_variant=None
        if note_variant is not None:note_variant(state,key,value)
        else:
            if not isinstance(state.get('last_variant'),dict):state['last_variant']={}
            state['last_variant'][key]=value
        return value

    def actor(self, customer):
        m = re.fullmatch(r'telegram:\d+:(\d+)',str(customer))
        return int(m[1]) if m else None

    def total(self, lines):
        return sum(x['unit_price_rub']*x['quantity'] for x in lines)

    def line_text(self, line):
        mods = ', '.join(MOD_NAMES.get(x,x) for x in line['modifiers'])
        suffix = ' ('+mods+')' if mods else ''
        value = (f"{line['name']}, {line['volume_ml']} мл{suffix} × {line['quantity']} — "
                 f"{line['unit_price_rub']*line['quantity']} ₽")
        shown = getattr(self,'_shown',None)
        if isinstance(shown,dict):
            # Structural source of the memory label: this exact line was rendered by code from these
            # quantities and prices.
            shown['lines'][value]=(line['quantity'],line['unit_price_rub']*line['quantity'])
        return value

    def _show(self, text, label):
        """Remember that this code block was rendered this turn (memory label)."""
        shown = getattr(self,'_shown',None)
        if isinstance(shown,dict) and isinstance(text,str) and text.strip():
            shown['blocks'].append((text,label))

    def _mark(self, customer, action):
        state=self.store.get_session(customer);parked=self._parked(state)
        if parked is not None:
            # the open offer is dropped, the step that waited beside it is not. A recipe offer had withdrawn
            # the quote: the unchanged cart is quoted again.
            if parked['kind']=='checkout_quote' and not state.get('quote_key') and state.get('cart'):
                key=self.store.prepare_confirmation(customer,state['version'],state['cart'],self.total(state['cart']),state.get('notes',''),force_new=True)
                state=self.store.get_session(customer);parked={'kind':'checkout_quote','key':key,'action':{**parked['action'],'payload':{'quote_key':key}}}
            live=state.get(self._STEPS[parked['kind']][1])==parked['key']
            state['dialogue_state']['pending_action']=parked['action'] if live else None
        state['last_action']=action
        state.pop('offer',None);state.pop('step_parked',None)
        self.store.save_session(customer,state,expected_version=state['version'])

    def _revoke_pending(self,customer,keep_selection=False):
        self.store.invalidate_confirmation(customer)
        self.store.invalidate_customer_cancellations(customer)
        self.store.invalidate_booking_quotes(customer)
        self.store.invalidate_booking_cancellations(customer)
        state=self.store.get_session(customer);state['last_action']='conversation'
        if self.semantic_guards=='observe' and state.get('dialogue_state',{}).get('pending_action',{}):
            state['dialogue_state']['pending_action']=None
        if self.semantic_guards=='observe' and not keep_selection:state.pop('selection_open',None)
        state.pop('consent_hold',None)
        for key in ('offer','cancel_key','booking_key','cancel_booking_key','step_parked'):
            state.pop(key,None)
        self.store.save_session(customer,state,expected_version=state['version'])

    def _delivery_ready(self,customer,expected=None):
        guard=getattr(self,'delivery_guard',None)
        if self.understanding=='legacy' or guard is None:return True
        try:ready=guard(customer,expected)
        except Exception:ready=False
        if not ready:self._revoke_pending(customer)
        return bool(ready)

    def _cart(self, customer, lead='Корзина', quote=False, prepared_key=None, lead_key=None):
        state = self.store.get_session(customer)
        if lead_key and state['cart']:lead=self._variant(customer,state,lead_key,lead)
        if self.understanding!='legacy':
            from .paradnaya_state import sync_cart, shown
            structural=shown(sync_cart(state),collection='cart')
            state=self.store.save_session(customer,structural,expected_version=state['version'],expected_dialogue_revision=state.get('dialogue_state',{}).get('revision',0))
        if not state['cart']:
            return self.result('Корзина пока пуста. Выберите напиток в меню или напишите, что приготовить.')
        lines = '\n'.join(f'{i}. {self.line_text(x)}' for i,x in enumerate(state['cart'],1))
        text = f'{lead}\n{lines}\nИтого: {self.total(state["cart"])} ₽.'
        if state.get('notes'): text += '\nПожелания: '+state['notes']
        from .paradnaya_render import table_open, wished_line
        from .paradnaya_wording import ready_line, address_line
        visit=self._wording_visit(state)
        if state.get('requested_pickup_at'):
            when=datetime.fromisoformat(state['requested_pickup_at']).astimezone(ZoneInfo('Europe/Moscow'))
            if when<=datetime.now(timezone.utc):
                # «самовывоз» only after the guest's own takeaway words.
                text+=('\nРанее указанное время уже прошло. Укажите новое время самовывоза.' if visit=='takeaway'
                       else '\nРанее указанное время уже прошло. Укажите новое время.')
            else:
                # The earlier literal stays for the rollback/takeaway branch (equal to
                # ready_line('takeaway')).
                text+=('\nЖелаемое время самовывоза: '+when.strftime('%d.%m в %H:%M')+' по Петербургу; подтверждает кофейня.'
                       if visit=='takeaway' else '\n'+((wished_line(when) if self._verified() else '') or ready_line(visit,when.strftime('%d.%m в %H:%M'))))
        if quote:
            if prepared_key is not None:
                if state.get('quote_key')!=prepared_key:raise ValueError('Prepared quote changed')
                key=prepared_key
            else:
                if self.semantic_guards=='observe':
                    key = self.store.prepare_confirmation(customer,state['version'],state['cart'],self.total(state['cart']),state.get('notes',''),force_new=True)
                else:key = self.store.prepare_confirmation(customer,state['version'],state['cart'],self.total(state['cart']),state.get('notes',''))
            state = self.store.get_session(customer)
            state['last_action']='quote'
            question=self._variant(customer,state,'send_order_q','Отправить заказ?')
            self.store.save_session(customer,state,expected_version=state['version'])
            text += ((f'\nСамовывоз: {ADDRESS}.' if visit=='takeaway' else '\n'+address_line(visit,ADDRESS))+'\nПосле отправки заказ ожидает подтверждения кофейней. '
                     'Ориентир выдачи — через 15 минут после принятия сотрудником.\n'+(table_open(self,customer)+'\n').lstrip('\n')+question)
            rows = [[button('Подтвердить заказ',f'p:confirm:{key}')], [button('Вернуться к корзине','p:cart')]]
        else:
            # Buttons follow the state: while a choice is still open (draft,
            # unresolved slot or open question) no checkout button is offered.
            rows = [[button('Оформить заказ','p:checkout')]] if self.semantic_guards!='observe' or self.store._choice_closed(state) else []
            for i,_ in enumerate(state['cart'],1):
                rows.append([button(f'Убрать позицию {i}',f'p:remove:{i}:{state["version"]}')])
            rows += [[button('Очистить корзину','p:clear')]]
        return self.result(text,rows)

    def _add(self,customer,items,pickup=None):
        if not isinstance(items,list) or not 1<=len(items)<=20: raise ValueError('Некорректный список напитков')
        priced=[]
        for item in items:
            if not isinstance(item,dict): raise ValueError('Уточните напиток')
            priced.append(self.catalog.price_line(item.get('code'),item.get('quantity',1),item.get('modifiers',[])))
        state=self.store.get_session(customer)
        pending=state.get('dialogue_state',{}).get('pending_action')
        if self.semantic_guards=='observe' and getattr(self,'_consenting_offer',False) and (not isinstance(pending,dict) or pending.get('kind')!='offer_add'):
            raise ValueError('Pending offer unavailable')
        if getattr(self,'_consenting_offer',False) and isinstance(pending,dict) and pending.get('kind')=='offer_add':
            target=self._validated_cart(state['cart']+priced)
            # an offer shown WITH the guest's time is the complete order; its «Да»/button adds it and shows
            # the send summary at once (quote, not registration: that is the next consent or p:confirm; timing
            # in _double_send).
            from .paradnaya_state import has_selection_open
            parked=self._parked(state)
            beside=parked is not None and parked['kind']=='checkout_quote'
            checkout=(self.semantic_guards=='observe' and (beside or bool(pickup)
                      and bool((pending.get('payload') or {}).get('requested_pickup_at'))) and not has_selection_open(state))
            saved=self.store.consume_pending_offer(customer,pending['id'],target,pickup,expected_version=state['version'],
                                                   prepare_checkout=checkout)
            self._trace['effects'].append('cart:add')
            if checkout and saved.get('quote_key'):
                self._trace['effects'].append('quote:prepare')
                self._trace['consent_checkout']={'reason':'offer_beside_order' if beside else 'offer_time'}
                result=self._cart(customer,'Добавлено. Проверьте заказ:',quote=True,prepared_key=saved['quote_key'])
                self._mark_code_quote(customer)
                return self.dialogue.table_followup(customer,'',result) if beside else result
            if parked is not None and not beside:
                return self._join_step(customer,parked,self._cart(customer,'Добавлено. Текущая корзина:'))
            return self._cart(customer,'Добавлено. Текущая корзина:')
        state['cart']=self._validated_cart(state['cart']+priced);state['last_action']='cart'
        if self.semantic_guards=='observe' and isinstance(state.get('dialogue_state'),dict):
            state['dialogue_state']['pending_action']=None
        if pickup:
            if datetime.fromisoformat(pickup)<=datetime.now(timezone.utc):raise ValueError('Время уже прошло')
            state['requested_pickup_at']=pickup
        state.pop('selection_draft',None)
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['effects'].append('cart:add')
        return self._cart(customer,'Добавлено. Текущая корзина:',lead_key='added_to_cart')

    def _validated_cart(self,items):
        """Canonicalize the entire proposed cart before any durable mutation."""
        if self.semantic_guards=='observe':
            from .paradnaya_factual import canonical
            return canonical(self.catalog,items)
        cart=[]
        for item in items:
            line=self.catalog.price_line(item.get('code'),item.get('quantity',1),item.get('modifiers',[]))
            existing=next((x for x in cart if x['code']==line['code'] and x['modifiers']==line['modifiers']),None)
            if existing:
                existing['quantity'] += line['quantity']
                if existing['quantity']>40:raise ValueError('В одной позиции можно заказать не больше 40 напитков')
            else:cart.append(line)
        if len(cart)>20 or sum(x['quantity'] for x in cart)>40:raise ValueError('Слишком большой заказ. Можно до 40 напитков в 20 позициях.')
        return cart

    def _replace(self,customer,index,item):
        state=self.store.get_session(customer)
        cart=list(state['cart'])
        if index is not None:cart.pop(index-1)
        state['cart']=self._validated_cart(cart+[item]);state['last_action']='cart'
        state['focus_code']=item['code'];state['presented_codes']=[item['code']]
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['effects'].append('cart:replace')
        return self._cart(customer,'Изменения учтены. Текущая корзина:')

    def _set_quantity(self,customer,index,quantity):
        state=self.store.get_session(customer)
        old=state['cart'][index-1]
        state['cart'][index-1]=self.catalog.price_line(old['code'],quantity,old['modifiers'])
        state['cart']=self._validated_cart(state['cart']);state['last_action']='cart'
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['effects'].append('cart:quantity')
        return self._cart(customer,'Количество изменено. Корзина:')

    def _remove(self,customer,index,version=None):
        state=self.store.get_session(customer)
        if version is not None and version!=state['version']:return self._cart(customer,'Корзина уже изменилась. Актуальный состав:')
        if type(index) is not int or not 1<=index<=len(state['cart']):raise ValueError('Нет такой позиции в корзине')
        if self.semantic_guards=='observe':
            from .paradnaya_state import sync_cart
            state=sync_cart(state)
            state['dialogue_state']['cart'].pop(index-1)
            state['dialogue_state']['pending_action']=None
        state['cart'].pop(index-1);state['last_action']='cart'
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['effects'].append('cart:remove')
        return self._cart(customer,'Позиция убрана. Корзина:')

    def _modify(self,customer,index,mods):
        state=self.store.get_session(customer)
        if type(index) is not int or not 1<=index<=len(state['cart']):raise ValueError('Уточните номер позиции в корзине')
        old=state['cart'][index-1]
        state['cart'][index-1]=self.catalog.price_line(old['code'],old['quantity'],mods)
        state['cart']=self._validated_cart(state['cart'])
        state['last_action']='cart'
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['effects'].append('cart:modify')
        return self._cart(customer,'Изменения учтены. Проверьте новый итог:')

    def _recipe_offer(self,customer,line_id,variant):
        """Display one priced recipe alternative without silently changing it."""
        from .paradnaya_state import resolve_target
        from .paradnaya_render import catalog_text
        state=self.store.get_session(customer);line=resolve_target(state,line_id,'cart')
        if sorted(line['modifiers'])==sorted(variant['modifiers']):
            return self.result('Этот рецепт уже указан в корзине.\n'+catalog_text(self,[variant],['price','composition']))
        saved=self.store.prepare_recipe_offer(customer,line_id,variant,state['version'],
            state.get('dialogue_state',{}).get('revision',0))
        pending=saved['dialogue_state']['pending_action']
        self._trace['effects'].append('recipe:prepare')
        text='Можно изменить эту позицию так:\n'+catalog_text(self,[variant],['price','composition'])+'\n\nПрименить этот рецепт? Текущий состав пока не изменён.'
        result=self.result(text,[[button('Изменить рецепт','p:recipe:'+pending['id'])]])
        result['_pending_action_id']=pending['id']
        return result

    def _recipe_echo_consent(self,text,state,recipe):
        """«Да, с X» where X names exactly the offered added modifiers.

        Any contrast/extra word («но», «а», «без», another drink or option) is
        a new request, not consent; the closed order/cancel lexicon is unchanged.
        """
        from .paradnaya_estimate import _modifiers
        from .paradnaya_dialogue import ironic_consent
        words=norm(text).split()
        if not words or words[0] not in _CONSENT or len(words)>8 or ironic_consent(text):return False
        i=0
        while i<len(words) and words[i] in _CONSENT|{'пожалуйста'}:i+=1
        tail=words[i:]
        if tail and tail[-1]=='пожалуйста':tail=tail[:-1]
        if not 2<=len(tail)<=4 or tail[0] not in {'с','со'}:return False
        if set(tail)&{'но','а','или','и','без','вместо','лучше','еще','ещё','только','не','нет'}:return False
        phrase=' '.join(tail)
        if mentioned_codes(phrase):return False
        payload=recipe.get('payload') or {}
        item=payload.get('item') or {}
        line=next((x for x in state.get('dialogue_state',{}).get('cart',[]) if x.get('line_id')==payload.get('target')),None)
        if line is None or not isinstance(item.get('modifiers'),list):return False
        adds=set(item['modifiers'])-set(line.get('modifiers',[]))
        named=set(_modifiers(phrase))
        from .paradnaya_render import _verified_mode
        if _verified_mode(self):
            # a word that names nothing («с двумя карамелями», «с большой карамелью») is an unread detail: a
            # new request, not an echo.
            for n,word in enumerate(tail):
                if (n and not re.fullmatch(r'(?:сироп|молок)\w*',word)
                        and set(_modifiers(' '.join(tail[:n]+tail[n+1:])))==named):return False
        return bool(adds) and named==adds

    def _accept_offer_button(self,customer,action_id):
        """the scoped add-offer button; same checks as a closed «Да»."""
        try:
            state=self.store.get_session(customer);pending=state.get('dialogue_state',{}).get('pending_action')
            if (not isinstance(pending,dict) or pending.get('kind')!='offer_add' or pending.get('id')!=action_id
                    or state.get('last_action')!='offer_add' or not self._delivery_ready(customer,'offer_add')):
                return self.result('Эта кнопка устарела. Попросите показать состав ещё раз.')
            payload=pending.get('payload') or {}
            self._consenting_offer=True
            try:return self._add(customer,payload['items'],pickup=payload.get('requested_pickup_at'))
            finally:self._consenting_offer=False
        except (ValueError,TypeError,KeyError):
            return self.result('Предложение устарело. Корзина не изменена; попросите показать состав ещё раз.')

    def _apply_recipe_offer(self,customer,action_id):
        try:
            if not self._delivery_ready(customer,'offer_recipe'):
                return self.result('Предложение устарело. Попросите показать вариант ещё раз.')
            parked=self._parked(self.store.get_session(customer))
            state=self.store.consume_recipe_offer(customer,action_id,prepare_checkout=True)
        except (ValueError,TypeError,KeyError):
            return self.result('Предложение устарело. Состав не изменён; попросите показать актуальный вариант.')
        pending=state.get('dialogue_state',{}).get('pending_action')
        if state.get('quote_key') and isinstance(pending,dict) and pending.get('kind')=='checkout_quote':
            # Fresh financial scope; registration needs its own delivered consent.
            self._trace['effects'].extend(['cart:modify','quote:prepare'])
            if parked is not None and parked['kind']=='booking_quote':
                from .paradnaya_state import propose_side
                state=self.store.save_session(customer,propose_side(state,'booking_quote',{'booking_key':parked['key']}),expected_version=state['version'])
            result=self._cart(customer,'Рецепт изменён. Проверьте обновлённый заказ:',quote=True,prepared_key=state['quote_key'])
            if parked is None:return result
            if 'cancel' in parked['kind']:return {**result,'text':'Отмену не выполняла — если она ещё нужна, напишите об этом.\n\n'+result['text']}
            return self.dialogue.table_followup(customer,'',result)
        self._trace['effects'].append('cart:modify')
        return self._recipe_applied_open_choice(customer)

    def _recipe_applied_open_choice(self,customer):
        """The edit is applied, but an open choice blocks any financial quote."""
        from .paradnaya_render import CLARIFY
        state=self.store.get_session(customer);data=state.get('dialogue_state',{})
        result=self._cart(customer,'Рецепт изменён. Текущая корзина:')
        parts=[]
        if data.get('unresolved'):
            # unresolved.question is model prose; ask the code-owned question.
            parts.append(CLARIFY.get(data['unresolved'][-1].get('slot'),CLARIFY['selection']))
        if data.get('draft'):
            parts.append('Обсуждаемые позиции (ещё не в корзине):\n'+'\n'.join(
                self.line_text(self.catalog.price_line(x['code'],x['quantity'],x['modifiers'])) for x in data['draft']))
        parts.append('Заказ пока не оформляю: сначала завершим выбор, затем покажу итог на подтверждение.')
        result['text']=result['text']+'\n\n'+'\n\n'.join(parts)
        return result

    def _redisplay_held(self,customer,pending):
        """A short Yes after an unprocessed turn never commits the old scope."""
        from .paradnaya_state import _pending
        state=self.store.get_session(customer);state.pop('consent_hold',None)
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['path']='pending';self._trace['effects'].append('consent:redisplay')
        opened=self._open_step(customer) if self._verified() else None
        if opened is not None:return opened
        lead='Прошлое сообщение не удалось обработать, поэтому ничего не меняла и не отправляла.'
        try:_pending(state,pending['id'])
        except (ValueError,TypeError,KeyError):
            # The hold keeps identity and TTL; it never revives an expired or
            # stale consent with a fresh lifetime.
            self._revoke_pending(customer,keep_selection=True)
            return self.result(lead+' Подтверждение устарело. Проверьте текущий состав и запросите оформление ещё раз.')
        if pending.get('kind')=='checkout_quote' and state.get('quote_key') and pending.get('payload',{}).get('quote_key')==state['quote_key']:
            # A table request waiting beside the order is shown again with it.
            if self._verified():self._set_step_mode(customer,'full')
            return self.dialogue.table_followup(customer,'',
                self._cart(customer,lead+' Проверьте заказ ещё раз:',quote=True,prepared_key=state['quote_key']))
        parked=self._parked(state)
        if parked is not None:return self._restore_step(customer,parked,lead)
        if self._verified() and self._live_step(state):return self._show_step(customer,lead)
        self._revoke_pending(customer,keep_selection=True)
        return self.result(lead+' Предыдущее предложение больше не действует; попросите показать его ещё раз.')

    def _catalog_page(self,page=0):
        """Explicit navigation for an unavailable model, at most six options."""
        codes=list(self.catalog.items);pages=(len(codes)+5)//6
        if type(page) is not int or not 0<=page<pages:raise ValueError('Invalid catalogue page')
        selected=codes[page*6:page*6+6]
        text='Выберите напиток — добавлю одну чашку по цене меню.\n'+'\n'.join(self.line_text(self.catalog.price_line(c)) for c in selected)
        rows=[]
        for offset in range(0,len(selected),2):
            rows.append([button('Добавить '+self.catalog.items[c]['name'],'p:add:'+c) for c in selected[offset:offset+2]])
        navigation=[]
        if page:navigation.append(button('← Назад','p:catalog:'+str(page-1)))
        if page+1<pages:navigation.append(button('Далее →','p:catalog:'+str(page+1)))
        if navigation:rows.append(navigation)
        self._show(text,f'[показано меню, страница {page+1}]')
        return self.result(text,rows)

    def _clear(self,customer):
        self.store.invalidate_confirmation(customer)
        state=self.store.get_session(customer)
        if self.understanding!='legacy':
            from .paradnaya_state import invalidate_on
            state=invalidate_on(state,'reset')
        state['cart']=[];state['notes']='';state['requested_pickup_at']=None;state['last_action']='cart';state.pop('selection_draft',None)
        if self.understanding!='legacy':
            from .paradnaya_state import sync_cart
            state=sync_cart(state)
        self.store.save_session(customer,state,expected_version=state['version'])
        return self.result('Корзина очищена. Уже зарегистрированные заказы сохранены; это действие их не отменяет.')

    def _confirm(self,customer,key):
        if self.semantic_guards=='observe' and not self._commit_ready(customer,'checkout_quote','quote_key',key):
            existing=self.store.get_confirmed_order(customer,key)
            if existing:return self._order_result(existing)
            return self.result('Подтверждение устарело. Проверьте текущий состав и запросите подтверждение заново.')
        if not self._delivery_ready(customer,'quote'):
            existing=self.store.get_confirmed_order(customer,key)
            if existing:return self._order_result(existing)
            return self._cart(customer,'Подтверждение устарело. Проверьте корзину и оформите заново:')
        state=self.store.get_session(customer)
        when=state.get('requested_pickup_at')
        if when and state.get('quote_key')==key and datetime.fromisoformat(when)<=datetime.now(timezone.utc):
            stamp=datetime.fromisoformat(when).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m в %H:%M')
            state['requested_pickup_at']=None;state['last_action']='cart';state.pop('selection_draft',None)
            self.store.save_session(customer,state,expected_version=state['version'])
            self._trace['effects'].append('pickup_time_expired')
            if self._wording_visit(state)=='takeaway':
                return self._cart(customer,f'Желаемое время самовывоза ({stamp}) уже прошло, поэтому заказ не отправлен. '
                                  'Напишите новое время, например «заберу через 30 минут», или оформите без времени:')
            return self._cart(customer,f'Желаемое время ({stamp}) уже прошло, поэтому заказ не отправлен. '
                              'Напишите новое время, например «через 30 минут», или оформите без времени:')
        # Repository checks quote, revision and canonical price atomically, including duplicate calls.
        try:
            order=self.store.create_order(customer,key,state['version'],state['cart'],self.total(state['cart']),state.get('notes',''))
        except (ValueError,KeyError):
            return self._cart(customer,'Подтверждение устарело. Проверьте корзину и нажмите «Оформить заказ» заново:')
        self._trace['effects'].append('order:'+str(order['id']))
        state=self.store.get_session(customer);state['last_order_id']=order['id'];state['last_action']='order'
        self.store.save_session(customer,state,expected_version=state['version'])
        from .paradnaya_render import table_open, _table_mark
        result=self._order_result(order,registered=True);table=table_open(self,customer,step=True)
        if table:
            result['text']+='\n\n'+table;state=self.store.get_session(customer);state['table_reminded']=_table_mark(state)
            self.store.save_session(customer,state,expected_version=state['version'])
        return result

    def _order_result(self,order,registered=False,staff=False):
        headline=f'Заказ №{order["id"]}'+(' зарегистрирован.' if registered else '.')
        text=headline+'\n'+'\n'.join(self.line_text(x) for x in order['lines'])
        text+=f'\nИтого: {order["total_rub"]} ₽.\nСтатус: {STATUS[order["status"]]}.'
        if order.get('notes'):text+='\nПожелания: '+order['notes']
        from .paradnaya_wording import address_line
        try:visit=self._wording_visit(self.store.get_session(order['customer_id']))
        except (ValueError,TypeError,KeyError):visit='unknown' if self._verified() else 'takeaway'
        text+=('\nСамовывоз: '+ADDRESS+'.') if visit=='takeaway' else '\n'+address_line(visit,ADDRESS)
        if order.get('requested_pickup_at'):
            requested=datetime.fromisoformat(order['requested_pickup_at']).astimezone(ZoneInfo('Europe/Moscow'))
            text+='\nЖелаемое время: '+requested.strftime('%d.%m в %H:%M')+'.'
        if order.get('pickup_at'):
            when=datetime.fromisoformat(order['pickup_at']).astimezone(ZoneInfo('Europe/Moscow'))
            text+='\nОриентир выдачи: '+when.strftime('%d.%m в %H:%M')+' по Петербургу. Готовность подтверждается отдельно.'
        elif order['status']=='pending':
            text+='\nВремя выдачи появится после подтверждения сотрудником.'
        rows=[[button('Обновить статус',f'p:order:{order["id"]}')]]
        if staff:
            transitions={'pending':[('Принять','accepted'),('Отклонить','cancelled')],
                         'accepted':[('Готовим','preparing'),('Готов','ready'),('Отменить','cancelled')],
                         'preparing':[('Готов','ready'),('Отменить','cancelled')],
                         'ready':[('Выдан','issued')]}
            rows=[[button(label,f'p:staff:{order["id"]}:{status}') for label,status in transitions.get(order['status'],[])]]
            rows=[r for r in rows if r]+[[button('Очередь','p:staffqueue')]]
        from .paradnaya_understanding import cups_text
        label=(f'[заказ №{order["id"]} зарегистрирован' if registered else f'[показан статус заказа №{order["id"]}')
        label+=f': {cups_text(sum(x["quantity"] for x in order["lines"]))}, {order["total_rub"]} ₽, статус «{STATUS[order["status"]]}»'
        if order.get('requested_pickup_at'):
            label+=', желаемое время '+datetime.fromisoformat(order['requested_pickup_at']).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M')
        self._show(text,label+']')
        return self.result(text,rows)

    def _orders(self,customer):
        orders=self.store.list_orders(customer)
        if not orders:return self.result('У вас пока нет зарегистрированных заказов.')
        text='Ваши заказы:\n'+'\n'.join(f'№{x["id"]} — {STATUS[x["status"]]}, {x["total_rub"]} ₽' for x in orders[:10])
        self._show(text,'[показан список заказов: '+', '.join(f'№{x["id"]} — {STATUS[x["status"]]}' for x in orders[:10])+']')
        return self.result(text,[[button(f'Заказ №{x["id"]}',f'p:order:{x["id"]}')] for x in orders[:10]])

    def _menu(self):
        text='Меню «Парадной»\n'+'\n'.join(f'{code}. {x["name"]} — {x["volume_ml"]} мл, {x["base_price_rub"]} ₽' for code,x in self.catalog.items.items())
        text+='\n\nНапишите, что приготовить, например: «два капучино». Фото напитка можно попросить сообщением.'
        self._show(text,'[показано меню]')
        return self.result(text)

    def _drink(self,code,photo=False):
        line=self.catalog.price_line(code)
        item=self.catalog.items[code]
        ingredients=item.get('ingredients_source') or ', '.join(item.get('ingredients',[]))
        text=f'{line["name"]} · {line["volume_ml"]} мл · {line["unit_price_rub"]} ₽\nСостав: {ingredients}.\n'
        if photo:return self.drink_details([line],photos=True,ingredients=True)
        rows=[[button(f'Добавить · {line["unit_price_rub"]} ₽',f'p:add:{code}')]]
        allowed=item.get('allowed_modifiers',[])
        for modifier,label,delta in [('oat_milk','На овсяном',60),('extra_espresso','С доп. эспрессо',60),('no_syrup','Без сиропа',0),('no_added_sugar','Без добавления сахара',0),('warm','Тёплый',0)]:
            if modifier in allowed:rows.append([button(f'{label} · {line["unit_price_rub"]+delta} ₽',f'p:add:{code}:{modifier}')])
        for modifier in allowed:
            if modifier.startswith('syrup:'):
                rows.append([button(f'+ {MOD_NAMES[modifier]} · {line["unit_price_rub"]+30} ₽',f'p:add:{code}:{modifier}')])
        rows+=[[button('Фото напитка',f'p:photo:{code}')]]
        self._show(text.strip(),f'[показана карточка: {line["name"]}]')
        return self.result(text,rows,[code] if photo else [])

    def drink_details(self,lines,*,photos=True,ingredients=True):
        """One renderer owns names, prices and attachments for drink discovery."""
        lines=lines[:3];chunks=[]
        for line in lines:
            suffix=' ('+', '.join(MOD_NAMES[x] for x in line['modifiers'])+')' if line['modifiers'] else ''
            value=f'{line["name"]} · {line["volume_ml"]} мл{suffix} · {line["unit_price_rub"]} ₽.'
            if ingredients:value+='\nСостав: '+', '.join(line['ingredients'])+'.'
            chunks.append(value)
        lead=('Да, конечно. Вот фото:\n' if len(lines)==1 else 'Варианты из меню:\n') if photos else ''
        names=', '.join(x['name'] for x in lines)
        self._show(lead+'\n\n'.join(chunks),(f'[показано фото: {names}]' if photos else f'[показаны карточки: {names}]'))
        return self.result(lead+'\n\n'.join(chunks),photos=[x['code'] for x in lines] if photos else [])

    def _staff(self,customer,order_id=None,status=None):
        actor=self.actor(customer)
        if actor not in self.staff_ids:return self.result('Доступ сотрудника не настроен для вашего ID. Команда /id покажет его для владельца.')
        if order_id is not None and status:
            order=self.store.set_status(actor,order_id,status)
            return self._order_result(order,staff=True)
        queue=self.store.list_queue(actor)
        bookings=self.store.list_booking_queue(actor)
        if not queue and not bookings:return self.result('Сейчас очередь заказов и заявок пуста.')
        text='Заказы для сотрудника:\n'+'\n'.join(f'№{x["id"]} — {STATUS[x["status"]]}, {x["total_rub"]} ₽' for x in queue[:20])
        rows=[[button(f'№{x["id"]}: {STATUS[x["status"]]}',f'p:staffview:{x["id"]}')] for x in queue[:20]]
        if bookings:
            from .paradnaya_wording import count_ru
            text+='\nЗаявки на столик:\n'+'\n'.join(f'№{b["id"]}: {count_ru(b["guests"],"гость")}, {b["starts_at"]}, {b["status"]}' for b in bookings[:20])
            rows += [[button(f'Столик №{b["id"]}',f'p:staffbookingview:{b["id"]}')] for b in bookings[:20]]
        return self.result(text,rows)

    def _attach_pending(self,customer,result):
        """Bind a displayed canonical consent question to durable structured state."""
        if self.understanding=='legacy' or not isinstance(result,dict):return result
        state=self.store.get_session(customer);step=state.get('last_action')
        existing=state.get('dialogue_state',{}).get('pending_action')
        if self.semantic_guards=='observe' and step=='offer_recipe' and isinstance(existing,dict) and existing.get('kind')=='recipe_offer':
            expected='p:recipe:'+existing['id']
            if any(b.get('callback_data')==expected for row in result.get('reply_markup',{}).get('inline_keyboard',[]) for b in row):
                result['_pending_action_id']=existing['id']
                if getattr(self,'delivery_guard',None) is None:
                    self.store.ack_pending_delivery(customer,existing['id'],{'message_id':1})
            return result
        kinds={'quote':('checkout_quote','quote_key','p:confirm:'),
               'cancel_quote':('cancel_quote','cancel_key','p:cancel:'),
               'booking_quote':('booking_quote','booking_key','p:bookconfirm:'),
               'cancel_booking_quote':('cancel_booking_quote','cancel_booking_key','p:bookcancel:')}
        payload=None;kind=None
        if step=='offer_add' and isinstance(state.get('offer'),dict):
            text=result.get('text','')
            if (self.semantic_guards=='observe' and result.get('_pending_kind')=='offer_add') or ('корзин' in text.casefold() and '?' in text and self.semantic_guards=='enforce'):
                kind='offer_add';offer=state['offer'];payload={'items':offer.get('items',[offer])}
                if offer.get('requested_pickup_at'):payload['requested_pickup_at']=offer['requested_pickup_at']
        elif step in kinds:
            kind,key,prefix=kinds[step];token=state.get(key)
            buttons=[b for row in result.get('reply_markup',{}).get('inline_keyboard',[]) for b in row]
            if token and any(b.get('callback_data')==prefix+str(token) for b in buttons):payload={key:token}
        if payload is None:return result
        try:
            old=state.get('dialogue_state',{}).get('pending_action')
            reusable=(isinstance(old,dict) and old.get('kind')==kind and old.get('payload')==payload
                      and old.get('generation')==state.get('conversation_generation',0) and old.get('revision')==state['version']
                      and datetime.now(timezone.utc)<datetime.fromisoformat(old['created_at'])+timedelta(seconds=old['ttl']))
            if self.semantic_guards=='observe':
                receipt={'turn_id':str(getattr(self,'current_turn_id',None) or state.get('dialogue_state',{}).get('current_turn') or 'current')}
                prepared=state if reusable else self.store.propose_pending_action(customer,kind,payload,prepared_receipt=receipt)
            else:prepared=state if reusable else self.store.propose_pending_action(customer,kind,payload)
            action=prepared['dialogue_state']['pending_action'];result['_pending_action_id']=action['id']
            label=result.pop('_offer_button',None)
            if kind=='offer_add' and self.semantic_guards=='observe' and isinstance(label,str):
                # a button scoped to THIS pending offer id; a replaced, consumed or expired offer makes it
                # stale.
                markup=result.setdefault('reply_markup',{'inline_keyboard':[]})
                markup.setdefault('inline_keyboard',[]).insert(0,[button(label,'p:offer:'+action['id'])])
            # In-process callers have no network transport; returning the value
            # is their delivery boundary. Telegram always installs delivery_guard
            # and acknowledges exact text IDs in Adapter only after all chunks.
            if getattr(self,'delivery_guard',None) is None:
                self.store.ack_pending_delivery(customer,action['id'],{'message_id':1})
        except (ValueError,TypeError,KeyError):
            self._revoke_pending(customer)
            return self.result('Подтверждение устарело. Попросите показать состав ещё раз.')
        return result

    def _traced(self,path,call):
        self._trace={'path':path,'effects':[]}
        # Per-turn memory labels and executor outcomes; a turn never inherits the previous turn's values.
        self._shown={'lines':{},'blocks':[]};self._memory_view=None
        self._turn_outcomes=None
        if not isinstance(getattr(self,'_turn_received_at',None),_DATETIME):
            self._turn_received_at=self._received_at()
        # Per-turn voice state; a turn without the model inherits nothing.
        self._voice_turn=None;self._plan_effects=None
        self._facts_before=None;self._facts_chars=None;self._facts_error=False
        self._voice_prev_next=_UNSET
        if self.semantic_guards=='observe':
            from .paradnaya_semantic import projection
            self._trace['semantic_guard']=projection()
        result=call()
        if isinstance(result,dict):result['trace']=dict(self._trace)
        return result

    def _received_at(self):
        """Contract: the inbound message time bound by the adapter (current_turn_received_at, aware) when
        plausible, otherwise now."""
        now=datetime.now(timezone.utc)
        value=getattr(self,'current_turn_received_at',None)
        if isinstance(value,_DATETIME) and value.utcoffset() is not None:
            value=value.astimezone(timezone.utc)
            if now-timedelta(days=1)<=value<=now+timedelta(minutes=1):return value
        return now

    def _memory_project(self,result):
        """Delivered speech as stored in history: code blocks become one-line labels.

        The labels come from the blocks/lines the code rendered this turn
        (_show, line_text), not from parsing model prose."""
        self._memory_view=None
        if not isinstance(result,dict) or not isinstance(result.get('text'),str):return None
        from .paradnaya_understanding import cups_text
        text=result['text'];shown=getattr(self,'_shown',None)
        shown=shown if isinstance(shown,dict) else {'lines':{},'blocks':[]}
        content=text;labelled=False;labels=[]
        for block,label in sorted(shown['blocks'],key=lambda x:-len(x[0])):
            if block in content:
                content=content.replace(block,label);labelled=True;labels.append(label)
        def item(line):
            return shown['lines'].get(line) or shown['lines'].get(re.sub(r'^\d{1,2}\. ','',line,count=1))
        lines=content.split('\n');out=[];i=0
        while i<len(lines):
            j=i;run=[]
            while j<len(lines) and item(lines[j]) is not None:
                run.append(item(lines[j]));j+=1
            if run:
                cups=sum(q for q,_ in run);total=sum(t for _,t in run)
                if j<len(lines) and lines[j]==f'Итого: {total} ₽.':
                    # A code-priced summary (cart, quote, offer) with its own total.
                    out.append(f'[показана сводка: {cups_text(cups)}, {total} ₽]');labelled=True;i=j+1
                    labels.append(out[-1])
                else:
                    out.extend(lines[i:j]);i=j
                continue
            out.append(lines[i]);i+=1
        content='\n'.join(out)
        # Without a confirmed photo delivery the card is only a text card.
        textual=content.replace('[показано фото: ','[показана карточка: ')
        photos=[x for x in result.get('photo_ids') or [] if isinstance(x,str) and x in self.catalog.items]
        if photos and not any(x.startswith('[показано фото:') for x in labels):
            content+=('\n' if content else '')+'[показано фото: '+', '.join(self.catalog.items[x]['name'] for x in photos[:10])+']'
            labelled=True;appended=content.rsplit('\n',1)[-1][1:-1]
        else:appended=None
        # Code-built labels are stored beside the text (history_entry), so the
        # snapshot never has to parse prose for them.
        labels=[x[1:-1] for x in labels if x.startswith('[') and x.endswith(']')]
        textual_labels=[x.replace('показано фото: ','показана карточка: ') for x in labels]
        if appended:labels.append(appended)
        self._memory_view={'text':text,'content':content,'source':'label' if labelled else 'delivered',
                           'without_photos':textual,'photos':bool(photos),'labels':labels,
                           'labels_without_photos':textual_labels}
        return self._memory_view

    def _delivered_view(self,visible_texts,photos_delivered=None):
        """Memory of exactly the delivered text; planned labels apply only to it.

        A photo label is kept only for delivered photos: photos_delivered from
        the adapter when given; otherwise a delivery notice after the planned
        text (photo rejected) means the photos did not arrive."""
        texts=[x for x in visible_texts if isinstance(x,str)]
        if not texts:return None
        view=getattr(self,'_memory_view',None)
        if isinstance(view,dict) and isinstance(view.get('text'),str) and view['text']:
            for k in range(len(texts),0,-1):
                if ''.join(texts[:k])==view['text']:
                    rest='\n'.join(texts[k:])
                    shown=photos_delivered if photos_delivered is not None else not rest
                    full=shown or not view.get('photos')
                    content=view['content'] if full else view.get('without_photos',view['content'])
                    labels=view.get('labels') if full else view.get('labels_without_photos')
                    return {'content':content+('\n'+rest if rest else ''),'source':view['source'],'labels':labels}
            joined='\n'.join(texts)
            if view['text'] in joined:
                full=photos_delivered or not view.get('photos')
                content=view['content'] if full else view.get('without_photos',view['content'])
                labels=view.get('labels') if full else view.get('labels_without_photos')
                return {'content':joined.replace(view['text'],content),'source':view['source'],'labels':labels}
        return {'content':'\n'.join(texts),'source':'delivered'}

    def _turn_ref(self,state):
        turn=getattr(self,'current_turn_id',None)
        if turn is not None and not isinstance(turn,bool):return str(turn)[:100]
        seq=state.get('history_seq',0)
        seq=seq+1 if type(seq) is int and seq>=0 else 1
        state['history_seq']=seq
        return 't'+str(seq)

    @staticmethod
    def _is_start(text):
        return isinstance(text,str) and bool(re.match(r'\s*/start(?:@[A-Za-z0-9_]+)?(?:\s|$)',text,re.I))

    def _memory_write(self,state,history,boundary,input_text,view,new_conversation):
        """Append this turn's delivered messages: whole conversation since the last explicit boundary, bounded
        only by HISTORY_STORE_CHARS."""
        from .paradnaya_understanding import history_entry, remember, encodable
        turn=self._turn_ref(state);entries=[]
        if isinstance(input_text,str) and input_text.strip() and encodable(input_text):
            entries.append(history_entry('user',input_text,turn))
        if isinstance(view,dict) and isinstance(view.get('content'),str) and view['content'].strip() and encodable(view['content']):
            entries.append(history_entry('assistant',view['content'],turn,view.get('source','delivered'),view.get('labels')))
        history=list(history) if isinstance(history,list) else []
        if new_conversation:boundary=len(history)
        history,boundary=remember(history,boundary,entries)
        state['history']=history
        if boundary is not None:state['conversation_boundary']=boundary
        return state

    def handle_callback(self,customer,data):
        self._turn_received_at=self._received_at()
        result=self._traced('callback',lambda:self._handle_callback(customer,data))
        result=self._attach_pending(customer,result)
        self._memory_project(result)
        return result

    def _note_visit_mode(self,customer,text):
        """the guest's own words set visit_mode before the turn (note_visit_mode: takeaway_words -> takeaway;
        an explicit «не с собой» / «посидим» after takeaway -> unknown). Written only when visit_mode
        changes (party size stays 's: executor/history); the session version (cart/notes/time) is not
        affected by it."""
        if not isinstance(text,str) or not text.strip() or self._is_start(text):return
        # forwarded/inline/on-behalf text (the adapter's relayed_message, the same marker as the consent
        # guard) is data, not the guest's words.
        if getattr(self,'current_turn_relayed',False) is not False:return
        try:
            from .paradnaya_state import note_visit_mode
            state=self.store.get_session(customer)
            before=self._visit_mode(state)
            turn=getattr(self,'current_turn_id',None)
            if turn is None or isinstance(turn,bool):
                seq=state.get('history_seq',0)
                turn='t'+str(seq+1 if type(seq) is int and seq>=0 else 1)
            noted=note_visit_mode(state,text,str(turn)[:100])
            if isinstance(noted,dict):state=noted
            if self._visit_mode(state)==before:return
            self.store.save_session(customer,state,expected_version=state['version'])
        except (ValueError,KeyError,TypeError):pass

    def _sent_at(self):
        """None for callbacks or without a valid date). Telegram keeps an undelivered update for at most 24 h,
        so a date older than that (or ahead of the server clock by more than 5 min) is not a real message
        time — e.g. offline fixtures with date=1 — and is ignored."""
        value=getattr(self,'current_turn_sent_at',None)
        if type(value) is not int or value<=0:return None
        now=datetime.now(timezone.utc).timestamp()
        return value if now-SENT_AT_MAX_AGE<=value<=now+SENT_AT_MAX_AHEAD else None

    def _double_send_on(self):
        """KOFE_DOUBLE_SEND=on|off. Unset: on only when the transport bound a real Telegram message.date
        (current_turn_sent_at, plausible per _sent_at); in-process callers switch it on with the env, unit
        fixtures and fakes with a constant date=1 stay as they were."""
        flag=os.environ.get('KOFE_DOUBLE_SEND','').strip().lower()
        if flag in {'off','0','false','no'}:return False
        if flag in {'on','1','true','yes'}:return True
        return self._sent_at() is not None

    def _written_at(self):
        """When the guest wrote this text: message.date from the transport, otherwise the turn's receive time."""
        sent=self._sent_at()
        if sent is not None:return float(sent)
        value=getattr(self,'_turn_received_at',None)
        return value.timestamp() if isinstance(value,_DATETIME) else time.time()

    def _live_step_acks(self,state):
        """Delivery receipts of every live consent step: the primary pending action and the side actions of
        this conversation generation (the order and the table request wait together)."""
        data=state.get('dialogue_state') if isinstance(state.get('dialogue_state'),dict) else {}
        rows=[data.get('pending_action')]+[x for x in data.get('side_actions') or []
                                           if isinstance(x,dict) and x.get('generation')==data.get('generation')]
        return [(row.get('kind'),row.get('delivered_ack')) for row in rows if isinstance(row,dict)]

    def consent_timing(self,customer):
        """the single rule «this guest text was written after the step it may confirm was delivered».

        -> None (it may confirm), 'before_delivery' (its Telegram message.date is not strictly after the
        delivery second of a live step; the same second counts as before), 'reply_to_other' (a reply to a
        bot message that is not the delivered message of a live step) or 'reply_elsewhere' (a reply to a
        message of another chat). Without a Telegram date (or KOFE_DOUBLE_SEND=off) and without a reply the
        behaviour is as before. Buttons are scoped to their own message and do not come here."""
        try:state=self.store.get_session(customer)
        except (ValueError,KeyError,TypeError):return None
        acks=[ack for _,ack in self._live_step_acks(state) if isinstance(ack,dict)]
        sent=self._sent_at() if self._double_send_on() else None
        if sent is not None:
            for ack in acks:
                at=ack.get('acknowledged_at')
                try:shown=datetime.fromisoformat(at).timestamp() if isinstance(at,str) else None
                except ValueError:shown=None
                if shown is not None and sent<=int(shown):return 'before_delivery'
        if acks and self.semantic_guards=='observe' and getattr(self,'current_turn_reply_elsewhere',False) is True:return 'reply_elsewhere'
        reply=getattr(self,'current_turn_reply_to',None)
        if type(reply) is int and acks and reply not in {ack.get('message_id') for ack in acks}:return 'reply_to_other'
        return None

    def consent_gate(self,customer):
        """Every text commit (order, table, both, table echo, cancel, recipe,
        offer) calls this right before committing. -> None (commit may go on)
        or the reply that replaces the commit; the live steps stay as they are."""
        verdict=self.consent_timing(customer)
        state=self.store.get_session(customer)
        pending=state.get('dialogue_state',{}).get('pending_action')
        kind=pending.get('kind') if isinstance(pending,dict) else None
        if verdict is None:
            # the previous guest text was lost with the model (consent_hold). _handle re-shows on a bare «Да»;
            # here every other form («Оба», «И то и другое», a table echo) meets the same protection.
            from .paradnaya_render import _verified_mode
            hold=state.get('consent_hold')
            if not (isinstance(hold,dict) and kind and hold.get('id')==pending.get('id') and _verified_mode(self)):return None
            self._trace['consent_gate']='hold'
            return self._redisplay_held(customer,pending)
        self._trace['consent_gate']=verdict
        if verdict=='reply_elsewhere':
            return self._reshow_step(customer,
                ('Это ответ на сообщение из другого чата — пока ничего не оформляла. Проверьте заказ и подтвердите, пожалуйста, здесь:',
                 'Это ответ на сообщение из другого чата — пока ничего не отправляла. ',
                 'Это ответ на сообщение из другого чата — пока ничего не меняла. Ответьте, пожалуйста, на последний вопрос выше.'))
        if verdict=='reply_to_other':
            return self._reshow_step(customer,
                ('Это ответ на прежнее сообщение — пока ничего не оформляла. Актуальная сводка:',
                 'Это ответ на прежнее сообщение — пока ничего не отправляла. ',
                 'Это ответ на прежнее сообщение — пока ничего не меняла. Ответьте, пожалуйста, на последний вопрос выше.'))
        tables={k for k,ack in self._live_step_acks(state) if k=='booking_quote'}
        if kind=='checkout_quote' and not tables:
            text='Ваше сообщение пришло раньше, чем сводка заказа. Проверьте её выше и подтвердите ещё раз — пока ничего не оформляла.'
        elif kind in {'checkout_quote','booking_quote'}:
            text=('Ваше сообщение пришло раньше, чем '+('сводка и заявка на столик' if kind=='checkout_quote' else 'заявка на столик')+
                  '. Проверьте выше и подтвердите ещё раз — пока ничего не отправляла.')
        else:
            text='Ваше сообщение пришло раньше, чем мой вопрос выше. Проверьте его и ответьте ещё раз — пока ничего не меняла.'
        return self.result(text)

    def _reshow_step(self,customer,leads):
        """The live step again with its own button; nothing is committed.
        leads = (order summary lead, table request prefix, any other step)."""
        state=self.store.get_session(customer)
        pending=state.get('dialogue_state',{}).get('pending_action')
        kind=pending.get('kind') if isinstance(pending,dict) else None
        try:
            if self._verified() and self._live_step(state):
                opened=self._open_step(customer)
                if opened is not None:return opened
                # whatever was shown before, this reply is the whole step again.
                if kind in {'cancel_quote','cancel_booking_quote'}:
                    return self._show_step(customer,leads[2].replace('на последний вопрос выше','на вопрос ниже'))
                self._set_step_mode(customer,'full');state=self.store.get_session(customer)
            if kind=='checkout_quote' and state.get('last_action')=='quote' and state.get('quote_key'):
                result=self._cart(customer,leads[0],quote=True,prepared_key=state['quote_key'])
                return self.dialogue.table_followup(customer,'',result)
            if kind=='booking_quote' and state.get('booking_key'):
                key=state['booking_key']
                return self.result(leads[1]+self.dialogue.booking_text(customer,key),
                                   [[button('Подтвердить заявку','p:bookconfirm:'+key)]])
        except (ValueError,KeyError,TypeError):pass
        return self.result(leads[2])

    # the live step and how the last reply showed it.
    _STEPS={'checkout_quote':('quote','quote_key','p:confirm:','Подтвердить заказ','Подтвердите заказ: «да» или кнопкой.',
                'Заказ ещё не отправлен. Отправить его в этом составе можно кнопкой ниже.',('order',)),
            'cancel_quote':('cancel_quote','cancel_key','p:cancel:','Да, отменить заказ','Подтвердите отмену заказа: «да» или кнопкой.',
                'Заказ не отменён. Если всё же отменяете — нажмите кнопку ниже.',('cancel',)),
            'booking_quote':('booking_quote','booking_key','p:bookconfirm:','Подтвердить заявку','Подтвердите заявку на столик: «да» или кнопкой.',
                'Заявка ещё не отправлена. Отправить её именно такой можно кнопкой ниже.',('table',)),
            'cancel_booking_quote':('cancel_booking_quote','cancel_booking_key','p:bookcancel:','Да, отменить заявку','Подтвердите отмену заявки: «да» или кнопкой.',
                'Заявка не отменена. Если всё же отменяете — нажмите кнопку ниже.',('cancel',))}

    def _live_step(self,state):
        """(kind, key) of the live primary consent step, else None."""
        from .paradnaya_state import _pending
        pending=state.get('dialogue_state',{}).get('pending_action')
        kind=pending.get('kind') if isinstance(pending,dict) else None
        if kind not in self._STEPS:return None
        action,field=self._STEPS[kind][:2];key=state.get(field)
        if not key or state.get('last_action')!=action or (pending.get('payload') or {}).get(field)!=key:return None
        try:_pending(state,pending['id'])
        except (ValueError,KeyError,TypeError):return None
        return kind,key

    def _step_mode(self,state):
        """'full' (its own complete summary was the last reply), 'brief' (beside an
        answer), 'paused' / 'asked' / 'open' (the guest or the model opened another
        point; 'open': the model's question is not a yes-or-no one), 'again' (shown
        in full after such a point: only a clear «да» confirms, not «Хорошо, спасибо»)."""
        step=self._live_step(state);view=state.get('step_view')
        return view['mode'] if step and isinstance(view,dict) and view.get('key')==step[1] else 'full'

    def _step_call(self,state,side):
        """which of the two waiting steps the last reply asked about, when it asked one question: 'order',
        'table', 'both'; None: two questions or none."""
        step=self._live_step(state);view=state.get('step_view')
        return view.get('call') if step and isinstance(view,dict) and view.get('key')==step[1] and view.get('side')==side['id'] else None

    def _set_step_mode(self,customer,mode,keep=False,call=None):
        state=self.store.get_session(customer);step=self._live_step(state)
        value={'key':step[1],'mode':mode,**({'keep':True} if keep else {})} if step and mode!='full' else None
        if value and call:value.update(call=call,side=self.dialogue.side_booking(customer,state)['id'])
        if state.get('step_view')==value:return
        if value:state['step_view']=value
        else:state.pop('step_view',None)
        self.store.save_session(customer,state,expected_version=state['version'])

    def _show_step(self,customer,lead,mode='full'):
        """The live step again, alone and complete: details, one question, its button."""
        opened=self._open_step(customer)
        if opened is not None:return opened
        state=self.store.get_session(customer);kind,key=self._live_step(state)
        _,_,prefix,label,prompt,_,_=self._STEPS[kind]
        if kind=='checkout_quote':
            result=self.dialogue.table_followup(customer,'',self._cart(customer,lead+' Проверьте заказ:',quote=True,prepared_key=key))
        else:result=self.result(lead+'\n\n'+self.dialogue.step_details(customer,kind,key)+'\n'+prompt,[[button(label,prefix+key)]])
        self._set_step_mode(customer,mode)
        self._trace['path']='pending';self._trace['step']='reshown'
        return result

    def _step_gate(self,customer,text,question_punctuation):
        """Whether this closed reply may act on the live step.
        -> None (the usual consent/refusal path), 'model' or a reply."""
        from .paradnaya_dialogue import both_steps, declined, polite
        state=self.store.get_session(customer);step=self._live_step(state)
        if step is None:return None
        mode=self._step_mode(state);kind,key=step
        row=self.dialogue._booking_row(customer,state['booking_key']) if state.get('booking_key') else None
        agreed=None if question_punctuation else closed_consent(text)
        if agreed is not None and polite(text):
            if mode!='full':return 'model'
            if kind in {'cancel_quote','cancel_booking_quote'}:return self._show_step(customer,'Уточню, чтобы не ошибиться: пока ничего не отменяла.')
            return None
        if mode not in {'paused','asked','open'}:return None
        from .paradnaya_open_change import answer_target,current,merge,store
        change=current(self,state);chosen=answer_target(change,text) if change else None
        if chosen:
            store(self,customer,dict(merge(change,chosen),key=change['key'],asks=0));return self._open_step(customer)
        if change and change.get('slot')=='empty' and agreed==(True,None):
            # «Кроме этого, в заказе ничего нет. Не отправлять его?» — «Да».
            store(self,customer,None);declined_step=self.dialogue.pending(customer,'Нет');self._revoke_pending(customer)
            self._trace['path']='pending';return declined_step
        if change and self.dialogue._echo(text,row):store(self,customer,None)
        if mode=='asked' and agreed in {(True,None),(True,'add')}:return 'yes'
        if mode!='paused' and agreed is None and declined(text):return 'model'
        if agreed is None and (question_punctuation or not both_steps(text)) and not self.dialogue._echo(text,row):return None
        return self._show_step(customer,'Уточню, чтобы не ошибиться: пока ничего не '+('отменяла.' if 'cancel' in kind else 'отправляла.'),'again')

    def _after_yes(self,customer,text):
        """«Да» to the model's own question goes to the model once. When it did nothing, its words are not
        shown: the whole step is, with the code's one question, and the next «Да» acts on it (never a
        circle)."""
        before=self.store.get_session(customer);step=self._live_step(before);plan=self._renewal(before)
        keep=(before.get('step_view') or {}).get('keep') is True
        side=lambda value:(self.dialogue.side_booking(customer,value) or {}).get('id')
        result=self._understand(customer,text);state=self.store.get_session(customer)
        now=self._live_step(state);lost=now is None and state.get('last_action')==before.get('last_action')
        if state['version']!=before['version'] or not (now==step or lost) or side(before)!=side(state):return result
        raw={k:result[k] for k in ('_customer_reply_raw','_model_reply_raw') if k in result};path=self._trace.get('path')
        if state.pop('consent_hold',None) is not None:self.store.save_session(customer,state,expected_version=state['version'])
        cancel='cancel' in step[0]
        if cancel and keep:
            # «Оставляем заказ?» — «Да»: nothing is cancelled.
            self._revoke_pending(customer,keep_selection=True)
            shown=self.result('Хорошо, заказ не отменяю. Статус можно проверить в /orders.' if step[0]=='cancel_quote' else
                              'Хорошо, заявку на столик не отменяю. Ваши заявки — /bookings.')
        else:
            lead='Уточню, чтобы не ошибиться: пока ничего не '+('отменяла.' if cancel else 'отправляла.')
            shown=self._renew(customer,plan,lead) if lost else self._show_step(customer,lead,'again')
        self._trace['path']=path;self._trace['step']='reshown'
        return {**shown,**raw}

    # an offer (a drink or a recipe) made beside a live step. «Да»/«Нет» answer the offer; the step waits with
    # its details and button and comes back in full, with its own question, right after that answer.
    _OFFERS=('offer_add','offer_recipe')

    def _parked(self,state):
        value=state.get('step_parked')
        if (not isinstance(value,dict) or state.get('last_action') not in self._OFFERS or not self._verified()
                or value['action'].get('generation')!=state.get('dialogue_state',{}).get('generation')):return None
        return value

    def _offer_live(self,state):
        from .paradnaya_state import _pending
        pending=state.get('dialogue_state',{}).get('pending_action')
        if not isinstance(pending,dict) or pending.get('kind')!={'offer_add':'offer_add','offer_recipe':'recipe_offer'}.get(state.get('last_action')):return False
        try:_pending(state,pending['id'])
        except (ValueError,KeyError,TypeError):return False
        return True

    def _park(self,customer,state):
        """What the offer of this turn would put aside: the live step or the one already waiting."""
        step=self._live_step(state)
        if step is None:return self._parked(state)
        return {'kind':step[0],'key':step[1],'action':copy.deepcopy(state['dialogue_state']['pending_action']),
                'details':self.dialogue.step_details(customer,*step)}

    def _settle_offer(self,customer,result,parked):
        from .paradnaya_dialogue import offer_question_only, without_help
        state=self.store.get_session(customer);pending=state.get('dialogue_state',{}).get('pending_action')
        kept=parked if state.get('last_action') in self._OFFERS else None
        if state.get('step_parked')!=kept:
            if kept:state['step_parked']=kept
            else:state.pop('step_parked')
            state=self.store.save_session(customer,state,expected_version=state['version'])
        if not parked:return result
        if not kept:
            # The cart was changed instead: the table request or the cancellation is asked again.
            if (parked['kind']!='checkout_quote' and state.get('last_action')=='cart' and not pending
                    and state.get(self._STEPS[parked['kind']][1])==parked['key']):return self._join_step(customer,parked,result)
            return result
        result=dict(result);_,_,prefix,label,_,neutral,_=self._STEPS[parked['kind']];body=result['text']
        for row in self._STEPS.values():body=body.replace(row[4],'')
        body=body.replace('Изменить рецепт по показанному варианту? Подтвердите «да» или кнопкой.','')
        asked,body=offer_question_only(without_help(body.replace(parked['details'],'')))
        rows=[[b for b in r if b.get('callback_data')!=prefix+parked['key']] for r in (result.get('reply_markup') or {}).get('inline_keyboard',[])]
        if state['last_action']=='offer_add':
            lines=[self.catalog.price_line(x['code'],x.get('quantity',1),x.get('modifiers',[])) for x in (state.get('offer') or {}).get('items',[])]
            if lines:
                if not asked:body+='\n\n'+'\n'.join(self.line_text(x) for x in lines)+'\nДобавить в корзину?'
                result['_pending_kind']='offer_add';result.setdefault('_offer_button',f'Добавить · {self.total(lines)} ₽')
        elif isinstance(pending,dict) and pending.get('kind')=='recipe_offer':
            if not asked:body+='\n\n'+self.line_text(pending['payload']['item'])+'\nПрименить этот рецепт?'
            data='p:recipe:'+pending['id']
            if not any(b.get('callback_data')==data for r in rows for b in r):rows.insert(0,[button('Изменить рецепт',data)])
        last=[button(label,prefix+parked['key'])]
        if parked['kind']=='checkout_quote' and state.get('quote_key')!=parked['key']:
            # A recipe offer or a new time withdrew the quote: the button shows a new summary.
            last=[button('Проверить заказ','p:checkout')];neutral='Заказ ещё не отправлен. Проверить и отправить его без этого предложения можно кнопкой ниже.'
        result['text']=body.strip()+'\n\n'+parked['details']+'\n'+neutral
        result['reply_markup']={'inline_keyboard':[r for r in rows if r]+[last]}
        self._trace['step']='parked'
        return result

    def _restore_step(self,customer,parked,lead):
        """The offer is answered: the waiting step alone and complete, asked again."""
        state=self.store.get_session(customer);kind=parked['kind'];last,field,prefix,label,prompt,_,_=self._STEPS[kind]
        for key in ('step_parked','step_view','offer','selection_draft'):state.pop(key,None)
        data=state['dialogue_state'];data['pending_action']=None;data['draft']=[];data['unresolved']=[]
        self._trace['path']='pending';self._trace['step']='reshown'
        state['last_action']='cart' if kind=='checkout_quote' else last
        if kind!='checkout_quote':state[field]=parked['key']
        self.store.save_session(customer,state,expected_version=state['version'])
        if kind=='checkout_quote':return self._new_summary(customer,lead+' Проверьте заказ:')
        return self.result(lead+'\n\n'+parked['details']+'\n'+prompt,[[button(label,prefix+parked['key'])]])

    def _new_summary(self,customer,lead):
        """A new quote of the current cart, with the table request waiting beside it."""
        result=self._cart(customer,lead,quote=True);key=self.store.get_session(customer).get('quote_key')
        if not key:return result
        self.store.propose_pending_action(customer,'checkout_quote',{'quote_key':key})
        return self.dialogue.table_followup(customer,'',result)

    def _join_step(self,customer,parked,result):
        """Drinks were added beside a waiting table request or cancellation."""
        path=self._trace.get('path')
        step=self._restore_step(customer,parked,'Напитки пока в корзине — отправить их можно кнопкой «Оформить заказ».')
        self._trace['path']=path
        rows=step['reply_markup']['inline_keyboard']+(result.get('reply_markup') or {}).get('inline_keyboard',[])
        return {**result,'text':result['text'].rstrip()+'\n\n'+step['text'],'reply_markup':{'inline_keyboard':rows}}

    def _unpark(self,customer,data):
        """The scoped button of the waiting step, pressed while an offer is open."""
        from .paradnaya_dialogue import SIDE_PREFIX
        from .paradnaya_state import _pending
        state=self.store.get_session(customer);parked=self._parked(state)
        if parked is None or not (data==self._STEPS[parked['kind']][2]+parked['key'] or
                                  (parked['kind']=='checkout_quote' and data.startswith(SIDE_PREFIX))):return
        last,field=self._STEPS[parked['kind']][:2]
        if state.get(field)!=parked['key']:return
        state['dialogue_state']['pending_action']=parked['action'];state['last_action']=last
        for key in ('step_parked','step_view','offer'):state.pop(key,None)
        try:_pending(state,parked['action']['id'])
        except (ValueError,KeyError,TypeError):return
        self.store.save_session(customer,state,expected_version=state['version'])

    def _resync(self,customer):
        """«/cart», «/menu» or a menu button left the step waiting with its working button,
        but no text could reach it any more. It is a paused step: «Да» shows it in full."""
        state=self.store.get_session(customer);pending=state.get('dialogue_state',{}).get('pending_action')
        kind=pending.get('kind') if isinstance(pending,dict) else None
        if kind not in self._STEPS or state.get('last_action') in {*self._OFFERS,self._STEPS[kind][0]}:return
        state['last_action']=self._STEPS[kind][0]
        if self._live_step(state) is None:return
        self.store.save_session(customer,state,expected_version=state['version']);self._set_step_mode(customer,'paused')

    def _renewal(self,state):
        """What a «Да» that came too late was about: (session step, table fields)."""
        parked=self._parked(state);last=self._STEPS[parked['kind']][0] if parked else state.get('last_action')
        form=state.get('booking_form') if isinstance(state.get('booking_form'),dict) else {}
        table=state.get('booking_key') and form.get('guests') and form.get('starts_at')
        return last,(form['guests'],form['starts_at'],form.get('notes','')) if table else None

    def _renew(self,customer,plan,lead='Подтверждение устарело, поэтому ничего не отправляла.'):
        """The step of an expired or withdrawn confirmation, prepared and shown anew:
        «попросите показать его ещё раз» led nowhere. Nothing is committed."""
        last,table=plan;state=self.store.get_session(customer)
        if last in {'cancel_quote','cancel_booking_quote'}:
            return self.result('Подтверждение устарело, ничего не отменяла. Если отмена ещё нужна, напишите «'+
                               ('отмените заказ' if last=='cancel_quote' else 'отмените столик')+'» — покажу её ещё раз.')
        order=last=='quote' and bool(state.get('cart'))
        if not order and not (last=='booking_quote' and table):return self.result('Подтверждение устарело. Попросите показать его ещё раз.')
        self._revoke_pending(customer);self._trace['path']='pending';self._trace['step']='renewed'
        key=None
        if table:
            try:key=self.store.prepare_booking(customer,*table,force_new=True)
            except (ValueError,KeyError,TypeError):
                if not order:return self.result('Подтверждение устарело, заявку не отправляла. Назовите, пожалуйста, новое время для столика.')
        state=self.store.get_session(customer)
        if key:
            state['booking_key']=key
            if order:
                from .paradnaya_state import propose_side
                state=propose_side(state,'booking_quote',{'booking_key':key})
            else:state['last_action']='booking_quote'
            self.store.save_session(customer,state,expected_version=state['version'])
        if order:return self._new_summary(customer,lead+' Проверьте заказ ещё раз:')
        return self.result(lead+'\n\n'+self.dialogue.booking_text(customer,key,question=False)+'\n'+self._STEPS['booking_quote'][4],
                           [[button('Подтвердить заявку','p:bookconfirm:'+key)]])

    # the guest's edit that the model left without an operation.
    def _note_open_change(self,customer,text,before,outage=False):
        """The turn was lost (no model, refused plan): remember the edit of the live
        step, so that a later «Да» shows the changed summary, never the old one."""
        from . import paradnaya_open_change as change
        try:
            state=self.store.get_session(customer);view=change.view_of(self,customer,state)
            if view is None or before is None:return
            prior=change.current(self,state);found=change.missed(self,view,before,text,prior)
            # «Удалите латте» from a one-drink order is not a change of it: the step is shown again in full
            # with the words that nothing was done.
            if found and found.get('slot')=='empty':return
            # No model at all: the composition stays as it was and is shown again in full with «Прошлое
            # сообщение не удалось обработать».
            if outage and found and 'cart' in (found.get('set') or {}):return
            if found:change.store(self,customer,None if found.get('keep') else dict(change.merge(prior,found),key=view['key'],asks=0))
        except (ValueError,KeyError,TypeError):pass

    def _open_step(self,customer):
        """The live step is about to be shown again while the guest's edit is open:
        the renewed summary, or the precise question; None when nothing is open."""
        from . import paradnaya_open_change as change
        state=self.store.get_session(customer);value=change.current(self,state)
        if value is None:return None
        view=change.view_of(self,customer,state)
        if view is None:change.store(self,customer,None);return None
        if value.get('slot') and value.get('asks',0)<2:
            change.store(self,customer,dict(value,asks=value.get('asks',0)+1));self._set_step_mode(customer,'paused')
            self._trace['path']='pending';self._trace['step']='open_question'
            return self.result(change.question(self,view,value,again=value.get('asks',0)>0))
        done=''
        try:
            if change.apply(self,customer,value):done='Учла: '+change.described(self,view,value)+', пока ничего не отправляла.'
        except (ValueError,KeyError,TypeError):pass
        if self._live_step(self.store.get_session(customer)) is None:return None
        change.store(self,customer,None)
        return self._show_step(customer,done or 'Ничего не меняла и не отправляла.','again')

    def _settle_open_change(self,customer,text,result,before,before_view):
        """After a model turn. An exact edit that was not done is prepared by code and shown at once; a vague
        one becomes one question. -> result, or None."""
        from . import paradnaya_open_change as change
        from .paradnaya_dialogue import polite, same_as_shown, step_questions, wait_question, SIDE_PREFIX
        state=self.store.get_session(customer);view=change.view_of(self,customer,state)
        if before_view is None:return None
        # A refused plan ends the step («Время не меняла…»); an exact edit of the
        # guest is still prepared by code from the step the guest was answering.
        lost=(view is None and bool(before_view['order'])!=bool(before_view['table']) and not self._trace.get('effects')
              and ((self._trace.get('plan') or {}).get('status')=='rejected' or bool((self._trace.get('understanding') or {}).get('errors')))
              and (not before_view['order'] or change._cart_key(state.get('cart') or [])==change._cart_key(before_view['order']['cart'])))
        if lost:view=before_view
        if view is None:return None
        prior=state.get('open_change') if isinstance(state.get('open_change'),dict) else None
        if prior and prior.get('key')!=before_view['key']:prior=None
        found=change.missed(self,view,before_view,text,prior)
        if found and view['key']==before_view['key'] and change.refused(result['text']):found=None
        if found and not prior and not self._trace.get('effects') and not (self._trace.get('plan') or {}).get('operations'):
            # a repetition of what is shown, or «через 5 минут успеете?» beside an order without a time.
            parts={'order':self.dialogue.step_details(customer,'checkout_quote',view['key']) if view['order'] else '',
                   'table':self.dialogue.booking_text(customer,state['booking_key'],question=False) if view['table'] and state.get('booking_key') else ''}
            if same_as_shown(text,parts) or wait_question(text,parts):found=None
        if found and found.get('keep'):change.store(self,customer,None);return None
        if not found and not prior:return None
        if lost:
            if not found and prior and prior.get('asked')=='same' and prior.get('set') and not prior.get('slot') and closed_consent(text) is not None and not polite(text):
                # «Сделать на овсяном?» — «Да», and the plan for it was refused: code does it.
                return self._show_change(customer,view,prior,'',[],view,mode='brief') or None
            if not (found and found.get('set')) or found.get('slot') or found.get('unsure'):return None
            return self._show_change(customer,view,found,'',[],view) or None
        kind,key=self._live_step(state);fresh=view['key']!=before_view['key']
        _,_,prefix,label,prompt,neutral,kinds=self._STEPS[kind]
        side=self.dialogue.side_booking(customer,state)
        table=self.dialogue.booking_text(customer,state['booking_key'],question=False) if side else ''
        shown=self.dialogue.step_details(customer,kind,key)+(' '+table if side else '')
        # The model's own words without the blocks of the summary that code added to them.
        body=result['text']
        for block in (prompt,' Что вам ближе по вкусу?',self.dialogue.step_details(customer,kind,key),
                      *((table+' Передать заявку на столик в кофейню?','Заявка на столик тоже ждёт подтверждения: '+table[len('Заявка на столик: '):],table) if side else ())):
            body=body.replace(block,'')
        body=re.sub(r'\n{3,}','\n\n',body).strip()
        asked,rest=step_questions(body,kinds+(('table',) if side else ()),shown,offers=not fresh)
        agreed=closed_consent(text) is not None and not polite(text)
        value=dict(change.merge(prior,found) if found else prior,key=view['key'])
        mode='paused'
        if not found:
            if agreed and before[1]=='asked' and value.get('asked')=='same' and not asked and value.get('set'):mode='brief'
            elif not value.get('slot') or asked or polite(text) or value.get('asks',0)>=2:
                change.store(self,customer,value);return None
        elif asked:
            # The model asks itself. «Да» to a question about this very change applies it.
            said=change.read(asked,before_view)
            value['asked']='same' if said and said.get('set') and said['set']==value.get('set') and not value.get('slot') else 'other'
            value['asks']=0;change.store(self,customer,value)
            if not value.get('slot'):return None
            self._set_step_mode(customer,'asked');self._trace['step']='asked'
            return self._without_step(result,rest,prefix+key)
        if value.get('slot') or value.get('unsure'):
            question=(change.question(self,view,value,again=not found) if value.get('slot') else
                      'Правильно поняла: '+change.described(self,view,value)+'? Пока ничего не отправляла.')
            change.store(self,customer,dict(value,asks=value.get('asks',0)+1 if not found else 1))
            self._set_step_mode(customer,'paused');self._trace['step']='open_question'
            return self._without_step(result,('' if fresh else rest+'\n\n')+question,prefix+key)
        old=re.findall(r'\d{1,2}:\d{2}',shown) if {'pickup','starts_at'}&set(value['set']) else []
        opened=self._show_change(customer,view,value,'' if fresh else rest,old,mode=mode,result=result)
        if opened is None:change.store(self,customer,None)
        return opened

    def _show_change(self,customer,view,value,words,old,lost=None,mode='paused',result=None):
        """The renewed summary after code prepared the guest's edit: what was changed,
        the details, the new button. The model's own words stay unless they repeat the
        former time; None when nothing could be prepared."""
        from . import paradnaya_open_change as change
        from .paradnaya_dialogue import SIDE_PREFIX
        done=change.described(self,view,value)
        if not change.apply(self,customer,value,lost):return None
        state=self.store.get_session(customer);kind,key=self._live_step(state)
        _,_,prefix,label,prompt,neutral,_=self._STEPS[kind]
        old=[x for x in old if x not in done.split(' вместо ')[0]]
        words='\n'.join(' '.join(x for x in re.split(r'(?<=[.!?…])\s+',line) if not any(o in x for o in old)) for line in words.split('\n')).strip()
        result=dict(result or self.result(''))
        result['text']='\n\n'.join(x for x in (words,'Учла: '+done+'.',self.dialogue.step_details(customer,kind,key)+'\n'+(prompt if mode=='brief' else neutral)) if x)
        result['reply_markup']={'inline_keyboard':[[button(label,prefix+key)]]}
        side=self.dialogue.side_booking(customer,state)
        if side and {'guests','starts_at'}&set(value['set']):
            result=self.dialogue._join(result,self.dialogue.booking_text(customer,state['booking_key'],question=False),
                                       [[button('Подтвердить заявку',SIDE_PREFIX+side['id'])]])
        self._set_step_mode(customer,mode);self._trace['step']='open_change'
        return result

    @staticmethod
    def _without_step(result,text,data):
        """A question about the open edit: the former summary is not offered beside it."""
        result=dict(result,text=text)
        rows=[[b for b in r if not str(b.get('callback_data','')).startswith((data,'p:confirm:','p:bookconfirm:','p:bookside:'))]
              for r in (result.pop('reply_markup',None) or {}).get('inline_keyboard',[])]
        if any(rows):result['reply_markup']={'inline_keyboard':[r for r in rows if r]}
        return result

    def _composition(self,state):
        """ingredients and added recipe of the waiting order; [] when a drink has no composition."""
        rows=[(self.catalog.items.get(x['code'],{}).get('ingredients'),[self.catalog.modifiers[m]['name'] for m in x.get('modifiers',[])]) for x in state.get('cart') or []]
        return [y for made,added in rows for y in [*made,*added]] if rows and all(made for made,_ in rows) else []

    def _settle_step(self,customer,text,result,before,before_view=None):
        """After a model turn: one question per message. The reply always carries the
        details of the live step; when the model asked something of its own, or the
        guest spoke about the step and nothing was done, the step is paused: no
        «да» prompt, only its button, until it is shown again in full."""
        from .paradnaya_dialogue import _TABLE_WORDS, absence_question, number_said, open_question, other_party, same_as_shown, same_choice, step_questions, step_remark, wait_question, without_help
        from .paradnaya_wording import about_self
        state=self.store.get_session(customer);step=self._live_step(state)
        if before[3] or 'step_parked' in state:result=self._settle_offer(customer,result,before[3] if step is None else None)
        if state.get('consent_hold') or not isinstance(result.get('text'),str):return result
        late=step is None
        if late:
            if before_view is None and not self._trace.get('drinks_open'):return result
            # A table request prepared in this very turn becomes a step only after the reply; the part of the
            # edit that the model left out needs it now. the earlier version: so does a table request beside
            # the model's own question about the drinks.
            if state.get('last_action')=='booking_quote' and (self._trace.get('drinks_open') or before_view['table']):self._attach_pending(customer,result)
        try:opened=self._settle_open_change(customer,text,result,before,before_view)
        except (ValueError,KeyError,TypeError):opened=None;self._trace['open_change']={'error':True}
        if opened is not None:return opened
        state=self.store.get_session(customer);step=self._live_step(state)
        from .paradnaya_open_change import current
        if step is None or (late and not current(self,state) and not self._trace.get('drinks_open')):return result
        kind,key=step;_,_,prefix,label,prompt,neutral,kinds=self._STEPS[kind]
        if current(self,self.store.get_session(customer)):
            neutral='Это изменение пока не внесено, ничего не отправлено. Отправить прежний вариант можно кнопкой ниже.'
        side=self.dialogue.side_booking(customer,state)
        fresh=(step,side and side['id'])!=before[0]
        details=self.dialogue.step_details(customer,kind,key)
        table=self.dialogue.booking_text(customer,state['booking_key'],question=False) if side else ''
        shown=details+(' '+table if side else '')
        # The code's own catalogue filler is not a question about anything here.
        helped=without_help(result['text'])
        if helped!=result['text'].strip():result={**result,'text':helped}
        body=re.sub(r'\n{3,}','\n\n',result['text'].replace(prompt,'').replace(' Что вам ближе по вкусу?','')).rstrip()
        asked,rest=step_questions(body,kinds+(('table',) if side else ()),shown,offers=not fresh)
        # A real change of the cart excuses a remark; a refusal or a number never is.
        acted=(any(str(x).startswith(('cart:','pickup:','notes:','selection:','recipe:','offer:')) for x in self._trace.get('effects') or [])
               and not re.search(r'(?i)\bнет\b',text) and not number_said(text))
        # a repetition of what is shown, or «успеете?», with nothing planned by the model, is not an edit.
        parts={'table' if kind in {'booking_quote','cancel_booking_quote'} else 'order':details,**({'table':table} if side else {})}
        idle=not self._trace.get('effects') and not (self._trace.get('plan') or {}).get('operations')
        remark=not fresh and not acted and step_remark(text,shown) and not (idle and (same_as_shown(text,parts) or same_choice(text,parts) or wait_question(text,parts) or (kind=='checkout_quote' and not side and absence_question(text,self._composition(state)))))
        paused=bool(asked) or (not fresh and before[1] in {'paused','asked','open'}) or remark
        # A renewed order beside an untouched table request: the guest named another party.
        if (fresh and state.get('booking_key') and state['booking_key']==before[2]
                and other_party(text,self.dialogue.booking_text(customer,before[2],question=False))):paused=True
        if side and before[0][0]==step and before[0][1] and not paused and set(norm(text).split())&_TABLE_WORDS:
            # «А столик?» beside the waiting order: the one question is about the table.
            body=re.sub(r'\n{3,}','\n\n',rest.replace(details,'').replace(table,'')).strip();other='Заказ напитков'
            if other not in body or 'тоже ждёт подтверждения' not in body:body+='\n\n'+other+' тоже ждёт подтверждения — у каждого своя кнопка.'
            self._set_step_mode(customer,'brief',call='table');self._trace['step']='table'
            return {**result,'text':body.strip()+'\n\n'+self.dialogue.booking_text(customer,state['booking_key'])}
        if fresh and not paused:
            self._set_step_mode(customer,'full');return result
        result=dict(result)
        # «ты бот?» beside a waiting order: the model's own «Оформляем заказ?» gives way to the code's
        # question.
        if paused or side or about_self(text):body=rest
        if not fresh and details and details not in body:body+='\n\n'+details
        result['text']=body+('\n' if details and body.endswith(details) else '\n\n')+(neutral if paused else prompt)
        rows=[list(r) for r in (result.get('reply_markup') or {}).get('inline_keyboard',[])]
        if not any(b.get('callback_data')==prefix+key for r in rows for b in r):
            result['reply_markup']={'inline_keyboard':[[button(label,prefix+key)]]+rows}
        mode=('open' if open_question(asked) else 'asked') if asked else 'paused' if paused else 'brief'
        self._set_step_mode(customer,mode,call='order' if side and mode=='brief' else None,keep=mode=='asked' and 'cancel' in kind and bool(re.search(r'(?i)\b(?:остав|сохран|не\s+отмен|в\s+силе)',asked)))
        self._trace['step']=mode
        return result

    def _ironic_recheck(self,customer,text):
        """«Да ну», «Ну да», «Ага, конечно», «Да ладно» … while a step waits: not consent; ask again with the
        same button, no model."""
        from .paradnaya_dialogue import ironic_consent
        if not ironic_consent(text):return None
        state=self.store.get_session(customer)
        pending=state.get('dialogue_state',{}).get('pending_action')
        if not isinstance(pending,dict) and state.get('last_action') not in {'quote','cancel_quote','booking_quote','cancel_booking_quote','offer_add','offer_recipe'}:
            return None
        self._trace['path']='pending'
        self._trace['consent_gate']='ironic'
        return self._reshow_step(customer,
            ('Чтобы оформить, подтвердите, пожалуйста, ещё раз — кнопкой или словом «да».\n\nПроверьте заказ:',
             'Чтобы отправить заявку, подтвердите, пожалуйста, ещё раз — кнопкой или словом «да». ',
             'Не уверена, что это согласие. Ответьте, пожалуйста, «да» или «нет» — пока ничего не меняла.'))

    def _double_send(self,customer,text):
        """the same text again ≤10 s after a finished turn changes nothing.

        No model plan, no effects, no cart save; one short reply. Commands and buttons are processed as
        usual. A closed consent/refusal while a step awaits an answer is ordinary, except:
        - it was written before that step was delivered (message time ≤ the
          step's delivery ACK, whole seconds): the guest has not seen it;
        - it repeats, within the window, the explicit request («Оформите
          заказ») of the turn that showed this step: a double send.
        A bare «да»/«ок» after another «да» stays the legitimate two-step path."""
        if not isinstance(text,str) or not text.strip() or text.lstrip().startswith('/'):return None
        if not self._double_send_on():return None
        key=normalized(text)[:200]
        if not key:return None
        from .paradnaya_dialogue import declined
        try:
            state=self.store.get_session(customer)
            last=state.get('last_guest_text') if isinstance(state.get('last_guest_text'),dict) else {}
            at=last.get('at');written=self._written_at()
            recent=(last.get('text')==key and type(at) in {int,float} and 0<=written-at<=DOUBLE_SEND_SECONDS)
            # «Оба» again after both steps were shown again is an answer, as «Да» is.
            if recent and self.dialogue.answers_both(customer,text,state):return None
            agreed=closed_consent(text) or consent(text)
            if agreed is not None or declined(text):
                pending=state.get('dialogue_state',{}).get('pending_action') if isinstance(state.get('dialogue_state'),dict) else None
                if isinstance(pending,dict):
                    # the shared rule; the delivery second itself counts as «before» (Telegram dates are whole
                    # seconds).
                    sent=self._sent_at()
                    # the very text that asked for this cancellation, again within the window, repeats the
                    # request. Any other cancel act, «Да» and the button confirm. A reply from here does not
                    # move last_guest_text: the window is counted from the request and always ends.
                    if (recent and sent is not None and self._verified() and agreed==(True,'cancel')
                            and 'cancel' in str(pending.get('kind')) and 'да' not in norm(text).split()):
                        return self._unanswered(customer,pending,'double_send')
                    if self.consent_timing(customer)=='before_delivery':
                        return self._unanswered(customer,pending,'consent_before_delivery')
                    created=datetime.fromisoformat(pending['created_at']).timestamp() if isinstance(pending.get('created_at'),str) else None
                    # a summary that code prepared (no model, same second) in reply to the guest's previous
                    # message cannot be read in the second that message was written or the next one.
                    # Model-made steps keep the delivery-ACK rule above.
                    if (last.get('code_quote') is True and sent is not None and type(at) in {int,float}
                            and created is not None and int(created)>=int(at) and sent<=int(at)+1):
                        return self._unanswered(customer,pending,'code_quote_recheck')
                    created=datetime.fromisoformat(pending['created_at']).timestamp() if isinstance(pending.get('created_at'),str) else None
                    if (recent and agreed is not None and agreed[1] is not None
                            and created is not None and int(created)>=int(at)
                            # the shared rule above already proved that a dated text was written after the
                            # step was delivered: it answers the step.
                            and not (sent is not None and self._verified())):
                        return self._unanswered(customer,pending,'double_send')
                    return None
                if state.get('offer') or state.get('last_action') in {'quote','offer_add','offer_recipe','booking_quote','cancel_quote','cancel_booking_quote'}:
                    return None
            if not recent:return None
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):return None
        return self._unanswered(customer,None,'double_send')

    def _unanswered(self,customer,pending,path):
        """One short code reply; cart, order, booking and the pending step stay as they are."""
        def short():
            self._trace['path']=path
            current=self.store.get_session(customer);before=copy.deepcopy(current.get('last_variant'))
            if path=='double_send' and self._verified() and self._live_step(current):
                # a step is waiting: say that nothing was sent and show it again.
                result=self._show_step(customer,'Сообщение пришло дважды, по нему пока ничего не '+
                    ('отменено.' if 'cancel' in self._live_step(current)[0] else 'отправлено.'))
                self._trace['path']=path
                return self._attach_pending(customer,result)
            if path=='code_quote_recheck':
                # Same safety rule, neutral words: the guest is not told he was early.
                reply='Чтобы оформить, подтвердите, пожалуйста, ещё раз — кнопкой или словом «да».'
            elif path=='consent_before_delivery':
                reply=('Ваше сообщение пришло раньше, чем сводка заказа. Проверьте её выше и подтвердите ещё раз — пока ничего не оформляла.'
                       if pending.get('kind')=='checkout_quote' else
                       'Ваше сообщение пришло раньше, чем мой вопрос выше. Проверьте его и ответьте ещё раз — пока ничего не меняла.')
            else:
                reply=self._variant(customer,current,'double_send',DOUBLE_SEND)
                if current.get('last_variant')!=before:
                    try:self.store.save_session(customer,current,expected_version=current['version'])
                    except (ValueError,KeyError,TypeError):pass
            return self.result(reply)
        result=self._traced(path,short)
        self._memory_project(result)
        return result

    def handle(self,customer,text):
        # Contract: one inbound time per turn, before any work.
        self._turn_received_at=self._received_at()
        double=self._double_send(customer,text)
        if double is not None:return double
        self._note_visit_mode(customer,text)
        result=self._traced('text',lambda:self._handle(customer,text))
        result=self._attach_pending(customer,result)
        view=self._memory_project(result)
        # The model must see every turn the customer saw, including deterministic replies.
        if (isinstance(result,dict) and isinstance(result.get('text'),str)
                and isinstance(text,str) and text.strip()):
            try:
                state=self.store.get_session(customer)
                boundary=state.get('conversation_boundary') if 'conversation_boundary' in state else None
                self._memory_write(state,state.get('history',[]),boundary,text,view,self._is_start(text))
                # this finished turn's text and receive time (double-send window).
                state['last_guest_text']={'text':normalized(text)[:200],'at':self._written_at()}
                if (isinstance(result.get('trace'),dict) and isinstance(result['trace'].get('consent_checkout'),dict)
                        and result['trace']['consent_checkout'].get('reason')!='reshow'):
                    state['last_guest_text']['code_quote']=True
                # voice_prev rides on this existing write (no extra revision).
                prev=getattr(self,'_voice_prev_next',_UNSET)
                if prev is not _UNSET:
                    if prev:state['voice_prev']=prev
                    else:state.pop('voice_prev',None)
                self.store.save_session(customer,state,expected_version=state['version'])
            except (ValueError,KeyError,TypeError):pass
        return result

    def reconcile_delivery(self,customer,visible_texts,*,input_text=None,callback=False,
                           reply_delivered=True,before_state=None,photos_delivered=None):
        """The Telegram adapter replaces a planned reply with acknowledged text.

        Direct CLI calls keep their returned transcript. Telegram failures never turn an unacknowledged
        reply into something the next model 'remembers': an unknown or partial delivery stores no assistant
        speech.
        """
        if self.understanding == 'legacy':return
        if not reply_delivered:
            self.store.invalidate_confirmation(customer)
            self.store.invalidate_customer_cancellations(customer)
            self.store.invalidate_booking_quotes(customer)
            self.store.invalidate_booking_cancellations(customer)
        state=self.store.get_session(customer)
        if not reply_delivered:
            state['last_action']='conversation'
            for key in ('offer','cancel_key','booking_key','cancel_booking_key','step_parked'):
                state.pop(key,None)
        # Use the exact pre-update snapshot, never a guess based on equal text.
        before_state=before_state or {'history':[]}
        history=list(before_state.get('history',[]))
        view=self._delivered_view(visible_texts or [],photos_delivered) if reply_delivered else None
        boundary=None;new_conversation=False
        if 'conversation_boundary' in state:
            boundary=before_state.get('conversation_boundary',0)
            # Only an explicit new conversation (/start, a new dialogue mode,
            # which places the boundary at the end of the history) starts a new
            # transcript; a refusal or a cleared cart is the same conversation.
            if state.get('conversation_generation')!=before_state.get('conversation_generation'):
                new_conversation=(self._is_start(input_text)
                                  or state.get('conversation_boundary')==len(state.get('history',[])))
        self._memory_write(state,history,boundary,input_text,view,new_conversation)
        self.store.save_session(customer,state,expected_version=state['version'])

    def _handle_callback(self,customer,data):
        try:
            if not isinstance(data,str) or len(data.encode())>64 or not data.startswith('p:'):raise ValueError('Неизвестная кнопка')
            if self.semantic_guards=='observe' and data.startswith('p:offer:'):
                return self._accept_offer_button(customer,data[len('p:offer:'):])
            if self.semantic_guards=='observe' and data.startswith('p:recipe:'):
                return self._apply_recipe_offer(customer,data[len('p:recipe:'):])
            if self.semantic_guards=='observe' and data.startswith('p:catalog:'):
                # a catalogue page is now the last reply, not the step.
                if self._verified():self._set_step_mode(customer,'paused')
                return self._catalog_page(int(data[len('p:catalog:'):]))
            if self.semantic_guards=='observe':
                scoped=[('p:confirm:','checkout_quote','quote_key'),('p:cancel:','cancel_quote','cancel_key'),
                        ('p:bookconfirm:','booking_quote','booking_key'),('p:bookcancel:','cancel_booking_quote','cancel_booking_key')]
                scope=next(((prefix,kind,field) for prefix,kind,field in scoped if data.startswith(prefix)),None)
                if self._verified():self._unpark(customer,data)
                if scope:
                    prefix,kind,field=scope;key=data[len(prefix):]
                    if not self._commit_ready(customer,kind,field,key):
                        if kind=='checkout_quote':
                            existing=self.store.get_confirmed_order(customer,key)
                            if existing:return self._order_result(existing)
                        return self.result('Эта кнопка устарела. Используйте подтверждение последнего состава.')
            expected=next((step for prefix,step in [('p:bookconfirm:','booking_quote'),('p:bookcancel:','cancel_booking_quote'),('p:cancel:','cancel_quote')] if data.startswith(prefix)),None)
            if expected and not self._delivery_ready(customer,expected):
                return self.result('Подтверждение устарело. Запросите его ещё раз.')
            self._mark(customer,'navigation')
            routed=self.dialogue.callback(customer,data)
            if routed is not None:return routed
            parts=data.split(':');action=parts[1]
            if action=='menu' and len(parts)==2:return self._menu()
            if action=='info' and len(parts)==2:return self.result('«Парадная»: '+ADDRESS+'. Работаем круглосуточно каждый день. Только напитки навынос, доставки нет.')
            if action=='cart' and len(parts)==2:return self._cart(customer)
            if action=='checkout' and len(parts)==2:return self._cart(customer,'Проверьте заказ:',quote=True)
            if action=='clear' and len(parts)==2:return self._clear(customer)
            if action in {'drink','photo'} and len(parts)==3:return self._drink(parts[2],photo=action=='photo')
            if action=='add' and len(parts)>=3:
                modifier=':'.join(parts[3:])
                return self._add(customer,[{'code':parts[2],'quantity':1,'modifiers':[modifier] if modifier else []}])
            if action=='remove' and len(parts)==4:return self._remove(customer,int(parts[2]),int(parts[3]))
            if action=='confirm' and len(parts)==3:return self._confirm(customer,parts[2])
            if action=='orders' and len(parts)==2:return self._orders(customer)
            if action=='order' and len(parts)==3:
                order=self.store.get_order(customer,int(parts[2]))
                return self._order_result(order) if order else self.result('Такой заказ недоступен. Можно посмотреть только свои заказы.')
            if action=='staffqueue' and len(parts)==2:return self._staff(customer)
            if action=='staff' and len(parts)==4:return self._staff(customer,int(parts[2]),parts[3])
            if action=='staffview' and len(parts)==3:
                actor=self.actor(customer)
                if actor not in self.staff_ids:return self._staff(customer)
                order=next((x for x in self.store.list_queue(actor) if x['id']==int(parts[2])),None)
                return self._order_result(order,staff=True) if order else self.result('Заказа больше нет в активной очереди.')
            raise ValueError('Кнопка больше не поддерживается. Откройте меню заново.')
        except (ValueError,KeyError,TypeError,PermissionError,LookupError) as error:
            return self.result('Не удалось применить действие. Проверьте корзину или выберите напиток заново.')

    def _commit_ready(self,customer,kind,key_field,key):
        """Observe commits require a current delivered structured confirmation."""
        from .paradnaya_state import consume
        try:
            state=self.store.get_session(customer);pending=state.get('dialogue_state',{}).get('pending_action')
            if not isinstance(pending,dict) or pending.get('kind')!=kind or pending.get('payload',{}).get(key_field)!=key:return False
            consume(state,pending['id'])
            return True
        except (ValueError,TypeError,KeyError):return False

    def _clone_for_understanding(self):
        """Shadow evaluation owns an in-memory copy, never production writes."""
        clone = Operator(self.catalog.path, ':memory:', llm=self.llm, staff_ids=self.staff_ids)
        self.store.db.backup(clone.store.db)
        clone.understanding = 'llm'
        return clone

    def _understand(self, customer, text):
        from .paradnaya_understanding import call_model, reply_mode, usage_view, ABSENT
        from .paradnaya_executor import execute
        start = time.monotonic()
        usage_before = len(getattr(self.llm,'usage_records',[]))
        def usage_summary():
            records=getattr(self.llm,'usage_records',[])[usage_before:]
            costs=[r.get('cost_usd') for r in records]
            known=bool(records) and all(type(v) in {int,float} and 0<=v<float('inf') for v in costs)
            return {'usage_records':len(records),'cost_usd':sum(costs) if known else None}
        # KOFE_REPLY_MODE is read on every turn; enforce never reads it.
        observe=self.semantic_guards=='observe'
        mode,invalid_mode=reply_mode() if observe else ('code',False)
        self._voice_turn=None;self._plan_effects=None;self._customer_reply=ABSENT
        voiced=observe and mode=='verified'
        if voiced:
            state=self.store.get_session(customer);side=self.dialogue.side_booking(customer,state)
            before_step=((self._live_step(state),side and side['id']),self._step_mode(state),state.get('booking_key'),self._park(customer,state))
            from .paradnaya_open_change import view_of
            before_view=view_of(self,customer,state)
        try:
            intent = call_model(self, customer, text)
        except (ProviderError, TimeoutError, OSError):
            self._trace['understanding'] = {'act': 'unavailable', 'errors': ['provider_unavailable'],
                'veto': None, 'latency_ms': round((time.monotonic()-start)*1000), 'model_called': bool(self.llm)}
            self._trace['understanding'].update(usage_summary())
            self._trace['path'] = 'llm_fallback'
            if self.semantic_guards=='observe':self._hold_consent(customer)
            if voiced:self._note_open_change(customer,text,before_view,outage=True)
            return self._safe_fallback(customer, text)
        self._trace['path'] = 'llm_first'
        self._trace['understanding'] = {'act': intent.act, 'errors': intent.errors, 'veto': intent.veto,
            'latency_ms': round((time.monotonic()-start)*1000), 'model_called': True}
        self._trace['understanding'].update(usage_summary())
        if voiced:
            # The executor composes the reply after the plan's effects; the
            # model text is checked there (paradnaya_understanding.build_voice).
            self._voice_turn={'intent':intent,'customer_reply':self._customer_reply,'used':False,
                'latency_ms':self._trace['understanding']['latency_ms'],
                'usage':usage_view(getattr(self.llm,'usage_records',[])[usage_before:])}
        result = execute(self, customer, text, intent)
        if voiced:
            turn=self._voice_turn
            self._voice_turn=None
            if not turn.get('used'):
                # A rejection/conflict answered by code without compose: the model text is not shown. whatever
                # the baseline already recorded (render_path, compose called outside _compose_observe) is
                # kept; the voice fields are added beside it.
                previous=self._trace.get('render') if isinstance(self._trace.get('render'),dict) else {}
                self._trace['render']={**previous,'schema':2,'reply_mode':'verified','voice_path':'fallback',
                    'violations':[],'violations_after_repair':[],'repair_called':False,'repair_ok':False,
                    'trimmed_sentences':0,'fallback_kinds':[],'voice_skipped':'no_compose',
                    'latency_ms':{'understanding':turn['latency_ms'],'repair':None},
                    'usage':{'understanding':turn['usage'],'repair':None},
                    'facts_chars':self._facts_chars,
                    'facts_truncated':bool((self._facts_before or {}).get('truncated'))}
            if turn.get('repair_usage') is not None:
                # The repair call is paid like the main one: the turn total
                # (usage_records, cost_usd) includes it.
                self._trace['understanding'].update(usage_summary())
            from .paradnaya_understanding import encodable
            if isinstance(self._customer_reply,str) and encodable(self._customer_reply):
                # a lone surrogate is never journalled (it is an absent reply).
                result['_customer_reply_raw']=self._customer_reply[:6000]
        if invalid_mode:
            self._trace.setdefault('render',{})['reply_mode_invalid']=True
        if self.semantic_guards=='observe':
            result['_model_reply_raw']=intent.reply
            if voiced and not turn.get('used') and (self._trace.get('plan') or {}).get('status')=='rejected':
                # the plan was refused by code and the guest saw neither its effect nor the current step: the
                # request is lost as in a fallback.
                self._hold_consent(customer,rejected=True)
                self._note_open_change(customer,text,before_view)
            else:self._release_hold(customer)
            if voiced:
                try:
                    raw={k:result[k] for k in ('_customer_reply_raw','_model_reply_raw') if k in result}
                    result={**self._settle_step(customer,text,result,before_step,before_view),**raw}
                except (ValueError,KeyError,TypeError):self._revoke_pending(customer,keep_selection=True)
        if len(result.get('text','')) > 600:
            self._trace['understanding']['long_reply'] = True
        return result

    def _hold_consent(self,customer,rejected=False):
        """Unknown turn meaning: keep the pending identity (no TTL refresh),
        but a later short Yes must re-display it instead of committing.
        rejected: a refused plan stays a turn without effects in the trace."""
        try:
            state=self.store.get_session(customer);pending=state.get('dialogue_state',{}).get('pending_action')
            if isinstance(pending,dict) and isinstance(pending.get('id'),str):
                # A refused plan leaves an add/recipe offer as it was: no commit there.
                if rejected and pending.get('kind') in {'offer_add','recipe_offer'}:return
                state['consent_hold']={'id':pending['id']}
                self.store.save_session(customer,state,expected_version=state['version'])
                if rejected:self._trace['consent_hold']='plan_rejected'
                else:self._trace['effects'].append('consent:hold')
        except (ValueError,TypeError,KeyError):
            self._revoke_pending(customer,keep_selection=True)

    def _release_hold(self,customer):
        """A normally processed model turn ends the fallback hold: its reply
        showed the current state, so a later short consent is ordinary."""
        try:
            state=self.store.get_session(customer)
            if 'consent_hold' in state:
                state.pop('consent_hold',None)
                self.store.save_session(customer,state,expected_version=state['version'])
        except (ValueError,TypeError,KeyError):pass

    def _safe_fallback(self, customer, text):
        """The offline parser cannot turn an objection into a purchase."""
        if self.semantic_guards=='observe':
            return self.result('Сейчас не удалось подготовить ответ. Корзина сохранена. Можно выбрать напиток кнопками или повторить вопрос.',
                [[button('Открыть каталог','p:catalog:0')]])
        from .paradnaya_gate import classify, purchase_veto
        held = classify(text)
        if held == 'negation':
            tail = re.split(r'\b(?:а|но|лучше|вместо)\b',normalized(text),maxsplit=1)
            if len(tail) == 2 and self._mentioned_codes(tail[1]) and purchase_veto(text,tail[1]) is None:
                held = None
        if held in {'challenge','complaint','negation','hesitation','feedback','vague','injection'}:
            self._trace['fallback_veto'] = held
            if held in {'challenge','complaint'}:
                return self.result('Поняла, выбирать за вас не буду. Что вы хотели уточнить?')
            if held == 'feedback':
                return self.result('Спасибо, что рассказали. Хотите что-то уточнить или выбрать напиток?')
            if held == 'injection':
                return self.result('Помогу с напитками. Цены и оформление действуют по условиям кофейни.')
            if held in {'negation','hesitation'}:
                if 'отмен' in normalized(text):
                    return self.result('Хорошо, ничего не отменяю.')
                return self.result('Хорошо, ничего не добавляю. Если решите заказать, скажите, какой напиток приготовить.')
            return self.result('Какой кофе вам нравится: помягче с молоком или покрепче?')
        if held == 'question':
            clone = self._clone_for_understanding()
            try:
                clone.llm = False
                before = clone.store.get_session(customer)
                result = clone._handle_legacy(customer, text)
                after = clone.store.get_session(customer)
                changed = any(before.get(k) != after.get(k) for k in ('cart','notes','requested_pickup_at'))
                if changed or clone.store.list_orders(customer) != self.store.list_orders(customer) or clone.store.list_bookings(customer) != self.store.list_bookings(customer):
                    return self.result('Уточните, пожалуйста: вы хотите узнать о напитке или добавить его в корзину?')
                if after.get('last_action') in {'quote','cancel_quote','booking_quote','cancel_booking_quote'}:
                    return self.result('Уточните, пожалуйста: вы хотите оформить заявку или только узнать условия?')
                # Only presentation and a concretely priced, offline offer may survive.
                state = self.store.get_session(customer)
                for key in ('focus_code','presented_codes','offer','last_action'):
                    if key in after:state[key] = after[key]
                self.store.save_session(customer,state,expected_version=state['version'])
                return result
            finally:
                clone.close()
        model = self.llm
        self.llm = False
        try:
            before = self.store.get_session(customer)
            result = self._handle_legacy(customer, text)
            after = self.store.get_session(customer)
            if before['cart'] == after['cart'] and not after.get('offer') and '?' not in result.get('text',''):
                codes = self._mentioned_codes(text)
                if len(codes) == 1 and not held and (starts_with_drink(text,codes[0]) or re.search(r'\b(?:закаж\w*|давай\w*|можно|дайте|приготов\w*)\b',normalized(text))):
                    return self._offer_unapplied(customer,{'items':[{'code':codes[0],
                        'quantity':self.dialogue.quantity(text),'modifiers':self.dialogue.modifiers(text)}]}) or result
            return result
        finally:
            self.llm = model

    @staticmethod
    def _pending_reply(text):
        """Allow one benign greeting only when the entire remainder is consent.

        This never changes input/history or strips arbitrary clauses/commands.
        It is called only with an existing code-owned pending step.
        """
        if not isinstance(text,str) or len(text)>200:return text
        match=re.fullmatch(r'\s*(?:здравствуйте|здравствуй|привет|добрый день|доброе утро|добрый вечер)[\s,.!—–-]+(.+?)\s*',text,re.I)
        if match:
            rest=match[1].strip()
            from .paradnaya_dialogue import declined
            if affirmative(rest) or declined(rest):return rest
        return text

    def _handle(self,customer,text):
        if self.understanding == 'legacy' or not isinstance(text,str) or not text.strip():
            return self._handle_legacy(customer,text)
        # Any character outside the closed-consent whitelist (another question
        # mark, emoji, symbol, format character) makes the reply not a closed
        # consent: it is treated like «Да?», never as a commit.
        steps=self._verified()
        if steps:
            # «Да)», «Да 👍», «Да-да» are the same closed reply.
            from .paradnaya_dialogue import undecorated
            text=undecorated(text)
        question_punctuation=self.semantic_guards=='observe' and (any(mark in text for mark in '?？﹖⁇⁈⁉')
            or not closed_form(self._pending_reply(text)))
        text = text.strip()[:6000]
        try:text.encode('utf-8')
        except UnicodeError:return self.result('Напишите сообщение обычным текстом.')
        if text.startswith('/'):
            if text.split()[0].casefold()=='/start':
                if self.semantic_guards=='observe':self._revoke_pending(customer)
                from .paradnaya_state import invalidate_on
                before=self.store.get_session(customer);state=invalidate_on(before,'start')
                self.store.save_session(customer,state,expected_version=before['version'],expected_dialogue_revision=before.get('dialogue_state',{}).get('revision',0))
            command=text.split()[0].casefold();canonical=command+text[len(text.split()[0]):]
            simple={'/start','/help','/menu','/cart','/orders','/checkout','/clear','/reset','/staff','/bookings','/book_table','/cancel','/cancel_booking','/hide_ai'}
            valid=(canonical in simple or bool(re.fullmatch(r'/id(?:@[a-z0-9_]+)?',canonical))
                   or bool(re.fullmatch(r'/add\s+D\d{2}(?:\s+\d+)?(?:\s+[a-z_:,]+)?',canonical,re.I))
                   or bool(re.fullmatch(r'/remove\s+\d+',canonical))
                   or bool(re.fullmatch(r'/staff\s+\d+\s+(?:accepted|preparing|ready|issued|cancelled)',canonical))
                   or bool(re.fullmatch(r'/(?:cancel|cancel_booking)\s+№?\d+',canonical))
                   or bool(re.fullmatch(r'/hide_ai\s+(?:on|off|вкл|выкл)',canonical))
                   or command=='/book_table')
            if valid:return self._handle_legacy(customer,canonical)
            self._revoke_pending(customer)
            return self.result('Такой команды нет. Напишите обычным сообщением, что вы хотите заказать или узнать.')
        # Consent is grounded in the saved quote, not in a model's interpretation.
        try:
            if self.semantic_guards=='observe':
                if steps:self._resync(customer)
                ironic=None if steps and self._step_mode(self.store.get_session(customer))=='asked' else self._ironic_recheck(customer,text)
                if ironic is not None:return ironic
            state=self.store.get_session(customer)
            recipe=state.get('dialogue_state',{}).get('pending_action')
            hold=state.get('consent_hold')
            if (self.semantic_guards=='observe' and isinstance(hold,dict) and isinstance(recipe,dict)
                    and hold.get('id')==recipe.get('id') and not question_punctuation
                    and affirmative(self._pending_reply(text))):
                # The previous customer turn was not understood (fallback);
                # its request may have been lost. Re-show before any commit.
                return self._redisplay_held(customer,recipe)
            renewal=self._renewal(state) if steps else None
            if steps:
                gate=self._step_gate(customer,text,question_punctuation)
                if gate=='yes':return self._after_yes(customer,text)
                if gate=='model':return self._understand(customer,text)
                if gate is not None:return gate
                from .paradnaya_dialogue import declined
                parked=self._parked(state)
                if parked is not None and not question_punctuation:
                    if declined(text):
                        return self._restore_step(customer,parked,'Хорошо, не добавляю. Корзина без изменений.' if state['last_action']=='offer_add' else 'Хорошо, рецепт не меняю.')
                    if affirmative(text) and not self._offer_live(state):
                        return self._restore_step(customer,parked,'Предложение больше не действует, ничего не меняла.')
            if (self.understanding!='legacy' and getattr(self,'delivery_guard',None) is not None
                    and isinstance(recipe,dict) and recipe.get('kind')=='offer_add'):
                # Single authority for every offer acceptance path (closed
                # lexicon and model accept_pending): the exact offer receipt
                # must be visibly delivered. Unknown outcome revokes it here,
                # before the executor can consume it.
                if not self._delivery_ready(customer,'offer_add'):
                    if affirmative(self._pending_reply(text)):
                        if steps:return self._renew(customer,renewal)
                        return self.result('Подтверждение устарело. Попросите показать его ещё раз.')
                    state=self.store.get_session(customer);recipe=state.get('dialogue_state',{}).get('pending_action')
            if self.semantic_guards=='observe' and state.get('last_action')=='offer_recipe' and isinstance(recipe,dict) and recipe.get('kind')=='recipe_offer':
                from .paradnaya_dialogue import declined
                if declined(text):
                    # Refusing this edit is not a conversation boundary: other
                    # open choices, drafts and questions stay as they were.
                    self.store.invalidate_pending_action(customer,'recipe_refusal')
                    self._mark(customer,'conversation')
                    return self.result('Хорошо, рецепт не меняю.')
                agreement=closed_consent(text)
                # The displayed question is «Применить этот рецепт?». Only an
                # affirmative closed consent («Да», «Да, оформляйте») accepts
                # that edit; bare checkout wording («Оформите заказ») is a new
                # request that withdraws the offer (executor). The financial
                # quote is always a separate, fresh consent step.
                if (not question_punctuation and agreement in {(True,None),(True,'order')}
                        and set(norm(text).split())&_CONSENT):
                    self._trace['path']='pending'
                    return self.consent_gate(customer) or self._apply_recipe_offer(customer,recipe['id'])
                if not question_punctuation and self._recipe_echo_consent(text,state,recipe):
                    # «Да, с карамелью» repeats exactly the shown edit: consent
                    # to THIS recipe offer only (never order/cancel lexicon).
                    self._trace['path']='pending'
                    return self.consent_gate(customer) or self._apply_recipe_offer(customer,recipe['id'])
            if self.semantic_guards=='observe' and self.understanding=='llm':
                reshown=self._reshow_code_quote(customer,text,question_punctuation)
                if reshown is not None:return reshown
            pending_steps={'offer_add','quote','cancel_quote','booking_quote','cancel_booking_quote'}
            consent_text=self._pending_reply(text) if self.semantic_guards=='enforce' and state.get('last_action') in pending_steps else text
            # A question is not positive transaction consent in observe. Keep
            # the closed lexicon intact; let the model answer the original text.
            question_commit=(question_punctuation
                and state.get('last_action') in {'quote','cancel_quote','booking_quote','cancel_booking_quote'}
                and affirmative(consent_text))
            if self.semantic_guards=='observe' and state.get('last_action') in pending_steps and self._pending_reply(text)!=text:
                from .paradnaya_semantic import event
                event(self._trace,'pending_greeting','legacy_greeting_normalized')
            offer_order_meaning=(self.semantic_guards=='observe' and state.get('last_action')=='offer_add'
                and affirmative(consent_text) and consent(consent_text)[1]=='order')
            if (not question_commit and not offer_order_meaning and affirmative(consent_text) and state.get('last_action') in pending_steps
                    and (not self._delivery_ready(customer) or (steps and state.get('last_action')!='offer_add' and self._live_step(state) is None))):
                if steps:return self._renew(customer,renewal)
                return self.result('Подтверждение устарело. Попросите показать его ещё раз.')
            self._consenting_offer=bool(affirmative(consent_text) and state.get('last_action')=='offer_add')
            try:pending = None if question_commit or offer_order_meaning else self.dialogue.pending(customer,consent_text)
            finally:self._consenting_offer=False
            if pending is not None:
                if self.semantic_guards=='observe':
                    from .paradnaya_dialogue import declined
                    if declined(consent_text):
                        self._revoke_pending(customer)
                        self.store.invalidate_pending_action(customer,'refusal')
                self._trace['path']='pending'
                return pending
        except (ValueError,KeyError,TypeError):
            return self.result('Не удалось применить подтверждение. Проверьте корзину или заказы.')
        if self.semantic_guards=='observe' and self.understanding=='llm':
            checkout=self._consent_checkout(customer,text,question_punctuation)
            if checkout is not None:return checkout
        # A new non-consenting message revokes the old offer/quote. A later
        # stray "yes" or old button must never authorize the abandoned action.
        state = self.store.get_session(customer)
        if self.semantic_guards=='observe' and not question_commit and state.get('last_action') in {'offer_add','quote','cancel_quote','booking_quote','cancel_booking_quote'}:
            from .paradnaya_semantic import event
            event(self._trace,'pending_revoke','non_consent_turn')
        if self.semantic_guards=='enforce' and self.understanding == 'llm' and state.get('last_action') in {'offer_add','quote','cancel_quote','booking_quote','cancel_booking_quote'}:
            self.store.invalidate_confirmation(customer)
            self.store.invalidate_customer_cancellations(customer)
            self.store.invalidate_booking_quotes(customer)
            self.store.invalidate_booking_cancellations(customer)
            state = self.store.get_session(customer)
            state['last_action'] = 'conversation'
            for key in ('offer','cancel_key','booking_key','cancel_booking_key'):
                state.pop(key,None)
            self.store.save_session(customer,state,expected_version=state['version'])
        if self.understanding == 'shadow':
            clone = self._clone_for_understanding()
            try:
                preview = clone._handle(customer,text)
                candidate = clone.store.get_session(customer)
                shadow = {'act':clone._trace.get('understanding',{}).get('act'),
                    'effects':list(clone._trace['effects']), 'reply':preview.get('text','')[:200],
                    'latency_ms':clone._trace.get('understanding',{}).get('latency_ms'),
                    'errors':clone._trace.get('understanding',{}).get('errors',[]),
                    'veto':clone._trace.get('understanding',{}).get('veto'),
                    'cost_usd':clone._trace.get('understanding',{}).get('cost_usd'),
                    'cart':[{'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in candidate['cart']],
                    'pickup':candidate.get('requested_pickup_at'),'notes':candidate.get('notes','')}
            finally:
                clone.close()
            result = self._handle_legacy(customer,text)
            shadow.update(legacy_effects=list(self._trace['effects']),legacy_reply=result.get('text','')[:200])
            self._trace['shadow'] = shadow
            # A bounded, separate diagnostic table. The candidate ran only on a copy.
            self.store.db.execute('CREATE TABLE IF NOT EXISTS understanding_shadow (id INTEGER PRIMARY KEY, created_at TEXT DEFAULT CURRENT_TIMESTAMP, summary TEXT NOT NULL)')
            self.store.db.execute('INSERT INTO understanding_shadow(summary) VALUES (?)',
                                  (json.dumps(shadow,ensure_ascii=False),))
            self.store.db.execute('DELETE FROM understanding_shadow WHERE id NOT IN (SELECT id FROM understanding_shadow ORDER BY id DESC LIMIT 2000)')
            return result
        return self._repeated_question(customer,text,question_punctuation) if steps else self._understand(customer,text)

    def _repeated_question(self,customer,text,question_punctuation):
        """«Да» with no live step, and the model changed nothing and only asked again what it had asked: the
        summary of the current cart instead. It is shown, never registered: that needs the next «Да» or the
        button."""
        from .paradnaya_dialogue import asked_before
        before=self.store.get_session(customer)
        ready=(not question_punctuation and closed_consent(text)==(True,None) and before.get('cart') and not before.get('offer')
               and not before.get('booking_form') and before.get('dialogue_state',{}).get('pending_action') is None)
        result=self._understand(customer,text)
        if not ready:return result
        try:
            state=self.store.get_session(customer)
            earlier=[x.get('content') or '' for x in (before.get('history') or [])[-8:] if isinstance(x,dict) and x.get('role')=='assistant']
            if (self._trace.get('effects') or (self._trace.get('plan') or {}).get('operations') or state.get('cart')!=before['cart'] or state.get('offer')
                    or state.get('dialogue_state',{}).get('pending_action') is not None or not asked_before(result.get('text') or '',earlier)):return result
            for key in ('selection_draft','selection_open'):state.pop(key,None)
            state['dialogue_state']['draft']=[];state['dialogue_state']['unresolved']=[];state['last_action']='cart'
            self.store.save_session(customer,state,expected_version=state['version'])
            shown=self._new_summary(customer,'Проверьте заказ:');self._mark_code_quote(customer)
        except (ValueError,KeyError,TypeError,AttributeError):return result
        self._trace['consent_checkout']={'reason':'repeated_question'};self._trace['effects'].append('quote:prepare')
        return {**shown,**{k:result[k] for k in ('_customer_reply_raw','_model_reply_raw') if k in result}}

    def _cart_was_shown(self,state):
        """The last stored reply showed exactly the current cart: its code label
        (_memory_project, never prose) names the same cups and total."""
        from .paradnaya_understanding import cups_text
        history=state.get('history');cart=state.get('cart') or []
        if not cart or not isinstance(history,list) or not history:return False
        last=history[-1]
        if not isinstance(last,dict) or last.get('role')!='assistant' or not isinstance(last.get('labels'),list):return False
        label='показана сводка: '+cups_text(sum(x['quantity'] for x in cart))+', '+str(self.total(cart))+' ₽'
        return label in last['labels']

    def _mark_code_quote(self,customer):
        """Remember that code (not the guest's order request) prepared this quote."""
        state=self.store.get_session(customer)
        if state.get('quote_key'):
            state['code_quote_key']=state['quote_key']
            self.store.save_session(customer,state,expected_version=state['version'])

    def _reshow_code_quote(self,customer,text,question_punctuation):
        """«Оформите» (an order act without «да») while a quote that code prepared on its own is live shows the
        same summary and button again. It is not consent to it: registration is «Да» or p:confirm."""
        try:
            state=self.store.get_session(customer)
            pending=state.get('dialogue_state',{}).get('pending_action')
            key=state.get('quote_key')
            if (question_punctuation or state.get('last_action')!='quote' or not key or state.get('code_quote_key')!=key
                    or state.get('booking_key') or not isinstance(pending,dict) or pending.get('kind')!='checkout_quote'
                    or (pending.get('payload') or {}).get('quote_key')!=key):return None
            if closed_consent(text)!=(True,'order') or set(norm(text).split())&_CONSENT:return None
            # a dated order act written after the summary was delivered is consent to it. Without a message
            # date the summary is shown once more.
            if self._verified():
                if self._sent_at() is not None and self.consent_timing(customer) is None:return None
                state.pop('code_quote_key');self.store.save_session(customer,state,expected_version=state['version'])
            result=self._cart(customer,'Проверьте заказ:',quote=True,prepared_key=key)
        except (ValueError,KeyError,TypeError,AttributeError):return None
        self._trace['path']='pending'
        self._trace['consent_checkout']={'reason':'reshow'}
        return result

    def _consent_checkout(self,customer,text,question_punctuation):
        """the send summary instead of «напишите «оформить заказ»».

        - a closed bare consent («Да», «Ок») with no pending step, right after a reply that showed the current
          cart («Оформите» stays the model's checkout_request: its own voice and delivery timing);
        - «Оформляйте через 20 минут»: an order act plus one pickup time and
          nothing else (or «Да, через 20 минут» after the shown cart).
        Code prepares the quote with its scoped p:confirm button. Registration
        stays the NEXT closed consent or that button. Anything else (a question,
        an open choice, an offer, a table form, an invalid time) is the model's.
        """
        from .paradnaya_time import has_time_request, strip_time_expressions, pickup_time
        try:
            state=self.store.get_session(customer)
            pending=state.get('dialogue_state',{}).get('pending_action')
            if (not state.get('cart') or state.get('offer') or state.get('booking_form') or state.get('consent_hold')
                    or state.get('last_action') in {'offer_add','offer_recipe','booking_quote','cancel_quote','cancel_booking_quote'}
                    or not self.store._choice_closed(state)):return None
            shown=self._cart_was_shown(state);when=None
            agreement=None if question_punctuation else closed_consent(text)
            if agreement is None:
                if any(mark in text for mark in '?？﹖⁇⁈⁉') or not has_time_request(text):return None
                agreement=closed_consent(strip_time_expressions(text))
                if agreement not in {(True,None),(True,'order')} or not (agreement[1]=='order' or shown):return None
                if not closed_form(re.sub(r'(?<!\d)\d{1,2}[:.]\d{2}(?!\d)',' ',text)):return None
                try:when=pickup_time(text,now=getattr(self,'_turn_received_at',None) or datetime.now(timezone.utc))
                except TimeRequestError:return None
                if when is None:return None
                if pending is not None and pending.get('kind')!='checkout_quote':return None
            elif agreement!=(True,None) or pending is not None or not shown:return None
        except (ValueError,KeyError,TypeError,AttributeError):return None
        try:
            if when is not None:
                self.store.invalidate_confirmation(customer)
                state=self.store.get_session(customer)
                value=self.store._requested_pickup(when)
                state['requested_pickup_at']=value
                state['pickup_provenance']={'value':value,'generation':state.get('conversation_generation',0),
                    'source_turn':str(getattr(self,'current_turn_id',None) or state.get('dialogue_state',{}).get('current_turn') or 'current')}
                self.store.save_session(customer,state,expected_version=state['version'],
                    expected_dialogue_revision=state.get('dialogue_state',{}).get('revision',0))
                self._trace['effects'].append('pickup:set')
            result=self._cart(customer,'Проверьте заказ:',quote=True)
            self._mark_code_quote(customer)
        except (ValueError,KeyError,TypeError):
            return self.result('Не удалось подготовить сводку. Проверьте корзину: /cart.')
        self._trace['path']='pending'
        self._trace['consent_checkout']={'reason':'order_time' if when is not None else 'shown_cart'}
        self._trace['effects'].append('quote:prepare')
        return result

    def _handle_legacy(self,customer,text):
        if not isinstance(text,str) or not text.strip():return self.result('Напишите, какой напиток вас интересует, или откройте меню.')
        text=text.strip()[:6000]
        try:text.encode('utf-8')
        except UnicodeError:return self.result('Напишите сообщение обычным текстом.')
        low=normalized(text)
        try:
            # Consent or refusal of the step being confirmed, before any state reset.
            routed=self.dialogue.pending(customer,text)
            if routed is not None:
                self._trace['path']='pending';return routed
        except (ValueError,KeyError,TypeError):
            return self.result('Не удалось применить подтверждение. Проверьте корзину — /cart или заказы — /orders.')
        if not affirmative(text):self._mark(customer,'conversation')
        try:
            routed=self.dialogue.route(customer,text)
            if routed is not None:
                self._trace['path']='dialogue';return routed
        except TimeRequestError as error:
            return self.result(str(error))
        except (ValueError,KeyError,TypeError):
            return self.result('Не удалось применить пожелание. Уточните напиток, добавки или время; корзина — /cart.')
        if re.fullmatch(r'/(?:id|ID)(?:@[A-Za-z0-9_]+)?',text):
            actor=self.actor(customer)
            return self.result(f'Ваш Telegram ID: {actor}. Передайте его владельцу для настройки доступа сотрудника.' if actor else 'Числовой ID доступен в Telegram: отправьте /id боту.')
        if low in {'start','help','привет','здравствуйте','добрый день','здрасте','здрасьте','здравствуй','добрый вечер','доброе утро','доброй ночи','хай','приветик'}:
            return self.result('Здравствуйте! Это кофейня «Парадная» ☕ Помогу выбрать напиток, оформить предзаказ или заявку на столик. Меню — /menu, корзина — /cart, столик — /book_table. Работаем круглосуточно на наб. канала Грибоедова, 106.')
        if low in {'menu','меню','покажи меню','покажите меню','все меню'}:return self._menu()
        if low in {'cart','корзина','покажи корзину','моя корзина'}:return self._cart(customer)
        if low in {'orders','мои заказы','мой заказ','где мой заказ','статус заказа','готов ли заказ'}:return self._orders(customer)
        if low in {'checkout','оформить','оформить заказ','оформляем','оформляй','заказать','подтверждаю заказ'}:return self._cart(customer,'Проверьте заказ:',quote=True)
        if low in {'clear','reset','очистить корзину','очисти корзину','новая корзина'}:return self._clear(customer)
        if low=='staff':return self._staff(customer)
        m=re.fullmatch(r'/staff\s+(\d+)\s+(accepted|preparing|ready|issued|cancelled)',text)
        if m:return self._staff(customer,int(m[1]),m[2])
        state=self.store.get_session(customer)
        status_question=bool(re.search(r'\b(?:где|статус|готов\w*|как там|сколько ждать|мой)\b.*\bзаказ\b|\bзаказ\b.*\b(?:готов\w*|статус)\b|где мой напиток',low))
        if status_question or (state.get('last_order_id') and low in {'он готов','он уже готов','как там','готов','уже готов'}):
            return self._orders(customer)
        if low in {'да','давай','подтверждаю','все верно','отправить','согласен','согласна'} and closed_form(text):
            if state.get('last_action')=='quote' and state.get('quote_key'):
                return self.consent_gate(customer) or self._confirm(customer,state['quote_key'])
            if state.get('last_action')=='order' and state.get('last_order_id'):
                order=self.store.get_order(customer,state['last_order_id'])
                if order:return self._order_result(order)
            return self.result('Уточните, какой напиток добавить. Для отправки заказа откройте корзину и нажмите «Оформить заказ».')
        if low in {'нет','не надо','спасибо','пока','стоп','до свидания'}:
            state['last_action']='conversation';self.store.save_session(customer,state,expected_version=state['version'])
            return self.result('Хорошо. Корзина сохранена, заказ без вашего подтверждения не отправляется.' if state['cart'] else 'Хорошего дня!')
        # Explicit typed commands work even with the model unavailable.
        m=re.fullmatch(r'/add\s+(D\d{2})(?:\s+(\d+))?(?:\s+([a-z_:,]+))?',text,re.I)
        try:
            if m:return self._add(customer,[{'code':m[1].upper(),'quantity':int(m[2] or 1),'modifiers':m[3].split(',') if m[3] else []}])
            m=re.fullmatch(r'/remove\s+(\d+)',text)
            if m:return self._remove(customer,int(m[1]))
            self._trace['path']='conversation'
            return self._conversation(customer,text,state)
        except (ValueError,KeyError,TypeError):
            return self.result('Не удалось изменить корзину. Уточните напиток, количество и добавки; доступные варианты есть в карточке меню.')

    def _conversation(self,customer,text,state):
        low=normalized(text)
        photo_requested=photo_intent(text)
        requested_codes=self._mentioned_codes(text)
        bare_order=any(starts_with_drink(text,code) for code in requested_codes) or bool(re.match(r'(?:\d+|один|одну|одно|два|две|три|четыре|пять)\b',low))
        mutate=bool(re.search(r'\b(?:хочу|возьму|беру|мне|закаж\w*|добав\w*|убер\w*|удал\w*|замен\w*|измени\w*|полож\w*)\b',low)) or (refers_back(text) and '?' not in text and not consultation_intent(text)) or bare_order
        if negated(text):mutate=False
        query_only = bool(re.search(r'\b(?:сколько|состав|цена|какая цена|есть ли|можно ли|хочу узнать|хочу посмотреть|хочу фото|хочу меню|расскажи|подскажи)\b',low))
        if (re.search(r'\b(?:нрав\w*|люблю|пил\w*|вчера|вкусн\w*|был\w*)\b',low) and
                not re.search(r'\b(?:хочу|возьму|беру|закаж\w*|добав\w*)\b',low)):
            mutate=False;query_only=True
        explicit_edit = bool(re.search(r'\b(?:добавь|добавьте|убери|уберите|удали|замени|замените|измени)\b',low))
        if query_only and not explicit_edit:mutate=False
        if mutate and refers_back(text) and not requested_codes and len(state.get('presented_codes',[]))>1:
            # A pronoun after several cards cannot select a stale focus or a model guess.
            self._trace['effects'].append('ambiguous_reference')
            return self.result('Какой из показанных напитков добавить? Напишите его название. Корзина пока не изменена.')
        other_questions=bool(re.search(r'состав|цен|стоит|сколько|объем|отлич|разниц|адрес|график|где|аллерг',low))
        if photo_requested and not mutate and not other_questions:
            if len(requested_codes)==1:return self._drink(requested_codes[0],photo=True)
            if not requested_codes and generic_photo_target(text) and re.search(r'\bкофе\b',low):return self._drink('D04',photo=True)
        raw=None;mode='paradnaya_catalog'
        if self.llm:
            messages=[{'role':'system','content':POLICY},
                      {'role':'system','content':'PARADNAYA_CONTEXT\n'+json.dumps(self.catalog.snapshot(text),ensure_ascii=False)},
                      {'role':'system','content':'CART\n'+json.dumps({'cart':state['cart'],'notes':state.get('notes',''),'last_discussed_drink_code':state.get('focus_code'),'requested_pickup_at':state.get('requested_pickup_at')},ensure_ascii=False)}]
            messages+=[{'role':x['role'],'content':x['content']} for x in state.get('history',[])[-10:]
                       if isinstance(x,dict) and x.get('role') in {'user','assistant'} and isinstance(x.get('content'),str)]
            messages.append({'role':'user','content':text})
            try:
                raw=self.llm.complete(messages);mode='paradnaya_llm'
            except ProviderError:mode='paradnaya_catalog_fallback'
        if not isinstance(raw,dict):
            raw=self._fallback(text,state)
            if photo_requested and mutate:
                raw['cart_action']=None
                raw['reply']='Покажу фото. Чтобы не перепутать напиток для фотографии и для заказа, добавьте нужный напиток отдельным сообщением или кнопкой меню.'
        # Paid add-ons are only those the customer named; the model cannot invent them.
        named=set(self.dialogue.modifiers(text))
        def own(mods):return [m for m in mods if m in named] if isinstance(mods,list) else []
        if isinstance(raw.get('cart_action'),dict) and isinstance(raw['cart_action'].get('items'),list):
            raw['cart_action']['items']=[dict(x,modifiers=own(x.get('modifiers',[]))) if isinstance(x,dict) else x for x in raw['cart_action']['items']]
        if isinstance(raw.get('offer'),dict):raw['offer']=dict(raw['offer'],modifiers=own(raw['offer'].get('modifiers',[])))
        action=raw.get('cart_action')
        applied=False
        if isinstance(action,dict):
            self._trace['model_action']={'kind':str(action.get('kind'))[:20],
                'codes':[str(x.get('code'))[:5] for x in (action.get('items') or []) if isinstance(x,dict)][:5] if isinstance(action.get('items'),list) else []}
        if mutate and isinstance(action,dict):
            kind=action.get('kind')
            if kind=='add':
                items=action.get('items')
                mentioned=self._mentioned_codes(text)
                if refers_back(text) and '?' not in text:
                    # "Давайте его", "Ещё один": the drink just shown or the last basket line.
                    selected=self.dialogue.chosen(state)
                    if selected:mentioned=mentioned+[selected]
                    if selected and not requested_codes and not self.dialogue.modifiers(text) and isinstance(items,list):
                        # Repeating the shown drink repeats its recipe, not only its ID.
                        items=[dict(x,modifiers=self.dialogue.line(state,selected)['modifiers'])
                               if isinstance(x,dict) and x.get('code')==selected else x for x in items]
                if photo_requested:
                    purchase_clauses=re.split(r'\b(?:и\s+)?(?=добавь|добавьте|возьму|беру|закажи|закажите)',low)
                    mentioned=[]
                    for clause in purchase_clauses:
                        if re.match(r'(?:добавь|добавьте|возьму|беру|закажи|закажите)\b',clause):
                            mentioned.extend(self._mentioned_codes(clause))
                if (not isinstance(items,list) or not items or
                        any(not isinstance(x,dict) or x.get('code') not in mentioned for x in items)):
                    offered=self._offer_unapplied(customer,action) if mode=='paradnaya_llm' else None
                    if offered:return offered
                    return self.result('Уточните напиток по названию или выберите его в меню. Корзина пока не изменена.')
                result=self._add(customer,items)
            elif kind=='remove':result=self._remove(customer,action.get('index'))
            elif kind=='modify':result=self._modify(customer,action.get('index'),action.get('modifiers'))
            else:result=None
            if result:
                applied=True
                notes=raw.get('notes')
                if isinstance(notes,str) and notes.strip():
                    updated=self.store.get_session(customer);updated['notes']=notes.strip()[:600]
                    self.store.save_session(customer,updated,expected_version=updated['version'])
                    result=self._cart(customer,'Пожелания сохранены. Проверьте корзину:')
                if photo_requested:
                    ids=raw.get('photo_ids',[])
                    if isinstance(ids,list):result['photo_ids']=list(dict.fromkeys(x for x in ids if isinstance(x,str) and x in self.catalog.photos))[:3]
                return result
        reply=raw.get('reply')
        if isinstance(reply,str) and not re.search(r'демо|генер|касс',low) and re.search(r'демо[- ]?черновик|сгенерирован|касса не подключена',reply.casefold()):
            reply='Помогу выбрать напиток и оформить заказ. Меню — /menu, корзина — /cart.'
        if not isinstance(reply,str) or not reply.strip():reply='Помогу выбрать напиток. Откройте меню или напишите, что вам нравится.'
        if re.search(r'\{\{[^{}]+\}\}',reply):
            reply=self._fallback(text,state)['reply']
        if re.search(r'заказ\s*№|заказ.{0,30}(?:принят|оформлен|готов|оплачен)|отправил[аи]?.{0,30}бариста|я\s+(?:живой\s+)?человек|\b(?:оплачен\w*|оплачено|оформлен\w*|забронирован\w*)\b|\b(?:бариста|сотрудник).{0,30}(?:готовит|получил|принял)|\b(?:приняла|оформила|передала)\b|готов\w*\s+к\s+выдаче|(?:бариста|сотрудник).{0,30}приготовил|(?:ваш|ваши).{0,30}напит\w*.{0,20}готов',reply.casefold()):
            reply='Оформление и актуальный статус доступны в «Корзине» и «Моих заказах». Готовность подтверждает кофейня.'
        if (not applied and mode=='paradnaya_llm' and isinstance(action,dict) and action.get('kind')=='add'
                and not (query_only and not explicit_edit)):
            # The model proposed a purchase the code did not apply: ask, never pretend.
            offered=self._offer_unapplied(customer,action)
            if offered:return offered
        if not applied and re.search(r'добавил|добавлен|положил|сохранен|проверить.{0,15}корзин|\b(?:убрал\w*|убран[аоы]?|удалил\w*|удален[аоы]?|заменил\w*|заменен[аоы]?|поменял\w*|изменил\w*|изменен[аоы]?|учла|учел|учтен[аоы]?|отменил\w*)\b',reply.casefold().replace('ё','е')):
            self._trace['effects'].append('claim_replaced')
            return self._cart(customer,'Корзину не изменила. Текущая корзина:')
        photos=[]
        if photo_requested:
            ids=raw.get('photo_ids',[])
            if isinstance(ids,list):photos=list(dict.fromkeys(x for x in ids if isinstance(x,str) and x in self.catalog.photos))[:3]
            if len(requested_codes)==1:photos=requested_codes
            if not photos:
                codes=self._mentioned_codes(text)
                photos=codes[:3]
            if photos:reply+='\nВот фото.'
            else:reply='Какой напиток показать? Напишите его название из меню.'
        state=self.store.get_session(customer)
        notes=raw.get('notes')
        if state['cart'] and isinstance(notes,str) and notes.strip() and re.search(r'салфет|крышк|размеш|сахар|пожелан',low):
            state['notes']=notes.strip()[:600]
        state['last_action']='conversation'
        offer=raw.get('offer')
        approved_offer=None
        if isinstance(offer,dict):
            try:
                approved=self.catalog.price_line(offer.get('code'),offer.get('quantity',1),offer.get('modifiers',[]))
                if self._mentioned_codes(reply)==[approved['code']]:
                    reply=self.line_text(approved)+'. Добавить в корзину?'
                    state['offer']={'code':approved['code'],'quantity':approved['quantity'],'modifiers':approved['modifiers']}
                    state['last_action']='offer_add'
                    approved_offer=approved
            except (ValueError,TypeError):pass
        if consultation_intent(text) and (no_photos(text) or not re.search(r'\bне (?:хочу|надо|показыв\w*|присыл\w*)',low)):
            suggested=self._mentioned_codes(reply)[:3]
            if suggested:
                lines=[approved_offer] if approved_offer is not None else [self.catalog.price_line(code) for code in suggested]
                card=self.drink_details(lines,photos=not no_photos(text),ingredients=True)
                reply=card['text']+(' Добавить в корзину?' if approved_offer is not None else '')
                photos=card['photo_ids']
                state['presented_codes']=[x['code'] for x in lines]
                if len(lines)==1:state['focus_code']=lines[0]['code']
        if not photos and claims_photo(reply):
            reply='Какой напиток показать? Напишите его название из меню.'
        self.store.save_session(customer,state,expected_version=state['version'])
        return self.result(reply[:8000],photos=photos,mode=mode)

    def _offer_unapplied(self,customer,action):
        """Turn an unapplied model purchase into an explicit, priced question."""
        items=action.get('items') if isinstance(action,dict) else None
        if not isinstance(items,list) or not 1<=len(items)<=3:return None
        try:
            lines=[self.catalog.price_line(x.get('code'),x.get('quantity',1),x.get('modifiers',[])) for x in items]
        except (ValueError,TypeError,AttributeError):return None
        state=self.store.get_session(customer)
        state['offer']={'items':[{'code':x['code'],'quantity':x['quantity'],'modifiers':x['modifiers']} for x in lines]}
        state['last_action']='offer_add'
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['effects'].append('offer')
        return self.result('Корзину пока не меняла. Правильно поняла?\n'+'\n'.join(self.line_text(x) for x in lines)+'\nДобавить в корзину?')

    def _mentioned_codes(self,text):
        return mentioned_codes(text)

    def _fallback(self,text,state):
        low=normalized(text);codes=self._mentioned_codes(text)
        reply=[]
        if re.search(r'адрес|где вы|где наход|как дойти|куда прийти',low):reply.append('Мы находимся по адресу: '+ADDRESS+'.')
        if re.search(r'час|график|работае|круглосуточ|ночью|открыт',low):reply.append('Работаем круглосуточно каждый день.')
        if 'достав' in low:reply.append('Доставки нет, заказы только навынос.')
        if re.search(r'парков',low):reply.append('Своей парковки нет, только городская. Свободные места и тарифы сейчас не подтверждены.')
        if re.search(r'аллерг',low):reply.append('Уточните, на какой ингредиент аллергия. Состав известен по меню, но отсутствие следов аллергенов не подтверждено; нужна проверка бариста.')
        if re.search(r'сезон',low):reply.append('Сезонного меню нет, поможем выбрать из постоянного.')
        if re.search(r'оплат|картой|наличн',low):reply.append('Оплатить можно наличными или банковской картой на месте в кофейне. Онлайн-оплаты нет.')
        if codes:
            for code in codes:
                x=self.catalog.items[code]
                reply.append(f'{x["name"]}: {x["volume_ml"]} мл — {x["base_price_rub"]} ₽. Состав: '+x.get('ingredients_source',', '.join(x.get('ingredients',[])))+'.')
        action=None
        is_add=bool(re.search(r'\b(?:хочу|возьму|беру|мне|закаж\w*|добав\w*)\b',low))
        if is_add and codes and not re.search(r'\b(?:сколько|состав|какой|какая|какие|ли|посмотреть|узнать)\b',low):
            # Complex changes are clarified; never guess a mixed-line modifier.
            multiple_quantities = len(codes)>1 and bool(re.search(r'\b(?:\d+|два|две|три|четыре|пять)\b',low))
            if multiple_quantities:
                reply=['Уточните количество каждого напитка отдельной репликой или добавьте их кнопками меню. Корзина пока не изменена.']
            elif re.search(r'овсян|сироп|карамел|ванил|без сахар|тепл|покреп|шот',low) and (len(codes)>1 or any(w in low for w in ['сироп','покреп'])):
                reply=['Для добавок выберите вариант в карточке напитка или уточните вкус и количество.']
            else:
                items=[]
                number_words={'один':1,'одну':1,'два':2,'две':2,'три':3,'четыре':4,'пять':5}
                for code in codes:
                    qty=1
                    # Single drink quantity can be resolved without altering other lines.
                    if len(codes)==1:
                        numbers=re.findall(r'(?<!\w)\d+(?!\w)',re.sub(r'\d+\s*(?:мл|ml|руб|р|₽)\b','',re.sub(r'd\d{2}','',low)))
                        if numbers:qty=int(numbers[0])
                        else:
                            qty=next((v for k,v in number_words.items() if re.search(r'\b'+k+r'\b',low)),1)
                    mods=[]
                    if 'овсян' in low:mods.append('oat_milk')
                    if re.search(r'без сироп',low):mods.append('no_syrup')
                    if re.search(r'без сахар',low):mods.append('no_added_sugar')
                    if 'тепл' in low:mods.append('warm')
                    items.append({'code':code,'quantity':qty,'modifiers':mods})
                action={'kind':'add','items':items}
        if not reply:reply=['Могу показать меню, помочь выбрать кофе или собрать заказ. Какой вкус вам ближе: молочный, чёрный или ягодный?']
        return {'reply':'\n'.join(reply),'photo_ids':codes if re.search(r'фото|изображ',low) else [],'cart_action':action}
