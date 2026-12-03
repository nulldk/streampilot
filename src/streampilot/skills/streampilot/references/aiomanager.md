# AIOManager Migration

Compatibility target is AIOManager v2.0.1. Full backups use format `2.0.0` and addon library exports use `1.0`.

## Import

1. Pass the local JSON path on the MCP server machine as `backup_path` to `preview_aiomanager_import`. The summary shows which session keys can be verified, which aliases would be created, and which Nuvio profiles need mapping.
2. To rebuild links, call `list_profiles` on already authorized Nuvio accounts and pass `nuvio_links` mapping each preview link ID to a StreamPilot profile ID. To import an official Nuvio session chosen by the user, pass `nuvio_sessions` with an ID marked `session_importable` and the new account alias (one source link per new account; importing may rotate the refresh token used by AIOManager). If a valid Stremio session is already linked, map the source alias with `stremio_accounts`. Generate a new preview if any mapping changes.
3. Call `import_aiomanager` with the same path, mappings, and returned `preview_id`. Report conflicts, pending accounts, and skipped sections. Matching entries preserve existing local credentials.
4. Review `discovered_keys` and `default_choices`. The importer saves identifiable keys and reuses vault matches. When a key appears across multiple accounts, ask whether to make it the default for those accounts, a user-specified group, or leave it unset. When multiple keys exist for the same provider, ask which applies to each target. Once confirmed, call `set_credential_default` with the approved alias, provider, and scopes. For a group, check `list_groups` and only create one if the user asks.

Importing saves addon URLs as manifest aliases for later installation via `plan_install_addon`. If a backup session is expired, use direct login or official device linking. Trakt requires its own authorization.

Defaults are vault preferences: pass `default_provider` to `plan_install_addon` for addon templates, or `use_default: true` to `plan_assign_credential` for Nuvio native credentials. Group conflicts show up in `list_credential_defaults` and are resolved by user choice.

## Export

Call `export_aiomanager` with a new `.json` output path. The result reports where the file was written and whether any accounts or profiles were unreachable. Exported snapshots and links open in AIOManager under **Settings → Import**.

Set `include_credentials: true` only when the user asks to include Stremio keys and vault entries. The file is always sensitive because addon URLs may embed credentials even without vault keys. Share only the path and summary in chat, and keep the JSON in a private location outside the repository.
