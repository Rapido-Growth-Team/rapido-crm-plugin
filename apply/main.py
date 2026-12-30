"""`python -m apply launch|stop`: make one approved CRM proposal live inside Bob's sandbox.

Bob's kernel has already checked the human approval (plan_hash) and READ & WRITE access.
The approved proposal arrives in BOB_PROPOSAL_FILE; outcomes are written to BOB_RESULT_DIR/result.json.
Exclusive local launch journal files are stored under BOB_DATA_DIR/.crm-state (or ./.crm-state locally).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.gwoscrm import launches  # noqa: E402
from tools.gwoscrm.errors import CRMError  # noqa: E402
from tools.gwoscrm.planning import ACCOUNTS  # noqa: E402
from tools.gwoscrm.settings import load_settings  # noqa: E402


def _write_result(result_dir: str | None, payload: dict) -> None:
    if not result_dir:
        return
    folder = Path(result_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "result.json"
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, target)


def _positive_int(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise CRMError("ARGUMENT", "Campaign ID must be a positive integer.")
    return value


def _load_proposal(env: Mapping[str, str], kind: str) -> dict:
    proposal_path = env.get("BOB_PROPOSAL_FILE")
    if not proposal_path:
        raise CRMError("APPROVAL", "BOB_PROPOSAL_FILE is required to apply an approved CRM proposal.")
    try:
        raw = Path(proposal_path).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        raise CRMError("APPROVAL", "Cannot read the approved proposal file.") from None
    if not isinstance(data, dict) or data.get("kind") != kind:
        raise CRMError("APPROVAL", f"Proposal kind does not match '{kind}'.")
    return data


def _apply_launch(plan: dict, env: Mapping[str, str], result_dir: str | None) -> tuple[int, dict]:
    spec = plan.get("spec")
    if not isinstance(spec, dict):
        raise CRMError("SPEC", "Approved launch proposal is missing a valid specification.")
    account = spec.get("account")
    if account not in ACCOUNTS:
        raise CRMError("ACCOUNT", "Select demand or supply explicitly.")
    settings = load_settings(account, Path(".env"), environ=env)
    review = launches.review(settings, spec)
    data_dir = Path(env.get("BOB_DATA_DIR") or ".")
    state_dir = data_dir / ".crm-state"
    receipt = {
        "change_index": 1,
        "action": "create_push_campaign",
        "account": account,
        "plan_id": review["plan_id"],
        "approval_id": review["approval_id"],
        "status": "pending",
    }
    _write_result(result_dir, {"receipts": [receipt], "complete": False, "summary": "Submitting approved Push launch."})
    try:
        outcome = launches.launch(settings, spec, approve=review["approval_id"], state_dir=state_dir)
    except CRMError as exc:
        receipt["status"] = "created" if exc.outcome == "created" else "unknown" if exc.outcome == "unknown" else "error"
        if exc.campaign_id is not None:
            receipt["campaign_id"] = exc.campaign_id
        if exc.http_status is not None:
            receipt["http_status"] = exc.http_status
        receipt["error"] = exc.message
        summary = f"Launch did not complete cleanly ({exc.code})."
        if exc.outcome == "unknown":
            summary = f"Launch outcome is unknown ({exc.code}); inspect CleverTap before any new launch."
        elif exc.outcome == "created" and exc.campaign_id is not None:
            summary = f"Campaign {exc.campaign_id} was created, but local journal persistence failed. Do not relaunch."
        _write_result(result_dir, {"receipts": [receipt], "complete": False, "summary": summary})
        return 2, {"ok": False, "error": {"code": exc.code, "message": exc.message, "outcome": exc.outcome, "campaign_id": exc.campaign_id}}

    receipt.update(
        status="ok",
        campaign_id=outcome["campaign_id"],
        campaign_created=True,
        delivery_verified=False,
        requested_delivery=outcome["requested_delivery"],
    )
    summary = (
        f"Created Push campaign {outcome['campaign_id']} on {account} "
        f"(requested delivery: {outcome['requested_delivery']['type']}; delivery is not verified)."
    )
    _write_result(result_dir, {"receipts": [receipt], "complete": True, "summary": summary})
    return 0, {"ok": True, "summary": summary, **outcome}


def _apply_stop(plan: dict, env: Mapping[str, str], result_dir: str | None) -> tuple[int, dict]:
    account = plan.get("account")
    if account not in ACCOUNTS:
        raise CRMError("ACCOUNT", "Select demand or supply explicitly.")
    campaign_id = _positive_int(plan.get("campaign_id"))
    settings = load_settings(account, Path(".env"), environ=env)
    review = launches.review_stop(settings, campaign_id)
    receipt = {
        "change_index": 1,
        "action": "stop_scheduled_campaign",
        "account": account,
        "campaign_id": campaign_id,
        "approval_id": review["approval_id"],
        "status": "pending",
    }
    _write_result(result_dir, {"receipts": [receipt], "complete": False, "summary": f"Submitting stop for campaign {campaign_id}."})
    try:
        outcome = launches.stop(settings, campaign_id, approve=review["approval_id"])
    except CRMError as exc:
        receipt["status"] = "unknown" if exc.outcome == "unknown" else "error"
        if exc.http_status is not None:
            receipt["http_status"] = exc.http_status
        receipt["error"] = exc.message
        summary = f"Stop outcome is unknown ({exc.code}); inspect CleverTap." if exc.outcome == "unknown" else f"Stop failed ({exc.code})."
        _write_result(result_dir, {"receipts": [receipt], "complete": False, "summary": summary})
        return 2, {"ok": False, "error": {"code": exc.code, "message": exc.message, "outcome": exc.outcome}}

    receipt.update(status="ok", stopped=outcome.get("stopped", True), state=outcome.get("state"))
    summary = f"Requested stop for campaign {campaign_id} on {account} (state: {outcome.get('state', 'unknown')}). Verify final state in CleverTap."
    _write_result(result_dir, {"receipts": [receipt], "complete": True, "summary": summary})
    return 0, {"ok": True, "summary": summary, **outcome}


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="python -m apply")
    parser.add_argument("kind", choices=["launch", "stop"])
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    result_dir = env.get("BOB_RESULT_DIR")
    try:
        plan = _load_proposal(env, args.kind)
        if args.kind == "launch":
            code, payload = _apply_launch(plan, env, result_dir)
        else:
            code, payload = _apply_stop(plan, env, result_dir)
    except CRMError as exc:
        print(f"nothing was sent: {exc.message}", file=sys.stderr)
        return 2
    except Exception:
        print("nothing was sent: unexpected failure preparing the approved CRM action.", file=sys.stderr)
        return 1
    if code == 0:
        print(payload["summary"])
    else:
        print(payload["error"]["message"], file=sys.stderr)
    return code
