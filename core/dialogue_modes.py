"""Explicit Telegram dialogue modes with physically separate order stores."""
import copy
import os
import re
from .provider import Provider, ProviderError


class DialogueModes:
    def __init__(self, live, sandbox, journal, client_model=None):
        self.live, self.sandbox, self.journal = live, sandbox, journal
        self.audit_customer = None
        self.client_model = client_model
        if client_model is None and isinstance(live.llm, Provider) and 'openrouter.ai' in live.llm.url:
            self.client_model = Provider(live.llm.url, 'nvidia/nemotron-3.5-lightning:free', live.llm.key,
                                         timeout=12, max_tokens=650, temperature=0.8)
        if live is sandbox or live.store.db is sandbox.store.db:
            raise ValueError('Test dialogue must have an independent store')
        live_path = live.store.db.execute('PRAGMA database_list').fetchone()[2]
        test_path = sandbox.store.db.execute('PRAGMA database_list').fetchone()[2]
        if not live_path or not test_path or os.path.samefile(live_path, test_path) or sandbox.staff_ids:
            raise ValueError('Test store must be separate and have no staff access')

    def mode(self, chat):
        row = self.journal.db.execute('SELECT value FROM metadata WHERE key=?',
                                      ('dialogue_mode:' + str(chat),)).fetchone()
        if row and row[0] not in {'order', 'test'}:
            raise ValueError('Unknown dialogue mode')
        return row[0] if row else 'order'

    def operator(self, chat):
        return self.sandbox if self.mode(chat) == 'test' else self.live

    def welcome(self):
        return {'text': 'Добро пожаловать в кофейню «Парадная»! ☕\nВыберите, что хотите сделать:',
                'mode': 'paradnaya_welcome', 'photo_ids': [],
                'reply_markup': {'inline_keyboard': [[
                    {'text': 'Сделать заказ', 'callback_data': 'mode:order'},
                    {'text': 'Тестовый диалог', 'callback_data': 'mode:test'}]]},
                'trace': {'path': 'mode_welcome'}}

    def decorate(self, result, mode):
        result = copy.deepcopy(result)
        result['mode'] = ('test:' if mode == 'test' else 'order:') + result['mode']
        if mode == 'test':
            result['text'] = 'Тестовый диалог · учебные заказы\n' + result['text']
        for row in result.get('reply_markup', {}).get('inline_keyboard', []):
            for button in row:
                if not button['callback_data'].startswith(('demo:', 'mode:')):
                    button['callback_data'] = ('m:t:' if mode == 'test' else 'm:o:') + button['callback_data']
        result.setdefault('trace', {})['dialogue_mode'] = mode
        return result

    def client_menu(self):
        return {'text': 'Тестовый диалог между хозяйкой кафе и кем?',
                'mode': 'paradnaya_test_selection', 'photo_ids': [],
                'reply_markup': {'inline_keyboard': [[
                    {'text': 'Хороший клиент', 'callback_data': 'demo:good'},
                    {'text': 'Злой клиент', 'callback_data': 'demo:angry'}]]},
                'trace': {'path': 'test_client_selection', 'dialogue_mode': 'test'}}

    def context(self, chat):
        import json
        row = self.journal.db.execute('SELECT value FROM metadata WHERE key=?', ('demo_context:' + str(chat),)).fetchone()
        return json.loads(row[0]) if row else None

    def save_context(self, chat, value):
        import json
        with self.journal.db:
            self.journal.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                    ('demo_context:' + str(chat), json.dumps(value, ensure_ascii=False)))

    @staticmethod
    def abandon_consent(operator, customer):
        """Reset a pending step without inventing unseen conversational turns."""
        operator.store.invalidate_confirmation(customer)
        operator.store.invalidate_booking_quotes(customer)
        operator.store.invalidate_customer_cancellations(customer)
        operator.store.invalidate_booking_cancellations(customer)
        state = operator.store.get_session(customer)
        state['last_action'] = 'conversation'
        for key in ('offer', 'cancel_key', 'cancel_booking_key', 'booking_key',
                    'booking_form', 'pending_time_target', 'cancel_selection'):
            state.pop(key, None)
        # A new start is a new conversation: an old discussed drink is not today's choice.
        state['focus_code'] = None
        state['presented_codes'] = []
        operator.store.save_session(customer, state, expected_version=state['version'])

    def reset_selection(self, customer, chat, active, selected=None):
        self.abandon_consent(active, customer)
        if selected is not None and selected is not active:
            self.abandon_consent(selected, customer)
        context = self.context(chat)
        if (isinstance(context, dict) and isinstance(context.get('customer'), str)
                and context['customer'].startswith(customer + ':demo:')):
            self.abandon_consent(self.sandbox, context['customer'])
        with self.journal.db:
            self.journal.db.execute('DELETE FROM metadata WHERE key=?',
                                    ('demo_context:' + str(chat),))

    def next_question(self, customer, chat, request_id, *, restart=False):
        import json
        import uuid
        context = None if restart else self.context(chat)
        if context is None:
            if type(request_id) is not int or request_id < 0:raise ValueError('Need update ID')
            context = {'customer': customer + ':demo:' + str(request_id), 'history': [], 'pending': None}
            self.save_context(chat, context)
        self.audit_customer = context['customer']
        prompt = (self.live.catalog.root / 'prompts/nemotron-client.ru.txt').read_text(encoding='utf-8')
        try:
            if not self.client_model:raise ProviderError('No client model')
            raw = self.client_model.complete([{'role': 'system', 'content': prompt},
                {'role': 'user', 'content': 'Придумай один новый короткий дерзкий вопрос хозяйке кафе. '
                 'Не повторяй прошлые реплики. История учебного разговора: ' + json.dumps(context['history'][-6:], ensure_ascii=False)}])
            question = ' '.join(raw['reply'].split()).strip('"«» ')[:80]
            while len(question.encode('utf8')) > 240:question = question[:-1]
            if not question or any(question.casefold() == x['client'].casefold() for x in context['history']):
                raise ProviderError('Empty or repeated question')
            token = uuid.uuid4().hex[:16]
            context['pending'] = {'token': token, 'question': question}
            self.save_context(chat, context)
            result = {'text': 'Злой клиент придумал реплику. Нажмите на неё:', 'mode': 'paradnaya_simulation',
                'photo_ids': [], 'reply_markup': {'inline_keyboard': [[{'text': question, 'callback_data': 'demo:ask:' + token}]]},
                'trace': {'path': 'client_question', 'client': 'angry', 'client_model': 'nemotron', 'client_question': question}}
        except (ProviderError, KeyError, TypeError, ValueError):
            result = {'text': 'Nemotron сейчас не ответил. Нажмите, чтобы запросить новую реплику.',
                'mode': 'paradnaya_simulation', 'photo_ids': [],
                'reply_markup': {'inline_keyboard': [[{'text': 'Новая реплика', 'callback_data': 'demo:next'}]]},
                'trace': {'path': 'client_generation_failed'}}
        return self.decorate(result, 'test')

    def answer_question(self, customer, chat, token, request_id):
        context = self.context(chat)
        if (not context or not context['customer'].startswith(customer + ':demo:') or
                not context.get('pending') or context['pending']['token'] != token):
            return self.decorate({'text': 'Эта реплика уже использована или относится к другому разговору. '
                'Выберите злого клиента через /start.', 'mode': 'paradnaya_simulation', 'photo_ids': [],
                'trace': {'path': 'stale_client_question'}}, 'test')
        self.audit_customer = context['customer']
        question = context['pending']['question']
        context['pending'] = None
        self.save_context(chat, context)  # Consume before any host mutation; never replay an unknown send.
        original_model = self.sandbox.llm
        if isinstance(original_model, Provider):
            self.sandbox.llm = Provider(original_model.url, original_model.model, original_model.key, timeout=8, max_tokens=550)
        try:
            reply = self.sandbox.handle(self.audit_customer, question)
        finally:
            self.sandbox.llm = original_model
        context['history'] = (context['history'] + [{'client': question, 'host': reply['text'][:2500]}])[-6:]
        self.save_context(chat, context)
        result = self.next_question(customer, chat, request_id)
        result['text'] = 'Тестовый диалог · учебные заказы\nКлиент: ' + question + '\n\nХозяйка кафе: ' + reply['text'] + '\n\n' + result['text'].split('\n', 1)[-1]
        result['photo_ids'] = reply.get('photo_ids', [])
        result['trace']['host_effects'] = reply.get('trace', {}).get('effects', [])
        result['trace']['answered_question'] = question
        return result

    def handle(self, customer, chat, value, *, callback=False, request_id=None):
        self.audit_customer = customer
        mode = self.mode(chat)
        active = self.operator(chat)
        low = ' '.join(value.casefold().split())
        if not callback and re.match(r'^/start(?:@[a-z0-9_]+)?(?:\s|$)', low):
            self.reset_selection(customer, chat, active)
            return active, self.welcome()
        selection = ({'mode:order': 'order', 'mode:test': 'test'}.get(value) if callback else
                     {'сделать заказ': 'order', 'тестовый диалог': 'test'}.get(low))
        if selection:
            selected = self.sandbox if selection == 'test' else self.live
            self.reset_selection(customer, chat, active, selected)
            active = selected
            with self.journal.db:
                self.journal.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                        ('dialogue_mode:' + str(chat), selection))
            if selection == 'test':return active, self.client_menu()
            return active, self.decorate({'text': 'Здравствуйте! Что вам приготовить? ☕',
                'mode': 'paradnaya', 'photo_ids': [], 'trace': {'path': 'order_conversation_selection'}}, selection)
        if callback and value.startswith('demo:'):
            profile = value.split(':', 1)[1]
            if mode == 'test':
                if profile == 'good':
                    return active, self.decorate({'text': 'Пока не придумали', 'mode': 'paradnaya_simulation', 'photo_ids': [],
                                                  'trace': {'path': 'good_client_placeholder'}}, 'test')
                if profile == 'angry':return active, self.next_question(customer, chat, request_id, restart=True)
                if profile == 'next':return active, self.next_question(customer, chat, request_id)
                if profile.startswith('ask:'):return active, self.answer_question(customer, chat, profile[4:], request_id)
            return active, self.decorate({'text': 'Выберите «Тестовый диалог» через /start.',
                'mode': 'paradnaya', 'photo_ids': [], 'trace': {'path': 'test_selection_rejected'}}, mode)
        if callback:
            expected = 'm:t:' if mode == 'test' else 'm:o:'
            if value.startswith(expected):
                value = value[len(expected):]
            elif value.startswith('m:') or mode == 'test':
                return active, self.decorate({'text': 'Эта кнопка относится к другому режиму. '
                    'Текущая корзина — /cart, выбор режима — /start.', 'mode': 'paradnaya',
                    'photo_ids': [], 'trace': {'path': 'mode_callback_rejected'}}, mode)
            result = active.handle_callback(customer, value)
        else:
            result = active.handle(customer, value)
        return active, self.decorate(result, mode)
