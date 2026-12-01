"""A CronJob's schedule: how many runs it starts in a week, worked out by hand."""

import unittest

from zoorik.kubernetes.schedule import runs_a_week, values


class RunsAWeekTest(unittest.TestCase):
    """runs_a_week: minutes x hours x days."""

    def test_a_schedule_starts_so_many_runs_a_week(self) -> None:
        """Each is the minutes of an hour by the hours of a day by the days of a week.

        */15 4 x 24 x 7; 9-17 on weekdays 1 x 9 x 5; 5/20 is 5, 25 and 45; 0/6 is 0, 6, 12 and 18; 1-5/2 is 1, 3 and 5.
        """
        schedules = {
            "0 2 * * *": 7,
            "*/15 * * * *": 672,
            "0 9-17 * * 1-5": 45,
            "30 1,13 * * MON-FRI": 10,
            "5/20 * * * *": 504,
            "0 0/6 * * *": 28,
            "0 2 ? * SUN": 1,
            " 0  0 * * 1-5/2 ": 3,
            "0 0 * * sat,sun": 2,
            "0 0 * * */2": 4,
            "0 0 * * 0,0": 1,
            "59 23 * * 6": 1,
        }
        for schedule, runs in schedules.items():
            with self.subTest(schedule):
                self.assertEqual(runs_a_week(schedule), runs)

    def test_days_of_the_month_and_months_are_not_taken_off(self) -> None:
        """A run on the first of a month may be on any day; with a day of the week too, either day is enough."""
        for schedule in ("0 0 1 * *", "0 0 1 * mon", "0 0 * JAN *", "0 0 */2 1 mon"):
            with self.subTest(schedule):
                self.assertEqual(runs_a_week(schedule), 7)

    def test_the_named_schedules(self) -> None:
        """A week has 168 hours and 7 days; a run a month or a year is at most one in a week."""
        named = {"@hourly": 168, "@Daily": 7, "@midnight": 7, "@weekly": 1, "@monthly": 1, "@yearly": 1, "@annually": 1}
        for schedule, runs in named.items():
            with self.subTest(schedule):
                self.assertEqual(runs_a_week(schedule), runs)

    def test_a_schedule_that_cant_be_read_has_none(self) -> None:
        """An interval, a zone in front, too few fields, values out of range, a range the wrong way, and no step."""
        schedules = (
            "@every 1h",
            "CRON_TZ=UTC 0 2 * * *",
            "0 2 * *",
            "",
            "0 25 * * *",
            "60 * * * *",
            "0 0 * * 7",
            "0 5-1 * * *",
            "*/0 * * * *",
            "*/00 * * * *",
            "0 2 * * L",
            "0 2 * * sunday",
            "0, 2 * * *",
            "-1 2 * * *",
        )
        for schedule in schedules:
            with self.subTest(schedule):
                self.assertIsNone(runs_a_week(schedule))


class ValuesTest(unittest.TestCase):
    """values: what one field names."""

    def test_a_field_names_values(self) -> None:
        """Every value, some, ranges, steps from 0, from a value and in a range, and several of these."""
        fields = {
            "*": {0, 1, 2, 3, 4, 5, 6},
            "?": {0, 1, 2, 3, 4, 5, 6},
            "3": {3},
            "2-4": {2, 3, 4},
            "*/3": {0, 3, 6},
            "2/3": {2, 5},
            "1-5/2": {1, 3, 5},
            "6,0-1": {6, 0, 1},
        }
        for field, named in fields.items():
            with self.subTest(field):
                self.assertEqual(values(field, 6), named)


if __name__ == "__main__":
    unittest.main()
