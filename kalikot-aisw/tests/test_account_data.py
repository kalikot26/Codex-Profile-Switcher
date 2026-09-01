from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "gui"))

import account_data  # noqa: E402


def _jwt(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"header.{encoded}.signature"


def _app_server_jsonl(*, rate_result: dict | None = None, rate_error: dict | None = None) -> str:
    messages = [
        {"id": 2, **({"error": rate_error} if rate_error else {"result": rate_result or {}})},
        {"method": "account/updated", "params": {"authMode": "chatgpt"}},
        {"id": 0, "result": {"userAgent": "test"}},
        {
            "id": 1,
            "result": {
                "account": {"type": "chatgpt", "email": "user@example.com", "planType": "plus"},
                "requiresOpenaiAuth": True,
            },
        },
    ]
    return "\n".join(json.dumps(message) for message in messages) + "\n"


class JwtMetadataTests(unittest.TestCase):
    def test_extracts_email_plan_and_account_id_from_saved_auth(self) -> None:
        auth = {
            "tokens": {
                "id_token": _jwt({
                    "email": "user@example.com",
                    account_data.OPENAI_AUTH_CLAIM: {
                        "chatgpt_plan_type": "plus",
                        "chatgpt_account_id": "claim-account",
                    },
                }),
                "account_id": "stored-account",
                "refresh_token": "must-not-be-returned",
            }
        }

        self.assertEqual(
            account_data.auth_display_metadata(auth),
            {
                "email": "user@example.com",
                "plan": "plus",
                "account_id": "stored-account",
            },
        )

    def test_uses_nested_account_id_when_token_field_is_absent(self) -> None:
        auth = {"tokens": {"id_token": _jwt({
            "email": "user@example.com",
            account_data.OPENAI_AUTH_CLAIM: {"chatgpt_account_id": "claim-account"},
        })}}

        self.assertEqual(
            account_data.auth_display_metadata(auth)["account_id"], "claim-account"
        )

    def test_malformed_jwt_and_auth_fail_closed(self) -> None:
        malformed = [None, "", "one.part", "a.%%%.c", _jwt(["not", "an", "object"])]
        for token in malformed:
            with self.subTest(token=token):
                self.assertEqual(account_data.decode_jwt_payload(token), {})
                self.assertEqual(
                    account_data.auth_display_metadata({"tokens": {"id_token": token}}),
                    {},
                )

    def test_metadata_merge_clears_bad_auth_but_preserves_note_and_stale(self) -> None:
        existing = {
            "alpha": {
                "email": "old@example.com",
                "plan": "old",
                "note": "keep me",
                "stale": True,
                "codex_id": "compat-id",
            }
        }

        merged = account_data.merge_profile_metadata(["alpha"], existing, {"alpha": {}})

        self.assertEqual(merged["alpha"]["email"], "")
        self.assertEqual(merged["alpha"]["plan"], "")
        self.assertEqual(merged["alpha"]["note"], "keep me")
        self.assertIs(merged["alpha"]["stale"], True)
        self.assertEqual(merged["alpha"]["codex_id"], "compat-id")

    def test_loads_each_profile_auth_from_aisw_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = root / "alpha"
            profile_dir.mkdir()
            (profile_dir / "auth.json").write_text(json.dumps({
                "tokens": {
                    "id_token": _jwt({
                        "email": "user@example.com",
                        account_data.OPENAI_AUTH_CLAIM: {"chatgpt_plan_type": "pro"},
                    }),
                    "account_id": "account",
                }
            }), encoding="utf-8")

            merged = account_data.load_profile_metadata(["alpha", "missing"], {}, root)

        self.assertEqual(merged["alpha"]["email"], "user@example.com")
        self.assertEqual(merged["alpha"]["plan"], "pro")
        self.assertEqual(merged["missing"]["email"], "")


class AppServerParsingTests(unittest.TestCase):
    def test_maps_windows_by_duration_when_primary_secondary_are_reversed(self) -> None:
        five_reset = 1_800_000_000
        week_reset = 1_800_100_000
        rate_result = {
            "rateLimits": {
                "primary": {
                    "usedPercent": 70,
                    "windowDurationMins": account_data.WEEKLY_MINS,
                    "resetsAt": week_reset,
                },
                "secondary": {
                    "usedPercent": 25,
                    "windowDurationMins": account_data.FIVE_HOUR_MINS,
                    "resetsAt": five_reset,
                },
            }
        }

        result = account_data.parse_app_server_jsonl(
            _app_server_jsonl(rate_result=rate_result)
        )

        self.assertEqual(result.email, "user@example.com")
        self.assertEqual(result.plan, "plus")
        self.assertEqual(result.five_hour, {"left_percent": 75.0, "reset_at": five_reset})
        self.assertEqual(result.weekly, {"left_percent": 30.0, "reset_at": week_reset})
        self.assertTrue(result.has_usable_usage)

    def test_maps_multi_bucket_response_without_dict_order_dependency(self) -> None:
        rate_result = {
            "rateLimitsByLimitId": {
                "other": {"primary": {"usedPercent": 99, "windowDurationMins": 60}},
                "codex": {
                    "primary": {"usedPercent": 40, "windowDurationMins": 10_080},
                    "secondary": {"usedPercent": 10, "windowDurationMins": 300},
                },
            }
        }

        five_hour, weekly = account_data.map_rate_limit_windows(rate_result)

        self.assertEqual(five_hour["left_percent"], 90.0)
        self.assertEqual(weekly["left_percent"], 60.0)

    def test_surfaces_json_rpc_rate_limit_error(self) -> None:
        raw = _app_server_jsonl(
            rate_error={"code": -32000, "message": "rate limits unavailable"}
        )

        with self.assertRaisesRegex(
            account_data.AppServerProtocolError,
            r"account/rateLimits/read failed \(-32000\): rate limits unavailable",
        ):
            account_data.parse_app_server_jsonl(raw)

    def test_rejects_success_response_without_target_usage_windows(self) -> None:
        raw = _app_server_jsonl(rate_result={
            "rateLimits": {
                "primary": {"usedPercent": 20, "windowDurationMins": 60}
            }
        })

        with self.assertRaisesRegex(
            account_data.AppServerProtocolError, "no 5-hour or weekly usage window"
        ):
            account_data.parse_app_server_jsonl(raw)

    def test_codex_profiles_fallback_requires_a_numeric_remaining_percent(self) -> None:
        invalid = account_data.parse_codex_profiles_status({
            "profiles": [{"usage": {"buckets": [{"five_hour": {}}]}}]
        })
        valid = account_data.parse_codex_profiles_status({
            "profiles": [{
                "usage": {"buckets": [{
                    "five_hour": {"left_percent": 42, "reset_at": 1_800_000_000}
                }]}
            }]
        })

        self.assertFalse(invalid.has_usable_usage)
        self.assertIn("no usable usage window", invalid.error)
        self.assertTrue(valid.has_usable_usage)
        self.assertEqual(valid.five_hour["left_percent"], 42.0)

    @mock.patch("account_data.subprocess.Popen")
    def test_client_initializes_and_never_forces_token_refresh(self, popen: mock.Mock) -> None:
        class RecordingStdin:
            def __init__(self) -> None:
                self.parts: list[str] = []
                self.closed = False

            def write(self, value: str) -> int:
                self.parts.append(value)
                return len(value)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True

        stdin = RecordingStdin()
        process = mock.Mock()
        process.stdin = stdin
        process.stdout = io.StringIO(_app_server_jsonl(rate_result={
                "rateLimits": {
                    "primary": {"usedPercent": 20, "windowDurationMins": 300}
                }
            }))
        process.stderr = io.StringIO("")
        process.wait.return_value = 0
        process.poll.return_value = 0
        popen.return_value = process

        result = account_data.run_codex_app_server(["codex"])

        sent = [json.loads(line) for part in stdin.parts for line in part.splitlines()]
        self.assertEqual(sent[0]["method"], "initialize")
        self.assertEqual(sent[1], {"method": "initialized", "params": {}})
        account_read = next(item for item in sent if item.get("method") == "account/read")
        self.assertIs(account_read["params"]["refreshToken"], False)
        self.assertTrue(result.has_usable_usage)


class RefreshDecisionTests(unittest.TestCase):
    def test_defaults_to_active_but_preserves_a_valid_selection(self) -> None:
        names = ["alpha", "beta"]
        self.assertEqual(account_data.choose_refresh_target(None, names, "beta"), "beta")
        self.assertEqual(account_data.choose_refresh_target("alpha", names, "beta"), "alpha")
        self.assertEqual(account_data.choose_refresh_target("gone", names, "beta"), "beta")

    def test_provider_fallback_uses_first_attempt_with_usable_usage(self) -> None:
        official = account_data.LiveUsageResult(
            provider="Codex app-server", error="not runnable"
        )
        fallback = account_data.LiveUsageResult(
            provider="codex-profiles", five_hour={"left_percent": 50, "reset_at": None}
        )

        selected = account_data.choose_live_usage([official, fallback])

        self.assertEqual(selected.provider, "codex-profiles")
        self.assertTrue(selected.has_usable_usage)

    def test_status_claims_live_refresh_only_with_usable_usage(self) -> None:
        failure = account_data.LiveUsageResult(
            provider="Codex app-server", error="CLI unavailable"
        )
        failed_status = account_data.refresh_status_message(
            profile_count=1,
            target_name="alpha",
            target_is_active=True,
            live_result=failure,
            cached_at=None,
            metadata_persisted=True,
        )
        success = account_data.LiveUsageResult(
            provider="Codex app-server",
            weekly={"left_percent": 60, "reset_at": None},
        )
        success_status = account_data.refresh_status_message(
            profile_count=1,
            target_name="alpha",
            target_is_active=True,
            live_result=success,
            cached_at=None,
            metadata_persisted=True,
        )

        self.assertIn("Live usage unavailable", failed_status)
        self.assertNotIn("live usage via", failed_status)
        self.assertIn("live usage via Codex app-server", success_status)

    def test_non_active_status_is_explicitly_cache_only(self) -> None:
        status = account_data.refresh_status_message(
            profile_count=2,
            target_name="alpha",
            target_is_active=False,
            live_result=None,
            cached_at=123.0,
            metadata_persisted=True,
            relative_time="5 min ago",
        )

        self.assertIn("not active", status)
        self.assertIn("CACHED usage from 5 min ago", status)
        self.assertNotIn("live usage via", status)

    def test_windowsapps_cli_path_is_rejected_by_resolver_guard(self) -> None:
        path = Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_1\codex.exe")
        self.assertTrue(account_data._is_windowsapps_path(path))


if __name__ == "__main__":
    unittest.main()
