import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from core.paradnaya_time import TimeRequestError, has_time_request, pickup_time, strip_time_expressions


class SpokenTime(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 2, 14, 0, 0, tzinfo=ZoneInfo("Europe/Moscow"))

    def test_arrival_verbs_and_spoken_relative_times(self):
        for phrase, minutes in [
            ("приду через час", 60), ("подойду через полчаса", 30),
            ("заберу через полтора часа", 90), ("буду через два часа", 120),
            ("через пятнадцать минут", 15), ("через двадцать пять минут", 25),
            ("через час и пятнадцать минут", 75), ("через час с половиной", 90),
            ("через четверть часа", 15), ("через 1,5 часа", 90),
            ("через пару часов", 120), ("через две недели", 14 * 24 * 60),
            ("заберу через 60 минут", 60), ("через 30минут", 30),
        ]:
            with self.subTest(phrase=phrase):
                self.assertTrue(has_time_request(phrase))
                self.assertEqual(datetime.fromisoformat(pickup_time(phrase, self.now)),
                                 self.now + timedelta(minutes=minutes))

    def test_absolute_times_and_explicit_dates(self):
        for phrase, expected in [
            ("Приду в 18:30", (2, 18, 30)), ("Заберу к 18.30", (2, 18, 30)),
            ("на 18:30", (2, 18, 30)), ("завтра в 18:30", (3, 18, 30)),
            ("05.12 в 18:30", (5, 18, 30)), ("05/12/2026 в 18:30", (5, 18, 30)),
            ("18:30", (2, 18, 30)), ("к 18", (2, 18, 0)),
            ("в 18 часов", (2, 18, 0)), ("в 12:00", (3, 12, 0)),
            ("подойду к18:30", (2, 18, 30)),
        ]:
            with self.subTest(phrase=phrase):
                result = datetime.fromisoformat(pickup_time(phrase, self.now))
                self.assertEqual((result.day, result.hour, result.minute), expected)
                self.assertEqual(result.utcoffset(), timedelta(hours=3))

    def test_no_arbitrary_time_from_date_guest_count_or_hour_word(self):
        for phrase in ["на 1 гостя", "столик на двоих", "на 05.12", "05.12.2026",
                       "завтра", "сегодня", "сколько часов работаете?", "один латте",
                       "разговор через интернет", "к 05.12", "31/12/2026"]:
            with self.subTest(phrase=phrase):
                self.assertIsNone(pickup_time(phrase, self.now))
                self.assertFalse(has_time_request(phrase))

    def test_out_of_window_and_invalid_explicit_dates_are_not_silently_ignored(self):
        for phrase in ["через пять минут", "через 0 часов", "через три недели",
                       "сегодня в 12:00", "сегодня в 14:10", "31.02 в 18:00",
                       "завтра в 25:00", "в 18:75", "20.12 в 18:30"]:
            with self.subTest(phrase=phrase):
                with self.assertRaises(TimeRequestError):
                    pickup_time(phrase, self.now)

    def test_time_quantities_do_not_turn_into_cup_quantities(self):
        for phrase, remaining in [
            ("хочу латте через два часа", "хочу латте"),
            ("два латте через полтора часа", "два латте"),
            ("один латте к 18:30", "один латте"),
            ("два латте 05.12 в 18:30", "два латте"),
        ]:
            with self.subTest(phrase=phrase):
                self.assertEqual(" ".join(strip_time_expressions(phrase).split()), remaining)

    def test_relative_time_uses_moscow_when_now_is_utc(self):
        utc = self.now.astimezone(timezone.utc)
        result = datetime.fromisoformat(pickup_time("через час", utc))
        self.assertEqual(result.hour, 15)
        self.assertEqual(result.utcoffset(), timedelta(hours=3))

    def test_minimum_relative_duration_is_not_rounded_into_the_past(self):
        now = self.now.replace(second=43, microsecond=123456)
        result = datetime.fromisoformat(pickup_time("через пятнадцать минут", now))
        self.assertEqual(result - now, timedelta(minutes=15))


if __name__ == "__main__":
    unittest.main()
