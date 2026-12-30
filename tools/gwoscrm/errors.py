"""Fixed, safe errors: remote bodies and exception text never reach the CLI."""

import json
import re

MAX_ERROR_BYTES = 8192
PROVIDER_FIELDS = frozenset({
    "when", "type", "delivery_date_time", "delivery_timezone", "campaign_cutoff",
    "user_timezone_wrap_around", "dnd", "dnd_timezone", "dnd_info", "message_state",
    "event_name", "event_properties", "session_properties", "profile_fields",
    "common_profile_properties", "advanced_query", "did_all", "did_any", "did_none",
    "from", "to", "devices", "target_mode", "platform_specific", "wzrk_cid", "segment",
    "content", "title", "body", "estimate_only", "draft", "respect_frequency_caps", "send_to_all_devices",
    "skip_estimate", "ttl", "ttl_type", "conversion_goal", "conversion_time",
    "revenue_property", "filter_type", "event_property", "system_control_group_include",
    "deep_link", "subtitle", "summary", "background_image", "default_sound",
    "delivery_priority", "notification_tray_priority", "wzrk_st", "ct_mediaurl",
    "campaign_id",
})
PROVIDER_TERMS = frozenset({"missing", "invalid", "required", "unsupported", "unknown", "empty", "malformed", "unprocessed"})
PROVIDER_FORMATS = frozenset({"json", "non_json", "empty", "oversized", "unavailable", "unexpected_json"})


def _safe_provider(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    if isinstance(value.get("format"), str) and value["format"] in PROVIDER_FORMATS:
        result["format"] = value["format"]
    if type(value.get("code")) is int and 0 <= value["code"] <= 99999:
        result["code"] = value["code"]
    for key, allowed in (("fields_mentioned", PROVIDER_FIELDS), ("validation_terms", PROVIDER_TERMS)):
        items = value.get(key)
        if isinstance(items, list):
            safe = sorted({item for item in items if isinstance(item, str) and item in allowed})[:8]
            if safe:
                result[key] = safe
    return result


def _unique_error_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate error key")
        result[key] = value
    return result


def provider_diagnostics(value):
    """Project only numeric codes and a fixed public vocabulary; never return error text/values."""
    if isinstance(value, bytes):
        if not value:
            return {"format": "empty"}
        if len(value) > MAX_ERROR_BYTES:
            return {"format": "oversized"}
        try:
            value = json.loads(value, object_pairs_hook=_unique_error_keys)
        except (ValueError, UnicodeError, RecursionError):
            return {"format": "non_json"}
    if not isinstance(value, dict):
        return {"format": "unexpected_json"}
    words = set()
    for key in ("error", "message"):
        message = value.get(key)
        if isinstance(message, str):
            words.update(re.findall(r"[a-z_][a-z0-9_]*", message[:2048].lower()))
    return _safe_provider({
        "format": "json", "code": value.get("code"),
        "fields_mentioned": list(words & PROVIDER_FIELDS),
        "validation_terms": list(words & PROVIDER_TERMS),
    })


def provider_summary(details):
    safe = _safe_provider(details)
    parts = []
    if "code" in safe:
        parts.append("code " + str(safe["code"]))
    if safe.get("fields_mentioned"):
        parts.append("mentions " + ", ".join(safe["fields_mentioned"]))
    if safe.get("validation_terms"):
        parts.append("terms " + ", ".join(safe["validation_terms"]))
    return " Provider diagnostics: " + "; ".join(parts) + "." if parts else ""


class CRMError(Exception):
    def __init__(self, code: str, message: str, *, http_status: int | None = None, outcome: str | None = None, campaign_id: int | None = None, provider: dict | None = None, network_reason: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        self.outcome = outcome if outcome in ("unknown", "created") else None
        self.campaign_id = campaign_id if type(campaign_id) is int and campaign_id > 0 else None
        self.provider = _safe_provider(provider)
        self.network_reason = network_reason if network_reason in ("timeout", "dns", "tls_certificate", "tls", "connection", "other") else None


def http_failure(status: object, *, provider=None) -> CRMError:
    """Keep only a validated numeric HTTP status, never reason phrases or bodies."""
    status = status if type(status) is int and 100 <= status <= 599 else None
    suffix = f" (HTTP {status})" if status is not None else ""
    details = provider_summary(provider)
    if status in (401, 403):
        return CRMError("AUTH", f"CleverTap rejected the selected account credentials or permissions{suffix}." + details, http_status=status, provider=provider)
    if status == 429:
        return CRMError("RATE_LIMIT", f"CleverTap rate limit reached{suffix}; no automatic retry was attempted." + details, http_status=status, provider=provider)
    return CRMError("HTTP", f"CleverTap HTTP request failed{suffix}; no automatic retry was attempted." + details, http_status=status, provider=provider)


def invalid_spec() -> CRMError:
    return CRMError("SPEC", "Invalid campaign specification; see examples and README.md.")
