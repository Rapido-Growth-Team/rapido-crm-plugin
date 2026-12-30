# CRM — CleverTap Push (Bob Plugin)

Prepare one-time mobile Push plans for **Demand** or **Supply**, fetch reach estimates, propose and apply approved immediate/scheduled Push launches, and propose and stop approved scheduled campaigns through the CleverTap API. Python 3.11+; runtime uses only the standard library.

```bash
python run.py --help
python -m unittest discover -s tests -t .
```

`AGENTS.md` routes requests to `skills/rapido-crm-plugin-push-campaign/SKILL.md`.

## Supported in this foundation

- Offline configuration checks (`config-check`, no authentication/network).
- Validated, fingerprinted local plans targeting an existing saved segment **or native CQL audience filters** (`plan`).
- Synchronous API reach estimates (`estimate`, marked `needs: network`), plus offline request previews with `estimate --dry-run`.
- Bob proposal/apply workflow for immediate/scheduled Push creation (`launch-propose` → human approval → `launch-apply` via `bob_make_live`) with an exclusive local duplicate-attempt guard.
- Bob proposal/apply workflow for stopping a scheduled campaign (`stop-propose` → human approval → `stop-apply` via `bob_make_live`, `POST /1/targets/stop.json`).
- Legacy local CLI execution (`launch` and `stop` with `--dry-run` / `--approve <approval_id>`).

**Not implemented:** remote draft publication, delivery/report readback, identity-list sends, recurring campaigns or Journeys. Native CQL support is described below; it is not full dashboard/editor parity. A local plan or proposal creates nothing in CleverTap. Creation acknowledgement does not prove delivery, account approval, or final campaign state.

## Configuration

Secrets are declared in `package.yaml` and injected as environment variables by Bob (or loaded locally from an ignored `.env` file). Environment values override `.env`, including blank values. Do not put credentials in specifications, command arguments, or chat. Settings and specification files are bounded to 32 KiB.

Required secret names:
- `DEMAND_CLEVERTAP_ACCOUNT_ID`, `DEMAND_CLEVERTAP_PASSCODE`
- `SUPPLY_CLEVERTAP_ACCOUNT_ID`, `SUPPLY_CLEVERTAP_PASSCODE`

Optional client settings (`BOB_SETTINGS` in Bob, or env/`.env` locally):
- `clevertap_region` / `CLEVERTAP_REGION` (default: **`global`**). `global` maps to `https://api.clevertap.com`, which CleverTap documents as **Europe**, not global routing. Other supported values: `eu1`, `in1`, `sg1`, `us1`, `aps3`, `mec1`. A supplied `CLEVERTAP_BASE_URL` must exactly match its region.
- `clevertap_timeout_seconds` / `CLEVERTAP_TIMEOUT_SECONDS` (integer `1..300`, default: **120**).

The account is always explicit; Demand credentials are never used for Supply or vice versa. HTTP requests use TLS, exact known CleverTap hosts, the configured timeout, and at most 64 KiB response data; redirects, inherited HTTP proxies, and automatic retries are disabled.

Offline configuration check:

```bash
python run.py config-check --account demand
```

## Local planning and proposals — safe to run offline

Synthetic placeholder fixtures live in `tests/fixtures/` (not verified audiences):

```bash
python run.py plan --spec tests/fixtures/push-now.json
python run.py plan --spec tests/fixtures/push-scheduled.json
python run.py plan --spec tests/fixtures/push-filters.json
python run.py estimate --spec tests/fixtures/push-now.json --dry-run
python run.py launch-propose --spec tests/fixtures/push-now.json --rationale "Example proposal"
python run.py stop-propose --account demand --campaign-id 123456 --rationale "Example stop"
```

Keep real audience identifiers out of Git; tests and fixtures use synthetic values only.

### Push specifications

See `tests/fixtures/push-now.json` for the immediate example. Omitted `channel` means Push; explicit `"channel": "push"` is also accepted. Required fields:

| Field | Meaning |
| --- | --- |
| `account` | Exactly `demand` or `supply`; no default |
| `name`, `title`, `body` | Nonblank campaign name and exact Push message text |
| `segment_id` **or** `where` | Exactly one: a positive integer processed saved-segment ID, or a supported nonempty native CQL query |
| `devices` | Nonempty, unique selection from `android`, `ios` |
| `android_channel_id` | Required only when Android is selected; must already be configured in CleverTap |
| `delivery` | `{"type":"now"}` or the scheduled form below |

Scheduled delivery is `{"type":"later","at":"2099-01-01T10:00","timezone":"Asia/Kolkata"}`. Time is local, minute precision, future-dated, and interpreted in the supplied IANA zone. Ambiguous/nonexistent DST times are rejected. Optional `"format": "account_string"` emits CleverTap's flat `"YYYYMMDD HH:MM"` string instead of the default structured `when` object (`{"type":"later","delivery_date_time":[...],"delivery_timezone":"account"}`). The account-timezone API payload assumes the supplied zone matches the dashboard account timezone; **that assumption is explicitly unverified**.

Optional Push specification fields:

| Field | Meaning |
| --- | --- |
| `skip_estimate` | Launch-only boolean; sends `skip_estimate: true` on launch (never on `estimate`) so large saved-segment launches skip synchronous reach calculation |
| `system_control_group_include` | Boolean passed through to CleverTap (`true`/`false`) |
| `ttl` | Relative Push expiry: `{"ttl_type":"relative","value":240}` (minutes, `1..40320`) |
| `conversion_goal` | `{"event_name":"...","conversion_time":"4H"}` with optional `revenue_property` and `filter_type: {"event_property":[...]}` |
| `android` | Optional Android extras (only when `android` is in `devices`): `deep_link`, `subtitle`, `summary`, `background_image` (HTTPS), `default_sound`, `delivery_priority` (`normal`/`high`), `notification_tray_priority` (`default`/`high`/`max`) |
| `ios` | Optional iOS extras (only when `ios` is in `devices`): `deep_link`, `subtitle` (`wzrk_st`), `media_url` (`ct_mediaUrl`, HTTPS), `channel_id` (`wzrk_cid`), `default_sound` |

Immediate intent remains `delivery: {"type":"now"}` in the input spec; the API payload uses `"when": "now"`. Unknown fields and duplicate JSON keys are rejected. Empty audiences and whole-base fallbacks are not accepted. Text is bounded to 8,192 characters per field as an input-resource limit.

### Native audience filters (`where`)

Use CleverTap's native `where` format instead of `segment_id`. See `tests/fixtures/push-filters.json` for a combined event-window + profile-field example.

Supported native shapes:
- Base `event_name` plus explicit integer `from`/`to` dates (`YYYYMMDD`), with optional `event_properties` and `session_properties`.
- `common_profile_properties`: `profile_fields`, `app_fields`, `demographics`, `technographics`, `reachability`; native `geo_fields` arrays and `segment_membership` include/exclude name lists.
- `advanced_query.did_all` and `did_none` event lists; `did_any` with native `any_events`, optional occurrence `operator`/`value`.
- Conditions use `name`, optional `operator` (default `equals`), and explicit `value`. Operators: `equals`, `not_equals`, `contains`, `does_not_contain`, `starts_with`, `greater_than`, `greater_than_equals`, `less_than`, `less_than_equals`, plus `exists`/`does_not_exist` without a value. System `Name` and `Identity` profile filters are unsupported by CQL.

An explicit event needs both `from` and `to` dates. If the base event is omitted, CleverTap documents a default of **all events over the past 365 days**; the plan warns about this.

## Reach estimates (`estimate`)

```bash
python run.py estimate --spec path/to/reviewed-push.json
```

Posts to `/1/targets/create.json` with `estimate_only: true`. Frequency caps and last-active-device behavior are retained. Per-platform counts are not summed because Android/iOS users can overlap. Async responses and unrecognized schemas fail closed without polling or retries.

Exit codes: `0` success, `2` reviewed input/config/API error, `1` unexpected sanitized failure.

## Proposals and approved apply (`writes: launch, stop`)

In Bob, changes are always two-step:
1. `launch-propose` or `stop-propose` runs offline and leaves `result.json` (`kind: "proposal"`) in `BOB_RESULT_DIR`.
2. After a person approves the exact proposal, Bob invokes `launch-apply` (`python -m apply launch`) or `stop-apply` (`python -m apply stop`) through `bob_make_live`, passing `BOB_PROPOSAL_FILE` and `BOB_RESULT_DIR`.

Before a launch submission, an exclusive record is persisted in `.crm-state/<approval_id>.json` under `BOB_DATA_DIR` (or `.` locally). It stores only fingerprints, timestamp, state, and returned campaign ID — never credentials, copy, or audience values. Existing records block reuse of that approval, including after uncertain timeouts or crashes. On `outcome: unknown`, inspect CleverTap before any new launch; on `outcome: created`, retain the returned campaign ID and do not relaunch.

Outside Bob, the local CLI also retains `launch --spec <file> --dry-run|--approve <approval_id>` and `stop --account <account> --campaign-id <id> --dry-run|--approve <approval_id>`.

## Verification limits

Unit tests block socket access and use synthetic settings/fixtures. They do not verify live authentication, API schema compatibility, regional routing, account-approval behavior, or message delivery.

Primary references: [Campaign API](https://developer.clevertap.com/docs/create-campaign-api), [CQL](https://developer.clevertap.com/docs/clevertap-query-language), [Regions/auth headers](https://developer.clevertap.com/docs/common-api-components).
