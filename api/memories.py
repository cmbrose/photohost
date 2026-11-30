"""Memories: small, explainable selections of photos for a gallery or a slideshow.

Every mode is a plain query over the owner's active, dated photos followed by an even,
deterministic sample. Nothing is learned or scored: a selection is the same each time the
same library is asked the same question, and the response says how it was chosen.
"""

from calendar import month_name
from collections import defaultdict, deque
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_LIMIT = 60
MAX_LIMIT = 200
MAX_PEOPLE = 8
MAX_WINDOW_DAYS = 7
MAX_EXCLUDED = 2000
FIRST_YEAR = 1900  # Earlier dates are clock errors (0001-01-01), not memories.
SIMILAR_BITS = 10
RECENT_SHOTS = 12
HASH_MASK = (1 << 64) - 1

# Only photos with a known date taken can be placed in a year; sort_at falls back to the import
# time, which would present a file imported today as a memory from today. Dates after the
# current year are clock errors too.
READY = ("p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL "
         "AND p.taken_at_local IS NOT NULL AND p.sort_at>=? AND p.sort_at<?")
PHOTO_COLUMNS = "p.id,p.sha256,p.ext,p.width,p.height,p.sort_at,p.original_state,p.city,p.region,p.country"
FLOOR = f"{FIRST_YEAR}-01-01"
Mode = Literal["person_years", "on_this_day", "year_recap", "family"]


class MemoryEdits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keep_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=MAX_LIMIT)
    exclude_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=MAX_EXCLUDED)


def ceiling(today):
    return f"{today.year + 1:04d}-01-01"


def spread(items, count):
    """Pick count items evenly through a list; the centre of each equal slice, so no end is favoured."""
    size = len(items)
    if count >= size:
        return list(items)
    return [items[(2 * i + 1) * size // (2 * count)] for i in range(count)]


def allocate(sizes, limit):
    """Share limit slots between buckets, small buckets keeping all they have.

    Returns {bucket: slots}. When there are more buckets than slots, buckets are spread evenly
    and get one slot each.
    """
    keys = [key for key, size in sizes.items() if size > 0]
    if len(keys) > limit:
        return {key: 1 for key in spread(keys, limit)}
    quotas, remaining = {}, limit
    for index, key in enumerate(sorted(keys, key=lambda k: (sizes[k], k))):
        quotas[key] = min(sizes[key], remaining // (len(keys) - index))
        remaining -= quotas[key]
    return quotas


def choose(candidates, slots):
    """Pick slots from (id, sort_at, weight) rows in date order: heavier weights first, each spread in time."""
    if slots >= len(candidates):
        return list(candidates)
    chosen = []
    for weight in sorted({row[2] for row in candidates}, reverse=True):
        tier = [row for row in candidates if row[2] == weight]
        chosen += spread(tier, min(len(tier), slots - len(chosen)))
        if len(chosen) == slots:
            break
    return sorted(chosen, key=lambda row: (row[1], row[0]))


def varied_rows(rows, kept):
    """Prefer one representative per burst, without suppressing a photo explicitly kept."""
    pinned = defaultdict(list)
    for pid, stamp, _, phash in rows:
        if pid in kept and phash is not None:
            pinned[stamp[:10]].append(phash)
    result = []
    recent = deque(maxlen=RECENT_SHOTS)
    day = None
    for row in rows:
        pid, stamp, weight, phash = row
        if stamp[:10] != day:
            recent.clear()
            day = stamp[:10]
        if pid not in kept and phash is not None:
            if any(((other ^ phash) & HASH_MASK).bit_count() <= SIMILAR_BITS for other in pinned.get(day, ())):
                continue
            match = next((i for i in reversed(recent)
                          if ((result[i][3] ^ phash) & HASH_MASK).bit_count() <= SIMILAR_BITS), None)
            if match is not None:
                if weight > result[match][2]:
                    result[match] = row
                continue
            recent.append(len(result))
        result.append(row)
    return sorted(result, key=lambda row: (row[1], row[0]))


def anniversary(anchor, year):
    try:
        return anchor.replace(year=year)
    except ValueError:  # 29 February in a year without one
        return date(year, 2, 28)


def anniversary_years(years, today, window_days):
    """Earlier years worth searching: those with photos, plus their neighbours when the window spans New Year."""
    found = set(years)
    probe = anniversary(today, 2001)
    if (probe - timedelta(days=window_days)).year != 2001 or (probe + timedelta(days=window_days)).year != 2001:
        found |= {year - 1 for year in years} | {year + 1 for year in years}
    return sorted(year for year in found if FIRST_YEAR <= year < today.year)


def plural(count, noun):
    return f"{count} {noun}{'' if count == 1 else 's'}"


def regroup(rows, width, label):
    """Bucket (id, sort_at, weight) rows by the first width characters of sort_at: a year or a month."""
    buckets = {}
    for row in rows:
        buckets.setdefault(row[1][:width], []).append(row)
    return {key: (label(key), {}, items) for key, items in buckets.items()}


def month_label(key):
    return month_name[int(key[5:7])]


def register(app, database, current_user, photo_json):
    DB = Annotated[object, Depends(database, scope="function")]
    Owner = Annotated[int, Depends(current_user)]
    base = "/photos/api/memories"

    def local_date(value):
        if value is None:
            return date.today()
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise HTTPException(422, "Enter a valid calendar date.") from exc

    def years_with_photos(db, owner, today):
        return [{"year": int(row[0]), "count": row[1]} for row in db.execute(
            "SELECT substr(p.sort_at,1,4) AS year,count(*) FROM photos p WHERE " + READY + " GROUP BY year ORDER BY year DESC",
            (owner, FLOOR, ceiling(today)))]

    def recap_year(years, today):
        past = [item["year"] for item in years if item["year"] < today.year]
        return past[0] if past else years[0]["year"] if years else None

    def named_person(db, owner, person_id):
        row = db.execute("SELECT id,name,hidden FROM people WHERE id=? AND owner_id=?", (person_id, owner)).fetchone()
        if row is None:
            raise HTTPException(404, "Person not found")
        if row["hidden"]:
            raise HTTPException(422, "That person is hidden.")
        return {"id": row["id"], "name": (row["name"] or "").strip() or "Unnamed person"}

    def candidates(db, owner, start, end, people=(), everyone=False):
        """(id, sort_at, weight) for ready photos from start up to end (exclusive), oldest first.

        With people, only photos showing at least one of them (all of them, when everyone is set);
        the weight is how many of them each photo shows.
        """
        join, weight, args = "", "1", []
        if people:
            ids = ",".join("?" for _ in people)
            # Grouped once and joined, never correlated per photo, for the same reason as the photo filters.
            join = (" JOIN (SELECT pp.photo_id,count(DISTINCT pp.person_id) AS n FROM v_photo_person pp "
                    "JOIN people pe ON pe.id=pp.person_id "
                    f"WHERE pp.person_id IN ({ids}) AND pe.owner_id=? AND pe.hidden=0 GROUP BY pp.photo_id) w ON w.photo_id=p.id")
            weight = "w.n"
            args = [*people, owner]
        args += [owner, max(start, FLOOR), end]
        sql = f"SELECT p.id,p.sort_at,{weight},p.phash FROM photos p{join} WHERE {READY} ORDER BY p.sort_at,p.id"
        found = [tuple(row) for row in db.execute(sql, args)]
        return [row for row in found if row[2] == len(people)] if everyone else found

    def suggestion_memberships(db, owner, top, bits):
        if not bits:
            return []
        # v_photo_person is unique per (photo, person), so summing the three possible
        # bits gives one membership mask per photo, even when both a face and a tag match.
        values = ",".join("(?,?)" for _ in bits)
        sql = (f"WITH chosen(person_id,bit) AS (VALUES {values}) "
               "SELECT p.id,p.sort_at,sum(c.bit),p.phash FROM v_photo_person pp "
               "JOIN chosen c ON c.person_id=pp.person_id JOIN people pe ON pe.id=pp.person_id "
               f"JOIN photos p ON p.id=pp.photo_id WHERE pe.owner_id=? AND pe.hidden=0 AND {READY} "
               "GROUP BY p.id ORDER BY p.sort_at,p.id")
        args = [n for pair in bits.items() for n in pair] + [owner, owner, FLOOR, top]
        return [tuple(row) for row in db.execute(sql, args)]

    def curate(db, owner, buckets, limit, edits=None, varied=True):
        """Turn {key: (label, extra, candidates)} into response groups holding at most limit photos."""
        kept = set(edits.keep_ids) if edits else set()
        excluded = set(edits.exclude_ids) if edits else set()
        eligible = {row[0] for value in buckets.values() for row in value[2]}
        if len(kept) > limit or kept & excluded or not kept <= eligible:
            raise HTTPException(422, "The photos to keep no longer match this memory. Reset the selection and try again.")
        buckets = {key: (label, extra, [row for row in rows_ if row[0] not in excluded])
                   for key, (label, extra, rows_) in buckets.items()}
        pinned = {key: [row for row in value[2] if row[0] in kept] for key, value in buckets.items()}
        available = {key: [row for row in (varied_rows(value[2], kept) if varied else value[2]) if row[0] not in kept]
                     for key, value in buckets.items()}
        quotas = allocate({key: len(rows_) for key, rows_ in available.items()}, limit - len(kept))
        picks = {key: sorted(pinned[key] + choose(available[key], quotas.get(key, 0)), key=lambda row: (row[1], row[0]))
                 for key in buckets if pinned[key] or quotas.get(key, 0)}
        ids = [row[0] for rows_ in picks.values() for row in rows_]
        found = {}
        if ids:
            found = {row["id"]: dict(row) for row in db.execute(
                f"SELECT {PHOTO_COLUMNS} FROM photos p WHERE p.owner_id=? AND p.id IN ({','.join('?' for _ in ids)})", (owner, *ids))}
        groups = []
        for key, (label, extra, rows_) in buckets.items():
            if key in picks:
                groups.append({"key": key, "label": label, **extra, "total": len(rows_), "shown": len(picks[key]),
                               "items": [photo_json(found[row[0]]) for row in picks[key] if row[0] in found]})
        shown = sum(group["shown"] for group in groups)
        matches = sum(len(value[2]) for value in buckets.values())
        return groups, matches, shown

    @app.get(base + "/options")
    def options(db: DB, owner: Owner, on_date: str | None = Query(None, alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$",
                description="The viewer's calendar date; defaults to the server's.")):
        today = local_date(on_date)
        years = years_with_photos(db, owner, today)
        return {"years": years, "default_year": recap_year(years, today), "default_limit": DEFAULT_LIMIT,
                "max_limit": MAX_LIMIT, "max_people": MAX_PEOPLE, "max_window_days": MAX_WINDOW_DAYS,
                "max_excluded": MAX_EXCLUDED}

    def memory_inputs(
        mode: Mode,
        person_id: int | None = Query(None, description="person_years: the person to follow through the years."),
        person_ids: list[int] = Query(default=[], max_length=MAX_PEOPLE, description="family: the people to include."),
        match: Literal["any", "all"] = Query("any", description="family: any selected person (photos with more of them first), or all of them in one photo."),
        on_date: str | None = Query(None, alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$",
                                    description="The viewer's calendar date, bounding all modes; defaults to the server's."),
        window_days: int = Query(3, ge=0, le=MAX_WINDOW_DAYS, description="on_this_day: days either side of the date to include."),
        year: int | None = Query(None, ge=FIRST_YEAR, le=9998, description="year_recap: the year; defaults to the latest complete year with photos."),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Most photos to select."),
        varied: bool = Query(True, description="Prefer visually distinct photos from the same day."),
    ):
        return dict(mode=mode, person_id=person_id, person_ids=person_ids, match=match,
                    today=local_date(on_date), window_days=window_days, year=year, limit=limit, varied=varied)

    def selection(db, owner, mode, today, person_id=None, person_ids=(), match="any",
                  window_days=3, year=None, limit=DEFAULT_LIMIT, edits=None, suggestion_rows=None, varied=True):
        top = ceiling(today)
        extra = {}
        if mode in ("person_years", "family"):
            wanted = [person_id] if mode == "person_years" and person_id is not None else person_ids if mode == "family" else []
            wanted = list(dict.fromkeys(wanted))
            if not wanted:
                raise HTTPException(422, "Choose a person." if mode == "person_years" else "Choose at least one person.")
            people = [named_person(db, owner, wanted_id) for wanted_id in wanted]
            names = [person["name"] for person in people]
            everyone = mode == "family" and match == "all" and len(people) > 1
            found = (suggestion_rows if suggestion_rows is not None else
                     candidates(db, owner, FLOOR, top, wanted, everyone))
            buckets = regroup(found, 4, str)
            group_by = "year"
            if mode == "person_years":
                title = f"{names[0]} through the years"
                note = f"Photos of {names[0]}, shared between the years they appear in and spread evenly through each year."
            else:
                joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
                title = f"{joined} together" if everyone else joined
                note = (f"Photos with all of {joined} in them, " if everyone else f"Photos with any of {joined} in them, ") \
                    + "shared between years and spread evenly through each." \
                    + ("" if everyone or len(people) == 1 else " Photos showing more of them are chosen first.")
        elif mode == "on_this_day":
            buckets, group_by = {}, "year"
            this_year = date(today.year, 1, 1)  # A window crossing New Year must not reach into this year.
            for past in anniversary_years([item["year"] for item in years_with_photos(db, owner, today)], today, window_days):
                around = anniversary(today, past)
                start, end = around - timedelta(days=window_days), min(around + timedelta(days=window_days + 1), this_year)
                found = candidates(db, owner, start.isoformat(), end.isoformat())
                if found:
                    ago = today.year - past
                    buckets[str(past)] = (f"{past} · {plural(ago, 'year')} ago", {"years_ago": ago}, found)
            title = f"On this day: {month_name[today.month]} {today.day}"
            note = ("Photos taken on this date in earlier years" if not window_days else
                    f"Photos taken within {plural(window_days, 'day')} of this date in earlier years") \
                + ", shared between years. This year is not included."
            extra = {"date": today.isoformat(), "window_days": window_days}
        else:
            chosen = year if year is not None else recap_year(years_with_photos(db, owner, today), today)
            # Capped at the end of the viewer's year: later dates are clock errors, as in every mode.
            found = candidates(db, owner, f"{chosen:04d}-01-01", min(f"{chosen + 1:04d}-01-01", top)) if chosen is not None else []
            buckets, group_by = regroup(found, 7, month_label), "month"
            title = f"{chosen} in review" if chosen is not None else "Year in review"
            note = "Photos from " + (str(chosen) if chosen is not None else "one year") \
                + ", shared between its months and spread evenly through each."
            extra = {"year": chosen}
        groups, matches, shown = curate(db, owner, buckets, limit, edits, varied)
        return {"mode": mode, "title": title, "note": note + f" Up to {limit} photos, oldest first.", "group_by": group_by,
                "groups": groups, "total_matches": matches, "shown": shown, "limit": limit, "truncated": shown < matches, **extra}

    @app.get(base)
    def memories(db: DB, owner: Owner, inputs: Annotated[dict, Depends(memory_inputs)]):
        return selection(db, owner, **inputs)

    @app.post(base + "/replace")
    def replace(db: DB, owner: Owner, edits: MemoryEdits, inputs: Annotated[dict, Depends(memory_inputs)]):
        """Read-only selection: exclusions apply to this request, never to library records."""
        return selection(db, owner, **inputs, edits=edits)

    @app.get(base + "/suggestions")
    def suggestions(db: DB, owner: Owner, on_date: str | None = Query(None, alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$")):
        with db:
            db.execute("BEGIN")
            return suggestion_sections(db, owner, local_date(on_date))

    def suggestion_sections(db, owner, today):
        people = [dict(row) for row in db.execute(
            "SELECT pe.id,pe.name,count(DISTINCT p.id) AS photo_count FROM people pe "
            "JOIN v_photo_person pp ON pp.person_id=pe.id JOIN photos p ON p.id=pp.photo_id "
            "WHERE pe.owner_id=? AND pe.hidden=0 AND trim(coalesce(pe.name,''))<>'' AND " + READY +
            " GROUP BY pe.id ORDER BY photo_count DESC,pe.id LIMIT 3", (owner, owner, FLOOR, ceiling(today)))]
        years = years_with_photos(db, owner, today)
        past_years = [item for item in years if item["year"] < today.year]
        families = [[person["id"] for person in people[:2]]]
        if len(people) == 3:
            families += [[people[0]["id"], people[2]["id"]], [people[1]["id"], people[2]["id"]]]
        presets = {
            "person_years": [({"person_id": person["id"]}, None) for person in people],
            "on_this_day": [({"window_days": days}, title) for days, title in
                            [(0, "This exact day"), (3, "Around this day"), (7, "This week over the years")]],
            "year_recap": [({"year": item["year"]}, None) for item in (past_years or years)[:3]],
            "family": [({"person_ids": ids, "match": "any"}, None) for ids in families if len(ids) >= 2],
        }
        bits = {person["id"]: 1 << index for index, person in enumerate(people)}
        memberships = suggestion_memberships(db, owner, ceiling(today), bits)
        sections = []
        for mode, choices in presets.items():
            cards = []
            for params, title in choices:
                rows = None
                if mode in ("person_years", "family"):
                    ids = [params["person_id"]] if mode == "person_years" else params["person_ids"]
                    mask = sum(bits[pid] for pid in ids)
                    rows = ((pid, stamp, (members & mask).bit_count(), phash)
                            for pid, stamp, members, phash in memberships if members & mask)
                memory = selection(db, owner, mode, today, suggestion_rows=rows, **params)
                if memory["shown"]:
                    cards.append({"title": title or memory["title"], "params": {"mode": mode, **params},
                                  "total_matches": memory["total_matches"],
                                  "previews": spread([photo for group in memory["groups"] for photo in group["items"]], 4)})
            sections.append({"mode": mode, "cards": cards})
        return {"sections": sections}
