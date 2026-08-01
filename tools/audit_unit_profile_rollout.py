#!/usr/bin/env python3
"""Audit the local Ethernet-unit profile rollout without live PLC access."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


TOOLS_DIR = Path(__file__).resolve().parent
PROFILES_REPO = TOOLS_DIR.parent
DEFAULT_SOURCE_ROOT = PROFILES_REPO.parent

UNIT_PROFILES = {
    "melsec:iq-r:rj71en71": "melsec:iq-r",
    "melsec:mx-r:rj71en71": "melsec:mx-r",
    "melsec:qcpu:qj71e71-100": "melsec:qcpu",
    "melsec:qnu:qj71e71-100": "melsec:qnu",
    "melsec:qnudv:qj71e71-100": "melsec:qnudv",
    "melsec:lcpu:lj71e71-100": "melsec:lcpu",
}

PROFILE_DOCS = {
    "plc-comm-slmp-dotnet": Path("docsrc/user/PROFILES.md"),
    "plc-comm-slmp-python": Path("docsrc/user/PROFILES.md"),
    "plc-comm-slmp-rust": Path("docs/PROFILES.md"),
    "node-red-contrib-plc-comm-slmp": Path("docsrc/user/PROFILES.md"),
    "plc-comm-slmp-cpp-minimal": Path("docsrc/user/PROFILES.md"),
}

FIXTURES = {
    "plc-comm-slmp-dotnet": Path(
        "tests/PlcComm.Slmp.Tests/fixtures/slmp_ethernet_profiles.json"
    ),
    "plc-comm-slmp-python": Path("tests/fixtures/slmp_ethernet_profiles.json"),
    "plc-comm-slmp-rust": Path("tests/fixtures/slmp_ethernet_profiles.json"),
    "node-red-contrib-plc-comm-slmp": Path("test/fixtures/slmp_ethernet_profiles.json"),
    "plc-comm-slmp-cpp-minimal": Path("tests/fixtures/slmp_ethernet_profiles.json"),
}

UPDATE_SCRIPTS = {
    "plc-comm-slmp-dotnet": Path("scripts/update_slmp_profile_jsons.ps1"),
    "plc-comm-slmp-python": Path("scripts/update_slmp_profile_jsons.ps1"),
    "plc-comm-slmp-rust": Path("scripts/update_slmp_profile_jsons.ps1"),
    "node-red-contrib-plc-comm-slmp": Path("scripts/update_slmp_profile_jsons.ps1"),
    "plc-comm-slmp-cpp-minimal": Path("scripts/update_slmp_profile_jsons.ps1"),
}

RUNTIME_TARGETS = {
    "node-red-contrib-plc-comm-slmp": Path(
        "lib/slmp/capability/slmp_ethernet_profiles.json"
    ),
}

TAGGED_CAPABILITY_PATH = "capability/slmp_ethernet_profiles.json"


@dataclass
class Audit:
    checks: int = 0
    failures: list[str] | None = None

    def __post_init__(self) -> None:
        if self.failures is None:
            self.failures = []

    def check(self, condition: bool, message: str) -> None:
        self.checks += 1
        if not condition:
            self.failures.append(message)


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def read_json(path: Path) -> dict:
    return json.loads(read_text(path))


class RolloutRefError(ValueError):
    """Raised when a downstream script has no unique literal rollout default."""


def normalize_distribution_text(text: str) -> str:
    """Apply exactly the newline normalization used by downstream update scripts."""

    return text.replace("\r\n", "\n")


def _strip_powershell_comments(text: str) -> str:
    """Remove PowerShell comments while preserving quoted text and line structure."""

    output: list[str] = []
    index = 0
    quote: str | None = None
    line_comment = False
    block_comment = False
    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""
        if line_comment:
            if char in "\r\n":
                line_comment = False
                output.append(char)
            else:
                output.append(" ")
            index += 1
            continue
        if block_comment:
            if char == "#" and next_char == ">":
                output.extend("  ")
                block_comment = False
                index += 2
            else:
                output.append(char if char in "\r\n" else " ")
                index += 1
            continue
        if quote is not None:
            output.append(char)
            if quote == '"' and char == "`" and next_char:
                output.append(next_char)
                index += 2
                continue
            if char == quote:
                if quote == "'" and next_char == "'":
                    output.append(next_char)
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char == "<" and next_char == "#":
            output.extend("  ")
            block_comment = True
            index += 2
            continue
        if char == "#":
            output.append(" ")
            line_comment = True
            index += 1
            continue
        if char in {'"', "'"}:
            quote = char
        output.append(char)
        index += 1
    return "".join(output)


def _extract_braced_block(text: str, opening_brace: int) -> tuple[str, int]:
    depth = 0
    quote: str | None = None
    index = opening_brace
    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""
        if quote is not None:
            if quote == '"' and char == "`" and next_char:
                index += 2
                continue
            if char == quote:
                if quote == "'" and next_char == "'":
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if char in {'"', "'"}:
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[opening_brace + 1 : index], index + 1
        index += 1
    raise RolloutRefError("malformed $Ref fallback: missing closing brace")


def validate_tag_syntax(tag: str) -> None:
    if not tag or tag.strip() != tag:
        raise RolloutRefError("rollout ref must be a non-empty tag literal")
    completed = subprocess.run(
        ["git", "check-ref-format", f"refs/tags/{tag}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise RolloutRefError(f"invalid Git tag syntax: {tag!r}")


def extract_effective_default_ref(script_text: str, repo: str) -> str:
    """Extract the one literal fallback used after param/environment resolution."""

    cleaned = _strip_powershell_comments(script_text)
    fallback_pattern = re.compile(
        r"\bif\s*\(\s*\[string\]\s*::\s*IsNullOrWhiteSpace\s*\(\s*\$Ref\s*\)\s*\)",
        flags=re.IGNORECASE,
    )
    candidates: list[str] = []
    malformed: list[str] = []
    for match in fallback_pattern.finditer(cleaned):
        cursor = match.end()
        while cursor < len(cleaned) and cleaned[cursor].isspace():
            cursor += 1
        if cursor >= len(cleaned) or cleaned[cursor] != "{":
            malformed.append("missing opening brace")
            continue
        try:
            body, _ = _extract_braced_block(cleaned, cursor)
        except RolloutRefError as exc:
            malformed.append(str(exc))
            continue
        assignment = re.fullmatch(
            r"\s*\$Ref\s*=\s*(?:\"([^\"\r\n]*)\"|'([^'\r\n]*)')\s*;?\s*",
            body,
            flags=re.IGNORECASE,
        )
        if assignment is None:
            malformed.append("fallback must contain exactly one literal $Ref assignment")
            continue
        candidates.append(
            assignment.group(1)
            if assignment.group(1) is not None
            else assignment.group(2)
        )

    if malformed:
        raise RolloutRefError(f"{repo}: malformed $Ref fallback: {'; '.join(malformed)}")
    if not candidates:
        raise RolloutRefError(f"{repo}: no literal effective default $Ref fallback found")
    if len(candidates) != 1:
        raise RolloutRefError(f"{repo}: multiple effective default $Ref fallbacks found")
    try:
        validate_tag_syntax(candidates[0])
    except RolloutRefError as exc:
        raise RolloutRefError(f"{repo}: {exc}") from exc
    return candidates[0]


def read_tagged_capability(profiles_repo: Path, tag: str) -> str:
    ref = f"refs/tags/{tag}"
    verified = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", ref],
        cwd=profiles_repo,
        check=False,
    )
    if verified.returncode != 0:
        raise RolloutRefError(f"local tag does not exist: {ref}")
    completed = subprocess.run(
        ["git", "show", f"{ref}:{TAGGED_CAPABILITY_PATH}"],
        cwd=profiles_repo,
        check=False,
        capture_output=True,
    )
    if completed.returncode != 0:
        diagnostic = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RolloutRefError(
            f"{tag}: missing tagged {TAGGED_CAPABILITY_PATH}: {diagnostic}"
        )
    try:
        text = completed.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RolloutRefError(
            f"{tag}:{TAGGED_CAPABILITY_PATH} is not strict UTF-8: {exc}"
        ) from exc
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        raise RolloutRefError(
            f"{tag}:{TAGGED_CAPABILITY_PATH} is not valid JSON: {exc}"
        ) from exc
    return text


def compare_rollout_texts(reference_text: str, paths: list[Path]) -> list[str]:
    expected = normalize_distribution_text(reference_text)
    failures: list[str] = []
    for path in paths:
        if not path.is_file():
            failures.append(f"missing rollout comparison file: {path}")
            continue
        try:
            actual = normalize_distribution_text(read_text(path))
        except UnicodeDecodeError as exc:
            failures.append(f"rollout comparison file is not strict UTF-8: {path}: {exc}")
            continue
        if actual != expected:
            failures.append(f"rollout content mismatch: {path}")
    return failures


def audit_rollout_ref_and_copies(
    audit: Audit, source_root: Path, profiles_repo: Path
) -> None:
    extracted: dict[str, str] = {}
    for repo, script in UPDATE_SCRIPTS.items():
        path = source_root / repo / script
        if not path.is_file():
            audit.check(False, f"{repo}: missing update script {script}")
            continue
        try:
            extracted[repo] = extract_effective_default_ref(read_text(path), repo)
            audit.check(True, f"{repo}: rollout ref extracted")
        except (UnicodeDecodeError, RolloutRefError) as exc:
            audit.check(False, str(exc))

    if len(extracted) != len(UPDATE_SCRIPTS):
        return
    unique_refs = set(extracted.values())
    ref_listing = ", ".join(f"{repo}={ref}" for repo, ref in extracted.items())
    if len(unique_refs) != 1:
        audit.check(False, f"downstream rollout refs differ: {ref_listing}")
        return
    audit.check(True, f"downstream rollout refs agree: {ref_listing}")
    shared_ref = next(iter(unique_refs))

    try:
        tagged_text = read_tagged_capability(profiles_repo, shared_ref)
        audit.check(True, f"rollout source is local tag refs/tags/{shared_ref}")
    except RolloutRefError as exc:
        audit.check(False, str(exc))
        return

    comparison_paths = [profiles_repo / TAGGED_CAPABILITY_PATH]
    comparison_paths.extend(source_root / repo / path for repo, path in RUNTIME_TARGETS.items())
    comparison_paths.extend(source_root / repo / path for repo, path in FIXTURES.items())
    failures = compare_rollout_texts(tagged_text, comparison_paths)
    for path in comparison_paths:
        path_text = str(path)
        path_failures = [failure for failure in failures if path_text in failure]
        audit.check(
            not path_failures,
            path_failures[0] if path_failures else f"rollout copy matches tag: {path}",
        )


def audit_profile_json(audit: Audit, profiles_repo: Path) -> None:
    data = read_json(profiles_repo / "capability/slmp_ethernet_profiles.json")
    profiles = data["profiles"]
    evidence_files = data.get("evidence_files", {})

    qcpu = profiles.get("melsec:qcpu", {})
    audit.check(qcpu.get("role") == "base", "melsec:qcpu must be role=base")
    audit.check(
        qcpu.get("scope") == "base-profile", "melsec:qcpu must be scope=base-profile"
    )

    for profile_id, base_profile in UNIT_PROFILES.items():
        profile = profiles.get(profile_id)
        audit.check(
            profile is not None, f"{profile_id} must exist in canonical profile JSON"
        )
        if profile is None:
            continue
        audit.check(
            profile.get("base_profile") == base_profile,
            f"{profile_id} must inherit from {base_profile}",
        )
        audit.check(
            profile.get("scope") == "ethernet-unit",
            f"{profile_id} must be scope=ethernet-unit",
        )
        audit.check(profile.get("frame") == "4E", f"{profile_id} must use 4E frame")
        expected_compat = "iQ-R" if profile_id in {
            "melsec:iq-r:rj71en71",
            "melsec:mx-r:rj71en71",
        } else "Q/L"
        audit.check(
            profile.get("compat") == expected_compat,
            f"{profile_id} must use {expected_compat} compatibility",
        )
        audit.check(
            profile.get("role") is None,
            f"{profile_id} must be selectable, not role=base",
        )
        audit.check(
            profile_id in evidence_files, f"evidence_files must include {profile_id}"
        )


def audit_profile_definition_files(audit: Audit, profiles_repo: Path) -> None:
    required = [
        "iq-r_rj71en71_profile_definition.md",
        "mx-r_rj71en71_profile_definition.md",
        "qcpu_qj71e71-100_profile_definition.md",
        "qnu_qj71e71-100_profile_definition.md",
        "qnudv_qj71e71-100_profile_definition.md",
        "lcpu_lj71e71-100_profile_definition.md",
    ]
    definitions = profiles_repo / "evidence/profile-definitions"
    for name in required:
        path = definitions / name
        audit.check(path.is_file(), f"missing profile evidence file: {path}")
        if path.is_file():
            text = read_text(path)
            audit.check(
                "|" in text and "Decision" in text,
                f"{name} must include a decision table",
            )


def audit_downstream_fixture(
    audit: Audit, source_root: Path, repo: str, fixture: Path
) -> None:
    path = source_root / repo / fixture
    audit.check(path.is_file(), f"{repo}: missing fixture {fixture}")
    if not path.is_file():
        return
    profiles = read_json(path)["profiles"]
    qcpu = profiles.get("melsec:qcpu", {})
    audit.check(
        qcpu.get("role") == "base", f"{repo}: fixture melsec:qcpu must be role=base"
    )
    audit.check(
        qcpu.get("scope") == "base-profile",
        f"{repo}: fixture melsec:qcpu must be base-profile",
    )
    for profile_id, base_profile in UNIT_PROFILES.items():
        profile = profiles.get(profile_id)
        audit.check(profile is not None, f"{repo}: fixture missing {profile_id}")
        if profile is None:
            continue
        audit.check(
            profile.get("base_profile") == base_profile,
            f"{repo}: {profile_id} fixture base mismatch",
        )
        audit.check(
            profile.get("frame") == "4E", f"{repo}: {profile_id} fixture frame mismatch"
        )
        expected_compat = "iQ-R" if profile_id in {
            "melsec:iq-r:rj71en71",
            "melsec:mx-r:rj71en71",
        } else "Q/L"
        audit.check(
            profile.get("compat") == expected_compat,
            f"{repo}: {profile_id} fixture compat mismatch",
        )


def audit_profile_doc(audit: Audit, source_root: Path, repo: str, doc: Path) -> None:
    path = source_root / repo / doc
    audit.check(path.is_file(), f"{repo}: missing profile doc {doc}")
    if not path.is_file():
        return
    text = read_text(path)
    for profile_id in UNIT_PROFILES:
        audit.check(profile_id in text, f"{repo}: profile doc missing {profile_id}")
    audit.check(
        re.search(r"^\| `melsec:qcpu` \|", text, flags=re.MULTILINE) is None,
        f"{repo}: user profile table must not list melsec:qcpu as selectable",
    )
    audit.check(
        "base-only" in text and "melsec:qcpu:qj71e71-100" in text,
        f"{repo}: doc must explain qcpu successor",
    )


def audit_node_red_options(audit: Audit, source_root: Path) -> None:
    repo = source_root / "node-red-contrib-plc-comm-slmp"
    for name in [
        "nodes/slmp-connection.html",
        "nodes/slmp-read.html",
        "nodes/slmp-write.html",
    ]:
        path = repo / name
        audit.check(path.is_file(), f"node-red: missing {name}")
        if not path.is_file():
            continue
        text = read_text(path)
        audit.check(
            '<option value="melsec:qcpu"' not in text,
            f"node-red: {name} must not expose melsec:qcpu as an option",
        )
    probe = r"""
const runtime = require("./lib/slmp").availablePlcProfiles();
const routes = new Map();
const RED = {
  auth: { needsPermission: () => (_request, _response, next) => next() },
  httpAdmin: { get: (path, ...handlers) => routes.set(path, handlers.at(-1)) },
  nodes: { registerType: () => undefined },
};
require("./nodes/slmp-connection")(RED);
const handler = routes.get("/plc-comm/slmp/profiles");
if (typeof handler !== "function") throw new Error("profile admin endpoint was not registered");
let responsePayload;
handler({}, { json: (payload) => { responsePayload = payload; } });
process.stdout.write(JSON.stringify({
  runtime,
  adminConnectable: responsePayload
    .filter((entry) => entry.connectable)
    .map((entry) => entry.canonicalName),
  adminBase: responsePayload
    .filter((entry) => !entry.connectable)
    .map((entry) => entry.canonicalName),
}));
"""
    try:
        completed = subprocess.run(
            ["node", "-e", probe],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        payload = json.loads(completed.stdout)
    except (
        FileNotFoundError,
        subprocess.CalledProcessError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
    ) as exc:
        audit.check(False, f"node-red: dynamic profile API probe failed: {exc}")
        return

    runtime_profiles = payload.get("runtime", [])
    admin_profiles = payload.get("adminConnectable", [])
    admin_base_profiles = payload.get("adminBase", [])
    audit.check(
        sorted(admin_profiles) == sorted(runtime_profiles),
        "node-red: admin profile endpoint and availablePlcProfiles() must expose the same selectable IDs",
    )
    audit.check(
        "melsec:qcpu" not in runtime_profiles,
        "node-red: base-only melsec:qcpu must not be selectable",
    )
    audit.check(
        "melsec:qcpu" in admin_base_profiles,
        "node-red: admin profile endpoint must describe base-only melsec:qcpu as non-connectable",
    )
    for profile_id in UNIT_PROFILES:
        audit.check(
            profile_id in runtime_profiles,
            f"node-red: runtime profile API missing {profile_id}",
        )


def audit_docs_site(audit: Audit, source_root: Path) -> None:
    docs = source_root / "plc-comm-docs-site/docs/plc-setup/slmp"
    rj = docs / "rj71en71.md"
    qj = docs / "qj71e71-100.md"
    lj = docs / "lj71e71-100.md"
    audit.check(rj.is_file(), "docs-site: missing RJ71EN71 setup page")
    audit.check(qj.is_file(), "docs-site: missing QJ71E71-100 setup page")
    audit.check(lj.is_file(), "docs-site: missing LJ71E71-100 setup page")
    if rj.is_file():
        text = read_text(rj)
        audit.check(
            "melsec:iq-r:rj71en71" in text, "docs-site RJ page missing unit profile"
        )
        audit.check(
            "4E" in text and "iQ-R" in text,
            "docs-site RJ page must mention 4E and iQ-R",
        )
    if qj.is_file():
        text = read_text(qj)
        for profile_id in [
            "melsec:qcpu:qj71e71-100",
            "melsec:qnu:qj71e71-100",
            "melsec:qnudv:qj71e71-100",
        ]:
            audit.check(profile_id in text, f"docs-site QJ page missing {profile_id}")
        audit.check(
            "4E" in text and "Q/L" in text, "docs-site QJ page must mention 4E and Q/L"
        )
    if lj.is_file():
        text = read_text(lj)
        audit.check(
            "melsec:lcpu:lj71e71-100" in text, "docs-site LJ page missing unit profile"
        )
        audit.check(
            "4E" in text and "Q/L" in text, "docs-site LJ page must mention 4E and Q/L"
        )


def audit_downstream_tools(audit: Audit, profiles_repo: Path) -> None:
    planner = profiles_repo / "tools/run_downstream_read_checks.py"
    audit.check(planner.is_file(), "missing downstream planner tool")
    if planner.is_file():
        planner_text = read_text(planner)
        for profile_id in UNIT_PROFILES:
            audit.check(
                profile_id in planner_text, f"downstream planner missing {profile_id}"
            )
        audit.check(
            "--approved-live-ok" in planner_text,
            "planner must require approved live OK flag",
        )
        audit.check(
            "dry-run only" in planner_text, "planner must default to dry-run messaging"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Audit non-live unit-profile rollout invariants."
    )
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--profiles-repo", type=Path, default=PROFILES_REPO)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source_root = args.source_root.resolve()
    profiles_repo = args.profiles_repo.resolve()
    audit = Audit()

    audit_profile_json(audit, profiles_repo)
    audit_profile_definition_files(audit, profiles_repo)
    audit_downstream_tools(audit, profiles_repo)
    audit_rollout_ref_and_copies(audit, source_root, profiles_repo)
    for repo, fixture in FIXTURES.items():
        audit_downstream_fixture(audit, source_root, repo, fixture)
    for repo, doc in PROFILE_DOCS.items():
        audit_profile_doc(audit, source_root, repo, doc)
    audit_node_red_options(audit, source_root)
    audit_docs_site(audit, source_root)

    if audit.failures:
        for failure in audit.failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        print(
            f"unit-profile-rollout-audit-failed checks={audit.checks} failures={len(audit.failures)}",
            file=sys.stderr,
        )
        return 1

    print(f"unit-profile-rollout-audit-ok checks={audit.checks}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
