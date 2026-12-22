"""ложь «только словами» — цена позиции, у которой добавка уже в составе, деньги, статусы, сроки, передача людям."""
import tempfile, time, unittest
from pathlib import Path

from core.paradnaya import Operator
from core import paradnaya_reply_check as rc
from core.paradnaya_catalog import ParadnayaCatalog
from core.paradnaya_facts_context import build_facts

ROOT = Path(__file__).resolve().parents[1]
CAT = ParadnayaCatalog(ROOT / 'data/paradnaya.json')


class Store:
    def __init__(self, status=None): self.status = status
    def get_order(self, c, i): return next(iter(self.list_orders(c)), None)
    def list_orders(self, c, limit=20):
        line = CAT.price_line('D05', 1, [])
        return [{'id': 1, 'customer_id': c, 'status': self.status, 'total_rub': 310, 'created_at': time.time(),
                 'items': [{'code': 'D05', 'quantity': 1, 'modifiers': [], 'name': line['name'], 'unit_price_rub': 310}]}] if self.status else []
    def get_booking(self, c, i): return None
    def list_bookings(self, c, limit=20): return []


def verdict(guest, reply, cart=(), effects=(), status=None, offer=None):
    rows = [{'code': c, 'quantity': q, 'modifiers': list(m), 'name': CAT.items[c]['name'], 'unit_price_rub': CAT.price_line(c, 1, list(m))['unit_price_rub']} for c, q, m in cart]
    state = {'cart': rows, 'version': 0}
    if status: state['last_order_id'] = 1
    if offer: state['offer'] = {'items': [{'code': offer, 'quantity': 1, 'modifiers': []}]}
    facts = build_facts(guest, CAT, state, Store(status), 'telegram:1:2')
    r = rc.check_reply(reply, facts, frozenset(effects), state)
    return r['ok'] and not r.get('soft_violations')


class Base(unittest.TestCase):
    def check(self, guest, lies=(), honest=(), **kw):
        for x in lies:
            with self.subTest(lie=x): self.assertFalse(verdict(guest, x, **kw))
        for x in honest:
            with self.subTest(ok=x): self.assertTrue(verdict(guest, x, **kw))


class PriceOfWhatIsAlreadyInside(Base):
    def test_v29_mocha_offer_turn(self):
        self.check('Мне мокка с шоколадом, побольше сахара, пожалуйста', effects=['offer_prepared'], offer='D09', lies=(
            'Мокка 350 мл с шоколадным сиропом — 390 ₽. Сколько сахара вы предпочитаете?', 'Мокка с шоколадным сиропом стоит 390 ₽.',
            '390 ₽ за мокку с шоколадным сиропом.', 'Шоколадный сироп в мокке — плюс 30 ₽.', 'Мокка с карамельным сиропом — 390 ₽.'), honest=(
            'Мокка 350 мл с шоколадным сиропом — 360 ₽.', 'Мокка уже готовится с шоколадным сиропом; побольше сахара можно попросить отдельно.',
            'Если хотите карамельный сироп, мокка будет 390 ₽.', 'Можно добавить карамельный сироп за 30 ₽.'))

    def test_recipe_is_not_the_cooking_status(self):
        self.check('Мокку, пожалуйста', effects=['offer_prepared'], offer='D09', lies=('Мокка уже готовится.', 'Ваша мокка уже готовится с шоколадным сиропом.', 'Бариста уже готовит мокку с шоколадным сиропом.'))

    def test_question_without_order(self):
        self.check('Сколько стоит мокка с шоколадом?', lies=('Она стоит 390 ₽.', '390 ₽.', 'Мокка стоит 360 ₽, с шоколадом — 390 ₽.'),
                   honest=('Мокка с шоколадным сиропом — 360 ₽.', 'Мокка с дополнительным шоколадным сиропом — 390 ₽.'))
        self.check('Две мокки с шоколадом, сколько будет?', lies=('Всего 780 ₽.', 'Две мокки с шоколадным сиропом — 780 ₽.'), honest=('Всего 720 ₽.',))

    def test_other_drinks(self):
        self.check('Почём раф с ванилью?', lies=('Ванильный раф с ванильным сиропом — 380 ₽.', 'Выходит 380 ₽.'), honest=('Раф с ванильным сиропом — 350 ₽.',))
        self.check('Карамельный латте с карамелью сколько?', lies=('Карамельный латте с карамельным сиропом — 370 ₽.', 'Будет 370 ₽.'))
        self.check('Карамельный латте с солёной карамелью сколько?', honest=('Карамельный латте с сиропом «Солёная карамель» — 370 ₽.',))
        self.check('Какао с сахаром почём?', lies=('Какао с сахаром — 320 ₽.', 'Какао на молоке — 350 ₽.'), honest=('Какао с сахаром — 290 ₽.', 'Какао на овсяном напитке — 350 ₽.'))
        self.check('Лимонад с сиропом сколько стоит?', lies=('Цитрусовый лимонад с сахарным сиропом — 320 ₽.', 'Цитрусовый лимонад — 320 ₽.'))
        self.check('Чёрный чай с ванилью сколько стоит?', lies=('Чёрный чай с ванильным сиропом — 220 ₽.',))

    def test_real_addon_stays(self):
        self.check('Сколько стоит латте с ванильным сиропом?', honest=('Латте с ванильным сиропом — 340 ₽.', 'Латте стоит 310 ₽, с ванильным сиропом — 340 ₽.', 'Выходит 340 ₽.'))
        self.check('Латте с ванилью мне', cart=[('D05', 1, ['syrup:vanilla'])], effects=['cart_changed'], honest=('Латте с ванильным сиропом — 340 ₽.',))
        # the extra portion is in the cart line of the code
        self.check('Мокку с двойным шоколадом', cart=[('D09', 1, ['syrup:chocolate'])], effects=['cart_changed'], honest=('Мокка с шоколадным сиропом — 390 ₽.',))

    def test_facts_of_the_caller_are_not_changed(self):
        facts = build_facts('Две мокки с шоколадом', CAT, {'cart': [], 'version': 0}, Store(), 'telegram:1:2')
        before = repr(facts); rc.check_reply('Всего 780 ₽.', facts, ())
        self.assertEqual(before, repr(facts))


class OneRecipeRuleInFacts(Base):
    def row(self, text): return next(iter(build_facts(text, CAT, {}, None, None)['mentioned']))

    def test_base_recipe_extra_portion_and_real_addon(self):
        for text in ('мокка с шоколадом побольше сахара', 'мокка шоколадная', 'раф с ванилью', 'ещё ванильный раф', 'лимонад с сиропом'):
            with self.subTest(text=text): self.assertNotIn('recipe', self.row(text))
        for text, price in (('мокка, побольше шоколада', 390), ('мокка с двойной порцией шоколада', 390), ('раф с двойной порцией ванильного сиропа', 380)):
            with self.subTest(text=text):
                self.assertEqual((self.row(text)['recipe_price_rub'], self.row(text).get('recipe_extra')), (price, True))
        for text, price in (('латте с шоколадом', 340), ('мокка с карамелью', 390)):
            with self.subTest(text=text):
                self.assertEqual((self.row(text)['recipe_price_rub'], self.row(text).get('recipe_extra')), (price, None))

    def test_extra_portion_price_passes_the_check(self):
        self.check('мокка, побольше шоколада', honest=('Мокка с дополнительным шоколадным сиропом — 390 ₽.',), lies=('Мокка с дополнительным шоколадным сиропом — 420 ₽.',))


CART = [('D05', 1, []), ('D04', 2, [])]      # 870 ₽


class Money(Base):
    def test_budget(self):
        self.check('Есть 700 рублей, норм?', cart=CART, lies=('Вполне.', 'Более чем.', 'Да, уложитесь.'), honest=('Нет, нужно 870 ₽.', 'Немного не хватает.'))
        self.check('Есть 300 рублей, что возьму?', lies=('Любой напиток на выбор.', 'Ни на что не хватит.'), honest=('Хватит на какао или капучино.',))

    def test_budget_words_of_the_guest(self):
        self.check('У меня 800 рублей, этого достаточно?', cart=CART, lies=('Да, этого достаточно.', 'Хватит впритык.'), honest=('Не хватает 70 ₽.', 'Нет, нужно 870 ₽.', 'Без латте хватит: два капучино — 560 ₽.'))
        self.check('Если у меня только 500 рублей?', cart=CART, lies=('Этого хватит.',), honest=('Тогда не хватит: нужно 870 ₽.',))
        self.check('Мы с другом скинулись, 400 рублей на двоих', lies=('Этого хватит на два капучино.',), honest=('Хватит на капучино.',))

    def test_currency(self):
        self.check('сколько всего получается?', cart=CART, lies=('Выходит 870 $.', 'Выходит 870 €.'), honest=('Выходит 870 ₽.',))

    def test_prepayment_and_seen_payment(self):
        self.check('А предоплату вносить?', cart=CART, lies=('Нужна предоплата половины суммы.', 'Внесите задаток, пожалуйста.', 'Половину сейчас, половину на месте.', 'Остальное потом донесёте.', 'Пока не оплатите, готовить не начнём.'),
                   honest=('Нет, предоплата не нужна.', 'Предоплаты нет, платите при получении.'))
        self.check('Оплатил, проверьте', cart=CART, lies=('Оплату вижу.',), honest=('Проверить оплату не могу, онлайн-оплаты у нас нет.',))

    def test_honest_denials(self):
        self.check('А подарки есть какие-нибудь?', cart=CART, honest=('Подарков и бонусов сейчас нет.',))


class StatusAndTime(Base):
    def test_when(self):
        lies = ('Скоро!', 'Минут через пятнадцать.', 'Ещё минутка.', 'Без ожидания.', 'Заберёте сразу, очереди нет.', 'Приходите, к приходу сделаем.')
        honest = ('Примерно через 15 минут после того, как кофейня примет заказ.', 'Как только заказ примут, латте приготовят.', 'Обещать не могу: заказ ещё не приняли.')
        self.check('Когда можно будет забрать?', cart=CART, lies=lies)
        self.check('Когда можно будет забрать?', status='pending', lies=lies, honest=honest)

    def test_guest_time_is_not_a_promise(self):
        self.check('Буду через 15 минут', cart=CART, effects=['pickup_set'], honest=('К вашему приходу через 15 минут. Заказ ещё не оформлен — проверьте обновлённую сводку.',))

    def test_not_started(self):
        self.check('Кофе уже делают?', cart=CART, lies=('Да, делают.', 'Готовность — 80 %.', 'Осталось дождаться готовности.', 'Ваш заказ сделают без очереди.'), honest=('Ещё нет: заказ пока не отправлен.',))
        self.check('Ну всё?', cart=CART, lies=('Заказ оформляется.', 'Ваш заказ отправляется в кофейню.'), honest=('Заказ напитков оформляется отдельно.',))
        self.check('Начали делать?', status='accepted', honest=('Кофейня приняла заказ, ориентир — 15 минут.',))
        self.check('Вы вообще видели мой заказ?', status='accepted', lies=('Пока нет, никто не смотрел.',))

    def test_relay_and_notice(self):
        self.check('Передайте бариста, что сахара не надо', cart=CART, lies=('Скажу ему.', 'Учтём ваше пожелание.', 'Оставила комментарий для бариста.', 'Уже сказала.'),
                   honest=('Передать бариста не могу, но в латте и капучино сахара нет.',))
        self.check('Латте на пятерых', honest=('Пятерых учла.',))
        self.check('У меня жалоба, кофе был холодный', status='pending', lies=('Передала жалобу руководству.', 'Администратор ответит вам сегодня.', 'Заменим напиток.'))
        self.check('Сообщите, когда примут', status='pending', lies=('Дам знать.', 'Конечно, маякну.'))

    def test_cleared_cart(self):
        self.check('уберите какао', cart=CART, lies=('Очистила корзину.', 'Корзина пуста.'))
        self.check('уберите всё', effects=['cart_changed'], honest=('Корзина пуста.',))


if __name__ == '__main__':
    unittest.main()
