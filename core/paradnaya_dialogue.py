"""Deterministic dialogue intentions: selected products and real actions, not model promises."""
import re
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from .paradnaya_language import photo_intent, generic_photo_target, starts_with_drink, consultation_intent, no_photos, generic_consultation_target, cancel_negated
from .paradnaya_time import pickup_time, has_time_request, strip_time_expressions, TimeRequestError
from . import paradnaya_estimate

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

def consent(text):
    """Return (True, kind) for a pure consent reply; kind is 'order', 'cancel' or None."""
    words=norm(text).split()
    if not words or len(words)>8 or {'не','нет'}&set(words):return None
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

class Dialogue:
    def __init__(self,operator):self.op=operator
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
    def remember(self,c,code):
        self.focus(c,code)
    def apply_time(self,c,text,when,codes=(),target=None):
        """Arrival is a notice; only an unsubmitted cart gets a pickup schedule."""
        s=self.state(c);low=norm(text)
        orders=[o for o in self.op.store.list_orders(c) if o['status'] in {'pending','accepted','preparing','ready'}]
        bookings=[b for b in self.op.store.list_bookings(c) if b['status'] in {'pending','accepted'}]
        pickup=target=='pickup' or bool(re.search(r'забер|самовывоз|напит|кофе|заказ',low)) or bool(codes)
        table=target=='booking' or bool(re.search(r'столик|бронь|заявк',low))
        if s['cart'] and bookings and not pickup and not table:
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
        if s['cart']:return self.op._cart(c,'Желаемое время самовывоза сохранено:')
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
        key=self.op.store.prepare_booking(c,form['guests'],form['starts_at'],form.get('notes',''))
        s=self.state(c);s['booking_key']=key;s['last_action']='booking_quote';self.save(c,s)
        when=datetime.fromisoformat(form['starts_at']).astimezone(ZONE).strftime('%d.%m в %H:%M')
        return self.op.result(f'Заявка на столик: {form["guests"]} гостя, {when}, по Петербургу. Адрес: наб. канала Грибоедова, 106. Наличие места подтвердит кофейня. Отправить заявку?',[[{'text':'Подтвердить заявку','callback_data':'p:bookconfirm:'+key}]])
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
    def pending(self,c,text):
        """Resolve consent/refusal for the step the customer is confirming right now."""
        yes=consent(text);no=declined(text)
        if yes is None and not no:return None
        s=self.state(c);step=s.get('last_action');kind=yes[1] if yes else None;op=self.op
        words=set(norm(text).split())
        order_step=step in {'quote','cancel_quote'}
        table_step=step in {'booking_quote','cancel_booking_quote'}
        if yes and ((order_step and words&{'столик','заявку','заявка','бронь'}) or
                    (table_step and words&{'заказ','заказа'})):
            return op.result('Действие не выполнено. Сейчас подтверждаем '+
                             ('заявку на столик' if table_step else 'заказ напитков')+
                             '. Ответьте на предыдущий вопрос «Да» или «Нет».')
        if step=='quote' and s.get('quote_key'):
            if yes and kind in (None,'order'):return op._confirm(c,s['quote_key'])
            if no or kind=='cancel':
                op.store.invalidate_confirmation(c)
                s=self.state(c)
                s['last_action']='conversation';self.save(c,s)
                return op.result('Хорошо, заказ не отправляю. Корзина сохранена — когда будете готовы, напишите «Оформите заказ».')
        if step=='cancel_quote' and s.get('cancel_key'):
            if yes and kind in (None,'cancel'):return self.callback(c,'p:cancel:'+s['cancel_key'])
            if no:
                op.store.invalidate_customer_cancellations(c)
                s['last_action']='conversation';s.pop('cancel_key',None);self.save(c,s)
                return op.result('Хорошо, заказ не отменяю. Статус можно проверить в /orders.')
        if step=='booking_quote' and s.get('booking_key'):
            if yes and kind in (None,'order'):return self.callback(c,'p:bookconfirm:'+s['booking_key'])
            if no or kind=='cancel':
                op.store.invalidate_booking_quotes(c)
                s.pop('booking_form',None);s.pop('booking_key',None);s['last_action']='conversation';self.save(c,s)
                return op.result('Хорошо, заявку на столик не отправляю.')
        if step=='cancel_booking_quote' and s.get('cancel_booking_key'):
            if yes and kind in (None,'cancel'):return self.callback(c,'p:bookcancel:'+s['cancel_booking_key'])
            if no:
                op.store.invalidate_booking_cancellations(c)
                s['last_action']='conversation';s.pop('cancel_booking_key',None);self.save(c,s)
                return op.result('Хорошо, заявку на столик не отменяю. Ваши заявки — /bookings.')
        if step=='offer_add' and isinstance(s.get('offer'),dict):
            if yes and kind in (None,'add'):
                offer=s.pop('offer');self.save(c,s)
                return op._add(c,offer['items'] if 'items' in offer else [offer])
            if no:
                s.pop('offer',None);s['last_action']='conversation';self.save(c,s)
                return op.result('Хорошо, не добавляю. Корзина без изменений.')
        if yes and step in {'cancel_quote','cancel_booking_quote','offer_add'}:
            # A different explicit action is not consent to the pending operation.
            # Consume it here so legacy routing can never reinterpret it as a bare yes.
            prompt = ('Добавить предложенный напиток в корзину?' if step=='offer_add' else
                      'Отменить заявку на столик?' if step=='cancel_booking_quote' else
                      'Отменить заказ?')
            return op.result('Действие не выполнено. '+prompt+' Ответьте «Да» или «Нет».')
        return None
    def callback(self,c,data):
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
            try:return self.booking_result(self.op.store.confirm_booking_cancel(c,data.split(':',2)[2],policy='within_5_minutes'))
            except ValueError:return self.op.result('Отмена заявки недоступна: истекли первые 5 минут или её статус изменился. Ваши заявки — /bookings.')
        if data.startswith('p:identity:'):
            value=data.rsplit(':',1)[1]
            if value not in {'on','off'}:return self.op.result('Выберите режим через /hide_ai.')
            s=self.state(c);s['hide_ai']=value=='on';self.save(c,s)
            return self.op.result('«Скрыть ИИ»: '+('включено. Общаюсь без лишнего представления.' if value=='on' else 'выключено. Представляюсь цифровым помощником.'))
        if data.startswith('p:bookconfirm:'):
            try:
                booking=self.op.store.create_booking(c,data.split(':',2)[2]);s=self.state(c);s.pop('booking_form',None);s['last_booking_id']=booking['id'];s['last_action']='booking';self.save(c,s)
                return self.booking_result(booking)
            except (ValueError,KeyError):return self.op.result('Подтверждение заявки недоступно. Начните заново: /book_table.')
        if data.startswith('p:booking:'):
            try:b=self.op.store.get_booking(c,int(data.rsplit(':',1)[1]))
            except ValueError:b=None
            return self.booking_result(b) if b else self.op.result('Эта заявка вам недоступна.')
        if data.startswith('p:cancel:'):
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
        if len(priced)>1:text_out+=f'\nИтого: {paradnaya_estimate.money(total)} ₽ за {cups_total} напитков.'
        s=self.state(c)
        if all(cups<=20 for _,cups in priced) and cups_total<=40 and len(priced)<=20:
            s['offer']={'items':[{'code':line['code'],'quantity':cups,'modifiers':line['modifiers']} for line,cups in priced]}
            s['last_action']='offer_add'
            name=priced[0][0]['name'].lower() if len(priced)==1 and not priced[0][0]['modifiers'] else None
            text_out+=('\nДобавить '+(f'{cups_total} × {name}' if name else 'эти напитки')+' в корзину?')
        else:
            s.pop('offer',None)
            text_out+='\nЧерез бот за один раз можно заказать до 20 одинаковых напитков и до 40 всего.'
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
            return op.result('Ваши заявки на столик:\n'+'\n'.join(f'№{b["id"]}: {b["guests"]} гостя, {b["starts_at"]}, {b["status"]}' for b in bookings)) if bookings else op.result('У вас пока нет заявок на столик.')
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
