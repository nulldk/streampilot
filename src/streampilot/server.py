"""Standard MCP tools and optional Skills over MCP distribution."""

import hashlib
import logging
from collections.abc import Callable
from functools import wraps
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal, Required, TypedDict

import yaml
from mcp import types
from mcp.server.caching import CacheHint
from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resources import TextResource
from mcp.shared.exceptions import MCPError
from pydantic import Field

from .account_login import AccountLogin, AccountProvider, AuthorizationMethod
from .aiomanager_export import export_backup
from .aiomanager_import import import_backup
from .manager import CREDENTIAL_DEFAULT_PROVIDERS, Manager
from .providers import NUVIO_FIELDS
from .state import UserError

SCOPE = Literal["addons", "plugins"]
PLANNER = Literal[
    "plan_install_addon",
    "plan_edit_addons",
    "plan_copy_addons",
    "plan_sync_group",
    "plan_assign_credential",
    "plan_fix_addons",
    "plan_mark_watched",
    "plan_clear_progress",
    "plan_sync_watched",
    "plan_library",
    "plan_sync_library",
    "plan_nuvio_profile",
    "plan_nuvio_home_catalogs",
    "plan_nuvio_settings",
    "plan_nuvio_collections",
]
NUVIO_PLATFORM = Literal["tv", "mobile"]
WATCH_SOURCE = Literal["stremio", "nuvio", "trakt"]
SEARCH_SOURCE = Literal["cinemeta", "tmdb", "kitsu", "trakt", "addons"]
TRAKT_RESOURCE = Literal[
    "history",
    "watchlist",
    "stats",
    "watched_movies",
    "watched_shows",
    "playback",
    "ratings",
    "collection_movies",
    "collection_shows",
]
FIX_CODE = Literal[
    "outdated",
    "unreachable",
    "unconfigured",
    "localhost",
    "private_network",
    "legacy",
    "duplicate",
]


class BatchStep(TypedDict):
    tool: PLANNER
    arguments: dict[str, Any]


class SourceSpec(TypedDict, total=False):
    url: str
    manifest_alias: str
    template: str
    credential_alias: str
    from_target: str
    addon_id: str


class GroupAddon(SourceSpec, total=False):
    name: Required[str]
    per_member: dict[str, SourceSpec]


READ = types.ToolAnnotations(readOnlyHint=True)
PREVIEW = types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
WRITE = types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
LOCAL = types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
LOCAL_DELETE = types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
SKILL_URI = "skill://streampilot/SKILL.md"
SKILLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("streampilot", ("SKILL.md", "references/aiomanager.md")),
    ("streampilot-advisor", ("SKILL.md", "references/sources.md")),
)


class GetSkillParams(types.RequestParams):
    uri: str


class ViewerSkill(Extension):
    identifier = "io.modelcontextprotocol/skills"

    def __init__(self) -> None:
        base = files("streampilot").joinpath("skills")
        self.payloads: dict[str, bytes] = {}
        self.entries: dict[str, dict[str, Any]] = {}
        for slug, filenames in SKILLS:
            root = base.joinpath(slug)
            skill_payloads = {
                f"skill://{slug}/{name}": root.joinpath(*name.split("/")).read_bytes()
                for name in filenames
            }
            self.payloads.update(skill_payloads)
            uri = f"skill://{slug}/SKILL.md"
            self.entries[uri] = {
                "uri": uri,
                "frontmatter": yaml.safe_load(
                    skill_payloads[uri].decode("utf-8").split("---", 2)[1]
                ),
                "resources": [
                    {
                        "uri": res_uri,
                        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                        "size": len(raw),
                    }
                    for res_uri, raw in skill_payloads.items()
                ],
            }

    def resources(self) -> tuple[ResourceBinding, ...]:
        return tuple(
            ResourceBinding(
                TextResource(
                    uri=uri,
                    name=uri.removeprefix("skill://"),
                    text=raw.decode("utf-8"),
                    mime_type="text/markdown",
                )
            )
            for uri, raw in self.payloads.items()
        )

    def methods(self) -> tuple[MethodBinding, ...]:
        versions = frozenset({"2026-07-28"})
        return (
            MethodBinding("skills/list", types.PaginatedRequestParams, self.list_skills, versions),
            MethodBinding("skills/get", GetSkillParams, self.get_skill, versions),
        )

    async def list_skills(self, ctx: Any, params: types.PaginatedRequestParams) -> dict[str, Any]:
        if params.cursor is not None:
            raise MCPError(types.INVALID_PARAMS, "Unknown cursor.")
        return {
            "skills": list(self.entries.values()),
            "resultType": "complete",
            "ttlMs": 300000,
            "cacheScope": "public",
        }

    async def get_skill(self, ctx: Any, params: GetSkillParams) -> dict[str, Any]:
        entry = self.entries.get(params.uri)
        if entry is None:
            raise MCPError(types.INVALID_PARAMS, "Unknown skill.")
        return {
            "skill": entry,
            "resultType": "complete",
            "ttlMs": 300000,
            "cacheScope": "public",
        }


def create_server(manager: Manager | None = None) -> MCPServer:
    core = manager or Manager()
    login = AccountLogin(core)
    server = MCPServer(
        "streampilot",
        version="0.1.0",
        extensions=[ViewerSkill()],
        instructions=(
            "Manage Stremio and Nuvio profiles and their Trakt accounts. Use target IDs from "
            "list_profiles. Groups are optional. Use aliases for stored credentials."
        ),
        cache_hints={"resources/read": CacheHint(ttl_ms=300000, scope="public")},
    )

    def tool(annotations: types.ToolAnnotations) -> Callable:
        def register(fn: Callable) -> Callable:
            @wraps(fn)
            def invoke(*args: Any, **kwargs: Any) -> Any:
                try:
                    return fn(*args, **kwargs)
                except UserError as error:
                    raise ToolError(str(error)) from None
                except Exception as error:
                    logging.getLogger(__name__).error(
                        "Tool %s failed (%s)", fn.__name__, type(error).__name__
                    )
                    raise ToolError("Internal StreamPilot error.") from None

            return server.tool(annotations=annotations, structured_output=True)(invoke)

        return register

    @tool(READ)
    def preview_aiomanager_import(
        backup_path: str,
        nuvio_links: dict[str, str] | None = None,
        stremio_accounts: dict[str, str] | None = None,
        nuvio_sessions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Read an AIOManager JSON backup on the server and return the preview with its preview_id."""
        return import_backup(
            core,
            Path(backup_path),
            nuvio_links=nuvio_links,
            stremio_accounts=stremio_accounts,
            nuvio_sessions=nuvio_sessions,
        )

    @tool(WRITE)
    def import_aiomanager(
        backup_path: str,
        preview_id: str,
        nuvio_links: dict[str, str] | None = None,
        stremio_accounts: dict[str, str] | None = None,
        nuvio_sessions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Import the backup and discover addon keys. Ask the user about each pending default_choices entry."""
        return import_backup(
            core,
            Path(backup_path),
            apply=True,
            preview_id=preview_id,
            nuvio_links=nuvio_links,
            stremio_accounts=stremio_accounts,
            nuvio_sessions=nuvio_sessions,
        )

    @tool(PREVIEW)
    def export_aiomanager(
        backup_path: str,
        include_credentials: bool = False,
    ) -> dict[str, Any]:
        """Write a new JSON backup to a path on the server, compatible with AIOManager v2.0.1."""
        return export_backup(core, Path(backup_path), include_credentials=include_credentials)

    @tool(WRITE)
    def login_account(
        provider: AccountProvider, alias: str, email: str | None = None
    ) -> dict[str, Any]:
        """Link an account via private server input. With email, prompts for password; without email, prompts for a Stremio authKey or Nuvio refresh token."""
        return login.direct(provider, alias, email)

    @tool(PREVIEW)
    def authorize_account(
        provider: AccountProvider, alias: str, method: AuthorizationMethod = "device"
    ) -> dict[str, Any]:
        """Start official authorization and return the URL. Stremio supports device, facebook, and apple; Nuvio supports device."""
        return login.start(provider, alias, method)

    @tool(WRITE)
    def finish_account_authorization(authorization_id: str) -> dict[str, Any]:
        """Check an official authorization and save the session once the user approves it."""
        return login.finish(authorization_id)

    @tool(LOCAL)
    def save_login(
        alias: str,
        service: str,
        username: str,
        host: str | None = None,
        port: int | None = None,
        ssl: bool | None = None,
        protocol: Literal["nntp", "easynews", "none"] | None = None,
        verify: bool = True,
    ) -> dict[str, Any]:
        """Save a login (Usenet, Easynews, debrid, etc.) in the vault and verify it against the server (NNTP or Easynews). The password is entered via private server input."""
        return login.save_login(alias, service, username, host, port, ssl, protocol, verify)

    @tool(READ)
    def verify_login(alias: str) -> dict[str, Any]:
        """Check whether the server still accepts a stored login."""
        return core.verify_login(alias)

    @tool(LOCAL)
    def save_manifest_template(
        alias: str,
        url: str,
        config: dict[str, Any] | None = None,
        encoding: Literal["base64url-json", "json", "pairs"] = "base64url-json",
    ) -> dict[str, Any]:
        """Save a secret-free addon template. Placeholders: {api_key}, {username}, {password}, {host}, {port}; append |url to URL-encode them. With config, the URL uses {config} and the object is encoded with encoding. Install it via plan_install_addon(manifest_alias, credential_alias)."""
        return core.save_manifest_template(alias, url, config, encoding)

    @tool(READ)
    def list_notes() -> dict[str, Any]:
        """List saved Markdown notes describing what each group, account, profile, or login is for."""
        return {"notes": core.notes()}

    @tool(READ)
    def read_note(subject: str) -> dict[str, Any]:
        """Return the Markdown content of a note."""
        return core.note(subject)

    @tool(LOCAL)
    def save_note(subject: str, content: str, append: bool = False) -> dict[str, Any]:
        """Save an encrypted Markdown note. Subjects: general, group/<name>, stremio/<account>, nuvio/<account>[/<profile>], login/<alias>. Passwords and vault tokens are rejected: reference their alias instead."""
        return core.save_note(subject, content, append)

    @tool(LOCAL_DELETE)
    def delete_note(subject: str) -> dict[str, Any]:
        """Delete a note. Can be undone via change history."""
        return core.delete_note(subject)

    @tool(READ)
    def list_accounts() -> dict[str, Any]:
        """List linked Stremio and Nuvio accounts."""
        return {"accounts": core.accounts()}

    @tool(READ)
    def list_profiles(account: str) -> dict[str, Any]:
        """Discover profile identifiers and their inheritance state."""
        return {"profiles": core.profiles(account)}

    @tool(READ)
    def list_links() -> dict[str, Any]:
        """List registered links between Stremio and Nuvio."""
        return {"links": core.links()}

    @tool(PREVIEW)
    def link_targets(stremio: str, nuvio: str) -> dict[str, Any]:
        """Register a direct link between a Stremio target and a Nuvio profile."""
        return core.link_targets(stremio, nuvio)

    @tool(WRITE)
    def unlink_targets(link_id: str) -> dict[str, Any]:
        """Remove the local link between two targets."""
        return core.unlink_targets(link_id)

    @tool(READ)
    def list_groups() -> dict[str, Any]:
        """List target selections saved as optional groups."""
        return {"groups": core.groups()}

    @tool(WRITE)
    def set_group(name: str, members: list[str]) -> dict[str, Any]:
        """Save or replace a group's members. An empty list deletes the group."""
        return core.set_group(name, members)

    @tool(READ)
    def list_addons(target: str, scope: SCOPE = "addons") -> dict[str, Any]:
        """List addons or Nuvio plugins in order along with opaque IDs for edits."""
        return core.list_collection(target, scope)

    @tool(READ)
    def compare_addons(source: str, target: str, scope: SCOPE = "addons") -> dict[str, Any]:
        """Compare two collections without URLs. config_differences shows option differences between installations of the same addon, with secrets masked."""
        return core.compare_collections(source, target, scope)

    @tool(READ)
    def inspect_addon(target: str, addon_id: str) -> dict[str, Any]:
        """Show decoded options of an installed addon (language, filters, servers, etc.). Passwords, keys, and opaque blobs are masked."""
        return core.inspect_addon(target, addon_id)

    @tool(READ)
    def check_addons(targets: list[str]) -> dict[str, Any]:
        """Audit addons for unreachable, unconfigured, localhost, private_network, legacy, outdated, disabled, or duplicate entries. Downloads each manifest once."""
        return core.check_addons(targets)

    @tool(LOCAL)
    def save_addon_manifest(target: str, addon_id: str, alias: str) -> dict[str, Any]:
        """Save an installed addon's URL in the vault as a manifest alias without revealing it."""
        return core.save_addon_manifest(target, addon_id, alias)

    @tool(READ)
    def list_group_addons(group: str) -> dict[str, Any]:
        """Show the shared addons defined for a group and each member's source, without URLs."""
        return core.group_addons(group)

    @tool(LOCAL)
    def set_group_addons(group: str, addons: list[GroupAddon]) -> dict[str, Any]:
        """Define a group's shared addons in order. Each entry has a name and either a shared source (url, manifest_alias, template + credential_alias, or from_target + addon_id) or per_member sources; a Nuvio profile uses its linked Stremio source. Empty list clears the definition."""
        return core.set_group_addons(group, [dict(item) for item in addons])

    @tool(LOCAL)
    def set_group_options(group: str, mirror_links: bool) -> dict[str, Any]:
        """Set group options. mirror_links: during plan_sync_group, each linked Nuvio profile mirrors its Stremio target, including personal addons."""
        return core.set_group_options(group, mirror_links)

    def sync_group(group: str, remove_duplicates: bool = False) -> dict[str, Any]:
        return core.plan_sync_group(group, remove_duplicates)

    @tool(PREVIEW)
    def plan_sync_group(group: str, remove_duplicates: bool = False) -> dict[str, Any]:
        """Preview placing a group's shared addons first and in order on each member while keeping personal addons. Reports missing entries and possible duplicates per member; remove_duplicates removes them."""
        return sync_group(group, remove_duplicates)

    @tool(PREVIEW)
    def plan_install_addon(
        targets: list[str],
        url: str | None = None,
        manifest_alias: str | None = None,
        position: int | None = None,
        scope: SCOPE = "addons",
        plugin_name: str | None = None,
        repo_type: str | None = None,
        credential_alias: str | None = None,
        default_provider: str | None = None,
        after: str | None = None,
        from_target: str | None = None,
        addon_id: str | None = None,
    ) -> dict[str, Any]:
        """Preview installing an addon from url, manifest_alias, or an already installed addon (from_target + addon_id, without exposing its URL). For templates, use credential_alias or default_provider. after places it after another addon (ID or exact name)."""
        return core.plan_install(
            targets,
            url,
            manifest_alias,
            position,
            scope,
            plugin_name,
            repo_type,
            credential_alias,
            default_provider,
            after,
            from_target,
            addon_id,
        )

    @tool(PREVIEW)
    def plan_edit_addons(
        targets: list[str],
        action: Literal["remove", "reorder", "enable", "disable"],
        addon_ids: list[str],
        scope: SCOPE = "addons",
        include_linked: bool = False,
    ) -> dict[str, Any]:
        """Preview removing, reordering, or enabling/disabling entries (enable/disable is Nuvio-only). addon_ids accepts IDs, match values, or exact names. include_linked applies the same change to the linked profile."""
        return core.plan_edit(targets, scope, action, addon_ids, include_linked)

    @tool(PREVIEW)
    def plan_fix_addons(
        targets: list[str],
        fix: list[FIX_CODE] | None = None,
        addon_ids: list[str] | None = None,
        include_linked: bool = True,
    ) -> dict[str, Any]:
        """Preview fixing issues found by check_addons: reinstalls outdated manifests and removes selected codes (unreachable, unconfigured, localhost, private_network, legacy; duplicate requires addon_ids). Defaults to updating outdated only. include_linked also removes from the linked profile."""
        return core.plan_fix_addons(targets, fix, addon_ids, include_linked)

    @tool(LOCAL)
    def set_label(target: str, label: str | None) -> dict[str, Any]:
        """Assign a friendly label to an account or profile (e.g. "Alice") for reports and plans. Pass null to clear it."""
        return core.set_label(target, label)

    @tool(PREVIEW)
    def plan_copy_addons(
        source: str,
        targets: list[str] | None = None,
        mode: Literal["merge", "mirror", "order"] = "merge",
        scope: SCOPE = "addons",
        addon_ids: list[str] | None = None,
        after: str | None = None,
    ) -> dict[str, Any]:
        """Preview copying a collection. Without targets, uses targets linked to the source. In merge mode, addon_ids copies only those addons and after places them after another."""
        return core.plan_copy(source, targets or [], mode, scope, addon_ids, after)

    @tool(READ)
    def list_credentials() -> dict[str, Any]:
        """List vault aliases, types, and versions. For logins, includes service, username, and host, never the password."""
        return {"credentials": core.secret_status()}

    @tool(READ)
    def list_credential_providers() -> dict[str, Any]:
        """List native Nuvio key providers and per-profile Trakt assignment."""
        return {
            "nuvio": sorted(NUVIO_FIELDS),
            "tracking": ["trakt"],
            "credential_defaults": sorted(CREDENTIAL_DEFAULT_PROVIDERS),
        }

    @tool(READ)
    def list_credential_defaults(scope: str | None = None) -> dict[str, Any]:
        """Inspect local default credentials and those inherited by an account, profile, or group."""
        return core.credential_defaults(scope)

    @tool(WRITE)
    def set_credential_default(
        scopes: list[str],
        provider: str,
        credential_alias: str | None,
    ) -> dict[str, Any]:
        """Save a user-approved local default preference for accounts, profiles, or groups. Pass null to clear it."""
        return core.set_credential_default(scopes, provider, credential_alias)

    @tool(READ)
    def list_bindings(target: str) -> dict[str, Any]:
        """Show which StreamPilot credential is assigned to each provider on that target."""
        return core.bindings(target)

    @tool(PREVIEW)
    def plan_assign_credential(
        targets: list[str],
        provider: str,
        alias: str | None = None,
        use_default: bool = False,
    ) -> dict[str, Any]:
        """Preview assigning a Nuvio or Trakt credential. Use use_default for the Nuvio default or null to remove."""
        return core.plan_assign(targets, provider, alias, use_default=use_default)

    @tool(PREVIEW)
    def plan_refresh_assignments(alias: str) -> dict[str, Any]:
        """Preview deploying a credential's current value to all targets it is assigned to."""
        return core.plan_refresh_assignments(alias)

    @tool(PREVIEW)
    def plan_batch(steps: list[BatchStep]) -> dict[str, Any]:
        """Combine multiple plans into one: each step sees the result of earlier steps, and a target touched multiple times is written only once. Supports addon, credential, watch, library, and Nuvio config planners with their same arguments."""
        planners = {
            "plan_install_addon": lambda a: core.plan_install(
                a["targets"],
                a.get("url"),
                a.get("manifest_alias"),
                a.get("position"),
                a.get("scope", "addons"),
                a.get("plugin_name"),
                a.get("repo_type"),
                a.get("credential_alias"),
                a.get("default_provider"),
                a.get("after"),
                a.get("from_target"),
                a.get("addon_id"),
            ),
            "plan_edit_addons": lambda a: core.plan_edit(
                a["targets"],
                a.get("scope", "addons"),
                a["action"],
                a["addon_ids"],
                a.get("include_linked", False),
            ),
            "plan_fix_addons": lambda a: core.plan_fix_addons(
                a["targets"], a.get("fix"), a.get("addon_ids"), a.get("include_linked", True)
            ),
            "plan_copy_addons": lambda a: core.plan_copy(
                a["source"],
                a.get("targets") or [],
                a.get("mode", "merge"),
                a.get("scope", "addons"),
                a.get("addon_ids"),
                a.get("after"),
            ),
            "plan_sync_group": lambda a: core.plan_sync_group(
                a["group"], a.get("remove_duplicates", False)
            ),
            "plan_assign_credential": lambda a: core.plan_assign(
                a["targets"], a["provider"], a.get("alias"), use_default=a.get("use_default", False)
            ),
            "plan_mark_watched": lambda a: core.watch.plan_mark_watched(
                a["title"],
                a.get("person"),
                a.get("targets"),
                a.get("episodes"),
                a.get("watched", True),
                a.get("watched_at"),
                a.get("sources"),
            ),
            "plan_clear_progress": lambda a: core.watch.plan_clear_progress(
                a["title"],
                a.get("person"),
                a.get("targets"),
                a.get("episodes"),
                a.get("sources"),
            ),
            "plan_sync_watched": lambda a: core.watch.plan_sync_watched(
                a["person"],
                a.get("title"),
                a.get("limit", 20),
                a.get("sources"),
                a.get("refresh"),
            ),
            "plan_library": lambda a: core.watch.plan_library(
                a["title"],
                a.get("action", "add"),
                a.get("person"),
                a.get("targets"),
                a.get("sources"),
            ),
            "plan_sync_library": lambda a: core.watch.plan_sync_library(
                a["person"],
                a.get("title"),
                a.get("limit", 50),
                a.get("sources"),
            ),
            "plan_nuvio_profile": lambda a: core.nuvio_cfg.plan_profile(
                a["target"],
                a.get("name"),
                a.get("avatar_color_hex"),
                a.get("uses_primary_addons"),
                a.get("uses_primary_plugins"),
                a.get("avatar_id"),
                a.get("avatar_url"),
                a.get("clear_avatar_url", False),
            ),
            "plan_nuvio_home_catalogs": lambda a: core.nuvio_cfg.plan_home_catalogs(
                a["targets"],
                a.get("platform", "tv"),
                a.get("copy_from"),
                a.get("items"),
                a.get("settings"),
            ),
            "plan_nuvio_settings": lambda a: core.nuvio_cfg.plan_settings(
                a["targets"],
                a.get("platform", "tv"),
                a.get("copy_from"),
                a.get("sections"),
                a.get("changes"),
                a.get("mode", "merge"),
            ),
            "plan_nuvio_collections": lambda a: core.nuvio_cfg.plan_collections(
                a["targets"],
                a.get("copy_from"),
                a.get("collections"),
                a.get("mode", "replace"),
            ),
        }
        builders = []
        for index, step in enumerate(steps, 1):
            planner = planners.get(step["tool"])
            if planner is None:
                raise UserError(f"Step {index}: unsupported tool.")
            arguments = step.get("arguments") or {}

            def build(planner=planner, arguments=arguments, index=index) -> dict:
                try:
                    return planner(arguments)
                except KeyError as error:
                    raise UserError(f"Step {index}: missing argument {error}.") from None
                except UserError as error:
                    raise UserError(f"Step {index}: {error}") from None

            builders.append(build)
        return core.plan_batch(builders)

    @tool(WRITE)
    def apply_plan(plan_id: str) -> dict[str, Any]:
        """Apply or retry a previously created plan with verification and per-target backups."""
        return core.apply_plan(plan_id)

    @tool(READ)
    def list_changes() -> dict[str, Any]:
        """List recoverable changes from newest to oldest without exposing secrets."""
        return core.change_history()

    @tool(PREVIEW)
    def plan_restore_change(change_id: str) -> dict[str, Any]:
        """Preview reverting to the state before a change in history."""
        return core.plan_restore_change(change_id)

    @tool(READ)
    def list_snapshots(target: str | None = None) -> dict[str, Any]:
        """List pre-write snapshots and their scope without returning private values."""
        return {"snapshots": core.snapshots(target)}

    @tool(PREVIEW)
    def plan_restore_snapshot(snapshot_id: str) -> dict[str, Any]:
        """Preview restoring a snapshot to its original target."""
        return core.plan_restore(snapshot_id)

    @tool(READ)
    def trakt_native_status(target: str) -> dict[str, Any]:
        """Check native Trakt connection status or return app authorization guidance."""
        return core.trakt_native(target)

    @tool(READ)
    def trakt_activity(
        target: str,
        resource: TRAKT_RESOURCE,
        page: Annotated[int, Field(ge=1)] = 1,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> dict[str, Any]:
        """Read from the assigned Trakt account: history, watchlist, stats, watched, playback, ratings, or collection."""
        return core.trakt_read(target, resource, page, limit)

    # Watch activity ---------------------------------------------------------

    @tool(READ)
    def watch_people() -> dict[str, Any]:
        """People for watch analytics: linked Stremio/Nuvio targets and Trakt accounts for each person."""
        return core.watch.people()

    @tool(PREVIEW)
    def watch_sync(person: str | None = None) -> dict[str, Any]:
        """Read Stremio, Nuvio, and Trakt and update the local watch log. Queries auto-sync if 15 minutes have passed."""
        return core.watch.sync(person)

    @tool(READ)
    def watch_history(
        person: str | None = None,
        period: str | None = None,
        since: str | None = None,
        until: str | None = None,
        kind: Literal["movie", "series"] | None = None,
        title: str | None = None,
        include_undated: bool = False,
        limit: Annotated[int, Field(ge=1, le=500)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
        refresh: bool | None = None,
    ) -> dict[str, Any]:
        """Chronological watch history per person, deduplicated across platforms. period: 7d, 30d, month, year, 2026, 2026-11, or all; since/until: YYYY-MM-DD."""
        return core.watch.history(
            person, period, since, until, kind, title, include_undated, limit, offset, refresh
        )

    @tool(READ)
    def watch_stats(
        person: str | None = None,
        period: str | None = "30d",
        since: str | None = None,
        until: str | None = None,
        refresh: bool | None = None,
    ) -> dict[str, Any]:
        """Hours, titles, episodes, top picks, genres, usual hours and days, streaks, binges, completion funnel, and comparison with the previous period."""
        return core.watch.stats(person, period, since, until, refresh)

    @tool(READ)
    def watch_replay(
        person: str | None = None,
        year: Annotated[int, Field(ge=2000, le=2100)] | None = None,
        refresh: bool | None = None,
    ) -> dict[str, Any]:
        """Annual Replay-style summary: top picks, genres, months, discoveries, streak, viewer profile, and milestones."""
        return core.watch.replay(person, year, refresh)

    @tool(READ)
    def compare_watchers(
        people: list[str] | None = None, period: str | None = "all", refresh: bool | None = None
    ) -> dict[str, Any]:
        """Compare people: totals, shared titles, and who is ahead on each series."""
        return core.watch.compare(people, period, refresh)

    @tool(READ)
    def continue_watching(
        person: str | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        next_up: bool = True,
    ) -> dict[str, Any]:
        """In-progress items live from Stremio and Nuvio, plus the next episode for recent series."""
        return core.watch.continue_watching(person, limit, next_up)

    @tool(READ)
    def show_progress(
        title: str, person: str | None = None, refresh: bool | None = None
    ) -> dict[str, Any]:
        """Series progress per person: watched by season, next episode, upcoming release, and cross-platform differences."""
        return core.watch.show_progress(person, title, refresh)

    @tool(READ)
    def watch_sources_status() -> dict[str, Any]:
        """Status of each source: last sync, events, native Trakt, and watched differences between Stremio and Nuvio."""
        return core.watch.status()

    @tool(PREVIEW)
    def plan_mark_watched(
        title: str,
        person: str | None = None,
        targets: list[str] | None = None,
        episodes: list[str] | None = None,
        watched: bool = True,
        watched_at: str | None = None,
        sources: list[WATCH_SOURCE] | None = None,
    ) -> dict[str, Any]:
        """Preview marking or unmarking as watched. episodes: 2:5, 2x5, S02E05, 2:1-4, or season (2); omitting episodes marks the movie or all aired episodes. Trakt is touched only if listed in sources."""
        return core.watch.plan_mark_watched(
            title, person, targets, episodes, watched, watched_at, sources
        )

    @tool(PREVIEW)
    def plan_clear_progress(
        title: str,
        person: str | None = None,
        targets: list[str] | None = None,
        episodes: list[str] | None = None,
        sources: list[WATCH_SOURCE] | None = None,
    ) -> dict[str, Any]:
        """Preview clearing a title from Continue Watching (in-progress state) on Stremio, Nuvio, and optionally Trakt."""
        return core.watch.plan_clear_progress(title, person, targets, episodes, sources)

    @tool(PREVIEW)
    def plan_sync_watched(
        person: str,
        title: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 20,
        sources: list[WATCH_SOURCE] | None = None,
        refresh: bool | None = None,
    ) -> dict[str, Any]:
        """Preview syncing watched status across a person's platforms: copies completed items where missing, never unmarks."""
        return core.watch.plan_sync_watched(person, title, limit, sources, refresh)

    @tool(READ)
    def search_title(
        query: str,
        kind: Literal["movie", "series"] | None = None,
        year: Annotated[int, Field(ge=1888, le=2100)] | None = None,
        sources: list[SEARCH_SOURCE] | None = None,
        target: str | None = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Search movies, series, or anime across Cinemeta, TMDB, Kitsu, Trakt, and (with a Stremio target) catalog addons. Optionally pass language (e.g. "en-US", "es-ES") for localized results. Returns IDs for marking, library actions, or progress lookups, plus who already watched it."""
        return core.watch.search_title(query, kind, year, sources, target, limit, language)

    @tool(READ)
    def list_library(
        person: str | None = None,
        kind: Literal["movie", "series"] | None = None,
        title: str | None = None,
        limit: Annotated[int, Field(ge=1, le=500)] = 50,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> dict[str, Any]:
        """Show the unified library / My List across Stremio, Nuvio, and Trakt watchlist (if linked), grouped by person."""
        return core.watch.library(person, kind, title, limit, offset)

    @tool(PREVIEW)
    def plan_library(
        title: str,
        action: Literal["add", "remove"] = "add",
        person: str | None = None,
        targets: list[str] | None = None,
        sources: list[WATCH_SOURCE] | None = None,
    ) -> dict[str, Any]:
        """Preview adding or removing a title from Stremio and Nuvio libraries, and Trakt watchlist if included in sources."""
        return core.watch.plan_library(title, action, person, targets, sources)

    @tool(PREVIEW)
    def plan_sync_library(
        person: str,
        title: str | None = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 50,
        sources: list[WATCH_SOURCE] | None = None,
    ) -> dict[str, Any]:
        """Preview syncing the library (My List) across a person's platforms: copies missing items across Stremio, Nuvio, and (if included in sources) Trakt watchlist, without deleting anything."""
        return core.watch.plan_sync_library(person, title, limit, sources)

    # Nuvio profile settings, home catalogs, collections & backups -----------

    @tool(READ)
    def get_nuvio_home_catalogs(target: str, platform: NUVIO_PLATFORM = "tv") -> dict[str, Any]:
        """Inspect the order and state of home screen catalogs for a Nuvio profile (tv or mobile)."""
        return core.nuvio_cfg.get_home_catalogs(target, platform)

    @tool(PREVIEW)
    def plan_nuvio_home_catalogs(
        targets: list[str],
        platform: NUVIO_PLATFORM = "tv",
        copy_from: str | None = None,
        items: list[dict[str, Any]] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Preview copying from another profile (copy_from) or editing home catalogs for one or more Nuvio profiles, with backup and restore support."""
        return core.nuvio_cfg.plan_home_catalogs(targets, platform, copy_from, items, settings)

    @tool(READ)
    def get_nuvio_settings(
        target: str,
        platform: NUVIO_PLATFORM = "tv",
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        """Show settings for a Nuvio profile (player, theme, layout, subtitles, etc.) with private keys and URLs masked."""
        return core.nuvio_cfg.get_settings(target, platform, sections)

    @tool(PREVIEW)
    def plan_nuvio_settings(
        targets: list[str],
        platform: NUVIO_PLATFORM = "tv",
        copy_from: str | None = None,
        sections: list[str] | None = None,
        changes: dict[str, dict[str, Any]] | None = None,
        mode: Literal["merge", "mirror"] = "merge",
    ) -> dict[str, Any]:
        """Preview copying settings from another Nuvio profile (copy_from; merge skips trakt_settings and track_preference unless requested in sections) or updating specific values (changes: {section: {key: value}}). Pass null to delete a key."""
        return core.nuvio_cfg.plan_settings(targets, platform, copy_from, sections, changes, mode)

    @tool(READ)
    def list_nuvio_collections(target: str) -> dict[str, Any]:
        """List custom collections for a Nuvio profile."""
        return core.nuvio_cfg.list_collections(target)

    @tool(PREVIEW)
    def plan_nuvio_collections(
        targets: list[str],
        copy_from: str | None = None,
        collections: list[dict[str, Any]] | None = None,
        mode: Literal["replace", "merge"] = "replace",
    ) -> dict[str, Any]:
        """Preview copying (copy_from) or setting custom collections for one or more Nuvio profiles."""
        return core.nuvio_cfg.plan_collections(targets, copy_from, collections, mode)

    @tool(PREVIEW)
    def plan_nuvio_profile(
        target: str,
        name: str | None = None,
        avatar_color_hex: str | None = None,
        uses_primary_addons: bool | None = None,
        uses_primary_plugins: bool | None = None,
        avatar_id: str | None = None,
        avatar_url: str | None = None,
        clear_avatar_url: bool = False,
    ) -> dict[str, Any]:
        """Preview editing a Nuvio profile (name, #RRGGBB color, avatar, or primary addon/plugin inheritance), with backup and restore support."""
        return core.nuvio_cfg.plan_profile(
            target,
            name,
            avatar_color_hex,
            uses_primary_addons,
            uses_primary_plugins,
            avatar_id,
            avatar_url,
            clear_avatar_url,
        )

    @tool(PREVIEW)
    def export_nuvio_backup(account: str, backup_path: str) -> dict[str, Any]:
        """Export a full native backup of a Nuvio account (profiles, addons, library, watched, progress, settings, and collections) to a local 0600 file, returning only the path and counts."""
        return core.nuvio_cfg.export_backup(account, Path(backup_path))

    @tool(PREVIEW)
    def plan_restore_nuvio_backup(account: str, backup_path: str) -> dict[str, Any]:
        """Preview restoring a native Nuvio backup from a local file. Saves a full backup of the current state before applying so it can be undone with plan_restore_change."""
        return core.nuvio_cfg.plan_restore_backup(account, Path(backup_path))

    @tool(READ)
    def upcoming_episodes(
        person: str | None = None,
        days: Annotated[int, Field(ge=1, le=90)] = 14,
        recent_days: Annotated[int, Field(ge=0, le=30)] = 7,
        refresh: bool | None = None,
    ) -> dict[str, Any]:
        """Recently aired unwatched episodes and upcoming releases for followed or library series, plus upcoming seasons."""
        return core.watch.upcoming(person, days, recent_days, refresh)

    @tool(LOCAL_DELETE)
    def watch_rebuild(
        person: str | None = None,
        keep_real_plays: bool = True,
        refresh_metadata: bool = False,
    ) -> dict[str, Any]:
        """Rebuild the local watch log by resyncing sources. keep_real_plays=True preserves accumulated real Stremio minutes; False permanently deletes them."""
        return core.watch.rebuild(person, keep_real_plays, refresh_metadata)

    @tool(LOCAL)
    def watch_exclude(
        title: str,
        person: str,
        episodes: list[str] | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Exclude a title (or specific episodes) from history, stats, comparisons, continue watching, and upcoming releases for a person (or '*' for everyone), without modifying Stremio, Nuvio, or Trakt."""
        return core.watch.exclude(title, person, episodes, note)

    @tool(LOCAL)
    def watch_include(title: str, person: str) -> dict[str, Any]:
        """Remove a local exclusion so the title counts in stats and views again."""
        return core.watch.include(title, person)

    @tool(READ)
    def watch_exclusions() -> dict[str, Any]:
        """List active local exclusions in the watch log."""
        return core.watch.exclusions()

    # Community advisor, guides & recommendations ----------------------------

    @tool(READ)
    def search_community(
        query: str,
        topic: Literal["setup", "media", "all"] = "setup",
        subreddits: list[str] | None = None,
        period: Literal["month", "year", "all"] = "year",
        sort: Literal["score", "recent"] = "score",
        limit: Annotated[int, Field(ge=1, le=25)] = 10,
    ) -> dict[str, Any]:
        """Search Reddit communities for Stremio/Nuvio/debrid setup advice (topic='setup': StremioAddons, Stremio, Nuvio, RealDebrid, TorBoxApp, Easynews) or movie/TV/anime recommendations (topic='media': MovieSuggestions, televisionsuggestions, Animesuggest, ifyoulikeblank)."""
        return core.advisor.search_community(query, topic, subreddits, period, sort, limit)

    @tool(READ)
    def read_community_thread(
        post_id: str,
        limit: Annotated[int, Field(ge=1, le=40)] = 15,
    ) -> dict[str, Any]:
        """Read a Reddit thread body and its highest-voted comments by post_id or thread URL."""
        return core.advisor.read_community_thread(post_id, limit)

    @tool(READ)
    def search_guides(
        query: str,
        limit: Annotated[int, Field(ge=1, le=20)] = 10,
    ) -> dict[str, Any]:
        """Search curated Stremio/Nuvio guides (Viren070's guides sitemap plus AIOStreams, NuvioTV, NuvioTVSmart, and AIOManager docs)."""
        return core.advisor.search_guides(query, limit)

    @tool(READ)
    def read_guide(
        url: str,
        max_chars: Annotated[int, Field(ge=500, le=20000)] = 8000,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> dict[str, Any]:
        """Read clean text/Markdown from a curated guide URL returned by search_guides (allowlisted domains only)."""
        return core.advisor.read_guide(url, max_chars, offset)

    @tool(READ)
    def similar_titles(
        title: str,
        person: str | None = None,
        limit: Annotated[int, Field(ge=1, le=30)] = 12,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Find TMDB recommendations and similar movies/shows for a seed title. When person is given, filters out titles they already watched or have in their library."""
        return core.advisor.similar_titles(title, person, limit, language)

    return server
