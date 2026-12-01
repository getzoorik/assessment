"""A CronJob's schedule: how often it starts a run in a week, at most."""

import re
from typing import Optional, Set

# The days of the week by name, as their numbers.
DAYS = {"sun": "0", "mon": "1", "tue": "2", "wed": "3", "thu": "4", "fri": "5", "sat": "6"}
# The schedules with a name of their own, by how many runs a week they start at most.
NAMED = {"@hourly": 168, "@daily": 7, "@midnight": 7, "@weekly": 1, "@monthly": 1, "@yearly": 1, "@annually": 1}
NAME = re.compile("[a-z]{3}")
# A part of a field: every value or ?, one value, or a range of values, and then the step between them.
PART = re.compile(r"(?:[*?]|(\d+)(?:-(\d+))?)(?:/(\d+))?")
# Minute, hour, day of the month, month and day of the week.
FIELDS = 5
# The field of a day that any day meets.
ANY_DAY = ("*", "?")


def runs_a_week(schedule: str) -> Optional[int]:
    """Give how many runs a schedule starts in a week at most; None for one that can't be read.

    The days of the month and the months that it leaves out aren't taken off.
    """
    text = schedule.strip().lower()
    if text in NAMED:
        return NAMED[text]
    fields = NAME.sub(lambda name: DAYS.get(name.group(), name.group()), text).split()
    if len(fields) != FIELDS:
        return None
    minute, hour, day_of_month, _, day_of_week = fields
    minutes, hours, days = values(minute, 59), values(hour, 23), values(day_of_week, 6)
    if minutes is None or hours is None or days is None:
        return None
    # Where the day of the month is given too, a day that meets one of the two is enough.
    return len(minutes) * len(hours) * (len(days) if day_of_month in ANY_DAY else 7)


def values(field: str, last: int) -> Optional[Set[int]]:
    """Give the values from 0 to last that a field of a schedule names; None for one that can't be read."""
    found: Set[int] = set()
    for part in field.split(","):
        match = PART.fullmatch(part)
        if match is None:
            return None
        low, high, step = (None if text is None else int(text) for text in match.groups())
        start = 0 if low is None else low
        # A value with a step goes on from there, as * does.
        end = high if high is not None else start if low is not None and step is None else last
        if step == 0 or not start <= end <= last:
            return None
        found.update(range(start, end + 1, 1 if step is None else step))
    return found
