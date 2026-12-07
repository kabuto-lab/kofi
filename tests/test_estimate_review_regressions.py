"""Canonical prices and modifier scope in ordinary group-price questions; offline."""
from pathlib import Path
import tempfile
import unittest

from core.paradnaya import Operator
from core.provider import ProviderError


class Offline:
    def complete(self, messages):
        raise ProviderError('offline test')


class EstimateReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.op = Operator(Path(__file__).resolve().parents[1] / 'data/paradnaya.json',
                           Path(self.tmp.name) / 'orders.sqlite', llm=Offline(), staff_ids=[])
        self.addCleanup(self.op.close)
        self.customer = 'estimate-review'

    def offer(self, text, expected_total, expected_modifiers):
        result = self.op.handle(self.customer, text)
        self.assertIn(f'= {expected_total} ₽', result['text'])
        state = self.op.store.get_session(self.customer)
        self.assertEqual(state['cart'], [], 'A price question must not purchase anything')
        self.assertEqual(state['offer']['items'][0]['modifiers'], expected_modifiers)
        self.op.handle(self.customer, 'Да, добавьте')
        self.assertEqual(self.op.total(self.op.store.get_session(self.customer)['cart']), expected_total)

    def test_flavoured_drink_name_does_not_add_an_extra_syrup(self):
        self.offer('Сколько стоят два карамельных латте?', 680, [])

    def test_raf_name_does_not_add_an_extra_syrup(self):
        self.offer('Сколько стоят два ванильных рафа?', 700, [])

    def test_only_explicit_extra_flavour_is_priced(self):
        self.offer('Сколько стоят два карамельных латте с кокосовым сиропом?',
                   740, ['syrup:coconut'])

    def test_oat_milk_is_included_in_estimate_and_accepted_offer(self):
        self.offer('Сколько стоят два латте на овсяном молоке?', 740, ['oat_milk'])

    def test_extra_espresso_is_a_modifier_not_a_second_drink(self):
        self.offer('Сколько стоят два латте с дополнительным эспрессо?', 740, ['extra_espresso'])

    def test_negated_flavour_is_not_added(self):
        self.offer('Сколько стоят два латте без карамельного сиропа?', 620, [])

    def test_no_syrup_removes_included_recipe_syrup(self):
        self.offer('Сколько стоят два карамельных латте без сиропа?', 680, ['no_syrup'])
        self.assertFalse(any('сироп' in ingredient for ingredient in
                            self.op.store.get_session(self.customer)['cart'][0]['ingredients']))

    def test_zero_cups_requires_a_clarification_without_offer(self):
        result = self.op.handle(self.customer, 'Сколько стоят 0 латте?')
        self.assertIn('количество', result['text'].lower())
        self.assertFalse(self.op.store.get_session(self.customer).get('offer'))
        self.assertEqual(self.op.store.get_session(self.customer)['cart'], [])

    def test_refused_paid_options_do_not_change_price(self):
        self.offer('Сколько стоят два латте без овсяного молока и дополнительного эспрессо?', 620, [])

    def test_explicit_regular_milk_rejects_oat_option(self):
        self.offer('Сколько стоят два латте на обычном молоке, не на овсяном?', 620, [])

    def test_milk_distribution_is_priced_and_purchased_per_group(self):
        result = self.op.handle(self.customer, 'Пять латте: два на овсяном, три на обычном, сколько получится?')
        self.assertIn('Итого: 1 670 ₽', result['text'])
        self.assertEqual(self.op.store.get_session(self.customer)['cart'], [])
        self.op.handle(self.customer, 'Да, добавьте')
        cart = self.op.store.get_session(self.customer)['cart']
        self.assertEqual([(x['quantity'], x['modifiers']) for x in cart], [(2, ['oat_milk']), (3, [])])
        self.assertEqual(self.op.total(cart), 1670)

    def test_inconsistent_distribution_requires_clarification(self):
        result = self.op.handle(self.customer, 'Пять латте: два на овсяном, четыре на обычном, сколько получится?')
        self.assertIn('Уточните', result['text'])
        self.assertFalse(self.op.store.get_session(self.customer).get('offer'))

    def test_common_spelling_variants_keep_specific_drink_identity(self):
        for text, code in [('Покажите фото лате', 'D05'), ('Покажите фото мокко', 'D09'),
                           ('Покажите фото карамельного лате', 'D08'),
                           ('Покажите фото айс матча лате', 'D17')]:
            with self.subTest(text=text):
                result = self.op.handle(self.customer, text)
                self.assertEqual(result['photo_ids'], [code])
                self.assertEqual(self.op.store.get_session(self.customer)['cart'], [])

    def test_model_context_has_no_false_statement_that_tables_are_unavailable(self):
        context = self.op.catalog.snapshot('столик')
        self.assertIsNone(context['business']['seating'])
        self.assertIs(context['business']['table_requests'], True)
        self.assertIn('не подтверждены', context['policy']['table_requests'])

    def test_zero_in_guest_or_per_guest_role_never_defaults_to_a_purchase(self):
        for text in ['Сколько стоят латте на 5 человек, каждому по 0 чашек?',
                     'Сколько стоят латте на 5 человек, кофе будут пить только 0?',
                     'Сколько стоят латте на 0 человек?',
                     'Нас ноль, сколько латте?']:
            with self.subTest(text=text):
                result = self.op.handle(self.customer, text)
                self.assertIn('количество', result['text'])
                self.assertFalse(self.op.store.get_session(self.customer).get('offer'))

    def test_syrup_distribution_keeps_distinct_recipes(self):
        result = self.op.handle(self.customer, 'Сколько стоят два латте, один без сиропа, другой с ванилью?')
        self.assertIn('Итого: 650 ₽', result['text'])
        self.op.handle(self.customer, 'Да, добавьте')
        self.assertEqual(self.op.total(self.op.store.get_session(self.customer)['cart']), 650)

    def test_a_rejected_flavour_does_not_eat_the_following_positive_one(self):
        self.offer('Сколько стоят два латте без карамельного сиропа и с кокосом?', 680, ['syrup:coconut'])

    def test_milk_does_not_make_an_unspecified_syrup_complete(self):
        result = self.op.handle(self.customer, 'Сколько стоят два латте на овсяном молоке с сиропом?')
        self.assertIn('Какие сиропы', result['text'])
        self.assertFalse(self.op.store.get_session(self.customer).get('offer'))

    def test_known_syrup_does_not_conceal_an_unknown_one(self):
        result = self.op.handle(self.customer, 'Сколько стоят два латте с кокосовым и клубничным сиропом?')
        self.assertIn('Уточните сиропы', result['text'])
        self.assertFalse(self.op.store.get_session(self.customer).get('offer'))
        self.assertEqual(self.op.store.get_session(self.customer)['cart'], [])

    def test_post_noun_flavour_list_is_validated_as_a_whole(self):
        result = self.op.handle(self.customer, 'Сколько стоят два латте с сиропами кокос и клубника?')
        self.assertIn('Уточните сиропы', result['text'])
        self.assertFalse(self.op.store.get_session(self.customer).get('offer'))

    def test_full_hazelnut_name_remains_supported(self):
        self.offer('Сколько стоят два латте с сиропом лесной орех?', 680, ['syrup:hazelnut'])
