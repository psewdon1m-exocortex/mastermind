# Mastermind Weaver

Weaver provides scoped retrieval, graph traversal and placement. It is a
Python library with an independent `weaver-v*` release in the Mastermind
repository. An application supplies the authorized Vault, state, coordination
and semantic provider. The library does not start an HTTP server or a worker.

`Weaver(host, semantic=provider)` accepts typed work orders through `run()`.
The host verifies identity, supplies the scope and controls canonical mutation.
Mastermind implements the host integration in
[its Weaver adapter](../../src/mastermind/weaver/__init__.py). It owns the
HTTP and Worker transports and installs a wheel from the exact compatible release.

The Weaver workflow builds and checks the wheel, runs retrieval and host
contract tests against the installed wheel, and attests the release assets.
See the [behavior and evidence guides](../../.docs/WEAVER.md).
