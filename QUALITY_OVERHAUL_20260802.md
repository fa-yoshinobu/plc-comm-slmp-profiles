# Quality Overhaul Decisions — 2026-08-02

## SLMP-PROFILES-ROLLOUT-REF-AUDIT-001 — Derive and verify the rollout reference

Status: implemented and verified on 2026-08-02.

Implementation scope: `tools/audit_unit_profile_rollout.py`, its deterministic tests, the five
downstream `scripts/update_slmp_profile_jsons.ps1` inputs, the canonical Ethernet-profile JSON,
working distribution copies and fixtures, maintainer documentation, migration notes, and changelog.

The five downstream repositories are:

- `plc-comm-slmp-dotnet`
- `plc-comm-slmp-python`
- `plc-comm-slmp-rust`
- `node-red-contrib-plc-comm-slmp`
- `plc-comm-slmp-cpp-minimal`

### Observed problem

`audit_unit_profile_rollout.py` currently contains its own hardcoded `PINNED_PROFILES_REF`. That value
can drift from the default `$Ref` used by the downstream update scripts. The audit can then reject a
correctly synchronized rollout or validate files against a ref different from the one downstream
maintainers will actually use.

### Target contract

The rollout audit has no hardcoded current profile tag. It strictly extracts the effective default
literal `$Ref` from each of the five downstream update scripts. For the current script contract, this
is the one literal assignment inside the fallback taken when the parameter or
`SLMP_PROFILES_REF` environment value is null or whitespace. Missing scripts, no matching default,
multiple candidate defaults, non-literal defaults, malformed fallback structure, and invalid tag
syntax are audit failures; comments or unrelated `$Ref` assignments are not accepted as defaults.

All five extracted refs must be exactly equal. A mismatch fails with a diagnostic that identifies
each repository and extracted ref. The shared ref must resolve to an existing local tag in the
`plc-comm-slmp-profiles` repository. Branch names, abbreviated object IDs, remote-only refs, and
arbitrary revision expressions are not accepted in place of that tag.

The audit reads `capability/slmp_ethernet_profiles.json` from that tag and compares it with the
working canonical file, the Node.js runtime distribution target, and every downstream capability
fixture used by the five repositories. Comparison uses the same textual normalization required by
the distribution scripts: strict UTF-8 text with CRLF converted to LF and every other character
preserved. JSON-semantic equality alone is insufficient because formatting or content drift that
would make an update script report a change must remain detectable.

The working comparison set is:

- `plc-comm-slmp-profiles/capability/slmp_ethernet_profiles.json`
- `node-red-contrib-plc-comm-slmp/lib/slmp/capability/slmp_ethernet_profiles.json`
- `plc-comm-slmp-dotnet/tests/PlcComm.Slmp.Tests/fixtures/slmp_ethernet_profiles.json`
- `plc-comm-slmp-python/tests/fixtures/slmp_ethernet_profiles.json`
- `plc-comm-slmp-rust/tests/fixtures/slmp_ethernet_profiles.json`
- `node-red-contrib-plc-comm-slmp/test/fixtures/slmp_ethernet_profiles.json`
- `plc-comm-slmp-cpp-minimal/tests/fixtures/slmp_ethernet_profiles.json`

Any pre-release or workspace drift between the extracted tag, working canonical source, runtime
distribution target, or a fixture fails clearly and identifies the mismatching path. Existing checks
that detect disagreement among downstream update scripts remain mandatory.

This audit proves local rollout coherence; it does not declare an embedded version to be the current
release. GitHub Releases remains the sole authority for the current published library release. No
current-version constant, display, generated fragment, or synchronization check is introduced into
the audit or user-facing documentation. The exact downstream script tag is treated only as the
immutable distribution source selected by those maintenance scripts.

Compatibility impact: the audit no longer depends on editing a Python constant when the downstream
rollout ref changes. It becomes stricter: a missing local tag, ambiguous or divergent script default,
unpublished working-source drift, stale runtime copy, or stale fixture now fails even if the existing
profile-specific structural assertions happen to pass. Downstream update-script defaults remain
explicit pins and are not rewritten by this item.

### Machine-verifiable acceptance criteria

1. `audit_unit_profile_rollout.py` contains no hardcoded profile-version/current-ref constant or
   version literal used to select the rollout source. Its effective ref comes only from strict parsing
   of the five configured downstream update scripts.
2. The extractor returns exactly one literal effective default `$Ref` per script and rejects a
   missing file, missing fallback, duplicate candidates, commented-only match, non-literal value,
   malformed fallback, empty value, and invalid tag ref with a repository-specific diagnostic.
3. Five identical extracted tags pass the cross-script check. Changing any one script to another
   otherwise-valid tag fails, lists all repository-to-ref values, and performs no fixture update.
4. The shared value must pass Git tag-name validation and resolve through the exact local
   `refs/tags/<value>` ref. A branch-only name, commit ID, revision expression, nonexistent tag, or
   tag available only from a remote fails without network fallback.
5. The tagged `capability/slmp_ethernet_profiles.json` must exist, decode as strict UTF-8, and parse as
   JSON. Missing, undecodable, or invalid tagged content fails with the tag and canonical path in the
   diagnostic.
6. After the prescribed CRLF-to-LF normalization, the tagged canonical JSON equals the
   working canonical file, the Node.js runtime distribution target, and all five downstream fixtures
   listed above. Every mismatch fails independently and names the exact path.
7. Deterministic tests prove that LF and CRLF copies compare equally while standalone CR, a changed
   terminal newline, other whitespace, ordering, values, and bytes remain detectable and are not
   erased by JSON-semantic normalization.
8. Deterministic failure vectors cover working-canonical pre-release drift, runtime-target drift,
   each fixture drifting independently, a missing comparison file, and multiple simultaneous
   mismatches. The command exits non-zero and reports every detected mismatch in one run.
9. Existing unit-profile structure, evidence-file, downstream documentation, Node-RED option/API,
   docs-site, and downstream-tool checks remain active. Ref derivation does not weaken or replace any
   existing rollout assertion or update-script mismatch detection.
10. Source, tests, maintainer documentation, migration notes, and changelog do not describe the
    extracted tag as the current release and do not duplicate a current release number. They state
    that GitHub Releases remains authoritative and that the extracted tag is the scripts' immutable
    rollout source.

### Acceptance tracking

Evidence recorded 2026-08-02: all four generators completed without generated drift,
`validate_profiles.py` passed both canonical JSON files, the source-evidence audit passed 519 checks,
every stored unit plan passed dry-run validation, all 18 tool unit tests passed, and the complete
rollout audit passed 285 existing and new checks. New deterministic tests cover every extraction,
exact-local-tag, tagged-content, normalization, independent path drift, simultaneous failure, and
non-zero command outcome required above. Codex self-review found no remaining accepted findings in
CLI behavior, ref parsing, validation order, failure aggregation, text normalization, retained
legacy assertions, documentation, or repository scope. No live PLC is required because this item
only verifies local scripts, immutable Git objects, and distributed file bytes. Release disposition:
live verification is not required.

- [x] Implementation completed in `plc-comm-slmp-profiles`.
- [x] Tests added or updated for every acceptance criterion, including strict extraction, all five
      repositories, local-tag validation, normalization, and every drift/failure vector.
- [x] Relevant static checks, unit tests, rollout audits, JSON/schema checks, package/tool checks, and
      documentation checks passed.
- [x] Codex self-review completed against the approved contract, actual diff, CLI behavior, ref
      parsing, validation order, failure aggregation, normalization, tests, packaging, and
      cross-repository consistency requirements.
- [x] Required live-PLC checks passed, or the absence of a live requirement has an explicit release
      disposition with recorded evidence.
- [x] Documentation, migration notes, changelog, and generated reference material agree with the
      implementation where applicable.
- [x] Final acceptance criteria verified and this item marked complete.
