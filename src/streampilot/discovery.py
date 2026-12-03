"""Title search, libraries and watchlists, upcoming episodes and log maintenance."""

import copy
import os
import re
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import watch as w
from .providers import Target, as_rows
from .state import State, UserError

SEARCH_SOURCES = ("cinemeta", "tmdb", "kitsu", "trakt", "addons")
TITLE_RANK = {"tmdb": 0, "addons": 1, "cinemeta": 2, "trakt": 3, "kitsu": 4}
YEAR_SUFFIX = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")
TMDB_TYPED = re.compile(r"^tmdb:(movie|tv):(\d+)$")
FOLLOW_DAYS = 180
LIBRARY_SOURCES = ("stremio", "nuvio", "trakt")
NUVIO_LIBRARY_FIELDS = (
    "content_id",
    "content_type",
    "name",
    "poster",
    "poster_shape",
    "background",
    "logo",
    "description",
    "release_info",
    "imdb_rating",
    "genres",
    "addon_base_url",
    "added_at",
)


def normalized(text: str | None) -> str:
    plain = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", plain.casefold())


def year_of(value: Any) -> int | None:
    match = re.search(r"\d{4}", str(value or ""))
    return int(match[0]) if match else None


def tmdb_language(language: str | None = None) -> str:
    if language and language.strip():
        return language.strip()
    return os.environ.get("STREAMPILOT_LANGUAGE", "en-US").strip() or "en-US"


class Discovery:
    """Mixin for Activity. Uses its people, metadata, log and plan helpers."""

    # Search -----------------------------------------------------------------

    def _search(
        self,
        state: State | None,
        query: str,
        kind: str | None = None,
        year: int | None = None,
        sources: list[str] | None = None,
        target: Target | None = None,
        limit: int = 10,
        language: str | None = None,
    ) -> list[dict]:
        match = YEAR_SUFFIX.match(query)
        if match and year is None:
            query, year = match[1], int(match[2])
        query = query.strip()
        if not query:
            raise UserError("Enter a title to search for.")
        chosen = list(sources or ["cinemeta", "tmdb", "kitsu", "trakt"])
        if any(source not in SEARCH_SOURCES for source in chosen):
            raise UserError("Search sources must be cinemeta, tmdb, kitsu, trakt, or addons.")
        if target is not None and "addons" not in chosen:
            chosen.append("addons")
        kinds = ["movie", "series"] if kind is None else [kind]
        key = self._tmdb_key(state) if state is not None and "tmdb" in chosen else None
        trakt = next(
            (
                alias
                for alias, entry in (state.data["secrets"].items() if state else [])
                if entry["kind"] == "trakt"
            ),
            None,
        )
        jobs = []
        if "cinemeta" in chosen:
            jobs += [
                ("cinemeta", lambda kind=item: self._from_cinemeta(kind, query)) for item in kinds
            ]
        if "tmdb" in chosen and key:
            lang = tmdb_language(language)
            jobs.append(("tmdb", lambda: self._from_tmdb(key, query, lang)))
        if "kitsu" in chosen:
            jobs.append(("kitsu", lambda: self._from_kitsu(query)))
        if "trakt" in chosen and trakt:
            jobs.append(("trakt", lambda: self._from_trakt(state, trakt, query)))
        if "addons" in chosen and target is not None and state is not None:
            jobs.append(("addons", lambda: self._from_addons(state, target, query, kinds)))
        found: list[dict] = []
        errors: list[str] = []
        with ThreadPoolExecutor(6) as pool:
            futures = [(source, pool.submit(job)) for source, job in jobs]
            for source, future in futures:
                try:
                    found.extend(row | {"source": source} for row in future.result())
                except UserError:
                    if source not in errors:
                        errors.append(source)
        if key:
            self._map_tmdb(key, [row for row in found if row["id"].startswith("tmdb:")][:12])
        merged = self._merge_results(found, kind)
        wanted = normalized(query)
        for row in merged:
            exact = wanted in {normalized(row["title"]), normalized(row.get("original_title"))}
            row["_score"] = (
                3 * exact
                + 2 * (year is not None and row.get("year") == year)
                + len(row["sources"])
                - 3 * (year is not None and row.get("year") not in {None, year})
            )
        merged.sort(key=lambda row: -row["_score"])
        for row in merged:
            row["exact"] = row.pop("_score") >= 3 and wanted in {
                normalized(row["title"]),
                normalized(row.get("original_title")),
            }
        self._search_errors = errors
        return merged[:limit]

    def _from_cinemeta(self, kind: str, query: str) -> list[dict]:
        return [
            {
                "id": row["id"],
                "title": row.get("name"),
                "year": year_of(row.get("releaseInfo") or row.get("year")),
                "type": "series" if kind == "series" else "movie",
            }
            for row in self.api.cinemeta_search(kind, query)[:8]
        ]

    def _from_tmdb(self, key: str, query: str, language: str | None = None) -> list[dict]:
        data = (
            self.api.tmdb(key, "search/multi", query=query, language=tmdb_language(language)) or {}
        )
        rows = []
        for row in (data.get("results") or [])[:10]:
            media = row.get("media_type")
            if media not in {"movie", "tv"}:
                continue
            rows.append(
                {
                    "id": f"tmdb:{row['id']}",
                    "tmdb_type": media,
                    "title": row.get("title") or row.get("name"),
                    "original_title": row.get("original_title") or row.get("original_name"),
                    "year": year_of(row.get("release_date") or row.get("first_air_date")),
                    "type": "series" if media == "tv" else "movie",
                }
            )
        return rows

    def _from_kitsu(self, query: str) -> list[dict]:
        rows = []
        for row in self.api.kitsu_search(query):
            attributes = row.get("attributes") or {}
            titles = attributes.get("titles") or {}
            rows.append(
                {
                    "id": f"kitsu:{row['id']}",
                    "title": attributes.get("canonicalTitle"),
                    "original_title": titles.get("ja_jp") or titles.get("en"),
                    "year": year_of(attributes.get("startDate")),
                    "type": "movie" if attributes.get("subtype") == "movie" else "series",
                    "anime": True,
                }
            )
        return rows

    def _from_trakt(self, state: State, alias: str, query: str) -> list[dict]:
        rows = []
        data = self._trakt(state, alias, "GET", "search/movie,show", params={"query": query})
        for row in as_rows(data, "Trakt")[:10]:
            kind = row.get("type")
            item = row.get(kind) if kind in {"movie", "show"} else None
            if not isinstance(item, dict):
                continue
            ids = item.get("ids") or {}
            rows.append(
                {
                    "id": ids.get("imdb") or f"trakt:{ids.get('trakt')}",
                    "title": item.get("title"),
                    "year": item.get("year"),
                    "type": "series" if kind == "show" else "movie",
                }
            )
        return rows

    def _from_addons(self, state: State, target: Target, query: str, kinds: list[str]):
        if target.provider != "stremio":
            raise UserError("Addon search requires a Stremio target.")
        rows = []
        catalogs = []
        for row in self.api.addons(state, target):
            manifest = row.get("manifest") or {}
            base = row["transportUrl"].rsplit("/manifest.json", 1)[0]
            for catalog in manifest.get("catalogs") or []:
                extras = [
                    extra.get("name") if isinstance(extra, dict) else extra
                    for extra in catalog.get("extra") or []
                ] + list(catalog.get("extraSupported") or [])
                if "search" in extras and catalog.get("type") in kinds:
                    catalogs.append((base, catalog["type"], catalog["id"]))
        for base, kind, catalog in catalogs[:6]:
            try:
                metas = self.api.addon_search(base, kind, catalog, query)
            except UserError:
                continue
            rows.extend(
                {
                    "id": meta["id"],
                    "title": meta.get("name"),
                    "year": year_of(meta.get("releaseInfo") or meta.get("year")),
                    "type": "series" if kind == "series" else "movie",
                }
                for meta in metas[:8]
            )
        return rows

    def _map_tmdb(self, key: str, rows: list[dict]) -> None:
        """IMDb ids for TMDB results, cached as aliases."""
        cached = self.log.metas(f"alias:{row['id']}" for row in rows)
        missing = [row for row in rows if f"alias:{row['id']}" not in cached]

        def lookup(row: dict) -> tuple[str, str]:
            try:
                data = self.api.tmdb(key, f"{row['tmdb_type']}/{row['id'][5:]}/external_ids")
            except UserError:
                return row["id"], ""
            imdb = (data or {}).get("imdb_id") or ""
            return row["id"], imdb if imdb.startswith("tt") else ""

        fresh = {}
        if missing:
            with ThreadPoolExecutor(6) as pool:
                for raw, imdb in pool.map(lookup, missing):
                    fresh[f"alias:{raw}"] = imdb
            self.log.put_meta(fresh)
        mapping = {key.removeprefix("alias:"): value for key, value in (cached | fresh).items()}
        for row in rows:
            if mapping.get(row["id"]):
                row["imdb"] = mapping[row["id"]]

    @staticmethod
    def _merge_results(found: list[dict], kind: str | None) -> list[dict]:
        merged: dict[str, dict] = {}
        for row in found:
            if kind and row["type"] != kind:
                continue
            canonical = row.get("imdb") or row["id"]
            if canonical.startswith("tmdb:") and "tmdb_type" in row:
                canonical = f"tmdb:{row['tmdb_type']}:{row['id'][5:]}"
            entry = merged.setdefault(
                canonical,
                {
                    "id": canonical,
                    "title": row["title"],
                    "year": row.get("year"),
                    "type": row["type"],
                    "ids": {},
                    "sources": [],
                    "_rank": 9,
                },
            )
            rank = TITLE_RANK.get(row["source"], 5)
            if row.get("title") and rank < entry["_rank"]:
                entry["title"], entry["_rank"] = row["title"], rank
            if row.get("original_title") and row["original_title"] != entry["title"]:
                entry.setdefault("original_title", row["original_title"])
            entry["year"] = entry["year"] or row.get("year")
            entry["ids"][row["source"]] = row["id"]
            if row.get("anime"):
                entry["anime"] = True
            if row["source"] not in entry["sources"]:
                entry["sources"].append(row["source"])
        for entry in merged.values():
            entry.pop("_rank")
        return list(merged.values())

    def search_title(
        self,
        query: str,
        kind: str | None = None,
        year: int | None = None,
        sources: list[str] | None = None,
        target: str | None = None,
        limit: int = 10,
        language: str | None = None,
    ) -> dict:
        with self.m.store.open() as state:
            cache: dict = {}
            resolved = self.m._target(state, target, cache) if target else None
            results = self._search(state, query, kind, year, sources, resolved, limit, language)
            people = self._people(state, cache)
        mapping = {t.ref: item["name"] for item in people if item["name"] for t in item["targets"]}
        seen = defaultdict(set)
        for event in self._events(mapping.keys()):
            seen[event["content"]].add(mapping[event["target"]])
        for row in results:
            people_seen = set().union(
                *(seen.get(value, set()) for value in [row["id"], *row["ids"].values()])
            )
            if people_seen:
                row["seen_by"] = sorted(people_seen)
        return {
            "query": query,
            "results": results,
            **({"unavailable_sources": self._search_errors} if self._search_errors else {}),
            "note": "Pass the id field to mark, library, or progress tools.",
        }

    def _resolve_tmdb(
        self, state: State | None, content: str, language: str | None = None
    ) -> tuple[str, str, str]:
        """tmdb:ID or tmdb:movie|tv:ID → (content, type, title), preferring the IMDb id."""
        typed = TMDB_TYPED.match(content)
        number = typed[2] if typed else content.split(":")[1]
        kinds = [typed[1]] if typed else ["tv", "movie"]
        key = self._tmdb_key(state) if state is not None else None
        if key is None:
            return f"tmdb:{number}", "series" if kinds == ["tv"] else "movie", f"tmdb:{number}"
        found = []
        lang = tmdb_language(language)
        for media in kinds:
            data = self.api.tmdb(
                key, f"{media}/{number}", language=lang, append_to_response="external_ids"
            )
            if data and data.get("id"):
                found.append((media, data))
        if not found:
            raise UserError("TMDB does not have that id.")
        if len(found) > 1:
            raise UserError(
                f"tmdb:{number} exists as both a movie and a series: use tmdb:movie:{number} "
                f"or tmdb:tv:{number}."
            )
        media, data = found[0]
        imdb = (data.get("external_ids") or {}).get("imdb_id") or ""
        if imdb.startswith("tt"):
            self.log.put_meta({f"alias:tmdb:{number}": imdb})
        return (
            imdb if imdb.startswith("tt") else f"tmdb:{number}",
            "series" if media == "tv" else "movie",
            data.get("title") or data.get("name") or f"tmdb:{number}",
        )

    def _pick(self, state: State | None, query: str) -> tuple[str, str, str]:
        """Resolve a title nobody has watched through the search sources."""
        match = YEAR_SUFFIX.match(query)
        title, year = (match[1], int(match[2])) if match else (query, None)
        lang = tmdb_language()
        results = self._search(
            state, title, year=year, sources=["cinemeta", "tmdb", "kitsu"], language=lang
        )
        exact = [row for row in results if row["exact"]]
        if year is not None:
            exact = [row for row in exact if row.get("year") == year] or exact
        chosen = exact[0] if len(exact) == 1 else results[0] if len(results) == 1 else None
        if chosen is None:
            if not results:
                raise UserError("Title not found in watch history or catalogs.")
            options = "; ".join(
                f"{row['title']} ({row.get('year') or '?'}, {row['type']}) → {row['id']}"
                for row in results[:6]
            )
            raise UserError(f"Multiple matching titles: {options}. Use the id.")
        if chosen["id"].startswith("tmdb:"):
            return self._resolve_tmdb(state, chosen["id"], language=lang)
        return chosen["id"], chosen["type"], chosen["title"]

    # Library and watchlist --------------------------------------------------

    def _library_entries(self, state: State, people: list[dict]) -> tuple[list[dict], list]:
        aliases = self.log.aliases()
        entries: dict[tuple[str, str], dict] = {}
        errors = []

        def add(person: str, content: str, source: str, title: str | None, kind: str, added):
            entry = entries.setdefault(
                (person, content),
                {
                    "person": person,
                    "title": title or content,
                    "content": content,
                    "type": kind,
                    "added": added,
                    "in": [],
                },
            )
            if source == "stremio" and title:
                entry["title"] = title
            if added and (not entry["added"] or added < entry["added"]):
                entry["added"] = added
            if source not in entry["in"]:
                entry["in"].append(source)

        for item in people:
            for target in item["targets"]:
                try:
                    if target.provider == "stremio":
                        for row in self.api.stremio_library(state, target):
                            if row.get("removed") or row.get("type") not in w.WATCH_TYPES:
                                continue
                            add(
                                item["name"],
                                w.canonical_id(row),
                                "stremio",
                                w.clean_title(row.get("name")),
                                row["type"],
                                w.parse_ts(row.get("_ctime")),
                            )
                    else:
                        for row in self.api.nuvio_library(state, target):
                            raw = row.get("content_id")
                            if not raw:
                                continue
                            add(
                                item["name"],
                                aliases.get(raw, raw),
                                "nuvio",
                                row.get("name"),
                                kind_of_library(row.get("content_type")),
                                w.parse_ts(row.get("added_at")),
                            )
                except UserError as error:
                    errors.append({"target": target.ref, "error": str(error)})
            for alias in item["trakt"]:
                try:
                    data = self._trakt(state, alias, "GET", "sync/watchlist")
                except UserError as error:
                    errors.append({"trakt": alias, "error": str(error)})
                    continue
                for row in as_rows(data, "Trakt"):
                    kind = row.get("type")
                    media = row.get(kind) if kind in {"movie", "show"} else None
                    if not isinstance(media, dict):
                        continue
                    ids = media.get("ids") or {}
                    add(
                        item["name"],
                        ids.get("imdb") or f"trakt:{ids.get('trakt')}",
                        "trakt",
                        media.get("title"),
                        "series" if kind == "show" else "movie",
                        w.parse_ts(row.get("listed_at")),
                    )
        return list(entries.values()), errors

    def library(
        self,
        person: str | None = None,
        kind: str | None = None,
        title: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        with self.m.store.open() as state:
            people = self._select(self._people(state, {}), person)
            entries, errors = self._library_entries(state, people)
        names = self._names(
            {entry["content"] for entry in entries if entry["title"] == entry["content"]}
        )
        for entry in entries:
            entry["title"] = names.get(entry["content"], entry["title"])
        if kind:
            entries = [
                entry for entry in entries if (entry["type"] == "movie") == (kind == "movie")
            ]
        if title:
            needle = normalized(title)
            entries = [entry for entry in entries if needle in normalized(entry["title"])]
        entries.sort(key=lambda entry: -(entry["added"] or 0))
        counts = defaultdict(int)
        for entry in entries:
            for source in entry["in"]:
                counts[source] += 1
        for entry in entries:
            entry["added"] = w.iso(entry["added"])
            entry["in"].sort()
        return {
            "people": [item["name"] for item in people],
            "total": len(entries),
            "by_source": dict(counts),
            "items": entries[offset : offset + limit],
            **({"errors": errors} if errors else {}),
        }

    def _nuvio_library_read(self, state: State, target: Target, content: str) -> dict:
        rows = self.api.nuvio_library(state, target)
        aliases = self.log.aliases()
        ids = sorted(
            {content}
            | {
                row["content_id"]
                for row in rows
                if row.get("content_id")
                and aliases.get(row["content_id"], row["content_id"]) == content
            }
        )
        return {
            "ids": ids,
            "items": sorted(
                (
                    {field: row.get(field) for field in NUVIO_LIBRARY_FIELDS}
                    for row in rows
                    if row.get("content_id") in set(ids)
                ),
                key=lambda row: (row["content_id"], row["content_type"] or ""),
            ),
        }

    def _nuvio_library_write(self, state: State, target: Target, content: str, desired) -> None:
        actual = self._nuvio_library_read(state, target, content)

        def key(row: dict) -> tuple:
            return row["content_id"], row.get("content_type") or ""

        have = {key(row): row for row in actual["items"]}
        want = {key(row): row for row in (desired or {}).get("items", [])}
        removed = [item for item in have if item not in want]
        if any(not content_type for _, content_type in removed):
            raise UserError(
                "Nuvio saved this title without a type and its API cannot delete it; remove it from the app."
            )
        if removed:
            self.api.nuvio_rpc(
                state,
                target,
                "sync_delete_library_items",
                p_keys=[{"content_id": raw, "content_type": kind} for raw, kind in removed],
            )
        added = [row for item, row in want.items() if have.get(item) != row]
        if added:
            self.api.nuvio_rpc(state, target, "sync_push_library_items", p_items=added)

    def _trakt_watchlist_read(self, state: State, target: Target, content: str) -> dict:
        alias = self._trakt_alias(state, target)
        trakt_id, kind = self._trakt_lookup(state, alias, content)
        plural = "shows" if kind == "show" else "movies"
        rows = as_rows(self._trakt(state, alias, "GET", f"sync/watchlist/{plural}"), "Trakt")
        listed = any(
            ((row.get(kind) or {}).get("ids") or {}).get("trakt") == trakt_id for row in rows
        )
        return {"trakt_id": trakt_id, "type": kind, "listed": listed}

    def _trakt_watchlist_write(self, state: State, target: Target, content: str, desired) -> None:
        alias = self._trakt_alias(state, target)
        actual = self._trakt_watchlist_read(state, target, content)
        if actual["listed"] == desired["listed"]:
            return
        plural = "shows" if actual["type"] == "show" else "movies"
        path = "sync/watchlist" if desired["listed"] else "sync/watchlist/remove"
        self._trakt(
            state, alias, "POST", path, body={plural: [{"ids": {"trakt": actual["trakt_id"]}}]}
        )

    def _library_item(
        self, content: str, kind: str, title: str, meta: dict, stored_id: str
    ) -> dict:
        return {
            "content_id": stored_id,
            "content_type": "movie" if kind == "movie" else "series",
            "name": title,
            "poster": meta.get("poster"),
            "poster_shape": "POSTER",
            "background": meta.get("background"),
            "logo": meta.get("logo"),
            "description": meta.get("description"),
            "release_info": str(meta.get("year") or ""),
            "imdb_rating": meta.get("imdb_rating"),
            "genres": meta.get("genres") or [],
            "addon_base_url": None,
            "added_at": w.now_ms(),
        }

    def plan_library(
        self,
        title: str,
        action: str = "add",
        person: str | None = None,
        targets: list[str] | None = None,
        sources: list[str] | None = None,
    ) -> dict:
        if action not in {"add", "remove"}:
            raise UserError("Action must be add or remove.")
        chosen_sources = list(sources or ["stremio", "nuvio"])
        if any(source not in LIBRARY_SOURCES for source in chosen_sources):
            raise UserError("Valid sources are stremio, nuvio, and trakt.")
        adding = action == "add"
        with self.m.store.open() as state:
            cache: dict = {}
            chosen, names = self._plan_targets(state, person, targets, cache)
            content, kind, name = self._find_content(names, title, state, chosen)
            meta = self._meta({content: kind}).get(content) or {}
            name = w.clean_title(name) if name != content else meta.get("name") or name
            steps = []
            for target in chosen:
                summary = {"person": names.get(target.ref), "title": name, "content": content}
                label = {"library": action}
                if target.provider in chosen_sources and not (
                    target.provider == "stremio" and target.profile is not None
                ):
                    scope = f"library/{content}"
                    before = self.m.read_scope(state, target, scope)
                    after = before
                    if target.provider == "stremio":
                        listed = before is not None and not before.get("removed")
                        if listed != adding and (before is not None or adding):
                            after = (
                                copy.deepcopy(before)
                                if before
                                else self._new_stremio_row(content, kind, name, meta, w.now_ms())
                            )
                            after["removed"] = not adding
                            after["temp"] = False
                            if before is None:
                                after["state"]["lastWatched"] = None
                    else:
                        if adding and not before["items"]:
                            stored = next((raw for raw in before["ids"] if raw != content), content)
                            after = {
                                "ids": before["ids"],
                                "items": [self._library_item(content, kind, name, meta, stored)],
                            }
                        elif not adding and before["items"]:
                            if any(not row.get("content_type") for row in before["items"]):
                                raise UserError(
                                    "Nuvio saved this title without a type and its API cannot delete it; "
                                    "remove it from the app."
                                )
                            after = {"ids": before["ids"], "items": []}
                    if after != before:
                        steps.append(
                            self.m._step(
                                target, scope, before, after, watch_summary=summary | label
                            )
                        )
                alias = state.data["bindings"].get(target.ref, {}).get("trakt")
                if "trakt" in chosen_sources and alias:
                    scope = f"trakt-watchlist/{content}"
                    if any(
                        step["scope"] == scope and step["watch_summary"].get("trakt_alias") == alias
                        for step in steps
                    ):
                        continue
                    before = self.m.read_scope(state, target, scope)
                    if before["listed"] != adding:
                        steps.append(
                            self.m._step(
                                target,
                                scope,
                                before,
                                before | {"listed": adding},
                                watch_summary=summary | {"trakt_alias": alias, "watchlist": action},
                            )
                        )
            if not steps:
                raise UserError("Nothing to change: it is already in that state.")
            return self.m._plan(state, steps) | {"title": name, "content": content}

    def plan_sync_library(
        self,
        person: str,
        title: str | None = None,
        limit: int = 50,
        sources: list[str] | None = None,
    ) -> dict:
        """Copy library / watchlist titles to the person's platforms that miss them (never removes)."""
        from .manager import OVERLAY

        chosen_sources = list(sources or ["stremio", "nuvio"])
        if any(source not in LIBRARY_SOURCES for source in chosen_sources):
            raise UserError("Valid sources are stremio, nuvio, and trakt.")
        overlay = OVERLAY.get() or {}
        with self.m.store.open() as state:
            cache: dict = {}
            people = self._select(self._people(state, cache), person)
            if len(people) != 1:
                raise UserError("Specify a single person.")
            selected = people[0]
            chosen = list(selected["targets"])
            names = {target.ref: selected["name"] for target in chosen}
            aliases = self.log.aliases()
            # Pre-fetch each target's library once so syncing many titles stays fast.
            stremio_rows: dict[str, dict[str, dict]] = {}
            nuvio_rows: dict[str, list[dict]] = {}
            entries, read_errors = self._library_entries(state, [selected])
            for target in chosen:
                try:
                    if target.provider == "stremio" and target.profile is None:
                        by_id: dict[str, dict] = {}
                        for row in self.api.stremio_library(state, target):
                            cid = w.canonical_id(row)
                            if cid not in by_id or (
                                bool(by_id[cid].get("removed")) and not row.get("removed")
                            ):
                                by_id[cid] = row
                        stremio_rows[target.ref] = by_id
                    elif target.provider == "nuvio":
                        nuvio_rows[target.ref] = self.api.nuvio_library(state, target)
                except UserError:
                    continue
            if title:
                content, _, _ = self._find_content(names, title, state, chosen)
                entries = [entry for entry in entries if entry["content"] == content]
            entries.sort(key=lambda entry: -(entry["added"] or 0))
            metas = self._meta({entry["content"]: entry["type"] for entry in entries[: limit * 2]})
            steps, skipped = [], []
            synced_contents: set[str] = set()
            for entry in entries:
                content = entry["content"]
                kind = entry["type"]
                meta = metas.get(content) or {}
                name = (
                    w.clean_title(entry["title"])
                    if entry["title"] and entry["title"] != content
                    else meta.get("name") or content
                )
                entry_steps = []
                for target in chosen:
                    summary = {"person": selected["name"], "title": name, "content": content}
                    if target.provider in chosen_sources and not (
                        target.provider == "stremio" and target.profile is not None
                    ):
                        scope = f"library/{content}"
                        has_overlay = (target.ref, scope) in overlay or (
                            target.provider == "stremio"
                            and (target.ref, f"watch/{content}") in overlay
                        )
                        if has_overlay:
                            before = self.m.read_scope(state, target, scope)
                        elif target.provider == "stremio":
                            if target.ref not in stremio_rows:
                                continue
                            before = stremio_rows[target.ref].get(content)
                        else:
                            if target.ref not in nuvio_rows:
                                continue
                            rows = nuvio_rows[target.ref]
                            ids = sorted(
                                {content}
                                | {
                                    row["content_id"]
                                    for row in rows
                                    if row.get("content_id")
                                    and aliases.get(row["content_id"], row["content_id"]) == content
                                }
                            )
                            before = {
                                "ids": ids,
                                "items": sorted(
                                    (
                                        {field: row.get(field) for field in NUVIO_LIBRARY_FIELDS}
                                        for row in rows
                                        if row.get("content_id") in set(ids)
                                    ),
                                    key=lambda row: (row["content_id"], row["content_type"] or ""),
                                ),
                            }
                        after = before
                        if target.provider == "stremio":
                            listed = before is not None and not before.get("removed")
                            if not listed:
                                after = (
                                    copy.deepcopy(before)
                                    if before
                                    else self._new_stremio_row(
                                        content, kind, name, meta, w.now_ms()
                                    )
                                )
                                after["removed"] = False
                                after["temp"] = False
                                if before is None:
                                    after["state"]["lastWatched"] = None
                        elif not before["items"]:
                            stored = next((raw for raw in before["ids"] if raw != content), content)
                            after = {
                                "ids": before["ids"],
                                "items": [self._library_item(content, kind, name, meta, stored)],
                            }
                        if after != before:
                            entry_steps.append(
                                self.m._step(
                                    target,
                                    scope,
                                    before,
                                    after,
                                    watch_summary=summary | {"library": "add"},
                                )
                            )
                    alias = state.data["bindings"].get(target.ref, {}).get("trakt")
                    if "trakt" in chosen_sources and alias:
                        scope = f"trakt-watchlist/{content}"
                        if any(
                            step["scope"] == scope
                            and step["watch_summary"].get("trakt_alias") == alias
                            for step in (*steps, *entry_steps)
                        ):
                            continue
                        if "trakt" in entry["in"] and (target.ref, scope) not in overlay:
                            continue
                        try:
                            before = self.m.read_scope(state, target, scope)
                        except UserError as error:
                            skipped.append(
                                {"title": name, "target": f"trakt/{alias}", "reason": str(error)}
                            )
                            continue
                        if not before["listed"]:
                            entry_steps.append(
                                self.m._step(
                                    target,
                                    scope,
                                    before,
                                    before | {"listed": True},
                                    watch_summary=summary
                                    | {"trakt_alias": alias, "watchlist": "add"},
                                )
                            )
                if entry_steps:
                    steps.extend(entry_steps)
                    synced_contents.add(content)
                    if len(synced_contents) >= limit:
                        break
            if not steps:
                return {
                    "plan_id": None,
                    "changes": [],
                    **({"skipped": skipped} if skipped else {}),
                    **({"errors": read_errors} if read_errors else {}),
                    "note": "Libraries already match.",
                }
            return self.m._plan(state, steps) | (
                {"titles": len(synced_contents)}
                | ({"skipped": skipped} if skipped else {})
                | ({"errors": read_errors} if read_errors else {})
            )

    # Upcoming episodes ------------------------------------------------------

    def upcoming(
        self,
        person: str | None = None,
        days: int = 14,
        recent_days: int = 7,
        refresh: bool | None = None,
    ) -> dict:
        people, mapping, errors = self._refresh(person, refresh)
        now = w.now_ms()
        rows = self._sessions(mapping)
        followed: dict[str, set] = defaultdict(set)
        titles: dict[str, str] = {}
        done: dict[tuple[str, str], set] = defaultdict(set)
        for row in rows:
            if row["type"] not in w.SERIES_TYPES:
                continue
            titles.setdefault(row["content"], row["title"])
            if row["completed"]:
                done[(row["person"], row["content"])].add((row["season"], row["episode"]))
            if row["ts"] and not row["backfill"] and now - row["ts"] <= FOLLOW_DAYS * 86_400_000:
                followed[row["content"]].add(row["person"])
        with self.m.store.open() as state:
            entries, library_errors = self._library_entries(state, people)
            for entry in entries:
                if entry["type"] in w.SERIES_TYPES:
                    followed[entry["content"]].add(entry["person"])
                    titles.setdefault(entry["content"], entry["title"])
            metas = self._meta({content: "series" for content in followed}, max_age=86400)
            stremio = next(
                (t for item in people for t in item["targets"] if t.provider == "stremio"), None
            )
            for content in followed:
                if content not in metas and stremio is not None and not content.startswith("tt"):
                    found = self._addon_meta(state, stremio, content, "series")
                    if found:
                        metas[content] = found
        excluded = self._exclusion_map()
        start, end = now - recent_days * 86_400_000, now + days * 86_400_000
        episodes: dict[tuple, dict] = {}
        returning = []
        for content, persons in followed.items():
            meta = metas.get(content)
            if not meta:
                continue
            persons = {name for name in persons if not self._is_excluded(excluded, name, content)}
            if not persons:
                continue
            later = None
            for video in w.sorted_videos(meta.get("videos") or []):
                released = w.parse_ts(video.get("released"))
                if not released or (video.get("season") or 0) < 1:
                    continue
                if released > end:
                    later = later or (released, video)
                    continue
                if released < start:
                    continue
                position = (video.get("season"), video.get("episode"))
                waiting = sorted(
                    name
                    for name in persons
                    if not self._is_excluded(excluded, name, content, position)
                    and (released > now or position not in done[(name, content)])
                )
                if not waiting:
                    continue
                episodes[(content, *position)] = {
                    "date": w.iso(released)[:10],
                    "title": titles.get(content) or meta.get("name"),
                    "content": content,
                    "season": position[0],
                    "episode": position[1],
                    "episode_title": video.get("title"),
                    "status": "upcoming" if released > now else "unwatched",
                    "people": waiting,
                    "_ts": released,
                }
            if later and not any(key[0] == content for key in episodes):
                returning.append(
                    {
                        "title": titles.get(content) or meta.get("name"),
                        "content": content,
                        "next": f"{later[1]['season']}x{later[1]['episode']:02d}",
                        "date": w.iso(later[0])[:10],
                        "people": sorted(persons),
                    }
                )
        ordered = sorted(episodes.values(), key=lambda row: row["_ts"])
        for row in ordered:
            row.pop("_ts")
        returning.sort(key=lambda row: row["date"])
        return {
            "people": [item["name"] for item in people],
            "window": {"from": w.iso(start)[:10], "to": w.iso(end)[:10]},
            "episodes": ordered,
            "returning_later": returning[:20],
            "followed_series": len(followed),
            **({"sync_errors": errors} if errors else {}),
            **({"library_errors": library_errors} if library_errors else {}),
        }

    # Log maintenance --------------------------------------------------------

    def rebuild(
        self,
        person: str | None = None,
        keep_real_plays: bool = True,
        refresh_metadata: bool = False,
    ) -> dict:
        with self.m.store.open() as state:
            people = self._select(self._people(state, {}), person)
        refs = [target.ref for item in people for target in item["targets"]]
        removed, kept = self.log.reset(refs, keep_real_plays)
        cleared = (
            self.log.clear_meta(("cinemeta:", "addonmeta:", "trakt:")) if refresh_metadata else 0
        )
        result = self.sync(person)
        return {
            "removed_events": removed,
            "kept_real_plays": kept,
            "metadata_cleared": cleared,
            **(
                {
                    "warning": "Accumulated real Stremio watch minutes were also deleted; "
                    "only estimates from current state remain."
                }
                if not keep_real_plays
                else {}
            ),
            **result,
        }

    # Exclusions -------------------------------------------------------------

    def _exclusion_map(self) -> dict[tuple[str, str], set | None]:
        return {
            (row["person"], row["content"]): (
                None if row["episodes"] is None else {tuple(item) for item in row["episodes"]}
            )
            for row in self.log.exclusions()
        }

    @staticmethod
    def _is_excluded(
        excluded: dict, person: str, content: str, position: tuple | None = None
    ) -> bool:
        for key in ((person, content), ("*", content)):
            if key in excluded:
                episodes = excluded[key]
                if episodes is None or (position is not None and position in episodes):
                    return True
        return False

    def exclude(
        self,
        title: str,
        person: str,
        episodes: list[str] | None = None,
        note: str | None = None,
    ) -> dict:
        with self.m.store.open() as state:
            people = self._people(state, {})
            if person.casefold().strip() in {"*", "all", "todos", "todas"}:
                selected_name = "*"
                chosen_targets = [t for item in people if item["name"] for t in item["targets"]]
                mapping = {
                    t.ref: item["name"] for item in people if item["name"] for t in item["targets"]
                }
            else:
                selected = self._select(people, person)[0]
                selected_name = selected["name"]
                chosen_targets = list(selected["targets"])
                mapping = {t.ref: selected_name for t in chosen_targets}
            content, kind, name = self._find_content(mapping, title, state, chosen_targets)
        positions = None
        if episodes:
            meta = self._meta({content: kind}).get(content) or {}
            positions = [list(item) for item in self._episodes(content, kind, meta, episodes)]
        self.log.put_exclusion(selected_name, content, positions, name, (note or "").strip()[:200])
        return {
            "person": selected_name,
            "title": name,
            "content": content,
            "episodes": [f"{s}:{e}" for s, e in positions] if positions else "all",
            "note": "Excluded from history, stats, comparisons, and continue watching. "
            "Does not change anything in Stremio, Nuvio, or Trakt.",
        }

    def include(self, title: str, person: str) -> dict:
        rows = self.log.exclusions()
        needle = normalized(title)
        wanted = (
            "*"
            if person.casefold().strip() in {"*", "all", "todos", "todas"}
            else person.casefold().strip()
        )
        matches = [
            row
            for row in rows
            if row["person"].casefold() == wanted
            and (row["content"] == title or needle in normalized(row["title"]))
        ]
        if not matches:
            raise UserError("No matching exclusion found. Check watch_exclusions.")
        if len(matches) > 1:
            raise UserError("Multiple exclusions match; use the title id.")
        self.log.delete_exclusion(matches[0]["person"], matches[0]["content"])
        return {"restored": matches[0]["title"], "person": matches[0]["person"]}

    def exclusions(self) -> dict:
        return {
            "exclusions": [
                {
                    "person": row["person"],
                    "title": row["title"],
                    "content": row["content"],
                    "episodes": [f"{s}:{e}" for s, e in row["episodes"]]
                    if row["episodes"]
                    else "all",
                    **({"note": row["note"]} if row["note"] else {}),
                    "created": w.iso(row["created"] * 1000),
                }
                for row in self.log.exclusions()
            ]
        }


def kind_of_library(value: Any) -> str:
    return (
        "movie" if value == "movie" else "series" if value in {"series", "anime", "tv"} else "movie"
    )
