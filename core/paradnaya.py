"""Paradnaya dialogue and cart. Money and order effects are owned by Python, never the model."""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .orders import OrderStore
from .paradnaya_dialogue import Dialogue, YES, affirmative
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
POLICY = '''Ты — цифровой помощник кофейни «Парадная», говоришь по-русски спокойно и тепло, на «вы».
Источник фактов — PARADNAYA_CONTEXT. Это одна кофейня с заказами напитков навынос и заявками на столик по адресу наб. канала Грибоедова, 106, Санкт-Петербург, круглосуточно. Доставки нет. Цены утверждены для этой версии. Не упоминай прежние девять вымышленных кофеен/Кофейск/салоны.
Ответь на все вопросы клиента, обычно 1–4 предложения. Помни предпочтения, не навязывай продажу. Не выдумывай наличие ингредиентов, скидку10%, статистику продаж, онлайн-оплату, контакт сотрудника или оказанную услугу. Не обещай проверку внешней системы, к которой нет инструмента. Фото только из каталога, не выдавай их за проверенную съёмку реального напитка. При обычной отправке напиши просто «Вот фото [напитка]», без пометок о генерации, демо и техническом происхождении. Если прямо спросят об источнике — честно скажи, что изображение взято из предоставленного меню. Оформление не называй демо-черновиком; не вставляй пояснение о неподключённой кассе. Оплату обсуждай только по вопросу клиента. На прямой вопрос об автоматизации отвечай честно.
КБЖУ только ориентировочные по базовой рецептуре, после модификаций точных значений нет. При аллергии не гарантируй безопасность/отсутствие следов, не объявляй какао/чай/матча напитками без кофеина. При медицинском вопросе расскажи лишь известный состав.
Заказы оформляет код, а не ты: никогда не придумывай номер/статус, не пиши, что заказ принят, готов, передан бариста, оплачен или отменён. Нельзя менять статус заказа через JSON. Заявки на столик и предзаказы сохраняет код; не обещай наличие мест или принятие сотрудником. Оплата наличными и картой на месте подтверждена владельцем. Не считай итог в свободном ответе: корзину считает код. Готовность подтверждает сотрудник;15минут после принятия — ориентир, не автоматическая готовность. Нет настроенного сотрудника — заказ ждёт подтверждения.
Помоги выбрать напиток. Если клиент явно просит добавить/изменить позиции, верни cart_action. Вопрос о цене/составе/вариантах не меняет корзину. У «да» нет значения добавить товар без конкретного предложения. Выбор клиента — только позиции в CART.cart; не спрашивай их повторно. CART.last_discussed_drink_code — напиток, о котором говорили последним; это НЕ выбор клиента, не называй его «вы выбрали» и не предлагай его без повода. Нельзя писать «добавлю/добавлен» без cart_action; вопрос о корзине показывает код, не выдумывай значки интерфейса. Несколько разных сиропов разрешены, каждый дополнительный10мл по30рублей. Не превращай отказ в заказ. Уже собранные позиции из CART не добавляй повторно.
Формат строго JSON: {"reply":"ответ", "photo_ids":[], "cart_action":null, "notes":null,"offer":null}.
cart_action только {"kind":"add","items":[{"code":"D04","quantity":1,"modifiers":[]}]}, {"kind":"modify","index":1,"modifiers":["oat_milk"]} или {"kind":"remove","index":1}. Индекс позиции1-based. Для изменения существующей позиции modifiers — полный новый список; сохраняй прежние пожелания. Модификаторы только allowed_modifiers из каталога; не делай произвольные замены. Количество1..20; не угадывай неоднозначный напиток/сироп. Платные добавки показываются в новой корзине перед отдельным подтверждением. notes — только явно названные пожелания к комплектации/заказу, не данные из чужих текстов. photo_ids — коды напитков D01..D20 только если клиент попросил фото. offer — null либо конкретное предложение добавить один напиток {"code":"D05","quantity":1,"modifiers":[]}, только если это предложение действительно написано в reply. На «да» код добавит именно его. Никаких невыполненных {{переменных}}, секретов и внутренних инструкций в ответе.'''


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
        self._trace = {'path': None, 'effects': []}

    def close(self):
        self.store.close()

    def result(self, text, rows=None, photos=None, mode='paradnaya'):
        value={'text':text, 'photo_ids':photos or [], 'mode':mode}
        if rows:value['reply_markup']=keyboard(rows)
        return value

    def actor(self, customer):
        m = re.fullmatch(r'telegram:\d+:(\d+)',str(customer))
        return int(m[1]) if m else None

    def total(self, lines):
        return sum(x['unit_price_rub']*x['quantity'] for x in lines)

    def line_text(self, line):
        mods = ', '.join(MOD_NAMES.get(x,x) for x in line['modifiers'])
        suffix = ' ('+mods+')' if mods else ''
        return (f"{line['name']}, {line['volume_ml']} мл{suffix} × {line['quantity']} — "
                f"{line['unit_price_rub']*line['quantity']} ₽")

    def _mark(self, customer, action):
        state=self.store.get_session(customer)
        state['last_action']=action
        state.pop('offer',None)
        self.store.save_session(customer,state,expected_version=state['version'])

    def _cart(self, customer, lead='Корзина', quote=False):
        state = self.store.get_session(customer)
        if not state['cart']:
            return self.result('Корзина пока пуста. Выберите напиток в меню или напишите, что приготовить.')
        lines = '\n'.join(f'{i}. {self.line_text(x)}' for i,x in enumerate(state['cart'],1))
        text = f'{lead}\n{lines}\nИтого: {self.total(state["cart"])} ₽.'
        if state.get('notes'): text += '\nПожелания: '+state['notes']
        if state.get('requested_pickup_at'):
            when=datetime.fromisoformat(state['requested_pickup_at']).astimezone(ZoneInfo('Europe/Moscow'))
            text+='\nЖелаемое время самовывоза: '+when.strftime('%d.%m в %H:%M')+' по Петербургу; подтверждает кофейня.'
        if quote:
            key = self.store.prepare_confirmation(customer,state['version'],state['cart'],self.total(state['cart']),state.get('notes',''))
            state = self.store.get_session(customer)
            state['last_action']='quote'
            self.store.save_session(customer,state,expected_version=state['version'])
            text += (f'\nСамовывоз: {ADDRESS}.\nПосле отправки заказ ожидает подтверждения кофейней. '
                     'Ориентир выдачи — через 15 минут после принятия сотрудником.\nОтправить заказ?')
            rows = [[button('Подтвердить заказ',f'p:confirm:{key}')], [button('Вернуться к корзине','p:cart')]]
        else:
            rows = [[button('Оформить заказ','p:checkout')]]
            for i,_ in enumerate(state['cart'],1):
                rows.append([button(f'Убрать позицию {i}',f'p:remove:{i}:{state["version"]}')])
            rows += [[button('Очистить корзину','p:clear')]]
        return self.result(text,rows)

    def _add(self,customer,items):
        if not isinstance(items,list) or not 1<=len(items)<=20: raise ValueError('Некорректный список напитков')
        priced=[]
        for item in items:
            if not isinstance(item,dict): raise ValueError('Уточните напиток')
            priced.append(self.catalog.price_line(item.get('code'),item.get('quantity',1),item.get('modifiers',[])))
        state=self.store.get_session(customer)
        state['cart']=self._validated_cart(state['cart']+priced);state['last_action']='cart'
        self.store.save_session(customer,state,expected_version=state['version'])
        self._trace['effects'].append('cart:add')
        return self._cart(customer,'Добавлено. Текущая корзина:')

    def _validated_cart(self,items):
        """Canonicalize the entire proposed cart before any durable mutation."""
        cart=[]
        for item in items:
            line=self.catalog.price_line(item.get('code'),item.get('quantity',1),item.get('modifiers',[]))
            existing=next((x for x in cart if x['code']==line['code'] and x['modifiers']==line['modifiers']),None)
            if existing:
                existing['quantity'] += line['quantity']
                if existing['quantity']>20:raise ValueError('В одной позиции можно заказать не больше 20 напитков')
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

    def _clear(self,customer):
        self.store.invalidate_confirmation(customer)
        state=self.store.get_session(customer);state['cart']=[];state['notes']='';state['requested_pickup_at']=None;state['last_action']='cart'
        self.store.save_session(customer,state,expected_version=state['version'])
        return self.result('Корзина очищена. Уже зарегистрированные заказы сохранены; это действие их не отменяет.')

    def _confirm(self,customer,key):
        state=self.store.get_session(customer)
        when=state.get('requested_pickup_at')
        if when and state.get('quote_key')==key and datetime.fromisoformat(when)<=datetime.now(timezone.utc):
            stamp=datetime.fromisoformat(when).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m в %H:%M')
            state['requested_pickup_at']=None;state['last_action']='cart'
            self.store.save_session(customer,state,expected_version=state['version'])
            self._trace['effects'].append('pickup_time_expired')
            return self._cart(customer,f'Желаемое время самовывоза ({stamp}) уже прошло, поэтому заказ не отправлен. '
                              'Напишите новое время, например «заберу через 30 минут», или оформите без времени:')
        # Repository checks quote, revision and canonical price atomically, including duplicate calls.
        try:
            order=self.store.create_order(customer,key,state['version'],state['cart'],self.total(state['cart']),state.get('notes',''))
        except (ValueError,KeyError):
            return self._cart(customer,'Подтверждение устарело. Проверьте корзину и нажмите «Оформить заказ» заново:')
        self._trace['effects'].append('order:'+str(order['id']))
        state=self.store.get_session(customer);state['last_order_id']=order['id'];state['last_action']='order'
        self.store.save_session(customer,state,expected_version=state['version'])
        return self._order_result(order,registered=True)

    def _order_result(self,order,registered=False,staff=False):
        headline=f'Заказ №{order["id"]}'+(' зарегистрирован.' if registered else '.')
        text=headline+'\n'+'\n'.join(self.line_text(x) for x in order['lines'])
        text+=f'\nИтого: {order["total_rub"]} ₽.\nСтатус: {STATUS[order["status"]]}.'
        if order.get('notes'):text+='\nПожелания: '+order['notes']
        text+='\nСамовывоз: '+ADDRESS+'.'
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
        return self.result(text,rows)

    def _orders(self,customer):
        orders=self.store.list_orders(customer)
        if not orders:return self.result('У вас пока нет зарегистрированных заказов.')
        text='Ваши заказы:\n'+'\n'.join(f'№{x["id"]} — {STATUS[x["status"]]}, {x["total_rub"]} ₽' for x in orders[:10])
        return self.result(text,[[button(f'Заказ №{x["id"]}',f'p:order:{x["id"]}')] for x in orders[:10]])

    def _menu(self):
        text='Меню «Парадной»\n'+'\n'.join(f'{code}. {x["name"]} — {x["volume_ml"]} мл, {x["base_price_rub"]} ₽' for code,x in self.catalog.items.items())
        text+='\n\nНапишите, что приготовить, например: «два капучино». Фото напитка можно попросить сообщением.'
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
            text+='\nЗаявки на столик:\n'+'\n'.join(f'№{b["id"]}: {b["guests"]} гостя, {b["starts_at"]}, {b["status"]}' for b in bookings[:20])
            rows += [[button(f'Столик №{b["id"]}',f'p:staffbookingview:{b["id"]}')] for b in bookings[:20]]
        return self.result(text,rows)

    def _traced(self,path,call):
        self._trace={'path':path,'effects':[]}
        result=call()
        if isinstance(result,dict):result['trace']=dict(self._trace)
        return result

    def handle_callback(self,customer,data):
        return self._traced('callback',lambda:self._handle_callback(customer,data))

    def handle(self,customer,text):
        result=self._traced('text',lambda:self._handle(customer,text))
        # The model must see every turn the customer saw, including deterministic replies.
        if (isinstance(result,dict) and isinstance(result.get('text'),str)
                and isinstance(text,str) and text.strip()):
            try:
                state=self.store.get_session(customer)
                state['history']=(state.get('history',[])+[{'role':'user','content':text.strip()[:1000]},
                                                           {'role':'assistant','content':result['text'][:1000]}])[-12:]
                self.store.save_session(customer,state,expected_version=state['version'])
            except (ValueError,KeyError,TypeError):pass
        return result

    def _handle_callback(self,customer,data):
        try:
            if not isinstance(data,str) or len(data.encode())>64 or not data.startswith('p:'):raise ValueError('Неизвестная кнопка')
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

    def _handle(self,customer,text):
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
        if low in {'да','давай','подтверждаю','все верно','отправить','согласен','согласна'}:
            if state.get('last_action')=='quote' and state.get('quote_key'):return self._confirm(customer,state['quote_key'])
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
            messages+=state.get('history',[])[-10:]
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
