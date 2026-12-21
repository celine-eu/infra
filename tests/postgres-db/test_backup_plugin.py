"""postgres-db's backups through the Barman Cloud Plugin (`postgres_db.backup.method: plugin`),
rendered through helmfile (release `postgres-db`, group `core`).

CNPG's in-tree backup (`barmanObjectStore` in the Cluster) is deprecated and removed in CNPG
1.32. With `method: plugin` the release renders an ObjectStore with the same configuration,
the Cluster names the plugin as its WAL archiver, and the ScheduledBackup uses the plugin. The
default stays `barmanObjectStore`, so an environment that does not set the key renders unchanged.
The GCS key can be a Secret already in the namespace (`backup.gcs.existingSecret`).

    task test:postgres-db

It needs `helmfile` and `helm`. No secrets: it renders over `envs/dev/values.yaml` plus an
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
HELMFILE = "0010-core.yaml.gotmpl"
RELEASE = "postgres-db"
PLUGIN = "barman-cloud.cloudnative-pg.io"
GCS_PLUGIN = """postgres_db:
  backup:
    enabled: true
    method: plugin
    destinationPath: gs://bucket/example
    retentionPolicy: 30d
    schedule: "0 0 3 * * 0"
    gcs:
      existingSecret: example-backup-gcs
"""
GCS_IN_TREE = """postgres_db:
  backup:
    enabled: true
    destinationPath: gs://bucket/example
    gcs:
      applicationCredentials: '{"type": "service_account"}'
"""


def run(override: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "override.yaml").write_text(override)
        source = (REPO / "helmfile.d" / HELMFILE).read_text()
        source = re.sub(r"^environments:\n(?:  .*\n|    .*\n|      .*\n)*", "", source, flags=re.M)
        header = (f"environments:\n  example:\n    values:\n"
                  f"      - {REPO}/envs/dev/values.yaml\n      - {tmp / 'override.yaml'}\n")
        (tmp / "helmfile.yaml.gotmpl").write_text(header + source.replace("../", f"{REPO}/"))
        environ = {**os.environ, "HELM_CONFIG_HOME": str(tmp / "hc"), "HELM_CACHE_HOME": str(tmp / "hcache")}
        return subprocess.run(
            ["helmfile", "-f", str(tmp / "helmfile.yaml.gotmpl"), "-e", "example", "template", "-q",
             "--skip-deps", "-l", f"name={RELEASE}"],
            capture_output=True, text=True, env=environ, timeout=600,
        )


def render(override: str) -> dict[str, list[dict]]:
    """Render postgres-db over the dev values plus `override`; its objects by kind."""
    result = run(override)
    assert result.returncode == 0, result.stderr
    kinds: dict[str, list[dict]] = {}
    for d in yaml.safe_load_all(result.stdout):
        if d:
            kinds.setdefault(d["kind"], []).append(d)
    return kinds


@pytest.fixture(scope="module")
def plugin() -> dict[str, list[dict]]:
    return render(GCS_PLUGIN)


def test_plugin_names_the_object_store_as_the_wal_archiver_and_drops_in_tree_backup(plugin):
    (cluster,) = plugin["Cluster"]
    assert "backup" not in cluster["spec"]
    assert cluster["spec"]["plugins"] == [{
        "name": PLUGIN, "isWALArchiver": True, "parameters": {"barmanObjectName": "postgis1"},
    }]


def test_plugin_object_store_keeps_the_in_tree_configuration_and_the_existing_key(plugin):
    (store,) = plugin["ObjectStore"]
    assert store["apiVersion"] == "barmancloud.cnpg.io/v1"
    assert store["metadata"]["name"] == "postgis1"
    assert store["spec"]["retentionPolicy"] == "30d"
    conf = store["spec"]["configuration"]
    assert conf["destinationPath"] == "gs://bucket/example"
    assert conf["googleCredentials"] == {"applicationCredentials": {"name": "example-backup-gcs", "key": "gcs.json"}}
    assert conf["wal"] == {"compression": "gzip"} and conf["data"] == {"compression": "gzip"}


def test_plugin_scheduled_backup_uses_the_plugin(plugin):
    (sb,) = plugin["ScheduledBackup"]
    assert sb["spec"]["method"] == "plugin"
    assert sb["spec"]["pluginConfiguration"] == {"name": PLUGIN}
    assert sb["spec"]["schedule"] == "0 0 3 * * 0"
    assert "immediate" not in sb["spec"]


def test_an_existing_key_renders_no_key_secret(plugin):
    names = {s["metadata"]["name"] for s in plugin.get("Secret", [])}
    assert not names & {"cnpg-backup-gcs", "cnpg-backup-s3"}


def test_immediate_asks_for_a_first_backup_at_once():
    (sb,) = render(GCS_PLUGIN + "    immediate: true\n")["ScheduledBackup"]
    assert sb["spec"]["immediate"] is True


def test_plugin_puts_the_s3_checksum_environment_on_the_sidecar_not_postgres():
    kinds = render("""postgres_db:
  backup:
    enabled: true
    method: plugin
    destinationPath: s3://bucket
    s3:
      endpointURL: https://storage.example.org
      accessKey: id
      secretKey: key
      checksums: when_required
""")
    (cluster,) = kinds["Cluster"]
    (store,) = kinds["ObjectStore"]
    assert not cluster["spec"].get("env")
    env = {e["name"]: e["value"] for e in store["spec"]["instanceSidecarConfiguration"]["env"]}
    assert env == {"AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
                   "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required"}
    assert store["spec"]["configuration"]["endpointURL"] == "https://storage.example.org"
    assert "cnpg-backup-s3" in {s["metadata"]["name"] for s in kinds["Secret"]}


def test_default_stays_in_tree_and_renders_no_object_store():
    kinds = render(GCS_IN_TREE)
    (cluster,) = kinds["Cluster"]
    (sb,) = kinds["ScheduledBackup"]
    assert "ObjectStore" not in kinds and "plugins" not in cluster["spec"]
    assert cluster["spec"]["backup"]["barmanObjectStore"]["googleCredentials"] == {
        "applicationCredentials": {"name": "cnpg-backup-gcs", "key": "credentials.json"}}
    assert sb["spec"]["method"] == "barmanObjectStore"


def test_another_method_is_refused():
    result = run(GCS_PLUGIN.replace("method: plugin", "method: volumeSnapshot"))
    assert result.returncode != 0
    assert "barmanObjectStore or plugin" in result.stderr
