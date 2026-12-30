"""Pure validation, campaign payloads and local plans; no I/O or credentials."""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .audiences import OPERATORS, validate_where
from .errors import CRMError, invalid_spec

ACCOUNTS = ("demand", "supply")
REQUIRED = {"account", "name", "title", "body", "devices", "delivery"}
OPTIONAL = {
    "android_channel_id", "segment_id", "where", "skip_estimate",
    "system_control_group_include", "ttl", "conversion_goal", "android", "ios",
}
ANDROID_OPTIONAL = {
    "deep_link", "subtitle", "summary", "background_image",
    "default_sound", "delivery_priority", "notification_tray_priority",
}
IOS_OPTIONAL = {"deep_link", "subtitle", "media_url", "channel_id", "default_sound"}
DELIVERY_FORMATS = ("structured", "account_string")
MAX_TTL_MINUTES = 40320  # 28 days


def _text(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= 8192
        and not any(ord(c) < 32 and c != "\n" for c in value)
        and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)
    )


def _single_line_text(value: object, *, max_len: int = 2048) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value == value.strip()
        and len(value) <= max_len
        and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    )


def _deep_link(value: object) -> bool:
    if not _single_line_text(value):
        return False
    parsed = urlsplit(value)
    return (
        bool(re.fullmatch(r"[a-z][a-z0-9+.-]*", parsed.scheme))
        and bool(parsed.netloc or parsed.path)
        and parsed.username is None
        and parsed.password is None
    )


def _https_url(value: object) -> bool:
    if not _single_line_text(value) or any(c.isspace() for c in value):
        return False
    parsed = urlsplit(value)
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
    )


def _filter_value(value: object, depth: int = 0) -> bool:
    if isinstance(value, list):
        return depth < 4 and 0 < len(value) <= 100 and all(_filter_value(v, depth + 1) for v in value)
    return _single_line_text(value, max_len=8192) or type(value) is int or (type(value) is float and math.isfinite(value))


def _validate_ttl(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"ttl_type", "value"}:
        raise invalid_spec()
    if value["ttl_type"] != "relative":
        raise invalid_spec()
    minutes = value["value"]
    if type(minutes) is not int or not 1 <= minutes <= MAX_TTL_MINUTES:
        raise invalid_spec()
    return {"ttl_type": "relative", "value": minutes}


def _validate_conversion_goal(value: object) -> dict:
    if not isinstance(value, dict) or not {"event_name", "conversion_time"} <= value.keys():
        raise invalid_spec()
    if set(value) - {"event_name", "conversion_time", "revenue_property", "filter_type"}:
        raise invalid_spec()
    if not _single_line_text(value["event_name"]):
        raise invalid_spec()
    conv_time = value["conversion_time"]
    if not isinstance(conv_time, str) or not re.fullmatch(r"[1-9]\d{0,3}[MDH]", conv_time):
        raise invalid_spec()
    goal = {"event_name": value["event_name"], "conversion_time": conv_time}
    if "revenue_property" in value:
        if not _single_line_text(value["revenue_property"]):
            raise invalid_spec()
        goal["revenue_property"] = value["revenue_property"]
    if "filter_type" in value:
        ft = value["filter_type"]
        if not isinstance(ft, dict) or set(ft) != {"event_property"}:
            raise invalid_spec()
        props = ft["event_property"]
        if not isinstance(props, list) or not 1 <= len(props) <= 100:
            raise invalid_spec()
        for item in props:
            if not isinstance(item, dict):
                raise invalid_spec()
            if set(item) <= {"name", "operator", "value"} and "name" in item:
                name_key, value_key = "name", "value"
            elif set(item) <= {"property_name", "operator", "property_value"} and "property_name" in item:
                name_key, value_key = "property_name", "property_value"
            else:
                raise invalid_spec()
            if not _single_line_text(item.get(name_key)):
                raise invalid_spec()
            op = item.get("operator", "equals")
            if not isinstance(op, str) or op not in OPERATORS:
                raise invalid_spec()
            if op in ("exists", "does_not_exist"):
                if value_key in item:
                    raise invalid_spec()
            elif not _filter_value(item.get(value_key)):
                raise invalid_spec()
        goal["filter_type"] = {"event_property": deepcopy(props)}
    return goal


def _validate_android(value: object) -> dict:
    if not isinstance(value, dict) or not value or set(value) - ANDROID_OPTIONAL:
        raise invalid_spec()
    clean = {}
    if "deep_link" in value:
        if not _deep_link(value["deep_link"]):
            raise invalid_spec()
        clean["deep_link"] = value["deep_link"]
    for key in ("subtitle", "summary"):
        if key in value:
            if not _text(value[key]):
                raise invalid_spec()
            clean[key] = value[key]
    if "background_image" in value:
        if not _https_url(value["background_image"]):
            raise invalid_spec()
        clean["background_image"] = value["background_image"]
    if "default_sound" in value:
        if type(value["default_sound"]) is not bool:
            raise invalid_spec()
        clean["default_sound"] = value["default_sound"]
    if "delivery_priority" in value:
        if value["delivery_priority"] not in ("normal", "high"):
            raise invalid_spec()
        clean["delivery_priority"] = value["delivery_priority"]
    if "notification_tray_priority" in value:
        if value["notification_tray_priority"] not in ("default", "high", "max"):
            raise invalid_spec()
        clean["notification_tray_priority"] = value["notification_tray_priority"]
    return clean


def _validate_ios(value: object) -> dict:
    if not isinstance(value, dict) or not value or set(value) - IOS_OPTIONAL:
        raise invalid_spec()
    clean = {}
    if "deep_link" in value:
        if not _deep_link(value["deep_link"]):
            raise invalid_spec()
        clean["deep_link"] = value["deep_link"]
    for key in ("subtitle", "channel_id"):
        if key in value:
            if not _text(value[key]):
                raise invalid_spec()
            clean[key] = value[key]
    if "media_url" in value:
        if not _https_url(value["media_url"]):
            raise invalid_spec()
        clean["media_url"] = value["media_url"]
    if "default_sound" in value:
        if type(value["default_sound"]) is not bool:
            raise invalid_spec()
        clean["default_sound"] = value["default_sound"]
    return clean


def validate_spec(value: object, *, now: datetime | None = None) -> dict:
    """Return a detached canonical specification, rejecting unknown API fields."""
    if not isinstance(value, dict):
        raise invalid_spec()
    channel = value.get("channel", "push")
    if channel != "push":
        raise invalid_spec()
    if not REQUIRED <= value.keys() or value.keys() - REQUIRED - OPTIONAL - {"channel"}:
        raise invalid_spec()
    if value["account"] not in ACCOUNTS:
        raise invalid_spec()
    if not all(_text(value[k]) for k in ("name", "title", "body")):
        raise invalid_spec()
    if ("segment_id" in value) == ("where" in value):
        raise CRMError("AUDIENCE", "Provide exactly one of segment_id or where; no audience is inferred.")
    if "segment_id" in value:
        if type(value["segment_id"]) is not int or value["segment_id"] <= 0:
            raise invalid_spec()
        audience = {"segment_id": value["segment_id"]}
    else:
        audience = {"where": validate_where(value["where"])}
    devices = value["devices"]
    if (
        not isinstance(devices, list)
        or not 1 <= len(devices) <= 2
        or any(d not in ("android", "ios") for d in devices)
        or len(set(devices)) != len(devices)
    ):
        raise invalid_spec()
    if "android" in devices:
        if not _text(value.get("android_channel_id")):
            raise invalid_spec()
    elif "android_channel_id" in value or "android" in value:
        raise invalid_spec()
    if "ios" not in devices and "ios" in value:
        raise invalid_spec()

    delivery = value["delivery"]
    if not isinstance(delivery, dict):
        raise invalid_spec()
    if delivery == {"type": "now"}:
        clean_delivery = {"type": "now"}
    elif delivery.get("type") == "later" and {"type", "at", "timezone"} <= set(delivery) <= {"type", "at", "timezone", "format"}:
        at, zone = delivery["at"], delivery["timezone"]
        if not isinstance(at, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", at):
            raise invalid_spec()
        if not isinstance(zone, str) or not zone or len(zone) > 128:
            raise invalid_spec()
        if "format" in delivery and delivery["format"] not in DELIVERY_FORMATS:
            raise invalid_spec()
        try:
            local = datetime.strptime(at, "%Y-%m-%dT%H:%M")
            tz = ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise invalid_spec() from None
        aware = local.replace(tzinfo=tz)
        # Reject DST gaps and ambiguous times instead of guessing a fold.
        if aware.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != local:
            raise invalid_spec()
        if aware.utcoffset() != local.replace(tzinfo=tz, fold=1).utcoffset():
            raise invalid_spec()
        if aware <= (now if now is not None else datetime.now(timezone.utc)):
            raise invalid_spec()
        clean_delivery = {"type": "later", "at": at, "timezone": zone}
        if "format" in delivery:
            clean_delivery["format"] = delivery["format"]
    else:
        raise invalid_spec()

    result = {k: value[k] for k in ("account", "name", "title", "body")}
    result.update(audience)
    result["devices"] = sorted(devices)
    result["delivery"] = clean_delivery
    if "channel" in value:
        result["channel"] = "push"
    if "android" in devices:
        result["android_channel_id"] = value["android_channel_id"]
    for flag in ("skip_estimate", "system_control_group_include"):
        if flag in value:
            if type(value[flag]) is not bool:
                raise invalid_spec()
            result[flag] = value[flag]
    if "ttl" in value:
        result["ttl"] = _validate_ttl(value["ttl"])
    if "conversion_goal" in value:
        result["conversion_goal"] = _validate_conversion_goal(value["conversion_goal"])
    if "android" in value:
        result["android"] = _validate_android(value["android"])
    if "ios" in value:
        result["ios"] = _validate_ios(value["ios"])
    return result


def _campaign_payload(spec: object) -> dict:
    clean = validate_spec(spec)
    delivery = clean["delivery"]
    # Use the documented immediate form; a partial structured object can be rejected.
    when = "now"
    if delivery["type"] == "later":
        formatted = datetime.strptime(delivery["at"], "%Y-%m-%dT%H:%M").strftime("%Y%m%d %H:%M")
        if delivery.get("format") == "account_string":
            when = formatted
        else:
            when = {
                "type": "later",
                "delivery_date_time": [formatted],
                "delivery_timezone": "account",
            }
    content = {"title": clean["title"], "body": clean["body"]}
    platform_specific = {}
    if "android" in clean["devices"]:
        android_payload = {"wzrk_cid": clean["android_channel_id"]}
        if "android" in clean:
            android_payload.update(clean["android"])
        platform_specific["android"] = android_payload
    if "ios" in clean:
        ios_opts = clean["ios"]
        ios_payload = {}
        if "deep_link" in ios_opts:
            ios_payload["deep_link"] = ios_opts["deep_link"]
        if "subtitle" in ios_opts:
            ios_payload["wzrk_st"] = ios_opts["subtitle"]
        if "media_url" in ios_opts:
            ios_payload["ct_mediaUrl"] = ios_opts["media_url"]
        if "channel_id" in ios_opts:
            ios_payload["wzrk_cid"] = ios_opts["channel_id"]
        if "default_sound" in ios_opts:
            ios_payload["default_sound"] = ios_opts["default_sound"]
        if ios_payload:
            platform_specific["ios"] = ios_payload
    if platform_specific:
        content["platform_specific"] = platform_specific
    payload = {
        "name": clean["name"],
        "target_mode": "push",
        **({"segment": clean["segment_id"]} if "segment_id" in clean else {"where": clean["where"]}),
        "content": content,
        "devices": clean["devices"],
        "when": when,
        "respect_frequency_caps": True,
        "send_to_all_devices": False,
    }
    if "system_control_group_include" in clean:
        payload["system_control_group_include"] = clean["system_control_group_include"]
    if "ttl" in clean:
        payload["ttl"] = deepcopy(clean["ttl"])
    if "conversion_goal" in clean:
        payload["conversion_goal"] = deepcopy(clean["conversion_goal"])
    return payload


def estimate_payload(spec: object) -> dict:
    return {**_campaign_payload(spec), "estimate_only": True}


def launch_payload(spec: object) -> dict:
    """Construct a live-create payload; callers must review and approve before submission."""
    clean = validate_spec(spec)
    payload = {**_campaign_payload(clean), "estimate_only": False, "draft": False}
    if clean.get("skip_estimate") is True:
        payload["skip_estimate"] = True
    return payload


def plan(spec: object) -> dict:
    clean = validate_spec(spec)
    digest = hashlib.sha256(json.dumps(clean, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    warnings = ["Local plan only; launching is a separate operation requiring approval."]
    if "segment_id" in clean:
        warnings.append("Saved-segment ownership and processing have not been independently inspected.")
    else:
        warnings.append("Custom property names, stored value types and audience semantics have not been verified in this account.")
        if "event_name" not in clean["where"]:
            warnings.append(
                "CleverTap documents an omitted base event as all events over the past 365 days for campaign targeting. "
                "The tool did not insert a specific base event or date range."
            )
    if clean["delivery"]["type"] == "later":
        warnings.append(
            "The supplied timezone must match the CleverTap account timezone; this has not been verified."
        )
    if clean.get("skip_estimate") is True:
        warnings.append(
            "Launch will send skip_estimate: true; CleverTap will not compute reach during creation. Run estimate separately if audience size needs verification."
        )
    return {
        "operation": "plan", "mode": "offline", "plan_id": digest,
        "spec": clean, "estimate_request": estimate_payload(clean),
        "campaign_created": False, "warnings": warnings,
    }
