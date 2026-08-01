from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tools"))

import audit_unit_profile_rollout as rollout  # noqa: E402


def script_with_default(ref: str) -> str:
    return f'''param([string]$Ref = $env:SLMP_PROFILES_REF)
if ([string]::IsNullOrWhiteSpace($Ref)) {{
    $Ref = "{ref}"
}}
'''


class RolloutRefExtractorTests(unittest.TestCase):
    def test_extracts_only_the_literal_fallback(self) -> None:
        text = '''
$Ref = "unrelated"
# if ([string]::IsNullOrWhiteSpace($Ref)) { $Ref = "commented" }
<# if ([string]::IsNullOrWhiteSpace($Ref)) { $Ref = "block-commented" } #>
if ([string]::IsNullOrWhiteSpace($Ref)) {
    # $Ref = "also-commented"
    $Ref = 'release-fixture-a'
}
'''
        self.assertEqual(
            rollout.extract_effective_default_ref(text, "repo-a"),
            "release-fixture-a",
        )

    def test_rejects_missing_duplicate_nonliteral_and_malformed_fallbacks(self) -> None:
        invalid = {
            "missing": '$Ref = "release-fixture-a"',
            "commented-only": (
                '# if ([string]::IsNullOrWhiteSpace($Ref)) '
                '{ $Ref = "release-fixture-a" }'
            ),
            "duplicate": script_with_default("release-fixture-a")
            + script_with_default("release-fixture-a"),
            "nonliteral": 'if ([string]::IsNullOrWhiteSpace($Ref)) { $Ref = $Other }',
            "extra-statement": (
                'if ([string]::IsNullOrWhiteSpace($Ref)) '
                '{ $x = 1; $Ref = "release-fixture-a" }'
            ),
            "missing-brace": 'if ([string]::IsNullOrWhiteSpace($Ref)) $Ref = "release-fixture-a"',
            "empty": 'if ([string]::IsNullOrWhiteSpace($Ref)) { $Ref = "" }',
            "invalid-tag": 'if ([string]::IsNullOrWhiteSpace($Ref)) { $Ref = "bad..tag" }',
            "revision-expression": (
                'if ([string]::IsNullOrWhiteSpace($Ref)) '
                '{ $Ref = "release-fixture-a^{}" }'
            ),
        }
        for name, text in invalid.items():
            with self.subTest(name=name):
                with self.assertRaises(rollout.RolloutRefError) as raised:
                    rollout.extract_effective_default_ref(text, "repo-a")
                self.assertIn("repo-a", str(raised.exception))


class RolloutTextComparisonTests(unittest.TestCase):
    def test_normalizes_only_crlf(self) -> None:
        self.assertEqual(
            rollout.normalize_distribution_text("a\r\nb\n"),
            "a\nb\n",
        )
        self.assertEqual(
            rollout.normalize_distribution_text("a\rb\n"),
            "a\rb\n",
        )

    def test_detects_every_non_crlf_difference_and_aggregates_paths(self) -> None:
        with tempfile.TemporaryDirectory(dir=REPO_ROOT) as temporary:
            root = Path(temporary)
            reference = '{\n  "a": 1,\n  "b": 2\n}\n'
            paths = [root / f"copy-{index}.json" for index in range(7)]
            for path in paths:
                path.write_bytes(reference.replace("\n", "\r\n").encode("utf-8"))
            self.assertEqual(rollout.compare_rollout_texts(reference, paths), [])

            variants = [
                reference.replace("\n", "\r", 1),
                reference.removesuffix("\n"),
                reference.replace('"a": 1', '"a":  1'),
                '{\n  "b": 2,\n  "a": 1\n}\n',
                reference.replace('"a": 1', '"a": 9'),
            ]
            for index, variant in enumerate(variants):
                paths[index].write_bytes(variant.encode("utf-8"))
            paths[5].unlink()
            paths[6].write_bytes(b"\xff")

            failures = rollout.compare_rollout_texts(reference, paths)
            self.assertEqual(len(failures), len(paths))
            for path in paths:
                self.assertTrue(any(str(path) in failure for failure in failures))


class RolloutAuditIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=REPO_ROOT)
        self.root = Path(self.temporary.name)
        self.source_root = self.root / "source"
        self.profiles_repo = self.source_root / "plc-comm-slmp-profiles"
        self.profiles_repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=self.profiles_repo, check=True)
        subprocess.run(
            ["git", "config", "user.email", "rollout-test@example.invalid"],
            cwd=self.profiles_repo,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Rollout Test"],
            cwd=self.profiles_repo,
            check=True,
        )
        capability = self.profiles_repo / rollout.TAGGED_CAPABILITY_PATH
        capability.parent.mkdir(parents=True)
        self.canonical_text = '{\n  "profiles": {}\n}\n'
        capability.write_text(self.canonical_text, encoding="utf-8", newline="")
        subprocess.run(["git", "add", "."], cwd=self.profiles_repo, check=True)
        subprocess.run(["git", "commit", "-qm", "fixture"], cwd=self.profiles_repo, check=True)
        self.tag = "release-fixture-a"
        subprocess.run(["git", "tag", self.tag], cwd=self.profiles_repo, check=True)

        for repo, script in rollout.UPDATE_SCRIPTS.items():
            path = self.source_root / repo / script
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(script_with_default(self.tag), encoding="utf-8", newline="")
        comparison_paths = [
            *(self.source_root / repo / path for repo, path in rollout.RUNTIME_TARGETS.items()),
            *(self.source_root / repo / path for repo, path in rollout.FIXTURES.items()),
        ]
        for path in comparison_paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.canonical_text, encoding="utf-8", newline="")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_identical_script_refs_local_tag_and_all_copies_pass(self) -> None:
        audit = rollout.Audit()
        rollout.audit_rollout_ref_and_copies(audit, self.source_root, self.profiles_repo)
        self.assertEqual(audit.failures, [])

    def test_one_different_script_lists_every_repo_ref(self) -> None:
        changed_repo = next(iter(rollout.UPDATE_SCRIPTS))
        script = self.source_root / changed_repo / rollout.UPDATE_SCRIPTS[changed_repo]
        script.write_text(script_with_default("release-fixture-b"), encoding="utf-8")
        audit = rollout.Audit()
        rollout.audit_rollout_ref_and_copies(audit, self.source_root, self.profiles_repo)
        message = "\n".join(audit.failures or [])
        self.assertIn("downstream rollout refs differ", message)
        for repo in rollout.UPDATE_SCRIPTS:
            self.assertIn(f"{repo}=", message)

    def test_branch_commit_revision_and_missing_tag_do_not_resolve(self) -> None:
        subprocess.run(
            ["git", "branch", "branch-only"], cwd=self.profiles_repo, check=True
        )
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/remote-only", "HEAD"],
            cwd=self.profiles_repo,
            check=True,
        )
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.profiles_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        for ref in ["branch-only", "remote-only", commit, "missing-tag"]:
            with self.subTest(ref=ref):
                with self.assertRaises(rollout.RolloutRefError):
                    rollout.read_tagged_capability(self.profiles_repo, ref)

    def test_tagged_content_must_exist_be_strict_utf8_and_valid_json(self) -> None:
        capability = self.profiles_repo / rollout.TAGGED_CAPABILITY_PATH
        cases = [
            ("missing-content", None, "missing tagged"),
            ("invalid-json", b"not-json\n", "not valid JSON"),
            ("invalid-utf8", b"\xff", "not strict UTF-8"),
        ]
        for tag, content, expected in cases:
            if content is None:
                capability.unlink(missing_ok=True)
            else:
                capability.parent.mkdir(parents=True, exist_ok=True)
                capability.write_bytes(content)
            subprocess.run(["git", "add", "-A"], cwd=self.profiles_repo, check=True)
            subprocess.run(
                ["git", "commit", "-qm", tag], cwd=self.profiles_repo, check=True
            )
            subprocess.run(["git", "tag", tag], cwd=self.profiles_repo, check=True)
            with self.subTest(tag=tag):
                with self.assertRaises(rollout.RolloutRefError) as raised:
                    rollout.read_tagged_capability(self.profiles_repo, tag)
                diagnostic = str(raised.exception)
                self.assertIn(tag, diagnostic)
                self.assertIn(rollout.TAGGED_CAPABILITY_PATH, diagnostic)
                self.assertIn(expected, diagnostic)

    def test_missing_update_script_is_a_repository_specific_failure(self) -> None:
        repo = next(iter(rollout.UPDATE_SCRIPTS))
        (self.source_root / repo / rollout.UPDATE_SCRIPTS[repo]).unlink()
        audit = rollout.Audit()
        rollout.audit_rollout_ref_and_copies(audit, self.source_root, self.profiles_repo)
        self.assertEqual(len(audit.failures or []), 1)
        self.assertIn(repo, (audit.failures or [""])[0])
        self.assertIn("missing update script", (audit.failures or [""])[0])

    def test_each_distribution_copy_drift_is_reported_independently(self) -> None:
        comparison_paths = [
            self.profiles_repo / rollout.TAGGED_CAPABILITY_PATH,
            *(self.source_root / repo / path for repo, path in rollout.RUNTIME_TARGETS.items()),
            *(self.source_root / repo / path for repo, path in rollout.FIXTURES.items()),
        ]
        for path in comparison_paths:
            with self.subTest(path=path):
                path.write_text(
                    self.canonical_text.removesuffix("\n"),
                    encoding="utf-8",
                    newline="",
                )
                audit = rollout.Audit()
                rollout.audit_rollout_ref_and_copies(
                    audit, self.source_root, self.profiles_repo
                )
                matching_failures = [
                    failure
                    for failure in audit.failures or []
                    if str(path) in failure
                ]
                self.assertEqual(len(matching_failures), 1)
                self.assertIn("rollout content mismatch", matching_failures[0])
                path.write_text(
                    self.canonical_text, encoding="utf-8", newline=""
                )

    def test_reports_each_copy_drift_and_missing_file_in_one_run(self) -> None:
        comparison_paths = [
            self.profiles_repo / rollout.TAGGED_CAPABILITY_PATH,
            *(self.source_root / repo / path for repo, path in rollout.RUNTIME_TARGETS.items()),
            *(self.source_root / repo / path for repo, path in rollout.FIXTURES.items()),
        ]
        comparison_paths[0].write_text('{"profiles": {}}\n', encoding="utf-8")
        comparison_paths[1].write_text('{"runtime": true}\n', encoding="utf-8")
        comparison_paths[2].unlink()
        audit = rollout.Audit()
        rollout.audit_rollout_ref_and_copies(audit, self.source_root, self.profiles_repo)
        message = "\n".join(audit.failures or [])
        for path in comparison_paths[:3]:
            self.assertIn(str(path), message)

    def test_main_returns_nonzero_and_aggregates_rollout_failures(self) -> None:
        comparison_paths = [
            self.profiles_repo / rollout.TAGGED_CAPABILITY_PATH,
            *(self.source_root / repo / path for repo, path in rollout.RUNTIME_TARGETS.items()),
            *(self.source_root / repo / path for repo, path in rollout.FIXTURES.items()),
        ]
        comparison_paths[0].write_text('{"profiles": {}}\n', encoding="utf-8")
        comparison_paths[1].unlink()
        unrelated_checks = [
            "audit_profile_json",
            "audit_profile_definition_files",
            "audit_downstream_tools",
            "audit_downstream_fixture",
            "audit_profile_doc",
            "audit_node_red_options",
            "audit_docs_site",
        ]
        patches = [mock.patch.object(rollout, name) for name in unrelated_checks]
        with mock.patch.object(
            rollout,
            "parse_args",
            return_value=SimpleNamespace(
                source_root=self.source_root,
                profiles_repo=self.profiles_repo,
            ),
        ), mock.patch("sys.stderr", new_callable=StringIO) as stderr:
            entered = [patcher.start() for patcher in patches]
            try:
                self.assertEqual(rollout.main(), 1)
            finally:
                for patcher in reversed(patches):
                    patcher.stop()
                del entered
        diagnostic = stderr.getvalue()
        self.assertIn(str(comparison_paths[0]), diagnostic)
        self.assertIn(str(comparison_paths[1]), diagnostic)
        self.assertIn("failures=2", diagnostic)

    def test_tool_source_has_no_pinned_or_version_literal(self) -> None:
        source = (REPO_ROOT / "tools/audit_unit_profile_rollout.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("PINNED_PROFILES_REF", source)
        self.assertNotRegex(source, r"[\"']v\d+\.\d+\.\d+[\"']")


if __name__ == "__main__":
    unittest.main()
