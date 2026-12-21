"""Release switches for an environment that does not run a release (prod runs no warehouse
tool, no pipeline, no registry or S3 accounts): `registry_accounts.enabled`,
`s3_accounts.enabled`, `marquez.enabled`, `superset.enabled`, `pipelines.enabled`. Each
defaults to true, so an environment that sets none installs what it did before.

    uv run --with pytest --with pyyaml pytest tests/release-switches

Needs `helmfile`. No secrets, no cluster: `helmfile list` over envs/dev/values.yaml plus an
override.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]

SWITCHED = {
    "0010-core.yaml.gotmpl": {"registry-accounts": "registry_accounts", "s3-accounts": "s3_accounts"},
    "0030-apps.yaml.gotmpl": {"marquez": "marquez", "superset": "superset"},
    "0040-pipelines.yaml.gotmpl": {r: "pipelines" for r in
                                   ("prefect-server", "prefect-worker", "prefect-pipelines", "pg-freezer")},
}


def installed(helmfile: str, override: str) -> dict[str, bool]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        values = yaml.safe_load((REPO / "envs/dev/values.yaml").read_text())
        (tmp / "env.yaml").write_text(yaml.safe_dump(values))
        (tmp / "override.yaml").write_text(override or "{}\n")
        source = (REPO / "helmfile.d" / helmfile).read_text()
        source = re.sub(r"^environments:\n(?:  .*\n|    .*\n|      .*\n)*", "", source, flags=re.MULTILINE)
        header = ("environments:\n  example:\n    values:\n"
                  f"      - {tmp / 'env.yaml'}\n      - {tmp / 'override.yaml'}\n")
        state = tmp / "helmfile.yaml.gotmpl"
        state.write_text(header + source.replace("../", f"{REPO}/"))
        environ = {**os.environ, "HELM_CONFIG_HOME": str(tmp / "hc"), "HELM_CACHE_HOME": str(tmp / "hcache")}
        result = subprocess.run(["helmfile", "-f", str(state), "-e", "example", "list", "--output", "json"],
                                capture_output=True, text=True, env=environ, timeout=300, check=False)
    assert result.returncode == 0, result.stderr
    return {r["name"]: r["installed"] for r in yaml.safe_load(result.stdout)}


@pytest.mark.parametrize("helmfile", sorted(SWITCHED))
def test_on_by_default(helmfile):
    found = installed(helmfile, "")
    for release in SWITCHED[helmfile]:
        assert found[release] is True, release


@pytest.mark.parametrize("helmfile,release,key",
                         [(h, r, k) for h, rs in sorted(SWITCHED.items()) for r, k in rs.items()])
def test_switch_off(helmfile, release, key):
    found = installed(helmfile, f"{key}:\n  enabled: false\n")
    assert found[release] is False, release
    others = {r for r, k in SWITCHED[helmfile].items() if k != key}
    assert all(found[r] is True for r in others), others
