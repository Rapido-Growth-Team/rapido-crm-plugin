"""Validate native CQL audience shapes without rewriting fields, values or grouping."""

from copy import deepcopy
from datetime import datetime
import math

from .errors import CRMError

OPERATORS = {
    "equals", "not_equals", "contains", "does_not_contain", "starts_with",
    "exists", "does_not_exist", "greater_than", "greater_than_equals",
    "less_than", "less_than_equals",
}
COUNT_OPERATORS = {"equals", "greater_than", "greater_than_equals", "less_than", "less_than_equals"}
EVENT_KEYS = {"event_name", "from", "to", "event_properties", "session_properties"}
COMMON_ARRAYS = {"profile_fields", "app_fields", "demographics", "technographics", "reachability"}


def _invalid(message="Invalid or unsupported CQL audience; see README.md. No filter was dropped."):
    return CRMError("AUDIENCE", message)


def _text(value):
    return (
        isinstance(value, str) and bool(value.strip()) and len(value) <= 8192
        and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    )


def _value(value, depth=0):
    if isinstance(value, list):
        return depth < 4 and 0 < len(value) <= 100 and all(_value(v, depth + 1) for v in value)
    return _text(value) or type(value) is int or (type(value) is float and math.isfinite(value))


def _conditions(conditions, *, profile=False):
    if not isinstance(conditions, list) or not 1 <= len(conditions) <= 100:
        raise _invalid()
    for condition in conditions:
        if not isinstance(condition, dict) or set(condition) - {"name", "operator", "value"}:
            raise _invalid()
        if not _text(condition.get("name")):
            raise _invalid()
        if profile and condition["name"] in ("Name", "Identity"):
            raise _invalid("CQL profile filters do not support the system Name or Identity properties.")
        operator = condition.get("operator", "equals")
        if not isinstance(operator, str) or operator not in OPERATORS:
            raise _invalid()
        if operator in ("exists", "does_not_exist"):
            if "value" in condition:
                raise _invalid()
        elif not _value(condition.get("value")):
            # Empty equality can target the whole account; never let it broaden silently.
            raise _invalid("CQL filter values must be explicit, nonblank primitives or nonempty arrays. Boolean values use strings.")


def _event(query, *, occurrence=False):
    allowed = EVENT_KEYS | ({"operator", "value"} if occurrence else set())
    if not isinstance(query, dict) or set(query) - allowed:
        raise _invalid()
    if not _text(query.get("event_name")):
        raise _invalid("An event filter needs an event name and explicit from/to dates; no window is inferred.")
    dates = []
    for key in ("from", "to"):
        value = query.get(key)
        if type(value) is not int or not 10000101 <= value <= 99991231:
            raise _invalid("Event dates must be explicit integer YYYYMMDD values.")
        try:
            dates.append(datetime.strptime(str(value), "%Y%m%d"))
        except ValueError:
            raise _invalid("Invalid event calendar date.") from None
    if dates[0] > dates[1]:
        raise _invalid("Event from date must not be after to date.")
    for key in ("event_properties", "session_properties"):
        if key in query:
            _conditions(query[key])
    if occurrence:
        _occurrence(query)


def _occurrence(query):
    if "operator" in query and (
        not isinstance(query["operator"], str) or query["operator"] not in COUNT_OPERATORS
    ):
        raise _invalid()
    if "value" in query and (type(query["value"]) is not int or query["value"] < 0):
        raise _invalid()


def _events(events):
    if not isinstance(events, list) or not 1 <= len(events) <= 100:
        raise _invalid()
    for event in events:
        _event(event, occurrence=True)


def _advanced(query):
    if not isinstance(query, dict) or not query or set(query) - {"did_all", "did_any", "did_none"}:
        raise _invalid()
    for key, block in query.items():
        if key != "did_any":
            _events(block)
        else:
            if not isinstance(block, dict) or set(block) - {"any_events", "operator", "value"}:
                raise _invalid()
            _events(block.get("any_events"))
            _occurrence(block)


def _common(query):
    if not isinstance(query, dict) or not query or set(query) - COMMON_ARRAYS - {"geo_fields", "segment_membership"}:
        raise _invalid()
    for key, value in query.items():
        if key in COMMON_ARRAYS:
            _conditions(value, profile=key == "profile_fields")
        elif key == "geo_fields":
            if not isinstance(value, list) or not 1 <= len(value) <= 100:
                raise _invalid()
            for location in value:
                if not isinstance(location, list) or not 1 <= len(location) <= 3 or not all(_text(v) for v in location):
                    raise _invalid()
        else:
            if not isinstance(value, dict) or not value or set(value) - {"include", "exclude"}:
                raise _invalid()
            for names in value.values():
                if not isinstance(names, list) or not 1 <= len(names) <= 100 or not all(_text(n) for n in names):
                    raise _invalid()


def validate_where(query: object) -> dict:
    """Return a detached native query; unsupported structures fail rather than being omitted."""
    if not isinstance(query, dict) or not query or set(query) - EVENT_KEYS - {"common_profile_properties", "advanced_query"}:
        raise _invalid()
    if EVENT_KEYS & query.keys():
        _event({k: v for k, v in query.items() if k in EVENT_KEYS})
    if "common_profile_properties" in query:
        _common(query["common_profile_properties"])
    if "advanced_query" in query:
        _advanced(query["advanced_query"])
    return deepcopy(query)
