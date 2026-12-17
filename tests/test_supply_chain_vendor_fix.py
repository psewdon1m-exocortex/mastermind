import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from supply_chain import vulnerability_summary


@pytest.mark.parametrize(("cve", "version", "distro", "arch", "constraint", "cleared"), [
    ("CVE-2026-150246", "1:4.13+dfsg1-4ubuntu3.4", "ubuntu-24.04", "amd64", "none (unknown)", True),
    ("CVE-2026-150246", "1:4.13+dfsg1-4ubuntu3.2", "ubuntu-24.04", "amd64", "none (unknown)", False),
    ("CVE-2026-150246", "1:4.13+dfsg1-4ubuntu3.4", "ubuntu-22.04", "amd64", "none (unknown)", False),
    ("CVE-2026-150246", "1:4.13+dfsg1-4ubuntu3.4", "ubuntu-24.04", "arm64", "none (unknown)", False),
    ("CVE-2026-150246", "1:4.13+dfsg1-4ubuntu3.4", "ubuntu-24.04", "amd64", "< patched", False),
    ("CVE-2099-123456", "1:4.13+dfsg1-4ubuntu3.4", "ubuntu-24.04", "amd64", "none (unknown)", False),
])
def test_canonical_fix_only_resolves_the_exact_stale_match(cve, version, distro, arch, constraint, cleared):
    finding = {"vulnerability": {"id": cve, "namespace": "ubuntu:distro:ubuntu:24.04", "severity": "High",
                                 "fix": {"versions": [], "state": "not-fixed"}},
               "artifact": {"name": "passwd", "version": version, "type": "deb",
                            "purl": f"pkg:deb/ubuntu/passwd@{version}?arch={arch}&distro={distro}&upstream=shadow"},
               "matchDetails": [{"found": {"versionConstraint": constraint}}]}
    counts, vendor_fixed = vulnerability_summary({"matches": [finding]})
    assert counts == ({} if cleared else {"High": 1})
    assert len(vendor_fixed) == int(cleared)
