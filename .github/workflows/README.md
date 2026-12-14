# workflows

GitHub Actions workflows for source checks and releases in [mastermind](../../README.md).

Verify builds Mastermind with the published Bridge and Weaver releases pinned in
[the component lock](../../.release/components.json). To scan those same three
image identities on the hosted runner, dispatch Verify with `scan_images` enabled.
The run retains the image inventory, SBOMs and vulnerability reports with its
verification logs. Host installation, group update and rollback have their own
acceptance checks.

## Contents

- [bridge.yml](./bridge.yml)
- [ci.yml](./ci.yml)
- [release.yml](./release.yml)
- [weaver.yml](./weaver.yml)

[Project documentation](../../.docs/README.md)
