"""Exact-target launch review and a local, exclusive attempt journal."""

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from . import client
from .errors import CRMError
from .planning import launch_payload, plan
from .settings import Settings


def review(settings: Settings, spec: object) -> dict:
    """Bind review to content, audience, timing, real account and regional endpoint."""
    clean = client.validate_target(settings, spec)
    local = plan(clean)
    payload = launch_payload(clean)
    binding = {"account_id": settings.account_id, "base_url": settings.base_url, "payload": payload, "spec": clean}
    approval_id = hashlib.sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {
        "operation": "launch", "mode": "dry_run", "plan_id": local["plan_id"],
        "approval_id": approval_id, "spec": clean, "launch_request": payload,
        "configuration": settings.summary(), "campaign_created": False,
        "warnings": local["warnings"] + [
            "This request would create a real campaign. Review account, audience, content and delivery before approving.",
        ],
    }


def _write_record(handle, record):
    handle.seek(0)
    json.dump(record, handle)
    handle.truncate()
    handle.flush()
    os.fsync(handle.fileno())


def launch(settings: Settings, spec: object, *, approve: str, state_dir: Path) -> dict:
    preview = review(settings, spec)
    if not isinstance(approve, str) or not re.fullmatch(r"[0-9a-f]{64}", approve):
        raise CRMError("APPROVAL", "Provide the exact approval_id from launch --dry-run after reviewing it.")
    if not hmac.compare_digest(approve, preview["approval_id"]):
        raise CRMError("APPROVAL", "Launch approval is stale or mismatched; review the current target and plan again.")
    try:
        if state_dir.is_symlink():
            raise OSError("State directory must not be a symlink")
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        raise CRMError("STATE", "Cannot prepare the local launch journal; no API call was made.") from None
    try:
        fd = os.open(state_dir / (approve + ".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise CRMError("DUPLICATE", "This approved launch already has a local attempt record. Inspect CleverTap before any new launch.") from None
    except OSError:
        raise CRMError("STATE", "Cannot reserve the local launch journal; no API call was made.") from None

    record = {
        "approval_id": approve, "plan_id": preview["plan_id"], "status": "submitting",
        "attempted_at": datetime.now(timezone.utc).isoformat(),
    }
    with os.fdopen(fd, "w") as handle:
        try:
            _write_record(handle, record)
        except OSError:
            raise CRMError("STATE", "Cannot persist the launch reservation; no API call was made.") from None
        try:
            result = client.create_campaign(settings, preview["spec"], authorize_live=True)
        except Exception as exc:
            record["status"] = "unknown"
            try:
                _write_record(handle, record)
            except OSError:
                pass  # Existing reservation still blocks resubmission.
            code = exc.code if isinstance(exc, CRMError) else "LAUNCH_UNKNOWN"
            status = exc.http_status if isinstance(exc, CRMError) else None
            message = exc.message if isinstance(exc, CRMError) else "Campaign creation did not complete normally."
            raise CRMError(
                code, message + " Launch outcome is unconfirmed; inspect CleverTap before any new launch.",
                http_status=status, outcome="unknown", provider=exc.provider if isinstance(exc, CRMError) else None,
                network_reason=exc.network_reason if isinstance(exc, CRMError) else None,
            ) from None
        record.update(status="created", campaign_id=result["campaign_id"])
        try:
            _write_record(handle, record)
        except OSError:
            raise CRMError(
                "STATE", "CleverTap acknowledged creation but final journal persistence failed. Do not relaunch.",
                outcome="created", campaign_id=result["campaign_id"],
            ) from None
    return {
        "operation": "launch", "mode": "live_launch", "plan_id": preview["plan_id"],
        "approval_id": approve, "account": settings.account,
        "requested_delivery": preview["spec"]["delivery"],
        **result, "warnings": preview["warnings"][1:-1] + result["warnings"],
    }


def review_stop(settings: Settings, campaign_id: object) -> dict:
    """Bind stop review to the exact campaign ID, real account and regional endpoint."""
    if type(campaign_id) is not int or campaign_id <= 0:
        raise CRMError("ARGUMENT", "Campaign ID must be a positive integer.")
    client.validate_settings(settings)
    payload = {"id": campaign_id}
    binding = {
        "operation": "stop",
        "account_id": settings.account_id,
        "base_url": settings.base_url,
        "path": client.STOP_PATH,
        "payload": payload,
    }
    approval_id = hashlib.sha256(json.dumps(binding, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {
        "operation": "stop",
        "mode": "dry_run",
        "approval_id": approval_id,
        "account": settings.account,
        "campaign_id": campaign_id,
        "stop_request": payload,
        "configuration": settings.summary(),
        "stopped": False,
        "warnings": [
            "This request would stop a live/scheduled campaign in CleverTap. Verify the account and campaign ID before approving.",
        ],
    }


def stop(settings: Settings, campaign_id: object, *, approve: str) -> dict:
    preview = review_stop(settings, campaign_id)
    if not isinstance(approve, str) or not re.fullmatch(r"[0-9a-f]{64}", approve):
        raise CRMError("APPROVAL", "Provide the exact approval_id from stop --dry-run after reviewing it.")
    if not hmac.compare_digest(approve, preview["approval_id"]):
        raise CRMError("APPROVAL", "Stop approval is stale or mismatched; review the current account and campaign ID again.")
    try:
        result = client.stop_campaign(settings, campaign_id, authorize_live=True)
    except CRMError as exc:
        raise CRMError(
            exc.code, exc.message + " Stop outcome is unconfirmed; inspect CleverTap.",
            http_status=exc.http_status, outcome="unknown", provider=exc.provider,
            network_reason=exc.network_reason,
        ) from None
    except Exception:
        raise CRMError(
            "STOP_UNKNOWN", "Campaign stop did not complete normally; inspect CleverTap.",
            outcome="unknown",
        ) from None
    return {
        "operation": "stop",
        "mode": "live_stop",
        "approval_id": approve,
        "account": settings.account,
        **result,
    }
