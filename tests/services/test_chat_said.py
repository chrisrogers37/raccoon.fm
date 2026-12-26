"""A routine's day and time count only if the person wrote them."""

import pytest

from raccoon.services import chat_said


def typed(*texts):
    return [chat_said.plain(text) for text in texts]


@pytest.mark.parametrize("text,time", [
    ("every friday at 7 pm", "19:00"), ("every friday at 7am", "07:00"), ("at 7:30 p.m. please", "19:30"),
    ("7.30pm", "19:30"), ("12 am", "00:00"), ("12 pm", "12:00"), ("at noon", "12:00"), ("at midnight", "00:00"),
    ("at 19:00", "19:00"), ("at 07:30", "07:30"), ("um 19 uhr", "19:00"), ("à 19h30", "19:30"), ("at 19", "19:00"),
    ("every morning at 7", "07:00"), ("every friday evening at 7", "19:00"), ("7 in the evening", "19:00"),
    ("every night at 11", "23:00"), ("Half past six in the evening", "18:30"), ("7PM", "19:00"),
    ("quarter to eight in the morning", "07:45"), ("a quarter past seven pm", "19:15"), ("six thirty pm", "18:30"),
    ("seven o'clock in the evening", "19:00"), ("at one pm", "13:00"), ("one pm", "13:00"),
    ("quarter to one pm", "12:45"), ("ten past seven pm", "19:10"), ("seven forty-five pm", "19:45"),
    ("7 at night", "19:00"), ("every friday at 7 pm mix my running playlist", "19:00"), ("at 12 noon", "12:00"),
    ("noon, please", "12:00"), ("midnight", "00:00"), ("every friday at 7 pm new york time", "19:00"),
    ("19:00 new york time", "19:00"), ("every friday at 19 New York time", "19:00"),
])
def test_a_time_that_was_said(text, time):
    assert chat_said.time(time, typed(text))
    other = f"{(int(time[:2]) + 12) % 24:02}{time[2:]}"
    assert not chat_said.time(other, typed(text))


@pytest.mark.parametrize("text", [
    "every friday at 7", "every friday at 7:30", "in the morning", "tomorrow", "every friday", "um 7 uhr",
    "every night at 2", "12 in the morning", "my morning mix at 7", "shuffle sunday morning every friday at 7",
    "the top 19 songs every friday", "every 3 days", "half past six", "seven o'clock", "shuffle this one every morning",
    "i am at the gym, every friday at 7", "my top 10 every morning", "top 10 every friday evening",
    "half past midnight", "quarter to midnight", "keep it at 20 songs and shuffle it every friday",
    "keep it at 20 new ones every friday", "keep it at 10 songs every morning", "at 20% every friday",
    "shuffle my midnight playlist every friday", "shuffle my 3 am playlist every friday", "my 7 pm mix every friday",
    "keep it at 20 new york songs every friday",
])
def test_a_time_that_was_not_said(text):
    said = typed(text)
    assert not any(chat_said.time(f"{hour:02}:{minute}", said) for hour in range(24) for minute in ("00", "30"))


@pytest.mark.parametrize("answer,time", [
    ("pm", "19:00"), ("am!", "07:00"), ("evening", "19:00"), ("in the morning please", "07:00"),
    ("at night", "19:00"), ("19", "19:00"),
])
def test_the_answer_to_the_question_completes_the_time(answer, time):
    said = typed(answer, "every friday at 7")
    assert [f"{hour:02}:00" for hour in range(24) if chat_said.time(f"{hour:02}:00", said)] == [time]


def test_the_newest_half_of_the_day_counts():
    said = typed("no, pm", "am", "every friday at 7")
    assert chat_said.time("19:00", said) and not chat_said.time("07:00", said)


@pytest.mark.parametrize("text,day", [
    ("every friday at 7 pm", "fri"), ("every fri", "fri"), ("on tuesdays, every week", "tue"),
    ("every day", "every_day"), ("daily", "every_day"), ("every morning at 7", "every_day"),
    ("every six hours", "every_6h"), ("twice a day, every day", "every_12h"), ("every three days", "every_3d"),
    ("once a day", "every_day"), ("every working day", "weekdays"), ("Every weekday", "weekdays"),
    ("on weekdays", "weekdays"), ("every week, Monday to Friday", "weekdays"),
    ("every friday mix my running playlist", "fri"), ("every sat", "sat"), ("on sun", "sun"), ("sat at 7 pm", "sat"),
    ("Sun, 7 pm", "sun"), ("sun", "sun"), ("sundays", "sun"), ("fri 7 pm", "fri"),
])
def test_a_day_that_was_said(text, day):
    assert chat_said.day(day, typed(text))


@pytest.mark.parametrize("text", [
    "tomorrow at 7 pm", "every week at 7 pm", "tonight", "weekly", "every now and then", "regularly at 7 pm",
    "every other friday", "every second day", "every day except sunday", "once a month on friday", "my top 6 hits",
    "my playlist is six hours long", "what i added in the last 3 days", "a 12 hour playlist", "shuffle my sun playlist",
    "i sat down, shuffle this", "shuffle my friday playlist at 7 pm", "my sunday mix at 7 pm", "my daily mix at 7 pm",
    "my friday mix that i made",
    "my weekday songs at 7 pm",
])
def test_a_day_that_was_not_said(text):
    assert not any(chat_said.day(day, typed(text)) for day in chat_said.DAYS)


@pytest.mark.parametrize("name,text,rest", [
    ("Monday Motivation", "shuffle monday motivation at 7 pm", "shuffle   at 7 pm"),
    ("Friday", "shuffle friday every friday", "shuffle   every friday"), ("Friday", "friday!", "friday!"),
    ("Sun", "every sunday shuffle sun", "every sunday shuffle  "),
])
def test_a_playlists_name_says_no_day(name, text, rest):
    assert chat_said.without(name, [text]) == [rest]


def test_a_day_in_another_language_is_asked_about_and_its_time_is_not():
    said = typed("Mische meine Lieder jeden Freitag um 19 Uhr")
    assert not chat_said.day("fri", said) and chat_said.time("19:00", said)


@pytest.mark.parametrize("missing,said,question", [
    (["day"], ["at 7 pm"], chat_said.WHICH_DAY), (["day", "time"], ["at 7"], chat_said.DAY_AND_TIME),
    (["time"], ["every friday"], chat_said.WHAT_TIME), (["time"], ["my top 5 every friday"], chat_said.WHAT_TIME),
    (["time"], ["every friday at 7"], "At what time exactly, 7:00 AM or 7:00 PM?"),
    (["time"], ["half past six", "every friday"], "At what time exactly, 6:30 AM or 6:30 PM?"),
    (["time"], ["8", "every friday at 7"], "At what time exactly, 8:00 AM or 8:00 PM?"),
])
def test_the_question_is_about_what_is_missing(missing, said, question):
    assert chat_said.question(missing, typed(*said)) == question
