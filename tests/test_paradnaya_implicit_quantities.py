"""Implicit singulars in a coordinated recipe list, never a people allocation."""
import unittest

from core.paradnaya_estimate import parse


class ImplicitQuantities(unittest.TestCase):
    def groups(self, text):
        value = parse(text)
        self.assertIsInstance(value, dict, text)
        self.assertIn('groups', value, value)
        return [(g['code'], g['cups'], g['modifiers']) for g in value['groups']]

    def test_singular_before_or_after_explicit_quantity(self):
        for text, expected in [
            ('Сколько какао и два латте?', [('D10', 1, []), ('D05', 2, [])]),
            ('Сколько два латте и какао?', [('D05', 2, []), ('D10', 1, [])]),
            ('Сколько два латте, какао и раф?', [('D05', 2, []), ('D10', 1, []), ('D07', 1, [])]),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.groups(text), expected)

    def test_live_compound_sentence_keeps_three_cups(self):
        self.assertEqual(self.groups('Сколько Нас трое будет через час, приготовьте какао и два латте, '
                                     'есть что нибудь по десертам?'),
                         [('D10', 1, []), ('D05', 2, [])])

    def test_modifiers_belong_to_their_coordinated_drink(self):
        self.assertEqual(self.groups('Сколько два латте с кокосом и какао с карамелью?'),
                         [('D05', 2, ['syrup:coconut']), ('D10', 1, ['syrup:caramel'])])

    def test_syrup_conjunction_does_not_create_another_cup(self):
        self.assertEqual(self.groups('Сколько два латте с кокосом и карамелью и какао?'),
                         [('D05', 2, ['syrup:caramel', 'syrup:coconut']), ('D10', 1, [])])

    def test_numeric_recipe_without_repeated_drink_is_unchanged(self):
        self.assertEqual(self.groups('Сколько два латте с кокосом и три без сиропа?'),
                         [('D05', 2, ['syrup:coconut']), ('D05', 3, ['no_syrup'])])

    def test_people_with_no_distribution_are_not_guessed(self):
        for text in ['Нас пятеро, латте и какао сколько?', 'Сколько латте и какао на пять человек?']:
            with self.subTest(text=text):
                value = parse(text)
                self.assertIn('question', value)
                self.assertNotIn('groups', value)

    def test_implicit_singular_cannot_fill_inconsistent_group_size(self):
        value = parse('Нас пятеро, сколько какао и два латте?')
        self.assertIn('question', value)
        self.assertNotIn('groups', value)

    def test_age_arrival_and_volume_do_not_become_cups(self):
        for text in ['Сколько какао ребенку 7 лет и два латте через 20 минут?',
                     'Сколько какао 300 мл и два латте к 18:30?']:
            with self.subTest(text=text):
                self.assertEqual(self.groups(text), [('D10', 1, []), ('D05', 2, [])])

    def test_alternatives_do_not_become_additive_groups(self):
        for text in ['Сколько два латте или какао?', 'Сколько какао и два латте либо раф?']:
            with self.subTest(text=text):
                value = parse(text)
                self.assertFalse(isinstance(value, dict) and 'groups' in value, value)

    def test_replacement_is_not_an_additive_enumeration(self):
        self.assertIsNone(parse('Сколько один капучино вместо латте?'))

    def test_unknown_syrup_still_blocks_the_whole_estimate(self):
        value = parse('Сколько два латте с кокосовым и банановым сиропом и какао?')
        self.assertIn('question', value)
        self.assertNotIn('groups', value)

    def test_single_drink_group_per_person_is_unchanged(self):
        self.assertEqual(self.groups('Сколько латте на пять человек?'), [('D05', 5, [])])


if __name__ == '__main__':
    unittest.main()
