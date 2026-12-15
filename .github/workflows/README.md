# workflows

GitHub Actions workflows for source checks and releases in [mastermind](../../README.md).

Verify builds Mastermind with the published Bridge and Weaver releases pinned in
[the component lock](../../.release/components.json). To scan those same three
image identities on the hosted runner, dispatch Verify with `scan_images` enabled.
The run retains the image inventory, SBOMs and vulnerability reports with its
verification logs. Host installation, group update and rollback have their own
acceptance checks.

Qualify unpublished Mastermind source takes a verified Git bundle from the
`mastermind-qualification-source` environment on a manual `main` run. It binds
the receipt to the bundle SHA-256, the published ancestor and the candidate
revision. The run retains exact CI, vulnerability scan and Linux sandbox
evidence. Enable `signed_bootstrap` to assemble and sign a disposable fixture from
the verified images and run the release bootstrap on a clean systemd host.
Enable `signed_install` to continue through the installer and its readiness check
with published Kernel, Volt and Chronos on the isolated fixture network.
Enable `signed_profiles` to install with published Saturn, verify canonical
HTTPS and native owner setup, and enroll archive-only, mirror with reader, and
paired profiles through the browser. This requires the enrollment probe from
the candidate source.
Enable `native_regression` to add the bounded native Runtime regression and
350 MiB portable export against the same Core and Runtime image IDs.
Use `host_lifecycle` to add a signed reinstall and group update followed by
manual return. The extra release remains local to the disposable host.
Use `producer_probe` on its own to check the published producers and their scoped
Register wiring before running Mastermind. Its receipt covers the fixture only.
Combining `producer_probe` with `signed_profiles` adds Saturn and its SFTP
fixture to producer diagnostics. Producer diagnostics have a separate queue
from full signed-host qualification.
Promotion uses the complete signed-host acceptance gate in Release qualified Mastermind.

## Contents

- [bridge.yml](./bridge.yml)
- [candidate.yml](./candidate.yml)
- [ci.yml](./ci.yml)
- [qualify-hosted-source.yml](./qualify-hosted-source.yml)
- [qualification-transfer.yml](./qualification-transfer.yml)
- [release.yml](./release.yml)
- [weaver.yml](./weaver.yml)

[Project documentation](../../.docs/README.md)
