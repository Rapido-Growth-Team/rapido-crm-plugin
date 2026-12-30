"""Bounded literal .env settings with explicit account selection and no secret output."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path

from .errors import CRMError
from .planning import ACCOUNTS

MAX_ENV_BYTES = 32768
DEFAULT_TIMEOUT_SECONDS = 120
MAX_TIMEOUT_SECONDS = 300
REGIONS = {
    "global": "https://api.clevertap.com",
    "eu1": "https://api.clevertap.com",
    "in1": "https://in1.api.clevertap.com",
    "sg1": "https://sg1.api.clevertap.com",
    "us1": "https://us1.api.clevertap.com",
    "aps3": "https://aps3.api.clevertap.com",
    "mec1": "https://mec1.api.clevertap.com",
}
REGION_WARNING = (
    "Region global is preserved as a local alias for https://api.clevertap.com (Europe), "
    "not universal routing. Each account's actual region remains unverified."
)


@dataclass(frozen=True)
class Settings:
    account: str
    region: str
    base_url: str
    account_id: str = field(repr=False)
    passcode: str = field(repr=False)
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS

    def summary(self) -> dict:
        return {
            "account": self.account, "region": self.region, "base_url": self.base_url,
            "account_id_configured": bool(self.account_id),
            "passcode_configured": bool(self.passcode),
            "credentials_verified": False,
            "timeout_seconds": self.timeout_seconds,
            "warnings": [REGION_WARNING] if self.region == "global" else ["Account region is unverified."],
        }


def validate_timeout(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_TIMEOUT_SECONDS:
        raise CRMError("CONFIG", "CleverTap timeout must be an integer from 1 to 300 seconds.")
    return value


def _file_values(path: Path, keys: set[str]) -> dict[str, str]:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_ENV_BYTES + 1)
    except FileNotFoundError:
        return {}
    except OSError:
        raise CRMError("CONFIG", "Cannot read the selected settings file.") from None
    if len(raw) > MAX_ENV_BYTES:
        raise CRMError("CONFIG", "Settings file exceeds the supported size.")
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise CRMError("CONFIG", "Settings file must contain UTF-8 text.") from None
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if key not in keys:
            continue
        value = value.strip()
        if not sep or key in result:
            raise CRMError("CONFIG", "Invalid or duplicate CRM setting.")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise CRMError("CONFIG", "CRM settings require literal values with matched quotes.")
            value = value[1:-1]
        result[key] = value
    return result


def _bob_settings_values(environ) -> dict[str, str]:
    raw = environ.get("BOB_SETTINGS")
    if not raw:
        return {}
    if len(raw) > MAX_ENV_BYTES:
        raise CRMError("CONFIG", "BOB_SETTINGS exceeds the supported size.")
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise CRMError("CONFIG", "BOB_SETTINGS must contain valid JSON.") from None
    if not isinstance(parsed, dict):
        raise CRMError("CONFIG", "BOB_SETTINGS must be a JSON object.")
    result = {}
    region = parsed.get("clevertap_region")
    if isinstance(region, str) and region.strip():
        result["CLEVERTAP_REGION"] = region.strip()
    timeout = parsed.get("clevertap_timeout_seconds")
    if timeout is not None and timeout != "":
        if type(timeout) is bool:
            raise CRMError("CONFIG", "CleverTap timeout must be an integer from 1 to 300 seconds.")
        result["CLEVERTAP_TIMEOUT_SECONDS"] = str(timeout)
    return result


def load_settings(account: str, env_file: Path, *, environ=None) -> Settings:
    if account not in ACCOUNTS:
        raise CRMError("ACCOUNT", "Select demand or supply explicitly.")
    prefix = account.upper() + "_CLEVERTAP_"
    keys = {"CLEVERTAP_REGION", "CLEVERTAP_BASE_URL", "CLEVERTAP_TIMEOUT_SECONDS", prefix + "ACCOUNT_ID", prefix + "PASSCODE"}
    values = _file_values(env_file, keys)
    env = os.environ if environ is None else environ
    values.update(_bob_settings_values(env))
    values.update({key: env[key] for key in keys if key in env})
    region = values.get("CLEVERTAP_REGION", "global")
    if region not in REGIONS:
        raise CRMError("CONFIG", "Unsupported CleverTap region.")
    base_url = values.get("CLEVERTAP_BASE_URL", REGIONS[region])
    # Exact known endpoints only: no custom hosts, credentials, paths, ports or redirects.
    if base_url != REGIONS[region]:
        raise CRMError("CONFIG", "CleverTap base URL must match the selected region's HTTPS endpoint.")
    account_id = values.get(prefix + "ACCOUNT_ID", "")
    passcode = values.get(prefix + "PASSCODE", "")
    raw_timeout = values.get("CLEVERTAP_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
    if not isinstance(raw_timeout, str) or not raw_timeout.isascii() or not raw_timeout.isdecimal() or len(raw_timeout) > 3:
        raise CRMError("CONFIG", "CleverTap timeout must be an integer from 1 to 300 seconds.")
    timeout = validate_timeout(int(raw_timeout))
    for credential in (account_id, passcode):
        if credential and (not credential.strip() or any(ord(c) < 33 or ord(c) > 126 for c in credential)):
            raise CRMError("CONFIG", "CRM credentials must be nonblank ASCII values without whitespace.")
    return Settings(account, region, base_url, account_id, passcode, timeout)
