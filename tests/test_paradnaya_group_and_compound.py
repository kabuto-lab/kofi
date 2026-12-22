"""Regressions from the 06 December review: group price, consent safety and compound requests.

Real Telegram adapter, dialogue modes and operator; temporary SQLite; fake HTTP and fake
model (a neutral one that never proposes an action, or one that is unavailable). Every
update is replayed once and must be a duplicate without new effects. No sends, no network.
"""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from core.paradnaya import Operator
from core.provider import ProviderError
from core.telegram import Adapter

ROOT = Path(__file__).resolve().parents[1]
BOT = 1234567890


class NeutralModel:
    """Answers politely and never proposes an action; also used to inspect model calls."""
    def __init__(self, reply="Подскажу с выбором.", unavailable=False):
        self.reply, self.unavailable, self.calls = reply, unavailable, []

    def complete(self, messages):
        self.calls.append(copy.deepcopy(messages))
        if self.unavailable:
            raise ProviderError("offline")
        return {"reply": self.reply, "photo_ids": [], "cart_action": None, "notes": None, "offer": None}


class HTTP:
    def __init__(self):
        self.calls = []

    def request(self, method, params, files=None):
        self.calls.append((method, copy.deepcopy(params), files))
        if method == "getMe":
            return {"id": BOT, "is_bot": True, "username": "example_coffee_bot"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method in {"sendMessage", "sendPhoto", "answerCallbackQuery"}:
            return {"message_id": len(self.calls)}
        raise AssertionError("Unexpected external operation: " + method)


def digits(text):
    return re.sub(r"(?<=\d)[   ](?=\d{3}\b)", "", text)


class Base(unittest.TestCase):
    model_kwargs = {}

    def setUp(self):
        # Tests re-enter setUp for a fresh customer: close the previous SQLite handles first (Windows).
        if getattr(self, "adapter", None) is not None:
            self.close()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        env = patch.dict("os.environ", {"KOFE_EXPECTED_BOT_ID": str(BOT),
                                        "KOFE_EXPECTED_BOT_USERNAME": "example_coffee_bot"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.model = NeutralModel(**self.model_kwargs)
        self.chat, self.counter = 700, 0
        self.live = self.test = self.adapter = None
        self.addCleanup(self.close)
        self.reopen()
        self.update({"message": self.message("/start")})
        self.update({"callback_query": {"id": "cb", "data": "mode:order",
                                        "from": {"id": self.chat, "is_bot": False},
                                        "message": {"message_id": 1, "chat": {"id": self.chat, "type": "private"},
                                                    "from": {"id": BOT, "is_bot": True}}}})

    def close(self):
        if self.adapter is not None:
            self.adapter.journal.close()
            self.live.close()
            self.test.close()
            self.adapter = None

    def reopen(self):
        self.close()
        self.live = Operator(ROOT / "data/paradnaya.json", self.dir / "paradnaya.sqlite", llm=self.model, staff_ids=[])
        self.test = Operator(ROOT / "data/paradnaya.json", self.dir / "paradnaya-test.sqlite", llm=self.model, staff_ids=[])
        self.http = HTTP()
        self.adapter = Adapter(self.live, self.http, self.dir / "telegram.sqlite", ROOT, test_operator=self.test)
        self.adapter.startup()

    def message(self, text):
        self.counter += 1
        return {"message_id": self.counter, "chat": {"id": self.chat, "type": "private"},
                "from": {"id": self.chat, "is_bot": False}, "text": text}

    def update(self, body):
        self.counter += 1
        update = dict(body, update_id=self.counter)
        self.assertEqual(self.adapter.process(update), "sent")
        return update

    def say(self, text):
        self.reopen()
        start = len(self.http.calls)
        update = self.update({"message": self.message(text)})
        calls = self.http.calls[start:]
        before = (copy.deepcopy(self.state()), self.orders())
        self.assertEqual(self.adapter.process(copy.deepcopy(update)), "duplicate")
        self.assertEqual(self.http.calls[start:], calls)
        self.assertEqual((self.state(), self.orders()), before)
        reply = "\n".join(p["text"] for m, p, _ in calls if m == "sendMessage")
        photos = [Path(f[1]).stem for m, _, fs in calls if m == "sendPhoto" for f in fs]
        return reply, photos

    @property
    def customer(self):
        return f"telegram:{BOT}:{self.chat}"

    def state(self):
        return self.live.store.get_session(self.customer)

    def cart(self):
        return [(x["code"], x["quantity"], x["modifiers"]) for x in self.state()["cart"]]

    def orders(self):
        return [(o["id"], o["status"], o["total_rub"], o.get("notes", ""),
                 [(x["code"], x["quantity"], x["modifiers"]) for x in o["lines"]])
                for o in self.live.store.list_orders(self.customer)]


class GroupPrice(Base):
    def assert_estimate(self, text, total, photo=True):
        before = copy.deepcopy(self.state())
        reply, photos = self.say(text)
        self.assertIn(f"= {total}" if "Итого" not in digits(reply) else f"Итого: {total}", digits(reply), reply)
        self.assertEqual(self.state()["cart"], before["cart"])
        self.assertEqual(self.state().get("requested_pickup_at"), before.get("requested_pickup_at"))
        self.assertEqual(self.orders(), [])
        self.assertEqual(bool(photos), photo)
        return reply

    def test_screenshot_question_answers_total_with_explicit_assumption(self):
        reply = self.assert_estimate("Сколько выйдет стоимость кофе латте на 5 человек?", 1550)
        self.assertIn("по одному", reply)
        self.assertIn("5 × 310", reply)
        self.assertNotIn("Да, конечно. Вот фото", reply)

    def test_number_roles_and_unfamiliar_wordings(self):
        for text, total in [("Сколько будут стоить пять latte?", 1550),
                            ("Мы впятером, по два латте каждому. Сколько заплатим?", 3100),
                            ("Латте с кокосом и карамелью каждому из пяти, сколько выйдет?", 1850),
                            ("На пять человек три латте, сколько?", 930),
                            ("Нас пятеро, но кофе будут только двое. Сколько латте?", 620),
                            ("Нас пятеро, всем по латте — во сколько обойдётся?", 1550),
                            ("латте на троих сколько", 930),
                            ("Посчитайте три флэт уайта", 900),
                            ("Сколько заплатим за 4 капучино?", 1120)]:
            with self.subTest(text=text):
                self.assert_estimate(text, total)

    def test_mixed_groups_bind_each_quantity_to_its_drink(self):
        self.assert_estimate("Два латте и три капучино сколько стоят?", 1460)
        self.assert_estimate("Два латте с карамелью и три без сиропа, какая сумма?", 1610)

    def test_ambiguous_group_asks_one_question_without_effects(self):
        for text in ["Сколько кофе на компанию из пяти человек?", "Пять латте и два сиропа, сколько будет?"]:
            with self.subTest(text=text):
                reply, _ = self.say(text)
                self.assertIn("?", reply)
                self.assertNotRegex(digits(reply), r"\b(?:1550|1850)\b")
                self.assertEqual(self.cart(), [])

    def test_without_photo_and_with_existing_cart(self):
        self.assert_estimate("Сколько стоят пять латте, без фото", 1550, photo=False)
        self.say("Возьму капучино")
        self.say("Заберу через час")
        before = copy.deepcopy(self.state())
        self.assert_estimate("Сколько пять латте?", 1550)
        self.assertEqual(self.cart(), [("D04", 1, [])])
        self.assertEqual(self.state()["requested_pickup_at"], before["requested_pickup_at"])

    def test_offer_acceptance_adds_exactly_once_and_orders_through_normal_path(self):
        self.say("Сколько выйдет латте на 5 человек?")
        self.say("Да, добавьте")
        self.assertEqual(self.cart(), [("D05", 5, [])])
        reply, _ = self.say("Оформляйте")
        self.assertIn("Итого: 1550", reply)
        self.say("Да")
        self.assertEqual([(o[1], o[2]) for o in self.orders()], [("pending", 1550)])
        self.say("Отмените мой заказ")
        self.say("Да, отмените, пожалуйста")
        self.assertEqual([(o[1], o[2]) for o in self.orders()], [("cancelled", 1550)])

    def test_refusing_the_offer_and_repeating_the_question_buy_nothing(self):
        self.say("Сколько пять латте?")
        self.say("Нет, пока просто спросил")
        self.assertEqual(self.cart(), [])
        self.say("Сколько пять латте?")
        self.say("Сколько пять латте?")
        self.assertEqual(self.cart(), [])

    def test_add_word_is_not_consent_to_checkout(self):
        self.say("Возьму латте")
        self.say("Оформляйте")
        self.say("Да, добавьте")
        self.assertEqual(self.orders(), [])

    def test_too_many_cups_gets_total_without_offer(self):
        # one line may hold 40 cups; the limit is now crossed at 41.
        reply, _ = self.say("Сколько 41 латте?")
        self.assertIn("= 12710", digits(reply))
        self.assertIsNone(self.state().get("offer"))
        self.assertIn("до 40", reply)


class GroupPriceWithoutModel(GroupPrice):
    model_kwargs = {"unavailable": True}


class ConsentSafety(Base):
    def place_order(self):
        self.say("Возьму латте")
        self.say("Оформляйте")
        self.say("Да")
        self.assertEqual([o[1] for o in self.orders()], ["pending"])

    def test_refusing_cancellation_never_prepares_it(self):
        for text in ["Не хочу отменять заказ", "Я не прошу отменить заказ", "Отменять заказ не нужно, просто спросить"]:
            with self.subTest(text=text):
                self.setUp()
                self.place_order()
                reply, _ = self.say(text)
                self.assertIn("не отменяю", reply)
                self.say("Да")
                self.assertEqual([o[1] for o in self.orders()], ["pending"])

    def test_positive_cancellation_still_needs_and_gets_consent(self):
        self.place_order()
        reply, _ = self.say("Отмените мой заказ")
        self.assertIn("Отменить весь заказ", reply)
        self.say("Да")
        self.assertEqual([o[1] for o in self.orders()], ["cancelled"])

    def test_packaging_wish_never_moves_to_the_next_order(self):
        self.say("Возьму капучино")
        self.say("Оформляйте")
        self.say("Да")
        reply, _ = self.say("К капучино положите крышку и салфетки")
        self.assertNotIn("сохранил", reply)
        self.assertIn("бариста", reply)
        self.say("Возьму эспрессо")
        self.say("Оформляйте")
        self.say("Да, всё верно")
        self.assertEqual([o[3] for o in self.orders()], ["", ""])
        self.say("Возьму латте")
        self.say("Положите крышку")
        self.say("Оформляйте")
        self.say("Да")
        self.assertEqual(self.orders()[0][3], "Положите крышку")


class FalseClaims(Base):
    model_kwargs = {"reply": "Убрала карамель."}

    def test_model_cannot_report_an_unapplied_removal(self):
        self.say("Латте с карамелью")
        reply, _ = self.say("Сделайте повкуснее")
        self.assertNotIn("Убрала", reply)
        self.assertEqual(self.cart(), [("D05", 1, ["syrup:caramel"])])


class CompoundRequests(Base):
    def test_choice_and_time_in_one_question(self):
        reply, _ = self.say("Добрый, хочу эспрессо тоник, через час заберу?")
        self.assertEqual(self.cart(), [("D18", 1, [])])
        when = datetime.fromisoformat(self.state()["requested_pickup_at"])
        self.assertLess(abs(when - datetime.now(timezone.utc) - timedelta(hours=1)), timedelta(minutes=3))
        reply, _ = self.say("через час заберу?")
        self.assertNotIn("Какой напиток", reply)
        self.assertEqual(self.cart(), [("D18", 1, [])])

    def test_show_and_buy_are_separate_objects(self):
        for text in ["Покажи флэт уайт и добавь латте", "Добавь латте, а покажи флэт уайт"]:
            with self.subTest(text=text):
                self.setUp()
                _, photos = self.say(text)
                self.assertEqual(photos, ["D06"])
                self.assertEqual(self.cart(), [("D05", 1, [])])

    def test_past_and_negated_drinks_are_not_bought(self):
        self.say("Латте был вкусный, возьму капучино")
        self.assertEqual(self.cart(), [("D04", 1, [])])
        self.setUp()
        self.say("Не латте, а капучино")
        self.assertEqual(self.cart(), [("D04", 1, [])])

    def test_syrup_numbers_and_bindings(self):
        reply, _ = self.say("Латте с 2 сиропами")
        self.assertEqual(self.cart(), [])
        self.assertIn("Какие сиропы", reply)
        self.say("Два латте, каждому кокос и карамель")
        self.assertEqual(self.cart(), [("D05", 2, ["syrup:caramel", "syrup:coconut"])])
        self.setUp()
        self.say("Два латте: первому кокос, второму карамель")
        self.assertEqual(sorted(self.cart()), [("D05", 1, ["syrup:caramel"]), ("D05", 1, ["syrup:coconut"])])
        self.setUp()
        self.say("Один латте с кокосом и ещё один без сиропа")
        self.assertEqual(self.cart(), [("D05", 1, ["syrup:coconut"]), ("D05", 1, [])])
        self.setUp()
        self.say("Латте не с карамелью, а с ванилью")
        self.assertEqual(self.cart(), [("D05", 1, ["syrup:vanilla"])])

    def test_flavour_edits_in_later_messages(self):
        self.say("Латте")
        self.say("Добавьте кокос")
        self.say("И карамель")
        self.assertEqual(self.cart(), [("D05", 1, ["syrup:caramel", "syrup:coconut"])])
        self.say("Замените карамель на ваниль")
        self.assertEqual(self.cart(), [("D05", 1, ["syrup:coconut", "syrup:vanilla"])])
        self.say("Уберите кокос")
        self.assertEqual(self.cart(), [("D05", 1, ["syrup:vanilla"])])
        self.say("Мне два")
        self.assertEqual(self.cart(), [("D05", 2, ["syrup:vanilla"])])

    def test_shown_group_and_single_reference(self):
        self.say("Сколько стоит облепиховый чай с имбирём?")
        self.say("Мне лучше капучино и айс латте, тогда")
        self.say("Да, я их возьму")
        self.assertEqual(self.cart(), [("D04", 1, []), ("D16", 1, [])])

    def test_number_inside_a_name_is_not_a_time(self):
        self.say("Возьму латте")
        self.say("давай кофе 3 в 1")
        self.assertIsNone(self.state().get("requested_pickup_at"))
        self.say("Заберу минут через 20")
        when = datetime.fromisoformat(self.state()["requested_pickup_at"])
        self.assertLess(abs(when - datetime.now(timezone.utc) - timedelta(minutes=20)), timedelta(minutes=3))

    def test_answers_are_not_replaced_by_a_card(self):
        reply, _ = self.say("Сколько калорий в латте?")
        self.assertIn("151 ккал", reply)
        reply, _ = self.say("Чем флэт уайт отличается от латте?")
        self.assertIn("200 мл", reply)
        self.assertIn("350 мл", reply)
        self.assertEqual(self.cart(), [])


class MemoryAndCare(Base):
    def test_model_sees_cards_and_estimates_from_deterministic_turns(self):
        self.say("Покажите капучино и айс латте")
        self.say("Сколько пять латте?")
        self.say("А что посоветуете к ним?")
        messages = self.model.calls[-1]
        history = "\n".join(m["content"] for m in messages if m["role"] in {"user", "assistant"})
        self.assertIn("Айс-латте", history)
        self.assertIn("1 550", history)
        self.assertEqual(sum(1 for m in messages if m["role"] == "user" and m["content"] == "Сколько пять латте?"), 1)

    def test_child_question_gets_an_answer_not_a_card(self):
        reply, photos = self.say("Ребёнку 7 лет можно латте?")
        self.assertIn("кофеин", reply)
        self.assertIn("врач", reply)
        self.assertEqual(photos, [])
        self.assertEqual(self.cart(), [])


class ScreenshotDecember7(Base):
    def test_restart_forgets_old_drink_and_a_quoted_choice_is_not_a_purchase(self):
        self.say("Сколько стоит двойной эспрессо?")
        self.say("/start")
        self.update({"callback_query": {"id": "cb2", "data": "mode:order",
                                        "from": {"id": self.chat, "is_bot": False},
                                        "message": {"message_id": 1, "chat": {"id": self.chat, "type": "private"},
                                                    "from": {"id": BOT, "is_bot": True}}}})
        self.assertIsNone(self.state().get("focus_code"))
        self.say("здрасте")
        self.say("Кофя")
        context = "\n".join(m["content"] for m in self.model.calls[-1])
        self.assertNotIn('"last_discussed_drink_code": "D01"', context)
        self.assertNotIn("selected_drink_code", context)
        for text in ["А с чего ты взяла что я хочу двойной эспрессо?",
                     "Почему ты решила, что я возьму капучино?",
                     "Я разве говорил, что хочу латте?"]:
            with self.subTest(text=text):
                self.say(text)
                self.assertEqual(self.cart(), [])
        self.say("Хочу двойной эспрессо")
        self.assertEqual(self.cart(), [("D01", 1, [])])


class CompoundWithoutModel(CompoundRequests):
    model_kwargs = {"unavailable": True}

    def test_reference_to_single_card_without_model(self):
        self.say("Покажите флэт уайт")
        self.say("Давайте его")
        self.assertEqual(self.cart(), [("D06", 1, [])])


if __name__ == "__main__":
    unittest.main()
