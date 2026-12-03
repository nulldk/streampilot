"""Watch history, statistics and reviewable watched-state changes for Stremio, Nuvio and Trakt."""

import copy
import hashlib
import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from . import watch as w
from .discovery import Discovery
from .providers import RemoteError, Target, as_rows
from .state import State, UserError
from .watchlog import WatchLog

if TYPE_CHECKING:
    from .manager import Manager

STALE_AFTER = 15 * 60
META_TTL = {"series": 3 * 86400, "anime": 3 * 86400, "movie": 30 * 86400, "missing": 86400}
META_FETCH_LIMIT = 400
CONTENT_ID = re.compile(
    r"^(tt\d+|tmdb:(?:(?:movie|tv):)?\d+|kitsu:\d+|trakt:\d+|mal:\d+|anilist:\d+)$"
)
EPISODE = re.compile(r"^s?(\d+)(?:[:x]|e)(\d+)(?:-(\d+))?$", re.IGNORECASE)
SOURCES = ("stremio", "nuvio", "trakt")
NEXT_UP_DAYS = 60


def uid(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:24]


def runtime_minutes(value: Any) -> float | None:
    if isinstance(value, int | float):
        return float(value) if value > 0 else None
    if not isinstance(value, str):
        return None
    hours = re.search(r"(\d+)\s*h", value)
    minutes = re.search(r"(\d+)\s*m", value)
    total = (int(hours[1]) * 60 if hours else 0) + (int(minutes[1]) if minutes else 0)
    if not total and value.strip().isdigit():
        total = int(value.strip())
    return float(total) if total else None


def kind_of(value: Any, season: Any = None) -> str:
    if value in w.WATCH_TYPES:
        return value
    if value in {"show", "episode", "tv"} or season is not None:
        return "series"
    return "movie"


def trakt_genre(slug: str) -> str:
    return {"science-fiction": "Science Fiction"}.get(slug, slug.replace("-", " ").title())


class Activity(Discovery):
    def __init__(self, manager: "Manager"):
        self.m = manager
        self._addon_cache: dict[str, list] = {}

    @property
    def log(self) -> WatchLog:
        return WatchLog(self.m.store.path)

    @property
    def api(self):
        return self.m.api

    # People -----------------------------------------------------------------

    def _people(self, state: State, cache: dict) -> list[dict]:
        """Linked Stremio accounts and Nuvio profiles grouped as one person each."""
        members: list[Target] = []
        unreachable = []
        for ref, account in sorted(state.data["accounts"].items()):
            try:
                targets = self.m._profiles(state, ref, cache)
            except UserError:
                unreachable.append(ref)
                continue
            members.extend(targets[:1] if account["provider"] == "stremio" else targets)
        parent = {target.ref: target.ref for target in members}

        def root(ref: str) -> str:
            while parent[ref] != ref:
                parent[ref] = parent[parent[ref]]
                ref = parent[ref]
            return ref

        for left, right in state.data["links"].values():
            if left in parent and right in parent:
                parent[root(left)] = root(right)
        clusters: dict[str, list[Target]] = defaultdict(list)
        for target in members:
            clusters[root(target.ref)].append(target)
        people = []
        for targets in clusters.values():
            targets.sort(key=lambda target: (target.provider != "stremio", target.ref))
            bindings = state.data["bindings"]
            trakt = {}
            for target in targets:
                alias = bindings.get(target.ref, {}).get("trakt")
                if alias and alias in state.data["secrets"]:
                    trakt.setdefault(alias, target.ref)
            people.append(
                {"name": self._person_name(state, targets), "targets": targets, "trakt": trakt}
            )
        seen: Counter = Counter()
        for person in sorted(people, key=lambda item: item["targets"][0].ref):
            seen[person["name"]] += 1
            if seen[person["name"]] > 1:
                person["name"] = f"{person['name']} {seen[person['name']]}"
        people.sort(key=lambda item: item["name"].casefold())
        if unreachable:
            people.append({"name": None, "unreachable": unreachable, "targets": [], "trakt": {}})
        return people

    @staticmethod
    def _person_name(state: State, targets: list[Target]) -> str:
        labels = state.data["labels"]
        for target in targets:
            label = labels.get(target.ref) or labels.get(target.account)
            if label:
                return re.sub(r"\s*\([^)]*\)\s*$", "", label).strip() or label
        target = targets[0]
        if target.provider == "nuvio" and target.name:
            return target.name
        return target.account.split("/", 1)[1]

    def _select(self, people: list[dict], person: str | None) -> list[dict]:
        known = [item for item in people if item["name"]]
        if person is None or person.casefold() in {"all", "todos", "todas", "*"}:
            return known
        wanted = person.casefold().strip()
        for item in known:
            refs = {target.ref for target in item["targets"]} | {
                target.account for target in item["targets"]
            }
            if wanted == item["name"].casefold() or person in refs:
                return [item]
        names = ", ".join(item["name"] for item in known)
        raise UserError(f"Unknown person. Use one of: {names}.")

    def people(self) -> dict:
        with self.m.store.open() as state:
            people = self._people(state, {})
            syncs = self.log.syncs()
        rows = []
        for person in people:
            if not person["name"]:
                rows.append({"unreachable": person["unreachable"]})
                continue
            rows.append(
                {
                    "person": person["name"],
                    "targets": [
                        {
                            "target": target.ref,
                            "provider": target.provider,
                            "profile": target.name,
                            "label": state.data["labels"].get(target.ref),
                            "last_sync": w.iso(
                                syncs.get((target.ref, target.provider), {}).get("synced", 0) * 1000
                                or None
                            ),
                        }
                        for target in person["targets"]
                    ],
                    "trakt": sorted(person["trakt"]),
                }
            )
        return {
            "people": rows,
            "note": "A person groups targets linked with link_targets; "
            "the name comes from set_label.",
        }

    # Sync -------------------------------------------------------------------

    def sync(self, person: str | None = None, stale_after: float | None = None) -> dict:
        """Read every source of the selected people into the local log."""
        self._addon_cache.clear()
        with self.m.store.open() as state:
            people = self._select(self._people(state, {}), person)
            syncs = self.log.syncs()
            now = time.time()
            report = []

            def due(ref: str, source: str) -> bool:
                last = syncs.get((ref, source))
                return stale_after is None or last is None or now - last["synced"] > stale_after

            for item in people:
                jobs: list[tuple[str, str, Callable[[], dict]]] = []
                for target in item["targets"]:
                    if due(target.ref, target.provider):
                        reader = (
                            self._sync_stremio if target.provider == "stremio" else self._sync_nuvio
                        )
                        jobs.append(
                            (
                                target.ref,
                                target.provider,
                                lambda reader=reader, target=target: reader(state, target),
                            )
                        )
                for alias, ref in item["trakt"].items():
                    if due(ref, "trakt"):
                        jobs.append(
                            (
                                ref,
                                "trakt",
                                lambda alias=alias, ref=ref: self._sync_trakt(state, alias, ref),
                            )
                        )
                for ref, source, job in jobs:
                    try:
                        detail = job()
                    except UserError as error:
                        report.append(
                            {"person": item["name"], "target": ref, "source": source}
                            | {"error": str(error)}
                        )
                        continue
                    self.log.mark_sync(ref, source, detail)
                    report.append(
                        {"person": item["name"], "target": ref, "source": source} | detail
                    )
            refs = [target.ref for item in people for target in item["targets"]]
        fetched = self._prefetch_meta(refs) if report else 0
        return {
            "synced": report,
            "metadata_fetched": fetched,
            "people": [p["name"] for p in people],
        }

    def _refresh(self, person: str | None, refresh: bool | None) -> tuple[list[dict], dict, list]:
        """People, a target→person map and sync errors, syncing first when the log is stale."""
        errors = []
        if refresh is not False:
            result = self.sync(person, None if refresh else STALE_AFTER)
            errors = [row for row in result["synced"] if "error" in row]
        with self.m.store.open() as state:
            people = self._select(self._people(state, {}), person)
        mapping = {target.ref: item["name"] for item in people for target in item["targets"]}
        return people, mapping, errors

    def _sync_stremio(self, state: State, target: Target) -> dict:
        rows = self.api.stremio_library(state, target)
        log = self.log
        previous = log.snapshots(target.ref)
        snapshots: dict[str, dict] = {}
        plays, events = [], []
        aliases: dict[str, str] = {}
        bitfields: list[tuple[dict, dict | None, dict, int | None]] = []
        for row in rows:
            kind = row.get("type")
            if kind not in w.WATCH_TYPES:
                continue
            raw = row["_id"]
            content = w.canonical_id(row)
            if content != raw:
                aliases[f"alias:{raw}"] = content
            current = w.stremio_snapshot(row)
            snapshots[raw] = current
            old = previous.get(raw)
            if old == current or (old is None and not w.has_activity(row.get("state") or {})):
                continue
            ts = current["last"] or w.parse_ts(row.get("_mtime"))
            base = {
                "target": target.ref,
                "source": "stremio",
                "content": content,
                "raw": raw,
                "type": kind,
                "title": row.get("name") or content,
            }
            season, episode = (
                w.split_video(current["video"], raw) if kind in w.SERIES_TYPES else (None, None)
            )
            playable = kind == "movie" or season is not None
            played = old is None or (
                current["overall"] != old["overall"]
                or current["watched_time"] != old["watched_time"]
                or current["video"] != old["video"]
            )
            if ts and playable and played and (current["watched_time"] or current["overall"]):
                if old is None:
                    spent, estimated = current["watched_time"], 1
                else:
                    spent, estimated = current["overall"] - old["overall"], 0
                    if spent <= 0:
                        spent = current["watched_time"] - (
                            old["watched_time"] if current["video"] == old["video"] else 0
                        )
                key = w.identity(content, season, episode)
                plays.append(
                    base
                    | {
                        "id": uid(target.ref, "stremio", "play", key, w.day_of(ts)),
                        "kind": "play",
                        "season": season,
                        "episode": episode,
                        "ts": ts,
                        "minutes": round(max(0, spent) / 60000, 2),
                        "progress": w.progress_of(current["offset"], current["duration"]),
                        "estimated": estimated,
                    }
                )
            if kind == "movie":
                done = current["times"] > 0 or current["flagged"] > 0
                was_done = bool(old and (old["times"] > 0 or old["flagged"] > 0))
                if done and ts and (not was_done or current["times"] > old["times"]):
                    events.append(
                        base
                        | {
                            "id": uid(target.ref, "stremio", "watched", content, w.day_of(ts)),
                            "kind": "watched",
                            "ts": ts,
                            "minutes": round(current["duration"] / 60000, 2) if old is None else 0,
                            "progress": 1.0,
                            "estimated": 1,
                        }
                    )
                elif was_done and not done:
                    log.remove_identities(target.ref, "stremio", content, [(None, None)])
            elif current["bits"] != (old or {}).get("bits", ""):
                bitfields.append((base, old, current, ts))
        if aliases:
            log.put_meta(aliases)
        lists = self._episode_lists(
            state,
            target,
            {
                (w.bitfield_series(current["bits"]) or base["content"], base["type"])
                for base, _, current, _ in bitfields
            },
        )
        undecoded = 0
        for base, old, current, ts in bitfields:
            content = base["content"]
            series = w.bitfield_series(current["bits"]) or content
            ids, runtime = lists.get(series, ([], None))
            watched = w.decode_bitfield(current["bits"], ids)
            if watched is None and current["bits"]:
                undecoded += 1
                # Keep the old episode state so the next sync retries with fresh metadata.
                snapshots[base["raw"]] = current | {
                    "bits": (old or {}).get("bits", ""),
                    "pending_bits": not old or bool(old.get("pending_bits")),
                }
                continue
            watched = watched or set()
            first = old is None or bool(old.get("pending_bits"))
            earlier: set[str] = set()
            if not first and old["bits"]:
                decoded = w.decode_bitfield(old["bits"], ids)
                # Without a readable previous state, only report what is new from now on.
                earlier = decoded if decoded is not None else watched
            runtime = runtime or w.DEFAULT_MINUTES.get(base["type"], 45.0)
            for video in sorted(watched - earlier):
                season, episode = w.split_video(video, series)
                events.append(
                    base
                    | {
                        "id": uid(target.ref, "stremio", "bit", content, season, episode),
                        "kind": "backfill" if first else "watched",
                        "season": season,
                        "episode": episode,
                        "ts": ts,
                        "minutes": runtime if first else 0,
                        "progress": 1.0,
                        "estimated": 1,
                    }
                )
            removed = [w.split_video(video, series) for video in earlier - watched]
            if removed:
                log.remove_identities(target.ref, "stremio", content, removed)
        log.add([row for row in plays if row["estimated"]], keep_existing=True)
        log.add([row for row in plays if not row["estimated"]], accumulate=True)
        log.add(events)
        log.save_snapshots(target.ref, snapshots)
        return {
            "items": len(snapshots),
            "new_events": len(plays) + len(events),
            "first_sync": not previous,
            **({"undecoded_series": undecoded} if undecoded else {}),
        }

    def _episode_lists(
        self, state: State, target: Target | None, series: set[tuple[str, str]]
    ) -> dict[str, tuple[list[str], float | None]]:
        """Episode ids in Stremio order: Cinemeta for IMDb ids, installed meta addons otherwise."""
        metas = self._meta({content: kind for content, kind in series if content.startswith("tt")})
        result = {
            content: ([video["id"] for video in w.sorted_videos(meta["videos"])], meta["runtime"])
            for content, meta in metas.items()
        }
        others = [(content, kind) for content, kind in series if not content.startswith("tt")]
        if others and target is not None and target.provider == "stremio":
            for content, kind in others:
                meta = self._addon_meta(state, target, content, kind)
                if meta:
                    result[content] = (
                        [video["id"] for video in w.sorted_videos(meta["videos"])],
                        meta["runtime"],
                    )
        return result

    def _meta_addons(self, state: State, target: Target) -> list[tuple[str, list, list]]:
        cache = self._addon_cache
        if target.ref not in cache:
            found = []
            for row in self.api.addons(state, target):
                manifest = row.get("manifest") or {}
                for resource in manifest.get("resources") or []:
                    name = resource if isinstance(resource, str) else resource.get("name")
                    if name != "meta":
                        continue
                    detail = resource if isinstance(resource, dict) else {}
                    prefixes = detail.get("idPrefixes") or manifest.get("idPrefixes") or []
                    types = detail.get("types") or manifest.get("types") or []
                    base = row["transportUrl"].rsplit("/manifest.json", 1)[0]
                    found.append((base, prefixes, types))
            cache[target.ref] = found
        return cache[target.ref]

    def _addon_meta(self, state: State, target: Target, content: str, kind: str) -> dict | None:
        """Metadata from an installed addon that serves this id prefix (TMDB, Kitsu…)."""
        key = f"addonmeta:{content}"
        cached = self.log.meta(key, META_TTL["series"])
        if cached is not None:
            return None if cached.get("missing") else cached
        kind = "series" if kind in w.SERIES_TYPES else kind
        for base, prefixes, types in self._meta_addons(state, target):
            if not any(content.startswith(prefix) for prefix in prefixes) or kind not in types:
                continue
            try:
                data = self.api.public_json("Metadata addon", f"{base}/meta/{kind}/{content}.json")
            except UserError:
                continue
            raw = data.get("meta") if isinstance(data, dict) else None
            if isinstance(raw, dict) and raw.get("videos"):
                value = self._normalize_meta(raw, kind)
                self.log.put_meta({key: value})
                return value
        self.log.put_meta({key: self._normalize_meta(None, kind)})
        return None

    def _tmdb_key(self, state: State) -> str | None:
        secrets = state.data["secrets"]
        for entry in secrets.values():
            if entry["kind"] == "key" and entry.get("provider") == "tmdb":
                return entry["value"]
        for mapping in (
            *state.data["bindings"].values(),
            *state.data["credential_defaults"].values(),
        ):
            alias = mapping.get("tmdb")
            entry = secrets.get(alias) if alias else None
            if entry and entry["kind"] == "key":
                return entry["value"]
        return None

    def _aliases(self, state: State | None, raws: dict[str, str], progress: list[dict]) -> dict:
        """Canonical id (IMDb when known) for each Nuvio content id."""
        mapping: dict[str, str] = {}
        for row in progress:
            raw, video = row.get("content_id") or "", row.get("video_id") or ""
            if raw and not raw.startswith("tt") and video.startswith("tt"):
                mapping[raw] = video.split(":")[0]
        cached = self.log.metas(f"alias:{raw}" for raw in raws if not raw.startswith("tt"))
        for key, value in cached.items():
            raw = key.removeprefix("alias:")
            if value and raw not in mapping:
                mapping[raw] = value
        fresh = {f"alias:{raw}": value for raw, value in mapping.items()}
        missing = [
            raw
            for raw in raws
            if raw.startswith("tmdb:") and raw not in mapping and f"alias:{raw}" not in cached
        ]
        key = self._tmdb_key(state) if state is not None and missing else None
        if key:

            def lookup(raw: str) -> tuple[str, str]:
                kind = "tv" if raws[raw] in w.SERIES_TYPES else "movie"
                try:
                    data = self.api.tmdb(key, f"{kind}/{raw.split(':', 1)[1]}/external_ids")
                except UserError:
                    return raw, ""
                imdb = (data or {}).get("imdb_id") or ""
                return raw, imdb if imdb.startswith("tt") else ""

            with ThreadPoolExecutor(8) as pool:
                for raw, imdb in pool.map(lookup, missing[:META_FETCH_LIMIT]):
                    fresh[f"alias:{raw}"] = imdb
                    if imdb:
                        mapping[raw] = imdb
        if fresh:
            self.log.put_meta(fresh)
        return mapping

    def _sync_nuvio(self, state: State, target: Target) -> dict:
        watched = self.api.nuvio_watched(state, target)
        progress = self.api.nuvio_progress(state, target)
        raws = {
            row["content_id"]: kind_of(row.get("content_type"), row.get("season"))
            for row in watched + progress
            if row.get("content_id")
        }
        mapping = self._aliases(state, raws, progress)
        durations = {
            (row.get("content_id"), row.get("season"), row.get("episode")): row.get("duration")
            for row in progress
        }
        titles = {row["content_id"]: row.get("title") for row in watched if row.get("title")}
        metas = self.log.metas(f"cinemeta:{value}" for value in set(mapping.values()))
        events, kept = [], set()
        bulk = w.bulk_stamps(w.parse_ts(row.get("watched_at")) for row in watched)
        for row in watched:
            raw = row.get("content_id")
            ts = w.parse_ts(row.get("watched_at"))
            if not raw or ts is None:
                continue
            season, episode = row.get("season"), row.get("episode")
            kind = kind_of(row.get("content_type"), season)
            content = mapping.get(raw, raw)
            duration = durations.get((raw, season, episode))
            runtime = (metas.get(f"cinemeta:{content}") or {}).get("runtime")
            minutes = duration / 60000 if duration else runtime or w.DEFAULT_MINUTES[kind]
            # Whole-series marks and batch marks say "watched", not when it was watched.
            undated = ts in bulk or (kind != "movie" and episode is None)
            event_id = uid(target.ref, "nuvio", "watched", raw, season, episode, ts)
            kept.add(event_id)
            events.append(
                {
                    "id": event_id,
                    "target": target.ref,
                    "source": "nuvio",
                    "kind": "backfill" if undated else "watched",
                    "content": content,
                    "raw": raw,
                    "type": kind,
                    "title": row.get("title") or titles.get(raw),
                    "season": season,
                    "episode": episode,
                    "ts": ts,
                    "minutes": 0 if kind != "movie" and episode is None else round(minutes, 2),
                    "progress": 1.0,
                    "estimated": int(not duration or undated),
                }
            )
        batch = bulk | w.bulk_stamps(w.parse_ts(row.get("last_watched")) for row in progress)
        for row in progress:
            raw = row.get("content_id")
            ts = w.parse_ts(row.get("last_watched"))
            # Batch marks also create finished progress rows; they are not plays.
            if not raw or ts is None or not row.get("position") or ts in batch:
                continue
            season, episode = row.get("season"), row.get("episode")
            events.append(
                {
                    "id": uid(target.ref, "nuvio", "play", row.get("progress_key"), w.day_of(ts)),
                    "target": target.ref,
                    "source": "nuvio",
                    "kind": "play",
                    "content": mapping.get(raw, raw),
                    "raw": raw,
                    "type": kind_of(row.get("content_type"), season),
                    "title": titles.get(raw),
                    "season": season,
                    "episode": episode,
                    "ts": ts,
                    "minutes": round(row["position"] / 60000, 2),
                    "progress": w.progress_of(row.get("position"), row.get("duration")),
                    "estimated": 1,
                }
            )
        self.log.add(events)
        removed = self.log.keep_only(target.ref, "nuvio", ("watched", "backfill"), kept)
        return {
            "watched": len(watched),
            "in_progress": len(progress),
            "unmapped_ids": len(
                [raw for raw in raws if not raw.startswith("tt") and raw not in mapping]
            ),
            **({"removed_in_app": removed} if removed else {}),
        }

    def _trakt(self, state: State, alias: str, method: str, path: str, **kwargs: Any) -> Any:
        entry = state.data["secrets"].get(alias)
        if entry is None or entry["kind"] != "trakt":
            raise UserError("No Trakt account found with that alias.")
        value = entry["value"]

        def call() -> Any:
            return self.api.trakt_call(value, method, path, **kwargs)

        def refresh() -> None:
            self.api.trakt_refresh(value)
            state.save()

        if value["session"]["expires"] <= time.time() + 60:
            refresh()
            return call()
        try:
            return call()
        except RemoteError as error:
            if error.status != 401:
                raise
            refresh()
            return call()

    @staticmethod
    def _trakt_item(item: dict) -> dict | None:
        kind = item.get("type")
        if kind == "movie" and isinstance(item.get("movie"), dict):
            movie = item["movie"]
            ids = movie.get("ids") or {}
            return {
                "content": ids.get("imdb") or f"trakt:{ids.get('trakt')}",
                "type": "movie",
                "title": movie.get("title"),
                "season": None,
                "episode": None,
                "runtime": movie.get("runtime"),
                "genres": movie.get("genres") or [],
                "trakt_id": ids.get("trakt"),
            }
        if kind == "episode" and isinstance(item.get("show"), dict):
            show, episode = item["show"], item.get("episode") or {}
            ids = show.get("ids") or {}
            return {
                "content": ids.get("imdb") or f"trakt:{ids.get('trakt')}",
                "type": "series",
                "title": show.get("title"),
                "season": episode.get("season"),
                "episode": episode.get("number"),
                "runtime": episode.get("runtime") or show.get("runtime"),
                "genres": show.get("genres") or [],
                "trakt_id": ids.get("trakt"),
            }
        return None

    def _sync_trakt(self, state: State, alias: str, ref: str) -> dict:
        last = self.log.syncs().get((ref, "trakt"))
        params: dict[str, Any] = {"extended": "full", "limit": 500}
        if last:
            params["start_at"] = datetime.fromtimestamp(last["synced"] - 2 * 86400, UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"
            )
        events, genres = [], {}
        for page in range(1, 201):
            rows = as_rows(
                self._trakt(state, alias, "GET", "sync/history", params=params | {"page": page}),
                "Trakt",
            )
            bulk = w.bulk_stamps(w.parse_ts(item.get("watched_at")) for item in rows)
            for item in rows:
                parsed = self._trakt_item(item)
                ts = w.parse_ts(item.get("watched_at"))
                if parsed is None or ts is None:
                    continue
                if parsed["genres"]:
                    genres[f"trakt:{parsed['content']}"] = {
                        "name": parsed["title"],
                        "type": parsed["type"],
                        "genres": [trakt_genre(name) for name in parsed["genres"]],
                        "runtime": parsed["runtime"],
                    }
                events.append(
                    {
                        "id": uid("trakt", alias, item.get("id")),
                        "target": ref,
                        "source": "trakt",
                        "kind": "backfill" if ts in bulk else "watched",
                        "content": parsed["content"],
                        "raw": str(parsed["trakt_id"]),
                        "type": parsed["type"],
                        "title": parsed["title"],
                        "season": parsed["season"],
                        "episode": parsed["episode"],
                        "ts": ts,
                        "minutes": float(
                            parsed["runtime"] or w.DEFAULT_MINUTES.get(parsed["type"], 45.0)
                        ),
                        "progress": 1.0,
                        "estimated": int(not parsed["runtime"] or ts in bulk),
                    }
                )
            if len(rows) < params["limit"]:
                break
        self.log.add(events)
        if genres:
            self.log.put_meta(genres)
        return {"new_or_updated": len(events), "incremental": bool(last), "alias": alias}

    # Metadata ---------------------------------------------------------------

    @staticmethod
    def _normalize_meta(raw: dict | None, kind: str) -> dict:
        if not raw:
            return {"missing": True, "fetched": int(time.time())}
        genres = raw.get("genres") or raw.get("genre") or []
        videos = []
        for video in raw.get("videos") or []:
            if not isinstance(video, dict) or not video.get("id"):
                continue
            videos.append(
                {
                    "id": video["id"],
                    "season": video.get("season"),
                    "episode": video.get("episode") or video.get("number"),
                    "released": video.get("released") or video.get("firstAired"),
                    "title": video.get("name") or video.get("title"),
                }
            )
        rating = raw.get("imdbRating")
        try:
            imdb_rating = float(rating) if rating not in (None, "") else None
        except (TypeError, ValueError):
            imdb_rating = None
        return {
            "name": raw.get("name"),
            "type": raw.get("type") or kind,
            "genres": [name for name in genres if isinstance(name, str)],
            "runtime": runtime_minutes(raw.get("runtime")),
            "year": raw.get("year") or raw.get("releaseInfo"),
            "status": raw.get("status"),
            "poster": raw.get("poster"),
            "background": raw.get("background"),
            "logo": raw.get("logo"),
            "description": raw.get("description"),
            "imdb_rating": imdb_rating,
            "videos": videos,
            "fetched": int(time.time()),
        }

    def _meta(
        self, contents: dict[str, str], fetch: bool = True, max_age: float | None = None
    ) -> dict[str, dict]:
        """Cinemeta metadata for IMDb ids, from the cache or the network."""
        wanted = {content: kind for content, kind in contents.items() if content.startswith("tt")}
        cached = self.log.metas(f"cinemeta:{content}" for content in wanted)
        result, missing = {}, []
        now = time.time()
        for content, kind in wanted.items():
            value = cached.get(f"cinemeta:{content}")
            if value:
                if value.get("missing"):
                    ttl = META_TTL["missing"]
                else:
                    result[content] = value
                    ttl = META_TTL.get(value.get("type") or kind, META_TTL["series"])
                if max_age is not None:
                    ttl = min(ttl, max_age)
                if now - value.get("fetched", 0) <= ttl:
                    continue
            missing.append((content, kind))
        if fetch and missing:

            def load(item: tuple[str, str]) -> tuple[str, dict | None]:
                content, kind = item
                for candidate in dict.fromkeys(
                    [kind if kind != "anime" else "series", "series", "movie"]
                ):
                    try:
                        found = self.api.cinemeta(candidate, content)
                    except UserError:
                        return content, None
                    if found:
                        return content, self._normalize_meta(found, candidate)
                return content, self._normalize_meta(None, kind)

            fresh = {}
            with ThreadPoolExecutor(8) as pool:
                for content, value in pool.map(load, missing[:META_FETCH_LIMIT]):
                    if value is None:
                        continue
                    fresh[f"cinemeta:{content}"] = value
                    if not value.get("missing"):
                        result[content] = value
            self.log.put_meta(fresh)
        return result

    def _prefetch_meta(self, refs: list[str]) -> int:
        contents = {}
        for event in self._events(refs):
            contents.setdefault(event["content"], event["type"] or "movie")
        before = set(self.log.metas(f"cinemeta:{content}" for content in contents))
        self._meta(contents)
        after = set(self.log.metas(f"cinemeta:{content}" for content in contents))
        return len(after - before)

    def _meta_lookup(self, rows: list[dict]) -> Callable[[str], dict | None]:
        contents = {row["content"] for row in rows}
        cached = self.log.metas(
            [f"cinemeta:{content}" for content in contents]
            + [f"trakt:{content}" for content in contents]
        )

        def lookup(content: str) -> dict | None:
            value = cached.get(f"cinemeta:{content}")
            if value and not value.get("missing") and value.get("genres"):
                return value
            return cached.get(f"trakt:{content}") or value

        return lookup

    # Queries ----------------------------------------------------------------

    def _events(self, refs, since: int | None = None, until: int | None = None) -> list[dict]:
        """Log events with every catalog id folded into its canonical title id."""
        aliases = self.log.aliases()
        events = self.log.events(refs, since, until)
        for event in events:
            event["content"] = aliases.get(event["content"], event["content"])
        return events

    def _sessions(self, mapping: dict, since: int | None = None, until: int | None = None):
        events = self._events(mapping.keys(), since, until)
        rows = w.sessions(events, mapping.get)
        # Nuvio sometimes stores the episode title, so series names come from other sources.
        preferred: dict[str, tuple[int, str]] = {}
        for event in events:
            rank = {"stremio": 0, "trakt": 1}.get(event["source"])
            title = event.get("title")
            if rank is not None and title and title != event["content"]:
                if event["content"] not in preferred or rank < preferred[event["content"]][0]:
                    preferred[event["content"]] = (rank, title)
        names = self._names({row["content"] for row in rows if row["content"] not in preferred})
        for row in rows:
            if row["content"] in preferred:
                row["title"] = w.clean_title(preferred[row["content"]][1])
            elif row["content"] in names:
                row["title"] = names[row["content"]]
        excluded = self._exclusion_map()
        if excluded:
            rows = [
                row
                for row in rows
                if not self._is_excluded(
                    excluded,
                    row["person"],
                    row["content"],
                    (row["season"], row["episode"]) if row.get("episode") is not None else None,
                )
            ]
        return rows

    def _names(self, contents: set[str]) -> dict[str, str]:
        """Titles from cached metadata for ids that no source named."""
        if not contents:
            return {}
        cached = self.log.metas(
            [f"cinemeta:{content}" for content in contents]
            + [f"addonmeta:{content}" for content in contents]
            + [f"trakt:{content}" for content in contents]
        )
        names = {}
        for content in contents:
            for prefix in ("cinemeta", "addonmeta", "trakt"):
                name = (cached.get(f"{prefix}:{content}") or {}).get("name")
                if name:
                    names[content] = name
                    break
        return names

    @staticmethod
    def _range(period: str | None, since: str | None, until: str | None) -> dict:
        try:
            return w.period_range(period, since, until)
        except ValueError:
            raise UserError(
                "Invalid period. Use 7d, 30d, 90d, 365d, week, month, year, all, 2026, "
                "2026-11, or YYYY-MM-DD dates."
            ) from None

    @staticmethod
    def _public(row: dict) -> dict:
        return {
            "when": w.iso(row["ts"]) if not row["backfill"] else None,
            "person": row["person"],
            "title": row["title"],
            "content": row["content"],
            "type": row["type"],
            **({"season": row["season"], "episode": row["episode"]} if row["episode"] else {}),
            "minutes": row["minutes"],
            "progress_pct": round(row["progress"] * 100) if row["progress"] is not None else None,
            "completed": row["completed"],
            "sources": row["sources"],
            **({"estimated": True} if row["estimated"] else {}),
            **({"date_unknown": True} if row["backfill"] else {}),
        }

    def history(
        self,
        person: str | None = None,
        period: str | None = None,
        since: str | None = None,
        until: str | None = None,
        kind: str | None = None,
        title: str | None = None,
        include_backfill: bool = False,
        limit: int = 50,
        offset: int = 0,
        refresh: bool | None = None,
    ) -> dict:
        people, mapping, errors = self._refresh(person, refresh)
        bounds = self._range(period or ("all" if not since else None), since, until)
        rows = self._sessions(mapping, bounds["from"] or None, bounds["to"])
        if not include_backfill:
            rows = [row for row in rows if not row["backfill"]]
        if kind:
            rows = [row for row in rows if (row["type"] == "movie") == (kind == "movie")]
        if title:
            needle = title.casefold()
            rows = [
                row
                for row in rows
                if needle in (row["title"] or "").casefold() or needle == row["content"]
            ]
        return {
            "people": [item["name"] for item in people],
            "period": {
                "label": bounds["label"],
                "from": w.iso(bounds["from"] or None),
                "to": w.iso(bounds["to"]),
            },
            "total": len(rows),
            "items": [self._public(row) for row in rows[offset : offset + limit]],
            **({"sync_errors": errors} if errors else {}),
        }

    def stats(
        self,
        person: str | None = None,
        period: str | None = None,
        since: str | None = None,
        until: str | None = None,
        refresh: bool | None = None,
    ) -> dict:
        people, mapping, errors = self._refresh(person, refresh)
        bounds = self._range(period, since, until)
        everything = self._sessions(mapping)
        rows = w.within(everything, bounds["from"], bounds["to"])
        previous = (
            w.within(everything, bounds["previous"]["from"], bounds["previous"]["to"])
            if bounds["previous"]
            else None
        )
        lookup = self._meta_lookup(everything)
        result = {
            "people": [item["name"] for item in people],
            "period": {
                "label": bounds["label"],
                "from": w.iso(bounds["from"] or None),
                "to": w.iso(bounds["to"]),
            },
            **w.stats(rows, previous, lookup),
            "paused_series": self._paused(everything, lookup),
        }
        if len(people) > 1:
            result["by_person"] = {
                item["name"]: w.totals([row for row in rows if row["person"] == item["name"]])
                for item in people
            }
        notes = []
        if result["estimated_share"] > 50:
            notes.append(
                "More than half of the minutes are estimated (from episode runtime or playback "
                "position). Accuracy improves with each sync."
            )
        if errors:
            result["sync_errors"] = errors
        if notes:
            result["notes"] = notes
        return result

    @staticmethod
    def _paused(rows: list[dict], meta: Callable[[str], dict | None], limit: int = 10) -> list:
        """Series started, idle for 30+ days and with aired episodes left."""
        now = w.now_ms()
        by_series: dict[tuple, list[dict]] = defaultdict(list)
        for row in rows:
            if row["type"] in w.SERIES_TYPES and row["episode"]:
                by_series[(row["person"], row["content"])].append(row)
        result = []
        for (person, content), items in by_series.items():
            dated = [row["ts"] for row in items if not row["backfill"] and row["ts"]]
            if not dated:
                continue
            last = max(dated)
            idle = (now - last) / 86_400_000
            if idle < 30 or idle > 365:
                continue
            done = {row["identity"] for row in items if row["completed"]}
            aired = Activity._aired(meta(content) or {})
            left = [video for video in aired if video["id"] not in done]
            if aired and len(done) >= 2 and left:
                result.append(
                    {
                        "person": person,
                        "title": items[0]["title"],
                        "idle_days": int(idle),
                        "episodes_left": len(left),
                        "next": f"{left[0]['season']}x{left[0]['episode']:02d}"
                        if left[0].get("episode") is not None
                        else None,
                    }
                )
        return sorted(result, key=lambda row: row["idle_days"])[:limit]

    @staticmethod
    def _aired(meta: dict) -> list[dict]:
        now = w.now_ms()
        return [
            video
            for video in w.sorted_videos(meta.get("videos") or [])
            if (video.get("season") or 0) > 0
            and (w.parse_ts(video.get("released")) or 0) <= now
            and video.get("released")
        ]

    def replay(
        self, person: str | None = None, year: int | None = None, refresh: bool | None = None
    ) -> dict:
        people, mapping, errors = self._refresh(person, refresh)
        year = year or w.local(w.now_ms()).year
        bounds = self._range(str(year), None, None)
        everything = self._sessions(mapping)
        rows = w.within(everything, bounds["from"], bounds["to"])
        earlier = [
            row
            for row in everything
            if not row["backfill"] and row["ts"] and row["ts"] < bounds["from"]
        ]
        previous = w.within(everything, bounds["previous"]["from"], bounds["previous"]["to"])
        return {
            "people": [item["name"] for item in people],
            "year": year,
            **w.replay(rows, earlier, previous, self._meta_lookup(everything)),
            **({"sync_errors": errors} if errors else {}),
        }

    def compare(
        self,
        people: list[str] | None = None,
        period: str | None = None,
        refresh: bool | None = None,
    ) -> dict:
        selected, mapping, errors = self._refresh(None, refresh)
        if people:
            names = {self._select(selected, name)[0]["name"] for name in people}
            selected = [item for item in selected if item["name"] in names]
            mapping = {ref: name for ref, name in mapping.items() if name in names}
        if len(selected) < 2:
            raise UserError("Specify at least two people to compare.")
        bounds = self._range(period or "all", None, None)
        everything = self._sessions(mapping)
        rows = w.within(everything, bounds["from"], bounds["to"])
        names = [item["name"] for item in selected]
        by_person = {name: [row for row in rows if row["person"] == name] for name in names}
        titles: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
        labels = {}
        for row in rows:
            titles[row["content"]][row["person"]].add(row["identity"])
            labels[row["content"]] = row["title"]
        shared = []
        for content, seen in titles.items():
            if len(seen) < 2:
                continue
            entry = {"title": labels[content], "content": content, "people": {}}
            for name in seen:
                done = [
                    (row["season"], row["episode"])
                    for row in everything
                    if row["person"] == name
                    and row["content"] == content
                    and row["completed"]
                    and row["episode"]
                ]
                entry["people"][name] = {
                    "episodes": len(set(done)),
                    **({"furthest": "%dx%02d" % max(done)} if done else {}),
                }
            if any("furthest" in value for value in entry["people"].values()):
                leader = max(
                    entry["people"].items(),
                    key=lambda pair: tuple(map(int, pair[1].get("furthest", "0x0").split("x"))),
                )
                entry["ahead"] = leader[0]
            shared.append(entry)
        shared.sort(key=lambda entry: -max(v["episodes"] for v in entry["people"].values()))
        return {
            "period": {"label": bounds["label"]},
            "people": {name: w.totals(by_person[name]) for name in names},
            "shared_titles": len(shared),
            "shared": shared[:30],
            **({"sync_errors": errors} if errors else {}),
        }

    def status(self) -> dict:
        with self.m.store.open() as state:
            people = self._people(state, {})
            syncs = self.log.syncs()
            counts = self.log.counts()
            native = {}
            for item in people:
                for target in item["targets"]:
                    try:
                        if target.provider == "stremio":
                            native[target.ref] = self.api.trakt_native_status(state, target)[
                                "status"
                            ]
                        else:
                            tracker = self.api.nuvio_rpc(
                                state, target, "get_profile_tracker_settings"
                            )
                            native[target.ref] = "connected" if tracker else "not_connected"
                    except UserError:
                        native[target.ref] = "unknown"
        per_target: dict[str, dict] = defaultdict(dict)
        for row in counts:
            bucket = per_target[row["target"]].setdefault(
                row["source"], {"events": 0, "first": None, "last": None}
            )
            bucket["events"] += row["events"]
            bucket[row["kind"]] = row["events"]
            if row["first"]:
                bucket["first"] = min(filter(None, [bucket["first"], row["first"]]))
            if row["last"]:
                bucket["last"] = max(filter(None, [bucket["last"], row["last"]]))
        report = []
        for item in people:
            if not item["name"]:
                report.append({"unreachable": item["unreachable"]})
                continue
            mapping = {target.ref: item["name"] for target in item["targets"]}
            sources = []
            for target in item["targets"]:
                for source in [target.provider] + (
                    ["trakt"] if target.ref in item["trakt"].values() else []
                ):
                    data = per_target.get(target.ref, {}).get(source, {})
                    synced = syncs.get((target.ref, source))
                    sources.append(
                        {
                            "target": target.ref,
                            "source": source,
                            "last_sync": w.iso(synced["synced"] * 1000) if synced else None,
                            "events": data.get("events", 0),
                            "first_event": w.iso(data.get("first")),
                            "last_event": w.iso(data.get("last")),
                            **(
                                {"native_trakt": native.get(target.ref)}
                                if source != "trakt"
                                else {}
                            ),
                        }
                    )
            report.append(
                {
                    "person": item["name"],
                    "sources": sources,
                    "trakt_accounts": sorted(item["trakt"]),
                    "platform_differences": self._differences(mapping),
                }
            )
        return {
            "people": report,
            "log": {"path": str(self.log.path), "bytes": self.log.size()},
            "schedule": "No timer: syncs on query if 15 minutes have elapsed, "
            "or manually via watch_sync / `streampilot watch sync`.",
        }

    def _completed_by_source(self, mapping: dict) -> dict[str, dict[str, dict]]:
        """content → source → {ids, title, type} of episodes or movies each app marks as watched.

        Only explicit marks count: a play stopped at 95% is not copied to another app."""
        result: dict[str, dict[str, dict]] = defaultdict(dict)
        for event in self._events(mapping.keys()):
            if event["kind"] not in {"watched", "backfill"}:
                continue
            bucket = result[event["content"]].setdefault(
                event["source"], {"ids": {}, "title": event.get("title"), "type": event["type"]}
            )
            key = (event.get("season"), event.get("episode"))
            ts = event.get("ts") if event["kind"] != "backfill" else None
            previous = bucket["ids"].get(key)
            bucket["ids"][key] = min(filter(None, [previous, ts]), default=None)
            bucket["title"] = bucket["title"] or event.get("title")
        return result

    def _differences(self, mapping: dict) -> dict:
        rows = []
        for content, by_source in self._completed_by_source(mapping).items():
            if not {"stremio", "nuvio"} <= set(by_source):
                continue
            left = set(by_source["stremio"]["ids"])
            right = set(by_source["nuvio"]["ids"])
            if left != right:
                rows.append(
                    {
                        "title": by_source["stremio"]["title"] or by_source["nuvio"]["title"],
                        "content": content,
                        "only_stremio": len(left - right),
                        "only_nuvio": len(right - left),
                    }
                )
        rows.sort(key=lambda row: -(row["only_stremio"] + row["only_nuvio"]))
        return {"titles": len(rows), "examples": rows[:10]}

    # Live views -------------------------------------------------------------

    def continue_watching(
        self, person: str | None = None, limit: int = 20, next_up: bool = True
    ) -> dict:
        items: dict[tuple[str, str], dict] = {}
        with self.m.store.open() as state:
            people = self._select(self._people(state, {}), person)
            titles = {}
            mapping = {target.ref: item["name"] for item in people for target in item["targets"]}
            for event in self._events(mapping.keys()):
                if event.get("title"):
                    titles[event["content"]] = event["title"]
                    titles[event.get("raw") or event["content"]] = event["title"]
            errors = []
            excluded = self._exclusion_map()
            for item in people:
                for target in item["targets"]:
                    try:
                        found = (
                            self._stremio_in_progress(state, target)
                            if target.provider == "stremio"
                            else self._nuvio_in_progress(state, target, titles)
                        )
                    except UserError as error:
                        errors.append({"target": target.ref, "error": str(error)})
                        continue
                    for entry in found:
                        position = (
                            (entry["season"], entry["episode"])
                            if entry.get("episode") is not None
                            else None
                        )
                        if self._is_excluded(excluded, item["name"], entry["content"], position):
                            continue
                        key = (item["name"], entry["content"])
                        entry["person"] = item["name"]
                        if key not in items or entry["_ts"] > items[key]["_ts"]:
                            if key in items:
                                entry["sources"] = sorted(
                                    set(items[key]["sources"]) | set(entry["sources"])
                                )
                            items[key] = entry
                        else:
                            items[key]["sources"] = sorted(
                                set(items[key]["sources"]) | set(entry["sources"])
                            )
        ordered = sorted(items.values(), key=lambda entry: -entry["_ts"])[:limit]
        names = self._names(
            {entry["content"] for entry in ordered if entry["title"] == entry["content"]}
        )
        for entry in ordered:
            entry["title"] = names.get(entry["content"], entry["title"])
            entry["last_watched"] = w.iso(entry.pop("_ts"))
        result: dict[str, Any] = {"in_progress": ordered}
        if next_up:
            result["next_up"] = self._next_up(mapping, {key[1] for key in items}, limit)
        if errors:
            result["errors"] = errors
        return result

    def _stremio_in_progress(self, state: State, target: Target) -> list[dict]:
        found = []
        for row in self.api.stremio_library(state, target):
            data = row.get("state") or {}
            kind = row.get("type")
            offset, duration = data.get("timeOffset") or 0, data.get("duration") or 0
            if kind not in w.WATCH_TYPES or (row.get("removed") and not row.get("temp")):
                continue
            if not offset or not w.in_progress(offset, duration):
                continue
            season, episode = w.split_video(data.get("video_id"), row["_id"])
            found.append(
                {
                    "title": w.clean_title(row.get("name")) or row["_id"],
                    "content": row["_id"],
                    "type": kind,
                    **({"season": season, "episode": episode} if episode else {}),
                    "progress_pct": round((w.progress_of(offset, duration) or 0) * 100),
                    "minutes_left": round((duration - offset) / 60000) if duration else None,
                    "sources": ["stremio"],
                    "_ts": w.parse_ts(data.get("lastWatched")) or 0,
                }
            )
        return found

    def _nuvio_in_progress(self, state: State, target: Target, titles: dict) -> list[dict]:
        progress = self.api.nuvio_progress(state, target)
        mapping = self._aliases(None, {}, progress) | {
            key.removeprefix("alias:"): value
            for key, value in self.log.metas(
                f"alias:{row.get('content_id')}" for row in progress
            ).items()
            if value
        }
        found = []
        for row in progress:
            position, duration = row.get("position") or 0, row.get("duration") or 0
            if not position or not w.in_progress(position, duration):
                continue
            raw = row.get("content_id")
            content = mapping.get(raw, raw)
            found.append(
                {
                    "title": titles.get(content) or titles.get(raw) or content,
                    "content": content,
                    "type": kind_of(row.get("content_type"), row.get("season")),
                    **(
                        {"season": row["season"], "episode": row["episode"]}
                        if row.get("episode")
                        else {}
                    ),
                    "progress_pct": round((w.progress_of(position, duration) or 0) * 100),
                    "minutes_left": round((duration - position) / 60000) if duration else None,
                    "sources": ["nuvio"],
                    "_ts": w.parse_ts(row.get("last_watched")) or 0,
                }
            )
        return found

    def _next_up(self, mapping: dict, skip: set[str], limit: int) -> list[dict]:
        rows = self._sessions(mapping, since=w.now_ms() - NEXT_UP_DAYS * 86_400_000)
        latest: dict[tuple[str, str], dict] = {}
        for row in rows:
            if row["type"] not in w.SERIES_TYPES or not row["episode"] or row["backfill"]:
                continue
            key = (row["person"], row["content"])
            if row["completed"] and (key not in latest or row["ts"] > latest[key]["ts"]):
                latest[key] = row
        candidates = sorted(latest.values(), key=lambda row: -row["ts"])
        metas = self._meta({row["content"]: row["type"] for row in candidates[: limit * 2]})
        done: dict[tuple[str, str], set] = defaultdict(set)
        for row in self._sessions(mapping):
            if row["completed"]:
                done[(row["person"], row["content"])].add(row["identity"])
        excluded = self._exclusion_map()
        result = []
        for row in candidates:
            if row["content"] in skip or row["content"] not in metas:
                continue
            aired = self._aired(metas[row["content"]])
            ids = [video["id"] for video in aired]
            current = w.identity(row["content"], row["season"], row["episode"])
            start = ids.index(current) + 1 if current in ids else 0
            following = next(
                (
                    video
                    for video in aired[start:]
                    if video["id"] not in done[(row["person"], row["content"])]
                    and not self._is_excluded(
                        excluded,
                        row["person"],
                        row["content"],
                        (video["season"], video["episode"]),
                    )
                ),
                None,
            )
            if following:
                result.append(
                    {
                        "person": row["person"],
                        "title": row["title"],
                        "content": row["content"],
                        "season": following["season"],
                        "episode": following["episode"],
                        "episode_title": following.get("title"),
                        "last_watched": w.iso(row["ts"]),
                    }
                )
            if len(result) >= limit:
                break
        return result

    def _find_content(
        self, mapping: dict, query: str, state: State | None = None, targets: list | None = None
    ) -> tuple[str, str, str]:
        """(content id, type, title) from an id, watch history, libraries or catalog search."""
        query = query.strip()
        rows = self._events(mapping.keys()) if mapping else []
        if CONTENT_ID.match(query):
            match = next((row for row in rows if query in {row["content"], row.get("raw")}), None)
            if match:
                return match["content"], match["type"] or "movie", match["title"] or query
            if query.startswith("tmdb:"):
                return self._resolve_tmdb(state, query)
            meta = self._meta({query: "series"}).get(query)
            if meta:
                return query, kind_of(meta.get("type")), meta.get("name") or query
            return query, "movie", query
        needle = query.casefold()
        found: dict[str, tuple[str, str]] = {}
        for row in rows:
            title = row.get("title") or ""
            if needle in title.casefold():
                found.setdefault(row["content"], (row["type"] or "movie", title))
        if state is not None and targets and not found:
            aliases = self.log.aliases()
            for provider in ("stremio", "nuvio"):
                if found:
                    break
                for target in targets:
                    if target.provider != provider:
                        continue
                    try:
                        if provider == "stremio":
                            for row in self.api.stremio_library(state, target):
                                if (
                                    row.get("type") in w.WATCH_TYPES
                                    and needle in (row.get("name") or "").casefold()
                                ):
                                    found.setdefault(
                                        w.canonical_id(row), (row["type"], row["name"])
                                    )
                        else:
                            for row in self.api.nuvio_library(state, target):
                                raw = row.get("content_id")
                                if raw and needle in (row.get("name") or "").casefold():
                                    found.setdefault(
                                        aliases.get(raw, raw),
                                        (kind_of(row.get("content_type")), row["name"]),
                                    )
                    except UserError:
                        continue
        exact = {
            content: value for content, value in found.items() if value[1].casefold() == needle
        }
        if len(exact) == 1 or len(found) == 1:
            content, (kind, title) = next(iter((exact or found).items()))
            return content, kind, title
        if not found:
            return self._pick(state, query)
        options = "; ".join(
            f"{title} ({content})" for content, (_, title) in list(found.items())[:8]
        )
        raise UserError(f"Multiple matching titles: {options}. Use the id.")

    def show_progress(self, person: str | None, title: str, refresh: bool | None = None) -> dict:
        people, mapping, errors = self._refresh(person, refresh)
        with self.m.store.open() as state:
            content, kind, name = self._find_content(mapping, title, state)
        if kind == "movie":
            raise UserError("show_progress is for series. Use watch_history for movies.")
        meta = self._meta({content: kind}).get(content) or {}
        aired = self._aired(meta)
        upcoming = [
            video
            for video in w.sorted_videos(meta.get("videos") or [])
            if (video.get("season") or 0) > 0
            and (w.parse_ts(video.get("released")) or 0) > w.now_ms()
        ]
        rows = self._sessions(mapping)
        result = []
        with self.m.store.open() as state:
            for item in people:
                refs = {target.ref for target in item["targets"]}
                person_map = {ref: item["name"] for ref in refs}
                by_source: dict[str, set] = defaultdict(set)
                for event in self._events(person_map.keys()):
                    if event["content"] != content or event["kind"] not in {
                        "watched",
                        "backfill",
                    }:
                        continue
                    if event.get("episode") is not None:
                        by_source[event["source"]].add(
                            w.identity(content, event["season"], event["episode"])
                        )
                for target in item["targets"]:
                    if target.provider != "stremio" or not content.startswith("tt"):
                        continue
                    try:
                        live = self.read_scope(state, target, f"watch/{content}")
                    except UserError:
                        continue
                    ids = [video["id"] for video in w.sorted_videos(meta.get("videos") or [])]
                    decoded = w.decode_bitfield(
                        ((live or {}).get("state") or {}).get("watched"), ids
                    )
                    if decoded is not None:
                        by_source["stremio"] = decoded
                done = set().union(*by_source.values()) if by_source else set()
                if not done:
                    continue
                aired_ids = [video["id"] for video in aired]
                seasons = defaultdict(lambda: {"watched": 0, "aired": 0})
                for video in aired:
                    seasons[video["season"]]["aired"] += 1
                    if video["id"] in done:
                        seasons[video["season"]]["watched"] += 1
                furthest = max(
                    (aired_ids.index(vid) for vid in done if vid in aired_ids), default=-1
                )
                following = next(
                    (video for video in aired[furthest + 1 :] if video["id"] not in done), None
                ) or next((video for video in aired if video["id"] not in done), None)
                last = max(
                    (
                        row["ts"]
                        for row in rows
                        if row["person"] == item["name"]
                        and row["content"] == content
                        and not row["backfill"]
                        and row["ts"]
                    ),
                    default=None,
                )
                sources = {source: len(ids) for source, ids in by_source.items()}
                differences = {}
                if len(by_source) > 1:
                    for source, ids in by_source.items():
                        missing = sorted(
                            set().union(
                                *(other for key, other in by_source.items() if key != source)
                            )
                            - ids
                        )
                        if missing:
                            differences[f"missing_in_{source}"] = [
                                vid.removeprefix(content + ":") for vid in missing
                            ][:30]
                result.append(
                    {
                        "person": item["name"],
                        "watched": len([vid for vid in done if vid in aired_ids])
                        if aired_ids
                        else len(done),
                        "aired": len(aired),
                        "percent": round(
                            len([v for v in done if v in aired_ids]) / len(aired) * 100, 1
                        )
                        if aired
                        else None,
                        "seasons": [
                            {"season": season, **values}
                            for season, values in sorted(seasons.items())
                        ],
                        "next": {
                            "season": following["season"],
                            "episode": following["episode"],
                            "title": following.get("title"),
                        }
                        if following
                        else None,
                        "last_watched": w.iso(last),
                        "by_source": sources,
                        **({"differences": differences} if differences else {}),
                    }
                )
        return {
            "title": meta.get("name") or name,
            "content": content,
            "status": meta.get("status"),
            "upcoming": {
                "season": upcoming[0]["season"],
                "episode": upcoming[0]["episode"],
                "released": upcoming[0].get("released"),
            }
            if upcoming
            else None,
            "people": result,
            **({"sync_errors": errors} if errors else {}),
            **({} if meta else {"note": "No Cinemeta episode list available for this id."}),
        }

    # Watched-state scopes ---------------------------------------------------

    @staticmethod
    def handles(scope: str) -> bool:
        return scope.startswith(("watch/", "trakt-watch/", "library/", "trakt-watchlist/"))

    def read_scope(self, state: State, target: Target, scope: str) -> Any:
        content = scope.split("/", 1)[1]
        if scope.startswith("trakt-watch/"):
            return self._trakt_read(state, target, content)
        if scope.startswith("trakt-watchlist/"):
            return self._trakt_watchlist_read(state, target, content)
        if target.provider == "stremio":
            if target.profile is not None:
                raise UserError("Stremio library belongs to the account: use the primary target.")
            aliases = [raw for raw, value in self.log.aliases().items() if value == content]
            rows = self.api.stremio_library(state, target, [content, *sorted(aliases)])
            rows.sort(key=lambda row: (row["_id"] != content, bool(row.get("removed"))))
            return rows[0] if rows else None
        if scope.startswith("library/"):
            return self._nuvio_library_read(state, target, content)
        return self._nuvio_read(state, target, content)

    def write_scope(self, state: State, target: Target, scope: str, desired: Any) -> None:
        content = scope.split("/", 1)[1]
        if scope.startswith("trakt-watch/"):
            self._trakt_write(state, target, content, desired)
        elif scope.startswith("trakt-watchlist/"):
            self._trakt_watchlist_write(state, target, content, desired)
        elif target.provider == "stremio":
            if desired is None:
                current = self.read_scope(state, target, scope)
                if current is None:
                    return
                desired = (
                    copy.deepcopy(current) | {"removed": True}
                    if scope.startswith("library/")
                    else self._stremio_reset(current)
                )
            self.api.stremio_put(state, target, [desired | {"_mtime": w.stremio_time(w.now_ms())}])
        elif scope.startswith("library/"):
            self._nuvio_library_write(state, target, content, desired)
        else:
            self._nuvio_write(state, target, content, desired)

    def equivalent(self, target: Target, scope: str, actual: Any, expected: Any) -> bool:
        if scope.startswith("trakt-watch/"):

            def keys(value: dict | None) -> tuple:
                value = value or {}
                return (
                    sorted(
                        (row["season"] or 0, row["episode"] or 0, row["watched_at"])
                        for row in value.get("history", [])
                    ),
                    sorted(row["id"] for row in value.get("playback", [])),
                )

            return keys(actual) == keys(expected)
        if scope.startswith("trakt-watchlist/"):
            return bool((actual or {}).get("listed")) == bool((expected or {}).get("listed"))
        if scope.startswith("library/"):
            if target.provider == "stremio":
                return (bool(actual) and not actual.get("removed")) == (
                    bool(expected) and not expected.get("removed")
                )

            def lib_keys(value: dict | None) -> list[tuple]:
                return sorted(
                    (row["content_id"], row.get("content_type") or "")
                    for row in (value or {}).get("items", [])
                )

            return lib_keys(actual) == lib_keys(expected)
        if target.provider == "stremio":

            def view(row: dict | None) -> dict:
                data = w.stremio_cleared(row)
                data.pop("removed")
                return data

            return view(actual) == view(expected)
        return {key: (actual or {}).get(key) for key in ("watched", "progress")} == {
            key: (expected or {}).get(key) for key in ("watched", "progress")
        }

    @staticmethod
    def preview(step: dict) -> dict:
        return step.get("watch_summary") or {"restore": True}

    @staticmethod
    def _stremio_reset(row: dict) -> dict:
        row = copy.deepcopy(row)
        data = row.setdefault("state", {})
        data.update({"watched": "", "timesWatched": 0, "flaggedWatched": 0, "timeOffset": 0})
        row["removed"] = True
        row["temp"] = True
        return row

    def _nuvio_read(self, state: State, target: Target, content: str) -> dict:
        watched = self.api.nuvio_watched(state, target)
        progress = self.api.nuvio_progress(state, target)
        mapping = self._aliases(None, {}, progress) | {
            key.removeprefix("alias:"): value
            for key, value in self.log.metas(
                f"alias:{row.get('content_id')}" for row in watched + progress
            ).items()
            if value
        }
        ids = sorted(
            {content}
            | {
                row["content_id"]
                for row in watched + progress
                if row.get("content_id")
                and mapping.get(row["content_id"], row["content_id"]) == content
            }
        )
        selected = set(ids)
        return {
            "ids": ids,
            "watched": sorted(
                (
                    {
                        "content_id": row["content_id"],
                        "content_type": row.get("content_type") or "movie",
                        "title": row.get("title") or "",
                        "season": row.get("season"),
                        "episode": row.get("episode"),
                        "watched_at": w.parse_ts(row.get("watched_at")) or 0,
                    }
                    for row in watched
                    if row.get("content_id") in selected
                ),
                key=lambda row: (row["content_id"], row["season"] or 0, row["episode"] or 0),
            ),
            "progress": sorted(
                (
                    {
                        field: row.get(field)
                        for field in (
                            "progress_key",
                            "content_id",
                            "content_type",
                            "video_id",
                            "season",
                            "episode",
                            "position",
                            "duration",
                            "last_watched",
                        )
                    }
                    for row in progress
                    if row.get("content_id") in selected
                ),
                key=lambda row: row["progress_key"] or "",
            ),
        }

    def _nuvio_write(self, state: State, target: Target, content: str, desired: dict) -> None:
        actual = self._nuvio_read(state, target, content)

        def key(row: dict) -> tuple:
            return row["content_id"], row.get("season"), row.get("episode")

        have = {key(row): row for row in actual["watched"]}
        want = {key(row): row for row in (desired or {}).get("watched", [])}
        removed = [
            {"content_id": item[0]}
            | ({"season": item[1]} if item[1] is not None else {})
            | ({"episode": item[2]} if item[2] is not None else {})
            for item in have
            if item not in want
        ]
        added = [row for item, row in want.items() if have.get(item) != row]
        if removed:
            self.api.nuvio_rpc(state, target, "sync_delete_watched_items", p_keys=removed)
        if added:
            self.api.nuvio_rpc(state, target, "sync_push_watched_items", p_items=added)
        have_progress = {row["progress_key"]: row for row in actual["progress"]}
        want_progress = {row["progress_key"]: row for row in (desired or {}).get("progress", [])}
        dropped = [item for item in have_progress if item not in want_progress]
        restored = [row for item, row in want_progress.items() if have_progress.get(item) != row]
        if dropped:
            self.api.nuvio_rpc(state, target, "sync_delete_watch_progress", p_keys=dropped)
        if restored:
            self.api.nuvio_rpc(state, target, "sync_push_watch_progress", p_entries=restored)

    def _trakt_alias(self, state: State, target: Target) -> str:
        alias = state.data["bindings"].get(target.ref, {}).get("trakt")
        if not alias:
            raise UserError("That target has no Trakt account assigned.")
        return alias

    def _trakt_lookup(self, state: State, alias: str, content: str) -> tuple[int, str]:
        cached = self.log.meta(f"trakt-id:{content}")
        if cached:
            return cached["id"], cached["type"]
        if content.startswith("trakt:"):
            raise UserError("Provide the title's IMDb id for Trakt.")
        rows = as_rows(
            self._trakt(
                state, alias, "GET", f"search/imdb/{content}", params={"type": "movie,show"}
            ),
            "Trakt",
        )
        for row in rows:
            kind = row.get("type")
            if kind in {"movie", "show"} and isinstance(row.get(kind), dict):
                found = {"id": row[kind]["ids"]["trakt"], "type": kind}
                self.log.put_meta({f"trakt-id:{content}": found})
                return found["id"], kind
        raise UserError("Trakt does not recognize that title.")

    def _trakt_read(self, state: State, target: Target, content: str) -> dict:
        alias = self._trakt_alias(state, target)
        trakt_id, kind = self._trakt_lookup(state, alias, content)
        plural = "shows" if kind == "show" else "movies"
        history = []
        for page in range(1, 21):
            rows = as_rows(
                self._trakt(
                    state,
                    alias,
                    "GET",
                    f"sync/history/{plural}/{trakt_id}",
                    params={"page": page, "limit": 1000},
                ),
                "Trakt",
            )
            for row in rows:
                episode = row.get("episode") or {}
                history.append(
                    {
                        "id": row.get("id"),
                        "season": episode.get("season"),
                        "episode": episode.get("number"),
                        "watched_at": w.parse_ts(row.get("watched_at")) or 0,
                    }
                )
            if len(rows) < 1000:
                break
        playback = []
        for row in as_rows(
            self._trakt(
                state, alias, "GET", f"sync/playback/{'episodes' if kind == 'show' else 'movies'}"
            ),
            "Trakt",
        ):
            owner = row.get("show" if kind == "show" else "movie") or {}
            if (owner.get("ids") or {}).get("trakt") != trakt_id:
                continue
            episode = row.get("episode") or {}
            playback.append(
                {
                    "id": row.get("id"),
                    "season": episode.get("season"),
                    "episode": episode.get("number"),
                    "progress": row.get("progress"),
                }
            )
        return {
            "trakt_id": trakt_id,
            "type": kind,
            "history": sorted(
                history,
                key=lambda row: (
                    row["season"] or 0,
                    row["episode"] or 0,
                    row["watched_at"],
                    row["id"] or 0,
                ),
            ),
            "playback": sorted(playback, key=lambda row: row["id"] or 0),
        }

    def _trakt_write(self, state: State, target: Target, content: str, desired: dict) -> None:
        alias = self._trakt_alias(state, target)
        actual = self._trakt_read(state, target, content)
        existing = {row["id"] for row in actual["history"]}
        wanted_ids = {row["id"] for row in desired.get("history", []) if row.get("id")}
        remove = sorted(existing - wanted_ids)
        # Entries without a known id are new; removed ones come back with their date.
        add = [row for row in desired.get("history", []) if row.get("id") not in existing]
        if remove:
            self._trakt(state, alias, "POST", "sync/history/remove", body={"ids": remove})
        if add:
            when = w.stremio_time
            ids = {"trakt": actual["trakt_id"]}
            if actual["type"] == "movie":
                body = {
                    "movies": [{"ids": ids, "watched_at": when(row["watched_at"])} for row in add]
                }
            else:
                seasons: dict[int, list] = defaultdict(list)
                for row in add:
                    seasons[row["season"]].append(
                        {"number": row["episode"], "watched_at": when(row["watched_at"])}
                    )
                body = {
                    "shows": [
                        {
                            "ids": ids,
                            "seasons": [
                                {"number": number, "episodes": episodes}
                                for number, episodes in sorted(seasons.items())
                            ],
                        }
                    ]
                }
            self._trakt(state, alias, "POST", "sync/history", body=body)
        keep = {row["id"] for row in desired.get("playback", [])}
        current = {row["id"] for row in actual["playback"]}
        if keep - current:
            raise UserError("Trakt does not allow recreating paused playback progress.")
        for playback_id in current - keep:
            self._trakt(state, alias, "DELETE", f"sync/playback/{playback_id}")

    # Plans ------------------------------------------------------------------

    def _plan_targets(
        self, state: State, person: str | None, targets: list[str] | None, cache: dict
    ) -> tuple[list[Target], dict]:
        people = self._people(state, cache)
        if targets:
            chosen = self.m._targets(state, targets, cache)
            mapping = {}
            for item in people:
                for target in item["targets"]:
                    mapping[target.ref] = item["name"]
            return chosen, {target.ref: mapping.get(target.ref, target.ref) for target in chosen}
        if not person:
            raise UserError("Specify a person or targets.")
        selected = self._select(people, person)
        if len(selected) != 1:
            raise UserError("Specify a single person.")
        return list(selected[0]["targets"]), {
            target.ref: selected[0]["name"] for target in selected[0]["targets"]
        }

    def _episodes(
        self, content: str, kind: str, meta: dict, episodes: list[str] | None
    ) -> list[tuple]:
        if kind == "movie":
            return [(None, None)]
        videos = [
            video
            for video in w.sorted_videos(meta.get("videos") or [])
            if (video.get("season") or 0) > 0
        ]
        if not episodes:
            aired = self._aired(meta)
            if not aired:
                raise UserError(
                    "No episode list available for that series. Specify episodes explicitly (e.g., 1:3)."
                )
            return [(video["season"], video["episode"]) for video in aired]
        wanted = []
        for spec in episodes:
            text = str(spec).strip()
            if text.isdigit():
                season = int(text)
                found = [
                    (video["season"], video["episode"])
                    for video in videos
                    if video["season"] == season
                ]
                if not found:
                    raise UserError(f"Season {season} is not in the episode list.")
                wanted.extend(found)
                continue
            match = EPISODE.match(text)
            if not match:
                raise UserError(
                    "Specify episodes as 2:5, 2x5, S02E05, 2:1-4, or a season number (2)."
                )
            season, first = int(match[1]), int(match[2])
            last = int(match[3] or first)
            for episode in range(first, last + 1):
                if videos and not any(
                    video["season"] == season and video["episode"] == episode for video in videos
                ):
                    raise UserError(f"Episode {season}x{episode:02d} is not in the episode list.")
                wanted.append((season, episode))
        return list(dict.fromkeys(wanted))

    def _new_stremio_row(self, content: str, kind: str, title: str, meta: dict, ts: int) -> dict:
        moment = w.stremio_time(ts)
        return {
            "_id": content,
            "name": title,
            "type": kind,
            "poster": meta.get("poster") or "",
            "posterShape": "poster",
            "removed": True,
            "temp": True,
            "_ctime": moment,
            "_mtime": moment,
            "state": {
                "lastWatched": moment,
                "timeWatched": 0,
                "timeOffset": 0,
                "overallTimeWatched": 0,
                "timesWatched": 0,
                "flaggedWatched": 0,
                "duration": 0,
                "video_id": "",
                "watched": "",
                "noNotif": False,
                "season": 0,
                "episode": 0,
            },
        }

    def _stremio_marked(
        self,
        row: dict | None,
        content: str,
        kind: str,
        title: str,
        meta: dict,
        wanted: dict,
        watched: bool,
        lists: Callable[[str], list[str]],
    ):
        if row is None and not watched:
            return None, []
        result = (
            copy.deepcopy(row)
            if row
            else self._new_stremio_row(content, kind, title, meta, max(wanted.values()))
        )
        data = result.setdefault("state", {})
        if kind == "movie":
            done = (data.get("timesWatched") or 0) > 0 or (data.get("flaggedWatched") or 0) > 0
            if done == watched:
                return row, []
            data["timesWatched"] = max(1, int(data.get("timesWatched") or 0)) if watched else 0
            data["flaggedWatched"] = 1 if watched else 0
            if watched:
                data["lastWatched"] = w.stremio_time(wanted[(None, None)])
            return result, [content]
        series = w.bitfield_series(data.get("watched")) or w.canonical_id(result)
        ids = lists(series)
        if not ids:
            raise UserError(
                "No episode list available for that series: Stremio requires the episode order."
            )
        current = w.decode_bitfield(data.get("watched"), ids)
        if current is None:
            if data.get("watched"):
                raise UserError(
                    "Stremio's watched field does not match the current episode list; "
                    "refusing to modify it to avoid data loss."
                )
            current = set()
        positions = {w.split_video(video, series): video for video in ids}
        chosen = {positions[key]: ts for key, ts in wanted.items() if key in positions}
        updated = current | set(chosen) if watched else current - set(chosen)
        if updated == current:
            return row, []
        data["watched"] = w.encode_bitfield(updated, ids) if updated else ""
        if watched:
            data["lastWatched"] = w.stremio_time(max(chosen.values()))
        changed = sorted(w.split_video(video, series) for video in updated ^ current)
        return result, [f"{season}:{episode}" for season, episode in changed]

    @staticmethod
    def _nuvio_marked(
        value: dict, content: str, kind: str, title: str, wanted: dict, watched: bool
    ):
        result = copy.deepcopy(value)
        ids = set(value["ids"])
        raw = Counter(
            row["content_id"] for row in value["watched"] + value["progress"]
        ).most_common(1)
        stored_id = raw[0][0] if raw else content
        changed = []
        for (season, episode), ts in wanted.items():
            matches = [
                row
                for row in result["watched"]
                if row["content_id"] in ids
                and row["season"] == season
                and row["episode"] == episode
            ]
            label = content if season is None else f"{season}:{episode}"
            if watched and not matches:
                result["watched"].append(
                    {
                        "content_id": stored_id,
                        "content_type": "movie" if kind == "movie" else "series",
                        "title": title,
                        "season": season,
                        "episode": episode,
                        "watched_at": ts,
                    }
                )
                changed.append(label)
            elif not watched and matches:
                result["watched"] = [row for row in result["watched"] if row not in matches]
                changed.append(label)
        result["watched"].sort(
            key=lambda row: (row["content_id"], row["season"] or 0, row["episode"] or 0)
        )
        return result, sorted(
            changed, key=lambda label: [int(x) if x.isdigit() else 0 for x in label.split(":")]
        )

    @staticmethod
    def _trakt_marked(value: dict, wanted: dict, watched: bool):
        result = copy.deepcopy(value)
        changed = []
        for (season, episode), ts in wanted.items():
            matches = [
                row
                for row in result["history"]
                if row["season"] == season and row["episode"] == episode
            ]
            label = "movie" if season is None else f"{season}:{episode}"
            if watched and not matches:
                result["history"].append(
                    {"id": None, "season": season, "episode": episode, "watched_at": ts}
                )
                changed.append(label)
            elif not watched and matches:
                result["history"] = [row for row in result["history"] if row not in matches]
                changed.append(label)
        return result, changed

    def _watch_steps(
        self,
        state: State,
        targets: list[Target],
        names: dict,
        content: str,
        kind: str,
        title: str,
        meta: dict,
        wanted: dict,
        watched: bool,
        sources: list[str],
        skipped: list | None = None,
    ) -> list[dict]:
        """Steps per target. With skipped, a target that cannot be changed is reported, not fatal."""
        steps = []
        action = "mark" if watched else "unmark"
        for target in targets:
            if target.provider in sources and not (
                target.provider == "stremio" and target.profile is not None
            ):
                scope = f"watch/{content}"
                before = self.m.read_scope(state, target, scope)
                try:
                    if target.provider == "stremio":
                        after, changed = self._stremio_marked(
                            before,
                            content,
                            kind,
                            title,
                            meta,
                            wanted,
                            watched,
                            lambda series, target=target: self._episode_lists(
                                state, target, {(series, kind)}
                            ).get(series, ([], None))[0],
                        )
                    else:
                        after, changed = self._nuvio_marked(
                            before, content, kind, title, wanted, watched
                        )
                except UserError as error:
                    if skipped is None:
                        raise
                    skipped.append({"title": title, "target": target.ref, "reason": str(error)})
                    changed = []
                if changed:
                    steps.append(
                        self.m._step(
                            target,
                            scope,
                            before,
                            after,
                            watch_summary={
                                "person": names.get(target.ref),
                                "title": title,
                                "content": content,
                                action: changed,
                            },
                        )
                    )
            if "trakt" in sources and state.data["bindings"].get(target.ref, {}).get("trakt"):
                scope = f"trakt-watch/{content}"
                if any(
                    step["scope"] == scope
                    and step["watch_summary"].get("trakt_alias")
                    == state.data["bindings"][target.ref]["trakt"]
                    for step in steps
                ):
                    continue
                before = self.m.read_scope(state, target, scope)
                after, changed = self._trakt_marked(before, wanted, watched)
                if changed:
                    steps.append(
                        self.m._step(
                            target,
                            scope,
                            before,
                            after,
                            watch_summary={
                                "person": names.get(target.ref),
                                "title": title,
                                "content": content,
                                "trakt_alias": state.data["bindings"][target.ref]["trakt"],
                                action: changed,
                            },
                        )
                    )
        return steps

    def _check_sources(self, sources: list[str] | None) -> list[str]:
        chosen = list(sources or ["stremio", "nuvio"])
        if any(source not in SOURCES for source in chosen):
            raise UserError("Valid sources are stremio, nuvio, and trakt.")
        return chosen

    def plan_mark_watched(
        self,
        title: str,
        person: str | None = None,
        targets: list[str] | None = None,
        episodes: list[str] | None = None,
        watched: bool = True,
        watched_at: str | None = None,
        sources: list[str] | None = None,
    ) -> dict:
        chosen_sources = self._check_sources(sources)
        ts = w.now_ms()
        if watched_at:
            ts = w.parse_ts(watched_at)
            if ts is None or ts > w.now_ms() + 60_000:
                raise UserError("watched_at must be a past ISO date.")
        with self.m.store.open() as state:
            cache: dict = {}
            chosen, names = self._plan_targets(state, person, targets, cache)
            content, kind, name = self._find_content(names, title, state, chosen)
            meta = self._meta({content: kind}).get(content) or {}
            name = meta.get("name") or name
            wanted = {key: ts for key in self._episodes(content, kind, meta, episodes)}
            steps = self._watch_steps(
                state, chosen, names, content, kind, name, meta, wanted, watched, chosen_sources
            )
            if not steps:
                raise UserError("Nothing to change: it is already in that state.")
            plan = self.m._plan(state, steps)
        return plan | {"title": name, "content": content, "episodes": len(wanted)}

    def plan_clear_progress(
        self,
        title: str,
        person: str | None = None,
        targets: list[str] | None = None,
        episodes: list[str] | None = None,
        sources: list[str] | None = None,
    ) -> dict:
        chosen_sources = self._check_sources(sources)
        with self.m.store.open() as state:
            cache: dict = {}
            chosen, names = self._plan_targets(state, person, targets, cache)
            content, kind, name = self._find_content(names, title, state, chosen)
            meta = self._meta({content: kind}).get(content) or {}
            only = set(self._episodes(content, kind, meta, episodes)) if episodes else None
            steps = []
            for target in chosen:
                summary = {"person": names.get(target.ref), "title": name, "content": content}
                if target.provider in chosen_sources and not (
                    target.provider == "stremio" and target.profile is not None
                ):
                    scope = f"watch/{content}"
                    before = self.m.read_scope(state, target, scope)
                    after, cleared = before, []
                    if (
                        target.provider == "stremio"
                        and before
                        and (before.get("state") or {}).get("timeOffset")
                    ):
                        position = w.split_video(before["state"].get("video_id"), content)
                        if only is None or position in only or kind == "movie":
                            after = copy.deepcopy(before)
                            after["state"]["timeOffset"] = 0
                            cleared = [before["state"].get("video_id") or content]
                    elif target.provider == "nuvio" and before["progress"]:
                        keep = [
                            row
                            for row in before["progress"]
                            if only is not None and (row["season"], row["episode"]) not in only
                        ]
                        if len(keep) != len(before["progress"]):
                            after = copy.deepcopy(before) | {"progress": keep}
                            cleared = [
                                row["progress_key"] for row in before["progress"] if row not in keep
                            ]
                    if cleared:
                        steps.append(
                            self.m._step(
                                target,
                                scope,
                                before,
                                after,
                                watch_summary=summary | {"clear_progress": cleared},
                            )
                        )
                if "trakt" in chosen_sources and state.data["bindings"].get(target.ref, {}).get(
                    "trakt"
                ):
                    scope = f"trakt-watch/{content}"
                    before = self.m.read_scope(state, target, scope)
                    keep = [
                        row
                        for row in before["playback"]
                        if only is not None and (row["season"], row["episode"]) not in only
                    ]
                    if len(keep) != len(before["playback"]):
                        steps.append(
                            self.m._step(
                                target,
                                scope,
                                before,
                                copy.deepcopy(before) | {"playback": keep},
                                watch_summary=summary
                                | {
                                    "clear_progress": [
                                        row["id"] for row in before["playback"] if row not in keep
                                    ]
                                },
                            )
                        )
            if not steps:
                raise UserError("No in-progress playback to clear for that title.")
            return self.m._plan(state, steps) | {"title": name, "content": content}

    def plan_sync_watched(
        self,
        person: str,
        title: str | None = None,
        limit: int = 20,
        sources: list[str] | None = None,
        refresh: bool | None = None,
    ) -> dict:
        """Copy finished episodes and movies to the person's platforms that miss them."""
        chosen_sources = self._check_sources(sources)
        self._refresh(person, refresh)
        with self.m.store.open() as state:
            cache: dict = {}
            chosen, names = self._plan_targets(state, person, None, cache)
            completed = self._completed_by_source(names)
            if title:
                content, _, _ = self._find_content(names, title, state, chosen)
                contents = [content] if content in completed else []
            else:
                latest = Counter()
                for content, by_source in completed.items():
                    latest[content] = max(
                        (ts or 0 for bucket in by_source.values() for ts in bucket["ids"].values()),
                        default=0,
                    )
                contents = [content for content, _ in latest.most_common()]
            steps, skipped = [], []
            for content in contents:
                by_source = completed[content]
                union: dict[tuple, int] = {}
                for bucket in by_source.values():
                    for key, ts in bucket["ids"].items():
                        if ts and (key not in union or ts < union[key]):
                            union[key] = ts
                        union.setdefault(key, ts or w.now_ms())
                kind = next(iter(by_source.values()))["type"] or "movie"
                title_name = next(
                    (bucket["title"] for bucket in by_source.values() if bucket["title"]), content
                )
                meta = (
                    self._meta({content: kind}).get(content) or {}
                    if content.startswith("tt")
                    else {}
                )
                if kind != "movie":
                    known = {
                        (video.get("season"), video.get("episode"))
                        for video in meta.get("videos") or []
                    }
                    union = {
                        key: ts
                        for key, ts in union.items()
                        if key[0] and (not known or key in known)
                    }
                elif (None, None) not in union:
                    continue
                if not union:
                    continue
                found = self._watch_steps(
                    state,
                    chosen,
                    names,
                    content,
                    kind,
                    title_name,
                    meta,
                    union,
                    True,
                    chosen_sources,
                    skipped,
                )
                if found:
                    steps.extend(found)
                    if len({step["watch_summary"]["content"] for step in steps}) >= limit:
                        break
            if not steps:
                return {
                    "plan_id": None,
                    "changes": [],
                    "skipped": skipped,
                    "note": "Platforms already match.",
                }
            return self.m._plan(state, steps) | ({"skipped": skipped} if skipped else {})
