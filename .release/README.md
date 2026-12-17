# .release

Exact dependency inputs and policy for release qualification in [mastermind](../README.md).

The canonical host installer, backup worker and provider pins are maintained
under `servitor.*`, `servitor-backup.sha256`, `gryphon.*`, and `wyvern.*`.
[Host service pins](host-services.json) record the exact upstream manifest and source
identities selected for qualification.

The [Canonical OpenVEX record](advisories/CVE-2026-150246.openvex.json) is the
unchanged vendor document from [revision 3b2d7d9](https://github.com/canonical/ubuntu-security-notices/blob/3b2d7d9a33cdbe9b951394cff49f3ef19e08d236/vex/cve/2026/CVE-2026-150246.json).
Qualification preserves the raw Grype report and checks the exact fixed Ubuntu
24.04 amd64 packages against this record.

The Updater and Neptune pins under their historical names remain for isolated
compatibility fixtures. The production candidate verifier requires the signed
Servitor worker payload.

## Historical and shared inputs

- [gryphon.sha256](./gryphon.sha256)
- [gryphon.version](./gryphon.version)
- [kernel.sha256](./kernel.sha256)
- [kernel.source-sha](./kernel.source-sha)
- [kernel.tag](./kernel.tag)
- [kernel.version](./kernel.version)
- [neptune.sha256](./neptune.sha256)
- [neptune.source-sha](./neptune.source-sha)

[Project documentation](../.docs/README.md)
