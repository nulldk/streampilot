"""Private credential entry and stdio server entry point."""

import argparse
import getpass
import json
import shlex
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .manager import Manager
from .providers import NUVIO, RemoteError
from .state import Store, UserError


def hidden(prompt: str) -> str:
    if not sys.stdin.isatty():
        raise UserError("Enter the credential from an interactive terminal.")
    value = getpass.getpass(prompt)
    if not value.strip():
        raise UserError("Credential is empty.")
    return value


def authorize_trakt(core: Manager, alias: str, client_id: str | None) -> dict:
    client_id = client_id or input("Trakt application Client ID: ").strip()
    if not client_id:
        raise UserError("Client ID is required.")
    client_secret = hidden("Trakt Client Secret: ")
    device = core.api.trakt_device(client_id)
    try:
        verify = urlsplit(device["verification_url"])
        if verify.scheme != "https" or verify.hostname not in {
            "auth.trakt.tv",
            "trakt.tv",
            "www.trakt.tv",
        }:
            raise ValueError
        display = device["user_code"]
        if not isinstance(display, str) or not display.replace("-", "").isalnum():
            raise ValueError
        interval = max(1, int(device["interval"]))
        expires = time.monotonic() + int(device["expires_in"])
    except (KeyError, TypeError, ValueError):
        raise UserError("Trakt returned an unexpected authorization flow.") from None
    print(f"Authorize StreamPilot at {verify.geturl()} with code {display}.", file=sys.stderr)
    while time.monotonic() + interval < expires:
        time.sleep(interval)
        try:
            token = core.api.trakt_token(
                "device/token",
                code=device["device_code"],
                client_id=client_id,
                client_secret=client_secret,
            )
            return core.save_trakt(alias, client_id, client_secret, token)
        except RemoteError as error:
            if error.status == 400:
                continue
            if error.status == 429:
                interval += 5
                continue
            if error.status in {404, 410, 418}:
                raise UserError(
                    "Trakt canceled, denied, or expired the authorization. Start linking again."
                ) from None
            raise
    raise UserError("Trakt authorization expired.")


def watch_timer_units(
    interval_minutes: int, state_dir: Path | None = None, executable: str | None = None
) -> dict[str, Any]:
    if interval_minutes < 1 or interval_minutes > 1440:
        raise UserError("Interval must be between 1 and 1440 minutes.")
    if executable:
        cmd = [executable]
    else:
        argv0 = Path(sys.argv[0])
        if argv0.name == "streampilot" and argv0.exists():
            cmd = [str(argv0.resolve())]
        else:
            cmd = [sys.executable, "-m", "streampilot.cli"]
    if state_dir is not None:
        cmd += ["--state-dir", str(state_dir.expanduser().resolve())]
    cmd += ["watch", "sync", "--if-older", str(interval_minutes)]
    exec_start = " ".join(shlex.quote(part) for part in cmd)
    service = (
        "[Unit]\n"
        "Description=Sync StreamPilot watch history\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_start}\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Periodic timer for StreamPilot watch sync\n\n"
        "[Timer]\n"
        "OnBootSec=2m\n"
        f"OnUnitActiveSec={interval_minutes}m\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return {
        "interval_minutes": interval_minutes,
        "service_name": "streampilot-watch-sync.service",
        "timer_name": "streampilot-watch-sync.timer",
        "service": service,
        "timer": timer,
        "activate_command": (
            "systemctl --user daemon-reload && "
            "systemctl --user enable --now streampilot-watch-sync.timer"
        ),
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="streampilot")
    root.add_argument(
        "--state-dir", type=Path, help="Private directory for sessions and the vault."
    )
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="Start the MCP server over stdio.")
    account = commands.add_parser("account", help="Link or unlink accounts.")
    accounts = account.add_subparsers(dest="action", required=True)
    link = accounts.add_parser("link", help="Link or re-authorize an existing account.")
    link.add_argument("provider", choices=("stremio", "nuvio"))
    link.add_argument("alias")
    inputs = link.add_mutually_exclusive_group()
    inputs.add_argument("--email", help="Password login.")
    inputs.add_argument("--auth-key", action="store_true", help="Enter a Stremio authKey.")
    inputs.add_argument("--refresh-token", action="store_true", help="Enter a Nuvio refresh token.")
    link.add_argument("--base-url", default=NUVIO, help="Nuvio instance URL.")
    link.add_argument("--publishable-key", help="Publishable key for a self-hosted Nuvio instance.")
    accounts.add_parser("list")
    profiles = accounts.add_parser("profiles")
    profiles.add_argument("account")
    forget = accounts.add_parser("forget")
    forget.add_argument("account")
    secrets = commands.add_parser("secret").add_subparsers(dest="action", required=True)
    put = secrets.add_parser("put", help="Add or rotate a key or manifest URL.")
    put.add_argument("alias")
    put.add_argument("--kind", choices=("key", "manifest", "manifest-template"), default="key")
    login = secrets.add_parser("login", help="Save a login with a hidden password.")
    login.add_argument("alias")
    login.add_argument("--service", required=True)
    login.add_argument("--user", required=True)
    login.add_argument("--host")
    login.add_argument("--port", type=int)
    login.add_argument("--ssl", action=argparse.BooleanOptionalAction, default=None)
    login.add_argument("--protocol", choices=("nntp", "easynews", "none"))
    login.add_argument("--no-verify", dest="verify", action="store_false")
    secrets.add_parser("list")
    secrets.add_parser("forget").add_argument("alias")
    trakt = commands.add_parser("trakt").add_subparsers(dest="action", required=True)
    trakt_link = trakt.add_parser("link", help="Authorize a Trakt account via device code.")
    trakt_link.add_argument("alias")
    trakt_link.add_argument("--client-id")
    watch = commands.add_parser("watch", help="Watch history and statistics.").add_subparsers(
        dest="action", required=True
    )
    watch_sync = watch.add_parser("sync", help="Update the local watch log.")
    watch_sync.add_argument("--person")
    watch_sync.add_argument(
        "--if-older",
        type=int,
        metavar="MINUTES",
        help="Only sync sources older than this many minutes (for timers).",
    )
    watch.add_parser("status", help="Status of each source and cross-platform differences.")
    watch_stats = watch.add_parser("stats", help="Watch statistics for a period.")
    watch_stats.add_argument("--person")
    watch_stats.add_argument("--period", default="30d")
    watch_rebuild = watch.add_parser("rebuild", help="Rebuild the local watch log.")
    watch_rebuild.add_argument("--person")
    watch_rebuild.add_argument(
        "--drop-real-plays",
        action="store_true",
        help="Also clear accumulated real Stremio watch minutes.",
    )
    watch_rebuild.add_argument(
        "--refresh-metadata",
        action="store_true",
        help="Clear the metadata cache before syncing.",
    )
    watch_upcoming = watch.add_parser("upcoming", help="Upcoming episodes for followed series.")
    watch_upcoming.add_argument("--person")
    watch_upcoming.add_argument("--days", type=int, default=14)
    watch_library = watch.add_parser("library", help="Unified library and My List.")
    watch_library.add_argument("--person")
    watch_library.add_argument("--kind", choices=("movie", "series"))
    watch_library.add_argument("--title")
    watch_search = watch.add_parser(
        "search", help="Search titles across Cinemeta, TMDB, Kitsu, and Trakt."
    )
    watch_search.add_argument("query")
    watch_search.add_argument("--kind", choices=("movie", "series"))
    watch_search.add_argument("--year", type=int)
    watch_timer = watch.add_parser(
        "timer",
        help="Generate (or optionally install without activating) systemd --user units for watch sync.",
    )
    watch_timer.add_argument(
        "--interval",
        type=int,
        default=10,
        metavar="MINUTES",
        help="Sync interval in minutes (default: 10).",
    )
    watch_timer.add_argument(
        "--install",
        action="store_true",
        help="Write unit files to ~/.config/systemd/user/ without activating them.",
    )
    watch_timer.add_argument(
        "--unit-dir",
        type=Path,
        help="Directory to write unit files with --install (default: ~/.config/systemd/user).",
    )
    migration = commands.add_parser("import-aiomanager", help="Preview a local AIOManager backup.")
    migration.add_argument("backup", type=Path)
    migration.add_argument(
        "--apply", action="store_true", help="Import compatible data into local state."
    )
    migration.add_argument(
        "--nuvio-link",
        action="append",
        default=[],
        metavar="ID=PROFILE",
        help="Link a backup reference to an already authorized Nuvio profile.",
    )
    migration.add_argument("--preview-id", help="Verify the ID from a previous preview.")
    migration.add_argument(
        "--stremio-account",
        action="append",
        default=[],
        metavar="ALIAS=ACCOUNT",
        help="Associate a backup account with an already linked Stremio session.",
    )
    export = commands.add_parser("export-aiomanager", help="Write an AIOManager-compatible backup.")
    export.add_argument("backup", type=Path)
    export.add_argument(
        "--include-credentials", action="store_true", help="Include Stremio and vault credentials."
    )
    export_nuvio = commands.add_parser(
        "export-nuvio", help="Write a full native backup of a Nuvio account."
    )
    export_nuvio.add_argument("account", help="Nuvio account (nuvio/<alias>).")
    export_nuvio.add_argument("backup", type=Path)
    return root


def account_command(core: Manager, args: argparse.Namespace) -> dict | list:
    if args.action == "list":
        return core.accounts()
    if args.action == "profiles":
        return core.profiles(args.account)
    if args.action == "forget":
        return core.forget_account(args.account)
    if args.provider == "stremio":
        if args.refresh_token:
            raise UserError("For Stremio, use an authKey or email and password.")
        if args.email:
            return core.link_stremio(args.alias, hidden("Stremio password: "), args.email)
        return core.link_stremio(args.alias, hidden("Stremio authKey: "))
    if args.auth_key:
        raise UserError("For Nuvio, use email and password or a refresh token.")
    if args.refresh_token:
        return core.link_nuvio(
            args.alias, None, hidden("Nuvio refresh token: "), args.base_url, args.publishable_key
        )
    email = args.email or input("Nuvio email: ").strip()
    return core.link_nuvio(
        args.alias, email, hidden("Nuvio password: "), args.base_url, args.publishable_key
    )


def parse_assignments(entries: list[str], flag: str, prefix: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for entry in entries:
        source, separator, target = entry.partition("=")
        if not separator or not source or not target.startswith(prefix) or source in result:
            raise UserError(f"Use {flag} ID={prefix}target once per reference.")
        result[source] = target
    return result


def main() -> None:
    args = parser().parse_args()
    core = Manager(Store(args.state_dir))
    try:
        if args.command == "serve":
            from .server import create_server

            create_server(core).run("stdio")
            return
        if args.command == "account":
            result = account_command(core, args)
        elif args.command == "trakt":
            result = authorize_trakt(core, args.alias, args.client_id)
        elif args.command == "watch":
            if args.action == "sync":
                stale = args.if_older * 60 if args.if_older is not None else None
                result = core.watch.sync(args.person, stale)
            elif args.action == "status":
                result = core.watch.status()
            elif args.action == "rebuild":
                result = core.watch.rebuild(
                    args.person, not args.drop_real_plays, args.refresh_metadata
                )
            elif args.action == "upcoming":
                result = core.watch.upcoming(args.person, args.days)
            elif args.action == "library":
                result = core.watch.library(args.person, args.kind, args.title)
            elif args.action == "search":
                result = core.watch.search_title(args.query, args.kind, args.year)
            elif args.action == "timer":
                result = watch_timer_units(args.interval, args.state_dir)
                if args.install:
                    unit_dir = (
                        args.unit_dir or (Path.home() / ".config/systemd/user")
                    ).expanduser()
                    unit_dir.mkdir(parents=True, exist_ok=True)
                    service_path = unit_dir / result["service_name"]
                    timer_path = unit_dir / result["timer_name"]
                    service_path.write_text(result["service"], encoding="utf-8")
                    timer_path.write_text(result["timer"], encoding="utf-8")
                    result |= {
                        "installed": True,
                        "activated": False,
                        "service_path": str(service_path),
                        "timer_path": str(timer_path),
                    }
            else:
                result = core.watch.stats(args.person, args.period)
        elif args.command == "import-aiomanager":
            from .aiomanager_import import import_backup

            result = import_backup(
                core,
                args.backup,
                apply=args.apply,
                nuvio_links=parse_assignments(args.nuvio_link, "--nuvio-link", "nuvio/"),
                stremio_accounts=parse_assignments(
                    args.stremio_account, "--stremio-account", "stremio/"
                ),
                preview_id=args.preview_id,
            )
        elif args.command == "export-aiomanager":
            from .aiomanager_export import export_backup

            result = export_backup(core, args.backup, include_credentials=args.include_credentials)
        elif args.command == "export-nuvio":
            result = core.nuvio_cfg.export_backup(args.account, args.backup)
        elif args.action == "list":
            result = core.secret_status()
        elif args.action == "login":
            result = core.save_login(
                args.alias,
                args.service,
                args.user,
                hidden("Password: "),
                args.host,
                args.port,
                args.ssl,
                args.protocol,
                args.verify,
            )
        elif args.action == "forget":
            result = core.forget_secret(args.alias)
        else:
            result = core.save_secret(
                args.alias, args.kind, hidden("Value to store in the vault: ")
            )
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (UserError, EOFError, KeyboardInterrupt) as error:
        print(str(error) or "Operation canceled.", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        core.api.http.close()


if __name__ == "__main__":
    main()
