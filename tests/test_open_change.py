"""«Да» after an edit that the model left without an operation never sends the former summary.

«Лучше на 19:00» → words only → code prepares the 19:00 summary itself and shows it;
«попозже» → one precise question instead of the old summary; a registration always
needs its own later «Да» or button. KOFE_REPLY_MODE=code is unchanged.

Every check reads the orders and table requests in SQLite (harness of
test_consent_timing: Telegram adapter, fake HTTP, puppet model, virtual clock).
"""
import datetime as _dt
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import test_consent_timing as timing
from core import paradnaya_open_change as change
from core.paradnaya_catalog import ParadnayaCatalog
from test_consent_details import Base as R8Base
from test_consent_timing import CODE_MODE, P, READY, add, advance, checkout

MSK = ZoneInfo('Europe/Moscow')
NOON = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)      # 12:00 in Moscow
CATALOG = ParadnayaCatalog(Path(__file__).resolve().parents[1] / 'data/paradnaya.json')


def said(text, *ops, **extra):
    return P(*ops, honest=text, **extra)


def at(hour, day=13):
    return {'op': 'set_pickup', 'time': {'kind': 'absolute', 'at': f'2026-12-{day}T{hour}:00:00+03:00'}}


class Base(R8Base):
    def setUp(self):
        super().setUp()
        timing.CLOCK.update(base=NOON, offset=0.0)
        self.restart_day()

    def restart_day(self):
        # the greeting of setUp was sent on the real day: start again on the fixed one
        self.msg('/start');advance(1);self.button('mode:order');advance(1)

    def open(self, kind):
        if kind in {'order', 'both'}:
            self.msg('Латте к 18:00, оформите', P(add('D05', 'Латте'), {**at(18), 'evidence': 'к 18:00'}, checkout('оформите'),
                                                  workflow=READY, honest='Проверьте заказ.'), latency=1.0)
            self.assertEqual(self.state()['last_action'], 'quote');advance(5)
        if kind in {'table', 'both'}:
            self.msg('Столик на двоих завтра в 18:00', {'act': 'book_table', 'reply': 'Оформлю.', 'guests': 2, 'guests_evidence': 'на двоих',
                     'time': {'kind': 'table', 'text': 'завтра в 18:00', 'value': {'kind': 'absolute', 'at': '2026-12-14T18:00:00+03:00'}},
                     'customer_reply': 'Заявка на столик готова к отправке.'}, latency=1.0);advance(5)

    def rows(self):
        when = lambda v: _dt.datetime.fromisoformat(v).astimezone(MSK).strftime('%d.%m %H:%M') if v else None
        db = self.live.store.db
        ids = [r[0] for r in db.execute('SELECT id FROM cafe_orders ORDER BY id').fetchall()]
        orders = [self.live.store.get_order(self.c, i) for i in ids]
        return ([([(x['code'], x['quantity'], *x['modifiers']) for x in o['lines']], when(o['requested_pickup_at'])) for o in orders],
                [(r[0], when(r[1])) for r in db.execute('SELECT guests,starts_at FROM table_bookings ORDER BY id').fetchall()])

    def say(self, text, reply='Хорошо.'):
        out = self.msg(text, reply if isinstance(reply, dict) or reply is None else said(reply))
        advance(3)
        return out

    def fresh(self, kind):
        self.doCleanups();self.setUp();self.open(kind)


LATTE = ('D05', 1)


@unittest.skipIf(CODE_MODE, 'verified mode only')
class MissedEdit(Base):
    def test_owner_case_the_new_time_is_shown_and_sent(self):
        for text, reply in (('Лучше на 19:00', 'Хорошо.'), ('Лучше на 19:00', 'Готово, поменяла время на 19:00.'), ('Нет, к семи', 'Хорошо, к семи.')):
            with self.subTest(text=text, reply=reply):
                self.fresh('order');old = self.state()['quote_key']
                shown, buttons = self.say(text, reply)
                self.assertIn('время 19:00 вместо 18:00', shown);self.assertIn('13.12 в 19:00', shown);self.assertNotIn('13.12 в 18:00', shown)
                self.assertFalse(any(old in b for b in buttons));self.assertTrue(any(self.state()['quote_key'] in b for b in buttons))
                self.assertEqual(self.rows(), ([], []))
                shown = self.say('Да')[0]
                self.assertIn('13.12 в 19:00', shown);self.assertEqual(shown.count('?'), 1, shown);self.assertEqual(self.rows(), ([], []))
                self.say('Да');self.assertEqual(self.rows(), ([([LATTE], '13.12 19:00')], []))

    def test_button_of_the_renewed_summary_works_and_the_old_one_is_dead(self):
        self.open('order');old = self.state()['quote_key'];self.say('Лучше на 19:00')
        self.button('m:o:p:confirm:' + old);self.assertEqual(self.rows(), ([], []))
        self.fresh('order');self.say('Лучше на 19:00')
        self.button('m:o:p:confirm:' + self.state()['quote_key']);self.assertEqual(self.rows(), ([([LATTE], '13.12 19:00')], []))

    def test_every_kind_of_edit(self):
        for kind, text, want in (
                ('order', 'На час позже', ([([LATTE], '13.12 19:00')], [])), ('order', 'Через 10', ([([LATTE], '13.12 12:10')], [])),
                ('order', 'Давайте два', ([([('D05', 2)], '13.12 18:00')], [])), ('order', 'Ещё один латте', ([([('D05', 2)], '13.12 18:00')], [])),
                ('order', 'Добавьте капучино', ([([LATTE, ('D04', 1)], '13.12 18:00')], [])), ('order', 'Лучше капучино', ([([('D04', 1)], '13.12 18:00')], [])),
                ('order', 'Давайте на овсяном', ([([('D05', 1, 'oat_milk')], '13.12 18:00')], [])),
                ('order', 'Два латте на овсяном к 19:00', ([([('D05', 2, 'oat_milk')], '13.12 19:00')], [])),
                ('table', 'Нет, нас будет трое', ([], [(3, '14.12 18:00')])), ('table', 'Лучше на 19:00', ([], [(2, '14.12 19:00')])),
                ('table', 'Давайте на троих послезавтра', ([], [(3, '15.12 18:00')]))):
            with self.subTest(text=text, kind=kind):
                self.fresh(kind);self.say(text);self.say('Да');self.assertEqual(self.rows(), ([], []))
                self.say('Да');self.assertEqual(self.rows(), want)

    def test_the_drink_named_in_the_answer_is_an_answer(self):
        # beside the earlier version: «капучино» repeats the summary, but here it answers the code's question.
        self.open('order');self.say('Добавьте капучино')
        self.assertIn('К какому напитку', self.say('На овсяном')[0]);self.assertIn('овсяный', self.say('капучино')[0])
        self.say('Да');self.assertEqual(self.rows(), ([], []))
        self.say('Да');self.assertEqual(self.rows(), ([([LATTE, ('D04', 1, 'oat_milk')], '13.12 18:00')], []))

    def test_a_refused_plan_for_the_agreed_edit(self):
        # beside the earlier version: «Сделать на овсяном?» — «Да», and the plan is refused: the edit is not
        # lost.
        self.open('order');self.say('А можно на овсяном?', 'Сделать на овсяном?')
        shown = self.say('Да', P({'op': 'catalog_question', 'topic': 'taste', 'text': '?', 'items': []}, honest='Нежный.'))[0]
        self.assertIn('овсяный', shown);self.assertEqual(self.rows(), ([], []))
        self.say('Да');self.assertEqual(self.rows(), ([([('D05', 1, 'oat_milk')], '13.12 18:00')], []))

    def test_second_step_is_addressed(self):
        for text, want in (('Нас будет трое', ('13.12 18:00', (3, '14.12 18:00'))), ('Столик лучше на 19:00', ('13.12 18:00', (2, '14.12 19:00'))),
                           ('Заказ лучше к 19:00', ('13.12 19:00', (2, '14.12 18:00'))), ('И заказ, и столик на 19:00', ('13.12 19:00', (2, '14.12 19:00')))):
            with self.subTest(text=text):
                self.fresh('both');self.say(text);self.say('Оба');self.assertEqual(self.rows(), ([], []))
                self.say('Оба');self.assertEqual(self.rows(), ([([LATTE], want[0])], [want[1]]))
        self.fresh('both');self.assertIn('заказ, столик или и то и другое?', self.say('Лучше на 19:00')[0])
        self.say('столик');self.say('Оба');self.say('Оба')
        self.assertEqual(self.rows(), ([([LATTE], '13.12 18:00')], [(2, '14.12 19:00')]))

    def test_lost_turn_keeps_the_edit(self):
        bad = said('Хорошо, к 19:00.', {**at(21), 'evidence': 'к 21:00'})
        for reply in (None, bad):
            self.fresh('order');self.say('Лучше на 19:00', reply)
            self.assertIn('13.12 в 19:00', self.say('Да')[0]);self.assertEqual(self.rows(), ([], []))
            self.say('Да');self.assertEqual(self.rows(), ([([LATTE], '13.12 19:00')], []))
        self.fresh('order');self.say('А до скольки вы?', None)
        self.assertIn('13.12 в 18:00', self.say('Да')[0]);self.say('Да');self.assertEqual(self.rows(), ([([LATTE], '13.12 18:00')], []))

    def test_half_done_turn_is_completed(self):
        self.open('order')
        shown = self.say('Добавьте капучино и лучше на 19:00', said('Добавила.', add('D04', 'капучино'), workflow=READY))[0]
        self.assertIn('13.12 в 19:00', shown);self.assertNotIn('13.12 в 18:00', shown)
        self.say('Да');self.assertEqual(self.rows(), ([], []));self.say('Да')
        self.assertEqual(self.rows(), ([([LATTE, ('D04', 1)], '13.12 19:00')], []))

    def test_edit_done_by_the_model_is_not_repeated(self):
        for text, op, want in (('Ещё один латте', add('D05', 'Ещё один латте'), [('D05', 2)]), ('Добавьте капучино', add('D04', 'капучино'), [LATTE, ('D04', 1)])):
            self.fresh('order');self.say(text, said('Проверьте заказ.', op, workflow=READY));self.say('Да')
            (lines, when), = self.rows()[0]
            # The model's own «add» may keep two lines of one drink: cups are counted.
            cups = {}
            for code, n, *_ in lines:cups[code] = cups.get(code, 0) + n
            self.assertEqual((cups, when), (dict(want), '13.12 18:00'))


@unittest.skipIf(CODE_MODE, 'verified mode only')
class OpenPoint(Base):
    def test_vague_edit_becomes_one_question_without_the_old_summary(self):
        for kind, text, word, answer, want in (
                ('order', 'Лучше попозже', 'На какое время', '19:00', ([([LATTE], '13.12 19:00')], [])),
                ('order', 'Измените количество', 'Сколько напитков', 'два', ([([('D05', 2)], '13.12 18:00')], [])),
                ('order', 'Лучше другой сироп', 'Какой сироп', 'карамель', ([([('D05', 1, 'syrup:caramel')], '13.12 18:00')], [])),
                ('table', 'Нас будет больше', 'Сколько вас будет', 'пятеро', ([], [(5, '14.12 18:00')]))):
            with self.subTest(text=text):
                self.fresh(kind);shown, buttons = self.say(text)
                self.assertIn(word, shown);self.assertEqual(shown.count('?'), 1, shown);self.assertNotIn('Итого', shown)
                self.assertFalse(any('confirm' in b for b in buttons), buttons)
                self.assertIn(word, self.say('Да')[0]);self.assertEqual(self.rows(), ([], []))
                self.say(answer);self.say('Да');self.assertEqual(self.rows(), ([], []));self.say('Да');self.assertEqual(self.rows(), want)

    def test_yes_to_the_models_question_about_the_edit(self):
        self.open('order');shown = self.say('А можно к 19:00?', 'Перенести на 19:00?')[0]
        self.assertEqual(shown.count('?'), 1);self.assertIn('пока не внесено', shown)
        shown = self.say('Да')[0]
        self.assertIn('13.12 в 19:00', shown);self.assertEqual(self.rows(), ([], []))
        self.say('Да');self.assertEqual(self.rows(), ([([LATTE], '13.12 19:00')], []))

    def test_questions_end_and_never_turn_in_a_circle(self):
        self.open('order');self.say('Лучше попозже');self.say('Да')
        self.assertIn('Ничего не меняла и не отправляла', self.say('Да')[0]);self.assertNotIn('open_change', self.state())
        self.say('Да');self.assertEqual(self.rows(), ([([LATTE], '13.12 18:00')], []))

    def test_guest_keeps_the_shown_version(self):
        for turns in ((('Лучше попозже', 'Хорошо.'), ('Ладно, оставьте 18:00', 'Хорошо.')), (('А можно к 19:00?', 'Перенести на 19:00?'), ('Нет', 'Хорошо.')),
                      (('Лучше на 19:00', 'Хорошо.'), ('Ладно, оставьте 18:00', 'Хорошо.'))):
            with self.subTest(turns=turns):
                self.fresh('order')
                for text, reply in turns:self.say(text, reply)
                self.assertNotIn('open_change', self.state())
                self.say('Да');self.say('Да');self.assertEqual(self.rows(), ([([LATTE], '13.12 18:00')], []))

    def test_the_change_ends_with_its_step(self):
        self.open('order');self.say('Лучше попозже');self.assertIn('open_change', self.state())
        advance(400);self.assertIsNone(change.current(self.live, self.state()))
        self.say('Да');self.assertEqual(self.rows(), ([], []))

    def test_refusal_of_the_wish_is_not_overruled(self):
        self.open('order');self.say('Через 5 минут успеете?', 'За 5 минут обещать не могу: ориентир — 15 минут после принятия.')
        self.say('Да');self.say('Да');self.assertEqual(self.rows(), ([([LATTE], '13.12 18:00')], []))

    def test_talk_does_not_open_a_change(self):
        for text, reply in (('А до скольки вы?', 'Круглосуточно.'), ('Вы работаете в 19:00?', 'Да.'), ('Да, к 18:00', 'Хорошо.'), ('Один латте', 'Хорошо.'), ('Лучше не бывает!', 'Спасибо!'),
                            ('В 19:00 у меня поезд', 'Поняла.'), ('Сколько стоят два латте?', '620 ₽.'), ('Два раза уже у вас была', 'Рады!')):
            with self.subTest(text=text):
                self.fresh('order');key = self.state()['quote_key'];self.say(text, reply)
                self.assertNotIn('open_change', self.state())
                # «Да, к 18:00» has always been answered with the same summary prepared anew.
                if not text.startswith('Да'):self.assertEqual(self.state()['quote_key'], key)
                self.assertNotIn('Учла', self.say('Да')[0])


class Reader(unittest.TestCase):
    def read(self, text, kind='order', cart=None, prior=None):
        order = {'cart': cart or [{'code': 'D05', 'quantity': 1, 'modifiers': []}], 'pickup': '2026-12-13T18:00:00+03:00'}
        table = {'guests': 2, 'starts_at': '2026-12-14T18:00:00+03:00'}
        return change.read(text, {'catalog': CATALOG, 'now': NOON, 'order': order if kind != 'table' else None, 'table': table if kind != 'order' else None}, prior)

    def test_time(self):
        for text, want in (('Лучше на 19:00', '13T19:00'), ('Ой, не на 18:00, а на 19:00', '13T19:00'), ('Давайте в полвосьмого', '13T19:30'), ('На полчаса раньше', '13T17:30'),
                           ('Опоздаю минут на 20', '13T18:20'), ('Завтра утром в 9 лучше', '14T09:00'), ('Через 10', '13T12:10'), ('С собой через 15', '13T12:15'), ('Лучше на 19.00', '13T19:00')):
            self.assertEqual(self.read(text)['set']['pickup'][8:16], want, text)
        for text in ('Лучше попозже', 'Лучше на 19:00 или 20:00', 'Лучше в 11', 'К 10:00', 'Через 2'):self.assertEqual(self.read(text), {'slot': 'time'}, text)

    def test_not_an_edit(self):
        for text in ('А до скольки вы?', 'В 19:00 у меня поезд', 'А в 19:00 вы открыты?', 'Вы лучше всех', 'Мне посоветовали капучино', 'Без молока', 'Я вчера в 19:00 у вас был',
                     'У меня двое детей', 'Мой номер 80001234567', 'Сколько будет три капучино?', 'Подождите', 'Спасибо!', 'Давайте с миндальным молоком'):
            self.assertIsNone(self.read(text), text)
        for text in ('Да, к 18:00', 'К 18:00', 'Да, один латте к 18:00', 'Нет, не надо ничего менять'):self.assertEqual(self.read(text), {'keep': True}, text)

    def test_repeated_duration_is_the_shown_time(self):
        view = {'catalog': CATALOG, 'now': NOON + timedelta(minutes=2), 'order': None, 'table': {'guests': 2, 'starts_at': (NOON + timedelta(hours=1)).isoformat()}}
        self.assertEqual(change.read('Да, на двоих через час', view), {'keep': True})

    def test_which_line(self):
        cart = [{'code': 'D05', 'quantity': 2, 'modifiers': []}, {'code': 'D04', 'quantity': 1, 'modifiers': []}]
        lines = lambda r: [(x['code'], x['quantity'], *x['modifiers']) for x in r['set']['cart']]
        self.assertEqual(lines(self.read('Один латте на овсяном', cart=cart)), [('D05', 1), ('D04', 1), ('D05', 1, 'oat_milk')])
        self.assertEqual(lines(self.read('Без капучино', cart=cart)), [('D05', 2)])
        question = self.read('На овсяном', cart=cart);self.assertEqual(question['slot'], 'which')
        self.assertEqual(lines(self.read('Капучино', cart=cart, prior=question)), [('D05', 2), ('D04', 1, 'oat_milk')])


@unittest.skipUnless(CODE_MODE, 'rollback mode')
class CodeModeUnchanged(Base):
    def test_no_open_change_in_code_mode(self):
        self.msg('Латте', P(add('D05', 'Латте'), checkout('Латте'), workflow=READY, honest='Проверьте заказ.'));advance(3)
        self.say('Лучше на 19:00');self.assertNotIn('open_change', self.state())


if __name__ == '__main__':
    unittest.main()
