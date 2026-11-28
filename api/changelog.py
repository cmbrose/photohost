"""The changelog: a committed list of notable deployed changes, newest first."""

import json
import re
from datetime import date as calendar_date
from pathlib import Path

PATH = Path(__file__).with_name("changelog.json")
MAX_SENTENCES = 2
MAX_CHARS = 240
# The scheduled agents' names; entries describe the change, never who made it.
AGENT_NAMES = ("app optimization", "recognition improvement", "mobile experience review",
               "daily job health", "photo viewer app")
WORD = r"[\w/&-]+"


class ChangelogError(ValueError):
    pass


def sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def real_date(text):
    try:
        return calendar_date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def entry_problem(entry):
    """Why an entry breaks the changelog rules, or None."""
    if not isinstance(entry, dict) or set(entry) != {"date", "text"}:
        return "must be an object with exactly date and text"
    date, text = entry["date"], entry["text"]
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or not real_date(date):
        return "date must be a real calendar date in YYYY-MM-DD form"
    if not isinstance(text, str) or text != text.strip() or not text:
        return "text must be non-empty, without surrounding whitespace"
    if re.search(r"[\x00-\x1f<>\[\]]", text):
        return "text must be one plain line without brackets or markup"
    if len(text) > MAX_CHARS:
        return f"text must be at most {MAX_CHARS} characters"
    if len(sentences(text)) > MAX_SENTENCES:
        return f"text must be at most {MAX_SENTENCES} sentences"
    if (re.match(rf"({WORD} ?){{1,2}}:\s", text) or text.startswith("(")
            or re.search(rf"\(({WORD} ?){{1,2}}\)[.!?]?$", text)):
        return "text must not carry an area or agent tag"
    lowered = text.lower()
    if any(re.search(rf"\b{re.escape(name)}\b", lowered) for name in AGENT_NAMES):
        return "text must not name the agent that made the change"
    return None


def validate(entries):
    if not isinstance(entries, list):
        raise ChangelogError("changelog must be a list")
    for index, entry in enumerate(entries):
        if problem := entry_problem(entry):
            raise ChangelogError(f"entry {index + 1}: {problem}")
    dates = [entry["date"] for entry in entries]
    if dates != sorted(dates, reverse=True):
        raise ChangelogError("entries must be ordered newest first")
    return entries


def load(path=PATH):
    return validate(json.loads(Path(path).read_text(encoding="utf-8")))
