"""«Сценарий»: guest scenarios on fakes. No network, no model, temp SQLite."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core import scenario_catalog
from core.dialogue_audit import callback_action
from core.dialogue_modes import BANNER, HISTORY_LIMIT, HOST_LIMIT, MAX_TURNS
from core.paradnaya import Operator
from core.provider import Provider, ProviderError
from core.telegram import Adapter, TelegramError, validated_keyboard

ROOT = Path(__file__).resolve().parents[1]
BOT, CHAT, OTHER = 777, 111, 222
SCENARIOS = scenario_catalog.load(ROOT)
STEP = ['Отправить', 'Другая реплика', 'Своя реплика', 'Завершить']


class Host:
    """The hostess model: an order act asks for the summary, the rest is talk."""
    def __init__(self):
        self.calls, self.photos = [], []

    def complete(self, messages):
        text = messages[-1]['content']
        self.calls.append(text)
        order = [{'op': 'checkout_request', 'evidence': text}] if text == 'Оформите заказ' else []
        return {'plan_version': 1, 'reply': 'Проверьте состав.' if order else 'Поняла.',
                'operations': order, 'photo_codes': list(self.photos)}


class Guest:
    """The client model: scripted lines, then numbered ones; records requests."""
    def __init__(self):
        self.lines, self.calls, self.down = [], [], None

    def complete(self, messages):
        self.calls.append(copy.deepcopy(messages))
        if self.down:
            raise self.down
        return {'reply': self.lines.pop(0) if self.lines else f'Вопрос номер {len(self.calls)}', 'done': False}


class HTTP:
    def __init__(self):
        self.sent, self.count, self.fail_photo = [], 0, None

    def request(self, method, params, files=None):
        self.count += 1
        if method == 'getMe':
            return {'id': BOT, 'is_bot': True}
        if method == 'getWebhookInfo':
            return {'url': ''}
        if method == 'sendMessage':
            self.sent.append(copy.deepcopy(params))
        if method == 'sendPhoto' and self.fail_photo:
            raise self.fail_photo
        return {'message_id': self.count, 'date': int(time.time())}


class Base(unittest.TestCase):
    guards = 'observe'

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='kofe-v29-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict('os.environ', {'KOFE_UNDERSTANDING': 'llm', 'KOFE_SEMANTIC_GUARDS': self.guards,
                                        'KOFE_EXPECTED_BOT_ID': '', 'KOFE_EXPECTED_BOT_USERNAME': ''})
        env.start()
        self.addCleanup(env.stop)
        self.host, self.guest, self.http, self.uid = Host(), Guest(), HTTP(), 0
        self.live = Operator(ROOT/'data/paradnaya.json', self.root/'live.sqlite', llm=self.host, staff_ids=[])
        self.sandbox = Operator(ROOT/'data/paradnaya.json', self.root/'sandbox.sqlite', llm=self.host, staff_ids=[])
        self.addCleanup(self.live.close)
        self.addCleanup(self.sandbox.close)
        self.adapter = Adapter(self.live, self.http, self.root/'journal.sqlite', ROOT, test_operator=self.sandbox)
        self.addCleanup(self.adapter.journal.close)
        self.adapter.modes.client_model = self.guest
        self.adapter.startup()

    def process(self, value, *, callback=False, chat=CHAT, date=None, expected='sent', **extra):
        self.uid += 1
        message = {'message_id': 100000 + self.uid, 'chat': {'id': chat, 'type': 'private'},
                   'from': {'id': chat, 'is_bot': False}, 'text': value, **extra}
        if date is not None:
            message['date'] = date
        update = {'update_id': self.uid, 'message': message}
        if callback:
            message['from'] = {'id': BOT, 'is_bot': True}
            update = {'update_id': self.uid, 'callback_query': {'id': str(self.uid), 'data': value,
                      'from': {'id': chat, 'is_bot': False}, 'message': message}}
        self.assertEqual(self.adapter.process(update), expected)
        self.assertEqual(self.adapter.process(copy.deepcopy(update)), 'duplicate')
        return self.http.sent[-1]

    def press(self, data, **kwargs):
        return self.process(data, callback=True, **kwargs)

    def write(self, text, **kwargs):
        """The owner types after everything already delivered (Telegram clock)."""
        kwargs.setdefault('date', int(time.time()) + 3)
        return self.process(text, **kwargs)

    @staticmethod
    def buttons(reply):
        return [b for row in reply.get('reply_markup', {}).get('inline_keyboard', []) for b in row]

    def labels(self, reply):
        return [b['text'] for b in self.buttons(reply)]

    def button(self, reply, label):
        return next(b['callback_data'] for b in self.buttons(reply) if b['text'] == label)

    def start(self, key='good', *lines, cart=True):
        self.guest.lines = list(lines)
        self.press('mode:test')
        reply = self.press('demo:s:' + key)
        if cart:
            self.sandbox._add(self.context()['customer'], [{'code': 'D05', 'quantity': 1, 'modifiers': []}])
        return reply

    def send(self):
        """Press «Отправить» of the latest message."""
        return self.press(self.button(self.http.sent[-1], 'Отправить'))

    def context(self, chat=CHAT):
        return self.adapter.modes.context(chat)

    def orders(self):
        return self.sandbox.store.list_orders(self.context()['customer'])

    def audit(self):
        return self.adapter.journal.audit.read(CHAT)[-1]

    def assert_live_untouched(self):
        for table in ('cafe_orders', 'table_bookings', 'booking_quotes'):
            self.assertEqual(self.live.store.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
        self.assertEqual(self.live.store.get_session(f'telegram:{BOT}:{CHAT}').get('cart', []), [])


class MenuTests(Base):
    def test_start_buttons_keep_old_callbacks(self):
        self.assertEqual(self.buttons(self.process('/start')), [
            {'text': 'Заказать', 'callback_data': 'mode:order'}, {'text': 'Сценарий', 'callback_data': 'mode:test'}])

    def test_pages_show_the_whole_catalogue_in_order(self):
        reply, seen, pages = self.press('mode:test'), [], 0
        while True:
            pages += 1
            self.assertEqual(reply['text'], 'Выберите сценарий:')
            rows = reply['reply_markup']['inline_keyboard']
            page = [b for row in rows for b in row if b['callback_data'].startswith('demo:s:')]
            self.assertLessEqual(len(page), 6)
            self.assertTrue(all(len(row) <= 2 for row in rows))
            seen += page
            if 'Ещё' not in self.labels(reply):
                break
            reply = self.press(self.button(reply, 'Ещё'))
        self.assertEqual(seen, [{'text': x['button'], 'callback_data': 'demo:s:' + x['id']} for x in SCENARIOS])
        self.assertEqual(pages, (len(SCENARIOS) + 5) // 6)
        self.assertEqual(self.labels(self.press(self.button(reply, 'Назад')))[0], SCENARIOS[6 * (pages - 2)]['button'])
        self.assertEqual(self.guest.calls, [])

    def test_unknown_page_and_scenario_show_the_menu(self):
        self.press('mode:test')
        for data in ('demo:page:99', 'demo:page:x', 'demo:page:-1', 'demo:s:nobody', 'demo:s:', 'demo:next'):
            self.assertEqual(self.press(data)['text'], 'Выберите сценарий:')
        self.assertEqual(self.guest.calls, [])

    def test_unusable_catalogue_is_said_honestly(self):
        with patch.object(scenario_catalog, 'load', side_effect=ValueError('bad')):
            reply = self.press('mode:test')
            self.assertIn('не загрузился', reply['text'])
            self.assertNotIn('reply_markup', reply)
            self.assertIn('не загрузился', self.press('demo:s:good')['text'])

    def test_scenario_buttons_do_nothing_outside_test_mode(self):
        for data in ('demo:s:good', 'demo:good', 'demo:page:1', 'demo:own:' + 'a' * 16):
            self.assertIn('Выберите «Сценарий» через /start', self.press(data)['text'])
        self.assertIsNone(self.context())
        self.assertEqual(self.guest.calls, [])

    def test_plain_mode_word_stays_guest_speech_in_observe(self):
        self.write('Сценарий')
        self.assertEqual(self.adapter.modes.mode(CHAT), 'order')


class EnforceMenuTests(Base):
    guards = 'enforce'

    def test_old_and_new_mode_words_select_the_mode(self):
        for word, mode in (('Сценарий', 'test'), ('заказать', 'order'), ('тестовый диалог', 'test'), ('Сделать  заказ', 'order')):
            self.write(word)
            self.assertEqual(self.adapter.modes.mode(CHAT), mode, word)


class ProposalTests(Base):
    def test_every_scenario_sends_persona_and_goal_to_the_client_model(self):
        self.press('mode:test')
        for item in SCENARIOS:
            reply = self.press('demo:s:' + item['id'])
            system = self.guest.calls[-1][0]['content']
            for field in ('persona', 'goal', 'style', 'traits'):
                self.assertIn(item[field], system)
            self.assertTrue(reply['text'].startswith(BANNER + '\n'))
            self.assertIn(item['button'], reply['text'])
            self.assertIn(item['goal'], reply['text'])
            self.assertIn(self.context()['pending']['question'], reply['text'])
            self.assertEqual(self.labels(reply), STEP)
            self.assertEqual(validated_keyboard(reply['reply_markup']), reply['reply_markup'])
            self.assertEqual(self.context()['scenario'], item['id'])
        self.assertEqual(self.host.calls, [])

    def test_old_client_buttons_start_their_scenarios(self):
        self.press('mode:test')
        for key in ('good', 'angry'):
            self.press('demo:' + key)
            self.assertEqual(self.context()['scenario'], key)

    def test_line_is_text_up_to_300_characters(self):
        line = ('Здравствуйте, расскажите подробно про каждый напиток ' * 5).strip()
        self.assertIn(line, self.start('good', line)['text'])
        self.assertEqual(self.context()['pending']['question'], line)
        self.send()
        self.assertIn(line, self.host.calls[-1])
        self.start('good', 'слово ' * 100)
        question = self.context()['pending']['question']
        self.assertLessEqual(len(question), 300)
        self.assertTrue(question.endswith('слово'))

    def test_other_line_replaces_only_the_suggestion(self):
        first = self.start('good', 'Можно латте?', 'Можно латте?', 'А раф есть?')
        second = self.press(self.button(first, 'Другая реплика'))
        self.assertIn('А раф есть?', second['text'])  # the same line again: asked once more
        self.assertEqual(len(self.guest.calls), 3)
        self.assertIn('Можно латте?', self.guest.calls[1][1]['content'])
        self.assertEqual(self.context()['history'], [])
        for label in STEP:  # every button of the older step is stale
            self.assertIn('уже использована', self.press(self.button(first, label))['text'])
        self.assertEqual(self.host.calls, [])
        self.assertIsNone(self.context().get('own'))
        self.press(self.button(second, 'Отправить'))
        self.assertEqual(self.context()['history'][0]['client'], 'А раф есть?')

    def test_consent_may_repeat_but_ordinary_line_may_not(self):
        self.start('five_table', 'Да', 'Да', 'Можно латте?', 'Можно латте?', 'С карамелью')
        self.send()
        self.assertEqual(self.context()['pending']['question'], 'Да')
        self.send()
        self.send()
        self.assertEqual(self.context()['pending']['question'], 'С карамелью')

    def test_command_from_the_client_model_never_becomes_a_line(self):
        self.start('good', '/clear')
        self.assertEqual(self.context()['pending']['question'], SCENARIOS[9]['first_lines'][0])

    def test_fallback_lines_then_honest_message(self):
        self.guest.down = ProviderError('private detail')
        reply, last = self.start('rush'), None
        for line in scenario_catalog.get('rush')['first_lines']:
            self.assertIn(line, reply['text'])
            self.assertIn('Nemotron сейчас не ответил', reply['text'])
            self.assertEqual(self.labels(reply), STEP)
            last, reply = reply, self.press(self.button(reply, 'Другая реплика'))
        self.assertIn('закончились', reply['text'])
        self.assertEqual(self.labels(reply), ['Своя реплика', 'Завершить'])
        self.assertNotIn('private detail', json.dumps(self.http.sent, ensure_ascii=False))
        token = self.context()['pending']['token']
        for data in (self.button(last, 'Отправить'), 'demo:ask:' + token, 'demo:other:' + token):
            self.assertIn('уже использована', self.press(data)['text'])
        self.assertEqual(self.host.calls, [])
        self.press('demo:own:' + token)  # the owner can still lead the scenario
        self.write('Есть эспрессо?')
        self.assertEqual(self.context()['history'][-1]['client'], 'Есть эспрессо?')

    def test_audit_keeps_no_token(self):
        reply = self.start()
        for label in STEP:
            self.assertRegex(callback_action(self.button(reply, label)), r'^demo:(ask|other|own|end)$')
        self.assertEqual(callback_action('demo:s:good'), 'demo:s')


class HistoryTests(Base):
    def test_fifteen_turns_reach_the_client_and_storage_is_bounded(self):
        original = self.sandbox.handle

        def long_reply(*args):
            result = original(*args)
            result['text'] = 'Очень длинный ответ хозяйки. ' * 100 + 'Отправить заказ?'
            return result
        self.sandbox.handle = long_reply
        reply = self.start('good', cart=False)
        for turn in range(1, MAX_TURNS + 1):
            reply = self.send()
            context = self.context()
            self.assertEqual((context['turns'], len(context['history'])), (turn, turn))
            self.assertLessEqual(sum(len(x['client']) + len(x['host']) for x in context['history']), HISTORY_LIMIT)
            self.assertLessEqual(len(context['history'][-1]['host']), HOST_LIMIT)
            self.assertTrue(context['history'][-1]['host'].endswith('Отправить заказ?'))
            if turn < MAX_TURNS:
                for said in context['history']:
                    self.assertIn(said['client'], self.guest.calls[-1][1]['content'])
        self.assertLess(len(json.dumps(self.context(), ensure_ascii=False).encode()), 64_000)
        # The fifteenth turn ends the scenario without one more client request.
        self.assertEqual(len(self.guest.calls), MAX_TURNS)
        self.assertIn('— не достигнута.', reply['text'])
        self.assertIn('Учебного заказа нет.', reply['text'])
        self.assertEqual(self.labels(reply), ['Ещё раз', 'Выбрать сценарий'])
        self.assertIn('не достигнута', self.press('demo:next')['text'])
        self.assertEqual(len(self.guest.calls), MAX_TURNS)

    def test_v28_context_goes_on_as_the_angry_client(self):
        self.press('mode:test')
        token = 'a' * 16
        self.adapter.modes.save_context(CHAT, {'customer': f'telegram:{BOT}:{CHAT}:demo:1',
            'history': [{'client': 'А дорого!', 'host': 'Латте 310 ₽.'}], 'pending': {'token': token, 'question': 'Ну и цены'}})
        reply = self.press('demo:ask:' + token)
        self.assertEqual(self.context()['turns'], 2)
        self.assertIn('А дорого!', self.guest.calls[-1][1]['content'])
        self.assertEqual(self.labels(reply)[:4], STEP)


class ConsentMixin:
    def quote(self, key='good', *after):
        """The order summary is shown and its delivery is acknowledged."""
        self.start(key, 'Оформите заказ', *after)
        reply = self.send()
        pending = self.sandbox.store.get_session(self.context()['customer'])['dialogue_state']['pending_action']
        self.assertEqual(pending['kind'], 'checkout_quote')
        self.assertTrue(pending['delivered_ack'])
        return reply

    def unknown_quote(self, *after):
        """The summary text arrived, the photo outcome is unknown."""
        self.start('good', 'Оформите заказ', *after)
        self.host.photos = ['D05']
        self.http.fail_photo = TelegramError('sendPhoto', uncertain=True)
        self.press(self.button(self.http.sent[-1], 'Отправить'), expected='uncertain')
        self.http.fail_photo, self.host.photos = None, []
        return self.http.sent[-1]

    def test_suggested_yes_registers_the_training_order_and_ends_with_the_outcome(self):
        self.quote('good', 'Да')
        reply = self.send()
        order, = self.orders()
        self.assertEqual((order['status'], order['total_rub']), ('pending', 310))
        self.assertIn('Хозяйка кафе:', reply['text'])
        self.assertIn('Цель: ' + SCENARIOS[9]['goal'] + ' — достигнута.', reply['text'])
        self.assertIn(f'Учебный заказ № {order["id"]}', reply['text'])
        self.assertIn('Сумма: 310 ₽', reply['text'])
        self.assertEqual(self.labels(reply)[:2], ['Ещё раз', 'Выбрать сценарий'])
        self.assertEqual(len(self.guest.calls), 2)
        # The outcome is UI: the hostess does not remember it as her own words.
        history = self.sandbox.store.get_session(self.context()['customer'])['history']
        self.assertNotIn('Итог сценария', history[-1]['content'])
        self.assert_live_untouched()
        before = self.context()['customer']
        self.press(self.button(reply, 'Ещё раз'))
        self.assertNotEqual(self.context()['customer'], before)
        self.assertEqual((self.context()['scenario'], self.orders()), ('good', []))
        self.assertEqual(self.press(self.button(reply, 'Выбрать сценарий'))['text'], 'Выберите сценарий:')

    def test_own_yes_after_delivery_registers(self):
        self.press(self.button(self.quote(), 'Своя реплика'))
        reply = self.write('Да')
        self.assertEqual(len(self.orders()), 1)
        self.assertIn('Клиент: Да\n\nХозяйка кафе: ', reply['text'])
        self.assertIn('— достигнута.', reply['text'])
        self.assert_live_untouched()

    def test_own_yes_as_reply_to_the_notice_registers(self):
        self.press(self.button(self.quote(), 'Своя реплика'))
        notice = self.audit()['delivered'][-1]['message_id']
        self.write('Да', reply_to_message={'message_id': notice, 'from': {'id': BOT, 'is_bot': True}})
        self.assertEqual(len(self.orders()), 1)

    def test_own_yes_as_reply_to_an_older_message_does_not(self):
        self.press(self.button(self.quote(), 'Своя реплика'))
        self.write('Да', reply_to_message={'message_id': 1, 'from': {'id': BOT, 'is_bot': True}})
        self.assertEqual(self.orders(), [])

    def test_own_yes_written_before_the_summary_does_not_count(self):
        self.press(self.button(self.quote(), 'Своя реплика'))
        self.write('Да', date=int(time.time()) - 30)
        self.assertEqual(self.orders(), [])

    def test_forwarded_yes_is_not_consent_and_the_wait_stays(self):
        self.press(self.button(self.quote(), 'Своя реплика'))
        self.write('Да', forward_origin={'type': 'user'})
        self.assertEqual(self.orders(), [])
        self.write('Да')
        self.assertEqual(len(self.orders()), 1)

    def test_host_button_confirms_and_shows_the_outcome_once(self):
        data = self.button(self.quote(), 'Подтвердить заказ')
        result = self.press(data)
        self.assertEqual(len(self.orders()), 1)
        self.assertIn('— достигнута.', result['text'])
        self.assertIn('Сумма: 310 ₽', result['text'])
        turns = self.context()['turns']
        self.assertNotIn('Итог сценария', self.press(data)['text'])  # a replay changes nothing
        self.assertEqual((len(self.orders()), self.context()['turns']), (1, turns))
        more = self.press(self.button(result, 'Продолжить разговор'))
        self.assertEqual(self.labels(more), STEP)
        self.assertNotIn('Итог сценария', self.press(self.button(more, 'Отправить'))['text'])
        self.assert_live_untouched()

    def test_token_is_spent_before_the_host_turn_even_if_it_crashes(self):
        for own in (False, True):
            with self.subTest(own=own):
                shown, seen = self.quote('good', 'Да'), []
                send = self.button(shown, 'Отправить')

                def crash(*args):
                    seen.append([self.context().get(key) for key in ('pending', 'control', 'own')])
                    raise RuntimeError('host crashed')
                if own:
                    self.press(self.button(shown, 'Своя реплика'))
                with patch.object(self.sandbox, 'handle', side_effect=crash):
                    if own:
                        self.write('Да', expected='failed')
                    else:
                        self.press(send, expected='failed')
                self.assertEqual(seen, [[None, None, None]])
                self.assertIn('уже использована', self.press(send)['text'])
                self.assertEqual(self.orders(), [])

    def test_finish_closes_the_open_summary(self):
        quote = self.quote()
        confirm, send = self.button(quote, 'Подтвердить заказ'), self.button(quote, 'Отправить')
        reply = self.press(self.button(quote, 'Завершить'))
        self.assertIn('— не достигнута.', reply['text'])
        self.assertIn('показан, но не подтверждён', reply['text'])
        self.assertEqual(self.labels(reply), ['Ещё раз', 'Выбрать сценарий'])
        calls = len(self.host.calls)
        self.assertIn('другому учебному разговору', self.press(confirm)['text'])
        self.assertIn('уже использована', self.press(send)['text'])
        self.assertEqual((self.orders(), len(self.host.calls)), ([], calls))
        self.assertIn('Итог сценария', self.press('demo:next')['text'])

    def test_scenario_notices_do_not_turn_an_unknown_summary_into_a_seen_one(self):
        confirm = self.button(self.unknown_quote(), 'Подтвердить заказ')
        self.assertEqual(self.host.calls, ['Оформите заказ'])
        self.press(self.button(self.http.sent[-1], 'Другая реплика'))
        self.press(self.button(self.http.sent[-1], 'Своя реплика'))
        self.assertEqual(self.host.calls, ['Оформите заказ'])
        self.press(confirm)
        self.assertEqual(self.orders(), [])

    def test_yes_after_an_unknown_summary_registers_nothing(self):
        self.press(self.button(self.unknown_quote('Да'), 'Отправить'))
        self.assertEqual(self.orders(), [])
        self.press(self.button(self.unknown_quote('Да'), 'Своя реплика'))
        self.write('Да')
        self.assertEqual(self.orders(), [])

    def test_outcome_failure_never_hides_the_host_reply(self):
        self.quote('good', 'Да')
        with patch.object(self.adapter.modes, 'summary', side_effect=RuntimeError('private detail')):
            reply = self.send()
        self.assertEqual(len(self.orders()), 1)
        self.assertIn('Хозяйка кафе:', reply['text'])
        self.assertNotIn('private detail', reply['text'])


class ObserveConsentTests(ConsentMixin, Base):
    def test_order_act_pressed_after_a_code_summary_counts(self):
        # A summary prepared by code accepts «Оформляйте» only when it is dated
        # after the delivery; pressing the delivered button is such a moment.
        self.quote('good', 'Оформляйте')
        customer = self.context()['customer']
        state = self.sandbox.store.get_session(customer)
        state['code_quote_key'] = state['quote_key']
        self.sandbox.store.save_session(customer, state, expected_version=state['version'])
        self.send()
        self.assertEqual(len(self.orders()), 1 if self.sandbox._verified() else 0)
        self.assertIsNone(self.sandbox.current_turn_sent_at)


class EnforceConsentTests(ConsentMixin, Base):
    guards = 'enforce'


class SameHostTests(Base):
    """The hostess of a scenario is the hostess of an order: model and limits."""
    def provider(self, error=None):
        provider, calls, talk = Provider('https://model.invalid/v1', 'host-model', 'key'), [], Host()

        def complete(used, messages):
            calls.append((used is provider, used.model, used.timeout, used.max_tokens, used.temperature))
            if error:
                raise error
            return talk.complete(messages)
        mock = patch.object(Provider, 'complete', complete)
        mock.start()
        self.addCleanup(mock.stop)
        self.live.llm = self.sandbox.llm = provider
        return provider, calls

    def order_then_scenario(self, calls, text='Расскажите про латте'):
        self.write(text)
        order = list(calls)
        calls.clear()
        order_row = self.audit()
        self.start('good', text, cart=False)
        self.send()
        return order, order_row

    def test_scenario_uses_the_timeout_and_max_tokens_of_an_order(self):
        provider, calls = self.provider()
        order, _ = self.order_then_scenario(calls)
        self.assertTrue(order)
        self.assertEqual(calls, order)
        self.assertEqual(calls[0], (True, 'host-model', 65, 950, 0.4))
        self.assertIs(self.sandbox.llm, provider)

    def test_client_model_keeps_its_own_limits(self):
        live, sandbox = self.live.llm, self.sandbox.llm
        self.live.llm = Provider('https://openrouter.ai/api/v1', 'host-model', 'key')
        try:
            client = type(self.adapter.modes)(self.live, self.sandbox, self.adapter.journal).client_model
        finally:
            self.live.llm, self.sandbox.llm = live, sandbox
        self.assertEqual((client.timeout, client.max_tokens), (12, 650))

    def test_host_failure_is_answered_as_in_an_order_and_the_line_is_not_repeated(self):
        for error in (ProviderError('private detail'), TimeoutError('private detail')):
            with self.subTest(error=type(error).__name__):
                _, calls = self.provider(error)
                order, order_row = self.order_then_scenario(calls)
                self.assertEqual(calls, order)  # no extra attempt for a scenario
                trace, expected = self.audit()['intended']['trace']['host'], order_row['intended']['trace']
                self.assertEqual((trace['path'], trace['understanding']['errors']),
                                 (expected['path'], expected['understanding']['errors']))
                self.assertEqual(trace['path'], 'llm_fallback')
                context, text = self.context(), self.http.sent[-1]['text']
                self.assertEqual([x['client'] for x in context['history']], ['Расскажите про латте'])
                self.assertNotEqual(context['pending']['question'], 'Расскажите про латте')
                self.assertIn('Хозяйка кафе:', text)
                self.assertNotIn('private detail', text)
                self.assertEqual(self.labels(self.http.sent[-1])[:4], STEP)
                self.assertEqual(self.orders(), [])

    def test_typing_is_shown_during_a_long_host_answer_and_ends_before_the_reply(self):
        events, typing = [], threading.Event()
        request, complete = self.http.request, self.host.complete

        class Transport:
            METHODS = {'sendChatAction'}

            def request(self, method, params, files=None):
                events.append(method)
                if method == 'sendChatAction':
                    typing.set()
                    return True
                return request(method, params, files)

        def slow(messages):
            self.assertTrue(typing.wait(5))  # shown while the hostess still thinks
            events.append('host finished')
            return complete(messages)
        self.start('good', 'Расскажите про латте', 'Спасибо', cart=False)
        shown = self.button(self.http.sent[-1], 'Отправить')
        self.adapter.transport, self.host.complete = Transport(), slow
        self.press(shown)
        self.assertLess(events.index('sendChatAction'), events.index('host finished'))
        self.assertLess(events.index('host finished'), events.index('sendMessage'))
        self.assertEqual(events.count('sendMessage'), 1)
        self.assertNotIn('sendChatAction', events[events.index('sendMessage'):])


class OwnLineTests(Base):
    def wait(self):
        self.start()
        reply = self.press(self.button(self.http.sent[-1], 'Своя реплика'))
        self.assertIn('следующим сообщением', reply['text'])
        self.assertEqual(self.labels(reply), ['Отправить', 'Другая реплика', 'Завершить'])
        self.assertIsNotNone(self.context()['own'])
        return reply

    def test_next_message_is_the_guest_line_and_only_that_one(self):
        self.wait()
        reply = self.write('У вас есть розетки?')
        self.assertEqual(self.host.calls, ['У вас есть розетки?'])
        self.assertEqual(self.context()['history'][-1]['client'], 'У вас есть розетки?')
        self.assertEqual(self.labels(reply)[:4], STEP)
        self.assertIn('У вас есть розетки?', self.guest.calls[-1][1]['content'])
        history = self.sandbox.store.get_session(self.context()['customer'])['history']
        self.assertEqual(history[-2]['content'], 'У вас есть розетки?')
        for word in (BANNER, 'Реплика гостя', 'Клиент:'):
            self.assertNotIn(word, history[-1]['content'])
        self.write('Это уже не реплика сценария')
        self.assertEqual(self.context()['turns'], 1)

    def test_mode_word_while_waiting_is_a_guest_line(self):
        self.wait()
        self.write('Заказать')
        self.assertEqual((self.adapter.modes.mode(CHAT), self.context()['turns']), ('test', 1))

    def test_start_is_not_intercepted(self):
        self.wait()
        self.assertEqual(self.labels(self.process('/start')), ['Заказать', 'Сценарий'])
        self.assertIsNone(self.context())
        self.write('Латте')
        self.assertIsNone(self.context())

    def test_command_is_not_intercepted_and_ends_the_wait(self):
        self.wait()
        self.process('/cart')
        self.assertEqual((self.context()['own'], self.context()['turns']), (None, 0))
        self.write('Поздно')
        self.assertEqual(self.context()['turns'], 0)

    def test_any_button_ends_the_wait(self):
        for data in ('demo:page:0', 'demo:ask:' + 'f' * 16, 'demo:host:' + 'f' * 16, 'm:t:p:cart', 'm:o:p:cart', 'demo:next'):
            with self.subTest(data=data):
                self.wait()
                self.press(data)
                self.assertIsNone(self.context()['own'])
                self.write('Поздно')
                self.assertEqual(self.context()['turns'], 0)

    def test_suggested_line_can_still_be_sent_instead(self):
        reply = self.wait()
        line = self.context()['pending']['question']
        self.press(self.button(reply, 'Отправить'))
        self.assertEqual((self.context()['history'][0]['client'], self.context()['own']), (line, None))

    def test_wait_belongs_to_one_chat_and_survives_restart(self):
        self.wait()
        self.press('mode:test', chat=OTHER)
        self.press('demo:own:' + self.context()['control'], chat=OTHER)
        self.write('Чужая реплика', chat=OTHER)
        self.assertIsNone(self.context(OTHER))
        self.assertEqual(self.context()['turns'], 0)
        other = Adapter(self.live, self.http, self.root/'journal.sqlite', ROOT, test_operator=self.sandbox)
        self.addCleanup(other.journal.close)
        other.modes.client_model = self.guest
        other.startup()
        self.adapter = other
        self.write('Реплика после перезапуска')
        self.assertEqual(self.context()['history'][-1]['client'], 'Реплика после перезапуска')

    def test_long_own_line_reaches_the_host_whole(self):
        self.wait()
        line = ('Расскажите про десерты. ' * 40).strip()
        reply = self.write(line)
        self.assertEqual(self.host.calls[-1], line)
        self.assertLessEqual(len(self.context()['history'][-1]['client']), 600)
        self.assertIn('…\n\nХозяйка кафе:', reply['text'])


class OutcomeTests(Base):
    def test_table_is_in_the_outcome_and_the_missing_order_is_named(self):
        reply = self.start('five_table', cart=False)
        customer, store = self.context()['customer'], self.sandbox.store
        starts_at = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(time.time() + 7200))
        store.create_booking(customer, store.prepare_booking(customer, 5, starts_at))
        result = self.press(self.button(reply, 'Отправить'))
        self.assertNotIn('Итог сценария', result['text'])
        result = self.press(self.button(result, 'Завершить'))
        self.assertIn('— не достигнута.', result['text'])
        self.assertRegex(result['text'], r'Учебная бронь № \d+: 5 гостей, \d\d\.\d\d в \d\d:\d\d')
        self.assertIn('Учебного заказа нет.', result['text'])
        self.assert_live_untouched()

    def test_goal_is_proved_by_the_store_not_by_words(self):
        reply = self.start('good', cart=False)
        original = self.sandbox.handle

        def claim(*args):
            result = original(*args)
            result['text'] = 'Заказ оформлен, номер 5, сумма 310 ₽.'
            return result
        self.sandbox.handle = claim
        self.assertNotIn('Итог сценария', self.press(self.button(reply, 'Отправить'))['text'])

    def test_keyboard_of_a_long_basket_fits_the_transport_limit(self):
        result = {'reply_markup': {'inline_keyboard': [
            [{'text': str(i), 'callback_data': 'demo:host:' + 'a' * 16}] for i in range(24)]
            + [[{'text': 'b', 'callback_data': 'demo:next'}], [{'text': 'c', 'callback_data': 'demo:next'}]]}}
        self.adapter.modes.fit_keyboard(result)
        rows = validated_keyboard(result['reply_markup'])['inline_keyboard']
        self.assertEqual((len(rows), [b['text'] for b in rows[0]]), (25, ['b', 'c']))


if __name__ == '__main__':
    unittest.main()
