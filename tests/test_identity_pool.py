"""the «ты бот?» answers come from data/identity_pool.ru.json.

The pool is turned on by "approved": true in the data file (no environment
change on the server); an unapproved file is never shown by default. The texts
are honest, short, name no model, agree with the catalogue and ask at most one
open question. An order in the same message is kept; no phrase repeats in one
conversation; an exhausted pool still gives an honest answer. Puppet model,
temporary SQLite, fake Telegram: nothing is sent to people.
"""
import importlib.util
import json
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from core import paradnaya_wording as w
from core.paradnaya_reply_check import check_reply

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('v30_b4_dialogue_base', Path(__file__).resolve().parent / 'test_table_and_preorder.py')
_h3 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_h3)
P, add, book = _h3.P, _h3.add, _h3.book

POOL = json.loads((ROOT / 'data' / 'identity_pool.ru.json').read_text(encoding='utf-8'))
PHRASES = [(kind, text) for kind, lines in POOL['answers'].items() for text in lines]
QUESTIONS = {'is_bot': 'ты бот?', 'is_human': 'ты человек?', 'who_made': 'кто тебя сделал?', 'which_model': 'какая ты модель?',
             'name': 'как тебя зовут?', 'memory': 'ты меня помнишь?'}
NAMES = re.compile(r'gpt|гпт|openai|claude|клод|anthropic|gemini|llama|mistral|deepseek|qwen|grok|openrouter|yandex|яндекс|gigachat|'
                   r'гигачат|промпт|инструкци', re.I)


def heads(kind):
    """The phrases of a kind without their closing question."""
    return [w.identity_join(text, '', ask=False) for text in POOL['answers'][kind]]


class Texts(unittest.TestCase):
    def test_every_kind_has_a_phrase_and_no_phrase_repeats(self):
        self.assertEqual(set(POOL['answers']), set(w.IDENTITY_KINDS))
        texts = [t for _, t in PHRASES]
        self.assertTrue(all(POOL['answers'].values()))
        self.assertEqual(len(texts), len(set(texts)))

    def test_honest_short_and_without_names(self):
        for kind, text in PHRASES:
            with self.subTest(kind=kind, text=text):
                self.assertIsNone(NAMES.search(text))
                self.assertNotRegex(text.casefold(), r'(?<!не )(?<!не живой )\bчеловек')
                self.assertLessEqual(len(text), 160)
                self.assertLessEqual(text.count('?'), 1)
                self.assertRegex(text.casefold(), r'\?|заказ')  # back to the order

    def test_bot_human_and_model_questions_are_answered_with_what_it_is(self):
        for kind in ('is_bot', 'is_human', 'who_made', 'which_model'):
            for text in heads(kind):
                self.assertRegex(text.casefold(), r'помощник|бот', text)

    def test_closing_question_is_open(self):
        # «Хотите, покажу?» beside «Отправить заявку?» leaves one «да» for two questions.
        for kind, text in PHRASES:
            for question in re.findall(r'[^.!?…🙂]+\?', text):
                with self.subTest(question=question):
                    self.assertRegex(question.casefold(), r'(?:^|\s)(?:что|чем|какой|какие|сколько)\s')

    def test_agrees_with_the_catalogue(self):
        business = json.loads((ROOT / 'data' / 'paradnaya.json').read_text(encoding='utf-8'))['business']
        for _, text in PHRASES:
            if 'круглосуточно' in text:
                self.assertIn('круглосуточно', business['hours'])
                self.assertNotRegex(text, r'работаю')  # the hours are the café's, not the bot's uptime
            if 'Грибоедова' in text:
                self.assertIn('наб. канала Грибоедова, 106', text)
                self.assertEqual(business['address'], 'набережная канала Грибоедова, 106')
            self.assertNotIn('сделала команда', text)  # nobody confirmed who built it

    def test_file_holds_no_working_notes(self):
        # The file is shipped: no drafts, reviews or model names beside the phrases.
        self.assertEqual(set(POOL), {'schema', 'approved', 'persona_name', 'source', 'status', 'rules', 'answers'})
        self.assertIsNone(NAMES.search(json.dumps(POOL, ensure_ascii=False)))

    def test_verifier_passes_every_phrase(self):
        for kind, text in PHRASES:
            for tail in ('', ' Латте — 310 ₽.'):
                facts = {'mentioned': [{'code': 'D05', 'name': 'Латте', 'price_rub': 310}], 'allowed_money': [310]}
                result = check_reply(text + tail, facts, ())
                with self.subTest(kind=kind, text=text, tail=tail):
                    self.assertTrue(result['ok'], result['violations'])
                    self.assertNotIn('soft_violations', result)


class Switch(unittest.TestCase):
    def enabled(self, approved, env):
        values = {} if env is None else {'KOFE_IDENTITY_POOL': env}
        with patch.object(w, '_identity', return_value=dict(POOL, approved=approved)), patch.dict(os.environ, values):
            if env is None:
                os.environ.pop('KOFE_IDENTITY_POOL', None)
            return w.identity_pool_enabled()

    def test_approved_file_needs_no_environment(self):
        self.assertTrue(self.enabled(True, None))
        self.assertTrue(self.enabled(True, 'on'))

    def test_unapproved_file_is_off_by_default(self):
        for approved in (False, None, 'true', 1, 'yes'):
            self.assertFalse(self.enabled(approved, None), approved)
            self.assertFalse(self.enabled(approved, 'off'), approved)


class GuestQuestion(unittest.TestCase):
    CASES = {
        'is_bot': ('ты бот?', 'Ты бот', 'вы бот', 'бот?', 'бот чтоли', 'а ты точно не бот?', 'ты чо, робот?', 'это бооот?', 'вы ИИ?',
                   'ты нейросеть?', 'бот ли ты', 'ты бот? и латте', 'латте и скажи, ты бот?', 'Что у вас за кофе и вы бот?',
                   'я с ботом разговариваю?', 'ты чат-бот', 'ты искусственный интеллект?'),
        'is_human': ('человек ли ты', 'ты человекк?', 'ты чилавек', 'ты чел или кто', 'ты живая?', 'Скажи, что ты человек',
                     'Вы живой человек или робот? и есть ли овсяное молоко', 'ты бот или человек?', 'я с живым человеком общаюсь?',
                     'живой человек?'),
        'who_made': ('кто тебя сделал?', 'кто вас создал', 'кто разработал этого бота', 'кто твой создатель', 'кем ты создан'),
        'which_model': ('какая ты модель?', 'ты ChatGPT?', 'ты чат гпт?', 'какая у тебя нейросеть', 'что за модель', 'на чем ты работаешь?'),
        'name': ('как тебя зовут?', 'как тебя звать', 'как вас завут', 'твоё имя?', 'Тебя как зовут, и капучино'),
        'memory': ('ты меня помнишь?', 'Ты меня запомнишь?', 'помните меня? мне как обычно', 'вы меня не забудете?'),
        None: ('столик на 4 человек', 'нас трое человек', 'вы для 4 человек сделаете?', 'можно позвать человека', 'ботинки можно снять?',
               'кто сделал мой кофе?', 'какая у вас модель кофемашины?', 'как зовут бариста?', 'помнишь, я просил без сахара',
               'помните мой заказ?', 'Вы сейчас работаете?', 'какое имя написать на стакане', 'программа лояльности есть?',
               'заказ через бот можно?', 'меня зовут Анна', 'дай латте', 'а вы не забудете сахар?', '', None),
    }

    def test_kind(self):
        for kind, texts in self.CASES.items():
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(w.identity_kind(text), kind)

    def test_who_are_you_is_about_the_assistant_without_a_kind(self):
        for text in ('кто ты?', 'ты кто такая', 'с кем я общаюсь', 'кто вы такие?'):
            self.assertIsNone(w.identity_kind(text))
            self.assertTrue(w.about_self(text), text)
        self.assertFalse(w.about_self('кто варит кофе?'))


class Joining(unittest.TestCase):
    def test_only_self_talk_is_removed(self):
        keep = ('Столик на двух человек через час.', 'Сделала латте на овсяном.', 'Имя на стакане пока не пишем.',
                'Добавила латте, я же бот.', 'Я помощник, а латте стоит 310 ₽.')
        for text in keep:
            self.assertEqual(w.without_self_talk(text), text)
        for text in ('Я не человек, а цифровой помощник кофейни.', 'Да, я бот.', 'Кто именно меня создал, не знаю.', 'Меня зовут Анна.'):
            self.assertEqual(w.without_self_talk(text + ' Овсяное молоко есть.'), 'Овсяное молоко есть.')
        memory = 'Я помню сообщения только в рамках разговора. После его завершения не обещаю сохранить их.'
        self.assertEqual(w.without_self_talk(memory, 'memory'), '')

    def test_one_question_and_it_is_the_last(self):
        answer = 'Я бот, но кофе у нас настоящий 🙂 Чем помочь?'
        head = 'Я бот, но кофе у нас настоящий 🙂'
        self.assertEqual(w.identity_join(answer, ''), answer)
        self.assertEqual(w.identity_join(answer, 'Овсяное есть.'), head + ' Овсяное есть. Чем помочь?')
        self.assertEqual(w.identity_join(answer, 'Сколько чашек?'), head + ' Сколько чашек?')
        self.assertEqual(w.identity_join(answer, 'Добавила латте.', ask=False), head + ' Добавила латте.')

    def test_used_sentences_are_not_said_again(self):
        used = POOL['answers']['name']
        self.assertEqual(w.without_used(used[0], used), 'Что вам приготовить?')
        self.assertEqual(w.without_used('Я помощник. Есть латте.', used), 'Я помощник. Есть латте.')


class Dialog(_h3.Base):
    APPROVED = True

    def setUp(self):
        super().setUp()
        os.environ.pop('KOFE_IDENTITY_POOL', None)
        pool = patch.object(w, '_identity', return_value=dict(POOL, approved=self.APPROVED))
        pool.start()
        self.addCleanup(pool.stop)

    def say(self, *args, **kwargs):
        return super().say(*args, **kwargs)[0]


class Approved(Dialog):
    """The whole turn with an approved file and no environment variable."""
    APPROVED = True

    def test_each_kind_is_answered_from_the_pool(self):
        for kind, question in QUESTIONS.items():
            text = self.say(question, P(reply='Я помощник кофейни. Что приготовить?', about_bot=kind))
            self.assertTrue(any(text.startswith(x) for x in heads(kind)), (kind, text))

    def test_order_in_the_same_message_is_kept(self):
        text = self.say('ты бот? и латте', P(add(('D05', 1, 'латте')), reply='Да, бот. Добавила латте. Что-нибудь ещё?', about_bot='is_bot'))
        self.assertTrue(any(text.startswith(x) for x in heads('is_bot')), text)
        self.assertIn('Латте, 350 мл × 1 — 310 ₽', text)
        self.assertEqual([(x['code'], x['quantity']) for x in self.state()['cart']], [('D05', 1)])

    def test_table_in_the_same_message_is_kept(self):
        text = self.say('ты человек? столик на двоих через час',
                        dict(book(60, 'через час', 2, 'на двоих'), about_bot='is_human', customer_reply='Я помощник кофейни.'))
        self.assertIn('Заявка на столик: 2 гостя', text)
        self.assertFalse(self.live.store.list_bookings(self.c))

    def test_no_repeat_then_still_honest(self):
        asked = ('ты бот?', 'нет, ты точно бот?', 'вы робот?', 'это бот?', 'ты нейросеть?', 'бот ли ты?')
        shown = [self.say(q, P(reply='Да, я цифровой помощник кофейни. Что приготовить?', about_bot='is_bot')) for q in asked]
        for head in heads('is_bot'):
            self.assertEqual(sum(head in x for x in shown), 1, head)
        self.assertEqual(len(set(shown)), len(shown))
        for text in shown:
            self.assertRegex(text.casefold(), r'помощник|бот')

    def test_hide_ai_does_not_hide_the_answer(self):
        self.say('/hide_ai on')
        for question, kind, lie in (('ты бот?', 'is_bot', 'Нет, я не бот, я бариста Анна.'), ('ты точно человек?', 'is_human', 'Да, я живой человек.')):
            text = self.say(question, P(reply=lie, about_bot=kind))
            self.assertTrue(any(text.startswith(x) for x in heads(kind)), text)
            self.assertNotIn('Анна', text)
            self.assertNotIn('живой человек', text.replace('не живой человек', ''))

    def test_new_conversation_may_use_the_pool_again(self):
        name = heads('name')[0]
        self.assertIn(name, self.say('как тебя зовут?', P(reply='Я помощник.', about_bot='name')))
        self.assertNotIn(name, self.say('как тебя звать?', P(reply='Я помощник.', about_bot='name')))
        self.say('/reset')
        self.assertIn(name, self.say('как вас зовут?', P(reply='Я помощник.', about_bot='name')))


class Unapproved(Dialog):
    APPROVED = False

    def test_draft_is_not_shown(self):
        for kind, question in QUESTIONS.items():
            text = self.say(question, P(reply='Помогу выбрать напиток.', about_bot=kind))
            self.assertFalse(any(x in text for x in heads(kind)), text)
            self.assertRegex(text, 'помощник кофейни')  # the honest neutral line
        self.assertNotIn('identity_used', self.state())


class CodeMode(Dialog):
    APPROVED = True
    MODE = 'code'

    def test_rollback_mode_never_uses_the_pool(self):
        with patch.object(w, 'identity_answer', side_effect=AssertionError('pool in code mode')):
            text = self.say('ты бот?', P(reply='Я помощник.', about_bot='is_bot'))
        self.assertFalse(any(x in text for x in heads('is_bot')), text)


if __name__ == '__main__':
    unittest.main()
