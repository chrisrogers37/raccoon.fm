"""Whether the person said on which day and at what time a routine should run, and the one question if they didn't.

The language model proposes both. They count only if the person wrote them, so "at 7" without AM or PM is asked about
and never filled in. The words are looked for in English. A day in another language is asked about once, too.

``texts`` is what the person typed, the newest first, each one through ``plain``.
"""

import re

from raccoon.services.schedule_utils import NAMED_WEEKDAYS, WEEKDAYS

WHICH_DAY = "On which day? For example every day, every weekday or every Friday."
WHAT_TIME = "At what time? For example 7:00 AM or 19:00."
DAY_AND_TIME = "On which day, and at what time? For example every Friday at 7:00 PM."

_NUMBERS = {word: str(number) for number, word in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}
# "This one" is no number.
_NUMBER = re.compile(
    rf"\b({'|'.join(word for word in _NUMBERS if word != 'one')}"
    r"|(?<=at )one|(?<=past )one|(?<=quarter to )one|one(?= [ap]\.?m\b))\b")
_MINUTES = {"quarter": 15, "half": 30, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50}

# "My friday playlist", "my 3 am mix" and "20 songs" only name or count something. "Mix my playlist" is a wish.
_NOT_A_NAME = (r"(?! ?(?:playlists?|songs?|tracks?|finds?|artists?|albums?"
               r"|mix(?! (?:my|the|this|that(?! i\b)|it|up)\b))\b)")

# The hours that a part of the day can mean.
_PARTS = {"am": range(12), "pm": range(12, 24), "morning": range(1, 12), "afternoon": range(12, 19),
          "evening": range(16, 24), "night": range(18, 24)}
_PART = "(morning|afternoon|evening|night)"
# "Every friday evening" says it, "sunday morning" could be a playlist.
_NAMED_PART = re.compile(
    rf"\bin the {_PART}\b|\bat (night)\b|\b(?:every|each) (?:\w*day )?{_PART}\b|^(?:the )?{_PART}(?: please)?\W*$"
    # Only as the whole answer: "I am" is no time.
    r"|^(?:(?:no|yes|ok),? )?([ap])\.?m(?:,? please)?\W*$"
)
# "7", "7:30", "7.30", "19h30", "19 uhr", "7 pm", "7 p.m." and "7 in the evening"
_CLOCK = re.compile(
    r"(?<![\d:.,])(?P<at>\b(?:at|um|à) )?(?P<hour>\d{1,2})"
    # "20 new ones" counts something, "19 New York time" doesn't.
    r"(?! (?:new(?! (?:york|zealand) time\b)|more|of|percent|minutes?|hours?|days?)\b)"
    r"(?:[:.h](?P<minute>[0-5]\d))?"
    rf"(?: ?(?P<half>[ap])\.?m\b| ?(?P<full>uhr|h)\b|(?P<part> in the {_PART}\b| at night\b))?"
    rf"(?![\d:%]){_NOT_A_NAME}"
)
_ONLY_A_NUMBER = re.compile(r"\W*\d{1,2}\W*")
_NAMED_TIMES = {time: re.compile(rf"\bat (?:12 )?(?:{words})\b{_NOT_A_NAME}|^(?:12 )?(?:{words})(?:,? please)?\W*$")
                for time, words in (("12:00", "noon|midday"), ("00:00", "midnight"))}


def _weekday(short, name):
    # "Sun" and "sat" are other words, too.
    alone = rf"\b(?:every|each|on) {short}\b|^{short}(?=\W*$| at\b|,? \d)" if short in ("sat", "sun") else (
        rf"\b{short}(?:rs?|s)?\b")
    return re.compile(rf"(?:\b{name.lower()}s?\b|{alone}){_NOT_A_NAME}")


_HOURS = r"[ -]?(?:h|hrs?|hours?)\b"
DAYS = {
    "every_day": re.compile(r"\b(?:every|each) (?:single )?(?:day|morning|afternoon|evening|night)\b"
                            rf"|\b(?:daily|everyday|nightly|once a day)\b{_NOT_A_NAME}"),
    "weekdays": re.compile(rf"\b(?:weekdays?|workdays?|working days?)\b{_NOT_A_NAME}"
                           r"|\bmon(?:day)?s? ?(?:to|through|thru|until|-) ?fri(?:day)?s?\b"),
    **{short: _weekday(short, name) for short, name in zip(NAMED_WEEKDAYS, WEEKDAYS)},
    "every_6h": re.compile(rf"\b(?:every|each) 6{_HOURS}|\b6[ -]?hourly\b"),
    "every_12h": re.compile(rf"\b(?:every|each) 12{_HOURS}|\b12[ -]?hourly\b|\btwice a day\b"),
    "every_3d": re.compile(r"\b(?:every|each) (?:3 days|3rd day|third day)\b"),
}
# No routine can do these, and "every other friday" is not every Friday.
_LESS_OFTEN = re.compile(r"\bevery (?:other|second|2|2nd)\b|\bexcept\b|\bbut not\b|\bmonth")


def plain(text):
    """The text in small letters, with its times in digits: "half past six" is "6:30"."""
    text = " ".join(text.casefold().split())
    text = _NUMBER.sub(lambda found: _NUMBERS[found[1]], text)
    text = re.sub(r"\b(?:a )?(quarter|half|\d{1,2})(?: minutes)? past (\d{1,2})\b",
                  lambda found: f"{found[2]}:{_MINUTES.get(found[1]) or int(found[1]):02}", text)
    text = re.sub(r"\b(?:a )?quarter to (\d{1,2})\b", lambda found: f"{(int(found[1]) - 2) % 12 + 1}:45", text)
    text = re.sub(r"\b(\d{1,2}) (fifteen|twenty|thirty|forty|fifty)(?:[ -]([1-9]))?\b",
                  lambda found: f"{found[1]}:{_MINUTES[found[2]] + int(found[3] or 0)}", text)
    return re.sub(r"\b(\d{1,2}) ?o.?clock\b", r"at \1", text)


def without(name, texts):
    """The texts without a playlist's name: "Monday Motivation" says no day. One that is nothing but the name stays."""
    name = re.compile(rf"(?<!\w){re.escape(plain(name))}(?!\w)")
    rests = [name.sub(" ", text, count=1) for text in texts]
    return [rest if re.search(r"\w", rest) else text for rest, text in zip(rests, texts)]


def day(value, texts):
    """Whether the person wrote this day, or this interval."""
    return any(DAYS[value].search(text) and not _LESS_OFTEN.search(text) for text in texts)


def time(value, texts):
    """Whether the person wrote this time ("19:00"), and which half of the day they mean."""
    hour, minute = map(int, value.split(":"))
    if value in _NAMED_TIMES and any(_NAMED_TIMES[value].search(text) for text in texts):
        return True
    open_hour = False
    for clock in _clocks(texts):
        if int(clock["minute"] or 0) != minute:
            continue
        if _on_24_hours(clock):
            if int(clock["hour"]) == hour:
                return True
        elif int(clock["hour"]) % 12 == hour % 12:
            if clock["half"] and hour in _PARTS[clock["half"] + "m"]:
                return True
            open_hour = open_hour or not clock["half"]
    return open_hour and any(hour in _PARTS[part] for part in _said_parts(texts))


def question(missing, texts):
    """The one short question for what is missing."""
    if "day" in missing:
        return DAY_AND_TIME if "time" in missing else WHICH_DAY
    for clock in _clocks(texts):
        if not clock["half"] and not _on_24_hours(clock):
            said = f"{clock['hour']}:{clock['minute'] or '00'}"
            return f"At what time exactly, {said} AM or {said} PM?"
    return WHAT_TIME


def _clocks(texts):
    """The times in the texts. Any other number counts something, as in "my top 10 every morning"."""
    for text in texts:
        alone = _ONLY_A_NUMBER.fullmatch(text)
        for clock in _CLOCK.finditer(text):
            if alone or any(clock[sign] for sign in ("at", "minute", "half", "full", "part")):
                yield clock


def _on_24_hours(clock):
    return clock["hour"][0] == "0" or int(clock["hour"]) > 12


def _said_parts(texts):
    """The parts of the day in the newest message that names one."""
    for text in texts:
        found = [next(filter(None, groups)) for groups in _NAMED_PART.findall(text)]
        if found:
            return [part if part in _PARTS else part + "m" for part in found]
    return []
