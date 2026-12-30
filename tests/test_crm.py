"""Offline contract tests. Socket access is blocked even if a mock is missed."""

from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import socket
import ssl
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from tools.gwoscrm import cli, client, launches
from tools.gwoscrm.audiences import validate_where
from tools.gwoscrm.errors import CRMError, MAX_ERROR_BYTES, http_failure, provider_diagnostics
from tools.gwoscrm.planning import estimate_payload, launch_payload, plan, validate_spec
from tools.gwoscrm.settings import Settings, load_settings


def spec():
    return {
        "account": "demand", "name": "Test push", "segment_id": 123,
        "title": "Hello", "body": "A ride awaits 🚲", "devices": ["android", "ios"],
        "android_channel_id": "test-channel", "delivery": {"type": "now"},
    }


class OfflineCase(unittest.TestCase):
    def setUp(self):
        for target in ("socket.socket", "socket.create_connection"):
            blocker = patch(target, side_effect=AssertionError("Network is forbidden in offline tests"))
            blocker.start()
            self.addCleanup(blocker.stop)
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = self.root / "settings.env"
        self.file = self.root / "spec.json"
        self.file.write_text(json.dumps(spec()))

    def invoke(self, *args):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = cli.main(list(args))
        return code, json.loads(stream.getvalue())


class PlanningTests(OfflineCase):
    def test_immediate_requests_use_documented_now_string(self):
        for build in (estimate_payload, launch_payload):
            self.assertEqual(build(spec())["when"], "now")

    def test_exact_estimate_only_payload(self):
        self.assertEqual(estimate_payload(spec()), {
            "name": "Test push", "target_mode": "push", "segment": 123,
            "content": {"title": "Hello", "body": "A ride awaits 🚲", "platform_specific": {"android": {"wzrk_cid": "test-channel"}}},
            "devices": ["android", "ios"], "when": "now",
            "estimate_only": True, "respect_frequency_caps": True, "send_to_all_devices": False,
        })

    def test_plan_is_detached_and_offline(self):
        original = spec()
        result = plan(original)
        original["delivery"]["type"] = "recurring"
        original["devices"].clear()
        self.assertEqual(result["spec"], spec())
        self.assertEqual(result["mode"], "offline")
        self.assertFalse(result["campaign_created"])

    def test_fingerprint_is_stable_but_binds_account_content_and_schedule(self):
        original = spec()
        digest = plan(original)["plan_id"]
        reordered = dict(reversed(list(original.items())))
        reordered["devices"] = ["ios", "android"]
        self.assertEqual(plan(reordered)["plan_id"], digest)
        for key, value in (("account", "supply"), ("body", "Different"), ("segment_id", 456)):
            updated = {**original, key: value}
            self.assertNotEqual(plan(updated)["plan_id"], digest)

    def test_rejects_missing_and_unknown_fields(self):
        for key in spec():
            value = spec()
            del value[key]
            with self.subTest(missing=key), self.assertRaises(CRMError):
                validate_spec(value)
        for key, val in (("estimate_only", False), ("where", {}), ("draft", False), ("respect_frequency_caps", False)):
            with self.subTest(extra=key), self.assertRaises(CRMError):
                validate_spec({**spec(), key: val})

    def test_rejects_wrong_shapes_empty_strings_and_unscoped_audiences(self):
        for value in (None, [], "x", 123):
            with self.subTest(value=value), self.assertRaises(CRMError):
                validate_spec(value)
        for key, values in {
            "account": [None, "", "both", "Demand", {}],
            "segment_id": [None, 0, -1, True, "123", 1.5],
            "title": [None, " ", 123, "hello\x00"],
            "body": [[], "", "x" * 8193],
            "devices": [[], ["web"], ["android", "android"], "android", [{}]],
            "android_channel_id": [None, "", 123],
            "delivery": [None, {}, {"type": "recurring"}, {"type": "now", "at": "x"}],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(CRMError):
                    validate_spec({**spec(), key: value})

    def test_ios_does_not_need_an_android_channel(self):
        value = spec()
        value["devices"] = ["ios"]
        del value["android_channel_id"]
        self.assertNotIn("platform_specific", estimate_payload(value)["content"])
        with self.assertRaises(CRMError):
            validate_spec({**value, "android_channel_id": "unused"})

    def test_rejects_unpaired_unicode_surrogates(self):
        for key in ("name", "title", "body", "android_channel_id"):
            with self.subTest(key=key), self.assertRaises(CRMError):
                validate_spec({**spec(), key: "bad\ud800"})

    def test_scheduled_payload_and_timezone_warning(self):
        value = spec()
        value["delivery"] = {"type": "later", "at": "2099-01-01T10:00", "timezone": "Asia/Kolkata"}
        result = plan(value)
        self.assertEqual(result["estimate_request"]["when"], {
            "type": "later", "delivery_date_time": ["20990101 10:00"], "delivery_timezone": "account",
        })
        self.assertIn("account timezone", " ".join(result["warnings"]))

    def test_rejects_past_invalid_missing_or_ambiguous_schedules(self):
        for delivery in (
            {"type": "later", "at": "2020-01-01T10:00", "timezone": "UTC"},
            {"type": "later", "at": "2099-02-30T10:00", "timezone": "UTC"},
            {"type": "later", "at": "2099-01-01T10:00+05:30", "timezone": "Asia/Kolkata"},
            {"type": "later", "at": "2099-01-01T10:00", "timezone": "not-a-zone"},
            {"type": "later", "at": "2099-01-01T10:00"},
            {"type": "later", "at": "2027-03-14T02:30", "timezone": "America/New_York"},
            {"type": "later", "at": "2027-11-07T01:30", "timezone": "America/New_York"},
        ):
            with self.subTest(delivery=delivery), self.assertRaises(CRMError):
                validate_spec({**spec(), "delivery": delivery}, now=datetime(2026, 1, 1, tzinfo=timezone.utc))

    def test_schedule_equal_to_now_is_not_future(self):
        value = {**spec(), "delivery": {"type": "later", "at": "2099-01-01T10:00", "timezone": "UTC"}}
        with self.assertRaises(CRMError):
            validate_spec(value, now=datetime(2099, 1, 1, 10, tzinfo=timezone.utc))


class AudienceTests(OfflineCase):
    def custom(self, where):
        value = spec()
        del value["segment_id"]
        value["where"] = where
        return value

    def profile(self, name="City", value="Pune", operator="equals"):
        return {"common_profile_properties": {"profile_fields": [
            {"name": name, "operator": operator, "value": value}
        ]}}

    def event(self, name="App Launched"):
        return {"event_name": name, "from": 20260101, "to": 20260131}

    def test_screenshot_style_custom_property_uses_synthetic_value_without_rewriting(self):
        # This is a synthetic fixture, not the phone number in the user's screenshot.
        where = self.profile("Mobile_number", "0000000000")
        result = plan(self.custom(where))
        self.assertEqual(result["estimate_request"]["where"], where)
        self.assertNotIn("segment", result["estimate_request"])
        self.assertNotIn("event_name", result["estimate_request"]["where"])
        self.assertIn("past 365 days", " ".join(result["warnings"]))

    def test_arbitrary_fields_events_and_value_types_are_preserved(self):
        for name, value in (("City", "Pune"), ("total_rides", 3), ("average_order", 12.5), ("consent_flag", "True")):
            where = {**self.event("Any Custom Event"), **self.profile(name, value)}
            self.assertEqual(estimate_payload(self.custom(where))["where"], where)
            self.assertNotIn("past 365 days", " ".join(plan(self.custom(where))["warnings"]))

    def test_filter_arrays_and_existence_conditions(self):
        where = self.profile(value=["Pune", "Mumbai"])
        where["common_profile_properties"]["profile_fields"].append({"name": "custom_field", "operator": "exists"})
        self.assertEqual(validate_where(where), where)

    def test_event_and_session_property_filters(self):
        where = {
            **self.event("Charged"),
            "event_properties": [{"name": "Amount", "operator": "greater_than", "value": 100}],
            "session_properties": [{"name": "time_of_day", "value": ["09:00", "18:00"]}],
        }
        self.assertEqual(validate_where(where), where)

    def test_native_all_any_none_groups_and_occurrence_counts_are_preserved(self):
        where = {
            **self.profile(),
            "advanced_query": {
                "did_all": [{**self.event("App Launched"), "operator": "greater_than_equals", "value": 2}],
                "did_none": [self.event("Charged")],
                "did_any": {"any_events": [self.event("Viewed"), self.event("Searched")], "operator": "equals", "value": 3},
            },
        }
        self.assertEqual(validate_where(where), where)
        self.assertEqual(estimate_payload(self.custom(where))["where"], where)

    def test_common_native_filter_groups(self):
        where = {"common_profile_properties": {
            "app_fields": [{"name": "Make", "operator": "contains", "value": "Apple"}],
            "demographics": [{"name": "Education", "value": ["College", "Graduate"]}],
            "technographics": [{"name": "Device", "value": "Mobile"}],
            "reachability": [{"name": "has_token", "value": "True"}],
            "geo_fields": [["India", "Maharashtra", "Pune"]],
            "segment_membership": {"include": ["VIP Users"], "exclude": ["Dormant Users"]},
        }}
        self.assertEqual(validate_where(where), where)

    def test_audience_is_detached_and_fingerprint_binds_nested_filters(self):
        where = self.profile()
        original = self.custom(where)
        result = plan(original)
        digest = result["plan_id"]
        where["common_profile_properties"]["profile_fields"][0]["value"] = "Mumbai"
        self.assertEqual(result["spec"]["where"], self.profile())
        self.assertEqual(result["estimate_request"]["where"], self.profile())
        self.assertNotEqual(plan(original)["plan_id"], digest)

    def test_exactly_one_audience_is_required(self):
        for value in (
            {**spec(), "where": self.profile()},
            {k: v for k, v in spec().items() if k != "segment_id"},
        ):
            with self.assertRaises(CRMError) as error:
                validate_spec(value)
            self.assertEqual(error.exception.code, "AUDIENCE")

    def test_rejects_empty_unknown_or_malformed_query_structures(self):
        for where in (
            {}, None, [], {"where": self.profile()}, {"estimate_only": False},
            {"common_profile_properties": {}}, {"common_profile_properties": {"profile_fields": []}},
            {"common_profile_properties": {"profile_field_typo": [{"name": "City", "value": "Pune"}]}},
            {"common_profile_properties": {"geo_fields": [[]]}},
            {"common_profile_properties": {"segment_membership": {"include": []}}},
            {"advanced_query": {}}, {"advanced_query": {"did_all": []}},
            {"advanced_query": {"did_any": [self.event()]}},
            {"advanced_query": {"did_any": {"any_events": []}}},
            {"advanced_query": {"did_all": [self.profile()]}},
        ):
            with self.subTest(where=where), self.assertRaises(CRMError):
                validate_where(where)

    def test_rejects_broadening_values_and_unsupported_conditions(self):
        for value in (None, "", " ", [], ["Pune", ""], [True], True, float("nan"), float("inf"), {}):
            with self.subTest(value=value), self.assertRaises(CRMError):
                validate_where(self.profile(value=value))
        for condition in (
            {"name": "City", "operator": "unknown", "value": "Pune"},
            {"name": "City", "operator": "exists", "value": "Pune"},
            {"name": "City", "value": "Pune", "unrecognized": True},
            {"name": "Identity", "value": "example"},
            {"name": "City"},
        ):
            with self.subTest(condition=condition), self.assertRaises(CRMError):
                validate_where({"common_profile_properties": {"profile_fields": [condition]}})

    def test_event_windows_are_never_inferred_and_invalid_dates_are_rejected(self):
        for event in (
            {"event_name": "App Launched"},
            {"from": 20260101, "to": 20260131},
            {**self.event(), "from": "20260101"},
            {**self.event(), "from": 20260230},
            {**self.event(), "from": 20260201},
            {**self.event(), "to": True},
            {**self.event(), "unknown_filter": "value"},
        ):
            with self.subTest(event=event), self.assertRaises(CRMError):
                validate_where(event)

    def test_custom_query_cli_and_http_path_are_not_segment_specific(self):
        where = {**self.event("Custom Event"), **self.profile("City", "Pune")}
        self.file.write_text(json.dumps(self.custom(where)))
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=dummy-id\nDEMAND_CLEVERTAP_PASSCODE=dummy-pass\n")
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"status":"success","estimates":{"android":1}}'
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
        self.assertEqual(code, 0)
        request = json.loads(opener.open.call_args.args[0].data)
        self.assertEqual(request["where"], where)
        self.assertNotIn("segment", request)
        self.assertTrue(request["estimate_only"])
        self.assertEqual(result["estimates_by_platform"], {"android": 1})

    def test_invalid_custom_query_never_reaches_transport(self):
        self.file.write_text(json.dumps(self.custom(self.profile(value=""))))
        with patch.object(client, "build_opener") as factory:
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "AUDIENCE")
        factory.assert_not_called()


class SettingsTests(OfflineCase):
    def test_global_defaults_and_no_credentials_are_safe(self):
        settings = load_settings("demand", self.env)
        self.assertEqual(settings.region, "global")
        self.assertEqual(settings.base_url, "https://api.clevertap.com")
        self.assertFalse(settings.summary()["account_id_configured"])
        self.assertIn("Europe", settings.summary()["warnings"][0])
        self.assertEqual(settings.timeout_seconds, 120)

    def test_timeout_can_be_configured_with_environment_precedence(self):
        self.env.write_text("CLEVERTAP_TIMEOUT_SECONDS=90\n")
        self.assertEqual(load_settings("demand", self.env).timeout_seconds, 90)
        settings = load_settings("demand", self.env, environ={"CLEVERTAP_TIMEOUT_SECONDS": "75"})
        self.assertEqual(settings.timeout_seconds, 75)
        self.assertEqual(settings.summary()["timeout_seconds"], 75)
        for value in ("", "0", "301", "-1", "15.5", "private-secret"):
            with self.subTest(value=value), self.assertRaises(CRMError) as error:
                load_settings("demand", self.env, environ={"CLEVERTAP_TIMEOUT_SECONDS": value})
            self.assertEqual(error.exception.code, "CONFIG")
            self.assertNotIn("private", str(error.exception))

    def test_explicit_account_is_required(self):
        for account in (None, "", "both"):
            with self.assertRaises(CRMError):
                load_settings(account, self.env)

    def test_accounts_are_isolated_and_secrets_are_not_in_repr_or_summary(self):
        self.env.write_text(
            "DEMAND_CLEVERTAP_ACCOUNT_ID=demand-secret-id\nDEMAND_CLEVERTAP_PASSCODE=demand-secret-pass\n"
            "SUPPLY_CLEVERTAP_ACCOUNT_ID=supply-secret-id\nSUPPLY_CLEVERTAP_PASSCODE=supply-secret-pass\n"
        )
        demand = load_settings("demand", self.env)
        supply = load_settings("supply", self.env)
        self.assertEqual(demand.account_id, "demand-secret-id")
        self.assertEqual(supply.passcode, "supply-secret-pass")
        self.assertNotIn("secret", repr(demand))
        self.assertNotIn("secret", json.dumps(supply.summary()))

    def test_environment_overrides_do_not_fall_back_when_blank(self):
        self.env.write_text("DEMAND_CLEVERTAP_PASSCODE=file-secret\n")
        settings = load_settings("demand", self.env, environ={"DEMAND_CLEVERTAP_PASSCODE": ""})
        self.assertEqual(settings.passcode, "")

    def test_literal_quotes_and_no_environment_expansion(self):
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID='literal-id'\nDEMAND_CLEVERTAP_PASSCODE=\"$(touch_bad)\"\n")
        settings = load_settings("demand", self.env)
        self.assertEqual(settings.passcode, "$(touch_bad)")
        self.assertEqual(settings.account_id, "literal-id")

    def test_rejects_duplicate_malformed_and_oversized_settings(self):
        for text in (
            "CLEVERTAP_REGION=global\nCLEVERTAP_REGION=global\n",
            "DEMAND_CLEVERTAP_PASSCODE='unclosed\n",
            "DEMAND_CLEVERTAP_PASSCODE=white space\n",
            "x" * 32769,
        ):
            self.env.write_text(text)
            with self.subTest(text=text[:50]), self.assertRaises(CRMError):
                load_settings("demand", self.env)

    def test_rejects_custom_insecure_mismatched_and_credential_urls(self):
        for url in (
            "http://api.clevertap.com", "https://attacker.example", "https://api.clevertap.com/evil",
            "https://user:password@api.clevertap.com", "https://api.clevertap.com:443",
            "https://api.clevertap.com?key=secret", "https://in1.api.clevertap.com",
        ):
            self.env.write_text("CLEVERTAP_REGION=global\nCLEVERTAP_BASE_URL=" + url)
            with self.subTest(url=url), self.assertRaises(CRMError):
                load_settings("demand", self.env)

    def test_region_endpoint_must_match(self):
        self.env.write_text("CLEVERTAP_REGION=in1\nCLEVERTAP_BASE_URL=https://in1.api.clevertap.com\n")
        self.assertEqual(load_settings("demand", self.env).region, "in1")
        self.env.write_text("CLEVERTAP_REGION=unknown\n")
        with self.assertRaises(CRMError):
            load_settings("demand", self.env)

    def test_unselected_account_does_not_block_selected_settings(self):
        self.env.write_text("SUPPLY_CLEVERTAP_PASSCODE='unclosed\nDEMAND_CLEVERTAP_PASSCODE=valid\n")
        self.assertEqual(load_settings("demand", self.env).passcode, "valid")

    def test_invalid_settings_encoding_and_unreadable_path_are_sanitized(self):
        self.env.write_bytes(b"\xff")
        with self.assertRaises(CRMError):
            load_settings("demand", self.env)
        with self.assertRaises(CRMError):
            load_settings("demand", self.root)


class ClientTests(OfflineCase):
    def test_configured_timeout_is_forwarded_to_transport(self):
        settings = Settings("demand", "global", "https://api.clevertap.com", "dummy-id", "dummy-pass", timeout_seconds=75)
        opener = self.opener({"status": "success", "estimates": {"android": 0}})
        with patch.object(client, "build_opener", return_value=opener):
            client.estimate(settings, spec(), authorize_live=True)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 75)

    def test_invalid_manual_timeout_is_rejected_before_network(self):
        for value in (0, 301, True, 1.5, "private-secret"):
            settings = Settings("demand", "global", "https://api.clevertap.com", "dummy-id", "dummy-pass", timeout_seconds=value)
            with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError) as error:
                client.estimate(settings, spec(), authorize_live=True)
            self.assertEqual(error.exception.code, "CONFIG")
            factory.assert_not_called()

    def test_default_timeout_allows_the_observed_estimate_latency(self):
        opener = self.opener({"status": "success", "estimates": {"android": 0}})
        context = opener.open.return_value
        def slow_estimate(request, *, timeout):
            # Represents the observed ~19s response without sleeping or using the network.
            if timeout < 20:
                raise TimeoutError("Synthetic estimate exceeds the client deadline")
            return context
        opener.open.side_effect = slow_estimate
        with patch.object(client, "build_opener", return_value=opener):
            result = client.estimate(self.settings(), spec(), authorize_live=True)
        self.assertEqual(result["estimates_by_platform"], {"android": 0})

    def settings(self, account="demand"):
        return Settings(account, "global", "https://api.clevertap.com", "dummy-id", "dummy-pass")

    def opener(self, value=None, *, raw=None, status=200):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = status
        response.read.return_value = raw if raw is not None else json.dumps(value).encode()
        return opener

    def test_explicit_live_gate_before_network(self):
        with patch.object(client, "build_opener") as factory:
            for authorization in (False, None, 1, "true"):
                with self.assertRaises(CRMError) as error:
                    client.estimate(self.settings(), spec(), authorize_live=authorization)
                self.assertEqual(error.exception.code, "LIVE_DISABLED")
            factory.assert_not_called()

    def test_request_exact_safe_payload_headers_timeout_and_bounded_read(self):
        opener = self.opener({"status": "success", "estimates": {"android": 10, "ios": 8}, "secret_field": "not-returned"})
        with patch.object(client, "build_opener", return_value=opener) as factory:
            result = client.estimate(self.settings(), spec(), authorize_live=True)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.clevertap.com/1/targets/create.json")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), estimate_payload(spec()))
        self.assertEqual(request.get_header("X-clevertap-account-id"), "dummy-id")
        self.assertEqual(request.get_header("X-clevertap-passcode"), "dummy-pass")
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 120})
        opener.open.assert_called_once()
        opener.open.return_value.__enter__.return_value.read.assert_called_once_with(65537)
        self.assertEqual(factory.call_args.args[0].proxies, {})
        self.assertIsInstance(factory.call_args.args[1], client._NoRedirect)
        self.assertEqual(result["estimates_by_platform"], {"android": 10, "ios": 8})
        self.assertNotIn("secret_field", result)
        self.assertNotIn("total", result)

    def test_mismatched_account_and_endpoint_fail_before_network(self):
        for settings in (
            self.settings("supply"),
            Settings("demand", "global", "https://attacker.example", "id", "pass"),
            Settings("demand", "global", "https://api.clevertap.com", "", ""),
        ):
            with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError):
                client.estimate(settings, spec(), authorize_live=True)
            factory.assert_not_called()

    def test_cannot_override_estimate_flag_at_transport_boundary(self):
        with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError):
            client.estimate(self.settings(), {**spec(), "estimate_only": False}, authorize_live=True)
        factory.assert_not_called()

    def test_redirects_are_not_followed(self):
        self.assertIsNone(client._NoRedirect().redirect_request(None, None, 302, "", {}, "https://attacker.example"))

    def test_http_failures_are_sanitized_and_never_retried(self):
        for status, expected in ((401, "AUTH"), (403, "AUTH"), (429, "RATE_LIMIT"), (500, "HTTP"), (302, "HTTP")):
            opener = self.opener()
            opener.open.side_effect = HTTPError("https://secret.example", status, "sensitive", {}, io.BytesIO(b"secret-body"))
            with self.subTest(status=status), patch.object(client, "build_opener", return_value=opener), self.assertRaises(CRMError) as error:
                client.estimate(self.settings(), spec(), authorize_live=True)
            self.assertEqual(error.exception.code, expected)
            self.assertNotIn("secret", str(error.exception))
            opener.open.assert_called_once()

    def test_network_failures_are_sanitized(self):
        for exception in (URLError("secret-host"), TimeoutError("secret"), OSError("secret")):
            opener = self.opener()
            opener.open.side_effect = exception
            with patch.object(client, "build_opener", return_value=opener), self.assertRaises(CRMError) as error:
                client.estimate(self.settings(), spec(), authorize_live=True)
            self.assertEqual(error.exception.code, "NETWORK")
            self.assertNotIn("secret", str(error.exception))
            opener.open.assert_called_once()

    def test_rejects_untrusted_response_shapes_and_echoed_messages(self):
        for value in (
            [], {"status": "fail", "error": "secret"}, {"status": "partial"},
            {"status": "success", "id": 123}, {"status": "success", "req_id": "async"},
            {"status": "success", "estimates": {}},
            {"status": "success", "estimates": {"android": True}},
            {"status": "success", "estimates": {"android": -1}},
            {"status": "success", "estimates": {"android": "10"}},
            {"status": "success", "estimates": {"web": 10}},
        ):
            with self.subTest(value=value), patch.object(client, "build_opener", return_value=self.opener(value)), self.assertRaises(CRMError):
                client.estimate(self.settings(), spec(), authorize_live=True)

    def test_oversized_invalid_json_and_non_200_responses(self):
        for raw, status in ((b"x" * 65537, 200), (b"not-json", 200), (b"\xff", 200), (b"{}", 201)):
            with self.subTest(status=status), patch.object(client, "build_opener", return_value=self.opener(raw=raw, status=status)), self.assertRaises(CRMError):
                client.estimate(self.settings(), spec(), authorize_live=True)

    def test_duplicate_response_fields_are_rejected(self):
        raw = b'{"status":"fail","status":"success","estimates":{"android":10}}'
        with patch.object(client, "build_opener", return_value=self.opener(raw=raw)), self.assertRaises(CRMError) as error:
            client.estimate(self.settings(), spec(), authorize_live=True)
        self.assertEqual(error.exception.code, "RESPONSE")

    def test_zero_reach_is_valid(self):
        with patch.object(client, "build_opener", return_value=self.opener({"status": "success", "estimates": {"android": 0}})):
            self.assertEqual(client.estimate(self.settings(), spec(), authorize_live=True)["estimates_by_platform"], {"android": 0})


class CLITests(OfflineCase):
    def test_provider_validation_metadata_survives_without_free_form_text(self):
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=dummy-id\nDEMAND_CLEVERTAP_PASSCODE=dummy-pass\n")
        # Synthetic error text, not a captured private response.
        body = json.dumps({"status": "fail", "code": 400,
            "error": "Error in when object. Missing delivery_timezone. dummy-pass private-audience-value"}).encode()
        opener = MagicMock()
        opener.open.side_effect = HTTPError("https://private.example", 400, "private", {}, io.BytesIO(body))
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
        self.assertEqual(code, 2)
        self.assertEqual(result["error"].get("provider"), {
            "format": "json", "code": 400,
            "fields_mentioned": ["delivery_timezone", "when"], "validation_terms": ["missing"],
        })
        self.assertNotIn("dummy-pass", json.dumps(result))
        self.assertNotIn("private", json.dumps(result))

    def test_http_200_api_failure_keeps_safe_provider_metadata(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"status":"fail","code":42,"error":"Invalid where: private-audience"}'
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=dummy-id\nDEMAND_CLEVERTAP_PASSCODE=dummy-pass\n")
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "API")
        self.assertEqual(result["error"]["provider"]["code"], 42)
        self.assertNotIn("private", json.dumps(result))


    def test_plan_does_not_load_settings_or_call_api(self):
        with patch.object(cli, "load_settings", side_effect=AssertionError("No settings needed")), patch.object(client, "estimate") as remote:
            code, result = self.invoke("plan", "--spec", str(self.file))
        self.assertEqual(code, 0)
        self.assertEqual(result["mode"], "offline")
        remote.assert_not_called()

    def test_estimate_dry_run_does_not_call_api_even_with_configured_credentials(self):
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=secret-id\nDEMAND_CLEVERTAP_PASSCODE=secret-pass\n")
        with patch.object(client, "estimate") as remote:
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env), "--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(result["reach_verified"])
        self.assertTrue(result["estimate_request"]["estimate_only"])
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("estimates_by_platform", result)
        remote.assert_not_called()

    def test_estimate_calls_api_by_default_with_mock(self):
        with patch.object(client, "estimate", return_value={"estimates_by_platform": {"android": 0}, "warnings": []}) as remote:
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
        self.assertEqual(code, 0)
        self.assertEqual(result["mode"], "live_estimate")
        self.assertTrue(result["reach_verified"])
        self.assertFalse(result["campaign_created"])
        self.assertEqual(remote.call_args.kwargs, {"authorize_live": True})

    def test_default_estimate_reaches_clevertap_transport_without_opt_in_flag(self):
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=dummy-id\nDEMAND_CLEVERTAP_PASSCODE=dummy-pass\n")
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"status":"success","estimates":{"android":12,"ios":3}}'
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
        self.assertEqual(code, 0)
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.clevertap.com/1/targets/create.json")
        self.assertTrue(json.loads(request.data)["estimate_only"])
        self.assertEqual(result["estimates_by_platform"], {"android": 12, "ios": 3})
        self.assertEqual(result["mode"], "live_estimate")
        self.assertFalse(result["campaign_created"])

    def test_default_estimate_missing_credentials_fails_without_offline_fallback(self):
        with patch.object(client, "build_opener") as factory:
            code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "CONFIG")
        self.assertFalse(result["ok"])
        factory.assert_not_called()

    def test_http_status_survives_client_to_cli_without_leaking_remote_content(self):
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=dummy-id\nDEMAND_CLEVERTAP_PASSCODE=dummy-pass\n")
        for status in (302, 400, 401, 403, 404, 429, 500, 503):
            opener = MagicMock()
            opener.open.side_effect = HTTPError(
                "https://private-host.example", status, "private-reason", {},
                io.BytesIO(b'{"error":"dummy-pass private-audience-value"}'),
            )
            with self.subTest(status=status), patch.object(client, "build_opener", return_value=opener):
                code, result = self.invoke("estimate", "--spec", str(self.file), "--env-file", str(self.env))
            self.assertEqual(code, 2)
            self.assertEqual(result["error"].get("http_status"), status)
            self.assertIn(f"HTTP {status}", result["error"]["message"])
            self.assertNotIn("dummy-pass", json.dumps(result))
            self.assertNotIn("private-", json.dumps(result))
            opener.open.assert_called_once()

    def test_invalid_http_metadata_cannot_leak_as_a_status(self):
        for value in (None, True, "private-secret", 99, 600, {"secret": "value"}):
            error = http_failure(value)
            self.assertIsNone(error.http_status)
            self.assertNotIn("private", error.message)
            self.assertNotIn("secret", error.message)
        self.assertIsNone(CRMError("HTTP", "Safe message", http_status="private-secret").http_status)

    def test_non_http_failures_do_not_claim_an_http_status(self):
        code, result = self.invoke("plan", "--spec", str(self.root / "missing.json"))
        self.assertEqual(code, 2)
        self.assertNotIn("http_status", result["error"])

    def test_config_check_redacts_credentials_and_never_calls_api(self):
        self.env.write_text("SUPPLY_CLEVERTAP_ACCOUNT_ID=secret-id\nSUPPLY_CLEVERTAP_PASSCODE=secret-pass\n")
        code, result = self.invoke("config-check", "--account", "supply", "--env-file", str(self.env))
        self.assertEqual(code, 0)
        self.assertTrue(result["account_id_configured"])
        self.assertFalse(result["credentials_verified"])
        self.assertNotIn("secret", json.dumps(result))

    def test_argument_failures_do_not_echo_unknown_secrets(self):
        for args in (
            (), ("launch", "secret-pass"), ("plan", "--spec", str(self.file), "--passcode", "secret-pass"),
            ("config-check", "--account", "secret-id"),
            ("config-check",), ("plan", "--spec", str(self.file), "--authorize-live"),
        ):
            with self.subTest(args=args):
                code, result = self.invoke(*args)
                self.assertEqual(code, 2)
                self.assertNotIn("secret", json.dumps(result))

    def test_dry_run_abbreviations_and_retired_live_flag_are_not_accepted(self):
        with patch.object(client, "estimate") as remote:
            for flag in ("--dry", "--dry-ru", "--dry-run=false", "--authorize-live"):
                code, result = self.invoke("estimate", "--spec", str(self.file), flag)
                self.assertEqual(code, 2)
                self.assertEqual(result["error"]["code"], "ARGUMENT")
        remote.assert_not_called()

    def test_missing_invalid_oversized_and_duplicate_spec_files(self):
        for text in ("{", "[]", '{"account":"demand","account":"supply"}', "x" * 32769):
            self.file.write_text(text)
            code, result = self.invoke("plan", "--spec", str(self.file))
            self.assertEqual(code, 2)
            self.assertEqual(result["error"]["code"], "SPEC")
        code, result = self.invoke("plan", "--spec", str(self.root / "missing.json"))
        self.assertEqual(code, 2)

    def test_unexpected_failures_do_not_leak_details(self):
        with patch.object(cli, "run", side_effect=RuntimeError("secret traceback")):
            code, result = self.invoke("plan", "--spec", str(self.file))
        self.assertEqual(code, 1)
        self.assertEqual(result["error"]["code"], "INTERNAL")
        self.assertNotIn("secret", json.dumps(result))

    def test_unsupported_command_aliases_are_rejected(self):
        for command in ("send", "draft", "create", "templates"):
            code, _ = self.invoke(command)
            self.assertEqual(code, 2)

    def test_example_specs_validate_without_settings(self):
        fixtures = Path(__file__).resolve().parent / "fixtures"
        for path in fixtures.glob("*.json"):
            code, result = self.invoke("plan", "--spec", str(path))
            self.assertEqual(code, 0)
            self.assertTrue(result["estimate_request"]["estimate_only"])


class LaunchTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=dummy-id\nDEMAND_CLEVERTAP_PASSCODE=dummy-pass\n")
        self.settings = load_settings("demand", self.env)
        self.state = self.root / "state"
        state_patch = patch.object(cli, "LAUNCH_STATE_DIR", self.state)
        state_patch.start()
        self.addCleanup(state_patch.stop)

    def opener(self, value=None, *, exception=None):
        opener = MagicMock()
        if exception is not None:
            opener.open.side_effect = exception
        else:
            response = opener.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(value or {"status": "success", "id": 12345}).encode()
        return opener

    def approve(self, value=None):
        return launches.review(self.settings, spec() if value is None else value)["approval_id"]

    def invoke_launch(self, *mode):
        return self.invoke("launch", "--spec", str(self.file), "--env-file", str(self.env), *mode)

    def test_launch_preview_is_local_and_separate_from_estimate(self):
        with patch.object(client, "build_opener") as factory:
            code, result = self.invoke_launch("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(result["mode"], "dry_run")
        self.assertFalse(result["campaign_created"])
        self.assertFalse(result["launch_request"]["estimate_only"])
        self.assertFalse(result["launch_request"]["draft"])
        self.assertNotIn("dummy-id", json.dumps(result))
        self.assertNotIn("dummy-pass", json.dumps(result))
        self.assertEqual(len(result["approval_id"]), 64)
        self.assertFalse(self.state.exists())
        factory.assert_not_called()

    def test_launch_requires_exactly_one_mode(self):
        for mode in ((), ("--approve", self.approve(), "--dry-run"), ("--appro", self.approve())):
            with patch.object(client, "build_opener") as factory:
                code, result = self.invoke_launch(*mode)
            self.assertEqual(code, 2)
            self.assertEqual(result["error"]["code"], "ARGUMENT")
            factory.assert_not_called()

    def test_creation_payload_preserves_targeting_content_and_caps(self):
        expected = estimate_payload(spec())
        expected.update(estimate_only=False, draft=False)
        self.assertEqual(launch_payload(spec()), expected)
        self.assertTrue(expected["respect_frequency_caps"])
        self.assertFalse(expected["send_to_all_devices"])

    def test_review_binds_every_specification_change(self):
        original = self.approve()
        for key, value in (("name", "New name"), ("body", "Changed body"), ("segment_id", 456), ("android_channel_id", "other")):
            self.assertNotEqual(original, self.approve({**spec(), key: value}))
        changed = {**spec(), "delivery": {"type": "later", "at": "2099-01-01T10:00", "timezone": "UTC"}}
        self.assertNotEqual(original, self.approve(changed))

    def test_review_binds_real_account_and_endpoint_but_not_passcode_rotation(self):
        original = self.approve()
        account = Settings("demand", "global", "https://api.clevertap.com", "other-account-id", "dummy-pass")
        endpoint = Settings("demand", "in1", "https://in1.api.clevertap.com", "dummy-id", "dummy-pass")
        rotated = Settings("demand", "global", "https://api.clevertap.com", "dummy-id", "rotated-pass")
        longer_timeout = Settings("demand", "global", "https://api.clevertap.com", "dummy-id", "dummy-pass", timeout_seconds=90)
        self.assertNotEqual(original, launches.review(account, spec())["approval_id"])
        self.assertNotEqual(original, launches.review(endpoint, spec())["approval_id"])
        self.assertEqual(original, launches.review(rotated, spec())["approval_id"])
        self.assertEqual(original, launches.review(longer_timeout, spec())["approval_id"])

    def test_missing_or_mismatched_approval_fails_before_reserving_or_network(self):
        for approval in (None, "", "0" * 64, "private-secret", True):
            with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError) as error:
                launches.launch(self.settings, spec(), approve=approval, state_dir=self.state)
            self.assertEqual(error.exception.code, "APPROVAL")
            factory.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_edit_after_preview_invalidates_approval(self):
        approval = self.approve()
        self.file.write_text(json.dumps({**spec(), "body": "Changed after review"}))
        with patch.object(client, "build_opener") as factory:
            code, result = self.invoke_launch("--approve", approval)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "APPROVAL")
        factory.assert_not_called()

    def test_low_level_creation_is_gated_and_uses_correct_request(self):
        with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError):
            client.create_campaign(self.settings, spec())
        factory.assert_not_called()
        opener = self.opener()
        with patch.object(client, "build_opener", return_value=opener):
            result = client.create_campaign(self.settings, spec(), authorize_live=True)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.clevertap.com/1/targets/create.json")
        self.assertEqual(json.loads(request.data), launch_payload(spec()))
        self.assertEqual(result["campaign_id"], 12345)
        self.assertFalse(result["delivery_verified"])
        opener.open.assert_called_once()

    def test_approved_immediate_launch_returns_id_and_private_journal(self):
        approval = self.approve()
        with patch.object(client, "build_opener", return_value=self.opener()):
            code, result = self.invoke_launch("--approve", approval)
        self.assertEqual(code, 0)
        self.assertEqual(result["mode"], "live_launch")
        self.assertEqual(result["campaign_id"], 12345)
        self.assertTrue(result["campaign_created"])
        self.assertFalse(result["delivery_verified"])
        self.assertEqual(result["requested_delivery"], {"type": "now"})
        self.assertNotIn("Local plan only", " ".join(result["warnings"]))
        path = self.state / (approval + ".json")
        record = json.loads(path.read_text())
        self.assertEqual(record["status"], "created")
        self.assertEqual(record["campaign_id"], 12345)
        self.assertNotIn("dummy", path.read_text())
        self.assertNotIn("A ride awaits", path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_scheduled_launch_uses_reviewed_future_time(self):
        value = {**spec(), "delivery": {"type": "later", "at": "2099-01-01T10:00", "timezone": "Asia/Kolkata"}}
        self.file.write_text(json.dumps(value))
        opener = self.opener()
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke_launch("--approve", self.approve(value))
        self.assertEqual(code, 0)
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertEqual(payload["when"], {"type": "later", "delivery_date_time": ["20990101 10:00"], "delivery_timezone": "account"})
        self.assertEqual(result["requested_delivery"], value["delivery"])
        self.assertIn("account timezone", " ".join(result["warnings"]))

    def test_custom_audience_launch_does_not_fall_back_to_segment(self):
        value = spec()
        del value["segment_id"]
        value["where"] = {"common_profile_properties": {"profile_fields": [{"name": "City", "value": "Pune"}]}}
        opener = self.opener()
        with patch.object(client, "build_opener", return_value=opener):
            result = launches.launch(self.settings, value, approve=self.approve(value), state_dir=self.state)
        payload = json.loads(opener.open.call_args.args[0].data)
        self.assertEqual(payload["where"], value["where"])
        self.assertNotIn("segment", payload)
        self.assertTrue(result["campaign_created"])

    def test_duplicate_launch_never_resubmits(self):
        opener = self.opener()
        approval = self.approve()
        with patch.object(client, "build_opener", return_value=opener):
            self.assertEqual(self.invoke_launch("--approve", approval)[0], 0)
            code, result = self.invoke_launch("--approve", approval)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "DUPLICATE")
        opener.open.assert_called_once()

    def test_pending_reservation_blocks_concurrent_launch(self):
        approval = self.approve()
        def concurrent(settings, value, **kwargs):
            with self.assertRaises(CRMError) as error:
                launches.launch(settings, value, approve=approval, state_dir=self.state)
            self.assertEqual(error.exception.code, "DUPLICATE")
            return {"campaign_id": 12345, "campaign_created": True, "delivery_verified": False, "warnings": []}
        with patch.object(client, "create_campaign", side_effect=concurrent) as create:
            launches.launch(self.settings, spec(), approve=approval, state_dir=self.state)
        create.assert_called_once()

    def test_uncertain_timeout_is_recorded_and_blocks_retry(self):
        approval = self.approve()
        opener = self.opener(exception=TimeoutError("private-network-value"))
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke_launch("--approve", approval)
            retry_code, retry = self.invoke_launch("--approve", approval)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "NETWORK")
        self.assertEqual(result["error"]["outcome"], "unknown")
        self.assertEqual(result["error"]["network_reason"], "timeout")
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("campaign_created", result)
        self.assertEqual(retry_code, 2)
        self.assertEqual(retry["error"]["code"], "DUPLICATE")
        self.assertEqual(json.loads((self.state / (approval + ".json")).read_text())["status"], "unknown")
        opener.open.assert_called_once()

    def test_http_error_keeps_status_and_does_not_claim_no_campaign(self):
        opener = self.opener(exception=HTTPError("https://private.example", 500, "private", {}, io.BytesIO(b"dummy-pass")))
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke_launch("--approve", self.approve())
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["http_status"], 500)
        self.assertEqual(result["error"]["outcome"], "unknown")
        self.assertNotIn("dummy-pass", json.dumps(result))
        self.assertNotIn("campaign_created", result)

    def test_launch_failure_preserves_provider_details_without_releasing_journal(self):
        body = b'{"code":400,"error":"Error in when object. Missing type. private-audience"}'
        opener = self.opener(exception=HTTPError("https://private.example", 400, "private", {}, io.BytesIO(body)))
        approval = self.approve()
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke_launch("--approve", approval)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["provider"]["fields_mentioned"], ["type", "when"])
        self.assertEqual(result["error"]["outcome"], "unknown")
        self.assertNotIn("private", json.dumps(result))
        self.assertTrue((self.state / (approval + ".json")).is_file())

    def test_unexpected_or_idless_create_response_is_unconfirmed(self):
        for value in (
            {"status": "success"}, {"status": "success", "id": True},
            {"status": "success", "id": 0}, {"status": "success", "id": "private"},
            {"status": "success", "message": "Added to queue for processing"},
            {"status": "fail", "error": "private"},
        ):
            with self.subTest(value=value), patch.object(client, "build_opener", return_value=self.opener(value)), self.assertRaises(CRMError):
                client.create_campaign(self.settings, spec(), authorize_live=True)

    def test_state_failure_before_request_fails_closed(self):
        self.state.write_text("not a directory")
        with patch.object(client, "create_campaign") as create:
            code, result = self.invoke_launch("--approve", self.approve())
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "STATE")
        create.assert_not_called()

    def test_reservation_must_be_persisted_before_request(self):
        with patch.object(launches, "_write_record", side_effect=OSError("private-path")), patch.object(client, "create_campaign") as create:
            code, result = self.invoke_launch("--approve", self.approve())
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "STATE")
        self.assertNotIn("private", json.dumps(result))
        create.assert_not_called()

    def test_post_creation_journal_failure_preserves_known_campaign_id(self):
        real_write = launches._write_record
        def write(handle, record):
            if record["status"] == "created":
                raise OSError("private-state-path")
            real_write(handle, record)
        with patch.object(launches, "_write_record", side_effect=write), patch.object(client, "build_opener", return_value=self.opener()):
            code, result = self.invoke_launch("--approve", self.approve())
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["outcome"], "created")
        self.assertEqual(result["error"]["campaign_id"], 12345)
        self.assertNotIn("private", json.dumps(result))

    def test_unexpected_exception_after_reservation_is_sanitized_and_unknown(self):
        with patch.object(client, "create_campaign", side_effect=RuntimeError("private-exception")):
            code, result = self.invoke_launch("--approve", self.approve())
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["outcome"], "unknown")
        self.assertEqual(result["error"]["code"], "LAUNCH_UNKNOWN")
        self.assertNotIn("private", json.dumps(result))

    def test_cli_unexpected_launch_exception_is_unknown_not_a_no_send_claim(self):
        with patch.object(launches, "launch", side_effect=RuntimeError("private-path")):
            code, result = self.invoke_launch("--approve", self.approve())
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["outcome"], "unknown")
        self.assertNotIn("private", json.dumps(result))

    def test_idless_server_success_is_journaled_as_unknown(self):
        approval = self.approve()
        with patch.object(client, "build_opener", return_value=self.opener({"status": "success"})):
            code, result = self.invoke_launch("--approve", approval)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "RESPONSE")
        self.assertEqual(result["error"]["outcome"], "unknown")
        self.assertEqual(json.loads((self.state / (approval + ".json")).read_text())["status"], "unknown")

    def test_wrong_account_and_missing_credentials_cannot_launch(self):
        for settings in (
            Settings("supply", "global", "https://api.clevertap.com", "dummy-id", "dummy-pass"),
            Settings("demand", "global", "https://api.clevertap.com", "", ""),
        ):
            with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError):
                launches.launch(settings, spec(), approve=self.approve(), state_dir=self.state)
            factory.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_past_schedule_is_rejected_before_journal_or_network(self):
        value = {**spec(), "delivery": {"type": "later", "at": "2020-01-01T10:00", "timezone": "UTC"}}
        with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError):
            launches.launch(self.settings, value, approve=self.approve(), state_dir=self.state)
        factory.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_symlinked_state_directory_is_rejected_before_network(self):
        target = self.root / "other"
        target.mkdir()
        self.state.symlink_to(target, target_is_directory=True)
        with patch.object(client, "build_opener") as factory:
            code, result = self.invoke_launch("--approve", self.approve())
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "STATE")
        factory.assert_not_called()
        self.assertEqual(list(target.iterdir()), [])


class ProviderDiagnosticsTests(OfflineCase):
    def test_network_failure_types_are_reported_without_exception_text(self):
        for exception, expected in (
            (TimeoutError("private"), "timeout"),
            (URLError(socket.gaierror("private")), "dns"),
            (ssl.SSLCertVerificationError("private"), "tls_certificate"),
            (ssl.SSLError("private"), "tls"),
            (ConnectionRefusedError("private"), "connection"),
            (URLError("private"), "other"),
        ):
            self.assertEqual(client._network_reason(exception), expected)
        self.assertIsNone(CRMError("NETWORK", "Safe", network_reason="private-secret").network_reason)

    def test_only_allowlisted_metadata_is_returned(self):
        data = {"code": 400, "error": "Invalid when, missing type. secret-pass person@example.com 0000000000", "token": "secret-pass"}
        self.assertEqual(provider_diagnostics(data), {
            "format": "json", "code": 400, "fields_mentioned": ["type", "when"],
            "validation_terms": ["invalid", "missing"],
        })

    def test_body_limits_encoding_and_duplicate_keys_fail_closed(self):
        for raw, expected in (
            (b"", "empty"), (b"x" * (MAX_ERROR_BYTES + 1), "oversized"),
            (b"<html>private</html>", "non_json"), (b"\xff", "non_json"),
            (b'{"code":1,"code":400}', "non_json"), (b"[]", "unexpected_json"),
        ):
            self.assertEqual(provider_diagnostics(raw), {"format": expected})

    def test_untrusted_codes_and_metadata_never_become_free_form_output(self):
        for value in ("secret-code", True, -1, 100000, {"private": "value"}):
            details = provider_diagnostics({"code": value, "error": "private token"})
            self.assertEqual(details, {"format": "json"})
        error = CRMError("HTTP", "Safe", provider={"format": "private", "error": "secret", "fields_mentioned": ["when", "secret"], "validation_terms": ["missing", "secret"]})
        self.assertEqual(error.provider, {"fields_mentioned": ["when"], "validation_terms": ["missing"]})

    def test_error_body_is_read_with_a_bound_and_read_failures_keep_http_status(self):
        stream = MagicMock()
        stream.read.side_effect = OSError("private-network-error")
        opener = MagicMock()
        opener.open.side_effect = HTTPError("https://private.example", 400, "private", {}, stream)
        settings = Settings("demand", "global", "https://api.clevertap.com", "dummy-id", "dummy-pass")
        with patch.object(client, "build_opener", return_value=opener), self.assertRaises(CRMError) as error:
            client.estimate(settings, spec(), authorize_live=True)
        self.assertEqual(error.exception.http_status, 400)
        self.assertEqual(error.exception.provider, {"format": "unavailable"})
        stream.read.assert_called_once_with(MAX_ERROR_BYTES + 1)
        self.assertNotIn("private", str(error.exception))


class CLMPushFieldsTests(OfflineCase):
    def full_clm_spec(self, **overrides):
        value = {
            **spec(),
            "title": "$replacement$##w:firstNameRefined[Rider]$/replacement$ — 2 wheels?",
            "body": "Book your ride now.",
            "delivery": {"type": "later", "at": "2099-01-01T07:45", "timezone": "Asia/Kolkata", "format": "account_string"},
            "skip_estimate": True,
            "system_control_group_include": True,
            "ttl": {"ttl_type": "relative", "value": 240},
            "conversion_goal": {
                "event_name": "OrderStatus-dropped",
                "conversion_time": "4H",
                "revenue_property": "subTotal",
                "filter_type": {
                    "event_property": [{"name": "serviceName", "operator": "equals", "value": "Auto"}]
                },
            },
            "android": {
                "deep_link": "rapido://searchscreen?param=drop&serviceName=auto",
                "subtitle": "Rapido Auto",
                "summary": "Book your ride now.",
                "background_image": "https://cdn.example.com/banner.jpg",
                "default_sound": True,
                "delivery_priority": "high",
                "notification_tray_priority": "high",
            },
            "ios": {
                "deep_link": "rapido://searchscreen?param=drop&serviceName=auto",
                "subtitle": "Book your ride now.",
                "media_url": "https://cdn.example.com/banner.jpg",
                "channel_id": "promotional",
                "default_sound": True,
            },
        }
        value.update(overrides)
        return value

    def test_clm_fields_serialize_accurately_and_keep_skip_estimate_launch_only(self):
        s = self.full_clm_spec()
        est = estimate_payload(s)
        live = launch_payload(s)

        self.assertEqual(est["when"], "20990101 07:45")
        self.assertEqual(live["when"], "20990101 07:45")
        self.assertNotIn("skip_estimate", est)
        self.assertTrue(live["skip_estimate"])
        self.assertTrue(est["system_control_group_include"])
        self.assertEqual(est["ttl"], {"ttl_type": "relative", "value": 240})
        self.assertEqual(est["conversion_goal"]["event_name"], "OrderStatus-dropped")
        self.assertEqual(est["conversion_goal"]["conversion_time"], "4H")
        self.assertEqual(est["conversion_goal"]["revenue_property"], "subTotal")
        self.assertEqual(
            est["conversion_goal"]["filter_type"]["event_property"],
            [{"name": "serviceName", "operator": "equals", "value": "Auto"}],
        )
        self.assertEqual(est["content"]["platform_specific"]["android"], {
            "wzrk_cid": "test-channel",
            "deep_link": "rapido://searchscreen?param=drop&serviceName=auto",
            "subtitle": "Rapido Auto",
            "summary": "Book your ride now.",
            "background_image": "https://cdn.example.com/banner.jpg",
            "default_sound": True,
            "delivery_priority": "high",
            "notification_tray_priority": "high",
        })
        self.assertEqual(est["content"]["platform_specific"]["ios"], {
            "deep_link": "rapido://searchscreen?param=drop&serviceName=auto",
            "wzrk_st": "Book your ride now.",
            "ct_mediaUrl": "https://cdn.example.com/banner.jpg",
            "wzrk_cid": "promotional",
            "default_sound": True,
        })
        planned = plan(s)
        self.assertTrue(any("skip_estimate: true" in w for w in planned["warnings"]))

    def test_conversion_goal_also_accepts_property_name_filter_shape(self):
        s = {
            **spec(),
            "conversion_goal": {
                "event_name": "nativePaymentPage",
                "conversion_time": "4H",
                "filter_type": {
                    "event_property": [{"property_name": "service", "operator": "equals", "property_value": "metro"}]
                },
            },
        }
        payload = launch_payload(s)
        self.assertEqual(
            payload["conversion_goal"]["filter_type"]["event_property"][0]["property_name"],
            "service",
        )

    def test_legacy_spec_payload_and_plan_id_unchanged_without_optional_fields(self):
        base = spec()
        self.assertNotIn("skip_estimate", launch_payload(base))
        self.assertNotIn("ttl", launch_payload(base))
        self.assertNotIn("conversion_goal", launch_payload(base))
        self.assertNotIn("system_control_group_include", launch_payload(base))
        self.assertEqual(
            launch_payload(base)["content"]["platform_specific"],
            {"android": {"wzrk_cid": "test-channel"}},
        )

    def test_skip_estimate_changes_launch_approval_id(self):
        settings = Settings("demand", "global", "https://api.clevertap.com", "dummy-id", "dummy-pass")
        base_id = launches.review(settings, spec())["approval_id"]
        skip_id = launches.review(settings, {**spec(), "skip_estimate": True})["approval_id"]
        self.assertNotEqual(base_id, skip_id)

    def test_rejects_invalid_clm_optional_fields(self):
        bad_specs = [
            {**spec(), "skip_estimate": "yes"},
            {**spec(), "system_control_group_include": 1},
            {**spec(), "ttl": {"ttl_type": "absolute", "value": 240}},
            {**spec(), "ttl": {"ttl_type": "relative", "value": 0}},
            {**spec(), "ttl": {"ttl_type": "relative", "value": True}},
            {**spec(), "ttl": {"ttl_type": "relative", "value": 50000}},
            {**spec(), "conversion_goal": {"event_name": "OrderStatus-dropped", "conversion_time": "0H"}},
            {**spec(), "conversion_goal": {"event_name": "OrderStatus-dropped", "conversion_time": "4X"}},
            {**spec(), "conversion_goal": {"event_name": "OrderStatus-dropped", "conversion_time": "4H", "extra": 1}},
            {**spec(), "conversion_goal": {"event_name": "OrderStatus-dropped", "conversion_time": "4H", "filter_type": {"event_property": []}}},
            {**spec(), "android": {}},
            {**spec(), "android": {"background_image": "http://insecure.example.com/a.jpg"}},
            {**spec(), "android": {"background_image": "https://user:pass@cdn.example.com/a.jpg"}},
            {**spec(), "android": {"deep_link": "not a deeplink"}},
            {**spec(), "android": {"delivery_priority": "urgent"}},
            {**spec(), "android": {"notification_tray_priority": "urgent"}},
            {**spec(), "android": {"default_sound": "true"}},
            {**spec(), "devices": ["ios"], "android": {"deep_link": "rapido://open"}},
            {**spec(), "devices": ["android"], "ios": {"deep_link": "rapido://open"}},
            {**spec(), "ios": {"media_url": "http://insecure.example.com/a.jpg"}},
            {**spec(), "delivery": {"type": "later", "at": "2099-01-01T07:45", "timezone": "Asia/Kolkata", "format": "epoch"}},
        ]
        for bad in bad_specs:
            if bad["devices"] == ["ios"]:
                bad.pop("android_channel_id", None)
            with self.assertRaises(CRMError) as error:
                validate_spec(bad)
            self.assertEqual(error.exception.code, "SPEC", msg=repr(bad))


class StopCampaignTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.env.write_text("DEMAND_CLEVERTAP_ACCOUNT_ID=dummy-id\nDEMAND_CLEVERTAP_PASSCODE=dummy-pass\n")
        self.settings = load_settings("demand", self.env)

    def invoke_stop(self, *extra, account="demand", campaign_id="1796116037"):
        return self.invoke("stop", "--account", account, "--campaign-id", str(campaign_id), "--env-file", str(self.env), *extra)

    def opener(self, value=None, *, exception=None):
        opener = MagicMock()
        if exception is not None:
            opener.open.side_effect = exception
        else:
            response = opener.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(value).encode()
        return opener

    def test_stop_dry_run_requires_no_network_and_binds_target(self):
        with patch.object(client, "build_opener") as factory:
            code, result = self.invoke_stop("--dry-run")
        self.assertEqual(code, 0)
        factory.assert_not_called()
        self.assertEqual(result["operation"], "stop")
        self.assertEqual(result["mode"], "dry_run")
        self.assertFalse(result["stopped"])
        self.assertEqual(result["stop_request"], {"id": 1796116037})
        self.assertEqual(len(result["approval_id"]), 64)
        self.assertNotIn("dummy-pass", json.dumps(result))
        other = launches.review_stop(self.settings, 1796116038)["approval_id"]
        self.assertNotEqual(result["approval_id"], other)

    def test_stop_live_posts_exact_payload_to_stop_endpoint(self):
        approval_id = launches.review_stop(self.settings, 1796116037)["approval_id"]
        opener = self.opener({
            "status": "success",
            "campaign_id": 1796116037,
            "state": "stopped",
            "stopped_at": "2026-12-07T10:15:00Z",
            "extra_secret": "never-echoed",
        })
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke_stop("--approve", approval_id)
        self.assertEqual(code, 0)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.clevertap.com/1/targets/stop.json")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), {"id": 1796116037})
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 120})
        self.assertTrue(result["stopped"])
        self.assertEqual(result["state"], "stopped")
        self.assertEqual(result["stopped_at"], "2026-12-07T10:15:00Z")
        self.assertNotIn("extra_secret", json.dumps(result))

    def test_stop_rejects_mismatched_approval_and_bad_campaign_id(self):
        with patch.object(client, "build_opener") as factory:
            code, result = self.invoke_stop("--approve", "0" * 64)
            self.assertEqual(code, 2)
            self.assertEqual(result["error"]["code"], "APPROVAL")
            code, result = self.invoke_stop("--dry-run", campaign_id="0")
            self.assertEqual(code, 2)
            self.assertEqual(result["error"]["code"], "ARGUMENT")
            code, result = self.invoke_stop("--dry-run", campaign_id="abc")
            self.assertEqual(code, 2)
            self.assertEqual(result["error"]["code"], "ARGUMENT")
            factory.assert_not_called()

    def test_stop_failures_report_unknown_outcome_without_secrets(self):
        approval_id = launches.review_stop(self.settings, 1796116037)["approval_id"]
        opener = self.opener(exception=TimeoutError("private-timeout"))
        with patch.object(client, "build_opener", return_value=opener):
            code, result = self.invoke_stop("--approve", approval_id)
        self.assertEqual(code, 2)
        self.assertEqual(result["error"]["code"], "NETWORK")
        self.assertEqual(result["error"]["outcome"], "unknown")
        self.assertEqual(result["error"]["network_reason"], "timeout")
        self.assertNotIn("private", json.dumps(result))

    def test_stop_client_gate_rejects_unapproved_call(self):
        with patch.object(client, "build_opener") as factory, self.assertRaises(CRMError) as error:
            client.stop_campaign(self.settings, 1796116037, authorize_live=False)
        self.assertEqual(error.exception.code, "LIVE_DISABLED")
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
