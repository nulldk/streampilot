"""Pure watch-activity logic: Stremio state decoding, sessions and statistics."""

import base64
import re
import time
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

# None means the machine's local time zone. Tests replace it with a fixed zone.
TIMEZONE: tzinfo | None = None
WATCH_TYPES = {"movie", "series", "anime"}
SERIES_TYPES = {"series", "anime"}
FINISHED = 0.9
ENGAGED = 0.5
IN_PROGRESS_MAX = 0.95
BINGE_GAP_MS = 90 * 60_000
DEFAULT_MINUTES = {"movie": 100.0, "series": 45.0, "anime": 24.0}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
GENRES = {
    "Action": "Action",
    "Action & Adventure": "Action & Adventure",
    "Adventure": "Adventure",
    "Animation": "Animation",
    "Biography": "Biography",
    "Comedy": "Comedy",
    "Crime": "Crime",
    "Documentary": "Documentary",
    "Drama": "Drama",
    "Family": "Family",
    "Fantasy": "Fantasy",
    "Game-Show": "Game Show",
    "History": "History",
    "Horror": "Horror",
    "Kids": "Kids",
    "Music": "Music",
    "Musical": "Musical",
    "Mystery": "Mystery",
    "News": "News",
    "Reality": "Reality",
    "Reality-TV": "Reality",
    "Romance": "Romance",
    "Sci-Fi": "Science Fiction",
    "Sci-Fi & Fantasy": "Science Fiction & Fantasy",
    "Science Fiction": "Science Fiction",
    "Short": "Short",
    "Sport": "Sport",
    "Talk-Show": "Talk Show",
    "Thriller": "Thriller",
    "War": "War",
    "War & Politics": "War & Politics",
    "Western": "Western",
}
ISO_FRACTION = re.compile(r"(\.\d{1,6})\d*")


def zone() -> tzinfo:
    return TIMEZONE or datetime.now().astimezone().tzinfo or UTC


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_ts(value: Any) -> int | None:
    """Milliseconds since the epoch from numbers (s or ms) or ISO strings."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        number = float(value)
        if number <= 0:
            return None
        return int(number if number > 1e11 else number * 1000)
    if not isinstance(value, str):
        return None
    text = ISO_FRACTION.sub(r"\1", value.strip()).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.year < 1971:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone())
    return int(parsed.timestamp() * 1000)


def iso(ts: int | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts / 1000, zone()).isoformat(timespec="minutes")


def stremio_time(ts: int) -> str:
    return datetime.fromtimestamp(ts / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{ts % 1000:03d}Z"
    )


def local(ts: int) -> datetime:
    return datetime.fromtimestamp(ts / 1000, zone())


def day_of(ts: int) -> str:
    return local(ts).date().isoformat()


EPISODE_SUFFIX = re.compile(
    r"\s*(?:[-–|:]\s*)?(?:T\d+\s*:\s*E\d+|S\d+\s*E\d+|\d+x\d+)\b.*$", re.IGNORECASE
)


def clean_title(title: str | None) -> str | None:
    """Series name without an episode or release suffix (Homeland - T7:E7 → Homeland)."""
    if not title:
        return title
    cleaned = EPISODE_SUFFIX.sub("", title).strip(" -–|:")
    return cleaned or title


def genre_name(name: str) -> str:
    return GENRES.get(name, name)


# Stremio --------------------------------------------------------------------


def sorted_videos(videos: Iterable[dict]) -> list[dict]:
    """Episode order used by Stremio for the watched bitfield."""
    rows = [video for video in videos if isinstance(video, dict) and video.get("id")]
    return sorted(
        rows,
        key=lambda video: (
            int(video.get("season") or 0),
            int(video.get("episode") or video.get("number") or 0),
            str(video.get("released") or ""),
        ),
    )


def decode_bitfield(serialized: str | None, video_ids: list[str]) -> set[str] | None:
    """Watched video ids, or None when the field is empty or does not match the episode list."""
    if not serialized or not video_ids:
        return None
    try:
        anchor, length, payload = serialized.rsplit(":", 2)
        anchor_length = int(length)
        raw = zlib.decompress(base64.b64decode(payload))
    except (ValueError, zlib.error):
        return None
    if anchor not in video_ids:
        return None
    offset = anchor_length - 1 - video_ids.index(anchor)
    watched = set()
    for bit in range(len(raw) * 8):
        if raw[bit >> 3] & (1 << (bit & 7)):
            index = bit - offset
            if 0 <= index < len(video_ids):
                watched.add(video_ids[index])
    return watched


def encode_bitfield(watched: set[str], video_ids: list[str]) -> str:
    """Stremio's serialization: last watched video, its 1-based position, zlib + base64 bits."""
    buffer = bytearray(max(1, (len(video_ids) + 7) // 8))
    last = 0
    for index, video in enumerate(video_ids):
        if video in watched:
            buffer[index >> 3] |= 1 << (index & 7)
            last = index
    anchor = video_ids[last] if video_ids else "undefined"
    return f"{anchor}:{last + 1}:{base64.b64encode(zlib.compress(bytes(buffer))).decode()}"


def split_video(video_id: str | None, content: str) -> tuple[int | None, int | None]:
    """Season and episode encoded after the series id, as in tt123:2:5 or tmdb:9:2:5."""
    if not video_id:
        return None, None
    if video_id.startswith(content + ":"):
        parts = video_id[len(content) + 1 :].split(":")
        try:
            if len(parts) == 1:
                return 1, int(parts[0])
            if len(parts) == 2:
                return int(parts[0]), int(parts[1])
        except ValueError:
            pass
        return None, None
    series = video_series(video_id)
    if series and series != video_id:
        return split_video(video_id, series)
    return None, None


def video_series(video_id: str | None) -> str | None:
    """Series id of an episode id. Only unambiguous forms: tt123:S:E and prefix:123:S:E."""
    if not video_id:
        return None
    parts = video_id.split(":")
    if video_id.startswith("tt"):
        return parts[0]
    if len(parts) == 4 and parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit():
        return ":".join(parts[:2])
    return None


def bitfield_series(serialized: str | None) -> str | None:
    """Series id used by the episode ids of a watched bitfield."""
    if not serialized or serialized.count(":") < 2:
        return None
    return video_series(serialized.rsplit(":", 2)[0])


def canonical_id(row: dict) -> str:
    """IMDb id of a library row when its own id comes from another catalog."""
    content = row["_id"]
    if content.startswith("tt"):
        return content
    state = row.get("state") or {}
    for candidate in (video_series(state.get("video_id")), bitfield_series(state.get("watched"))):
        if candidate and candidate.startswith("tt"):
            return candidate
    return content


def identity(content: str, season: int | None = None, episode: int | None = None) -> str:
    if season is None or episode is None:
        return content
    return f"{content}:{season}:{episode}"


def has_activity(state: dict) -> bool:
    """AIOManager's rule for library rows that represent real viewing."""
    return bool(
        (state.get("timesWatched") or 0) > 0
        or state.get("video_id")
        or (state.get("timeOffset") or 0) > 0
        or (state.get("timeWatched") or 0) > 0
        or (state.get("overallTimeWatched") or 0) > 0
    )


def stremio_snapshot(row: dict) -> dict:
    state = row.get("state") or {}
    return {
        "mtime": row.get("_mtime"),
        "last": parse_ts(state.get("lastWatched")),
        "video": state.get("video_id") or None,
        "overall": int(state.get("overallTimeWatched") or 0),
        "watched_time": int(state.get("timeWatched") or 0),
        "offset": int(state.get("timeOffset") or 0),
        "duration": int(state.get("duration") or 0),
        "times": int(state.get("timesWatched") or 0),
        "flagged": int(state.get("flaggedWatched") or 0),
        "bits": state.get("watched") or "",
    }


def progress_of(offset: float | None, duration: float | None) -> float | None:
    if not offset or not duration or duration <= 0 or duration > 86_400_000:
        return None
    return max(0.0, min(1.0, offset / duration))


def in_progress(offset: float | None, duration: float | None) -> bool:
    progress = progress_of(offset, duration)
    if progress is None:
        return bool(offset and offset > 3000)
    return (offset > 3000 or progress > 0.005) and progress < IN_PROGRESS_MAX


def stremio_cleared(row: dict | None) -> dict:
    """Comparable view of the watch-related part of a library row."""
    if row is None:
        return {"removed": True, "bits": "", "times": 0, "flagged": 0, "offset": 0}
    state = row.get("state") or {}
    return {
        "removed": bool(row.get("removed")),
        "bits": state.get("watched") or "",
        "times": int(state.get("timesWatched") or 0),
        "flagged": int(state.get("flaggedWatched") or 0),
        "offset": int(state.get("timeOffset") or 0),
    }


BULK_WINDOW_MS = 2 * 60_000


def bulk_stamps(
    stamps: Iterable[int | None], minimum: int = 3, window: int = BULK_WINDOW_MS
) -> set[int]:
    """Completions chained less than two minutes apart: batch marks, not viewings."""
    ordered = sorted(stamp for stamp in stamps if stamp)
    found: set[int] = set()
    cluster: list[int] = []
    for stamp in ordered + [None]:
        if stamp is not None and cluster and stamp - cluster[-1] <= window:
            cluster.append(stamp)
            continue
        if len(cluster) >= minimum:
            found.update(cluster)
        cluster = [stamp] if stamp is not None else []
    return found


# Sessions -------------------------------------------------------------------


def sessions(events: Iterable[dict], person_of: Callable[[str], str | None]) -> list[dict]:
    """One row per person, episode and local day, combining every source without double counting."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for event in events:
        person = person_of(event["target"])
        if person is None:
            continue
        key = identity(event["content"], event.get("season"), event.get("episode"))
        if event["kind"] == "backfill" or event.get("ts") is None:
            groups[(person, key, None)].append(event)
        else:
            groups[(person, key, day_of(event["ts"]))].append(event)
    rows = []
    for (person, key, day), items in groups.items():
        by_source: dict[str, dict] = defaultdict(lambda: {"play": 0.0, "done": 0.0})
        for item in items:
            bucket = by_source[item["source"]]
            minutes = float(item.get("minutes") or 0)
            if item["kind"] == "play":
                bucket["play"] += minutes
            else:
                bucket["done"] = max(bucket["done"], minutes)
        minutes = max(max(bucket["play"], bucket["done"]) for bucket in by_source.values())
        progress_values = [item["progress"] for item in items if item.get("progress") is not None]
        completed = any(item["kind"] in {"watched", "backfill"} for item in items) or any(
            value >= FINISHED for value in progress_values
        )
        first = max(items, key=lambda item: (bool(item.get("title")), item.get("ts") or 0))
        rows.append(
            {
                "person": person,
                "identity": key,
                "content": first["content"],
                "type": first.get("type") or "movie",
                "title": clean_title(first.get("title")) or first["content"],
                "season": first.get("season"),
                "episode": first.get("episode"),
                "day": day,
                "ts": max((item.get("ts") or 0) for item in items) or None,
                "minutes": round(minutes, 1),
                "progress": 1.0 if completed else max(progress_values, default=None),
                "completed": completed,
                "backfill": day is None,
                "estimated": all(item.get("estimated") for item in items),
                "sources": sorted({item["source"] for item in items}),
            }
        )
    rows.sort(key=lambda row: row["ts"] or 0, reverse=True)
    return rows


# Periods --------------------------------------------------------------------


def _start_of_day(value: date) -> int:
    return int(datetime(value.year, value.month, value.day, tzinfo=zone()).timestamp() * 1000)


def period_range(
    period: str | None = None, since: str | None = None, until: str | None = None
) -> dict:
    """Bounds in ms (end exclusive) with the equally long previous period."""
    today = local(now_ms()).date()
    end = _start_of_day(today + timedelta(days=1))
    label = period or "30d"
    if since or until:
        start_date = date.fromisoformat(since) if since else date(1970, 1, 2)
        end_date = date.fromisoformat(until) if until else today
        start, end = _start_of_day(start_date), _start_of_day(end_date + timedelta(days=1))
        label = f"{start_date.isoformat()} → {end_date.isoformat()}"
    elif label == "all":
        start = 0
    elif re.fullmatch(r"\d+d", label):
        start = _start_of_day(today - timedelta(days=int(label[:-1]) - 1))
    elif label == "week":
        start = _start_of_day(today - timedelta(days=today.weekday()))
    elif label == "month":
        start = _start_of_day(today.replace(day=1))
    elif label == "year":
        start = _start_of_day(today.replace(month=1, day=1))
    elif re.fullmatch(r"\d{4}", label):
        year = int(label)
        start, end = _start_of_day(date(year, 1, 1)), _start_of_day(date(year + 1, 1, 1))
    elif re.fullmatch(r"\d{4}-\d{2}", label):
        year, month = map(int, label.split("-"))
        first = date(year, month, 1)
        following = date(year + month // 12, month % 12 + 1, 1)
        start, end = _start_of_day(first), _start_of_day(following)
    else:
        raise ValueError(label)
    if start >= end:
        raise ValueError(label)
    length = end - start
    return {
        "from": start,
        "to": end,
        "label": label,
        "previous": None if start == 0 else {"from": max(0, start - length), "to": start},
    }


def within(rows: list[dict], start: int, end: int) -> list[dict]:
    return [row for row in rows if not row["backfill"] and row["ts"] and start <= row["ts"] < end]


# Statistics -----------------------------------------------------------------


def _pct(current: float, previous: float) -> float | None:
    if not previous:
        return None
    return round((current - previous) / previous * 100, 1)


def totals(rows: list[dict]) -> dict:
    minutes = sum(row["minutes"] for row in rows)
    days = {row["day"] for row in rows}
    return {
        "hours": round(minutes / 60, 1),
        "sessions": len(rows),
        "titles": len({row["content"] for row in rows}),
        "movies": len({row["content"] for row in rows if row["type"] == "movie"}),
        "series": len({row["content"] for row in rows if row["type"] in SERIES_TYPES}),
        "episodes": len(
            {row["identity"] for row in rows if row["type"] in SERIES_TYPES and row["episode"]}
        ),
        "completed": sum(1 for row in rows if row["completed"]),
        "active_days": len(days),
        "minutes_per_active_day": round(minutes / len(days), 1) if days else 0,
    }


def streaks(days: Iterable[str]) -> dict:
    ordered = sorted({date.fromisoformat(day) for day in days if day})
    if not ordered:
        return {"current": 0, "best": 0}
    best, run, best_end = 1, 1, ordered[0]
    for previous, current in zip(ordered, ordered[1:]):
        run = run + 1 if (current - previous).days == 1 else 1
        if run > best:
            best, best_end = run, current
    today = local(now_ms()).date()
    current_run = 0
    if (today - ordered[-1]).days <= 1:
        current_run = 1
        for previous, current in zip(reversed(ordered[:-1]), reversed(ordered)):
            if (current - previous).days != 1:
                break
            current_run += 1
    return {
        "current": current_run,
        "best": best,
        "best_from": (best_end - timedelta(days=best - 1)).isoformat(),
        "best_to": best_end.isoformat(),
    }


def binges(rows: list[dict]) -> dict:
    """Viewing chains with less than 90 minutes between plays."""
    ordered = sorted((row for row in rows if row["ts"]), key=lambda row: row["ts"])
    chains: list[list[dict]] = []
    for row in ordered:
        if chains:
            previous = chains[-1][-1]
            gap = row["ts"] - previous["ts"] - row["minutes"] * 60_000
            if gap <= BINGE_GAP_MS:
                chains[-1].append(row)
                continue
        chains.append([row])
    depth = Counter()
    for chain in chains:
        size = len(chain)
        depth["1" if size == 1 else "2-3" if size <= 3 else "4-6" if size <= 6 else "7+"] += 1
    longest = None
    for chain in chains:
        series = Counter(row["title"] for row in chain if row["type"] in SERIES_TYPES)
        if not series:
            continue
        title, episodes = series.most_common(1)[0]
        if episodes >= 3 and (longest is None or episodes > longest["episodes"]):
            longest = {"title": title, "episodes": episodes, "day": chain[0]["day"]}
    return {
        "chains": len(chains),
        "binges": sum(
            1
            for chain in chains
            if Counter(row["content"] for row in chain if row["type"] in SERIES_TYPES)
            and max(
                Counter(row["content"] for row in chain if row["type"] in SERIES_TYPES).values()
            )
            >= 3
        ),
        "depth": dict(depth),
        "longest": longest,
    }


def funnel(rows: list[dict]) -> dict:
    best: dict[str, float] = {}
    for row in rows:
        value = row["progress"]
        if value is None:
            value = 1.0 if row["completed"] else 0.01 if row["minutes"] else 0.0
        best[row["identity"]] = max(best.get(row["identity"], 0.0), value)
    started = sum(1 for value in best.values() if value > 0)
    finished = sum(1 for value in best.values() if value >= FINISHED)
    return {
        "started": started,
        "engaged": sum(1 for value in best.values() if value >= ENGAGED),
        "finished": finished,
        "completion_rate": round(finished / started * 100, 1) if started else None,
    }


def rank(rows: list[dict], kinds: set[str], limit: int = 10) -> list[dict]:
    grouped: dict[str, dict] = {}
    for row in rows:
        if row["type"] not in kinds:
            continue
        entry = grouped.setdefault(
            row["content"],
            {
                "content": row["content"],
                "title": row["title"],
                "minutes": 0.0,
                "sessions": 0,
                "episodes": set(),
                "last": 0,
            },
        )
        entry["minutes"] += row["minutes"]
        entry["sessions"] += 1
        entry["last"] = max(entry["last"], row["ts"] or 0)
        if row["episode"]:
            entry["episodes"].add(row["identity"])
    ordered = sorted(grouped.values(), key=lambda item: (item["minutes"], item["sessions"]))
    return [
        {
            "content": item["content"],
            "title": item["title"],
            "hours": round(item["minutes"] / 60, 1),
            "sessions": item["sessions"],
            **({"episodes": len(item["episodes"])} if item["episodes"] else {}),
            "last": iso(item["last"]),
        }
        for item in reversed(ordered[-limit:])
    ]


def genres(rows: list[dict], meta: Callable[[str], dict | None], limit: int = 10) -> list[dict]:
    counts: Counter = Counter()
    minutes: Counter = Counter()
    titles = {}
    for row in rows:
        titles.setdefault(row["content"], 0.0)
        titles[row["content"]] += row["minutes"]
    known = 0
    for content, spent in titles.items():
        names = (meta(content) or {}).get("genres") or []
        if names:
            known += 1
        for name in dict.fromkeys(genre_name(name) for name in names):
            counts[name] += 1
            minutes[name] += spent
    return [
        {
            "genre": name,
            "titles": count,
            "share": round(count / known * 100, 1) if known else None,
            "hours": round(minutes[name] / 60, 1),
        }
        for name, count in counts.most_common(limit)
    ]


def distribution(rows: list[dict]) -> dict:
    hours = [0] * 24
    weekdays = [0] * 7
    months: Counter = Counter()
    for row in rows:
        moment = local(row["ts"])
        hours[moment.hour] += 1
        weekdays[moment.weekday()] += 1
        months[moment.strftime("%Y-%m")] += row["minutes"]
    return {
        "by_hour": hours,
        "by_weekday": dict(zip(WEEKDAYS, weekdays)),
        "hours_by_month": {month: round(value / 60, 1) for month, value in sorted(months.items())},
        "peak_hour": max(range(24), key=lambda hour: hours[hour]) if rows else None,
        "peak_weekday": WEEKDAYS[max(range(7), key=lambda day: weekdays[day])] if rows else None,
        "night_share": round(sum(hours[0:6]) / len(rows) * 100, 1) if rows else 0,
        "weekend_share": round((weekdays[5] + weekdays[6]) / len(rows) * 100, 1) if rows else 0,
    }


def comebacks(rows: list[dict], days: int = 14) -> list[dict]:
    """Titles resumed after a pause of at least two weeks."""
    by_title: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if row["ts"]:
            by_title[row["content"]].append(row)
    result = []
    for items in by_title.values():
        items.sort(key=lambda row: row["ts"])
        for previous, current in zip(items, items[1:]):
            gap = (current["ts"] - previous["ts"]) / 86_400_000
            if gap >= days:
                result.append(
                    {"title": current["title"], "gap_days": int(gap), "resumed": current["day"]}
                )
    return sorted(result, key=lambda row: row["resumed"], reverse=True)[:10]


def stats(
    rows: list[dict], previous: list[dict] | None, meta: Callable[[str], dict | None]
) -> dict:
    current = totals(rows)
    result = {
        "totals": current,
        "top_series": rank(rows, SERIES_TYPES),
        "top_movies": rank(rows, {"movie"}),
        "genres": genres(rows, meta),
        **distribution(rows),
        "streaks": streaks(row["day"] for row in rows),
        "binges": binges(rows),
        "funnel": funnel(rows),
        "comebacks": comebacks(rows),
        "sources": dict(Counter(source for row in rows for source in row["sources"])),
        "estimated_share": round(
            sum(row["minutes"] for row in rows if row["estimated"])
            / max(1.0, sum(row["minutes"] for row in rows))
            * 100,
            1,
        ),
    }
    if previous is not None:
        before = totals(previous)
        result["comparison"] = {
            "previous": {key: before[key] for key in ("hours", "sessions", "titles", "episodes")},
            "change_pct": {
                key: _pct(current[key], before[key])
                for key in ("hours", "sessions", "titles", "episodes")
            },
        }
    return result


def persona(rows: list[dict], best_streak: int, discoveries: int, hours: float) -> dict:
    layout = distribution(rows)
    if rows and layout["night_share"] > 30:
        return {"persona": "Night Owl", "reason": f"{layout['night_share']}% late-night"}
    if best_streak > 20:
        return {"persona": "Marathoner", "reason": f"{best_streak}-day streak"}
    if discoveries > 50:
        return {"persona": "Explorer", "reason": f"{discoveries} new titles"}
    if rows and layout["weekend_share"] > 40:
        return {
            "persona": "Weekend Warrior",
            "reason": f"{layout['weekend_share']}% on weekends",
        }
    if hours > 500:
        return {"persona": "Cinephile", "reason": f"{hours} hours"}
    return {"persona": "Casual Viewer", "reason": "no dominant pattern"}


def milestones(titles: int, hours: float, best_streak: int, genre_count: int, discoveries: int):
    reached = []
    for limit in (50, 100, 250, 500):
        if titles >= limit:
            reached.append(f"{limit} titles")
    for limit in (100, 500, 1000):
        if hours >= limit:
            reached.append(f"{limit} hours")
    for limit in (7, 14, 30):
        if best_streak >= limit:
            reached.append(f"{limit}-day streak")
    if genre_count >= 5:
        reached.append("5 genres")
    if discoveries >= 25:
        reached.append("25 discoveries")
    return reached


def replay(
    rows: list[dict],
    earlier: list[dict],
    previous: list[dict],
    meta: Callable[[str], dict | None],
) -> dict:
    """Yearly summary in the spirit of AIOManager's Replay."""
    summary = totals(rows)
    seen_before = {row["content"] for row in earlier}
    discoveries = sorted(
        {row["content"]: row["title"] for row in rows if row["content"] not in seen_before}.items()
    )
    months = distribution(rows)["hours_by_month"]
    peak = max(months.values(), default=0)
    best = streaks(row["day"] for row in rows)
    genre_rows = genres(rows, meta, limit=5)
    ordered = sorted(rows, key=lambda row: row["ts"])
    previous_totals = totals(previous)
    return {
        "totals": summary,
        "top_titles": rank(rows, WATCH_TYPES, limit=5),
        "top_series": rank(rows, SERIES_TYPES, limit=5),
        "top_movies": rank(rows, {"movie"}, limit=5),
        "top_genres": genre_rows,
        "months": [
            {"month": month, "hours": hours, "high_activity": peak > 0 and hours >= 0.8 * peak}
            for month, hours in months.items()
        ],
        "discoveries": len(discoveries),
        "discovery_examples": [title for _, title in discoveries[:10]],
        "longest_streak": best,
        "first": {"title": ordered[0]["title"], "day": ordered[0]["day"]} if ordered else None,
        "last": {"title": ordered[-1]["title"], "day": ordered[-1]["day"]} if ordered else None,
        "loyalty_pct": round(summary["series"] / summary["titles"] * 100, 1)
        if summary["titles"]
        else None,
        **{
            key: value
            for key, value in distribution(rows).items()
            if key in {"peak_hour", "peak_weekday", "night_share", "weekend_share"}
        },
        "persona": persona(rows, best["best"], len(discoveries), summary["hours"]),
        "milestones": milestones(
            summary["titles"], summary["hours"], best["best"], len(genre_rows), len(discoveries)
        ),
        "vs_previous_year": {
            key: _pct(summary[key], previous_totals[key])
            for key in ("hours", "titles", "episodes", "sessions")
        },
    }
