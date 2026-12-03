---
name: streampilot-advisor
description: Search curated Stremio/Nuvio guides and Reddit communities to recommend addons, setup improvements, and personalized movies, shows, or anime cross-referenced with the user's real accounts, watch history, and library.
---

# StreamPilot Advisor

Use this skill whenever the user asks for recommendations—either about **Stremio/Nuvio addons, debrid/Usenet setup, and troubleshooting**, or about **what movies, TV shows, or anime to watch next**. Read [Trusted Community Sources](references/sources.md) when choosing subreddits or guide topics.

## 1. Addon, Debrid & Setup Recommendations

1. **Inspect the user's current setup first** (read-only): call `list_notes`, `list_accounts`, `list_profiles`, `list_addons`, `check_addons`, and `list_credentials` (never expose secrets or private URLs). Knowing what the user already has (e.g. AIOStreams, TorBox, Real-Debrid, Easynews, Nuvio profiles, existing catalog or subtitle addons) avoids recommending duplicates or incompatible tools.
2. **Search authoritative guides first**: call `search_guides` for the topic (e.g. `aiostreams`, `usenet`, `catalogs`, `subtitles`, `debrid`, `nuvio`, `anime`) and read the most relevant pages with `read_guide`.
3. **Check recent Reddit discussions**: call `search_community` with `topic: "setup"` and `period: "year"` (or `"month"` for fast-changing outages/meta shifts), then read the highest-signal threads with `read_community_thread`.
4. **Tailor and cite**: compare community consensus against what is already installed on the user's targets. Cite the guide page or Reddit thread (`url`, subreddit, date) and clearly note when a community post is older or experimental.
5. **Offer actionable next steps**: if the user wants to install, fix, or adjust anything recommended, switch to StreamPilot's reviewable plan workflow (`plan_install_addon`, `plan_fix_addons`, `plan_edit_addons`, `plan_nuvio_settings`, `plan_batch` → `apply_plan`). Every remote change keeps an encrypted pre-write backup for rollback.

## 2. Movie, Series & Anime Recommendations

1. **Understand the person's taste and history**: resolve the person via `watch_people`, then check `watch_stats`, `watch_history`, `list_library`, and `watch_exclusions` (read-only). Identify favorite genres, highly engaged shows/movies, and everything already watched or listed so you **never recommend duplicates**.
2. **Combine community threads and TMDB discovery**:
   - Call `search_community` with `topic: "media"` (defaults to `r/MovieSuggestions`, `r/televisionsuggestions`, `r/Animesuggest`, `r/ifyoulikeblank`) using the vibe, genre, or reference title (e.g. `"Slow Horses"`, `"mind-bending sci-fi thriller"`), then read the top recommendations inside the best threads with `read_community_thread`.
   - When the user mentions a seed title ("something like Slow Horses") and a TMDB key is in the vault, call `similar_titles(title, person=...)` to get TMDB recommendations automatically filtered against that person's watch history and library.
3. **Verify candidates against watch history**: run `search_title` on candidate picks extracted from Reddit threads to get canonical IDs (`tt…`), exact release years, and `seen_by` status—dropping anything the person already watched or listed.
4. **Present concise, grounded picks**: give 4–8 strong recommendations with year, type, why it fits their taste/request, and whether it came from Reddit threads or TMDB. Offer to add chosen titles directly to Stremio/Nuvio/Trakt with `plan_library` (or `plan_batch` for several titles at once).

## Safety & Privacy

- All advisor tools (`search_community`, `read_community_thread`, `search_guides`, `read_guide`, `similar_titles`) are strictly read-only and never modify accounts or change history.
- Never paste user credentials, tokens, emails, or private addon URLs into search queries.
- Never install addons or modify accounts without first presenting a reviewable plan and getting confirmation.
