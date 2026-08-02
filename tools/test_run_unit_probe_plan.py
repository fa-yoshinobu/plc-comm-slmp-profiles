from __future__ import annotations

import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import live_profile_probe as probe
from run_unit_probe_plan import (
    Runner,
    canonical_json_sha256,
    classify_matched_end_code,
    render_summary_markdown,
    validate_result_provenance,
)


def _set_result_provenance(runner: Runner) -> None:
    runner.plan = {"physical_target": {"cpu": "TESTCPU", "unit": "TESTUNIT"}}
    runner.frame_opts = {
        "network": 0,
        "station": 255,
        "module_io": 1023,
        "multidrop": 0,
    }
    runner.source_digests = {
        "plan_sha256": "0" * 64,
        "tool_sha256": "1" * 64,
        "canonical_profile_json_sha256": "2" * 64,
        "required_manifest_sha256": "3" * 64,
    }
    runner.preapproved_values = {
        "numeric_writes": [],
        "bit_write_policy": {"write_value": 1, "reset_value": 0},
        "write_allow": [],
    }
    runner.preapproved_values_sha256 = canonical_json_sha256(runner.preapproved_values)
    runner.response_associations = []
    runner._connection_generation = 0
    runner._request_sequence = 0


def _isolated_runner(test_case: unittest.TestCase, plan_path: Path) -> Runner:
    """Create a real-plan runner whose writable artifacts are always temporary."""
    temp_dir = test_case.enterContext(
        TemporaryDirectory(dir=Path(__file__).resolve().parent)
    )
    return Runner(plan_path, Path(temp_dir))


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


class PlanIdentityAndPreapprovedValueTests(unittest.TestCase):
    PLAN = (
        Path(__file__).resolve().parents[1]
        / "evidence"
        / "unit-investigations"
        / "plans"
        / "iq-f_fx5u-32mr-ds_builtin.json"
    )

    def test_canonical_profile_and_preapproved_values_validate(self) -> None:
        runner = _isolated_runner(self, self.PLAN)

        self.assertEqual(runner.validate(), [])
        self.assertEqual(runner.profile_id, "melsec:iq-f")
        self.assertEqual(runner.profile.name, runner.profile_id)
        self.assertEqual(runner.profile.frame, "3E")
        self.assertEqual(runner.profile.compat, "Q/L")
        self.assertEqual(len(runner.numeric_write_values), 7)
        self.assertRegex(runner.plan_sha256, r"^[0-9A-F]{64}$")
        self.assertRegex(runner.numeric_write_values_sha256, r"^[0-9A-F]{64}$")

    def test_all_canonical_plans_and_runner_fallback_use_two_second_timeout(
        self,
    ) -> None:
        plans = sorted(self.PLAN.parent.glob("*.json"))
        self.assertEqual(len(plans), 13)
        for plan in plans:
            with self.subTest(plan=plan.name):
                payload = json.loads(plan.read_text(encoding="utf-8"))
                self.assertEqual(payload["connection"]["timeout"], 2.0)
                self.assertEqual(_isolated_runner(self, plan).conn.timeout, 2.0)

        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            payload = json.loads(self.PLAN.read_text(encoding="utf-8"))
            del payload["connection"]["timeout"]
            fallback_plan = Path(temp_dir) / self.PLAN.name
            fallback_plan.write_text(json.dumps(payload), encoding="utf-8")
            runner = Runner(fallback_plan, Path(temp_dir) / "out")
            self.assertEqual(runner.conn.timeout, 2.0)

    def test_all_canonical_plans_probe_d0_before_type_name_or_writes(self) -> None:
        plans = sorted(self.PLAN.parent.glob("*.json"))
        self.assertEqual(len(plans), 13)
        for plan in plans:
            with self.subTest(plan=plan.name):
                runner = _isolated_runner(self, plan)
                self.assertEqual(
                    runner.items[0],
                    {
                        "id": "direct_read_word",
                        "type": "read_word",
                        "params": {"device": "D0", "points": 1},
                    },
                )
                self.assertEqual(runner.validate(), [])

    def test_profile_mismatch_and_missing_write_value_are_rejected(self) -> None:
        runner = _isolated_runner(self, self.PLAN)
        runner.plan["profile"]["frame"] = "4E"
        direct = next(
            item for item in runner.items if item["id"] == "direct_write_word_verify"
        )
        del direct["params"]["word_value"]

        problems = runner.validate()

        self.assertTrue(
            any("profile.frame must be '3E'" in problem for problem in problems)
        )
        self.assertTrue(
            any(
                "direct_write_word_verify: word_value must be" in problem
                for problem in problems
            )
        )

    def test_describe_exposes_identity_digests_and_exact_values(self) -> None:
        runner = _isolated_runner(self, self.PLAN)
        output = StringIO()

        with redirect_stdout(output):
            runner.describe()

        text = output.getvalue()
        self.assertIn("profile_id: melsec:iq-f", text)
        self.assertIn(f"plan_sha256: {runner.plan_sha256}", text)
        self.assertIn(
            f"numeric_write_values_sha256: {runner.numeric_write_values_sha256}", text
        )
        self.assertIn("direct_write_word_verify.word_value=17341", text)

    def test_checkpoint_preserves_plan_profile_and_values_digest(self) -> None:
        runner = _isolated_runner(self, self.PLAN)
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            runner.checkpoint_path = Path(temp_dir) / "checkpoint.json"
            runner._record_pretransmission_value(
                item_id="direct_write_word_verify",
                item_type="write_word_verify",
                device="D1000",
                value=17341,
                value_source="preapproved",
            )
            checkpoint = json.loads(runner.checkpoint_path.read_text(encoding="utf-8"))

        self.assertEqual(checkpoint["profile_id"], "melsec:iq-f")
        self.assertEqual(checkpoint["profile"]["frame"], "3E")
        self.assertEqual(checkpoint["plan_sha256"], runner.plan_sha256)
        self.assertEqual(
            checkpoint["numeric_write_values"], runner.numeric_write_values
        )
        self.assertEqual(
            checkpoint["numeric_write_values_sha256"],
            runner.numeric_write_values_sha256,
        )
        self.assertEqual(checkpoint["value"], 17341)


def _runner_with_rows(rows: list[list[dict[str, object]]]) -> Runner:
    runner = object.__new__(Runner)
    runner.profile = probe.Profile(
        "test",
        "4E",
        "iQ-R",
        {"word": 0x0000, "bit": 0x0001, "ext_word": 0x0080, "ext_bit": 0x0081},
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

        result = runner.run_item(
            {
                "id": "word",
                "type": "write_word_verify",
                "params": {"device": "D1000", "word_value": 0x1357},
            }
        )

        self.assertEqual(result["value"], 0x1357)
        self.assertEqual(result["value_source"], "preapproved")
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

    def test_preapproved_word_value_is_checkpointed_before_transmission(self) -> None:
        runner = _runner_with_rows([])
        runner.plan_path = Path("synthetic-plan.json")
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            runner.checkpoint_path = Path(temp_dir) / "word.checkpoint.json"

            def exchange(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
                checkpoint = json.loads(
                    runner.checkpoint_path.read_text(encoding="utf-8")
                )
                self.assertEqual(checkpoint["phase"], "prepared-before-transmission")
                self.assertEqual(checkpoint["item_id"], "word")
                self.assertEqual(checkpoint["value"], 0x2468)
                self.assertEqual(checkpoint["value_source"], "preapproved")
                return [
                    {"end_code": "0000", "data_hex": ""},
                    {"end_code": "0000", "data_hex": "6824"},
                ]

            runner._exchange = Mock(side_effect=exchange)  # type: ignore[method-assign]
            result = runner.run_item(
                {
                    "id": "word",
                    "type": "write_word_verify",
                    "params": {"device": "D1000", "word_value": 0x2468},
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

    def test_runner_persists_cancelled_bit_result_and_stops_later_live_items(
        self,
    ) -> None:
        runner = _runner_with_rows(
            [
                [{"end_code": "0000"}],
                KeyboardInterrupt(),
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00"}],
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
        runner.plan_sha256 = "plan"
        runner.profile_id = "test"
        runner.numeric_write_values = []
        runner.numeric_write_values_sha256 = "values"
        _set_result_provenance(runner)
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

    def test_rejected_s_write_is_policy_evidence_not_a_missing_measurement(
        self,
    ) -> None:
        runner = _runner_with_rows(
            [
                [{"end_code": "4030"}],
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00"}],
            ]
        )

        result = runner.run_item(
            {
                "id": "write_policy_s",
                "type": "write_bit_verify",
                "params": {"device": "S2"},
            }
        )

        self.assertFalse(result["on_write_accepted"])
        self.assertFalse(result["reset_required"])
        self.assertFalse(result["reset_attempted"])
        self.assertTrue(result["reset_verified"])
        self.assertFalse(runner._outcome_failed(result, item_id="write_policy_s"))

    def test_on_send_outcome_unknown_still_resets_and_reads_off(self) -> None:
        runner = _runner_with_rows(
            [
                [{"error": "TimeoutError", "detail": "lost response"}],
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00"}],
            ]
        )

        result = runner.run_item(
            {"id": "bit", "type": "write_bit_verify", "params": {"device": "M1000"}}
        )

        self.assertFalse(result["on_write_accepted"])
        self.assertTrue(result["reset_attempted"])
        self.assertTrue(result["reset_readback_attempted"])
        self.assertTrue(result["reset_verified"])
        labels = [call.args[1] for call in runner._exchange.call_args_list]  # type: ignore[attr-defined]
        self.assertEqual(labels, ["write-on", "reset-off", "read-off"])
        self.assertEqual(
            [call.kwargs["max_retries"] for call in runner._exchange.call_args_list],
            [0, 1, 1],
        )


class CompleteBitCleanupPathTests(unittest.TestCase):
    def _assert_boundary_cleanup(self, item_type: str) -> None:
        runner = _runner_with_rows(
            [
                [{"error": "ValueError", "detail": "association mismatch"}],
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00"}],
            ]
        )
        result = runner.run_item(
            {
                "id": "boundary",
                "type": item_type,
                "params": {"device": "M1000", "cap": 1},
            }
        )
        self.assertTrue(result["reset_attempted"])
        self.assertTrue(result["reset_verified"])
        self.assertEqual(len(result["reset_attempts"]), 1)
        self.assertTrue(result["reset_attempts"][0]["reset_readback_attempted"])

    def test_boundary_direct_outcome_unknown_is_reset_and_verified(self) -> None:
        self._assert_boundary_cleanup("boundary_direct_write_bit")

    def test_boundary_random_plain_outcome_unknown_is_reset_and_verified(self) -> None:
        self._assert_boundary_cleanup("boundary_random_write_bit")

    def test_boundary_random_extended_outcome_unknown_is_reset_and_verified(
        self,
    ) -> None:
        self._assert_boundary_cleanup("boundary_random_write_bit_ext")

    def test_every_boundary_bit_path_cancellation_still_resets_and_verifies(
        self,
    ) -> None:
        for item_type in (
            "boundary_direct_write_bit",
            "boundary_random_write_bit",
            "boundary_random_write_bit_ext",
        ):
            with self.subTest(item_type=item_type):
                runner = _runner_with_rows(
                    [
                        KeyboardInterrupt(),
                        [{"end_code": "0000"}],
                        [{"end_code": "0000", "data_hex": "00"}],
                    ]  # type: ignore[list-item]
                )
                result = runner.run_item(
                    {
                        "id": "boundary",
                        "type": item_type,
                        "params": {"device": "M1000", "cap": 1},
                    }
                )
                self.assertTrue(result["reset_verified"])
                self.assertIsInstance(runner._pending_interrupt, KeyboardInterrupt)

    def test_explicit_boundary_rejection_is_not_mislabeled_outcome_unknown(
        self,
    ) -> None:
        runner = _runner_with_rows([[{"end_code": "C051"}]])
        result = runner.run_item(
            {
                "id": "boundary",
                "type": "boundary_direct_write_bit",
                "params": {"device": "M1000", "cap": 1},
            }
        )
        self.assertFalse(result["reset_required"])
        self.assertTrue(result["reset_verified"])
        self.assertEqual(
            result["reset_attempts"][0]["reset_disposition"],
            "not required: PLC explicitly rejected the ON write",
        )
        self.assertFalse(runner._outcome_failed(result))

    def test_block_write_outcome_unknown_is_reset_and_block_read_verified(self) -> None:
        runner = _runner_with_rows(
            [
                [{"error": "TimeoutError", "detail": "lost response"}],
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "00000000"}],
            ]
        )
        runner.plan_path = Path("synthetic-plan.json")
        runner.profile_id = "test"
        runner.numeric_write_values_sha256 = "values"
        runner.checkpoint_path = None
        result = runner.run_item(
            {
                "id": "block",
                "type": "block_write",
                "params": {
                    "word_device": None,
                    "word_points": 0,
                    "bit_device": "M1000",
                    "bit_points": 2,
                },
            }
        )
        self.assertIsNone(result["end_code"])
        self.assertTrue(result["reset_attempted"])
        self.assertTrue(result["reset_readback_attempted"])
        self.assertTrue(result["reset_verified"])
        self.assertEqual(
            result["reset_target"], {"kind": "block", "device": "M1000", "count": 2}
        )

    def test_block_write_cancellation_still_resets_and_verifies(self) -> None:
        runner = _runner_with_rows(
            [
                KeyboardInterrupt(),
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "0000"}],
            ]  # type: ignore[list-item]
        )
        result = runner.run_item(
            {
                "id": "block",
                "type": "block_write",
                "params": {"bit_device": "M1000", "bit_points": 1},
            }
        )
        self.assertTrue(result["reset_verified"])
        self.assertIsInstance(runner._pending_interrupt, KeyboardInterrupt)

    def test_explicit_block_rejection_is_not_added_to_cleanup_sweep(self) -> None:
        runner = _runner_with_rows([[{"end_code": "C051"}]])
        result = runner.run_item(
            {
                "id": "block",
                "type": "block_write",
                "params": {"bit_device": "M1000", "bit_points": 1},
            }
        )
        self.assertFalse(result["reset_required"])
        self.assertTrue(result["reset_verified"])
        self.assertEqual(runner._run_independent_bit_cleanup_sweep(), [])

    def test_cleanup_sweep_covers_every_registered_plain_and_qualified_shape(
        self,
    ) -> None:
        runner = _runner_with_rows(
            [
                *(
                    [[{"end_code": "0000"}], [{"end_code": "0000", "data_hex": "00"}]]
                    * 3
                ),
                [{"end_code": "0000"}],
                [{"end_code": "0000", "data_hex": "0000"}],
            ]
        )
        for target in (
            {"kind": "direct", "device": "M1000", "count": 1},
            {"kind": "random", "device": "M1000", "count": 1},
            {"kind": "random_ext", "device": r"J1\B10", "count": 1},
            {"kind": "block", "device": "M1000", "count": 1},
        ):
            runner._register_bit_cleanup_target(target)

        sweep = runner._run_independent_bit_cleanup_sweep()

        self.assertEqual(len(sweep), 4)
        self.assertTrue(all(row["reset_verified"] for row in sweep))

    def test_cleanup_off_write_and_readback_allow_one_transport_retry(self) -> None:
        runner = _runner_with_rows(
            [[{"end_code": "0000"}], [{"end_code": "0000", "data_hex": "00"}]]
        )
        target = {"kind": "direct", "device": "M1000", "count": 1}

        result = runner._cleanup_bit_target("cleanup", target, label="final")

        self.assertTrue(result["reset_verified"])
        self.assertEqual(runner._exchange.call_count, 2)
        self.assertEqual(runner._exchange.call_args_list[0].kwargs["max_retries"], 1)
        self.assertEqual(runner._exchange.call_args_list[1].kwargs["max_retries"], 1)

    def test_cleanup_retries_off_after_disconnect_and_keeps_both_attempts(self) -> None:
        plan = (
            Path(__file__).resolve().parents[1]
            / "evidence"
            / "unit-investigations"
            / "plans"
            / "iq-f_fx5u-32mr-ds_builtin.json"
        )
        runner = _isolated_runner(self, plan)
        socket_context = MagicMock()
        socket_context.__enter__.return_value = object()
        reset_response = probe.Response(
            end_code=0,
            data=b"",
            frame="3E",
            serial=None,
            route_hex="00ffff0300",
        )
        read_response = probe.Response(
            end_code=0,
            data=b"\x00",
            frame="3E",
            serial=None,
            route_hex="00ffff0300",
        )
        with (
            patch.object(probe, "open_socket", return_value=socket_context),
            patch.object(
                probe,
                "send_request",
                side_effect=[
                    ConnectionError("socket closed before full response"),
                    reset_response,
                    read_response,
                ],
            ) as send,
            patch("run_unit_probe_plan.time.sleep"),
        ):
            result = runner._cleanup_bit_target(
                "cleanup",
                {"kind": "direct", "device": "M1000", "count": 1},
                label="final",
            )

        self.assertTrue(result["reset_verified"])
        self.assertEqual(send.call_count, 3)
        self.assertEqual(send.call_args_list[0].args[2], send.call_args_list[1].args[2])
        self.assertEqual(
            [row["association_status"] for row in runner.response_associations],
            ["no-response", "matched", "matched"],
        )
        self.assertEqual(
            [row["command"] for row in runner.response_associations],
            ["1401", "1401", "0401"],
        )
        self.assertEqual(
            [row["retry"] for row in runner.response_associations], [0, 1, 0]
        )

    def test_unproved_cleanup_is_a_hard_failure(self) -> None:
        outcome = {
            "status": "limit",
            "primary_verified": True,
            "reset_attempted": True,
            "reset_verified": False,
        }
        self.assertTrue(Runner._outcome_failed(outcome))

    def test_unproved_independent_sweep_is_persisted_and_returns_failure(self) -> None:
        runner = _runner_with_rows(
            [[{"error": "TimeoutError", "detail": "reset lost"}]]
        )
        runner.plan_path = Path("synthetic-plan.json")
        runner.plan_sha256 = "plan"
        runner.profile_id = "test"
        runner.numeric_write_values = []
        runner.numeric_write_values_sha256 = "values"
        runner.conn = SimpleNamespace(host="127.0.0.1", port=5000)
        runner.items = []
        runner.results = []
        _set_result_provenance(runner)
        runner._register_bit_cleanup_target(
            {"kind": "direct", "device": "M1000", "count": 1}
        )
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            runner.results_path = Path(temp_dir) / "results.json"
            runner.summary_path = Path(temp_dir) / "results.md"
            runner.checkpoint_path = Path(temp_dir) / "results.checkpoint.json"
            self.assertEqual(runner.run(), 3)
            saved = json.loads(runner.results_path.read_text(encoding="utf-8"))
        self.assertFalse(saved["bit_cleanup_verified"])
        self.assertIn("__bit_cleanup_sweep__", saved["errors"])
        self.assertTrue(saved["bit_cleanup_sweep"][0]["reset_attempted"])


class ResponseAssociationPersistenceTests(unittest.TestCase):
    def test_first_d0_read_without_plc_response_aborts_before_any_write(self) -> None:
        plan = (
            Path(__file__).resolve().parents[1]
            / "evidence"
            / "unit-investigations"
            / "plans"
            / "qj71e71-100_q06udvcpu.json"
        )
        runner = _isolated_runner(self, plan)
        runner.items = [
            {
                "id": "direct_read_word",
                "type": "read_word",
                "params": {"device": "D0", "points": 1},
            },
            {
                "id": "must_not_write",
                "type": "write_word_verify",
                "params": {"device": "D1000", "word_value": 6127},
            },
        ]
        runner.checkpoint_path.write_text("preexisting", encoding="utf-8")
        socket_context = MagicMock()
        socket_context.__enter__.return_value = object()
        with (
            patch.object(probe, "open_socket", return_value=socket_context),
            patch.object(
                probe,
                "send_request",
                side_effect=[TimeoutError("timed out"), TimeoutError("timed out")],
            ) as send,
            patch("run_unit_probe_plan.time.sleep"),
            redirect_stdout(StringIO()),
        ):
            exit_code = runner.run()

        saved = json.loads(runner.results_path.read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 3)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(saved["recorded_item_count"], 1)
        self.assertEqual(saved["attempted_item_count"], 1)
        self.assertEqual(saved["errors"], ["direct_read_word"])
        self.assertEqual(saved["batch_abort"]["trigger_item"], "direct_read_word")
        self.assertEqual(
            saved["batch_abort"]["not_started_item_ids"], ["must_not_write"]
        )
        self.assertTrue(saved["preexisting_checkpoint_preserved"])
        self.assertEqual(
            runner.checkpoint_path.read_text(encoding="utf-8"), "preexisting"
        )
        self.assertEqual(
            [row["association_status"] for row in saved["response_associations"]],
            ["no-response", "no-response"],
        )
        self.assertEqual(
            [row["retry"] for row in saved["response_associations"]], [0, 1]
        )
        self.assertTrue(
            all(row["command"] == "0401" for row in saved["response_associations"])
        )

    def test_first_d0_retry_success_allows_later_items(self) -> None:
        plan = (
            Path(__file__).resolve().parents[1]
            / "evidence"
            / "unit-investigations"
            / "plans"
            / "qj71e71-100_q06udvcpu.json"
        )
        runner = _isolated_runner(self, plan)
        runner.items = [
            {
                "id": "direct_read_word",
                "type": "read_word",
                "params": {"device": "D0", "points": 1},
            },
            {"id": "type_name", "type": "type_name", "params": {}},
        ]

        socket_context = MagicMock()
        socket_context.__enter__.return_value = object()
        read_response = probe.Response(
            end_code=0,
            data=b"\x34\x12",
            frame="4E",
            serial=1,
            route_hex="00ffff0300",
        )
        type_response = probe.Response(
            end_code=0,
            data=b"Q06UDVCPU       ",
            frame="4E",
            serial=1,
            route_hex="00ffff0300",
        )
        with (
            patch.object(probe, "open_socket", return_value=socket_context),
            patch.object(
                probe,
                "send_request",
                side_effect=[TimeoutError("timed out"), read_response, type_response],
            ) as send,
            patch("run_unit_probe_plan.time.sleep"),
            redirect_stdout(StringIO()),
        ):
            exit_code = runner.run()

        saved = json.loads(runner.results_path.read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 0)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(saved["recorded_item_count"], 2)
        self.assertIsNone(saved["batch_abort"])
        self.assertEqual(
            [row["association_status"] for row in saved["response_associations"]],
            ["no-response", "matched", "matched"],
        )
        self.assertEqual(
            [row["retry"] for row in saved["response_associations"]], [0, 1, 0]
        )

    def test_matched_nonzero_ng_classification_is_deterministic(self) -> None:
        for item_id, label, expected in (
            ("boundary_direct_read_word", "count=961", "limit"),
            ("boundary_monitor_register_ext", "count=193", "limit"),
            ("family_reachability", "family LTS (LTS0)", "route"),
            ("family_reachability", "family LTC (LTC0)", "route"),
            ("family_reachability", "family LSTS (LSTS0)", "route"),
            ("family_reachability", "family LSTC (LSTC0)", "route"),
            ("write_policy_s", "write-on", "spec"),
            ("family_reachability", "family D (D0)", "unclassified"),
            ("ext_read_routes", r"route unit-buffer (U1\G0)", "unclassified"),
        ):
            with self.subTest(item=item_id, label=label):
                self.assertEqual(
                    classify_matched_end_code(item_id, label, 0xC051), expected
                )
        self.assertEqual(
            classify_matched_end_code("boundary_direct_read_word", "count=1", 0),
            "not-applicable",
        )

    def test_iq_f_ng_classification_matches_canonical_profile_policy(self) -> None:
        for item_id, label, expected in (
            ("monitor_execute", "register+execute", "spec"),
            ("ext_read_routes", r"route J\X (J1\X100)", "spec"),
            ("ext_read_routes", r"route U3E0\HG (U3E0\HG0)", "spec"),
            ("family_reachability", "family V (V0)", "family"),
            ("family_reachability", "family ZR (ZR0)", "family"),
            ("family_reachability", "family RD (RD0)", "family"),
            ("family_reachability", "family LTN (LTN0 x4)", "family"),
            ("family_reachability", "family LSTN (LSTN0 x4)", "family"),
        ):
            with self.subTest(item=item_id, label=label):
                self.assertEqual(
                    classify_matched_end_code(item_id, label, 0xC05C, "melsec:iq-f"),
                    expected,
                )

        self.assertEqual(
            classify_matched_end_code(
                "family_reachability", "family V (V0)", 0xC05C, "melsec:iq-r"
            ),
            "unclassified",
        )

    def test_qnudv_unit_ng_classification_matches_canonical_profile_policy(
        self,
    ) -> None:
        profile_id = "melsec:qnudv:qj71e71-100"
        for item_id, label, expected in (
            ("ext_read_routes", r"route U3E0\HG (U3E0\HG20)", "spec"),
            ("family_reachability", "family RD (RD0)", "family"),
            ("family_reachability", "family LTN (LTN0 x4)", "family"),
            ("family_reachability", "family LSTN (LSTN0 x4)", "family"),
            ("family_reachability", "family LCS (LCS0)", "family"),
            ("family_reachability", "family LCC (LCC0)", "family"),
            ("family_reachability", "family LCN (LCN0)", "family"),
            ("family_reachability", "family LZ (LZ0)", "family"),
            ("family_reachability", "family LTS (LTS0)", "route"),
            ("family_reachability", "family LTC (LTC0)", "route"),
            ("family_reachability", "family LSTS (LSTS0)", "route"),
            ("family_reachability", "family LSTC (LSTC0)", "route"),
        ):
            with self.subTest(item=item_id, label=label):
                self.assertEqual(
                    classify_matched_end_code(item_id, label, 0xC05B, profile_id),
                    expected,
                )

        self.assertEqual(
            classify_matched_end_code(
                "family_reachability", "family RD (RD0)", 0xC05B, "melsec:qnu"
            ),
            "unclassified",
        )

    def test_exchange_persists_each_deterministic_nonzero_class_without_resend(
        self,
    ) -> None:
        plan = (
            Path(__file__).resolve().parents[1]
            / "evidence"
            / "unit-investigations"
            / "plans"
            / "iq-r_r120pcpu_builtin.json"
        )
        for item_id, label, expected in (
            ("boundary_direct_read_word", "count=961", "limit"),
            ("family_reachability", "family LTS (LTS0)", "route"),
            ("write_policy_s", "write-on", "spec"),
        ):
            with self.subTest(item=item_id):
                runner = _isolated_runner(self, plan)
                socket_context = MagicMock()
                socket_context.__enter__.return_value = object()
                response = probe.Response(
                    end_code=0xC051,
                    data=b"",
                    frame="4E",
                    serial=1,
                    route_hex="00ffff0300",
                )
                with (
                    patch.object(probe, "open_socket", return_value=socket_context),
                    patch.object(probe, "send_request", return_value=response) as send,
                ):
                    rows = runner._exchange(
                        item_id,
                        label,
                        [(probe.COMMAND_DEVICE_READ, 0, b"")],
                    )

                send.assert_called_once()
                self.assertEqual(rows[0]["end_code"], "C051")
                self.assertEqual(rows[0]["ng_classification"], expected)
                self.assertEqual(
                    runner.response_associations[0]["ng_classification"], expected
                )

    def test_3e_and_4e_mismatch_is_non_plc_append_only_evidence_across_retry(
        self,
    ) -> None:
        plans = (
            Path(__file__).resolve().parents[1]
            / "evidence"
            / "unit-investigations"
            / "plans"
        )
        for plan_name in (
            "iq-f_fx5u-32mr-ds_builtin.json",
            "iq-r_r120pcpu_builtin.json",
        ):
            with self.subTest(plan=plan_name):
                runner = _isolated_runner(self, plans / plan_name)
                socket_context = MagicMock()
                socket_context.__enter__.return_value = object()
                expected_frame = runner.profile.frame
                success = probe.Response(
                    end_code=0,
                    data=b"",
                    frame=expected_frame,
                    serial=1 if expected_frame == "4E" else None,
                    route_hex="00ffff0300",
                )
                mismatch = probe.ResponseAssociationError(
                    "injected association mismatch",
                    received_frame=expected_frame,
                    received_serial=99 if expected_frame == "4E" else None,
                    received_route_hex="0102030405",
                )
                with (
                    patch.object(probe, "open_socket", return_value=socket_context),
                    patch.object(
                        probe, "send_request", side_effect=[mismatch, success]
                    ),
                    patch("run_unit_probe_plan.time.sleep"),
                ):
                    rows = runner._exchange(
                        "item",
                        "label",
                        [(probe.COMMAND_TYPE_NAME, 0, b"")],
                    )

                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["association_status"], "mismatch")
                self.assertFalse(rows[0]["plc_evidence"])
                self.assertEqual(rows[0]["ng_classification"], "non-plc-diagnostic")
                self.assertEqual(rows[0]["command"], "0101")
                self.assertEqual(rows[0]["subcommand"], "0000")
                self.assertEqual(rows[0]["request_sequence"], 1)
                self.assertEqual(rows[0]["retry"], 0)
                self.assertEqual(rows[0]["expected_frame"], expected_frame)
                self.assertEqual(
                    rows[0]["expected_serial"],
                    1 if expected_frame == "4E" else None,
                )
                self.assertEqual(rows[0]["received_route_hex"], "0102030405")
                self.assertEqual(rows[1]["association_status"], "matched")
                self.assertTrue(rows[1]["plc_evidence"])
                self.assertEqual(rows[1]["request_sequence"], 2)
                self.assertEqual(rows[1]["retry"], 1)
                self.assertGreater(
                    rows[1]["connection_generation"], rows[0]["connection_generation"]
                )
                self.assertEqual(len(runner.response_associations), 2)
                self.assertEqual(
                    [row["association_status"] for row in runner.response_associations],
                    ["mismatch", "matched"],
                )
                self.assertEqual(
                    [row["end_code"] for row in runner.response_associations],
                    [None, "0000"],
                )

    def test_all_plan_runs_leave_tracked_result_bytes_unchanged(self) -> None:
        repository = Path(__file__).resolve().parents[1]
        plans_dir = repository / "evidence" / "unit-investigations" / "plans"
        results_dir = plans_dir / "results"
        tracked_results = sorted(
            path
            for path in results_dir.iterdir()
            if path.is_file() and path.suffix in {".json", ".md"}
        )
        before = {path: path.read_bytes() for path in tracked_results}

        for plan_path in sorted(plans_dir.glob("*.json")):
            with self.subTest(plan=plan_path.name):
                runner = _isolated_runner(self, plan_path)
                runner.items = []
                runner.results = []
                with redirect_stdout(StringIO()):
                    self.assertEqual(runner.run(), 0)
                self.assertTrue(runner.results_path.is_file())
                self.assertTrue(runner.summary_path.is_file())
                self.assertNotEqual(runner.results_path.parent, results_dir)

        after = {path: path.read_bytes() for path in tracked_results}
        self.assertEqual(after, before)

    def test_associations_preserve_end_code_only_for_matched_plc_responses(
        self,
    ) -> None:
        runner = object.__new__(Runner)
        runner._item_response_associations = []
        runner.response_associations = []
        common = {
            "item": "item",
            "label": "label",
            "request_sequence": 1,
            "seq": 1,
            "retry": 0,
            "connection_generation": 1,
            "command": "0401",
            "subcommand": "0000",
            "expected_frame": "4E",
            "expected_serial": 1,
            "expected_route_hex": "00ffff0300",
        }
        for row in (
            {
                **common,
                "received_frame": "4E",
                "received_serial": 1,
                "received_route_hex": "00ffff0300",
                "association_status": "matched",
                "plc_evidence": True,
                "ng_classification": "not-applicable",
                "end_code": "0000",
            },
            {
                **common,
                "received_frame": "4E",
                "received_serial": 1,
                "received_route_hex": "00ffff0300",
                "association_status": "matched",
                "plc_evidence": True,
                "ng_classification": "unclassified",
                "end_code": "C051",
            },
            {
                **common,
                "received_frame": "4E",
                "received_serial": 99,
                "received_route_hex": "0102030405",
                "association_status": "mismatch",
                "plc_evidence": False,
                "ng_classification": "non-plc-diagnostic",
                "error": "ResponseAssociationError",
            },
            {
                **common,
                "received_frame": None,
                "received_serial": None,
                "received_route_hex": None,
                "association_status": "no-response",
                "plc_evidence": False,
                "ng_classification": "unverified",
                "error": "TimeoutError",
            },
        ):
            runner._log(row)

        self.assertEqual(
            [row["end_code"] for row in runner.response_associations],
            ["0000", "C051", None, None],
        )

    def test_final_results_keep_each_validated_response_identity(self) -> None:
        runner = object.__new__(Runner)
        runner.plan_path = Path("synthetic-plan.json")
        runner.plan_sha256 = "0" * 64
        runner.profile_id = "melsec:iq-r"
        runner.numeric_write_values = []
        runner.numeric_write_values_sha256 = "0" * 64
        runner.profile = probe.Profile(
            "test", "4E", "iQ-R", {"word": 0x0000, "bit": 0x0001}
        )
        runner.conn = SimpleNamespace(host="127.0.0.1", port=5000)
        runner.items = [{"id": "read", "type": "read_word"}]
        runner.results = []
        _set_result_provenance(runner)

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

        self.assertEqual(saved["profile_id"], "melsec:iq-r")
        self.assertEqual(saved["plan_sha256"], "0" * 64)
        self.assertEqual(saved["numeric_write_values"], [])
        self.assertEqual(saved["numeric_write_values_sha256"], "0" * 64)
        association = saved["results"][0]["response_associations"][0]
        self.assertEqual(association["label"], "read_word")
        self.assertEqual(association["seq"], 1)
        self.assertEqual(association["retry"], 0)
        self.assertEqual(saved["response_associations"], [association])

    def test_unclassified_matched_ng_is_persisted_and_fails_acceptance(self) -> None:
        runner = object.__new__(Runner)
        runner.plan_path = Path("synthetic-plan.json")
        runner.plan_sha256 = "0" * 64
        runner.profile_id = "melsec:iq-r"
        runner.numeric_write_values = []
        runner.numeric_write_values_sha256 = "0" * 64
        runner.profile = probe.Profile(
            "test", "4E", "iQ-R", {"word": 0x0000, "bit": 0x0001}
        )
        runner.conn = SimpleNamespace(host="127.0.0.1", port=5000)
        runner.items = [{"id": "ordinary", "type": "read_word"}]
        runner.results = []
        _set_result_provenance(runner)

        def run_item(_item: dict[str, object]) -> dict[str, object]:
            runner._log(
                {
                    "item": "ordinary",
                    "label": "read_word",
                    "request_sequence": 1,
                    "seq": 1,
                    "retry": 0,
                    "connection_generation": 1,
                    "command": "0401",
                    "subcommand": "0000",
                    "expected_frame": "4E",
                    "received_frame": "4E",
                    "expected_serial": 1,
                    "received_serial": 1,
                    "expected_route_hex": "00ffff0300",
                    "received_route_hex": "00ffff0300",
                    "association_status": "matched",
                    "plc_evidence": True,
                    "ng_classification": "unclassified",
                    "end_code": "C051",
                }
            )
            return {"end_code": "C051"}

        runner.run_item = Mock(side_effect=run_item)  # type: ignore[method-assign]
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as temp_dir:
            runner.results_path = Path(temp_dir) / "results.json"
            runner.summary_path = Path(temp_dir) / "results.md"
            runner.checkpoint_path = Path(temp_dir) / "results.checkpoint.json"
            with redirect_stdout(StringIO()):
                self.assertEqual(runner.run(), 3)
            saved = json.loads(runner.results_path.read_text(encoding="utf-8"))

        self.assertIn("__result_provenance__", saved["errors"])
        self.assertIn(
            "matched nonzero PLC response has unclassified NG cause",
            saved["provenance_validation_errors"],
        )
        self.assertEqual(
            saved["ng_classifications"],
            [
                {
                    "request_sequence": 1,
                    "item": "ordinary",
                    "label": "read_word",
                    "end_code": "C051",
                    "classification": "unclassified",
                    "plc_evidence": True,
                }
            ],
        )


class ResultProvenanceValidationTests(unittest.TestCase):
    def _valid_result(self) -> tuple[dict[str, object], dict[str, str]]:
        digests = {
            "plan_sha256": "0" * 64,
            "tool_sha256": "1" * 64,
            "canonical_profile_json_sha256": "2" * 64,
            "required_manifest_sha256": "3" * 64,
        }
        values = {
            "numeric_writes": [],
            "bit_write_policy": {"write_value": 1, "reset_value": 0},
            "write_allow": [],
        }
        result: dict[str, object] = {
            "physical_target": {"cpu": "R120PCPU", "unit": "RJ71EN71"},
            "endpoint": {"host": "192.168.250.100", "port": 1025},
            "request_route": {
                "network": 0,
                "station": 255,
                "module_io": 1023,
                "multidrop": 0,
            },
            "run_started_utc": "2026-08-02T00:00:00+00:00",
            "run_finished_utc": "2026-08-02T00:01:00+00:00",
            "profile_id": "melsec:iq-r:rj71en71",
            "source_digests": dict(digests),
            "preapproved_values": values,
            "preapproved_values_sha256": canonical_json_sha256(values),
            "response_associations": [],
            "reset_results": [],
            "ng_classifications": [],
            "expected_item_count": 0,
            "recorded_item_count": 0,
            "started_items": 0,
            "results": [],
        }
        return result, digests

    def test_required_fields_are_enforced(self) -> None:
        result, digests = self._valid_result()
        self.assertEqual(validate_result_provenance(result, digests), [])
        del result["physical_target"]
        self.assertIn(
            "missing result provenance field: physical_target",
            validate_result_provenance(result, digests),
        )

    def test_source_and_value_digest_mutation_is_detected(self) -> None:
        result, digests = self._valid_result()
        result["source_digests"]["tool_sha256"] = "F" * 64  # type: ignore[index]
        result["preapproved_values"]["write_allow"] = [{"device": "D0", "span": 1}]  # type: ignore[index]
        problems = validate_result_provenance(result, digests)
        self.assertTrue(
            any("source digest mismatch for tool_sha256" in row for row in problems)
        )
        self.assertIn(
            "preapproved_values_sha256 does not match preapproved_values", problems
        )


if __name__ == "__main__":
    unittest.main()
