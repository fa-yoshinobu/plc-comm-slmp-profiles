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

## SLMP-LIVE-READINESS-004 — Append-only response association evidence

Target state: every request attempt preserves enough expected and received identity to determine
whether the response belongs to that request. A 3E route mismatch or 4E serial/route mismatch is a
non-PLC diagnostic, remains recorded even if a retry succeeds, and is never converted into PLC
capability evidence or erased by replacement of an earlier row.

Machine-verifiable acceptance criteria:

1. Every attempt records command/subcommand, global request sequence, retry, connection generation,
   expected/received frame, route and serial, exact matched PLC end code, association status,
   PLC-evidence flag, and NG class. Mismatch/no-response end code remains null.
2. 3E and 4E mismatch tests preserve the mismatch row followed by the successful retry row with a
   later connection generation.
3. Transport/no-response attempts remain `unverified`. Matched nonzero boundary responses are
   `limit`; raw long-family `LTS`/`LTC`/`LSTS`/`LSTC` probes are `route`; an explicit
   `write_policy_s` PLC rejection is `spec`. Every other matched nonzero response remains
   `unclassified` and fails result acceptance until reviewed.
4. Every association and the aggregate NG list preserve the exact end code and classification.
5. Existing cleanup retry limits and every blocker-3 reset path remain unchanged.

- [x] Implementation and structured mismatch errors completed.
- [x] Deterministic 3E/4E mismatch, retry, persistence, generation, and no-PLC-evidence tests passed.
- [x] Matched success/nonzero end codes and null mismatch/no-response end codes are directly tested.
- [x] Existing reset/cleanup tests remained green.
- [x] No live PLC communication was required or performed.
- [x] Final acceptance criteria verified and blocker 4 marked complete.

## SLMP-LIVE-READINESS-005 — Complete immutable result provenance

Target state: a result identifies the exact physical CPU/unit and communication target, when it ran,
which canonical inputs and tool bytes governed it, every preapproved value and response/reset/NG
record, and whether all expected plan items were recorded. Digest or required-field drift is a hard
result-provenance failure.

Machine-verifiable acceptance criteria:

1. All 13 plans explicitly declare `physical_target.cpu` and `physical_target.unit`; no result-time
   inference supplies hardware identity.
2. Results contain endpoint/route, UTC start/finish, canonical profile ID, SHA-256 for plan, tool,
   canonical capability JSON and required-item manifest, complete preapproved values and digest,
   all associations, resets and NG classifications, and expected/recorded counts.
3. Required-field removal, source-digest mutation, and preapproved-value mutation are detected.
4. All 13 plans pass validation-only dry-run with the final schema.

Verification evidence on 2026-08-02: full tool discovery passed 59/59 tests; the focused probe-plan
and raw-probe suites passed 40/40; Ruff lint and format checks passed; JSON parsing and all 13
validation-only plan dry-runs passed 13/13. Codex self-review inspected append-only error retention,
3E/4E identity extraction, retry/generation transitions, provenance validation, reset aggregation,
source/value digests, explicit physical targets, blocker-3 preservation, and the actual diff.
Accepted findings corrected during implementation: mismatch exceptions needed structured received
identity, and the prior retry catch replaced earlier rows. Rejected, duplicate, and deferred findings:
none. No PLC communication was performed.

- [x] Explicit physical CPU/unit added to all 13 plans.
- [x] Complete result provenance schema and validation implemented.
- [x] Required-field and digest-mutation tests passed.
- [x] Full tool tests, static checks, JSON checks, and 13/13 dry-runs passed.
- [x] Codex self-review completed against blockers 4 and 5 and blocker-3 preservation.
- [x] Documentation agrees with the executable contract.
- [x] Final acceptance criteria verified and blocker 5 marked complete.

## SLMP-LIVE-FX5-001 — FX5U built-in representative acceptance

Target state: the `melsec:iq-f` representative executes every fixed plan item against the selected
FX5U-32MR/DS built-in Ethernet path, preserves every response and transport diagnostic, verifies all
writes, leaves every tested bit OFF, and classifies every nonzero PLC response without inference.

Machine-verifiable acceptance criteria:

1. The result records 25/25 items, no error or waiver, and exact source digests.
2. Every PLC response has matching 3E route plus an exact end code and final NG class; any transport
   retry preserves both the failed and successful attempt.
3. Every word verification has exact equal readback; every possible bit write has verified OFF final
   state, including the independent final sweep.
4. Boundary results, qualified-route results, and device-family results agree with the canonical
   iQ-F profile.
5. Monitor, link-direct, CPU-buffer, absent-family, and raw-long-route NGs retain their distinct
   `spec`, `family`, and `route` classifications.

Evidence recorded 2026-08-02: result
`evidence/unit-investigations/plans/results/iq-f_fx5u-32mr-ds_builtin.json`, SHA-256
`1F580B4142C17BA5EB40BD10B5C951CFD876A77101750EF77D5B4F98F1383CFE`, executed from plan SHA-256
`26CDFBC22932D811311AE5BE45E227BEB353E5D2325062A80F938493C8B547F3` and runner SHA-256
`ED6F63A05E30F05D726BC4DA3687450F1704D3CB226DE58014E4A1585C9C012F`. It contains 25/25 items,
463 matched PLC response associations, no error, waiver, mismatch, provenance error, or unclassified
NG. The preapproved word and dword write values were `17341` and `2309737967`; the dedicated direct
word verification read back `17341` exactly. Three first-attempt socket closes
during OFF/readback safety work remain append-only non-PLC diagnostics; each corresponding retry
matched and completed, so they are not PLC NG evidence. Direct word and bit limits were 960/961
`C052` and 3584/3585 `C051`; random plain read/write/weighted/bit limits were 192/193 `C054`, 160/161
`C054`, 137/138 `C054`, and 188/189 `C053`; extended limits were 96/97 `C054`, 80/81 `C054`, 68/69
`C054`, and 94/95 `C053`. `U1\G100` returned `0000`; J link-direct routes, CPU-buffer `HG`, monitor,
and absent families retained their canonical classifications. `S2` ON/read/OFF/read succeeded. All
57 reset records verified OFF and `bit_cleanup_verified=true`.

- [x] Implementation completed for the FX5U representative plan and result schema.
- [x] Tests and dry-run passed on the exact runner behavior used for communication.
- [x] Live execution completed all 25 items with complete source and response provenance.
- [x] Every write/readback, reset, limit, route, and NG classification was reviewed.
- [x] Maintainer evidence agrees with the preserved result JSON and generated summary.
- [x] Final acceptance criteria verified and `SLMP-LIVE-FX5-001` marked complete.

## SLMP-LIVE-R120-001 — R120PCPU built-in representative acceptance

Target state: the `melsec:iq-r` representative executes every fixed plan item against the selected
R120PCPU built-in Ethernet path, preserves exact source and response identity, verifies all writes,
leaves every tested bit OFF, and classifies every nonzero PLC response without inference.

Machine-verifiable acceptance criteria:

1. The result records 37/37 items, no error or waiver, and exact source digests.
2. Every response has matching 4E frame, route, and serial plus an exact end code and final NG class.
3. Every word verification has exact equal readback; every possible bit write has verified OFF final
   state, including the independent final sweep.
4. Boundary results equal the canonical iQ-R limits and all nine qualified routes complete.
5. Raw long-device-code NGs remain route evidence only; the S-write NG agrees with the approved
   profile-specific write policy and is not generalized to unrelated profiles.

Evidence recorded 2026-08-02: result
`evidence/unit-investigations/plans/results/iq-r_r120pcpu_builtin.json`, SHA-256
`CB32331A0713DEF72CE3AD2804BFBDDACE97E800389D2384960C27D78EA61DCF`, executed from plan SHA-256
`98A0CE771A72C2D672327A62CDAA5A9063C76EA37BDABA53A261A17D9C3FC240` and runner SHA-256
`7D9571CE1B8E4A554705E9C5DFB0C7796A3FDC76E5DC3CBE1B42F9850D5D37A4`. It contains 37/37 items,
640 matched response associations, no error, waiver, missing end code, mismatch, or unclassified NG,
and exact `39569` D1000 write/readback. Direct word and bit limits were 960/961 `C051` and
7168/7169 `C052`; random read/write/weighted/bit limits were 96/97 `C054`, 80/81 `C054`, 68/69
`C054`, and 94/95 `C053`, with matching applicable extended/monitor results. All nine qualified
routes returned `0000`. Four raw long-device-code probes returned `4030`/`route`; S2 write returned
`4030`/`spec`. All 51 reset records, including 45 final-sweep targets, verified OFF.

- [x] Implementation completed for the R120PCPU representative plan and result schema.
- [x] Tests and dry-run passed on the exact runner behavior used for communication.
- [x] Live execution completed all 37 items with complete source and response provenance.
- [x] Every write/readback, reset, limit, route, and NG classification was reviewed.
- [x] Maintainer evidence agrees with the preserved result JSON and generated summary.
- [x] Final acceptance criteria verified and `SLMP-LIVE-R120-001` marked complete.

## SLMP-LIVE-Q06UDV-QJ-001 — Q06UDVCPU through QJ71E71-100 representative acceptance

Target state: the `melsec:qnudv:qj71e71-100` representative executes every fixed plan item against
Q06UDVCPU through QJ71E71-100, preserves exact source and response identity, verifies all writes,
leaves every tested bit OFF, and classifies every nonzero PLC response without inference.

Machine-verifiable acceptance criteria:

1. The result records 28/28 items, no error or waiver, and exact source digests.
2. Every response has matching 4E frame, route, and serial plus an exact end code and final NG class.
3. The direct word verification has exact equal readback; every possible bit write has verified OFF
   final state, including the independent final sweep.
4. Boundary results equal the canonical QnUDV/QJ71E71-100 limits and the qualified routes retain
   their route-specific results.
5. CPU-buffer, absent-family, and raw-long-route NGs retain distinct `spec`, `family`, and `route`
   classifications; configuration-dependent routes are not generalized from unrelated hardware.

Evidence recorded 2026-08-02: result
`evidence/unit-investigations/plans/results/qj71e71-100_q06udvcpu.json`, SHA-256
`FBB8B885CEE0478E794D2FA7A81020336294F9E60C585AD3962DCD5EF3F99ACE`, executed from plan SHA-256
`AD8C00D25AB2A5DE9D2A38A2DD2172963AC6A44F0F43F188B6021ADECF21C9E1` and runner SHA-256
`2733A421A04655A52121F075A4F27746218E737A02E1A0E5C08222C2ABE98F5A`. It contains 28/28 items
and 560/560 matched 4E response associations, with no error, waiver, mismatch, provenance error,
transport diagnostic, or unclassified NG. Direct word and bit limits were 960/961 `C051` and
7168/7169 `C052`; random read/write/weighted/bit limits were 192/193 `C054`, 160/161 `4080`,
137/138 `4080`, and 188/189 `C053`, with matching extended and monitor limits. Seven qualified
J/U routes returned `0000`; `U3E0\HG20` returned `C05B`/`spec`. RD and the applicable long families
returned `C05B`/`family`; four raw long-device-code probes returned `C05B`/`route`. `D1000` wrote
and read back preapproved value `6127` exactly. `S2` ON/read/OFF/read succeeded. All 56 reset
records and all 50 final-sweep targets verified OFF; `bit_cleanup_verified=true` and no checkpoint
remains. Generated Markdown SHA-256 is
`8D80EA4E0D4D5E9A3C1DAB6C835BA169130B16AC993772CC8BB325D064E8121D`.

Self-review finding `SLMP-LIVE-Q06UDV-QJ-001-F1` was accepted: the source-evidence audit still
required the base-profile name used by legacy result files, while current provenance-bearing results
correctly preserve the exact canonical `profile_id`. The audit now requires the canonical identity
when `profile_id` is present and retains the base-name rule only for legacy evidence without that
field. The 519-check evidence audit, static checks, and complete tool test discovery passed after the
correction.

Self-review finding `SLMP-LIVE-Q06UDV-QJ-001-F2` was rejected after reproduction: an independent
check reported that the profile-specific Q06UDV and iQ-F NG rows would become `unclassified`, but
that check had omitted the fourth `profile_id` argument. Both the live exchange path and
`validate_result_provenance` pass the exact canonical profile ID. Recalculation against the saved
SLMP-01 and SLMP-08 results produced zero classification mismatches and zero validator problems, so
no runner or evidence change is required for that withdrawn finding.

- [x] Implementation completed for the Q06UDV/QJ71E71-100 representative plan and result schema.
- [x] Tests and dry-run passed on the exact runner behavior used for communication.
- [x] Live execution completed all 28 items with complete source and response provenance.
- [x] Every write/readback, reset, limit, route, and NG classification was reviewed.
- [x] Maintainer evidence agrees with the canonical profile, result JSON, and generated summary.
- [x] Final acceptance criteria verified and `SLMP-LIVE-Q06UDV-QJ-001` marked complete.

## SLMP-LIVE-TIMEOUT-001 — Two-second normal same-LAN verification timeout

Target state: canonical plan-driven SLMP verification on this workspace's same-LAN hardware fails
fast enough to avoid repeated ten-second waits. No slow-network target exists. Deliberate latency,
disconnect, or recovery tests remain separately fixed programs with their own explicit timeout.

Machine-verifiable acceptance criteria:

1. All thirteen canonical unit plans declare `connection.timeout: 2.0`.
2. The runner uses two seconds when a plan omits the field.
3. The change does not alter request frames, retries, write values, cleanup, runtime libraries, or
   public APIs.
4. Full tool tests and all thirteen validation-only dry-runs pass.

- [x] Runner fallback and all thirteen canonical plans use two seconds.
- [x] Tests and dry-runs passed on the final source state: 59/59 tool tests and 13/13 plans.
- [x] Codex self-review completed against the exact timeout-only behavior change.
- [x] Documentation agrees with the executable contract.
- [x] Final acceptance criteria verified and this item marked complete.

## SLMP-LIVE-PREFLIGHT-001 — D0-first fail-fast batch gate

Target state: every canonical live plan reads exactly one word from `D0` before type-name or any
state-changing request. If both transport attempts produce no validated PLC response, the batch
stops immediately and no later item or write is sent. Type-name remains part of the full plan but is
not used as the universal first-contact probe because some PLCs do not support it.

Machine-verifiable acceptance criteria:

1. All 13 canonical plans start with `direct_read_word` / `read_word` / `D0` / one point and place
   type-name after it.
2. No validated PLC response after the configured retry records both failed attempts, records every
   not-started item, returns failure, and sends no later request.
3. A first-attempt timeout followed by a validated retry response preserves both attempts and
   continues to the next plan item.
4. A pre-existing state-change checkpoint is not cleared by a D0 preflight abort.
5. Plan validation rejects any canonical plan that does not preserve this exact first item.

Verification evidence on 2026-08-02: 66/66 tool tests, Ruff lint/format, Python compilation,
`git diff --check`, and all 13 validation-only plan dry-runs passed. Fault-injection integration tests
exercise actual frame generation and exchange logic for both timeout/timeout abort and
timeout/success continuation. No live PLC communication was performed by this implementation check.

- [x] Implementation completed in the profile repository and all 13 plans reordered.
- [x] Tests cover every acceptance criterion, including append-only retry evidence.
- [x] Static checks and all 13 plan dry-runs passed.
- [x] Codex self-review completed against validation, abort, retry, write exclusion, and checkpoint behavior.
- [x] The revised runner behavior was exercised in the approved Q06UDV/QJ71E71-100 live batch.
- [x] Maintainer documentation agrees with the executable contract.
- [x] Final acceptance criteria verified and `SLMP-LIVE-PREFLIGHT-001` marked complete.
