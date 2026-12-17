# Releases and updates

The candidate numeric version is `0.1.0`. Earlier `0.0.x` versions are unpublished local qualification fixtures. GitHub Actions builds and tests the release images on `mastermind-candidate-v0.1.0-<commit-prefix>`. The protected tag `mastermind-v0.1.0` promotes the qualified immutable digests. Branch pushes and plain `v*` tags run ordinary CI.

## Standalone components

The [Bridge workflow](../.github/workflows/bridge.yml) publishes the Obsidian
plugin ZIP and its manifest. The [Weaver workflow](../.github/workflows/weaver.yml)
publishes the Python wheel and its manifest. Each workflow has its own path
filters, version and stable tag family: `bridge-v<version>` or
`weaver-v<version>`. GitHub's repository-wide Latest badge is reserved for
Mastermind. For component installations, use the highest qualified stable tag
in that component's family.

## Embedded release inputs

Each component publishes a stable release in its own tag family. Resolve the latest
qualified pair with `python scripts/component_inputs.py refresh --output .local/components`.
This validates the tag, signed GitHub build provenance and asset digests before
writing `.release/components.json`. To reproduce a committed selection, use
`prepare` in place of `refresh`. Use a new output directory for each staging run.

Pass `--component-inputs .local/components` to `scripts/ci.py --images --secrets` for
a candidate build. Docker receives the verified plugin files and wheel contents
through named build contexts. The service manifest and release preflight bind
these inputs to the exact tested images.

## Artifact contract

`scripts/build_release.py build` assembles a deterministic bundle from three already-built immutable image references, a full source SHA, the pinned public key and qualified Servitor bootstrap files and signed backup payload. `mastermind-release.json` binds service/version, platform, component images, Bridge/Obsidian/model, schema bounds, exact dependency tuple and individual bundle hashes. `bootstrap.sh` embeds the narrow verifier and public identity; it names an immutable version URL. RSA-PSS signing is a separate protected operation.

Supply the pinned Servitor installer archive via `--servitor-installer`. Put the
signed Servitor Backup manifest, its detached signature and the Linux amd64 payload
in the `servitor-backup/` subdirectory of `--host-helper-bundles`. Put the signed
Gryphon manifest and its Linux x64 archive in the same root under `gryphon/`. Pass
the signed Wyvern manifest and signature directory via `--wyvern-bundle`.
The immutable release identifiers and hashes are recorded under `.release/`;
the builder verifies signatures and pins before adding any host asset to the bundle.

The release contains the Compose bundle, manifest and detached signature, bootstrap, public key and checksums, with SBOM/provenance, qualification results and known-problem evidence added by the release gate. Private release keys, `.env`, provider credentials, user Vaults and local integration fixtures never belong in a public artifact. Local qualification signers/registry/TLS fixtures are explicitly unpublished.

Bootstrap and anonymous release verification retry temporary GitHub download failures.
Each asset gets at most four attempts within one 180-second budget. The delay
honors Retry-After within that budget, and an interrupted download starts over
from a clean temporary file. The existing size, signature and digest checks
must pass before installation or stable publication.

## Apply and automatic recovery

Central Parts 03 §13.2 and 05 §34 define saved-copy protocol 2. Core stages the
update ZIP in the private `/run/mastermind-update` tmpfs and requires the configured
decoded-size ceiling to fit the mount. Signed-host update and recovery qualification
is tracked in [Conformance](conformance.md).

1. Discover and select an exact compatible application version. Show its scope
   and recovery consequences before the operator's one confirmation.
2. Create a standard full encrypted recovery ZIP while holding the canonical
   writer barrier. Download that exact ZIP to the operator; do not substitute a
   settings-only export, a remote backup or a newly generated second snapshot.
3. Continue the same authorized update using the saved bytes and a receipt bound
   to the application, version, request, size and SHA-256. Do not require a second
   normal confirmation or file-picker round trip. Retain the original local ZIP.
4. Updater validates the exact topology and three-image compatibility group,
   executes migration and verifies native Bridge/Obsidian, Core and Worker health.
   Observe persisted job state; closing a browser does not cancel accepted work.
5. Uninterrupted failed updates may recover from the in-memory original ZIP.
   After helper restart or for later data rollback, request the original operator
   copy, verify its job-bound digest and explain that snapshot restore discards
   later edits. Distinguish rejection, verified rollback and rollback failure.

Archive bytes may live only in bounded memory or verified private tmpfs during
execution. Durable archive destinations are the operator computer and authorized
remote backup storage. The privileged update boundary defaults to 128 MiB decoded
ZIP; every participant must agree on a supported effective limit. Oversized full
backups block mutation rather than losing required contents. Ordinary reboot does
not require ZIP restoration. Retained metadata is not proof that backup bytes exist.

Core's current `mastermind.saved-copy.v2` integration requires matching Updater
capability and signed `saved_copy_protocol: 2` on compatible source/target releases.
A legacy source needs the explicitly qualified first-transition procedure from
Part 05 §35. Do not silently downgrade the protocol or use an undocumented old-image
restart command as migration. Later previous-version operations remain scoped to
the recorded own-head job and must state whether data is preserved or restored.

Shared Servitor, Servitor Backup, Gryphon and Wyvern operations run through
`sudo servitor tui`, with exact version and shared impact confirmation. Those binary
operations do not use the application ZIP workflow. The installed service never
owns or uninstalls the shared agents.

## Gates

`python scripts/ci.py --images --secrets` executes the reproducible verification subset on a clean committed checkout. It validates the tag namespace, the pinned external policy digest, standalone links, pinned inputs, Python and Bridge checks; builds all three images; tests the code inside the exact Worker image under the production UID/read-only/capability limits; exercises the real offline model and extractor sandbox; and scans complete Git history plus an exported source tree. Results retain each command, exit code, duration, log hash and local image identity in `artifacts/ci/<revision>/result.json`. These component/image checks do not claim a host update or an eight-hour soak.

Export the original group by its three verified build tags with `docker image save` so the OCI index covers each image. After loading the archive, rerun the image gates with `python scripts/ci.py --reuse-images reuse.json --component-inputs .local/verify-components --secrets`. The reuse record supplies `source_revision`, `build_report`, `build_report_sha256` and `oci_archive`. CI verifies the original build inputs and the published Bridge and Weaver pins, then matches the three loaded Linux amd64 image IDs against the archive. Docker's classic store uses the configuration digest, while the containerd store uses a manifest or index digest. CI accepts an index digest only when it resolves to one Linux amd64 image.

The verification workflow runs on pull requests, main pushes, plain `v*` tags and manual dispatch with read-only permissions and no signing secrets. Every third-party action is pinned in `.github/actions.lock.json`. Install the optional local hook with `git config core.hooksPath .githooks`. Set `MASTERMIND_PYTHON` if the interpreter is not named `python3`. Before a push, place the reviewed `mastermind.pre-push.v1` record for each outgoing commit in `artifacts/pre-push/<full-sha>.json`; `scripts/pre_push.py --record <record> --base <remote-sha> --revision <outgoing-sha>` validates the same record independently. A new remote branch uses forty zeroes as its base. Every record covers the complete changed-path list, all seven areas, inspected paths and hashed executed evidence from that revision. Security and private exposure cannot be marked N/A. Missing or stale evidence blocks the hook; the ordinary CI workflow repeats its machine-verifiable subset.

Before any push, review the complete outgoing diff for backup/recovery, update/rollback, embedded Documentation, technical docs/root README, security, public discovery applicability and private exposure. Every applicable area needs evidence. The Part 12 gate includes each active catalog ID exactly once, binds both source and catalog revisions, rejects stale/duplicate/omitted/UNKNOWN/FAIL records, and runs before signing-key access. Signature/asset checks finish before publication or discovery aliases move.

Tests include real host bootstrap, non-root permissions, malformed signatures/bundles, all three Servitor Backup enrollment profiles, 350 MiB backup/restore/handoff, failed-update recovery, browser/capability boundaries and the bounded native Runtime regression. Per the [owner's acceptance decisions](acceptance-decisions.md), eight-hour endurance and actual 8 GiB payload transfer are excluded and remain explicitly not tested. Updater's bounded transport check sends 4 MiB and rejects oversized declarations before allocation. The current ledger records unfinished gates; this document describes the required release procedure and does not claim that an unpublished candidate is production released.

The release compatibility floor begins with stable 0.1.0. It qualifies a clean installation and supports importing historical archives. For `mastermind-v0.1.0`, preflight can omit the oldest published release update profile only after the full GitHub release history confirms that there is no stable Mastermind predecessor. It uses a read-only GitHub token and the runner's `gh` CLI. Final promotion checks that history again. Group update, saved-copy recovery, and all other release profiles remain required.

## Protected promotion workflow

Push `mastermind-candidate-v<version>-<first 12 characters of the commit SHA>`
for a commit on `main`. The candidate workflow calls the same read-only Verify
job with the published Bridge and Weaver pins. The job also runs the supply-chain
and bounded native checks on the exact three build outputs. It exports those
images as an OCI archive. A fresh job opens the digest-checked artifact, verifies
the archive hash and three Linux amd64 identities, and pushes the tested bytes to
GHCR using `GITHUB_TOKEN`. It records the three immutable references and the
hashes of the original CI, native and scanner reports. GHCR initially creates
new packages as private. Before stable promotion, make the Core, Runtime and
Worker packages publicly readable so the anonymous installer can pull them.

`.github/workflows/release.yml` runs only for `mastermind-v*`. Its preflight
loads the successful candidate workflow receipt for the same commit and compares
the image references and report hashes with the final qualification. Before the
stable tag is pushed, complete real-host qualification with those registry
digests. Host tests include `mastermind doctor`, the signed backup worker's
selected profiles, a group update and rollback.

Scan the completed local qualification directory for secrets before export. Set
`REPOSITORY_ROOT` to the checkout, `REVISION` to the qualified commit and
`CANDIDATE_DIR` to the evidence directory. Generate a fresh 32-byte hex key in the
operator's secret store and pass it as `MASTERMIND_QUALIFICATION_TRANSFER_KEY` to
the sealing command and as a secret in the protected `mastermind-release-preflight`
environment. Permit only service release tags in that environment.

```sh
python "$REPOSITORY_ROOT/scripts/release_handoff.py" pack --candidate "$CANDIDATE_DIR" --archive qualification.tar.gz --revision "$REVISION"
python "$REPOSITORY_ROOT/scripts/release_handoff.py" seal --archive qualification.tar.gz \
  --sealed qualification.tar.gz.sealed --revision "$REVISION"
```

Upload only `qualification.tar.gz.sealed` to a draft release named
`qualification-transfer-<first 12 characters of the commit SHA>`. Dispatch
`qualification-transfer.yml` on `main` with the full revision and the
`sealed_sha256` reported by the sealing command. Set
`MASTERMIND_QUALIFICATION_TRANSFER_RUN` to that successful GitHub Actions run ID
and `MASTERMIND_QUALIFICATION_SHA256` to the original archive SHA-256.

Preflight downloads the encrypted Actions artifact with digest checking. It
authenticates the archive against the exact source revision and verifies the
original archive SHA-256 before extracting it. The release gate verifies the
original evidence and matches the tested image group to the public OCI references.
Docker's classic and containerd image IDs are equivalent here only when the same
verified registry manifest binds both to a single Linux amd64 image. Remove the
one-time key and the draft after successful publication.

The owner connected the GitHub repository on 2026-09-16 and authorized the source and CI migration as a scoped Part 07 decision, recorded in [acceptance decisions](acceptance-decisions.md). Ordinary pushes to `main` trigger `Verify`. Release promotion requires a qualified `mastermind-v*` tag.

The candidate directory contains `qualification.json`, `payload/` and the original hashed evidence. The payload has exactly the eight public assets declared in `scripts/release_candidate.py`, including the unsigned manifest, Compose archive, pinned public key, bootstrap, three CycloneDX SBOMs and image provenance. A `mastermind.release-qualification.v1` record binds `revision`, `manifest_sha256`, all three registry `components`, tested `image_ids`, an `assets` name-to-SHA256 map and `{path, sha256}` references named `ci`, `native_runtime`, `supply_chain`, `known_problems`, and `pre_push`. Its `checks` map must contain every required profile check in that script, each referencing an executed `mastermind.verification.v1` record with exact source, manifest, components, command, exit status and hashes of its `raw_evidence`. Paths are relative to the candidate directory. Links, escapes, stale bytes, incomplete native regressions and missing logs are rejected.

`provenance.json` uses `mastermind.image-provenance.v1` and binds `revision`, `manifest_sha256`, `components`, `image_ids`, and `ci_sha256`. The three public SBOMs must be the scanner's exact outputs. Run a fresh scan for every candidate. Preflight verifies unresolved High and Critical findings against the raw scanner reports and the pinned Canonical advisory. It also checks the published producer manifests and the immutable central policy revision.

For `producer_contracts`, record the dependency versions under `dependencies`
and the four pinned upstream manifest references under `producer_manifests`.
Each reference records its evidence path and SHA-256. The preflight checks the
shipped host release lock, the producer manifest bytes and the tested tuple
against the candidate before signing.

After preflight and an artifact secret scan, a fresh hosted job in the protected `mastermind-release-signing` environment receives only the public candidate. Configure `MASTERMIND_RELEASE_PRIVATE_KEY` there with the RSA identity matching the already-qualified public key. The private file exists only inside one temporary signing step; it is absent from job artifacts and subsequent step environments. The job creates GitHub provenance bound to this workflow/source/tag, signs the exact manifest and complete checksum inventory, verifies the archive's file inventory and generated bootstrap, and repeats the public-tree secret scan. All action revisions are pinned. Environment protection and immutable service-tag rules must be configured in the repository before enabling release publication.

The separate `mastermind-release-publication` environment has no release private key. It first creates a prerelease with `make_latest=false`, preserving the existing tag and refusing asset replacement. It downloads every required asset anonymously into a new temporary directory, repeats RSA-PSS/checksum/bootstrap/provenance checks, and pulls all three immutable images with an empty Docker client configuration. Only after the final Part 12 report passes does it attach the final evidence and mark the existing prerelease stable/latest. A failure leaves the candidate staged and does not move stable discovery. A retry can fill missing staging assets only when all existing bytes match; an already-final release cannot be overwritten or reinterpreted. This follows the central distinction between staging and final discovery. Actual production DNS, certificates and provider activation remain separate deployment checks.

Repository/environment settings and GitHub-hosted attestations cannot be exercised by local unit tests. The local tests cover real RSA signatures and archive verification plus adversarial evidence, identity, staging and failure controls; actual local bootstrap/update tests are recorded separately in the implementation ledger. No workflow, tag, key or artifact is published by running the local verification scripts.

## Weaver compatibility

The local candidate uses state schema 2 (migration input schema 1). Release
packaging binds `curator-model.lock.json` as well as the existing embedding lock.
The Worker embeds pinned Qwen3 GGUF weights, verified llama.cpp runner inventory
and their licenses. Preparation fetches these artifacts; runtime never downloads
an alternative. A previous schema-1-only Core cannot be run against schema-2 state.
See [Weaver](WEAVER.md#verification-record) for the newer evidence and remaining
stack qualification. The earlier context-indexing report is historical.

## Central evidence without a vendored policy tree

[Governance](governance.md) documents `.docs/policy-lock.json` and offline central
checkout selection. Standalone verification can fetch the immutable catalog with
digest verification. CI lints the catalog and runs checks for the affected
release profiles. Pre-signing verifies exact-candidate evidence for the
applicable checks and requires a reasoned exclusion for each inapplicable ID.
The policy lock records adoption of the published central revision.
Release bundles include the active documentation and history under `docs/`, with
README as the only root Markdown document. They do not embed a second policy tree.
