# integration

Scripts for builds, validation and maintenance in [mastermind](../../README.md).

## Contents

- [build_host_candidate.py](./build_host_candidate.py)
- [clean-host.compose.yml](./clean-host.compose.yml)
- [core_fixture.py](./core_fixture.py)
- [create_host_enrollment.py](./create_host_enrollment.py)
- [crusher-fixture.compose.yml](./crusher-fixture.compose.yml)
- [Dockerfile.media-fixture](./Dockerfile.media-fixture)
- [generate_large_recovery.py](./generate_large_recovery.py)
- [gryphon_core.py](./gryphon_core.py)

## Signed Mastermind host fixture

On the Linux qualification machine, use the isolated Compose host and its loopback
registry from [host.compose.yml](./host.compose.yml). Prepare the producer connections
and TLS files for the test network first. Obtain the exact signed host bundles
listed in [Releases](../../.docs/releases.md#artifact-contract) and prepare the
published Bridge and Weaver inputs listed in `.release/components.json`.

After `scripts/ci.py --images --secrets --component-inputs .local/host-components`
passes, reuse the same Docker images for the signed host fixture.

```sh
revision="$(git rev-parse HEAD)"
python scripts/integration/prepare_host_fixture.py --published-servitor
python scripts/integration/build_host_candidate.py 0.1.0 \
  --servitor-installer "$SERVITOR_INSTALLER" \
  --host-helper-bundles "$HOST_HELPER_BUNDLES" \
  --wyvern-bundle "$WYVERN_BUNDLE" \
  --component-inputs .local/host-components \
  --verified-ci "artifacts/ci/$revision/result.json"
```

Use the version declared in the checkout. The fixture serves the signed bundle
on the isolated test network. For a separate fault fixture, supply a new test
version, its base checkout and the required `--fault` value. Its images are built
from that test source using the published component inputs. Pass the same test
version to `interrupt_host_update.py` inside the disposable host when testing
loss of the Updater process and browser saved-copy recovery.

[Project documentation](../../.docs/README.md)
