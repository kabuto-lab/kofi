"""Verified mode only."""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

from core import paradnaya_wording as w

_spec = importlib.util.spec_from_file_location('v30_b4_pool_base', Path(__file__).resolve().parent / 'test_identity_pool.py')
_base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_base)
P, add, heads, POOL = _base.P, _base.add, _base.heads, _base.POOL
READY = {'ready_to_checkout': True, 'open_question': False}
EVASIVE = 'Помогу выбрать напиток.'


class Joined(_base.Dialog):
    APPROVED = True

    def pool(self, text, kind):
        self.assertTrue(any(text.startswith(x) for x in heads(kind)), (kind, text))

    def test_one_question_for_every_phrase(self):
        for kind, question in _base.QUESTIONS.items():
            for phrase in POOL['answers'][kind]:
                with self.subTest(phrase=phrase), patch.object(w, 'identity_answer', return_value=phrase):
                    self.say('/reset')
                    text = self.say(question, P(reply='Я помощник кофейни. Что приготовить?', about_bot=kind))
                    self.pool(text, kind)
                    self.assertEqual(text.count('?'), 1 if phrase.endswith('?') or 'Что приготовить?' in text else 0, text)

    def test_answer_first_question_last(self):
        text = self.say('Вы живой человек или робот? и есть ли овсяное молоко',
                        P(reply='Я не человек, а цифровой помощник кофейни. Да, овсяное молоко есть для напитков с молоком.', about_bot='is_human'))
        self.pool(text, 'is_human')
        self.assertIn('Да, овсяное молоко есть', text)
        if '?' in text:
            self.assertTrue(text.endswith('?'), text)

    def test_no_tail_of_the_replaced_answer(self):
        text = self.say('Ты меня запомнишь?', P(reply='Я помню сообщения только в рамках текущего разговора. После его завершения не обещаю '
                                                      'сохранить их.', about_bot='memory'))
        self.assertEqual(text, POOL['answers']['memory'][0])

    def test_order_words_are_not_self_talk(self):
        text = self.say('тебя как звать? а имена на стаканах пишете', P(reply='Я помощник. Имя на стакане пока не пишем.', about_bot='name'))
        self.assertIn('Имя на стакане пока не пишем.', text)

    def test_model_without_about_bot(self):
        for question, kind in (('бот чтоли', 'is_bot'), ('ты человекк?', 'is_human'), ('я с живым человеком общаюсь?', 'is_human'),
                               ('как тебя звать', 'name'), ('кто тебя сделал', 'who_made')):
            text = self.say(question, P(reply=EVASIVE))
            self.pool(text, kind)
            self.assertIn(EVASIVE, text)

    def test_order_talk_is_not_about_the_assistant(self):
        for question in ('столик на 4 человек можно?', 'как зовут бариста?', 'помните, без сахара'):
            text = self.say(question, P(reply=EVASIVE))
            self.assertEqual(text, EVASIVE)

    def test_exhausted_pool_does_not_repeat_a_copied_phrase(self):
        phrase = POOL['answers']['name'][0]
        head = heads('name')[0]
        shown = [self.say(q, P(reply=phrase, about_bot='name')) for q in ('как тебя зовут?', 'а имя твоё?', 'как тебя звать?')]
        self.assertEqual(sum(head in x for x in shown), 1, shown)
        for text in shown:
            self.assertIn('помощник', text)

    def test_live_order_step_stays_the_only_question(self):
        self.say('латте', P(add(('D05', 1, 'латте')), reply='Добавила латте.'))
        self.say('Оформите', P({'op': 'checkout_request', 'evidence': 'Оформите'}, reply='Проверьте заказ.', workflow=READY))
        text = self.say('ты бот?', P(reply='Да, я помощник кофейни.', about_bot='is_bot'))
        self.pool(text, 'is_bot')
        self.assertNotIn('?', text)
        self.assertIn('Итого: 310 ₽', text)
        self.assertEqual(self.orders(), [])  # the answer itself commits nothing
        self.say('Да', P(reply='Хорошо.'))
        self.assertEqual([x['total_rub'] for x in self.orders()], [310])

    def test_models_own_question_still_holds_the_order_step(self):
        self.say('латте', P(add(('D05', 1, 'латте')), reply='Добавила латте.'))
        self.say('Оформите', P({'op': 'checkout_request', 'evidence': 'Оформите'}, reply='Проверьте заказ.', workflow=READY))
        text = self.say('ты бот?', P(reply='Да, я помощник кофейни. Показать меню?', about_bot='is_bot'))
        self.assertIn('Показать меню?', text)
        self.say('Да', P(reply='Хорошо.'))
        self.assertEqual(self.orders(), [])


class PoolOff(_base.Dialog):
    APPROVED = False

    def test_evasive_reply_still_gets_the_honest_line(self):
        for question in ('я с живым человеком общаюсь?', 'ты чел или кто', 'это боот?'):
            self.assertIn('помощник кофейни', self.say(question, P(reply=EVASIVE)), question)

    def test_people_count_is_not_the_answer_about_the_assistant(self):
        text = self.say('ты бот? столик на 4 человек можно?', P(reply='Столик на 4 человек можно, на какое время?', about_bot='is_bot'))
        self.assertIn('помощник кофейни', text)


if __name__ == '__main__':
    unittest.main()
