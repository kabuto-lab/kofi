"""Explicit Telegram dialogue modes with physically separate order stores."""
import copy
import os
import re
from . import scenario_catalog
from .provider import Provider, ProviderError

# UI line of every training message, never the host's own words.
BANNER = 'Сценарий · учебный заказ'
MAX_TURNS = 15        # hostess turns of one scenario
PAGE_SIZE = 6         # scenario buttons per page, two columns
LINE_LIMIT = 300      # one suggested guest line
HOST_LIMIT = 1200     # one hostess reply kept for the client model
HISTORY_LIMIT = 16000 # characters of one stored scenario history


def same_line(text):
    return ' '.join(text.casefold().split())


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

    def welcome(self, notice=None):
        result = {'text': 'Добро пожаловать в кофейню «Парадная»! ☕\nВыберите, что хотите сделать:',
                  'mode': 'paradnaya_welcome', 'photo_ids': [],
                  'reply_markup': {'inline_keyboard': [[
                      {'text': 'Заказать', 'callback_data': 'mode:order'},
                      {'text': 'Сценарий', 'callback_data': 'mode:test'}]]},
                  'trace': {'path': 'mode_welcome'}}
        return self.with_cart_notice(result, notice)

    # an unfinished live basket survives /start, but the customer sees it and explicitly chooses to continue
    # or start over. Nothing is cleared here.
    NOTICE_KEY = 'cart_notice:'

    @staticmethod
    def cart_fingerprint(state):
        import hashlib
        import json
        lines = [{key: line.get(key) for key in ('code', 'quantity', 'modifiers', 'unit_price_rub')}
                 for line in state.get('cart', []) if isinstance(line, dict)]
        payload = json.dumps([lines, state.get('requested_pickup_at')], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()

    def takeaway(self, state):
        """wording: verified -> the live session's visit_mode; code/enforce/ legacy -> the earlier «самовывоз»
        sentence."""
        visit = getattr(self.live, '_wording_visit', None)
        return not callable(visit) or visit(state) == 'takeaway'

    def cart_notice(self, customer, chat, pickup_before=None):
        """Describe the remaining live basket and issue one chat-scoped token."""
        import json
        import uuid
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        state = self.live.store.get_session(customer)
        cart = [line for line in state.get('cart', []) if isinstance(line, dict)]
        if not cart:
            return None
        count = sum(int(line.get('quantity', 1)) for line in cart)
        total = sum(int(line['unit_price_rub']) * int(line.get('quantity', 1)) for line in cart)
        from .paradnaya_wording import count_ru
        text = f'У вас осталась корзина (заказ ещё не отправлен): {count_ru(count, "напиток")} на {total} ₽'
        variant = getattr(self.live, '_variant', None)
        if callable(variant):
            # verified mode only; code mode keeps the baseline sentence. The variant opens the notice; the
            # counted, priced facts and the button question stay code lines. One session save, only when a
            # variant was noted.
            noted = copy.deepcopy(state)
            opening = self.recent_variant(customer, noted, 'start_cart_notice')
            if opening is None:
                opening = variant(customer, noted, 'start_cart_notice', '')
            opening = re.split(r'(?<=[.!?])\s+', opening.strip(), maxsplit=1)[0] if opening else ''
            if opening:
                text = f'{opening} Заказ ещё не отправлен: {count_ru(count, "напиток")} на {total} ₽'
            if noted.get('last_variant') != state.get('last_variant'):
                try:
                    self.live.store.save_session(customer, noted, expected_version=noted['version'])
                except (ValueError, KeyError, TypeError):
                    pass
        pickup, stale = state.get('requested_pickup_at'), False
        when = None
        try:
            when = datetime.fromisoformat(pickup) if pickup else None
            if when is not None and (when.tzinfo is None or when <= datetime.now(timezone.utc)):
                when, stale = None, True
        except (ValueError, TypeError):
            when, stale = None, True
        # /start drops an expired desired time; it is reported, never re-confirmed.
        stale = stale or (bool(pickup_before) and not pickup)
        if when is not None:
            local = when.astimezone(ZoneInfo('Europe/Moscow'))
            today = datetime.now(timezone.utc).astimezone(ZoneInfo('Europe/Moscow')).date()
            day = '' if local.date() == today else local.strftime(' %d.%m')
            # «самовывоз» only after the guest's own takeaway words.
            if self.takeaway(state):
                text += f', самовывоз{day} к {local.strftime("%H:%M")}.'
            else:
                text += f', приготовим{day} к {local.strftime("%H:%M")}.'
        elif stale:
            text += ('; время самовывоза устарело — укажите новое.' if self.takeaway(state)
                     else '; указанное время устарело — укажите новое.')
        else:
            text += '.'
        text += ' Продолжить или начать заново?'
        token = uuid.uuid4().hex[:16]
        record = {'token': token, 'customer': customer, 'fingerprint': self.cart_fingerprint(state)}
        with self.journal.db:
            self.journal.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                    (self.NOTICE_KEY + str(chat), json.dumps(record, ensure_ascii=False)))
        return {'text': text, 'token': token, 'stale_pickup': stale}

    # the mode:order greeting of verified mode; the baseline line first.
    ORDER_GREETINGS = ('Здравствуйте! Что вам приготовить? ☕',
                       'Здравствуйте! Какой напиток вам приготовить? ☕',
                       'Здравствуйте! Помогу выбрать напиток. Что вам приготовить? ☕',
                       'Здравствуйте! Что будете пить? ☕')

    def verified(self):
        check = getattr(self.live, '_verified', None)
        try:
            return bool(callable(check) and check())
        except (ImportError, ValueError, TypeError, OSError):
            return False

    def recent_variant(self, customer, state, key, lines=None):
        """a verified-mode variant that differs from each of the last three picks of this key (start and
        mode:order share the notice key, so «not the last one» alone alternates two texts). None outside
        verified mode or on any error: the caller keeps its own text."""
        if not isinstance(state, dict) or not self.verified():
            return None
        try:
            from .paradnaya_state import note_recent_variant, recent_variants
            from .paradnaya_wording import pick, _index
            avoid = recent_variants(state, key)
            seed = self.live._turn_seed(customer, state)
            if lines is None:
                value = pick(key, seed=seed, avoid=avoid)
            else:
                pool = list(lines)
                while len(set(avoid)) >= len(pool) and avoid:
                    avoid = avoid[1:]
                i = _index(seed, len(pool))
                for _ in range(len(pool)):
                    if pool[i] not in avoid:
                        break
                    i = (i + 1) % len(pool)
                value = pool[i]
            if not isinstance(value, str) or not value.strip() or '{' in value:
                return None
            note_recent_variant(state, key, value)
            return value
        except (ImportError, LookupError, ValueError, TypeError, OSError, AttributeError):
            return None

    def order_greeting(self, customer):
        default = 'Здравствуйте! Что вам приготовить? ☕'
        if not self.verified():
            return default
        state = self.live.store.get_session(customer)
        noted = copy.deepcopy(state)
        try:
            from .paradnaya_state import note_recent_variant, recent_variants
            first = not recent_variants(noted, 'order_greeting')
            if first:
                # The first greeting of a chat stays the baseline line; only a repeated mode:order changes it.
                note_recent_variant(noted, 'order_greeting', default)
        except (ImportError, ValueError, TypeError):
            return default
        value = default if first else self.recent_variant(customer, noted, 'order_greeting', self.ORDER_GREETINGS)
        if value is None:
            return default
        try:
            self.live.store.save_session(customer, noted, expected_version=noted['version'])
        except (ValueError, KeyError, TypeError):
            pass
        return value

    def drop_cart_notice(self, chat):
        with self.journal.db:
            self.journal.db.execute('DELETE FROM metadata WHERE key=?', (self.NOTICE_KEY + str(chat),))

    @staticmethod
    def with_cart_notice(result, notice):
        if not notice:
            return result
        result = copy.deepcopy(result)
        result['text'] += '\n\n' + notice['text']
        result.setdefault('reply_markup', {}).setdefault('inline_keyboard', []).append([
            {'text': 'Продолжить', 'callback_data': 'mode:resume:' + notice['token']},
            {'text': 'Начать заново', 'callback_data': 'mode:restart:' + notice['token']}])
        result.setdefault('trace', {})['cart_notice'] = {'stale_pickup': notice['stale_pickup']}
        return result

    def live_pickup(self, customer):
        return self.live.store.get_session(customer).get('requested_pickup_at')

    def cart_notice_callback(self, customer, chat, action, token, mode, active):
        """A notice button acts once, on the exact basket it described."""
        import json
        row = self.journal.db.execute('SELECT value FROM metadata WHERE key=?',
                                      (self.NOTICE_KEY + str(chat),)).fetchone()
        try:
            record = json.loads(row[0]) if row else None
        except ValueError:
            record = None
        state = self.live.store.get_session(customer)
        if (not isinstance(record, dict) or record.get('token') != token or record.get('customer') != customer
                or not state.get('cart') or record.get('fingerprint') != self.cart_fingerprint(state)):
            return active, self.decorate({'text': 'Эта кнопка устарела, корзина не изменена. '
                'Текущая корзина — /cart, выбор режима — /start.', 'mode': 'paradnaya', 'photo_ids': [],
                'trace': {'path': 'stale_cart_notice'}}, mode)
        self.drop_cart_notice(chat)  # Consume before any mutation; a replay is stale.
        if mode != 'order':
            self.reset_selection(customer, chat, active, self.live)
            with self.journal.db:
                self.journal.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                        ('dialogue_mode:' + str(chat), 'order'))
        if action == 'restart':
            result = copy.deepcopy(self.live.handle_callback(customer, 'p:clear'))
            if not self.live.store.get_session(customer).get('cart'):
                result['text'] += '\nЧто вам приготовить? ☕'
        else:
            result = self.live.handle_callback(customer, 'p:cart')
        result.setdefault('trace', {})['cart_notice_action'] = action
        return self.live, self.decorate_host(result, 'order', input_text=None)

    def decorate(self, result, mode):
        result = copy.deepcopy(result)
        result['mode'] = ('test:' if mode == 'test' else 'order:') + result['mode']
        if mode == 'test':
            result['text'] = BANNER + '\n' + result['text']
        for row in result.get('reply_markup', {}).get('inline_keyboard', []):
            for button in row:
                if not button['callback_data'].startswith(('demo:', 'mode:')):
                    button['callback_data'] = ('m:t:' if mode == 'test' else 'm:o:') + button['callback_data']
        result.setdefault('trace', {})['dialogue_mode'] = mode
        return result

    def decorate_host(self, result, mode, *, input_text=None):
        """The visible test banner is UI, never the host's own spoken words."""
        decorated = self.decorate(result, mode)
        if mode == 'test':
            decorated['_host_delivery'] = {'input_text': input_text, 'text': result['text'],
                                           'text_start': len(BANNER + '\n')}
        return decorated

    def scenarios(self):
        """The whole catalogue in button order; () when it is unusable."""
        try:
            return scenario_catalog.load(self.live.catalog.root)
        except (ValueError, OSError):
            return ()

    def scenario(self, key):
        return next((item for item in self.scenarios() if item['id'] == key), None)

    def client_menu(self, page=0):
        scenarios = self.scenarios()
        result = {'text': 'Выберите сценарий:', 'mode': 'paradnaya_test_selection', 'photo_ids': [],
                  'trace': {'path': 'test_client_selection', 'dialogue_mode': 'test'}}
        if not scenarios:
            result['text'] = ('Список сценариев сейчас не загрузился. '
                              'Можно самому писать хозяйке кафе или вернуться в /start.')
            return result
        pages = (len(scenarios) + PAGE_SIZE - 1) // PAGE_SIZE
        page = page if 0 <= page < pages else 0
        buttons = [{'text': item['button'], 'callback_data': 'demo:s:' + item['id']}
                   for item in scenarios[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        turning = []
        if page:
            turning.append({'text': 'Назад', 'callback_data': f'demo:page:{page - 1}'})
        if page + 1 < pages:
            turning.append({'text': 'Ещё', 'callback_data': f'demo:page:{page + 1}'})
        if turning:
            rows.append(turning)
        result['reply_markup'] = {'inline_keyboard': rows}
        return result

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
                    'booking_form', 'pending_time_target', 'cancel_selection', 'selection_draft'):
            state.pop(key, None)
        # A new start is a new conversation: an old discussed drink is not today's choice.
        pickup=state.get('requested_pickup_at')
        if pickup:
            from datetime import datetime, timezone
            try:
                if datetime.fromisoformat(pickup)<=datetime.now(timezone.utc):state['requested_pickup_at']=None
            except (ValueError,TypeError):state['requested_pickup_at']=None
        state['focus_code'] = None
        state['presented_codes'] = []
        state['conversation_boundary'] = len(state.get('history', []))
        from .paradnaya_state import invalidate_on
        state=invalidate_on(state,'start')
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
        self.drop_cart_notice(chat)

    @staticmethod
    def owned(context, customer):
        return (isinstance(context, dict) and isinstance(context.get('customer'), str)
                and context['customer'].startswith(customer + ':demo:'))

    @staticmethod
    def remember_turn(context, client, host):
        """Add one finished exchange; the stored history stays bounded."""
        if len(host) > HOST_LIMIT:  # The question the guest must answer is at the end.
            host = host[:HOST_LIMIT // 2] + ' … ' + host[3 - HOST_LIMIT // 2:]
        history = context.get('history', []) + [{'client': client[:2 * LINE_LIMIT], 'host': host}]
        history = history[-MAX_TURNS:]
        for turn in history[:-1]:  # Oldest answers are shortened first.
            if sum(len(x['client']) + len(x['host']) for x in history) <= HISTORY_LIMIT:
                break
            turn['host'] = turn['host'][:200]
        context['history'] = history
        context['turns'] = context.get('turns', len(history) - 1) + 1
        context['rejected'] = []
        context['moments'] = (context.get('moments', []) + [context.pop('moment', None)])[-MAX_TURNS:]

    def new_token(self, context, question=None, *, pending=True):
        """One token per shown step: every older scenario button becomes stale."""
        import uuid
        token = uuid.uuid4().hex[:16]
        context['control'] = token
        context['pending'] = {'token': token, 'question': question} if pending else None
        return token

    @staticmethod
    def step_buttons(token, *, line=True):
        rows = [[{'text': 'Своя реплика', 'callback_data': 'demo:own:' + token},
                 {'text': 'Завершить', 'callback_data': 'demo:end:' + token}]]
        if line:
            rows.insert(0, [{'text': 'Отправить', 'callback_data': 'demo:ask:' + token},
                            {'text': 'Другая реплика', 'callback_data': 'demo:other:' + token}])
        return rows

    def moment(self, scenario, context):
        """The guest's next task from the training store; read only."""
        operator, customer = self.sandbox, context['customer']
        state = operator.store.get_session(customer)
        data = state.get('dialogue_state') if isinstance(state.get('dialogue_state'), dict) else {}
        step, last, offer = operator._live_step(state), state.get('last_action'), state.get('offer')
        step = step[0] if step else 'recipe_offer' if last == 'offer_recipe' else (
            'offer_add' if last == 'offer_add' and isinstance(offer, dict) else None)

        def priced(rows):
            return [operator.catalog.price_line(x['code'], x.get('quantity', 1), x.get('modifiers') or []) for x in rows]
        cart = list(state.get('cart') or [])
        table = operator.dialogue._booking_row(customer, state['booking_key']) if state.get('booking_key') else None
        facts = {**self.snapshot(context), 'turns': context.get('turns', 0), 'step': step, 'cart': cart,
                 'offer': priced(offer.get('items', [offer])) if step == 'offer_add' else [],
                 'draft': priced(data.get('draft') or (state.get('selection_draft') or {}).get('items') or []),
                 'pickup': state.get('requested_pickup_at'), 'table_guests': table['guests'] if table else None,
                 'two_steps': bool(cart if step == 'booking_quote' else operator.dialogue.side_booking(customer, state))}
        past = list(context.get('moments', []))
        said = {same_line(turn['client']) for turn in context.get('history', [])}
        if same_line(scenario.get('before_yes', '')) in said:
            past.append('last_word')
        return scenario_catalog.moment(scenario, facts, past)

    def does_it(self, line, name, plan, past):
        """The model's line does what this moment needs. One question over the
        summaries of a scenario and, the first time, another drink than the
        planned one are fine too; a consent must fit this very step."""
        from .paradnaya_dialogue import closed_consent, polite
        again, asked = past[-1:] == [name], name.startswith('yes:')
        if asked or name == 'last_word':
            agreed = closed_consent(line)
            act = {'yes:cancel': 'cancel', 'yes:offer': 'add', 'yes:recipe': None}.get(name, 'order')
            if agreed is not None and not polite(line) and agreed[1] in (None, act):
                return plan == 'Да' or not asked or scenario_catalog.says(line, plan)
            if '?' in line:
                return not again and 'last_word' not in past
            return not asked and scenario_catalog.says(line, plan)
        return scenario_catalog.says(line, plan) or (
            name == 'choose' and not again and '?' not in line and bool(self.sandbox._mentioned_codes(line)))

    def client_line(self, scenario, context):
        """-> (line, 'model' | 'plan' | 'fallback') or (None, None). Never raises: a
        client-generation failure must not hide a prepared host reply, and no
        exception content may enter the transcript.

        'plan': the guest's own line of the catalogue. The model is always asked
        first; the code takes the plan when the model did not say what this
        moment needs (does_it). Nothing is sent here: a person presses."""
        history = context.get('history', [])
        said = {same_line(turn['client']) for turn in history}
        rejected = list(context.get('rejected', []))
        try:
            name, now, plan = self.moment(scenario, context)
        except Exception:
            name, now, plan = 'free', None, None
        context['moment'] = name
        past = context.get('moments', [])
        if plan and same_line(plan) in {same_line(x) for x in rejected}:
            now = plan = None  # The owner wants something else than this instruction.
        elif plan and same_line(plan) in said and name in ('choose', 'fix', 'fix_table', 'last_word', 'after_order'):
            plan = None  # Said already; asking to go on or agreeing may be repeated.
        free = name in ('start', 'talk', 'done') or name == 'ready' and past[-1:] != [name] or (
            name == 'fix' and past[-2:] != [name] * 2)  # A wrong order: two tries in the model's own words.
        try:
            from .paradnaya_dialogue import closed_consent
            if not self.client_model:
                raise ProviderError('No client model')
            avoid = list(rejected)
            for _ in range(2):  # One more request only when the model repeated itself.
                raw = self.client_model.complete(
                    scenario_catalog.client_messages(scenario, history, another=avoid or None, now=now))
                role = re.escape(re.split(r'\W', scenario['persona'], maxsplit=1)[0] or 'гость')
                line = re.sub(rf'^(?:клиент|гость|{role})\s*:\s*', '', ' '.join(raw['reply'].split()), flags=re.I)
                line = line.strip('"«» ')
                if len(line) > LINE_LIMIT:
                    line = line[:LINE_LIMIT].rsplit(' ', 1)[0]
                if not line or line.startswith('/'):
                    raise ProviderError('Unusable client line')
                if plan and not free and not self.does_it(line, name, plan, past):
                    return plan, 'plan'
                # Each order, table or cancellation needs its own «Да», so a
                # closed consent may be said again; any other line may not.
                repeated = same_line(line) in said and closed_consent(line) is None
                if not repeated and same_line(line) not in {same_line(x) for x in avoid}:
                    return line, 'model'
                avoid.append(line)
        except Exception:
            pass
        # A spare line must suit the moment: an opening line over a ready summary
        # would order a second drink.
        spare = {'start': scenario['first_lines'], 'free': scenario['first_lines'], 'talk': [scenario['choice']]}
        line = plan or scenario_catalog.fallback_line(
            {'first_lines': spare.get(name, [])}, {turn['client'] for turn in history} | set(rejected))
        return (line, 'fallback') if line else (None, None)

    def start_scenario(self, customer, chat, request_id, key):
        scenario = self.scenario(key)
        if scenario is None:
            return self.client_menu()
        if type(request_id) is not int or request_id < 0:raise ValueError('Need update ID')
        context = {'customer': customer + ':demo:' + str(request_id), 'scenario': key,
                   'history': [], 'turns': 0, 'pending': None}
        self.save_context(chat, context)
        return self.propose(chat, context, scenario)

    def next_question(self, customer, chat):
        """«Новая реплика»: continue the current scenario without a host turn."""
        context = self.context(chat)
        if not self.owned(context, customer):
            return self.client_menu()
        self.audit_customer = context['customer']
        scenario = self.scenario(context.get('scenario', 'angry'))  # the earlier context: the angry client
        if scenario is None:
            return self.client_menu()
        if context.get('ended') or context.get('turns', 0) >= MAX_TURNS:
            return self.summary(chat, context, scenario)
        self.reject_pending(context)
        return self.propose(chat, context, scenario)

    @staticmethod
    def reject_pending(context):
        pending = context.get('pending')
        if isinstance(pending, dict) and pending.get('question'):
            context['rejected'] = (context.get('rejected', []) + [pending['question']])[-5:]

    def propose(self, chat, context, scenario):
        """Show the next guest line as text; only its button sends it."""
        self.audit_customer = context['customer']
        line, source = self.client_line(scenario, context)
        if line is None:
            return self.client_unavailable(chat, context)
        token = self.new_token(context, line)
        context['pending']['source'] = source
        self.save_context(chat, context)
        number = f'({context.get("turns", 0) + 1} из {MAX_TURNS})'
        heading = 'Реплика гостя ' + number if source != 'fallback' else (
            'Nemotron сейчас не ответил — запасная реплика гостя ' + number)
        if not context.get('turns'):
            heading = f'«{scenario["button"]}». Цель гостя: {scenario["goal"]}\n\n' + heading
        return self.decorate({'text': heading + ':\n' + line, 'mode': 'paradnaya_simulation', 'photo_ids': [],
            'reply_markup': {'inline_keyboard': self.step_buttons(token)},
            'trace': {'path': 'client_question' if source != 'fallback' else 'client_generation_failed',
                      'client': scenario['id'], 'client_model': 'nemotron', 'client_question': line,
                      'client_source': source}}, 'test')

    def client_unavailable(self, chat, context):
        """No generated and no spare line: the owner writes or finishes."""
        token = self.new_token(context)
        self.save_context(chat, context)
        return self.decorate({'text': 'Nemotron сейчас не ответил, запасные реплики гостя закончились. '
            'Напишите свою реплику или завершите сценарий.',
            'mode': 'paradnaya_simulation', 'photo_ids': [],
            'reply_markup': {'inline_keyboard': self.step_buttons(token, line=False)},
            'trace': {'path': 'client_generation_failed'}}, 'test')

    def note_shown(self, context):
        """Remember an order or table summary prepared by this host turn."""
        state = self.sandbox.store.get_session(context['customer'])
        kinds = {kind for kind, _ in self.sandbox._live_step_acks(state)}
        for kind, key in (('checkout_quote', 'shown_order'), ('booking_quote', 'shown_booking')):
            if kind in kinds:
                context[key] = True

    def snapshot(self, context):
        """This scenario's own rows of the training store, nothing else."""
        customer = context['customer']
        return {'orders': [{**row, 'items': row['lines']} for row in self.sandbox.store.list_orders(customer)],
                'bookings': self.sandbox.store.list_bookings(customer),
                'shown_order': context.get('shown_order') is True,
                'shown_booking': context.get('shown_booking') is True}

    def summary(self, chat, context, scenario):
        """The outcome, proved by the training store and never by a spoken claim."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from .paradnaya_render import BOOKING_STATUS, STATUS
        from .paradnaya_wording import count_ru
        snapshot = self.snapshot(context)
        reached = scenario_catalog.goal_reached(scenario, snapshot)
        turns = min(context.get('turns', 0), MAX_TURNS)
        lines = [f'Итог сценария «{scenario["button"]}»',
                 f'Цель: {scenario["goal"].rstrip(".")} — {"достигнута" if reached else "не достигнута"}.']
        for order in reversed(snapshot['orders']):
            lines.append(f'Учебный заказ № {order["id"]}: {STATUS.get(order["status"], order["status"])}')
            lines += ['• ' + self.sandbox.line_text(line) for line in order['items']]
            lines.append(f'Сумма: {order["total_rub"]} ₽')
        if not snapshot['orders']:
            lines.append('Учебный заказ показан, но не подтверждён.' if snapshot['shown_order']
                         else 'Учебного заказа нет.')
        for booking in reversed(snapshot['bookings']):
            when = datetime.fromisoformat(booking['starts_at']).astimezone(ZoneInfo('Europe/Moscow'))
            lines.append(f'Учебная бронь № {booking["id"]}: {count_ru(booking["guests"], "гость")}, '
                         f'{when.strftime("%d.%m в %H:%M")} — {BOOKING_STATUS.get(booking["status"], booking["status"])}')
        if not snapshot['bookings'] and snapshot['shown_booking']:
            lines.append('Учебная бронь показана, но не подтверждена.')
        lines.append(f'Реплик гостя: {turns} из {MAX_TURNS}.')
        context.update(pending=None, control=None, reported=True)
        self.save_context(chat, context)
        rows = [[{'text': 'Ещё раз', 'callback_data': 'demo:s:' + scenario['id']},
                 {'text': 'Выбрать сценарий', 'callback_data': 'demo:page:0'}]]
        if not context.get('ended') and turns < MAX_TURNS:
            rows.append([{'text': 'Продолжить разговор', 'callback_data': 'demo:next'}])
        return self.decorate({'text': '\n'.join(lines), 'mode': 'paradnaya_simulation', 'photo_ids': [],
            'reply_markup': {'inline_keyboard': rows},
            'trace': {'path': 'scenario_summary', 'client': scenario['id'], 'goal_reached': reached,
                      'turns': turns}}, 'test')

    def finished(self, context, scenario):
        """The goal is reached for the first time, or the turns are over."""
        return (context.get('turns', 0) >= MAX_TURNS or (not context.get('reported')
                and scenario_catalog.goal_reached(scenario, self.snapshot(context))))

    def stale_step(self):
        return self.decorate({'text': 'Эта реплика уже использована или относится к другому разговору. '
            'Продолжите с последнего сообщения или выберите «Сценарий» через /start.',
            'mode': 'paradnaya_simulation', 'photo_ids': [],
            'trace': {'path': 'stale_client_question'}}, 'test')

    def scenario_step(self, customer, chat, action, token, request_id):
        """«Другая реплика», «Своя реплика», «Завершить» of the latest step only."""
        context = self.context(chat)
        if not self.owned(context, customer) or not token or context.get('control') != token:
            return self.stale_step()
        scenario = self.scenario(context.get('scenario', 'angry'))
        if scenario is None:
            return self.client_menu()
        self.audit_customer = context['customer']
        pending = context.get('pending')
        suggested = isinstance(pending, dict) and bool(pending.get('question'))
        if action == 'other':
            if not suggested:
                return self.stale_step()
            self.reject_pending(context)
            return self.propose(chat, context, scenario)
        if action == 'own':
            context['own'] = request_id
            self.save_context(chat, context)
            rows = self.step_buttons(token, line=suggested)
            rows[-1] = rows[-1][1:]  # «Своя реплика» is already waiting.
            return self.decorate({'text': 'Напишите реплику гостя следующим сообщением — оно уйдёт хозяйке кафе. '
                'Любая кнопка или команда отменит ожидание.', 'mode': 'paradnaya_simulation', 'photo_ids': [],
                'reply_markup': {'inline_keyboard': rows}, 'trace': {'path': 'own_line_wait'}}, 'test')
        # «Завершить»: nothing of this scenario can be confirmed afterwards.
        context.update(ended=True, host_buttons={})
        result = self.summary(chat, context, scenario)
        self.abandon_consent(self.sandbox, context['customer'])
        return result

    def take_own(self, customer, chat):
        """Any next action ends the wait for the owner's line.
        -> the update ID of its «Своя реплика» press, None when not waiting."""
        context = self.context(chat)
        if not self.owned(context, customer) or context.get('own') is None:
            return None
        own, context['own'] = context['own'], None
        self.save_context(chat, context)
        return own

    def notice_messages(self, chat, update_id):
        """Delivered message IDs of one «Напишите реплику» notice."""
        import json
        row = self.journal.db.execute('SELECT delivered FROM dialogue_audit WHERE chat_id=? AND update_id=?',
                                      (chat, update_id)).fetchone()
        return {item.get('message_id') for item in json.loads(row[0] or '[]')} if row else set()

    def bind_host_buttons(self, chat, reply):
        """Keep the original core action private and scope its UI token to demo."""
        result = copy.deepcopy(reply)
        rows = result.get('reply_markup', {}).get('inline_keyboard', [])
        if not rows:
            return result
        context = self.context(chat)
        if not isinstance(context, dict) or context.get('customer') != self.audit_customer:
            raise ValueError('Host conversation changed')
        mapping = context.setdefault('host_buttons', {})
        if not isinstance(mapping, dict):
            raise ValueError('Invalid host button store')
        import uuid
        for row in rows:
            for button in row:
                action = button['callback_data']
                if (not isinstance(action, str) or not action.startswith('p:')
                        or not 1 <= len(action.encode('utf-8')) <= 64):
                    raise ValueError('Invalid host callback action')
                token = uuid.uuid4().hex[:16]
                mapping[token] = action
                button['callback_data'] = 'demo:host:' + token
        context['host_buttons'] = dict(list(mapping.items())[-100:])
        self.save_context(chat, context)
        return result

    def answer_question(self, customer, chat, token):
        context = self.context(chat)
        if (not self.owned(context, customer) or not context.get('pending')
                or context['pending']['token'] != token or not context['pending'].get('question')):
            return self.stale_step()
        return self.host_turn(chat, context, context['pending']['question'], pressed=True)

    def pressed_at(self, customer):
        """Time of a pressed line for the host's «written after delivery» rule.

        A callback has no Telegram date. The pressed token exists only in a
        message shown with or after the live step, so the press is later than
        its delivery receipt; whole-second clocks need two seconds for that.
        None (the rule stays as it was) without a receipt: an unknown delivery
        is never turned into a seen one."""
        if not self.verified():
            return None
        from datetime import datetime
        import time
        shown = [datetime.fromisoformat(ack['acknowledged_at']).timestamp()
                 for _, ack in self.sandbox._live_step_acks(self.sandbox.store.get_session(customer))
                 if isinstance(ack, dict) and isinstance(ack.get('acknowledged_at'), str)]
        return max(int(time.time()), int(max(shown)) + 2) if shown else None

    def host_turn(self, chat, context, question, *, pressed=False, own=None):
        """One guest line, suggested or the owner's own, to the training host."""
        self.audit_customer = context['customer']
        context.update(pending=None, control=None, own=None)
        self.save_context(chat, context)  # Consume before any host mutation; never replay an unknown send.
        sent_at = getattr(self.sandbox, 'current_turn_sent_at', None)
        reply_to = getattr(self.sandbox, 'current_turn_reply_to', None)
        try:  # The host keeps her own model and limits: the same bot as in an order.
            if pressed:
                self.sandbox.current_turn_sent_at = self.pressed_at(self.audit_customer)
            elif type(reply_to) is int and reply_to in self.notice_messages(chat, own):
                # The owner answered the «Напишите реплику» notice itself.
                self.sandbox.current_turn_reply_to = None
            reply = self.sandbox.handle(self.audit_customer, question)
        finally:
            self.sandbox.current_turn_sent_at = sent_at
            self.sandbox.current_turn_reply_to = reply_to
        self.remember_turn(context, question, reply['text'])
        self.save_context(chat, context)
        try:
            self.note_shown(context)
            scenario = self.scenario(context.get('scenario', 'angry'))
            result = (self.summary(chat, context, scenario) if self.finished(context, scenario)
                      else self.propose(chat, context, scenario))
        except Exception:
            # The host may have prepared a quote or committed a prior consent.
            # Never rerun it or hide its result because the next synthetic client
            # generation failed. No exception content enters the transcript.
            result = self.client_unavailable(chat, context)
        client_trace = copy.deepcopy(result.get('trace', {}))
        shown = question if len(question) <= LINE_LIMIT else question[:LINE_LIMIT] + '…'
        prefix = BANNER + '\nКлиент: ' + shown + '\n\nХозяйка кафе: '
        result['text'] = prefix + reply['text'] + '\n\n' + result['text'].split('\n', 1)[-1]
        result['photo_ids'] = reply.get('photo_ids', [])
        # These private fields originate only from this code-owned host reply.
        # The adapter verifies its exact span before any send and uses only
        # confirmed host characters for the host's conversational memory.
        result['_host_delivery'] = {'input_text': question, 'text': reply['text'],
                                    'text_start': len(prefix)}
        if isinstance(reply.get('_pending_action_id'), str):
            result['_pending_action_id'] = reply['_pending_action_id']
        if isinstance(reply.get('_model_reply_raw'), str):
            result['_host_model_reply_raw'] = reply['_model_reply_raw']
        host_keyboard = self.bind_host_buttons(chat, reply).get('reply_markup', {}).get('inline_keyboard', [])
        if host_keyboard:
            # Preserve the generated-question button first, and retain the host's
            # separately scoped confirm/cancel controls. They never target live.
            result.setdefault('reply_markup', {}).setdefault('inline_keyboard', []).extend(host_keyboard)
            self.fit_keyboard(result)
        result['trace']['host'] = copy.deepcopy(reply.get('trace', {}))
        result['trace']['synthetic_client'] = client_trace
        result['trace']['host_effects'] = reply.get('trace', {}).get('effects', [])
        result['trace']['answered_question'] = question
        return result

    @staticmethod
    def fit_keyboard(result):
        """Telegram transport accepts 25 rows; a long basket may fill them."""
        rows = result['reply_markup']['inline_keyboard']
        if len(rows) > 25:
            own = [b for row in rows for b in row if not b['callback_data'].startswith('demo:host:')]
            host = [row for row in rows if row[0]['callback_data'].startswith('demo:host:')]
            result['reply_markup']['inline_keyboard'] = [own] + host[:24]

    def host_callback(self, customer, chat, value):
        """Route an actual host button to its owned simulation session only."""
        context = self.context(chat)
        if (not self.owned(context, customer) or not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{16}', value)
                or not isinstance(context.get('host_buttons'), dict)
                or value not in context['host_buttons']):
            return self.decorate({'text': 'Эта кнопка относится к другому учебному разговору.',
                'mode': 'paradnaya_simulation', 'photo_ids': [],
                'trace': {'path': 'stale_host_callback'}}, 'test')
        self.audit_customer = context['customer']
        action = context['host_buttons'][value]
        if not isinstance(action, str) or not action.startswith('p:'):
            raise ValueError('Invalid stored host action')
        result = self.sandbox.handle_callback(self.audit_customer, action)
        from .dialogue_audit import callback_action
        public_action = callback_action(action)
        result.setdefault('trace', {})['host_callback_action'] = public_action
        # A host button is a real turn in this simulation. Its outcome replaces
        # the precomputed next question; never ask an old 'Да' after a commit.
        # Replayed controls still use core idempotency, but cannot overwrite a
        # newer synthetic question or add duplicate conversational turns.
        handled = context.get('handled_host_buttons', [])
        token, outcome = context.get('control'), None
        if value not in handled:
            labels = {'p:confirm': 'Подтверждаю заказ', 'p:cancel': 'Подтверждаю отмену заказа',
                      'p:bookconfirm': 'Подтверждаю заявку на столик',
                      'p:bookcancel': 'Подтверждаю отмену заявки',
                      'p:recipe': 'Подтверждаю изменение рецепта'}
            self.remember_turn(context, labels.get(public_action, 'Нажимаю кнопку хозяйки кафе'), result['text'])
            context['handled_host_buttons'] = (handled + [value])[-100:]
            token = self.new_token(context, pending=False)
            self.save_context(chat, context)
            try:
                self.note_shown(context)
                scenario = self.scenario(context.get('scenario', 'angry'))
                if self.finished(context, scenario):
                    outcome = self.summary(chat, context, scenario)
            except Exception:
                pass  # The action is done: an outcome failure must not hide its result.
            self.save_context(chat, context)
        decorated = self.decorate_host(self.bind_host_buttons(chat, result), 'test')
        rows = decorated.setdefault('reply_markup', {}).setdefault('inline_keyboard', [])
        if outcome is not None:
            decorated['text'] += '\n\n' + outcome['text'].split('\n', 1)[-1]
            decorated['trace']['scenario'] = copy.deepcopy(outcome['trace'])
            rows += outcome['reply_markup']['inline_keyboard']
        else:
            rows.append([{'text': 'Новая реплика', 'callback_data': 'demo:next'}])
            if token:
                rows += self.step_buttons(token, line=False)
        self.fit_keyboard(decorated)
        return decorated

    def handle(self, customer, chat, value, *, callback=False, request_id=None):
        self.audit_customer = customer
        mode = self.mode(chat)
        active = self.operator(chat)
        low = ' '.join(value.casefold().split())
        own = self.take_own(customer, chat)
        if not callback and re.match(r'^/start(?:@[a-z0-9_]+)?(?:\s|$)', low):
            pickup_before = self.live_pickup(customer)
            self.reset_selection(customer, chat, active)
            return active, self.welcome(self.cart_notice(customer, chat, pickup_before))
        notice_button = re.fullmatch(r'mode:(resume|restart):([0-9a-f]{16})', value) if callback else None
        if notice_button:
            return self.cart_notice_callback(customer, chat, notice_button[1], notice_button[2], mode, active)
        if own is not None and mode == 'test' and not callback and not value.lstrip().startswith('/'):
            # The owner's own guest line; its Telegram date and reply marker
            # stay those of this message, as for any live guest.
            return active, self.host_turn(chat, self.context(chat), value, own=own)
        text_selection={'сделать заказ': 'order', 'заказать': 'order',
                        'тестовый диалог': 'test', 'сценарий': 'test'}.get(low)
        observe=getattr(active,'semantic_guards','enforce')=='observe'
        selection = ({'mode:order': 'order', 'mode:test': 'test'}.get(value) if callback else
                     None if observe else text_selection)
        if selection:
            selected = self.sandbox if selection == 'test' else self.live
            pickup_before = self.live_pickup(customer)
            self.reset_selection(customer, chat, active, selected)
            active = selected
            with self.journal.db:
                self.journal.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                        ('dialogue_mode:' + str(chat), selection))
            if selection == 'test':return active, self.client_menu()
            greeting = self.order_greeting(customer)
            return active, self.decorate(self.with_cart_notice({'text': greeting,
                'mode': 'paradnaya', 'photo_ids': [], 'trace': {'path': 'order_conversation_selection'}},
                self.cart_notice(customer, chat, pickup_before)), selection)
        if callback and value.startswith('demo:'):
            profile = value.split(':', 1)[1]
            if mode == 'test':
                if profile in {'good', 'angry'}:  # buttons of the earlier messages
                    return active, self.start_scenario(customer, chat, request_id, profile)
                if profile == 'next':return active, self.next_question(customer, chat)
                action, _, argument = profile.partition(':')
                if action == 's':return active, self.start_scenario(customer, chat, request_id, argument)
                if action == 'page':
                    return active, self.client_menu(int(argument) if re.fullmatch(r'[0-9]{1,3}', argument) else 0)
                if action == 'ask':return active, self.answer_question(customer, chat, argument)
                if action in {'other', 'own', 'end'}:
                    return active, self.scenario_step(customer, chat, action, argument, request_id)
                if profile.startswith('host:'):return active, self.host_callback(customer, chat, profile[5:])
            return active, self.decorate({'text': 'Выберите «Сценарий» через /start.',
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
            if observe and text_selection:
                from .paradnaya_semantic import event
                event(result.setdefault('trace',{}),'mode_router','legacy_text_mode_selection')
        return active, self.decorate_host(result, mode, input_text=None if callback else value)
