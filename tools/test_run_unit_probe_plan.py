from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import live_profile_probe as probe
from run_unit_probe_plan import Runner, render_summary_markdown


class SummaryPathTests(unittest.TestCase):
    def render(self, plan: str) -> str:
        summary = {
            "plan": plan,
            "profile": {},
            "results": [],
            "waived": [],
            "errors": [],
        }
        return render_summary_markdown(summary, Path("results/example.json"))

    def test_windows_plan_path_has_stable_title(self) -> None:
        rendered = self.render(r"evidence\unit-investigations\plans\mx-r.json")

        self.assertIn("# mx-r Unit Probe Result", rendered)
        self.assertIn("evidence/unit-investigations/plans/mx-r.json", rendered)

    def test_legacy_word_write_summary_is_explicitly_unverified(self) -> None:
        summary = {
            "plan": "old.json",
            "profile": {},
            "results": [
                {
                    "id": "direct_write_word_verify",
                    "type": "write_word_verify",
                    "device": "D1000",
                    "end_codes": ["0000", "0000"],
                }
            ],
            "waived": [],
            "errors": [],
        }

        rendered = render_summary_markdown(summary, Path("results/old.json"))

        self.assertIn("readback=unverified (legacy end-code-only evidence)", rendered)

    def test_posix_plan_path_has_stable_title(self) -> None:
        rendered = self.render("evidence/unit-investigations/plans/mx-r.json")

        self.assertIn("# mx-r Unit Probe Result", rendered)
        self.assertIn("evidence/unit-investigations/plans/mx-r.json", rendered)


def _runner_with_rows(rows: list[list[dict[str, object]]]) -> Runner:
    runner = object.__new__(Runner)
    runner.profile = probe.Profile(
        "test", "4E", "iQ-R", {"word": 0x0000, "bit": 0x0001}
    )
    runner._exchange = Mock(side_effect=rows)  # type: ignore[method-assign]
    return runner


class WriteVerificationTests(unittest.TestCase):
    def test_word_verification_rejects_success_end_code_with_empty_readback(
        self,
    ) -> None:
        runner = _runner_with_rows(
            [
                [
                    {"end_code": "0000", "data_hex": ""},
                    {"end_code": "0000", "data_hex": ""},
                ]
            ]
        )

        with patch("run_unit_probe_plan.secrets.randbelow", return_value=0x1357):
            result = runner.run_item(
                {
                    "id": "word",
                    "type": "write_word_verify",
                    "params": {"device": "D1000"},
                }
            )

        self.assertEqual(result["value"], 0x1357)
        self.assertEqual(result["value_source"], "random")
        self.assertTrue(result["write_accepted"])
        self.assertFalse(result["readback_verified"])
        self.assertIn("expected 2", result["verification_failure"])
        self.assertTrue(runner._outcome_failed(result))

    def test_word_verification_requires_exact_matching_readback(self) -> None:
        runner = _runner_with_rows(
            [
                [
                    {"end_code": "0000", "data_hex": ""},
                    {"end_code": "0000", "data_hex": "5713"},
                ]
            ]
        )

        result = runner.run_item(
            {
                "id": "word",
                "type": "write_word_verify",
                "params": {"device": "D1000", "word_value": 0x1357},
            }
        )

        self.assertTrue(result["readback_verified"])
        self.assertEqual(result["read_value"], 0x1357)
        self.assertFalse(runner._outcome_failed(result))

    def test_random_word_value_is_checkpointed_before_transmission(self) -> None:
        runner = _runner_with_rows([])
        runner.plan_path = Path("synthetic-plan.json")
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            runner.checkpoint_path = Path(temp_dir) / "word.checkpoint.json"

            def exchange(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
                checkpoint = json.loads(runner.checkpoint_path.read_text(encoding="utf-8"))
                self.assertEqual(checkpoint["phase"], "prepared-before-transmission")
                self.assertEqual(checkpoint["item_id"], "word")
                self.assertEqual(checkpoint["value"], 0x2468)
                self.assertEqual(checkpoint["value_source"], "random")
                return [
                    {"end_code": "0000", "data_hex": ""},
                    {"end_code": "0000", "data_hex": "6824"},
                ]

            runner._exchange = Mock(side_effect=exchange)  # type: ignore[method-assign]
            with patch("run_unit_probe_plan.secrets.randbelow", return_value=0x2468):
                result = runner.run_item(
                    {
                        "id": "word",
                        "type": "write_word_verify",
                        "params": {"device": "D1000"},
                    }
                )

        self.assertEqual(result["value"], 0x2468)
        self.assertTrue(result["readback_verified"])

    def test_bit_read_failure_still_runs_independent_off_reset_and_readback(
        self,
    ) -> None:
        runner = _runner_with_rows(
            [
                [{"end_code": "0000"}],
                [{"end_code": "4030", "data_hex": ""}],
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00"}],
            ]
        )

        result = runner.run_item(
            {"id": "bit", "type": "write_bit_verify", "params": {"device": "M1000"}}
        )

        self.assertFalse(result["primary_verified"])
        self.assertTrue(result["reset_attempted"])
        self.assertTrue(result["reset_accepted"])
        self.assertTrue(result["reset_verified"])
        self.assertTrue(runner._outcome_failed(result))
        labels = [call.args[1] for call in runner._exchange.call_args_list]  # type: ignore[attr-defined]
        self.assertEqual(labels, ["write-on", "read-on", "reset-off", "read-off"])

    def test_bit_transport_failures_still_reset_off(self) -> None:
        for error in ("ValueError", "TimeoutError", "ConnectionError"):
            with self.subTest(error=error):
                runner = _runner_with_rows(
                    [
                        [{"end_code": "0000"}],
                        [{"error": error, "detail": "synthetic"}],
                        [{"end_code": "0000"}],
                        [{"end_code": "0000", "data_hex": "00"}],
                    ]
                )

                result = runner.run_item(
                    {
                        "id": "bit",
                        "type": "write_bit_verify",
                        "params": {"device": "M1000"},
                    }
                )

                self.assertFalse(result["primary_verified"])
                self.assertTrue(result["reset_verified"])

    def test_bit_cancellation_records_primary_and_reset_before_stopping(self) -> None:
        runner = _runner_with_rows([])
        runner._exchange = Mock(  # type: ignore[method-assign]
            side_effect=[
                [{"end_code": "0000"}],
                KeyboardInterrupt(),
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00"}],
            ]
        )

        result = runner.run_item(
            {"id": "bit", "type": "write_bit_verify", "params": {"device": "M1000"}}
        )

        labels = [call.args[1] for call in runner._exchange.call_args_list]  # type: ignore[attr-defined]
        self.assertEqual(labels, ["write-on", "read-on", "reset-off", "read-off"])
        self.assertTrue(result["primary_cancelled"])
        self.assertTrue(result["reset_accepted"])
        self.assertTrue(result["reset_verified"])
        self.assertIsInstance(runner._pending_interrupt, KeyboardInterrupt)

    def test_runner_persists_cancelled_bit_result_and_stops_later_live_items(self) -> None:
        runner = _runner_with_rows(
            [
                [{"end_code": "0000"}],
                KeyboardInterrupt(),
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00"}],
            ]
        )
        runner.plan_path = Path("synthetic-plan.json")
        runner.conn = SimpleNamespace(host="127.0.0.1", port=5000)
        runner.items = [
            {"id": "bit", "type": "write_bit_verify", "params": {"device": "M1000"}},
            {"id": "later", "type": "read_word", "params": {"device": "D0"}},
        ]
        runner.results = []
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            runner.results_path = Path(temp_dir) / "results.json"
            runner.summary_path = Path(temp_dir) / "results.md"
            runner.checkpoint_path = Path(temp_dir) / "results.checkpoint.json"

            self.assertEqual(runner.run(), 130)
            saved = json.loads(runner.results_path.read_text(encoding="utf-8"))

        self.assertEqual(saved["recorded_items"], 1)
        self.assertEqual(saved["results"][0]["id"], "bit")
        self.assertTrue(saved["results"][0]["primary_cancelled"])
        self.assertTrue(saved["results"][0]["reset_verified"])

    def test_bit_reset_failure_is_reported_separately(self) -> None:
        runner = _runner_with_rows(
            [
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "10"}],
                [{"error": "TimeoutError", "detail": "synthetic"}],
            ]
        )

        result = runner.run_item(
            {"id": "bit", "type": "write_bit_verify", "params": {"device": "M1000"}}
        )

        self.assertTrue(result["primary_verified"])
        self.assertFalse(result["reset_accepted"])
        self.assertFalse(result["reset_verified"])
        self.assertEqual(result["reset_failure"], "OFF reset was not accepted")
        self.assertTrue(runner._outcome_failed(result))

    def test_rejected_s_write_is_policy_evidence_not_a_missing_measurement(self) -> None:
        runner = _runner_with_rows([[{"end_code": "4030"}]])

        result = runner.run_item(
            {"id": "write_policy_s", "type": "write_bit_verify", "params": {"device": "S2"}}
        )

        self.assertFalse(result["on_write_accepted"])
        self.assertFalse(runner._outcome_failed(result, item_id="write_policy_s"))


class ResponseAssociationPersistenceTests(unittest.TestCase):
    def test_final_results_keep_each_validated_response_identity(self) -> None:
        runner = object.__new__(Runner)
        runner.plan_path = Path("synthetic-plan.json")
        runner.profile = probe.Profile("test", "4E", "iQ-R", {"word": 0x0000, "bit": 0x0001})
        runner.conn = SimpleNamespace(host="127.0.0.1", port=5000)
        runner.items = [{"id": "read", "type": "read_word"}]
        runner.results = []

        def run_item(_item: dict[str, object]) -> dict[str, object]:
            runner._log(
                {
                    "label": "read_word",
                    "seq": 1,
                    "retry": 0,
                    "frame": "4E",
                    "serial": 1,
                    "route_hex": "00ffff0300",
                }
            )
            return {"end_code": "0000"}

        runner.run_item = Mock(side_effect=run_item)  # type: ignore[method-assign]
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            runner.results_path = Path(temp_dir) / "results.json"
            runner.summary_path = Path(temp_dir) / "results.md"

            self.assertEqual(runner.run(), 0)
            saved = json.loads(runner.results_path.read_text(encoding="utf-8"))

        self.assertEqual(
            saved["results"][0]["response_associations"],
            [
                {
                    "label": "read_word",
                    "seq": 1,
                    "retry": 0,
                    "frame": "4E",
                    "serial": 1,
                    "route_hex": "00ffff0300",
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
