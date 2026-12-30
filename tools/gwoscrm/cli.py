"""JSON CLI; API estimates and explicitly approved campaign launches."""

import argparse
import json
import os
from pathlib import Path

from . import client, launches
from .errors import CRMError, invalid_spec
from .planning import ACCOUNTS, launch_payload, plan
from .settings import load_settings

MAX_SPEC_BYTES = 32768
LAUNCH_STATE_DIR = Path(".crm-state")


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)

    def error(self, message):
        # argparse's raw error can echo unrecognized arguments containing secrets.
        raise CRMError("ARGUMENT", "Invalid arguments; run python run.py --help.")


def _positive_int(raw: str) -> int:
    if not raw.isascii() or not raw.isdecimal():
        raise CRMError("ARGUMENT", "Campaign ID must be a positive integer.")
    value = int(raw)
    if value <= 0:
        raise CRMError("ARGUMENT", "Campaign ID must be a positive integer.")
    return value


def parser() -> argparse.ArgumentParser:
    root = _Parser(description="CleverTap Push plans, API reach estimates, approved campaign launches and campaign stop.")
    commands = root.add_subparsers(dest="command", required=True)
    config = commands.add_parser("config-check", help="Check local settings; never contact CleverTap.")
    config.add_argument("--account", required=True, choices=ACCOUNTS)
    config.add_argument("--env-file", type=Path, default=Path(".env"))
    local = commands.add_parser("plan", help="Validate a specification without credentials or network access.")
    local.add_argument("--spec", required=True, type=Path)
    preview = commands.add_parser("estimate", help="Connect to CleverTap for audience reach; --dry-run previews without a request.")
    preview.add_argument("--spec", required=True, type=Path)
    preview.add_argument("--env-file", type=Path, default=Path(".env"))
    preview.add_argument("--dry-run", action="store_true", help="Preview the request without contacting CleverTap.")
    execute = commands.add_parser("launch", help="Create an immediate/scheduled campaign after exact-plan approval.")
    execute.add_argument("--spec", required=True, type=Path)
    execute.add_argument("--env-file", type=Path, default=Path(".env"))
    mode = execute.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Review the real request and approval_id without API calls.")
    mode.add_argument("--approve", help="Submit the exact reviewed approval_id; can send real notifications.")
    stopper = commands.add_parser("stop", help="Stop a scheduled campaign after exact-target approval.")
    stopper.add_argument("--account", required=True, choices=ACCOUNTS)
    stopper.add_argument("--campaign-id", required=True, type=_positive_int)
    stopper.add_argument("--env-file", type=Path, default=Path(".env"))
    stop_mode = stopper.add_mutually_exclusive_group(required=True)
    stop_mode.add_argument("--dry-run", action="store_true", help="Review the stop request and approval_id without API calls.")
    stop_mode.add_argument("--approve", help="Submit the exact reviewed approval_id to stop the campaign.")
    launch_prop = commands.add_parser("launch-propose", help="Save a Push campaign launch proposal for human approval; makes no API calls.")
    launch_prop.add_argument("--spec", required=True, type=Path)
    launch_prop.add_argument("--rationale", default="", help="Optional business rationale for launching this campaign.")
    launch_prop.add_argument("--env-file", type=Path, default=Path(".env"))
    stop_prop = commands.add_parser("stop-propose", help="Save a scheduled-campaign stop proposal for human approval; makes no API calls.")
    stop_prop.add_argument("--account", required=True, choices=ACCOUNTS)
    stop_prop.add_argument("--campaign-id", required=True, type=_positive_int)
    stop_prop.add_argument("--rationale", default="", help="Optional business rationale for stopping this campaign.")
    stop_prop.add_argument("--env-file", type=Path, default=Path(".env"))
    return root


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise invalid_spec()
        result[key] = value
    return result


def read_spec(path: Path) -> object:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_SPEC_BYTES + 1)
    except OSError:
        raise CRMError("SPEC", "Cannot read the selected specification file.") from None
    if len(raw) > MAX_SPEC_BYTES:
        raise CRMError("SPEC", "Specification exceeds the supported size.")
    try:
        return json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, UnicodeError, RecursionError):
        raise invalid_spec() from None


def _write_proposal_result(result_dir: str | None, doc: dict) -> None:
    if not result_dir:
        return
    folder = Path(result_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "result.json"
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, target)


def _launch_proposal_body(clean: dict, plan_id: str, rationale: str, warnings: list[str]) -> str:
    audience = f"saved segment `{clean['segment_id']}`" if "segment_id" in clean else "native CQL `where` query"
    delivery = clean["delivery"]
    when = "now" if delivery["type"] == "now" else f"{delivery['at']} ({delivery['timezone']})"
    lines = [
        f"**Account:** `{clean['account']}`",
        f"**Campaign name:** {clean['name']}",
        f"**Audience:** {audience}",
        f"**Devices:** {', '.join(clean['devices'])}",
        f"**Requested delivery:** {when}",
        f"**Title:** {clean['title']}",
        f"**Body:** {clean['body']}",
        f"**Plan ID:** `{plan_id}`",
    ]
    if rationale:
        lines.append(f"**Rationale:** {rationale}")
    if warnings:
        lines.append("")
        lines.append("**Warnings:**")
        lines.extend(f"- {w}" for w in warnings)
    return "\n".join(lines)


def _stop_proposal_body(account: str, campaign_id: int, rationale: str, warnings: list[str]) -> str:
    lines = [
        f"**Account:** `{account}`",
        f"**Campaign ID:** `{campaign_id}`",
        "**Action:** Stop scheduled campaign (`POST /1/targets/stop.json`)",
    ]
    if rationale:
        lines.append(f"**Rationale:** {rationale}")
    if warnings:
        lines.append("")
        lines.append("**Warnings:**")
        lines.extend(f"- {w}" for w in warnings)
    return "\n".join(lines)


def run(args) -> dict:
    if args.command == "config-check":
        settings = load_settings(args.account, args.env_file)
        return {"operation": "config-check", "mode": "offline", **settings.summary()}
    if args.command == "stop-propose":
        settings = load_settings(args.account, args.env_file)
        warnings = [
            *settings.summary()["warnings"],
            "This proposal would stop a live/scheduled campaign in CleverTap once approved and applied via stop-apply.",
        ]
        result = {
            "operation": "stop-propose",
            "mode": "dry_run",
            "account": args.account,
            "campaign_id": args.campaign_id,
            "stop_request": {"id": args.campaign_id},
            "configuration": settings.summary(),
            "stopped": False,
            "warnings": warnings,
        }
        if settings.account_id and settings.passcode:
            result["approval_id"] = launches.review_stop(settings, args.campaign_id)["approval_id"]
        proposal = {
            "kind": "stop",
            "account": args.account,
            "campaign_id": args.campaign_id,
            "stop_request": {"id": args.campaign_id},
            "rationale": args.rationale,
            "changes": [
                {
                    "action": "stop_scheduled_campaign",
                    "account": args.account,
                    "campaign_id": args.campaign_id,
                    "rationale": args.rationale,
                }
            ],
        }
        result["proposal"] = proposal
        _write_proposal_result(os.environ.get("BOB_RESULT_DIR"), {
            "kind": "proposal",
            "title": f"Stop campaign {args.campaign_id} ({args.account})",
            "body": _stop_proposal_body(args.account, args.campaign_id, args.rationale, warnings),
            "proposal": proposal,
        })
        return result
    if args.command == "stop":
        settings = load_settings(args.account, args.env_file)
        if args.dry_run:
            return launches.review_stop(settings, args.campaign_id)
        return launches.stop(settings, args.campaign_id, approve=args.approve)
    preview = plan(read_spec(args.spec))
    if args.command == "plan":
        return preview
    settings = load_settings(preview["spec"]["account"], args.env_file)
    if args.command == "launch-propose":
        clean = preview["spec"]
        payload = launch_payload(clean)
        warnings = preview["warnings"] + settings.summary()["warnings"] + [
            "This proposal would create a real campaign once approved and applied via launch-apply. No campaign has been created.",
        ]
        result = {
            "operation": "launch-propose",
            "mode": "dry_run",
            "plan_id": preview["plan_id"],
            "account": clean["account"],
            "spec": clean,
            "launch_request": payload,
            "configuration": settings.summary(),
            "campaign_created": False,
            "warnings": warnings,
        }
        if settings.account_id and settings.passcode:
            result["approval_id"] = launches.review(settings, clean)["approval_id"]
        proposal = {
            "kind": "launch",
            "account": clean["account"],
            "plan_id": preview["plan_id"],
            "spec": clean,
            "launch_request": payload,
            "rationale": args.rationale,
            "changes": [
                {
                    "action": "create_push_campaign",
                    "account": clean["account"],
                    "name": clean["name"],
                    "devices": clean["devices"],
                    "delivery": clean["delivery"],
                    "audience_type": "segment" if "segment_id" in clean else "where",
                    "title": clean["title"],
                    "body": clean["body"],
                    "rationale": args.rationale,
                }
            ],
        }
        result["proposal"] = proposal
        _write_proposal_result(os.environ.get("BOB_RESULT_DIR"), {
            "kind": "proposal",
            "title": f"Push launch: {clean['name']} ({clean['account']})",
            "body": _launch_proposal_body(clean, preview["plan_id"], args.rationale, warnings),
            "proposal": proposal,
        })
        return result
    if args.command == "launch":
        if args.dry_run:
            return launches.review(settings, preview["spec"])
        try:
            return launches.launch(settings, preview["spec"], approve=args.approve, state_dir=LAUNCH_STATE_DIR)
        except CRMError:
            raise
        except Exception:
            raise CRMError(
                "LAUNCH_UNKNOWN", "Launch did not complete normally; inspect CleverTap and the local journal before any new launch.",
                outcome="unknown",
            ) from None
    result = {
        **preview, "operation": "estimate", "configuration": settings.summary(),
        "reach_verified": False,
    }
    if args.dry_run:
        result["warnings"] = preview["warnings"] + [
            "Request preview only: no reach estimate has been fetched and no API call was made."
        ]
        return result
    remote = client.estimate(settings, preview["spec"], authorize_live=True)
    result.update(mode="live_estimate", reach_verified=True, **remote)
    result["warnings"] = preview["warnings"] + remote["warnings"] + [
        "Reach is an estimate, not guaranteed delivery. No campaign was created."
    ]
    return result


def main(argv=None) -> int:
    try:
        result = run(parser().parse_args(argv))
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, allow_nan=False))
        return 0
    except CRMError as exc:
        error = {"code": exc.code, "message": exc.message}
        if exc.http_status is not None:
            error["http_status"] = exc.http_status
        if exc.outcome is not None:
            error["outcome"] = exc.outcome
        if exc.campaign_id is not None:
            error["campaign_id"] = exc.campaign_id
        if exc.provider:
            error["provider"] = exc.provider
        if exc.network_reason is not None:
            error["network_reason"] = exc.network_reason
        print(json.dumps({"ok": False, "error": error}))
        return 2
    except Exception:
        print(json.dumps({"ok": False, "error": {"code": "INTERNAL", "message": "CRM command failed; no automatic retry was attempted."}}))
        return 1
