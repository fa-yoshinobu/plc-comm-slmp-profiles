#!/usr/bin/env python3
"""Plan-driven unit probe sweep.

Removes operator discretion from unit investigations:

- The plan JSON is the only instruction. Every required item in
  tools/unit_probe_plan_required.json must be present in the plan
  (or carry an explicit reviewed "waiver" string), otherwise the run
  is refused before any communication.
- Writes are allowed only to devices in the plan's "write_allow" list,
  with a span large enough for the item's cap. A write item without an
  allowlisted target is a validation error, never a silent skip.
- Limits are measured by automatic boundary search (exponential then
  binary), so fixed guess counts cannot be substituted for evidence.
- Each item records its measured outcome, and the run ends with a completeness summary. Exit codes:
  0 = complete, 2 = plan validation failed, 3 = completed with errors.
- One-off raw probes are discovery only. If they reveal profile-relevant facts,
  add a structured item here and in the reviewed plan instead of archiving an
  ad-hoc probe result.

Usage:
  python tools/run_unit_probe_plan.py --plan <plan.json> [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

TOOLS_DIR = Path(__file__).resolve().parent
REPO = TOOLS_DIR.parent
sys.path.insert(0, str(TOOLS_DIR))

import live_profile_probe as probe  # noqa: E402

if getattr(sys, "frozen", False):  # bundled single-file executable
    MANIFEST_PATH = (
        Path(getattr(sys, "_MEIPASS")) / "tools" / "unit_probe_plan_required.json"
    )
else:
    MANIFEST_PATH = TOOLS_DIR / "unit_probe_plan_required.json"
RANDOM_FIELD_CAP = 255  # count fields in random/monitor payloads are one byte
RAW_LONG_FAMILY_ROUTE_NGS = {"LTS", "LTC", "LSTS", "LSTC"}

# item type -> (param name, span need) for write allowlist validation
WRITE_PARAMS: dict[str, list[tuple[str, str]]] = {
    "write_word_verify": [("device", "one")],
    "write_bit_verify": [("device", "one")],
    "boundary_direct_write_word": [("device", "cap")],
    "boundary_direct_write_bit": [("device", "cap")],
    "boundary_random_write_word": [("word_device", "cap")],
    "boundary_random_write_word_weighted": [("dword_device", "cap")],
    "boundary_random_write_bit": [("device", "cap")],
    "boundary_random_write_word_ext": [("word_device", "cap")],
    "boundary_random_write_word_weighted_ext": [("dword_device", "cap")],
    "boundary_random_write_bit_ext": [("device", "cap")],
    "block_write": [("word_device", "word_points"), ("bit_device", "bit_points")],
}

RANDOM_TYPES = {
    "boundary_random_read_word",
    "boundary_random_write_word",
    "boundary_random_write_word_weighted",
    "boundary_random_write_bit",
    "boundary_random_read_word_ext",
    "boundary_random_write_word_ext",
    "boundary_random_write_word_weighted_ext",
    "boundary_random_write_bit_ext",
    "boundary_monitor_register",
    "boundary_monitor_register_ext",
}

NUMERIC_WRITE_VALUE_FIELDS = {
    "write_word_verify": "word_value",
    "boundary_direct_write_word": "word_value",
    "boundary_random_write_word": "word_value",
    "boundary_random_write_word_ext": "word_value",
    "boundary_random_write_word_weighted": "dword_value",
    "boundary_random_write_word_weighted_ext": "dword_value",
    "block_write": "word_value",
}

RESULT_PROVENANCE_REQUIRED_FIELDS = {
    "physical_target",
    "endpoint",
    "request_route",
    "run_started_utc",
    "run_finished_utc",
    "profile_id",
    "source_digests",
    "preapproved_values",
    "preapproved_values_sha256",
    "response_associations",
    "reset_results",
    "ng_classifications",
    "expected_item_count",
    "recorded_item_count",
}


def canonical_json_sha256(value: Any) -> str:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest().upper()


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def validate_result_provenance(
    result: dict[str, Any], expected_source_digests: dict[str, str]
) -> list[str]:
    """Validate required provenance fields and immutable source identities."""
    problems = [
        f"missing result provenance field: {field}"
        for field in sorted(RESULT_PROVENANCE_REQUIRED_FIELDS - result.keys())
    ]
    digests = result.get("source_digests")
    if not isinstance(digests, dict):
        problems.append("source_digests must be an object")
    else:
        for name, expected in expected_source_digests.items():
            actual = digests.get(name)
            if actual != expected:
                problems.append(
                    f"source digest mismatch for {name}: expected {expected}, got {actual}"
                )
    values = result.get("preapproved_values")
    if values is not None and result.get(
        "preapproved_values_sha256"
    ) != canonical_json_sha256(values):
        problems.append("preapproved_values_sha256 does not match preapproved_values")
    if result.get("recorded_item_count") != len(result.get("results", [])):
        problems.append("recorded_item_count does not match results length")
    if result.get("expected_item_count") != result.get("started_items"):
        problems.append("expected_item_count does not match started_items")
    associations = result.get("response_associations")
    if not isinstance(associations, list):
        problems.append("response_associations must be a list")
    else:
        for index, row in enumerate(associations):
            if not isinstance(row, dict):
                problems.append(f"response_associations[{index}] must be an object")
                continue
            if row.get("plc_evidence") is not True:
                if row.get("end_code") is not None:
                    problems.append(
                        f"response_associations[{index}] non-PLC evidence has an end code"
                    )
                continue
            end_code = row.get("end_code")
            try:
                numeric_end_code = int(end_code, 16)
            except (TypeError, ValueError):
                problems.append(
                    f"response_associations[{index}] matched PLC evidence has an invalid end code"
                )
                continue
            expected_class = classify_matched_end_code(
                str(row.get("item", "")),
                str(row.get("label", "")),
                numeric_end_code,
                str(result.get("profile_id", "")),
            )
            if row.get("ng_classification") != expected_class:
                problems.append(
                    f"response_associations[{index}] NG classification does not match deterministic plan context"
                )
            if expected_class == "unclassified":
                problems.append(
                    "matched nonzero PLC response has unclassified NG cause"
                )
    return problems


def classify_matched_end_code(
    item_id: str, label: str, end_code: int, profile_id: str = ""
) -> str:
    """Return only deterministic plan-context NG classifications."""
    if end_code == 0:
        return "not-applicable"
    if item_id.startswith("boundary_"):
        return "limit"
    if item_id == "write_policy_s":
        return "spec"
    if profile_id == "melsec:iq-f":
        if item_id == "monitor_execute":
            return "spec"
        if item_id == "ext_read_routes" and (
            label.startswith("route J\\") or label.startswith("route U3E0\\HG")
        ):
            return "spec"
        if item_id == "family_reachability" and label.startswith("family "):
            family = label.removeprefix("family ").split(" (", 1)[0]
            if family in {"V", "ZR", "RD", "LTN", "LSTN"}:
                return "family"
    if profile_id == "melsec:qnudv:qj71e71-100":
        if item_id == "ext_read_routes" and label.startswith("route U3E0\\HG"):
            return "spec"
        if item_id == "family_reachability" and label.startswith("family "):
            family = label.removeprefix("family ").split(" (", 1)[0]
            if family in {"RD", "LTN", "LSTN", "LCS", "LCC", "LCN", "LZ"}:
                return "family"
    if item_id == "family_reachability" and label.startswith("family "):
        family = label.removeprefix("family ").split(" (", 1)[0]
        if family in RAW_LONG_FAMILY_ROUTE_NGS:
            return "route"
    return "unclassified"


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def markdown_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", "<br>")


def markdown_table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(markdown_cell(cell) for cell in row) + " |")
    return lines


def display_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO).as_posix()
    except ValueError:
        return path.as_posix()


def result_target(item: dict[str, Any]) -> str:
    for key in ("device", "word_device", "dword_device"):
        if item.get(key):
            return str(item[key])
    if item.get("routes"):
        return "qualified routes"
    if item.get("families"):
        return "device families"
    return ""


def result_summary(item: dict[str, Any]) -> str:
    parts: list[str] = []
    if item.get("text"):
        parts.append(f"text={item['text']}")
    if item.get("end_code") is not None:
        parts.append(f"end={item['end_code']}")
    if item.get("end_codes"):
        parts.append("ends=" + ",".join(item["end_codes"]))
    if item.get("type") == "write_word_verify":
        if "readback_verified" in item:
            parts.append(f"value={item.get('value', '')}")
            parts.append(
                "readback=" + ("verified" if item["readback_verified"] else "failed")
            )
        else:
            parts.append("readback=unverified (legacy end-code-only evidence)")
    if item.get("type") == "write_bit_verify" and "reset_verified" in item:
        parts.append("on=" + ("verified" if item.get("primary_verified") else "failed"))
        parts.append(
            "reset-off=" + ("verified" if item["reset_verified"] else "failed")
        )
    if item.get("status"):
        parts.append(f"status={item['status']}")
    if item.get("largest_pass") is not None:
        parts.append(f"largest_pass={item['largest_pass']}")
    if item.get("first_fail") is not None:
        parts.append(f"first_fail={item['first_fail']}")
    if item.get("fail_end"):
        parts.append(f"fail_end={item['fail_end']}")
    if item.get("no_fail_up_to_cap") is not None:
        parts.append(f"no_fail_up_to_cap={item['no_fail_up_to_cap']}")
    if item.get("error"):
        parts.append(f"error={item['error']}")
    return "; ".join(parts)


def render_summary_markdown(summary: dict[str, Any], result_path: Path) -> str:
    profile = summary.get("profile", {})
    plan = summary.get("plan", "")
    plan_display = str(plan).replace("\\", "/")
    title = Path(plan_display).stem if plan_display else result_path.stem
    rows = summary.get("results", [])
    waived = summary.get("waived", [])
    errors = summary.get("errors", [])

    lines: list[str] = [
        "<!-- Generated by tools/run_unit_probe_plan.py. Do not edit manually. -->",
        "",
        f"# {title} Unit Probe Result",
        "",
        "This is a generated human-readable view of the canonical result JSON.",
        "",
    ]
    lines.extend(
        markdown_table(
            ["Item", "Value"],
            [
                ["Plan", plan_display],
                ["Plan SHA-256", summary.get("plan_sha256", "")],
                ["Result JSON", display_path(result_path)],
                ["Canonical profile ID", summary.get("profile_id", "")],
                ["Profile", profile.get("profile", "")],
                ["Frame", profile.get("frame", "")],
                ["Compatibility", profile.get("compat", "")],
                ["Target", summary.get("target", "")],
                [
                    "Items",
                    f"{summary.get('recorded_items', 0)}/{summary.get('started_items', 0)}",
                ],
                ["Waived", ", ".join(waived) if waived else "none"],
                ["Errors", ", ".join(errors) if errors else "none"],
                [
                    "Batch abort",
                    (summary.get("batch_abort") or {}).get("reason", "none"),
                ],
                [
                    "Numeric write values SHA-256",
                    summary.get("numeric_write_values_sha256", ""),
                ],
            ],
        )
    )

    boundary_rows: list[list[Any]] = []
    route_rows: list[list[Any]] = []
    family_rows: list[list[Any]] = []
    core_rows: list[list[Any]] = []

    for item in rows:
        item_id = str(item.get("id", ""))
        if item_id.startswith("boundary_"):
            boundary_rows.append(
                [
                    item_id,
                    item.get("type", ""),
                    result_target(item),
                    item.get("status", ""),
                    item.get("largest_pass", ""),
                    item.get("first_fail", item.get("no_fail_up_to_cap", "")),
                    item.get("fail_end", ""),
                ]
            )
        elif item_id == "ext_read_routes":
            for route, end_code in item.get("routes", {}).items():
                route_rows.append([route, end_code])
        elif item_id == "family_reachability":
            for family, entry in item.get("families", {}).items():
                if isinstance(entry, dict):
                    note = entry.get("note", "")
                    if entry.get("raw_device_code_probe"):
                        note = f"{note}; raw device code probe".strip("; ")
                    family_rows.append(
                        [
                            family,
                            entry.get("device", ""),
                            entry.get("access", ""),
                            entry.get("end_code", ""),
                            note,
                        ]
                    )
                else:
                    family_rows.append([family, "", "", entry, "legacy result shape"])
        else:
            core_rows.append(
                [
                    item_id,
                    item.get("type", item.get("status", "")),
                    result_target(item),
                    result_summary(item),
                ]
            )

    if core_rows:
        lines += ["", "## Core Items", ""]
        lines.extend(markdown_table(["ID", "Type", "Target", "Result"], core_rows))
    if boundary_rows:
        lines += ["", "## Boundaries", ""]
        lines.extend(
            markdown_table(
                [
                    "ID",
                    "Type",
                    "Target",
                    "Status",
                    "Largest pass",
                    "Fail/no-fail point",
                    "End",
                ],
                boundary_rows,
            )
        )
    if route_rows:
        lines += ["", "## Qualified Routes", ""]
        lines.extend(markdown_table(["Route", "End code"], route_rows))
    if family_rows:
        lines += ["", "## Device Families", ""]
        lines.extend(
            markdown_table(
                ["Family", "Device", "Access", "End code", "Note"], family_rows
            )
        )
    lines.append("")
    return "\n".join(lines)


def route_family(route_device: str) -> str:
    text = route_device.strip().upper()
    if "\\" in text or "/" in text:
        sep = "\\" if "\\" in text else "/"
        _, raw = text.split(sep, 1)
    else:
        raw = text
    code, _ = probe.parse_device(raw)
    return code


class PlanError(Exception):
    pass


class Runner:
    def __init__(self, plan_path: Path, out_dir: Path | None) -> None:
        self.plan_path = plan_path
        self.plan = load_json(plan_path)
        self.plan_sha256 = hashlib.sha256(plan_path.read_bytes()).hexdigest().upper()
        self.manifest = load_json(MANIFEST_PATH)
        self.profile_registry = load_json(probe.CAPABILITY_JSON)["profiles"]
        conn = self.plan.get("connection", {})
        self.conn = SimpleNamespace(
            host=conn.get("host", "192.168.250.100"),
            port=int(conn.get("port", 1025)),
            timeout=float(conn.get("timeout", 2.0)),
        )
        self.frame_opts = {
            "monitoring_timer": int(conn.get("monitoring_timer", 0x0010)),
            "network": int(conn.get("network", 0x00)),
            "station": int(conn.get("station", 0xFF)),
            "module_io": int(conn.get("module_io", 0x03FF)),
            "multidrop": int(conn.get("multidrop", 0x00)),
        }
        self.profile_id = self.plan.get("profile_id")
        prof = self.plan["profile"]
        load_profile_id = (
            self.profile_id
            if isinstance(self.profile_id, str)
            and self.profile_id in self.profile_registry
            else prof["base"]
        )
        self.profile = probe.load_probe_profile(
            SimpleNamespace(
                profile=load_profile_id,
                frame=prof.get("frame"),
                compat=prof.get("compat"),
                word_subcommand=None,
                bit_subcommand=None,
                ext_word_subcommand=None,
                ext_bit_subcommand=None,
            )
        )
        self.items: list[dict[str, Any]] = self.plan["items"]
        self.numeric_write_values = self._collect_numeric_write_values()
        self.numeric_write_values_sha256 = canonical_json_sha256(
            self.numeric_write_values
        )
        self.preapproved_values = {
            "numeric_writes": self.numeric_write_values,
            "bit_write_policy": {"write_value": 1, "reset_value": 0},
            "write_allow": self.plan.get("write_allow", []),
        }
        self.preapproved_values_sha256 = canonical_json_sha256(self.preapproved_values)
        self.source_digests = {
            "plan_sha256": self.plan_sha256,
            "tool_sha256": file_sha256(Path(__file__)),
            "canonical_profile_json_sha256": file_sha256(probe.CAPABILITY_JSON),
            "required_manifest_sha256": file_sha256(MANIFEST_PATH),
        }
        self.write_allow: dict[str, int] = {
            entry["device"].strip().upper(): int(entry["span"])
            for entry in self.plan.get("write_allow", [])
        }
        self.results_path = (
            out_dir / "results.json"
            if out_dir is not None
            else self.plan_path.parent
            / "results"
            / f"{self.plan.get('name', self.plan_path.stem)}.json"
        )
        self.summary_path = self.results_path.with_suffix(".md")
        self.checkpoint_path = self.results_path.with_name(
            f"{self.results_path.stem}.checkpoint.json"
        )
        self.results: list[dict[str, Any]] = []
        self._item_response_associations: list[dict[str, Any]] = []
        self.response_associations: list[dict[str, Any]] = []
        self._connection_generation = 0
        self._request_sequence = 0
        self._checkpoint_record: dict[str, Any] | None = None
        self._pending_interrupt: KeyboardInterrupt | None = None

    # ---------------- validation ----------------

    def _collect_numeric_write_values(self) -> list[dict[str, Any]]:
        values: list[dict[str, Any]] = []
        for item in self.items:
            if "waiver" in item:
                continue
            item_type = item.get("type", "")
            field = NUMERIC_WRITE_VALUE_FIELDS.get(item_type)
            params = item.get("params", {})
            if field is None or (
                item_type == "block_write" and not params.get("word_device")
            ):
                continue
            values.append(
                {
                    "item_id": item.get("id"),
                    "item_type": item_type,
                    "field": field,
                    "value": params.get(field),
                }
            )
        return values

    def validate(self) -> list[str]:
        problems: list[str] = []
        physical_target = self.plan.get("physical_target")
        if not isinstance(physical_target, dict):
            problems.append("physical_target must identify the exact cpu and unit")
        else:
            for field in ("cpu", "unit"):
                if (
                    not isinstance(physical_target.get(field), str)
                    or not physical_target[field].strip()
                ):
                    problems.append(
                        f"physical_target.{field} must be a non-empty string"
                    )
        prof = self.plan.get("profile", {})
        if not isinstance(self.profile_id, str) or not self.profile_id.strip():
            problems.append("profile_id must be a non-empty exact canonical profile id")
        elif self.profile_id not in self.profile_registry:
            problems.append(
                f"profile_id {self.profile_id!r} is not present in the canonical profile registry"
            )
        else:
            canonical = self.profile_registry[self.profile_id]
            expected_base = (
                canonical.get("base_profile")
                if self.profile_id.count(":") >= 2
                else self.profile_id
            )
            for field, expected in (
                ("base", expected_base),
                ("frame", canonical["frame"]),
                ("compat", canonical["compat"]),
            ):
                if prof.get(field) != expected:
                    problems.append(
                        f"profile.{field} must be {expected!r} for canonical {self.profile_id!r}, "
                        f"got {prof.get(field)!r}"
                    )
            if self.profile.name != self.profile_id:
                problems.append(
                    f"loaded profile {self.profile.name!r} does not preserve profile_id {self.profile_id!r}"
                )
            if (
                self.profile.frame != canonical["frame"]
                or self.profile.compat != canonical["compat"]
            ):
                problems.append(
                    "loaded frame/compat do not agree with the canonical profile row"
                )

        by_id = {item["id"]: item for item in self.items}
        if len(by_id) != len(self.items):
            problems.append("duplicate item ids in plan")
        first_item = self.items[0] if self.items else None
        if not (
            isinstance(first_item, dict)
            and first_item.get("id") == "direct_read_word"
            and first_item.get("type") == "read_word"
            and first_item.get("params") == {"device": "D0", "points": 1}
        ):
            problems.append(
                "first item must be direct_read_word: read exactly one word from D0"
            )

        for item_id, expected_type in self.manifest["required_items"].items():
            item = by_id.get(item_id)
            if item is None:
                problems.append(
                    f"missing required item: {item_id} (type {expected_type})"
                )
                continue
            if "waiver" in item:
                if not str(item["waiver"]).strip():
                    problems.append(
                        f"item {item_id}: waiver must be a non-empty reason"
                    )
                continue
            if item.get("type") != expected_type:
                problems.append(
                    f"item {item_id}: type must be {expected_type}, got {item.get('type')}"
                )

        for item in self.items:
            if "waiver" in item:
                continue
            item_type = item.get("type", "")
            for param, need in WRITE_PARAMS.get(item_type, []):
                target = item.get("params", {}).get(param)
                if target is None:
                    continue  # optional half of a block item
                span_needed = 1
                if need == "cap":
                    span_needed = int(item["params"].get("cap", 1)) + 1
                elif need != "one":
                    span_needed = int(item["params"].get(need, 1)) + 1
                allowed = self.write_allow.get(str(target).strip().upper())
                if allowed is None:
                    problems.append(
                        f"item {item['id']}: write target {target!r} is not in write_allow"
                    )
                elif allowed < span_needed:
                    problems.append(
                        f"item {item['id']}: write_allow span for {target!r} is {allowed}, needs >= {span_needed}"
                    )
            if item_type in RANDOM_TYPES:
                cap = int(item.get("params", {}).get("cap", RANDOM_FIELD_CAP))
                if cap > RANDOM_FIELD_CAP:
                    problems.append(
                        f"item {item['id']}: cap {cap} exceeds one-byte count field limit {RANDOM_FIELD_CAP}"
                    )
            value_field = NUMERIC_WRITE_VALUE_FIELDS.get(item_type)
            params = item.get("params", {})
            if value_field is not None and not (
                item_type == "block_write" and not params.get("word_device")
            ):
                value = params.get(value_field)
                maximum = 0xFFFFFFFF if value_field == "dword_value" else 0xFFFF
                if not isinstance(value, int) or isinstance(value, bool):
                    problems.append(
                        f"item {item['id']}: {value_field} must be an explicit preapproved integer"
                    )
                elif not 0 <= value <= maximum:
                    problems.append(
                        f"item {item['id']}: {value_field} must be in 0..{maximum}, got {value}"
                    )

        routes_item = by_id.get("ext_read_routes")
        if routes_item is not None and "waiver" not in routes_item:
            routes: dict[str, str] = routes_item.get("params", {}).get("routes", {})
            for required in self.manifest["required_ext_read_routes"]:
                if required not in routes:
                    problems.append(
                        f"ext_read_routes: missing required route {required}"
                    )

        fam_item = by_id.get("family_reachability")
        if fam_item is not None and "waiver" not in fam_item:
            overrides = fam_item.get("params", {}).get("overrides", {})
            unknown = set(overrides) - set(self.manifest["required_families"])
            if unknown:
                problems.append(
                    f"family_reachability: unknown families in overrides: {sorted(unknown)}"
                )
        return problems

    def describe(self) -> None:
        print(f"plan: {self.plan_path}")
        print(f"plan_sha256: {self.plan_sha256}")
        print(f"target: {self.conn.host}:{self.conn.port} timeout={self.conn.timeout}s")
        print(f"profile_id: {self.profile_id}")
        print(
            f"profile: {self.profile.name} frame={self.profile.frame} compat={self.profile.compat}"
        )
        print(f"numeric_write_values_sha256: {self.numeric_write_values_sha256}")
        print("preapproved_numeric_write_values:")
        for entry in self.numeric_write_values:
            print(f"  {entry['item_id']}.{entry['field']}={entry['value']}")
        print(
            f"items: {len(self.items)} (required: {len(self.manifest['required_items'])})"
        )
        writes = sorted(self.write_allow.items())
        print("write_allow:")
        for device, span in writes:
            print(f"  {device}  span={span}")
        for item in self.items:
            mark = "WAIVED" if "waiver" in item else item.get("type", "?")
            print(f"  - {item['id']}  [{mark}]")

    # ---------------- low-level probing ----------------

    def _log(self, row: dict[str, Any]) -> None:
        association = {
            key: row.get(key)
            for key in (
                "item",
                "label",
                "request_sequence",
                "seq",
                "retry",
                "connection_generation",
                "command",
                "subcommand",
                "expected_frame",
                "received_frame",
                "expected_serial",
                "received_serial",
                "expected_route_hex",
                "received_route_hex",
                "association_status",
                "plc_evidence",
                "ng_classification",
                "end_code",
                "error",
                "detail",
            )
        }
        self._item_response_associations.append(association)
        self.response_associations.append(association)

    def _persist_checkpoint(self) -> None:
        checkpoint_path = getattr(self, "checkpoint_path", None)
        checkpoint_record = getattr(self, "_checkpoint_record", None)
        if checkpoint_path is None or checkpoint_record is None:
            return
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        staging_path = checkpoint_path.with_name(f"{checkpoint_path.name}.tmp")
        staging_path.write_text(
            json.dumps(
                checkpoint_record, ensure_ascii=False, indent=2, sort_keys=False
            ),
            encoding="utf-8",
        )
        staging_path.replace(checkpoint_path)

    def _record_pretransmission_value(
        self,
        *,
        item_id: str,
        item_type: str,
        device: str,
        value: int,
        value_source: str,
    ) -> None:
        self._checkpoint_record = {
            "plan": str(getattr(self, "plan_path", "")),
            "plan_sha256": getattr(self, "plan_sha256", None),
            "profile_id": getattr(self, "profile_id", None),
            "profile": probe.profile_context(self.profile)
            if hasattr(self, "profile")
            else None,
            "numeric_write_values": getattr(self, "numeric_write_values", None),
            "numeric_write_values_sha256": getattr(
                self, "numeric_write_values_sha256", None
            ),
            "item_id": item_id,
            "item_type": item_type,
            "phase": "prepared-before-transmission",
            "device": device,
            "value": value,
            "value_source": value_source,
        }
        self._persist_checkpoint()

    def _finalize_checkpoint(self, item_id: str, result: dict[str, Any]) -> None:
        checkpoint_record = getattr(self, "_checkpoint_record", None)
        if checkpoint_record is None or checkpoint_record.get("item_id") != item_id:
            return
        self._checkpoint_record = {
            **checkpoint_record,
            "phase": "completed",
            "result": result,
        }
        self._persist_checkpoint()

    def _clear_checkpoint(self) -> None:
        checkpoint_path = getattr(self, "checkpoint_path", None)
        if checkpoint_path is not None:
            checkpoint_path.unlink(missing_ok=True)
        self._checkpoint_record = None

    def _exchange(
        self,
        item_id: str,
        label: str,
        requests: list[tuple[int, int, bytes]],
        stop_on_nonzero: bool = True,
        capture_data: bool = False,
        max_retries: int = 1,
    ) -> list[dict[str, Any]]:
        """Send requests on one socket and return per-request rows."""
        rows: list[dict[str, Any]] = []
        for retry in range(max_retries + 1):
            self._connection_generation += 1
            generation = self._connection_generation
            current: dict[str, Any] | None = None
            try:
                with probe.open_socket(self.conn) as sock:
                    for index, (command, subcommand, data) in enumerate(
                        requests, start=1
                    ):
                        frame = probe.request_frame(
                            self.profile,
                            command,
                            subcommand,
                            data,
                            serial=index,
                            **self.frame_opts,
                        )
                        self._request_sequence += 1
                        expected_frame = self.profile.frame.strip().upper()
                        expected_serial = (
                            int.from_bytes(frame[2:4], "little")
                            if expected_frame == "4E"
                            else None
                        )
                        expected_route = (
                            frame[6:11].hex()
                            if expected_frame == "4E"
                            else frame[2:7].hex()
                        )
                        current = {
                            "item": item_id,
                            "label": label,
                            "request_sequence": self._request_sequence,
                            "seq": index,
                            "retry": retry,
                            "connection_generation": generation,
                            "command": f"{command:04X}",
                            "subcommand": f"{subcommand:04X}",
                            "expected_frame": expected_frame,
                            "expected_serial": expected_serial,
                            "expected_route_hex": expected_route,
                        }
                        response = probe.send_request(sock, self.profile, frame)
                        row = {
                            **current,
                            "end_code": f"{response.end_code:04X}",
                            "data_bytes": len(response.data),
                            "received_frame": response.frame,
                            "received_serial": response.serial,
                            "received_route_hex": response.route_hex,
                            "frame": response.frame,
                            "serial": response.serial,
                            "route_hex": response.route_hex,
                            "association_status": "matched",
                            "plc_evidence": True,
                            "ng_classification": classify_matched_end_code(
                                item_id,
                                label,
                                response.end_code,
                                self.profile_id,
                            ),
                        }
                        if capture_data:
                            row["data_hex"] = response.data.hex()
                        rows.append(row)
                        self._log(row)
                        current = None
                        if stop_on_nonzero and response.end_code != 0:
                            return rows
                return rows
            except Exception as exc:  # noqa: BLE001 -- every failed attempt is append-only evidence
                mismatch = isinstance(exc, probe.ResponseAssociationError)
                row = {
                    **(
                        current
                        or {
                            "item": item_id,
                            "label": label,
                            "request_sequence": None,
                            "seq": None,
                            "retry": retry,
                            "connection_generation": generation,
                            "command": None,
                            "subcommand": None,
                            "expected_frame": self.profile.frame.strip().upper(),
                            "expected_serial": None,
                            "expected_route_hex": None,
                        }
                    ),
                    "received_frame": getattr(exc, "received_frame", None),
                    "received_serial": getattr(exc, "received_serial", None),
                    "received_route_hex": getattr(exc, "received_route_hex", None),
                    "association_status": "mismatch" if mismatch else "no-response",
                    "plc_evidence": False,
                    "ng_classification": "non-plc-diagnostic"
                    if mismatch
                    else "unverified",
                    "error": type(exc).__name__,
                    "detail": str(exc) or type(exc).__name__,
                }
                rows.append(row)
                self._log(row)
                if retry < max_retries:
                    time.sleep(1.0)
        return rows

    def _end_code(self, rows: list[dict[str, Any]]) -> str | None:
        for row in rows:
            if "error" not in row:
                return row["end_code"]
        return None

    def _response_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in rows if "error" not in row]

    def _register_bit_cleanup_target(self, target: dict[str, Any]) -> None:
        """Remember a bit range before an ON request can reach the transport."""
        registry: dict[str, dict[str, Any]] = getattr(self, "_bit_cleanup_targets", {})
        key = json.dumps(target, sort_keys=True, separators=(",", ":"))
        registry[key] = dict(target)
        self._bit_cleanup_targets = registry

    def _discard_bit_cleanup_target(self, target: dict[str, Any]) -> None:
        """Remove a range when an exact PLC rejection proves the ON write was not applied."""
        registry: dict[str, dict[str, Any]] = getattr(self, "_bit_cleanup_targets", {})
        key = json.dumps(target, sort_keys=True, separators=(",", ":"))
        registry.pop(key, None)
        self._bit_cleanup_targets = registry

    @staticmethod
    def _cleanup_not_required(target: dict[str, Any]) -> dict[str, Any]:
        return {
            "target": dict(target),
            "reset_required": False,
            "reset_attempted": False,
            "reset_accepted": False,
            "reset_readback_attempted": False,
            "reset_verified": True,
            "reset_end_codes": [],
            "reset_disposition": "not required: PLC explicitly rejected the ON write",
        }

    def _cleanup_bit_target(
        self,
        item_id: str,
        target: dict[str, Any],
        *,
        label: str,
    ) -> dict[str, Any]:
        """Use independent connections to write OFF and prove the final OFF state."""
        kind = target["kind"]
        device = target["device"]
        count = int(target["count"])
        sub = self.profile.subcommands
        if kind == "direct":
            reset_payload = probe.device_payload(
                self.profile, device, count, probe.pack_bits([False] * count)
            )
            read_payload = probe.device_payload(self.profile, device, count)
            reset_request = (probe.COMMAND_DEVICE_WRITE, sub["bit"], reset_payload)
            read_request = (probe.COMMAND_DEVICE_READ, sub["bit"], read_payload)
            expected_bytes = None
        elif kind == "direct_ext":
            reset_payload = probe.extended_device_payload(
                self.profile, device, count, probe.pack_bits([False] * count)
            )
            read_payload = probe.extended_device_payload(self.profile, device, count)
            reset_request = (probe.COMMAND_DEVICE_WRITE, sub["ext_bit"], reset_payload)
            read_request = (probe.COMMAND_DEVICE_READ, sub["ext_bit"], read_payload)
            expected_bytes = None
        elif kind in ("random", "random_ext"):
            generator = (
                probe.generated_devices
                if kind == "random_ext"
                else probe.generated_plain_devices
            )
            devices = generator(device, count)
            payload_fn = (
                probe.random_write_bits_ext_payload
                if kind == "random_ext"
                else probe.random_write_bits_payload
            )
            reset_request = (
                probe.COMMAND_DEVICE_WRITE_RANDOM,
                sub["ext_bit" if kind == "random_ext" else "bit"],
                payload_fn(self.profile, devices, False),
            )
            if kind == "random_ext":
                read_payload = probe.extended_device_payload(
                    self.profile, device, count
                )
                read_request = (probe.COMMAND_DEVICE_READ, sub["ext_bit"], read_payload)
            else:
                read_payload = probe.device_payload(self.profile, device, count)
                read_request = (probe.COMMAND_DEVICE_READ, sub["bit"], read_payload)
            expected_bytes = None
        elif kind == "block":
            reset_request = (
                probe.COMMAND_DEVICE_WRITE_BLOCK,
                sub["word"],
                probe.block_access_payload(
                    self.profile,
                    word_device=None,
                    word_points=0,
                    bit_device=device,
                    bit_points=count,
                    bit_data=probe.pack_words([0] * count),
                ),
            )
            read_request = (
                probe.COMMAND_DEVICE_READ_BLOCK,
                sub["word"],
                probe.block_access_payload(
                    self.profile,
                    word_device=None,
                    word_points=0,
                    bit_device=device,
                    bit_points=count,
                ),
            )
            expected_bytes = count * 2
        else:
            raise PlanError(f"unknown bit cleanup target kind: {kind}")

        operation_prefix = f"{label} " if label else ""
        result: dict[str, Any] = {
            "target": dict(target),
            "reset_required": True,
            "reset_attempted": True,
            "reset_accepted": False,
            "reset_readback_attempted": False,
            "reset_verified": False,
            "reset_end_codes": [],
        }
        interrupted: KeyboardInterrupt | None = None
        try:
            reset_rows = self._exchange(
                item_id,
                f"{operation_prefix}reset-off",
                [reset_request],
                max_retries=1,
            )
        except KeyboardInterrupt as exc:
            interrupted = exc
            reset_rows = []
            result["reset_cancelled"] = True
            result["reset_failure"] = "OFF reset was interrupted"
        reset_responses = self._response_rows(reset_rows)
        result["reset_end_codes"].extend(row["end_code"] for row in reset_responses)
        result["reset_accepted"] = bool(
            reset_responses and reset_responses[0]["end_code"] == "0000"
        )
        if not result["reset_accepted"]:
            result.setdefault("reset_failure", "OFF reset was not accepted")
            self._pending_interrupt = (
                getattr(self, "_pending_interrupt", None) or interrupted
            )
            return result

        result["reset_readback_attempted"] = True
        try:
            read_rows = self._exchange(
                item_id,
                f"{operation_prefix}read-off",
                [read_request],
                capture_data=True,
                max_retries=1,
            )
        except KeyboardInterrupt as exc:
            interrupted = interrupted or exc
            read_rows = []
            result["reset_readback_cancelled"] = True
            result["reset_failure"] = "OFF readback was interrupted"
        read_responses = self._response_rows(read_rows)
        result["reset_end_codes"].extend(row["end_code"] for row in read_responses)
        if read_responses and read_responses[0]["end_code"] == "0000":
            data = bytes.fromhex(read_responses[0].get("data_hex", ""))
            if kind == "block":
                result["reset_verified"] = len(data) == expected_bytes and not any(data)
            else:
                try:
                    result["reset_verified"] = (
                        probe.unpack_bits(data, count) == [False] * count
                    )
                except (ValueError, IndexError):
                    result["reset_verified"] = False
        if not result["reset_verified"]:
            result.setdefault(
                "reset_failure", "OFF readback was missing, malformed, or not OFF"
            )
        self._pending_interrupt = (
            getattr(self, "_pending_interrupt", None) or interrupted
        )
        return result

    def _run_independent_bit_cleanup_sweep(self) -> list[dict[str, Any]]:
        targets = list(getattr(self, "_bit_cleanup_targets", {}).values())
        return [
            self._cleanup_bit_target(
                "__bit_cleanup_sweep__", target, label=f"cleanup-sweep-{index}"
            )
            for index, target in enumerate(targets, start=1)
        ]

    # ---------------- boundary search ----------------

    def _search_boundary(
        self, item_id: str, probe_fn: Callable[[int], list[dict[str, Any]]], cap: int
    ) -> dict[str, Any]:
        def attempt(count: int) -> str | None:
            rows = probe_fn(count)
            code = self._end_code(rows)
            print(
                f"    {item_id}: count={count} -> {code if code is not None else 'ERROR'}",
                flush=True,
            )
            return code

        count = 1
        last_pass = 0
        first_fail: int | None = None
        fail_code: str | None = None
        while count <= cap:
            code = attempt(count)
            if code is None:
                return {"status": "error", "at_count": count}
            if code == "0000":
                last_pass = count
                if count == cap:
                    break
                count = min(count * 2, cap)
            else:
                first_fail = count
                fail_code = code
                break
        if first_fail is None:
            return {
                "status": "limit",
                "largest_pass": last_pass,
                "no_fail_up_to_cap": cap,
            }
        lo, hi = last_pass, first_fail
        while hi - lo > 1:
            mid = (lo + hi) // 2
            code = attempt(mid)
            if code is None:
                return {"status": "error", "at_count": mid}
            if code == "0000":
                lo = mid
            else:
                hi = mid
                fail_code = code
        if lo == 0:
            return {"status": "fail", "first_fail": hi, "fail_end": fail_code}
        return {
            "status": "limit",
            "largest_pass": lo,
            "first_fail": hi,
            "fail_end": fail_code,
        }

    # ---------------- item executors ----------------

    def _word_value(self, params: dict[str, Any]) -> int:
        return int(params["word_value"])

    def _dword_value(self, params: dict[str, Any]) -> int:
        return int(params["dword_value"])

    def run_item(self, item: dict[str, Any]) -> dict[str, Any]:
        item_id = item["id"]
        params: dict[str, Any] = item.get("params", {})
        item_type = item["type"]
        p = self.profile
        sub = p.subcommands

        def ex(
            label: str,
            requests: list[tuple[int, int, bytes]],
            stop_on_nonzero: bool = True,
        ) -> list[dict[str, Any]]:
            return self._exchange(item_id, label, requests, stop_on_nonzero)

        if item_type == "type_name":
            rows = self._exchange(
                item_id,
                "type-name",
                [(probe.COMMAND_TYPE_NAME, 0x0000, b"")],
                capture_data=True,
            )
            result: dict[str, Any] = {"end_code": self._end_code(rows)}
            response_rows = self._response_rows(rows)
            if (
                result["end_code"] == "0000"
                and response_rows
                and response_rows[0].get("data_hex")
            ):
                data = bytes.fromhex(response_rows[0]["data_hex"])
                result["raw_hex"] = response_rows[0]["data_hex"]
                result["text"] = (
                    data[:16].rstrip(b"\x00 ").decode("ascii", errors="replace")
                )
                if len(data) >= 18:
                    result["type_code_hex"] = data[16:18].hex()
            return result

        if item_type in ("read_word", "read_bit"):
            bit = item_type == "read_bit"
            data = probe.device_payload(
                p, params["device"], int(params.get("points", 1))
            )
            rows = ex(
                item_type,
                [(probe.COMMAND_DEVICE_READ, sub["bit" if bit else "word"], data)],
            )
            return {"device": params["device"], "end_code": self._end_code(rows)}

        if item_type == "write_word_verify":
            device = params["device"]
            value = self._word_value(params)
            value_source = "preapproved"
            self._record_pretransmission_value(
                item_id=item_id,
                item_type=item_type,
                device=device,
                value=value,
                value_source=value_source,
            )
            rows = self._exchange(
                item_id,
                "write+readback",
                [
                    (
                        probe.COMMAND_DEVICE_WRITE,
                        sub["word"],
                        probe.device_payload(p, device, 1, probe.pack_words([value])),
                    ),
                    (
                        probe.COMMAND_DEVICE_READ,
                        sub["word"],
                        probe.device_payload(p, device, 1),
                    ),
                ],
                capture_data=True,
            )
            responses = self._response_rows(rows)
            result = {
                "device": device,
                "value": value,
                "value_source": value_source,
                "end_codes": [row["end_code"] for row in responses],
                "write_accepted": bool(
                    responses and responses[0]["end_code"] == "0000"
                ),
                "readback_verified": False,
            }
            if not result["write_accepted"]:
                result["verification_failure"] = "write was not accepted"
                return result
            if len(responses) < 2 or responses[1]["end_code"] != "0000":
                result["verification_failure"] = (
                    "readback did not complete successfully"
                )
                return result
            readback = bytes.fromhex(responses[1].get("data_hex", ""))
            if len(readback) != 2:
                result["verification_failure"] = (
                    f"readback length was {len(readback)} bytes; expected 2"
                )
                return result
            read_value = probe.unpack_words(readback, 1)[0]
            result["read_value"] = read_value
            result["readback_verified"] = read_value == value
            if read_value != value:
                result["verification_failure"] = (
                    f"readback {read_value} did not equal written value {value}"
                )
            return result

        if item_type == "write_bit_verify":
            device = params["device"]
            target = {"kind": "direct", "device": device, "count": 1}
            self._register_bit_cleanup_target(target)
            on_request = (
                probe.COMMAND_DEVICE_WRITE,
                sub["bit"],
                probe.device_payload(p, device, 1, probe.pack_bits([True])),
            )
            read_request = (
                probe.COMMAND_DEVICE_READ,
                sub["bit"],
                probe.device_payload(p, device, 1),
            )
            interrupted: KeyboardInterrupt | None = None
            try:
                on_rows = self._exchange(
                    item_id, "write-on", [on_request], max_retries=0
                )
            except KeyboardInterrupt as exc:
                interrupted = exc
                on_rows = []
            on_responses = self._response_rows(on_rows)
            result = {
                "device": device,
                "end_codes": [row["end_code"] for row in on_responses],
                "on_write_accepted": bool(
                    on_responses and on_responses[0]["end_code"] == "0000"
                ),
                "primary_verified": False,
                "reset_attempted": False,
                "reset_verified": False,
            }
            read_rows: list[dict[str, Any]] = []
            if result["on_write_accepted"]:
                try:
                    read_rows = self._exchange(
                        item_id, "read-on", [read_request], capture_data=True
                    )
                except KeyboardInterrupt as exc:
                    interrupted = interrupted or exc
                    result["primary_cancelled"] = True
                    result["primary_failure"] = "ON readback was interrupted"
            else:
                result["primary_failure"] = (
                    "ON write was not accepted or its outcome is unknown"
                )

            read_responses = self._response_rows(read_rows)
            result["end_codes"].extend(row["end_code"] for row in read_responses)

            if read_responses and read_responses[0]["end_code"] == "0000":
                readback = bytes.fromhex(read_responses[0].get("data_hex", ""))
                result["primary_verified"] = len(readback) == 1 and probe.unpack_bits(
                    readback, 1
                ) == [True]
            if not result["primary_verified"]:
                result.setdefault(
                    "primary_failure", "ON readback was missing, malformed, or not ON"
                )
            explicitly_rejected = bool(
                on_responses and on_responses[0]["end_code"] != "0000"
            )
            if explicitly_rejected:
                self._discard_bit_cleanup_target(target)
                cleanup = self._cleanup_not_required(target)
            else:
                cleanup = self._cleanup_bit_target(item_id, target, label="")
            result.update(
                {key: value for key, value in cleanup.items() if key != "target"}
            )
            result["reset_target"] = cleanup["target"]
            result["end_codes"].extend(cleanup["reset_end_codes"])
            self._pending_interrupt = (
                getattr(self, "_pending_interrupt", None) or interrupted
            )
            return result

        if item_type in ("boundary_direct_read_word", "boundary_direct_read_bit"):
            bit = item_type.endswith("bit")
            device = params["device"]
            cap = int(params["cap"])

            def fn(count: int) -> list[dict[str, Any]]:
                data = probe.device_payload(p, device, count)
                return ex(
                    f"count={count}",
                    [(probe.COMMAND_DEVICE_READ, sub["bit" if bit else "word"], data)],
                )

            return {"device": device, **self._search_boundary(item_id, fn, cap)}

        if item_type == "boundary_direct_write_word":
            device = params["device"]
            cap = int(params["cap"])
            value = self._word_value(params)
            self._record_pretransmission_value(
                item_id=item_id,
                item_type=item_type,
                device=device,
                value=value,
                value_source="preapproved",
            )

            def fn(count: int) -> list[dict[str, Any]]:
                data = probe.device_payload(
                    p, device, count, probe.pack_words([value] * count)
                )
                return ex(
                    f"count={count}", [(probe.COMMAND_DEVICE_WRITE, sub["word"], data)]
                )

            return {
                "device": device,
                "value": value,
                "value_source": "preapproved",
                **self._search_boundary(item_id, fn, cap),
            }

        if item_type == "boundary_direct_write_bit":
            device = params["device"]
            cap = int(params["cap"])
            cleanup_attempts: list[dict[str, Any]] = []

            def fn(count: int) -> list[dict[str, Any]]:
                target = {"kind": "direct", "device": device, "count": count}
                self._register_bit_cleanup_target(target)
                write = probe.device_payload(
                    p, device, count, probe.pack_bits([True] * count)
                )
                try:
                    rows = self._exchange(
                        item_id,
                        f"count={count}",
                        [(probe.COMMAND_DEVICE_WRITE, sub["bit"], write)],
                        max_retries=0,
                    )
                except KeyboardInterrupt as exc:
                    self._pending_interrupt = (
                        getattr(self, "_pending_interrupt", None) or exc
                    )
                    rows = [
                        {
                            "error": type(exc).__name__,
                            "detail": str(exc) or "probe interrupted",
                            "retry": 0,
                        }
                    ]
                responses = self._response_rows(rows)
                if responses and responses[0]["end_code"] != "0000":
                    self._discard_bit_cleanup_target(target)
                    cleanup_attempts.append(self._cleanup_not_required(target))
                else:
                    cleanup_attempts.append(
                        self._cleanup_bit_target(
                            item_id, target, label=f"count={count}"
                        )
                    )
                return rows

            outcome = {"device": device, **self._search_boundary(item_id, fn, cap)}
            outcome["reset_required"] = any(
                row["reset_required"] for row in cleanup_attempts
            )
            outcome["reset_attempted"] = all(
                not row["reset_required"] or row["reset_attempted"]
                for row in cleanup_attempts
            )
            outcome["reset_verified"] = bool(cleanup_attempts) and all(
                row["reset_verified"] for row in cleanup_attempts
            )
            outcome["reset_attempts"] = cleanup_attempts
            if not outcome["reset_verified"]:
                outcome["reset_failure"] = (
                    "one or more boundary direct bit ranges lack proven OFF state"
                )
            return outcome

        if item_type in ("boundary_random_read_word", "boundary_random_read_word_ext"):
            ext = item_type.endswith("_ext")
            template = params["word_device"]
            cap = int(params.get("cap", RANDOM_FIELD_CAP))
            gen = probe.generated_devices if ext else probe.generated_plain_devices
            payload_fn = (
                probe.random_read_ext_payload if ext else probe.random_read_payload
            )
            subcommand = sub["ext_word" if ext else "word"]

            def fn(count: int) -> list[dict[str, Any]]:
                data = payload_fn(p, gen(template, count), [])
                return ex(
                    f"count={count}",
                    [(probe.COMMAND_DEVICE_READ_RANDOM, subcommand, data)],
                )

            return {"word_device": template, **self._search_boundary(item_id, fn, cap)}

        if item_type in (
            "boundary_random_write_word",
            "boundary_random_write_word_ext",
        ):
            ext = item_type.endswith("_ext")
            template = params["word_device"]
            cap = int(params.get("cap", RANDOM_FIELD_CAP))
            value = self._word_value(params)
            self._record_pretransmission_value(
                item_id=item_id,
                item_type=item_type,
                device=template,
                value=value,
                value_source="preapproved",
            )
            gen = probe.generated_devices if ext else probe.generated_plain_devices
            payload_fn = (
                probe.random_write_words_ext_payload
                if ext
                else probe.random_write_words_payload
            )
            subcommand = sub["ext_word" if ext else "word"]

            def fn(count: int) -> list[dict[str, Any]]:
                data = payload_fn(
                    p, gen(template, count), [], word_value=value, dword_value=0
                )
                return ex(
                    f"count={count}",
                    [(probe.COMMAND_DEVICE_WRITE_RANDOM, subcommand, data)],
                )

            return {
                "word_device": template,
                "value": value,
                "value_source": "preapproved",
                **self._search_boundary(item_id, fn, cap),
            }

        if item_type in (
            "boundary_random_write_word_weighted",
            "boundary_random_write_word_weighted_ext",
        ):
            ext = item_type.endswith("_ext")
            template = params["dword_device"]
            cap = int(params.get("cap", RANDOM_FIELD_CAP))
            value = self._dword_value(params)
            self._record_pretransmission_value(
                item_id=item_id,
                item_type=item_type,
                device=template,
                value=value,
                value_source="preapproved",
            )
            gen = probe.generated_devices if ext else probe.generated_plain_devices
            payload_fn = (
                probe.random_write_words_ext_payload
                if ext
                else probe.random_write_words_payload
            )
            subcommand = sub["ext_word" if ext else "word"]

            def fn(count: int) -> list[dict[str, Any]]:
                data = payload_fn(
                    p, [], gen(template, count), word_value=0, dword_value=value
                )
                return ex(
                    f"dword_count={count}",
                    [(probe.COMMAND_DEVICE_WRITE_RANDOM, subcommand, data)],
                )

            return {
                "dword_device": template,
                "value": value,
                "value_source": "preapproved",
                **self._search_boundary(item_id, fn, cap),
            }

        if item_type in ("boundary_random_write_bit", "boundary_random_write_bit_ext"):
            ext = item_type.endswith("_ext")
            template = params["device"]
            cap = int(params.get("cap", RANDOM_FIELD_CAP))
            gen = probe.generated_devices if ext else probe.generated_plain_devices
            payload_fn = (
                probe.random_write_bits_ext_payload
                if ext
                else probe.random_write_bits_payload
            )
            subcommand = sub["ext_bit" if ext else "bit"]
            cleanup_attempts: list[dict[str, Any]] = []

            def fn(count: int) -> list[dict[str, Any]]:
                devices = gen(template, count)
                target = {
                    "kind": "random_ext" if ext else "random",
                    "device": template,
                    "count": count,
                }
                self._register_bit_cleanup_target(target)
                try:
                    rows = self._exchange(
                        item_id,
                        f"count={count}",
                        [
                            (
                                probe.COMMAND_DEVICE_WRITE_RANDOM,
                                subcommand,
                                payload_fn(p, devices, True),
                            )
                        ],
                        max_retries=0,
                    )
                except KeyboardInterrupt as exc:
                    self._pending_interrupt = (
                        getattr(self, "_pending_interrupt", None) or exc
                    )
                    rows = [
                        {
                            "error": type(exc).__name__,
                            "detail": str(exc) or "probe interrupted",
                            "retry": 0,
                        }
                    ]
                responses = self._response_rows(rows)
                if responses and responses[0]["end_code"] != "0000":
                    self._discard_bit_cleanup_target(target)
                    cleanup_attempts.append(self._cleanup_not_required(target))
                else:
                    cleanup_attempts.append(
                        self._cleanup_bit_target(
                            item_id, target, label=f"count={count}"
                        )
                    )
                return rows

            outcome = {"device": template, **self._search_boundary(item_id, fn, cap)}
            outcome["reset_required"] = any(
                row["reset_required"] for row in cleanup_attempts
            )
            outcome["reset_attempted"] = all(
                not row["reset_required"] or row["reset_attempted"]
                for row in cleanup_attempts
            )
            outcome["reset_verified"] = bool(cleanup_attempts) and all(
                row["reset_verified"] for row in cleanup_attempts
            )
            outcome["reset_attempts"] = cleanup_attempts
            if not outcome["reset_verified"]:
                outcome["reset_failure"] = (
                    "one or more boundary random bit ranges lack proven OFF state"
                )
            return outcome

        if item_type in ("boundary_monitor_register", "boundary_monitor_register_ext"):
            ext = item_type.endswith("_ext")
            template = params["word_device"]
            cap = int(params.get("cap", RANDOM_FIELD_CAP))
            gen = probe.generated_devices if ext else probe.generated_plain_devices
            payload_fn = (
                probe.random_read_ext_payload if ext else probe.random_read_payload
            )
            subcommand = sub["ext_word" if ext else "word"]

            def fn(count: int) -> list[dict[str, Any]]:
                data = payload_fn(p, gen(template, count), [])
                return ex(
                    f"count={count}",
                    [(probe.COMMAND_DEVICE_ENTRY_MONITOR, subcommand, data)],
                )

            return {"word_device": template, **self._search_boundary(item_id, fn, cap)}

        if item_type == "monitor_execute":
            template = params["word_device"]
            data = probe.random_read_payload(
                p, probe.generated_plain_devices(template, 1), []
            )
            rows = ex(
                "register+execute",
                [
                    (probe.COMMAND_DEVICE_ENTRY_MONITOR, sub["word"], data),
                    (probe.COMMAND_DEVICE_EXECUTE_MONITOR, sub["word"], b""),
                ],
            )
            return {
                "word_device": template,
                "end_codes": [r["end_code"] for r in self._response_rows(rows)],
            }

        if item_type == "block_read":
            data = probe.block_access_payload(
                p,
                word_device=params.get("word_device"),
                word_points=int(params.get("word_points", 0)),
                bit_device=params.get("bit_device"),
                bit_points=int(params.get("bit_points", 0)),
            )
            rows = ex(
                "block-read", [(probe.COMMAND_DEVICE_READ_BLOCK, sub["word"], data)]
            )
            return {"end_code": self._end_code(rows)}

        if item_type == "block_write":
            word_points = int(params.get("word_points", 0))
            bit_points = int(params.get("bit_points", 0))
            value = self._word_value(params) if params.get("word_device") else None
            if value is not None:
                self._record_pretransmission_value(
                    item_id=item_id,
                    item_type=item_type,
                    device=params["word_device"],
                    value=value,
                    value_source="preapproved",
                )
            word_data = (
                probe.pack_words([value] * word_points) if value is not None else b""
            )
            bit_data = (
                probe.pack_words([0xFFFF] * bit_points)
                if params.get("bit_device")
                else b""
            )
            data = probe.block_access_payload(
                p,
                word_device=params.get("word_device"),
                word_points=word_points,
                bit_device=params.get("bit_device"),
                bit_points=bit_points,
                word_data=word_data,
                bit_data=bit_data,
            )
            target = None
            if params.get("bit_device"):
                target = {
                    "kind": "block",
                    "device": params["bit_device"],
                    "count": bit_points,
                }
                self._register_bit_cleanup_target(target)
            try:
                rows = self._exchange(
                    item_id,
                    "block-write",
                    [(probe.COMMAND_DEVICE_WRITE_BLOCK, sub["word"], data)],
                    max_retries=0,
                )
            except KeyboardInterrupt as exc:
                self._pending_interrupt = (
                    getattr(self, "_pending_interrupt", None) or exc
                )
                rows = [
                    {
                        "error": type(exc).__name__,
                        "detail": str(exc) or "probe interrupted",
                        "retry": 0,
                    }
                ]
            outcome: dict[str, Any] = {
                "end_code": self._end_code(rows),
                "value": value,
                "value_source": "preapproved" if value is not None else None,
            }
            if target is not None:
                responses = self._response_rows(rows)
                if responses and responses[0]["end_code"] != "0000":
                    self._discard_bit_cleanup_target(target)
                    cleanup = self._cleanup_not_required(target)
                else:
                    cleanup = self._cleanup_bit_target(
                        item_id, target, label="block-write"
                    )
                outcome.update(
                    {key: value for key, value in cleanup.items() if key != "target"}
                )
                outcome["reset_target"] = cleanup["target"]
            return outcome

        if item_type == "ext_read_routes":
            routes: dict[str, str] = params["routes"]
            outcome: dict[str, str | None] = {}
            for route_key, device in routes.items():
                family = route_family(device)
                bit = family in {"X", "Y", "B", "SB", "M", "L", "F", "V", "S", "SM"}
                data = probe.extended_device_payload(p, device, 1)
                rows = ex(
                    f"route {route_key} ({device})",
                    [
                        (
                            probe.COMMAND_DEVICE_READ,
                            sub["ext_bit" if bit else "ext_word"],
                            data,
                        )
                    ],
                )
                outcome[route_key] = self._end_code(rows)
            return {"routes": outcome}

        if item_type == "family_reachability":
            overrides: dict[str, str] = params.get("overrides", {})
            outcome = {}
            for family, spec in self.manifest["required_families"].items():
                device = overrides.get(family, spec["device"])
                access = spec["access"]
                if access == "dword_random":
                    data = probe.random_read_payload(p, [], [device])
                    rows = ex(
                        f"family {family} ({device})",
                        [(probe.COMMAND_DEVICE_READ_RANDOM, sub["word"], data)],
                    )
                elif access == "word4":  # intended long route: one 4-word unit
                    data = probe.device_payload(p, device, 4)
                    rows = ex(
                        f"family {family} ({device} x4)",
                        [(probe.COMMAND_DEVICE_READ, sub["word"], data)],
                    )
                else:
                    data = probe.device_payload(p, device, 1)
                    rows = ex(
                        f"family {family} ({device})",
                        [
                            (
                                probe.COMMAND_DEVICE_READ,
                                sub["bit" if access == "bit" else "word"],
                                data,
                            )
                        ],
                    )
                entry: dict[str, Any] = {
                    "device": device,
                    "access": access,
                    "end_code": self._end_code(rows),
                }
                if spec.get("raw"):
                    entry["raw_device_code_probe"] = (
                        True  # library never sends this code; record only
                    )
                if spec.get("note"):
                    entry["note"] = spec["note"]
                outcome[family] = entry
            return {"families": outcome}

        raise PlanError(f"unknown item type: {item_type}")

    # ---------------- orchestration ----------------

    @staticmethod
    def _outcome_failed(outcome: dict[str, Any], *, item_id: str | None = None) -> bool:
        """True when an item has an unmeasured hole (an all-retries-failed request)."""
        if outcome.get("status") == "error":
            return True
        if (
            outcome.get("reset_required", True)
            and "reset_attempted" in outcome
            and (
                not outcome["reset_attempted"]
                or not outcome.get("reset_verified", False)
            )
        ):
            return True
        if outcome.get("status") in ("limit", "fail"):
            return False
        if "end_code" in outcome and outcome["end_code"] is None:
            return True
        if "end_codes" in outcome and not outcome["end_codes"]:
            return True
        if "readback_verified" in outcome and not outcome["readback_verified"]:
            return True
        if "primary_verified" in outcome and not outcome["primary_verified"]:
            if not (
                item_id == "write_policy_s"
                and not outcome.get("on_write_accepted", False)
            ):
                return True
        if "routes" in outcome and any(
            code is None for code in outcome["routes"].values()
        ):
            return True
        if "families" in outcome and any(
            entry.get("end_code") is None for entry in outcome["families"].values()
        ):
            return True
        return False

    def run(self) -> int:
        run_started_utc = datetime.now(timezone.utc).isoformat()
        self.results_path.parent.mkdir(parents=True, exist_ok=True)
        checkpoint_path = getattr(self, "checkpoint_path", None)
        checkpoint_preexisted = bool(
            checkpoint_path is not None and checkpoint_path.is_file()
        )
        errors = 0
        interrupted = False
        batch_abort: dict[str, Any] | None = None
        total = len(self.items)
        for index, item in enumerate(self.items, start=1):
            item_id = item["id"]
            self._item_response_associations = []
            self._pending_interrupt = None
            if "waiver" in item:
                print(
                    f"[{index}/{total}] {item_id}: WAIVED ({item['waiver']})",
                    flush=True,
                )
                self.results.append(
                    {"id": item_id, "status": "waived", "waiver": item["waiver"]}
                )
                continue
            print(f"[{index}/{total}] {item_id} ({item['type']})", flush=True)
            try:
                outcome = self.run_item(item)
            except KeyboardInterrupt as exc:
                self._pending_interrupt = exc
                outcome = {
                    "status": "error",
                    "primary_cancelled": True,
                    "error": type(exc).__name__,
                    "detail": str(exc) or "probe interrupted",
                }
            except Exception as exc:  # noqa: BLE001 -- an item failure must become a row, not an abort
                outcome = {
                    "status": "error",
                    "error": type(exc).__name__,
                    "detail": str(exc),
                }
            if self._outcome_failed(outcome, item_id=item_id):
                outcome["status"] = "error"
                errors += 1
            if self._item_response_associations:
                outcome["response_associations"] = list(
                    self._item_response_associations
                )
            result = {"id": item_id, "type": item["type"], **outcome}
            self.results.append(result)
            self._finalize_checkpoint(item_id, result)
            is_initial_d0_probe = (
                index == 1
                and item_id == "direct_read_word"
                and item.get("type") == "read_word"
                and item.get("params") == {"device": "D0", "points": 1}
            )
            if is_initial_d0_probe and not any(
                row.get("plc_evidence") is True
                for row in self._item_response_associations
            ):
                result["batch_abort_trigger"] = True
                batch_abort = {
                    "reason": "first item produced no validated PLC response",
                    "trigger_item": item_id,
                    "attempted_item_count": len(self.results),
                    "not_started_item_ids": [
                        remaining["id"] for remaining in self.items[index:]
                    ],
                }
                break
            if self._pending_interrupt is not None:
                interrupted = True
                break
        self._pending_interrupt = None
        bit_cleanup_sweep = self._run_independent_bit_cleanup_sweep()
        bit_cleanup_verified = all(
            row.get("reset_verified", False) for row in bit_cleanup_sweep
        )
        if bit_cleanup_sweep and not bit_cleanup_verified:
            errors += 1
        error_items = [r["id"] for r in self.results if r.get("status") == "error"]
        if bit_cleanup_sweep and not bit_cleanup_verified:
            error_items.append("__bit_cleanup_sweep__")
        reset_results = [
            {
                "item_id": row["id"],
                **{
                    key: value for key, value in row.items() if key.startswith("reset_")
                },
            }
            for row in self.results
            if any(key.startswith("reset_") for key in row)
        ]
        reset_results.extend(
            {"item_id": "__bit_cleanup_sweep__", **row} for row in bit_cleanup_sweep
        )
        run_finished_utc = datetime.now(timezone.utc).isoformat()
        summary = {
            "plan": str(self.plan_path),
            "plan_sha256": self.plan_sha256,
            "physical_target": self.plan["physical_target"],
            "endpoint": {"host": self.conn.host, "port": self.conn.port},
            "request_route": {
                key: self.frame_opts[key]
                for key in ("network", "station", "module_io", "multidrop")
            },
            "run_started_utc": run_started_utc,
            "run_finished_utc": run_finished_utc,
            "profile_id": self.profile_id,
            "profile": probe.profile_context(self.profile),
            "source_digests": self.source_digests,
            "numeric_write_values": self.numeric_write_values,
            "numeric_write_values_sha256": self.numeric_write_values_sha256,
            "preapproved_values": self.preapproved_values,
            "preapproved_values_sha256": self.preapproved_values_sha256,
            "target": f"{self.conn.host}:{self.conn.port}",
            "started_items": len(self.items),
            "recorded_items": len(self.results),
            "expected_item_count": len(self.items),
            "recorded_item_count": len(self.results),
            "attempted_item_count": len(self.results),
            "batch_abort": batch_abort,
            "preexisting_checkpoint_preserved": bool(
                batch_abort and checkpoint_preexisted
            ),
            "waived": [r["id"] for r in self.results if r.get("status") == "waived"],
            "errors": error_items,
            "response_associations": self.response_associations,
            "ng_classifications": [
                {
                    "request_sequence": row.get("request_sequence"),
                    "item": row.get("item"),
                    "label": row.get("label"),
                    "end_code": row.get("end_code"),
                    "classification": row.get("ng_classification"),
                    "plc_evidence": row.get("plc_evidence"),
                }
                for row in self.response_associations
            ],
            "reset_results": reset_results,
            "bit_cleanup_sweep": bit_cleanup_sweep,
            "bit_cleanup_verified": bit_cleanup_verified,
            "results": self.results,
        }
        provenance_problems = validate_result_provenance(summary, self.source_digests)
        if provenance_problems:
            summary["provenance_validation_errors"] = provenance_problems
            summary["errors"].append("__result_provenance__")
            errors += 1
        self.results_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=False),
            encoding="utf-8",
        )
        self.summary_path.write_text(
            render_summary_markdown(summary, self.results_path),
            encoding="utf-8",
            newline="\n",
        )
        if not (batch_abort and checkpoint_preexisted):
            self._clear_checkpoint()
        print(f"\nresults: {self.results_path}")
        print(f"summary: {self.summary_path}")
        print(
            f"items recorded: {len(self.results)}/{len(self.items)}  waived: {len(summary['waived'])}  errors: {len(summary['errors'])}"
        )
        if interrupted:
            return 130
        if len(self.results) != len(self.items):
            return 3
        return 3 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Plan-driven unit probe sweep (no operator discretion)."
    )
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the plan and list items; no communication.",
    )
    args = parser.parse_args()

    runner = Runner(args.plan, args.out_dir)
    problems = runner.validate()
    if problems:
        print(
            "PLAN VALIDATION FAILED — fix the plan; skipping items at runtime is not possible:",
            file=sys.stderr,
        )
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 2
    if args.dry_run:
        runner.describe()
        print("dry-run OK: plan is complete and executable")
        return 0
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
