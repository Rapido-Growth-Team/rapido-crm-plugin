"""Narrow CleverTap HTTPS transport: estimates and creation, no retries or redirects."""

import json
import re
import socket
import ssl
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .errors import CRMError, MAX_ERROR_BYTES, http_failure, provider_diagnostics, provider_summary
from .planning import ACCOUNTS, estimate_payload, launch_payload, validate_spec
from .settings import REGIONS, Settings, validate_timeout

MAX_RESPONSE_BYTES = 65536
CAMPAIGN_PATH = "/1/targets/create.json"
STOP_PATH = "/1/targets/stop.json"
STOP_STATES = frozenset({"stopped", "stopping", "pending"})


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _unique_response_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate response key")
        result[key] = value
    return result


def _read_error_diagnostics(response):
    try:
        return provider_diagnostics(response.read(MAX_ERROR_BYTES + 1))
    except Exception:
        return {"format": "unavailable"}


def _network_reason(exc):
    reason = exc.reason if isinstance(exc, URLError) else exc
    for error_type, label in (
        (TimeoutError, "timeout"), (ssl.SSLCertVerificationError, "tls_certificate"),
        (ssl.SSLError, "tls"), (socket.gaierror, "dns"), (ConnectionError, "connection"),
    ):
        if isinstance(reason, error_type):
            return label
    return "other"


def validate_settings(settings: Settings) -> None:
    """Validate account credentials, approved endpoint and timeout without network access."""
    if settings.account not in ACCOUNTS:
        raise CRMError("ACCOUNT", "Select demand or supply explicitly.")
    if settings.region not in REGIONS or settings.base_url != REGIONS[settings.region]:
        raise CRMError("CONFIG", "Unapproved CleverTap endpoint.")
    if not settings.account_id or not settings.passcode:
        raise CRMError("CONFIG", "Selected account credentials are missing.")
    validate_timeout(settings.timeout_seconds)


def validate_target(settings: Settings, spec: object) -> dict:
    """Validate an immutable target snapshot without network access."""
    clean = validate_spec(spec)
    if settings.account != clean["account"]:
        raise CRMError("ACCOUNT", "Settings and campaign account must match.")
    validate_settings(settings)
    return clean


def _post(settings: Settings, payload: dict, *, path: str = CAMPAIGN_PATH) -> dict:
    request = Request(
        settings.base_url + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-CleverTap-Account-Id": settings.account_id,
            "X-CleverTap-Passcode": settings.passcode,
        },
        method="POST",
    )
    try:
        # Avoid inherited HTTP proxies; a redirect must not forward credentials elsewhere.
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        with opener.open(request, timeout=settings.timeout_seconds) as response:
            if response.status != 200:
                raise http_failure(response.status, provider=_read_error_diagnostics(response))
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        code = exc.code
        try:
            details = _read_error_diagnostics(exc)
        finally:
            exc.close()
        raise http_failure(code, provider=details) from None
    except (URLError, OSError, TimeoutError) as exc:
        reason = _network_reason(exc)
        raise CRMError("NETWORK", f"CleverTap request did not complete ({reason}); no automatic retry was attempted.", network_reason=reason) from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise CRMError("RESPONSE", "CleverTap response exceeds the supported size.")
    try:
        result = json.loads(raw, object_pairs_hook=_unique_response_keys)
    except (ValueError, UnicodeError, RecursionError):
        raise CRMError("RESPONSE", "CleverTap returned an invalid JSON response.") from None
    if not isinstance(result, dict):
        raise CRMError("RESPONSE", "CleverTap returned an unsupported response shape.")
    return result


def estimate(settings: Settings, spec: object, *, authorize_live: bool = False) -> dict:
    if authorize_live is not True:
        raise CRMError("LIVE_DISABLED", "Reach estimation requires explicit live API authorization.")
    clean = validate_target(settings, spec)
    result = _post(settings, estimate_payload(clean))
    if result.get("status") != "success":
        details = provider_diagnostics(result)
        raise CRMError("API", "CleverTap did not report a successful estimate." + provider_summary(details), provider=details)
    counts = result.get("estimates")
    if (
        not isinstance(counts, dict) or not counts or len(counts) > 2
        or any(k not in clean["devices"] for k in counts)
        or any(type(v) is not int or v < 0 for v in counts.values())
    ):
        raise CRMError("RESPONSE", "Expected synchronous per-platform estimates; response shape is unsupported.")
    return {
        "estimates_by_platform": dict(counts),
        "warnings": ["Platform estimates are not summed: users may have devices on both platforms."],
    }


def create_campaign(settings: Settings, spec: object, *, authorize_live: bool = False) -> dict:
    """Low-level creation. CLI callers use launches.launch for review and duplicate protection."""
    if authorize_live is not True:
        raise CRMError("LIVE_DISABLED", "Campaign creation requires explicit launch authorization.")
    clean = validate_target(settings, spec)
    result = _post(settings, launch_payload(clean))
    if result.get("status") != "success":
        details = provider_diagnostics(result)
        raise CRMError("API", "CleverTap did not acknowledge campaign creation." + provider_summary(details), provider=details)
    campaign_id = result.get("id")
    if type(campaign_id) is not int or campaign_id <= 0:
        raise CRMError("RESPONSE", "CleverTap did not return a supported campaign ID; creation is unconfirmed.")
    return {
        "campaign_id": campaign_id,
        "campaign_created": True,
        "delivery_verified": False,
        "warnings": [
            "CleverTap acknowledged creation, not delivery. Approval, scheduling state and message delivery are not verified."
        ],
    }


def stop_campaign(settings: Settings, campaign_id: object, *, authorize_live: bool = False) -> dict:
    """Stop a scheduled CleverTap campaign via /1/targets/stop.json."""
    if authorize_live is not True:
        raise CRMError("LIVE_DISABLED", "Stopping a campaign requires explicit live authorization.")
    if type(campaign_id) is not int or campaign_id <= 0:
        raise CRMError("ARGUMENT", "Campaign ID must be a positive integer.")
    validate_settings(settings)
    result = _post(settings, {"id": campaign_id}, path=STOP_PATH)
    if result.get("status") != "success":
        details = provider_diagnostics(result)
        raise CRMError("API", "CleverTap did not acknowledge stopping the campaign." + provider_summary(details), provider=details)
    returned_id = result.get("campaign_id")
    if returned_id is not None and returned_id != campaign_id:
        raise CRMError("RESPONSE", "CleverTap returned a mismatched campaign ID for stop; inspect CleverTap.")
    response = {
        "campaign_id": campaign_id,
        "stopped": True,
        "warnings": [
            "CleverTap acknowledged the stop request. Verify final campaign state in the CleverTap dashboard."
        ],
    }
    state = result.get("state")
    if isinstance(state, str) and state.lower() in STOP_STATES:
        response["state"] = state.lower()
    stopped_at = result.get("stopped_at")
    if isinstance(stopped_at, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z?", stopped_at):
        response["stopped_at"] = stopped_at
    return response
