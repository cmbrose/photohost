import json

import pytest

from api.changelog import PATH, ChangelogError, load, validate


def entry(text, date="2026-11-24"):
    return {"date": date, "text": text}


def test_committed_changelog_follows_the_rules():
    entries = load(PATH)
    assert entries
    assert len({json.dumps(e) for e in entries}) == len(entries)


@pytest.mark.parametrize("text", [
    "Search finds photos of several people at once.",
    "Prefer B keeps photo B and marks A as junk. Keep B leaves A unchanged.",
    "Version 1.2 is out. It is faster.",
])
def test_plain_entries_of_up_to_two_sentences_are_accepted(text):
    assert validate([entry(text)])


@pytest.mark.parametrize("text, reason", [
    ("One. Two. Three.", "sentences"),
    ("What changed? A lot! Really.", "sentences"),
    ("x" * 241, "characters"),
    ("[Mobile] Review screens fit phones.", "brackets"),
    ("Mobile: review screens fit phones.", "tag"),
    ("Performance fixes: the timeline loads faster.", "tag"),
    ("(recognition) Face names are more accurate.", "tag"),
    ("Review screens fit phones (mobile).", "tag"),
    ("Mobile experience review made review screens fit phones.", "agent"),
    ("Recognition improvement now catches wrong names.", "agent"),
    ("First line.\nSecond line.", "plain"),
    ("<b>Bold</b> change.", "plain"),
    (" padded.", "whitespace"),
    ("", "non-empty"),
])
def test_entries_that_are_long_tagged_or_markup_are_rejected(text, reason):
    with pytest.raises(ChangelogError, match=reason):
        validate([entry(text)])


@pytest.mark.parametrize("bad", [
    {"date": "2026-11-24"},
    {"text": "No date."},
    {"date": "2026-11-24", "text": "Ok.", "agent": "mobile"},
    {"date": "2026-13-01", "text": "Ok."},
    {"date": "2026-02-31", "text": "Ok."},
    {"date": "2026-02-29", "text": "Ok."},
    {"date": "0000-01-01", "text": "Ok."},
    {"date": "24 Nov 2026", "text": "Ok."},
    {"date": "2026-11-24", "text": 5},
    "Ok.",
])
def test_entries_need_exactly_a_valid_date_and_text(bad):
    with pytest.raises(ChangelogError):
        validate([bad])


def test_a_leap_day_is_a_real_date():
    assert validate([entry("Ok.", "2028-02-29")])


def test_entries_must_be_newest_first():
    older, newer = entry("Older.", "2026-11-20"), entry("Newer.", "2026-11-21")
    assert validate([newer, older, entry("Same day.", "2026-11-20")])
    with pytest.raises(ChangelogError, match="newest first"):
        validate([older, newer])


def test_changelog_must_be_a_list():
    with pytest.raises(ChangelogError):
        validate({"entries": []})
