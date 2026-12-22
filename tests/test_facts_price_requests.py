"""FACTS for «сколько стоит кофе?», «мокка с шоколадом», «Вот это вариант»."""
import tempfile
import unittest
from pathlib import Path

from core.paradnaya import Operator
from core.paradnaya_facts_context import build_facts, render_facts
from core.paradnaya_plan import acceptance_word

ROOT = Path(__file__).resolve().parents[1]


class Facts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.op = Operator(ROOT / 'data/paradnaya.json', Path(cls.tmp.name) / 's.sqlite', staff_ids=[])

    @classmethod
    def tearDownClass(cls):
        cls.op.close()
        cls.tmp.cleanup()

    def facts(self, text):
        return build_facts(text, self.op.catalog, {}, None, None)

    def test_coffee_price_gets_three_prices(self):
        for text in ('СКОЛЬКО СТОИТ КОФЕ?', 'почём у вас кофе', 'цена кофе?'):
            with self.subTest(text=text):
                facts = self.facts(text)
                self.assertIn('Американо — 220 ₽, Капучино — 280 ₽, Латте — 310 ₽', render_facts(facts))
                self.assertEqual(facts['allowed_money'], [220, 280, 310])
                self.assertEqual(facts['mentioned'], [])

    def test_other_messages_stay_as_before(self):
        for text in ('Дайте кофе', 'Я бы хотел кофе', 'Сколько ждать?', 'Сколько кофеина?'):
            with self.subTest(text=text):
                self.assertEqual(self.facts(text)['ambiguous'], [])
        self.assertEqual(self.facts('Сколько стоит кофе латте?')['ambiguous'], [])

    def test_syrup_of_the_base_recipe_is_not_an_addition(self):
        facts = self.facts('Мне мокка с шоколадом, побольше сахара, пожалуйста')
        self.assertEqual(facts['allowed_money'], [360])
        self.assertNotIn('390', render_facts(facts))
        self.assertEqual(self.facts('латте с шоколадом')['mentioned'][0]['recipe_price_rub'], 340)
        self.assertEqual(self.facts('мокка, побольше шоколада')['mentioned'][0]['recipe_price_rub'], 390)
        self.assertEqual(self.facts('мокка с карамелью')['mentioned'][0]['recipe_price_rub'], 390)


class Acceptance(unittest.TestCase):
    def test_this_option(self):
        for text in ('Вот это вариант', 'Спасибо, какао без сахара, латте. Вот это вариант.', 'то, что нужно!', 'Этот вариант'):
            with self.subTest(text=text):
                self.assertTrue(acceptance_word(text))

    def test_not_a_consent(self):
        for text in ('Вот это вариант?', 'Это не вариант', 'Этот вариант дорогой', 'А какой вариант дешевле',
                     'Другой вариант', 'Нет, вот это вариант', 'Не то, что нужно', 'Через 15 минут заберу'):
            with self.subTest(text=text):
                self.assertFalse(acceptance_word(text))


if __name__ == '__main__':
    unittest.main()
