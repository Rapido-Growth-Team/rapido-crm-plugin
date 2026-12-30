# Changelog

## 1

- Initial Bob plugin (`contract: ver_1.3`) foundation for CleverTap one-time mobile Push campaigns (`demand` and `supply`).
- Moved package to `tools/gwoscrm/`, entry point to `run.py`, synthetic example specs to `tests/fixtures/`, and skill to `skills/rapido-crm-plugin-push-campaign/SKILL.md`.
- Added Bob proposal/apply workflow: `launch-propose` / `launch-apply` and `stop-propose` / `stop-apply` (`writes: launch, stop`, `proposals: [launch, stop]`).
- Preserved offline `config-check` and `plan`, network-gated `estimate` (with `--dry-run`), and legacy local CLI subcommands (`launch`, `stop`) with exact-target approval IDs and `.crm-state/` duplicate-attempt guard.
- Added optional `BOB_SETTINGS` fallback for `clevertap_region` and `clevertap_timeout_seconds`.
