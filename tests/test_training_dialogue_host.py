"""Simulation host delivery/ACK/trace isolation. Fake HTTP/model and temp SQLite."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.paradnaya_wording import variants as phrase_variants
from core.provider import ProviderError
from core.telegram import Adapter, TelegramError
from core.dialogue_audit import (callback_action, sanitize_host_trace,
                                 sanitize_client_trace, summarize_dialogues,
                                 sanitize_plan_trace, sanitize_slot_snapshot)

ROOT = Path(__file__).resolve().parents[1]
BOT = 777
CHAT = 111


class HostModel:
    def __init__(self):
        self.calls = []
        self.photos = []

    def complete(self, messages):
        text = messages[-1]['content']
        self.calls.append(text)
        operations = [{'op': 'checkout_request', 'evidence': text}] if text == 'Оформите заказ' else []
        return {'plan_version': 1, 'reply': 'Проверьте состав.' if operations else 'Поняла.',
                'operations': operations, 'photo_codes': list(self.photos)}


class SyntheticClient:
    def __init__(self):
        self.calls = 0
        self.fail_after_first = None

    def complete(self, messages):
        self.calls += 1
        if self.calls > 1 and self.fail_after_first:
            raise self.fail_after_first
        return {'reply': ['Оформите заказ', 'Да', 'Статус?', 'Ещё вопрос'][min(self.calls - 1, 3)]}


class HTTP:
    def __init__(self):
        self.calls = []
        self.texts = 0
        self.photos = 0
        self.fail_text_at = None
        self.fail_photo = None
        self.on_text = None

    def request(self, method, params, files=None):
        assert method in {'getMe', 'getWebhookInfo', 'sendMessage', 'sendPhoto', 'answerCallbackQuery'}
        self.calls.append((method, copy.deepcopy(params)))
        if method == 'getMe':
            return {'id': BOT, 'is_bot': True}
        if method == 'getWebhookInfo':
            return {'url': ''}
        if method == 'sendMessage':
            self.texts += 1
            if self.on_text:
                self.on_text()
            if self.fail_text_at == self.texts:
                raise TelegramError(method, code=400, uncertain=False)
        if method == 'sendPhoto':
            self.photos += 1
            if self.fail_photo:
                raise self.fail_photo
        return {'message_id': len(self.calls)}


class SimulationDelivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='kofe-fix-modes-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = patch.dict('os.environ', {'KOFE_UNDERSTANDING': 'llm', 'KOFE_SEMANTIC_GUARDS': 'observe',
                                            'KOFE_EXPECTED_BOT_ID': '', 'KOFE_EXPECTED_BOT_USERNAME': ''})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.model = HostModel()
        self.live = Operator(ROOT/'data/paradnaya.json', self.root/'live.sqlite', llm=self.model, staff_ids=[])
        self.sandbox = Operator(ROOT/'data/paradnaya.json', self.root/'sandbox.sqlite', llm=self.model, staff_ids=[])
        self.addCleanup(self.live.close)
        self.addCleanup(self.sandbox.close)
        self.http = HTTP()
        self.adapter = Adapter(self.live, self.http, self.root/'journal.sqlite', ROOT, test_operator=self.sandbox)
        self.addCleanup(self.adapter.journal.close)
        self.client = SyntheticClient()
        self.adapter.modes.client_model = self.client
        self.adapter.startup()
        self.uid = 0

    def update(self, value, *, callback=False, chat=CHAT):
        self.uid += 1
        message = {'message_id': self.uid, 'chat': {'id': chat, 'type': 'private'},
                   'from': {'id': chat, 'is_bot': False}, 'text': value}
        if not callback:
            return {'update_id': self.uid, 'message': message}
        message['from'] = {'id': BOT, 'is_bot': True}
        return {'update_id': self.uid, 'callback_query': {'id': str(self.uid), 'data': value,
                 'from': {'id': chat, 'is_bot': False}, 'message': message}}

    def send(self, value, *, callback=False, chat=CHAT, expected='sent'):
        update = self.update(value, callback=callback, chat=chat)
        self.assertEqual(self.adapter.process(update), expected)
        return self.adapter.journal.audit.read(chat)[-1]

    def setup_simulation(self):
        self.send('mode:test', callback=True)
        self.send('demo:angry', callback=True)
        context = self.adapter.modes.context(CHAT)
        self.customer = context['customer']
        self.sandbox._add(self.customer, [{'code': 'D05', 'quantity': 1, 'modifiers': []}])
        return context['pending']['token']

    def ask(self, *, expected='sent'):
        context = self.adapter.modes.context(CHAT)
        return self.send('demo:ask:' + context['pending']['token'], callback=True, expected=expected)

    def state(self):
        return self.sandbox.store.get_session(self.customer)

    def order_count(self):
        return len(self.sandbox.store.list_orders(self.customer))

    def host_button(self, audit, action):
        # Inspect actual delivered UI, not a fabricated core confirmation key.
        delivered_id = audit['delivered'][-1]['message_id']
        params = next(p for method, p in reversed(self.http.calls)
                      if method == 'sendMessage' and 'reply_markup' in p)
        self.assertGreater(delivered_id, 0)
        mapping = self.adapter.modes.context(CHAT)['host_buttons']
        return next(b['callback_data'] for row in params['reply_markup']['inline_keyboard'] for b in row
                    if b['callback_data'].startswith('demo:host:')
                    and mapping[b['callback_data'].split(':')[-1]].startswith(action))

    def test_simulation_quote_ack_then_plain_yes_commits_only_sandbox(self):
        self.setup_simulation()
        quote = self.ask()
        pending = self.state()['dialogue_state']['pending_action']
        self.assertEqual(pending['kind'], 'checkout_quote')
        self.assertTrue(pending['delivered_ack'])
        self.assertEqual(quote['state_after']['structural']['pending']['delivered'], True)
        self.ask()
        self.assertEqual(self.order_count(), 1)
        self.assertEqual(self.sandbox.store.list_orders(self.customer)[0]['status'], 'pending')
        self.assertEqual(self.live.store.db.execute('SELECT COUNT(*) FROM cafe_orders').fetchone()[0], 0)
        self.assertEqual(self.sandbox.store.get_session(f'telegram:{BOT}:{CHAT}')['cart'], [])
        self.assertEqual(self.model.calls, ['Оформите заказ'])

    def test_enforce_simulation_also_acknowledges_actual_host_quote(self):
        self.live.semantic_guards = self.sandbox.semantic_guards = 'enforce'
        self.setup_simulation()
        self.ask()
        self.assertTrue(self.state()['dialogue_state']['pending_action']['delivered_ack'])
        self.ask()
        self.assertEqual(self.order_count(), 1)

    def test_host_confirmation_button_uses_demo_scope_and_replay_is_idempotent(self):
        self.setup_simulation()
        quote = self.ask()
        value = self.host_button(quote, 'p:confirm:')
        self.assertLessEqual(len(value.encode('utf-8')), 64)
        self.assertEqual(callback_action(value), 'demo:host:callback')
        first = self.send(value, callback=True)
        self.assertEqual(self.order_count(), 1)
        self.assertEqual(first['intended']['trace']['host_callback_action'], 'p:confirm')
        self.send(value, callback=True)
        self.assertEqual(self.order_count(), 1)
        self.assertEqual(self.live.store.db.execute('SELECT COUNT(*) FROM cafe_orders').fetchone()[0], 0)

    def test_old_simulation_button_cannot_act_in_new_context(self):
        self.setup_simulation()
        quote = self.ask()
        value = self.host_button(quote, 'p:confirm:')
        old_customer = self.customer
        self.send('demo:angry', callback=True)
        new_customer = self.adapter.modes.context(CHAT)['customer']
        self.assertNotEqual(old_customer, new_customer)
        row = self.send(value, callback=True)
        self.assertIn('другому учебному разговору', row['intended']['text'])
        self.assertEqual(self.sandbox.store.db.execute('SELECT COUNT(*) FROM cafe_orders').fetchone()[0], 0)
        self.assertEqual(self.sandbox.store.get_session(new_customer)['cart'], [])

    def test_foreign_chat_forged_and_other_mode_buttons_cannot_mutate(self):
        self.setup_simulation()
        quote = self.ask()
        value = self.host_button(quote, 'p:confirm:')
        self.send('mode:test', callback=True, chat=222)
        self.send(value, callback=True, chat=222)
        self.send('demo:host:' + 'f'*16, callback=True)
        self.send('mode:order', callback=True)
        self.send(value, callback=True)
        self.assertEqual(self.sandbox.store.db.execute('SELECT COUNT(*) FROM cafe_orders').fetchone()[0], 0)
        self.assertEqual(self.live.store.db.execute('SELECT COUNT(*) FROM cafe_orders').fetchone()[0], 0)

    def test_repeated_same_update_never_regenerates_or_resends(self):
        self.setup_simulation()
        token = self.adapter.modes.context(CHAT)['pending']['token']
        update = self.update('demo:ask:' + token, callback=True)
        self.assertEqual(self.adapter.process(update), 'sent')
        calls = len(self.http.calls)
        self.assertEqual(self.adapter.process(copy.deepcopy(update)), 'duplicate')
        self.assertEqual(len(self.http.calls), calls)
        self.assertEqual(self.model.calls, ['Оформите заказ'])

    def test_host_trace_and_raw_survive_nested_sanitization(self):
        self.setup_simulation()
        original = self.sandbox.handle
        secret = 'sk-' + 'sample-only-dummy-secret-1234567890'
        def inject(*args):
            result = original(*args)
            result['_model_reply_raw'] = 'host ' + secret
            result['trace']['pending_id'] = 'opaque-should-not-be-exported'
            result['trace']['plan']['operations'][0]['evidence'] = secret
            return result
        self.sandbox.handle = inject
        row = self.ask()
        intended = row['intended']
        host = intended['trace']['host']
        self.assertEqual(host['plan']['operations'][0]['op'], 'checkout_request')
        self.assertIn('semantic_guard', host)
        self.assertTrue(host['understanding']['model_called'])
        self.assertEqual(intended['trace']['synthetic_client']['client_question'], 'Да')
        self.assertIn('[REDACTED]', intended['host_model_reply_raw'])
        encoded = json.dumps(intended, ensure_ascii=False)
        self.assertNotIn(secret, encoded)
        self.assertNotIn('opaque-should-not-be-exported', encoded)
        self.assertNotIn('_host_delivery', encoded)
        self.assertNotIn(self.state()['quote_key'], encoded)

    def test_host_memory_has_only_real_speech_not_ui_or_next_client(self):
        self.setup_simulation()
        self.assertEqual(self.state().get('history', []), [])
        row = self.ask()
        history = self.state()['history']
        # entries also carry turn/source provenance.
        self.assertEqual({k: history[-2][k] for k in ('role', 'content')}, {'role': 'user', 'content': 'Оформите заказ'})
        self.assertEqual(history[-1]['role'], 'assistant')
        self.assertNotIn('Клиент:', history[-1]['content'])
        self.assertNotIn('Хозяйка кафе:', history[-1]['content'])
        self.assertNotIn('Злой клиент', history[-1]['content'])
        self.assertNotIn('Сценарий', history[-1]['content'])
        self.assertTrue(row['intended']['text'].startswith('Сценарий · учебный заказ\n'))

    def test_manual_test_mode_memory_also_excludes_banner(self):
        self.send('mode:test', callback=True)
        self.send('Привет')
        history = self.sandbox.store.get_session(f'telegram:{BOT}:{CHAT}')['history']
        self.assertEqual(history[-2]['content'], 'Привет')
        self.assertNotIn('Сценарий', history[-1]['content'])

    def test_next_client_expected_error_does_not_hide_host_quote(self):
        self.setup_simulation()
        self.client.fail_after_first = ProviderError('dummy unavailable')
        row = self.ask()
        # verified mode varies the question (data/phrase_variants.ru.json).
        from core.paradnaya_wording import variants
        self.assertTrue(any(q in row['intended']['text'] for q in variants('send_order_q')), row['intended']['text'])
        self.assertIn('Nemotron сейчас не ответил', row['intended']['text'])
        self.assertTrue(self.state()['dialogue_state']['pending_action']['delivered_ack'])
        value = self.host_button(row, 'p:confirm:')
        self.send(value, callback=True)
        self.assertEqual(self.order_count(), 1)

    def test_next_client_unexpected_error_does_not_reexecute_host(self):
        self.setup_simulation()
        self.client.fail_after_first = RuntimeError('dummy private failure')
        row = self.ask()
        self.assertNotIn('dummy private failure', json.dumps(row))
        self.assertTrue(self.state()['dialogue_state']['pending_action']['delivered_ack'])
        self.assertEqual(self.model.calls, ['Оформите заказ'])
        self.assertEqual(row['intended']['trace']['synthetic_client']['path'], 'client_generation_failed')

    def long_host(self):
        original = self.sandbox.handle
        def render_long(*args):
            result = original(*args)
            result['text'] = 'Длинная полезная речь. ' * 300 + result['text']
            return result
        self.sandbox.handle = render_long

    def test_ack_occurs_only_after_every_outer_text_chunk(self):
        self.setup_simulation()
        self.long_host()
        ack_during_send = []
        self.http.on_text = lambda: ack_during_send.append(bool(self.state()['dialogue_state']['pending_action']['delivered_ack']))
        before = self.http.texts
        self.ask()
        self.assertGreater(self.http.texts - before, 1)
        self.assertFalse(any(ack_during_send))
        self.assertTrue(self.state()['dialogue_state']['pending_action']['delivered_ack'])

    def test_partial_text_never_acknowledges_quote_or_remembers_ui(self):
        self.setup_simulation()
        self.long_host()
        self.http.fail_text_at = self.http.texts + 2
        self.ask(expected='partial')
        self.assertIsNone(self.state()['dialogue_state']['pending_action'])
        history = self.state()['history']
        # a partial/unknown delivery stores no assistant speech; the guest message stays the last entry.
        self.assertEqual(history[-1]['content'], 'Оформите заказ')
        self.assertFalse(any(x['role'] == 'assistant' and 'Длинная полезная речь.' in x['content'] for x in history))
        self.assertFalse(any('Хозяйка кафе:' in x['content'] for x in history))
        self.ask()
        self.assertEqual(self.order_count(), 0)

    def test_unknown_photo_does_not_authorize_later_yes(self):
        self.setup_simulation()
        self.model.photos = ['D05']
        self.http.fail_photo = TelegramError('sendPhoto', uncertain=True)
        self.ask(expected='uncertain')
        self.http.fail_photo = None
        self.ask()
        self.assertEqual(self.order_count(), 0)
        self.assertEqual(self.http.photos, 1)

    def test_known_photo_rejection_notice_is_preserved_in_host_memory(self):
        self.setup_simulation()
        self.model.photos = ['D05']
        self.http.fail_photo = TelegramError('sendPhoto', code=400, uncertain=False)
        row = self.ask(expected='partial')
        self.assertEqual(row['reason'], 'photo_rejected_notice_sent')
        self.assertIn('Фото сейчас не загрузилось', self.state()['history'][-1]['content'])
        self.assertNotIn('Злой клиент', self.state()['history'][-1]['content'])
        self.http.fail_photo = None
        self.ask()
        self.assertEqual(self.order_count(), 1)

    def test_memory_failure_is_audited_without_resend(self):
        self.setup_simulation()
        self.sandbox.reconcile_delivery = lambda *a, **k: (_ for _ in ()).throw(OSError('not logged'))
        before = self.http.texts
        row = self.ask()
        self.assertEqual(self.http.texts, before + 1)
        self.assertEqual(row['intended']['delivery_memory'], {'status': 'failed', 'automatic_resend': False})
        self.assertNotIn('not logged', json.dumps(row))

    def test_private_host_metadata_is_rejected_outside_owned_test_mode(self):
        self.live.handle = lambda customer, text: {'mode': 'paradnaya', 'text': 'fake', 'photo_ids': [],
            '_host_delivery': {'text_start': 0, 'text': 'fake', 'input_text': text}}
        before = self.http.texts
        self.send('Привет', expected='failed')
        self.assertEqual(self.http.texts, before)

    def test_host_button_map_is_bounded_and_invalid_core_action_rejected(self):
        self.setup_simulation()
        for _ in range(110):
            self.adapter.modes.bind_host_buttons(CHAT, {'text': 'ok', 'reply_markup': {
                'inline_keyboard': [[{'text': 'Корзина', 'callback_data': 'p:cart'}]]}})
        self.assertEqual(len(self.adapter.modes.context(CHAT)['host_buttons']), 100)
        with self.assertRaises(ValueError):
            self.adapter.modes.bind_host_buttons(CHAT, {'reply_markup': {
                'inline_keyboard': [[{'text': 'bad', 'callback_data': 'p:' + 'x'*63}]]}})

    def test_summary_reads_nested_host_plan_instead_of_next_client_trace(self):
        self.setup_simulation()
        self.ask()
        result = summarize_dialogues(self.root/'journal.sqlite', '2020-01-01T00:00:00+00:00', chat_id=CHAT)
        self.assertEqual(result['plan_rows'], 1)
        self.assertEqual(result['checkout_request_turns'], 1)

    def test_nested_trace_rejects_unknown_fields_and_wrong_types(self):
        result = sanitize_host_trace({'path': 'llm_first', 'nonce': 'hidden',
            'understanding': {'act': {}, 'veto': [], 'errors': ['not-a-code'], 'cost_usd': 'NaN'},
            'plan': {'operations': [{'op': 'checkout_request', 'evidence': 'hidden'}]},
            'semantic_guard': {'schema_version': 1, 'mode': 'observe', 'would_block': [],
                               'fact_errors': [], 'reply_edits': []}})
        self.assertNotIn('hidden', json.dumps(result))
        self.assertNotIn('act', result['understanding'])
        self.assertNotIn('cost_usd', result['understanding'])
        self.assertEqual(sanitize_client_trace({'path': {}, 'secret': 'hidden'}), {})

    def test_typed_read_and_recipe_offer_audit_keep_facts_without_evidence_or_nonce(self):
        value = sanitize_plan_trace({'operations': [
            {'op': 'cart_total'}, {'op': 'order_status', 'order_id': 3},
            {'op': 'offer_add', 'items': [{'code': 'D05', 'quantity': 1, 'recipe': [], 'evidence': 'hidden'}]},
            {'op': 'offer_recipe', 'target': 'L1', 'add': [], 'remove': ['syrup:caramel'], 'evidence': 'hidden', 'action_ref': 'opaque'}],
            'effects': ['recipe:prepare', 'status:read']})
        self.assertEqual([x['op'] for x in value['operations']], ['cart_total', 'order_status', 'offer_add', 'offer_recipe'])
        self.assertEqual(value['effects'], ['recipe:prepare', 'status:read'])
        self.assertNotIn('hidden', json.dumps(value))
        self.assertNotIn('opaque', json.dumps(value))
        snapshot = sanitize_slot_snapshot({'pending': {'kind': 'recipe_offer', 'revision': 1,
                                            'delivered': True, 'payload': {'id': 'opaque'}}})
        self.assertEqual(snapshot['pending'], {'kind': 'recipe_offer', 'revision': 1, 'delivered': True})

    def test_recipe_delivery_guard_keeps_customer_scope_and_known_delivery_requirement(self):
        customer = f'telegram:{BOT}:{CHAT}:demo:3'
        # Guard unit fixture is deliberately independent of the recipe executor:
        # baseline008 lacks recipe_offer in its state enum, but must still be
        # able to run this transport-only slice without importing WIP core.
        pending = {'kind': 'recipe_offer', 'revision': 7, 'generation': 2,
                   'delivered_ack': {'message_id': 123}}
        state = {'last_action': 'offer_recipe', 'dialogue_state': {'pending_action': pending}}
        after = {'last_action': 'offer_recipe', 'structural': {'generation': 2,
                 'pending': {'kind': 'recipe_offer', 'revision': 7, 'delivered': True}}}
        self.adapter.journal.audit.begin(10, CHAT, 'read', message_id=10)
        self.adapter.journal.audit.receipt(10, {'kind': 'text', 'message_id': 123}, text='Подтвердите рецепт')
        self.adapter.journal.audit.finish(10, 'sent', after=after)
        with patch.object(self.sandbox.store, 'get_session', return_value=state):
            self.assertTrue(self.adapter._consent_visible(self.sandbox, customer, CHAT, 11, 'offer_recipe'))
            self.assertFalse(self.adapter._consent_visible(self.sandbox, f'telegram:{BOT}:222:demo:3', CHAT, 11, 'offer_recipe'))
            self.assertFalse(self.adapter._consent_visible(self.sandbox, customer, CHAT, 11, 'not-a-step'))
            self.adapter.journal.audit.finish(10, 'uncertain')
            self.assertFalse(self.adapter._consent_visible(self.sandbox, customer, CHAT, 11, 'offer_recipe'))

    def unknown_quote_then_ui(self, mode):
        self.live.semantic_guards = self.sandbox.semantic_guards = mode
        self.setup_simulation()
        self.model.photos = ['D05']
        self.http.fail_photo = TelegramError('sendPhoto', uncertain=True)
        quote = self.ask(expected='uncertain')
        button = self.host_button(quote, 'p:confirm:')
        self.assertTrue(self.state()['dialogue_state']['pending_action']['delivered_ack'])
        self.assertFalse(self.adapter._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))
        self.http.fail_photo = None
        self.model.photos = []
        for ui in ('demo:next', 'demo:good', 'demo:host:' + 'f' * 16):
            row = self.send(ui, callback=True)
            self.assertEqual(row['status'], 'sent')
            self.assertFalse(self.adapter._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))
        before_photos = self.http.photos
        self.send(button, callback=True)
        self.assertEqual(self.order_count(), 0)
        self.assertEqual(self.http.photos, before_photos)
        self.assertEqual(self.live.store.db.execute('SELECT COUNT(*) FROM cafe_orders').fetchone()[0], 0)

    def test_unknown_host_quote_cannot_be_laundered_by_sent_ui_enforce(self):
        self.unknown_quote_then_ui('enforce')

    def test_unknown_host_quote_cannot_be_laundered_by_sent_ui_observe(self):
        self.unknown_quote_then_ui('observe')

    def test_sent_ui_does_not_remove_known_quote_authority_or_add_delivery_ack(self):
        self.setup_simulation()
        quote = self.ask()
        before = copy.deepcopy(self.state()['dialogue_state']['pending_action'])
        button = self.host_button(quote, 'p:confirm:')
        self.send('demo:next', callback=True)
        self.assertEqual(before, self.state()['dialogue_state']['pending_action'])
        self.assertTrue(self.adapter._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))
        self.send(button, callback=True)
        self.assertEqual(self.order_count(), 1)

    def test_guard_requires_exact_ack_receipt_not_another_sent_host_event(self):
        self.setup_simulation()
        quote = self.ask()
        pending = self.state()['dialogue_state']['pending_action']
        self.assertTrue(self.adapter._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))
        # A receipt outside this quote's audit row cannot stand in for delivery.
        self.sandbox.store.ack_pending_delivery(self.customer, pending['id'], {'message_id': 999999})
        self.send('demo:next', callback=True)
        self.assertFalse(self.adapter._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))
        self.sandbox.store.ack_pending_delivery(self.customer, pending['id'],
                                                {'message_id': pending['delivered_ack']['message_id']})
        # Same receipt, wrong shown revision: fail closed instead of trusting last_action.
        row = copy.deepcopy(quote['state_after'])
        row['structural']['pending']['revision'] += 1
        self.adapter.journal.audit.finish(quote['update_id'], 'sent', after=row)
        self.assertFalse(self.adapter._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))

    def test_audit_receipt_authority_survives_adapter_recreation_but_not_unknown(self):
        self.setup_simulation()
        quote = self.ask()
        other = Adapter(self.live, self.http, self.root/'journal.sqlite', ROOT, test_operator=self.sandbox)
        self.addCleanup(other.journal.close)
        other.startup()
        self.assertTrue(other._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))
        self.adapter.journal.audit.finish(quote['update_id'], 'uncertain')
        self.send('demo:next', callback=True)
        self.assertFalse(other._consent_visible(self.sandbox, self.customer, CHAT, self.uid + 1, 'quote'))

    def test_host_button_updates_client_history_invalidates_old_question_once(self):
        self.setup_simulation()
        quote = self.ask()
        before = self.adapter.modes.context(CHAT)
        old_question = before['pending']['token']
        button = self.host_button(quote, 'p:confirm:')
        result = self.send(button, callback=True)
        after = self.adapter.modes.context(CHAT)
        self.assertIsNone(after['pending'])
        self.assertEqual(after['history'][-1]['client'], 'Подтверждаю заказ')
        self.assertIn('Заказ', after['history'][-1]['host'])
        for question in phrase_variants('send_order_q'):self.assertNotIn(question, after['history'][-1]['host'])
        self.assertIn('demo:next', json.dumps(self.http.calls[-1], ensure_ascii=False))
        self.assertNotIn('Новая реплика', self.state()['history'][-1]['content'])
        self.send('demo:ask:' + old_question, callback=True)
        self.assertEqual(self.order_count(), 1)
        self.assertEqual(self.model.calls, ['Оформите заказ'])
        self.send('demo:next', callback=True)
        regenerated = self.adapter.modes.context(CHAT)
        self.assertIsNotNone(regenerated['pending'])
        self.assertEqual(regenerated['history'], after['history'])
        self.send(button, callback=True)
        self.assertEqual(self.order_count(), 1)
        self.assertEqual(self.adapter.modes.context(CHAT)['history'], regenerated['history'])
        self.assertEqual(self.adapter.modes.context(CHAT)['pending'], regenerated['pending'])


if __name__ == '__main__':
    unittest.main()
