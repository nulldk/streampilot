"""Community Reddit search, curated Stremio/Nuvio guides, and TMDB similar-title recommendations."""

import html
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .discovery import tmdb_language, year_of
from .providers import RemoteError
from .state import UserError

if TYPE_CHECKING:
    from .manager import Manager

PULLPUSH = "https://api.pullpush.io/reddit/search"
VIREN_SITEMAP = "https://guides.viren070.me/sitemap.xml"

SETUP_SUBREDDITS = (
    "StremioAddons",
    "Stremio",
    "Nuvio",
    "RealDebrid",
    "TorBoxApp",
    "Easynews",
)
MEDIA_SUBREDDITS = (
    "MovieSuggestions",
    "televisionsuggestions",
    "Animesuggest",
    "ifyoulikeblank",
)
SUBREDDIT_RE = re.compile(r"^[A-Za-z0-9_]{2,30}$")
POST_ID_RE = re.compile(r"(?:comments/|t3_)?([a-z0-9]{5,10})(?:/|$)", re.IGNORECASE)

CURATED_GUIDES: tuple[dict[str, Any], ...] = (
    {
        "title": "AIOStreams README & Configuration Guide",
        "url": "https://raw.githubusercontent.com/Viren070/AIOStreams/main/README.md",
        "source": "github/Viren070/AIOStreams",
        "tags": ["stremio", "addons", "aiostreams", "debrid", "usenet", "filtering", "sorting"],
    },
    {
        "title": "Nuvio TV Documentation & Overview",
        "url": "https://raw.githubusercontent.com/NuvioMedia/NuvioTV/dev/README.md",
        "source": "github/NuvioMedia/NuvioTV",
        "tags": ["nuvio", "tv", "android", "profiles", "sync", "addons", "plugins"],
    },
    {
        "title": "Nuvio TV Smart Documentation",
        "url": "https://raw.githubusercontent.com/NuvioMedia/NuvioTVSmart/main/README.md",
        "source": "github/NuvioMedia/NuvioTVSmart",
        "tags": ["nuvio", "smart", "webos", "tizen", "tv", "sync"],
    },
    {
        "title": "AIOManager Documentation & Backup Guide",
        "url": "https://raw.githubusercontent.com/Sonicx161/AIOManager/main/README.md",
        "source": "github/Sonicx161/AIOManager",
        "tags": ["stremio", "nuvio", "aiomanager", "backup", "addons", "management"],
    },
)

ALLOWED_GUIDE_PREFIXES = (
    "https://guides.viren070.me/",
    "https://raw.githubusercontent.com/Viren070/",
    "https://raw.githubusercontent.com/NuvioMedia/",
    "https://raw.githubusercontent.com/Sonicx161/",
    "https://raw.githubusercontent.com/Stremio/",
)

PERIOD_SECONDS = {
    "month": 30 * 86400,
    "year": 365 * 86400,
    "all": None,
}
GUIDE_INDEX_TTL = 24 * 3600


class _ArticleExtractor(HTMLParser):
    """Lightweight HTML-to-plain-text extractor focused on <article>/<main> content."""

    SKIP_TAGS = frozenset({"script", "style", "noscript", "nav", "footer", "svg", "button"})
    BLOCK_TAGS = frozenset(
        {"p", "div", "section", "article", "li", "tr", "br", "hr", "pre", "blockquote"}
    )
    HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag in self.HEADING_TAGS:
            level = int(tag[1])
            self.chunks.append(f"\n\n{'#' * level} ")
        elif tag == "li":
            self.chunks.append("\n- ")
        elif tag in self.BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
            return
        if not self.skip_depth and tag in (self.HEADING_TAGS | {"p", "pre", "blockquote"}):
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.chunks.append(data)

    def text(self) -> str:
        raw = html.unescape("".join(self.chunks))
        raw = re.sub(r"[ \t]+\n", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def _html_to_text(body: str) -> str:
    match = re.search(r"<article[^>]*>(.*?)</article>", body, re.S | re.I) or re.search(
        r"<main[^>]*>(.*?)</main>", body, re.S | re.I
    )
    fragment = match.group(1) if match else body
    parser = _ArticleExtractor()
    parser.feed(fragment)
    return parser.text()


def _utc_date(ts: Any) -> str | None:
    if isinstance(ts, int | float) and ts > 0:
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
    return None


def _clean_excerpt(text: str | None, max_len: int = 320) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if cleaned.lower() in {"[removed]", "[deleted]"}:
        return ""
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _slug_title(url: str) -> str:
    path = urlsplit(url).path.strip("/")
    if not path:
        return "Home"
    parts = [part.replace("-", " ").replace("_", " ").title() for part in path.split("/")]
    return " / ".join(parts)


class Advisor:
    """Read-only community forum search, curated guide reader, and similar-title discovery."""

    def __init__(self, manager: "Manager"):
        self.m = manager
        self._guide_index: tuple[float, list[dict[str, Any]]] | None = None

    @property
    def api(self):
        return self.m.api

    def _get_text(self, label: str, url: str) -> str:
        try:
            with self.api.http.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise RemoteError(label, response.status_code, f"HTTP {response.status_code}")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 2_000_000:
                        break
                return bytes(data).decode("utf-8", errors="replace")
        except RemoteError:
            raise
        except Exception:
            raise UserError(f"Could not reach {label}.") from None

    # Reddit community search ------------------------------------------------

    def _choose_subreddits(self, topic: str, subreddits: list[str] | None) -> list[str]:
        if subreddits:
            chosen = []
            for raw in subreddits:
                name = raw.strip().removeprefix("r/").removeprefix("/r/")
                if not SUBREDDIT_RE.match(name):
                    raise UserError(f"Invalid subreddit name: {raw}")
                if name not in chosen:
                    chosen.append(name)
            return chosen[:8]
        if topic == "setup":
            return list(SETUP_SUBREDDITS)
        if topic == "media":
            return list(MEDIA_SUBREDDITS)
        if topic == "all":
            return list(SETUP_SUBREDDITS[:3] + MEDIA_SUBREDDITS[:3])
        raise UserError("Invalid topic. Use setup, media, or all.")

    def search_community(
        self,
        query: str,
        topic: str = "setup",
        subreddits: list[str] | None = None,
        period: str = "year",
        sort: str = "score",
        limit: int = 10,
    ) -> dict[str, Any]:
        query = query.strip()
        if not query:
            raise UserError("Provide a search query.")
        if period not in PERIOD_SECONDS:
            raise UserError("Valid periods are month, year, and all.")
        if sort not in {"score", "recent"}:
            raise UserError("Valid sort options are score and recent.")
        chosen = self._choose_subreddits(topic, subreddits)
        after = int(time.time() - PERIOD_SECONDS[period]) if PERIOD_SECONDS[period] else None
        sort_type = "score" if sort == "score" else "created_utc"
        per_sub = max(3, min(10, limit))

        def fetch(sub: str) -> tuple[str, list[dict[str, Any]] | None]:
            params: dict[str, Any] = {
                "subreddit": sub,
                "q": query,
                "size": per_sub,
                "sort": "desc",
                "sort_type": sort_type,
            }
            if after is not None:
                params["after"] = after
            try:
                data = self.api.request(
                    "Reddit archive", "GET", f"{PULLPUSH}/submission/", params=params
                )
            except UserError:
                return sub, None
            rows = data.get("data") if isinstance(data, dict) else None
            return sub, rows if isinstance(rows, list) else []

        posts: dict[str, dict[str, Any]] = {}
        unavailable: list[str] = []
        with ThreadPoolExecutor(min(6, len(chosen))) as pool:
            for sub, rows in pool.map(fetch, chosen):
                if rows is None:
                    unavailable.append(sub)
                    continue
                for row in rows:
                    post_id = row.get("id")
                    title = (row.get("title") or "").strip()
                    if not post_id or not title:
                        continue
                    permalink = row.get("permalink") or f"/r/{sub}/comments/{post_id}/"
                    posts[post_id] = {
                        "post_id": post_id,
                        "subreddit": row.get("subreddit") or sub,
                        "title": title,
                        "score": int(row.get("score") or 0),
                        "comments": int(row.get("num_comments") or 0),
                        "date": _utc_date(row.get("created_utc")),
                        "url": f"https://www.reddit.com{permalink}",
                        "excerpt": _clean_excerpt(row.get("selftext")),
                        "_ts": int(row.get("created_utc") or 0),
                    }

        ordered = sorted(
            posts.values(),
            key=lambda item: (
                (-item["_ts"], -item["score"])
                if sort == "recent"
                else (-item["score"], -item["comments"], -item["_ts"])
            ),
        )[:limit]
        for item in ordered:
            item.pop("_ts", None)
            if not item["excerpt"]:
                item.pop("excerpt", None)

        return {
            "query": query,
            "topic": topic,
            "subreddits": chosen,
            "period": period,
            "results": ordered,
            **({"unavailable_subreddits": unavailable} if unavailable else {}),
            "note": "Use read_community_thread with a post_id to read the full post and top comments.",
        }

    def read_community_thread(self, post_id: str, limit: int = 15) -> dict[str, Any]:
        match = POST_ID_RE.search(post_id.strip())
        if not match:
            raise UserError("Provide a valid Reddit post_id or thread URL.")
        uid = match.group(1).lower()

        post_data = self.api.request(
            "Reddit archive", "GET", f"{PULLPUSH}/submission/", params={"ids": uid}
        )
        post_rows = post_data.get("data") if isinstance(post_data, dict) else []
        post = post_rows[0] if isinstance(post_rows, list) and post_rows else {}

        comment_data = self.api.request(
            "Reddit archive",
            "GET",
            f"{PULLPUSH}/comment/",
            params={
                "link_id": f"t3_{uid}",
                "size": min(60, max(limit * 2, 20)),
                "sort": "desc",
                "sort_type": "score",
            },
        )
        raw_comments = comment_data.get("data") if isinstance(comment_data, dict) else []
        comments = []
        for row in raw_comments if isinstance(raw_comments, list) else []:
            author = row.get("author") or ""
            body = (row.get("body") or "").strip()
            if (
                not body
                or body.lower() in {"[removed]", "[deleted]"}
                or author.lower() in {"automoderator", "[deleted]"}
            ):
                continue
            comments.append(
                {
                    "author": author,
                    "score": int(row.get("score") or 0),
                    "date": _utc_date(row.get("created_utc")),
                    "body": _clean_excerpt(body, 900),
                }
            )
            if len(comments) >= limit:
                break

        if not post and not comments:
            raise UserError("No archived post or comments found for that Reddit thread.")

        permalink = post.get("permalink") or f"/comments/{uid}/"
        return {
            "post_id": uid,
            "subreddit": post.get("subreddit"),
            "title": post.get("title"),
            "score": post.get("score"),
            "date": _utc_date(post.get("created_utc")),
            "url": f"https://www.reddit.com{permalink}",
            "body": _clean_excerpt(post.get("selftext"), 2500),
            "comments_returned": len(comments),
            "comments": comments,
        }

    # Curated guides ---------------------------------------------------------

    def _load_guide_index(self) -> list[dict[str, Any]]:
        now = time.time()
        if self._guide_index and now - self._guide_index[0] < GUIDE_INDEX_TTL:
            return self._guide_index[1]
        entries = [dict(item) for item in CURATED_GUIDES]
        try:
            sitemap = self._get_text("Viren070 Guides", VIREN_SITEMAP)
            for url in re.findall(r"<loc>(.*?)</loc>", sitemap):
                url = html.unescape(url).strip()
                if not url.startswith("https://guides.viren070.me/"):
                    continue
                path = urlsplit(url).path.strip("/")
                if not path or path.startswith(
                    ("oauth/", "tags", "search", "plutonium", "category/")
                ):
                    continue
                tokens = [tok for tok in re.split(r"[/\-_]+", path.lower()) if tok]
                entries.append(
                    {
                        "title": f"Viren070 Guide: {_slug_title(url)}",
                        "url": url,
                        "source": "guides.viren070.me",
                        "tags": tokens,
                    }
                )
        except UserError:
            pass
        self._guide_index = (now, entries)
        return entries

    def search_guides(self, query: str, limit: int = 10) -> dict[str, Any]:
        query = query.strip()
        if not query:
            raise UserError("Provide a query to search guides.")
        terms = [term for term in re.findall(r"[a-z0-9]+", query.casefold()) if len(term) >= 2]
        entries = self._load_guide_index()
        scored = []
        for item in entries:
            haystack_title = item["title"].casefold()
            haystack_url = item["url"].casefold()
            tags = set(item.get("tags") or [])
            score = 0
            for term in terms:
                if term in tags:
                    score += 4
                elif term in haystack_title:
                    score += 3
                elif term in haystack_url:
                    score += 2
            if score > 0:
                scored.append((score, item))
        scored.sort(key=lambda pair: (-pair[0], len(pair[1]["url"]), pair[1]["title"]))
        results = [
            {"title": item["title"], "url": item["url"], "source": item["source"]}
            for _, item in scored[:limit]
        ]
        return {
            "query": query,
            "indexed_guides": len(entries),
            "results": results,
            "note": "Call read_guide with a result URL to read the guide content.",
        }

    def read_guide(self, url: str, max_chars: int = 8000, offset: int = 0) -> dict[str, Any]:
        url = url.strip()
        if not any(url.startswith(prefix) for prefix in ALLOWED_GUIDE_PREFIXES):
            raise UserError(
                "Only curated guide URLs (guides.viren070.me and official Viren070/NuvioMedia/"
                "Sonicx161/Stremio GitHub docs) are allowed."
            )
        raw = self._get_text("Guide", url)
        text = raw.strip() if url.endswith(".md") else _html_to_text(raw)
        chunk = text[offset : offset + max_chars]
        next_offset = offset + len(chunk)
        has_more = next_offset < len(text)
        return {
            "url": url,
            "title": _slug_title(url),
            "total_chars": len(text),
            "offset": offset,
            "content": chunk,
            "has_more": has_more,
            **({"next_offset": next_offset} if has_more else {}),
        }

    # TMDB similar-title discovery -------------------------------------------

    def similar_titles(
        self,
        title: str,
        person: str | None = None,
        limit: int = 12,
        language: str | None = None,
    ) -> dict[str, Any]:
        lang = tmdb_language(language)
        with self.m.store.open() as state:
            key = self.m.watch._tmdb_key(state)
            if not key:
                raise UserError(
                    "similar_titles requires a TMDB API key stored in the vault "
                    "(assign or set a default for provider 'tmdb')."
                )
            people = self.m.watch._people(state, {})
            mapping = {
                t.ref: item["name"] for item in people if item["name"] for t in item["targets"]
            }
            content, kind, name = self.m.watch._find_content(mapping, title, state)
            media = "tv" if kind != "movie" else "movie"
            tmdb_id: str | None = None
            if content.startswith("tmdb:"):
                tmdb_id = content.rsplit(":", 1)[-1]
            elif content.startswith("tt"):
                found = (
                    self.api.tmdb(key, f"find/{content}", external_source="imdb_id", language=lang)
                    or {}
                )
                bucket = found.get("tv_results" if media == "tv" else "movie_results") or []
                if not bucket:
                    alt = "movie" if media == "tv" else "tv"
                    bucket = found.get("tv_results" if alt == "tv" else "movie_results") or []
                    if bucket:
                        media = alt
                if bucket:
                    tmdb_id = str(bucket[0]["id"])
            if not tmdb_id:
                raise UserError(f"Could not find a TMDB entry for {name} ({content}).")

            rec = (
                self.api.tmdb(key, f"{media}/{tmdb_id}/recommendations", language=lang) or {}
            ).get("results") or []
            sim = (self.api.tmdb(key, f"{media}/{tmdb_id}/similar", language=lang) or {}).get(
                "results"
            ) or []

            exclude_ids: set[str] = set()
            selected_name: str | None = None
            if person:
                selected = self.m.watch._select(people, person)[0]
                selected_name = selected["name"]
                person_refs = [t.ref for t in selected["targets"]]
                for event in self.m.watch._events(person_refs):
                    exclude_ids.add(event["content"])
                entries, _ = self.m.watch._library_entries(state, [selected])
                for entry in entries:
                    exclude_ids.add(entry["content"])

        seen_by: dict[str, set[str]] = defaultdict(set)
        for event in self.m.watch._events(mapping.keys()):
            seen_by[event["content"]].add(mapping[event["target"]])

        candidates: dict[int, dict[str, Any]] = {}
        for source_label, rows in (("recommendations", rec), ("similar", sim)):
            for row in rows[:20]:
                rid = row.get("id")
                if not rid:
                    continue
                entry = candidates.setdefault(
                    rid,
                    {
                        "id": f"tmdb:{rid}",
                        "tmdb_type": media,
                        "title": row.get("title") or row.get("name"),
                        "original_title": row.get("original_title") or row.get("original_name"),
                        "year": year_of(row.get("release_date") or row.get("first_air_date")),
                        "type": "series" if media == "tv" else "movie",
                        "rating": round(float(row["vote_average"]), 1)
                        if row.get("vote_average")
                        else None,
                        "overview": _clean_excerpt(row.get("overview"), 240),
                        "matched_via": [],
                    },
                )
                if source_label not in entry["matched_via"]:
                    entry["matched_via"].append(source_label)

        ordered = sorted(
            candidates.values(),
            key=lambda item: (-len(item["matched_via"]), -(item["rating"] or 0.0)),
        )[: limit * 2]
        self.m.watch._map_tmdb(key, ordered)

        results = []
        for row in ordered:
            canonical = row.get("imdb") or f"tmdb:{media}:{row['id'][5:]}"
            raw_tmdb = row["id"]
            if canonical in exclude_ids or raw_tmdb in exclude_ids:
                continue
            watchers = sorted(seen_by.get(canonical, set()) | seen_by.get(raw_tmdb, set()))
            item = {
                "id": canonical,
                "tmdb_id": raw_tmdb,
                "title": row["title"],
                "year": row["year"],
                "type": row["type"],
                **({"rating": row["rating"]} if row["rating"] else {}),
                **({"overview": row["overview"]} if row["overview"] else {}),
                **({"seen_by": watchers} if watchers else {}),
            }
            results.append(item)
            if len(results) >= limit:
                break

        return {
            "seed": {
                "title": name,
                "content": content,
                "type": "series" if media == "tv" else "movie",
            },
            **({"filtered_out_for": selected_name} if selected_name else {}),
            "results": results,
            "note": "Pass any id to plan_library to add it to My List, or search_community(topic='media') for Reddit discussions.",
        }
