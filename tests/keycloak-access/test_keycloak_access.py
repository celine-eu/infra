"""Who reaches Keycloak, and through which door, rendered through helmfile.

- The public host serves the platform realm only: its Ingress lists `/realms/<realm>` and
  `/resources`, so `/admin` (admin console and admin REST API), `/realms/master`, any other
  realm and `/` match no rule.
- The master realm and the admin console are reached through `kubectl port-forward` on
  http://localhost:<keycloak.admin_forward_port>: KC_HOSTNAME_ADMIN says so, KC_HOSTNAME stays
  the public URL. There is no admin Ingress, unless `keycloak.admin_public` (never in prod)
  serves `/admin` and `/realms/master` on the public host from an allowlist (ingress-nginx's
  annotation, or a Traefik ipAllowList Middleware from the release keycloak-admin-allowlist,
  which the keycloak release needs); with `realms`, only those
  realms' consoles, never master's. The admin hostname and master's Frontend URL then move to
  that host.
- What administers Keycloak from inside the cluster (the policies-shell bootstrap and sync,
  provisioning) uses the Keycloak Service.
- The admin console signs in to master through master's own URL, so the policies-shell
  bootstrap sets master's Frontend URL to that same localhost URL on every start, as the
  bootstrap client, merging it into master's attributes and writing only when it differs.
- The policies-shell bootstrap is told the environment (CELINE_KEYCLOAK_ENV) and, outside dev,
  gets its master-realm client's secret through a Secret; the render refuses a non-dev
  environment without one. The admin second factor is bootstrap's alone: the realm import has
  no flow, and `keycloak.admin_mfa` becomes CELINE_KEYCLOAK_ADMIN_MFA_REQUIRED.

    task test:keycloak-access

It needs `helmfile` and `helm`, and network access the first time (the keycloakx chart is an
OCI chart). No secrets: it renders over `envs/dev/values.yaml` plus an override, under the
helmfile environment `dev` or a staging-like one. The values are placeholders
(`example.org`), never a deployment's.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
DOMAIN = "celine.test"  # envs/dev/values.yaml
REALM = "celine"
INTERNAL = "http://keycloak-keycloakx-http"
SECRET = "0123456789abcdef" * 4  # a placeholder of the required length, nothing real
SECRET_NAME = "policies-shell-bootstrap-client"


def helmfile_run(helmfile: str, args: list[str], override: str = "", env: str = "dev") -> subprocess.CompletedProcess:
    """Run helmfile with `args` on one helmfile, over the dev values, as environment `env`."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        source = (REPO / "helmfile.d" / helmfile).read_text()
        # one environment, the dev values plus the override, no secrets (not committed)
        source = re.sub(r"^environments:\n(?:  .*\n|    .*\n|      .*\n)*", "", source, flags=re.M)
        (tmp / "override.yaml").write_text(override or "{}\n")
        header = (f"environments:\n  {env}:\n    values:\n"
                  f"      - {REPO}/envs/dev/values.yaml\n      - {tmp / 'override.yaml'}\n")
        (tmp / "helmfile.yaml.gotmpl").write_text(header + source.replace("../", f"{REPO}/"))
        environ = {**os.environ, "HELM_CONFIG_HOME": str(tmp / "hc"), "HELM_CACHE_HOME": str(tmp / "hcache")}
        return subprocess.run(
            ["helmfile", "-f", str(tmp / "helmfile.yaml.gotmpl"), "-e", env, *args],
            capture_output=True, text=True, env=environ, timeout=600, check=False,
        )


def render(helmfile: str, release: str, override: str = "", env: str = "dev") -> subprocess.CompletedProcess:
    """`helmfile template` one release over the dev values, as environment `env`."""
    return helmfile_run(helmfile, ["template", "-q", "-l", f"name={release}", "--skip-tests"], override, env)


def releases_of(helmfile: str, override: str = "", env: str = "dev") -> dict[str, dict]:
    """The releases `helmfile build` resolves (name -> release: installed, needs, ...)."""
    result = helmfile_run(helmfile, ["build"], override, env)
    assert result.returncode == 0, result.stderr
    states = [d for d in yaml.safe_load_all(result.stdout) if d and "releases" in d]
    return {r["name"]: r for state in states for r in state["releases"]}


def docs_of(result: subprocess.CompletedProcess) -> list[dict]:
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def of_kind(docs: list[dict], kind: str) -> list[dict]:
    return [d for d in docs if d.get("kind") == kind]


def containers(docs: list[dict], kind: str = "Deployment") -> dict[str, dict]:
    out = {}
    for d in of_kind(docs, kind):
        spec = d["spec"]["template"]["spec"]
        for c in spec.get("initContainers", []) + spec["containers"]:
            out[c["name"]] = c
    return out


def env_of(container: dict) -> dict[str, dict]:
    return {e["name"]: e for e in container.get("env") or []}


# ---------------------------------------------------------------------------
# the public Ingress and the admin console URL (release keycloak)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def keycloak_dev() -> list[dict]:
    return docs_of(render("0020-auth.yaml.gotmpl", "keycloak"))


@pytest.fixture(scope="module")
def keycloak_staging() -> list[dict]:
    return docs_of(render("0020-auth.yaml.gotmpl", "keycloak", env="staging",
                          override="domain: example.org\nkeycloak:\n  admin_forward_port: 18443\n"))


def public_paths(docs: list[dict], host: str) -> dict[str, str]:
    ingresses = of_kind(docs, "Ingress")
    assert len(ingresses) == 1, [i["metadata"]["name"] for i in ingresses]  # no console/admin Ingress
    rules = ingresses[0]["spec"]["rules"]
    assert [r["host"] for r in rules] == [host]
    return {p["path"]: p["pathType"] for p in rules[0]["http"]["paths"]}


@pytest.mark.parametrize("which,host", [("dev", f"keycloak.{DOMAIN}"), ("staging", "keycloak.example.org")])
def test_the_public_host_serves_the_platform_realm_and_its_resources_only(which, host, keycloak_dev, keycloak_staging):
    docs = keycloak_dev if which == "dev" else keycloak_staging
    assert public_paths(docs, host) == {f"/realms/{REALM}": "Prefix", "/resources": "Prefix"}


@pytest.mark.parametrize("path", ["/", "/admin", "/admin/master/console/", "/admin/realms/celine",
                                  "/realms/master", "/realms/master/protocol/openid-connect/token",
                                  "/realms/celine2", "/metrics", "/health"])
def test_admin_master_and_everything_else_match_no_public_rule(path, keycloak_staging):
    # Kubernetes Prefix matching: whole path elements, so /realms/celine does not match /realms/celine2
    def matches(rule: str) -> bool:
        return path == rule or path.startswith(rule.rstrip("/") + "/")
    assert not any(matches(p) for p in public_paths(keycloak_staging, "keycloak.example.org")), path


@pytest.mark.parametrize("path", ["/realms/celine", "/realms/celine/protocol/openid-connect/auth",
                                  "/realms/celine/.well-known/openid-configuration", "/realms/celine/account",
                                  "/resources/abc12/login/rec/css/login.css"])
def test_what_sign_in_and_the_account_console_need_still_matches(path, keycloak_staging):
    assert any(path == p or path.startswith(p + "/") for p in public_paths(keycloak_staging, "keycloak.example.org"))


def test_more_public_realms_can_be_listed():
    docs = docs_of(render("0020-auth.yaml.gotmpl", "keycloak", override="keycloak:\n  public_realms: [celine, other]\n"))
    assert set(public_paths(docs, f"keycloak.{DOMAIN}")) == {"/realms/celine", "/realms/other", "/resources"}


def test_master_can_never_be_a_public_realm():
    result = render("0020-auth.yaml.gotmpl", "keycloak", override="keycloak:\n  public_realms: [celine, master]\n")
    assert result.returncode != 0
    assert "keycloak.public_realms must not name master" in result.stderr


def keycloak_env(docs: list[dict]) -> dict[str, dict]:
    (container,) = [c for c in containers(docs, "StatefulSet").values() if c["name"] == "keycloak"]
    return env_of(container)


def test_the_admin_console_answers_on_the_forwarded_localhost_url(keycloak_dev, keycloak_staging):
    assert keycloak_env(keycloak_dev)["KC_HOSTNAME_ADMIN"]["value"] == "http://localhost:18080"
    assert keycloak_env(keycloak_staging)["KC_HOSTNAME_ADMIN"]["value"] == "http://localhost:18443"


def test_the_public_hostname_is_unchanged(keycloak_staging):
    env = keycloak_env(keycloak_staging)
    assert env["KC_HOSTNAME"]["value"] == "https://keycloak.example.org"
    assert env["KC_HOSTNAME_STRICT"]["value"] == "false"


# ---------------------------------------------------------------------------
# response headers on the public host (release keycloak, ConfigMap from auth-setup)
# ---------------------------------------------------------------------------
# Keycloak sends its own Content-Security-Policy, X-Frame-Options and Referrer-Policy on its
# pages, and a custom-headers entry replaces a header of the same name, so the ConfigMap holds
# only what is missing: nosniff, which the controller's own answers (the 404 on `/` and every
# path outside the public rules) lack. Off where `security_headers.enabled` is false (dev).

CUSTOM_HEADERS = "nginx.ingress.kubernetes.io/custom-headers"
HEADERS_ON = "domain: example.org\nsecurity_headers:\n  enabled: true\n"


def keycloak_annotations(docs: list[dict]) -> dict[str, str]:
    (ingress,) = of_kind(docs, "Ingress")
    return ingress["metadata"].get("annotations") or {}


def headers_configmaps(docs: list[dict]) -> list[dict]:
    return [d for d in of_kind(docs, "ConfigMap") if d["metadata"]["name"] == "keycloak-security-headers"]


def test_dev_sends_no_custom_headers_on_keycloak(keycloak_dev):
    assert CUSTOM_HEADERS not in keycloak_annotations(keycloak_dev)
    assert not headers_configmaps(docs_of(render("0020-auth.yaml.gotmpl", "auth-setup")))


def test_the_keycloak_host_sends_nosniff_and_nothing_keycloak_sends_itself():
    keycloak = docs_of(render("0020-auth.yaml.gotmpl", "keycloak", env="staging", override=HEADERS_ON))
    assert keycloak_annotations(keycloak)[CUSTOM_HEADERS] == "celine-staging/keycloak-security-headers"
    setup = docs_of(render("0020-auth.yaml.gotmpl", "auth-setup", env="staging", override=HEADERS_ON))
    (configmap,) = headers_configmaps(setup)
    assert configmap["data"] == {"X-Content-Type-Options": "nosniff"}


# ---------------------------------------------------------------------------
# the policies-shell bootstrap and sync (release policies-shell)
# ---------------------------------------------------------------------------


def policies_shell(override: str = "", env: str = "dev") -> subprocess.CompletedProcess:
    return render("0050-celine-services.yaml.gotmpl", "policies-shell", override=override, env=env)


@pytest.fixture(scope="module")
def shell_dev() -> list[dict]:
    return docs_of(policies_shell())


@pytest.fixture(scope="module")
def shell_staging() -> list[dict]:
    return docs_of(policies_shell(f"policies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n", env="staging"))


def test_dev_is_told_it_is_dev_and_needs_no_bootstrap_client(shell_dev):
    for name in ("bootstrap", "shell"):
        env = env_of(containers(shell_dev)[name])
        assert env["CELINE_KEYCLOAK_ENV"]["value"] == "dev"
        assert "CELINE_KEYCLOAK_BOOTSTRAP_CLIENT_SECRET" not in env
    assert not [s for s in of_kind(shell_dev, "Secret") if s["metadata"]["name"] == SECRET_NAME]


@pytest.mark.parametrize("name", ["bootstrap", "shell"])
def test_staging_is_production_and_both_containers_get_the_client_secret_by_reference(name, shell_staging):
    env = env_of(containers(shell_staging)[name])
    assert env["CELINE_KEYCLOAK_ENV"]["value"] == "prod"
    assert env["CELINE_KEYCLOAK_BOOTSTRAP_CLIENT_SECRET"]["valueFrom"]["secretKeyRef"] == {"name": SECRET_NAME, "key": "secret"}
    # the master admin stays: the very first run creates the client with it
    assert env["CELINE_KEYCLOAK_ADMIN_USER"]["value"]
    assert env["CELINE_KEYCLOAK_ADMIN_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == "keycloak-keycloakx-keycloak-admin-secret"


def test_the_client_secret_is_in_a_secret_and_nowhere_in_the_pod_spec(shell_staging):
    (secret,) = [s for s in of_kind(shell_staging, "Secret") if s["metadata"]["name"] == SECRET_NAME]
    assert secret["stringData"] == {"secret": SECRET}
    for d in of_kind(shell_staging, "Deployment") + of_kind(shell_staging, "ConfigMap"):
        assert SECRET not in yaml.safe_dump(d)


@pytest.mark.parametrize("override", ["{}\n", "policies_shell:\n  bootstrap:\n    client_secret: too-short\n"])
def test_a_non_dev_environment_without_a_strong_client_secret_does_not_render(override):
    result = policies_shell(override, env="staging")
    assert result.returncode != 0
    assert "policies_shell.bootstrap.client_secret is required outside dev" in result.stderr


def test_policies_shell_env_overrides_the_environment_name():
    docs = docs_of(policies_shell("policies_shell:\n  env: dev\n", env="staging"))
    assert env_of(containers(docs)["bootstrap"])["CELINE_KEYCLOAK_ENV"]["value"] == "dev"
    result = policies_shell("policies_shell:\n  env: prod\n")
    assert result.returncode != 0 and "client_secret is required outside dev" in result.stderr


@pytest.mark.parametrize("which", ["dev", "staging"])
def test_bootstrap_and_sync_reach_keycloak_inside_the_cluster(which, shell_dev, shell_staging):
    docs = shell_dev if which == "dev" else shell_staging
    for name in ("bootstrap", "shell"):
        url = env_of(containers(docs)[name])["CELINE_KEYCLOAK_BASE_URL"]["value"]
        assert url == INTERNAL, (name, url)
    # the bootstrap waits on /realms/master, which only the Service serves
    script = containers(docs)["bootstrap"]["command"][-1]
    assert "CELINE_KEYCLOAK_BASE_URL" in script and "/realms/master/" in script


def test_the_internal_url_can_be_overridden():
    docs = docs_of(policies_shell("keycloak:\n  internal_url: http://keycloak.auth.svc:8080\n"))
    assert env_of(containers(docs)["shell"])["CELINE_KEYCLOAK_BASE_URL"]["value"] == "http://keycloak.auth.svc:8080"


@pytest.mark.parametrize("value,expected", [
    (None, None), ("true", "true"), ("false", "false"), ("{enabled: true}", "true"), ("{enabled: false}", "false"),
])
def test_admin_mfa_is_handed_to_bootstrap_only_when_set(value, expected):
    override = f"keycloak:\n  admin_mfa: {value}\n" if value is not None else ""
    env = env_of(containers(docs_of(policies_shell(override)))["bootstrap"])
    if expected is None:
        assert "CELINE_KEYCLOAK_ADMIN_MFA_REQUIRED" not in env
    else:
        assert env["CELINE_KEYCLOAK_ADMIN_MFA_REQUIRED"]["value"] == expected


@pytest.mark.parametrize("value", ['"yes"', "{enabled: yes-please}", "[true]"])
def test_any_other_admin_mfa_value_stops_the_render(value):
    result = policies_shell(f"keycloak:\n  admin_mfa: {value}\n")
    assert result.returncode != 0
    assert "keycloak.admin_mfa must be true, false or {enabled: true|false}" in result.stderr


# ---------------------------------------------------------------------------
# master's Frontend URL (release policies-shell, init container bootstrap)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("override,url", [("", "http://localhost:18080"),
                                          ("keycloak:\n  admin_forward_port: 18443\n", "http://localhost:18443")])
def test_master_frontend_url_derives_from_admin_forward_port_like_kc_hostname_admin(override, url):
    keycloak = keycloak_env(docs_of(render("0020-auth.yaml.gotmpl", "keycloak", override=override)))
    shell = containers(docs_of(policies_shell(override)))
    assert env_of(shell["bootstrap"])["MASTER_FRONTEND_URL"]["value"] == url
    assert keycloak["KC_HOSTNAME_ADMIN"]["value"] == url
    assert "MASTER_FRONTEND_URL" not in env_of(shell["shell"])


def test_staging_sets_master_frontend_url_as_the_bootstrap_client_and_stores_the_result():
    override = f"keycloak:\n  admin_forward_port: 18443\npolicies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n"
    docs = docs_of(policies_shell(override, env="staging"))
    shell = containers(docs)
    env = env_of(shell["bootstrap"])
    assert env["MASTER_FRONTEND_URL"]["value"] == "http://localhost:18443"
    assert env["CELINE_KEYCLOAK_BOOTSTRAP_CLIENT_SECRET"]["valueFrom"]["secretKeyRef"]["name"] == SECRET_NAME
    assert "frontend-url.txt" in shell["bootstrap-record"]["command"][-1]
    for d in of_kind(docs, "Deployment"):
        assert SECRET not in yaml.safe_dump(d)


def bootstrap_script(docs: list[dict]) -> str:
    return containers(docs)["bootstrap"]["command"][-1]


def frontend_url_step(docs: list[dict]) -> str:
    """The Python the bootstrap script feeds to `python -` for master's Frontend URL."""
    match = re.search(r"<<'PY'[^\n]*\n(.*?)\nPY\n", bootstrap_script(docs), flags=re.S)
    assert match, "no frontendUrl step in the bootstrap script"
    return match.group(1)


def test_the_bootstrap_script_is_valid_sh(shell_dev):
    result = subprocess.run(["sh", "-n"], input=bootstrap_script(shell_dev), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


class FakeMaster:
    """Master as the step sees it: token, realm read/write, discovery. Records every call."""

    PUBLIC_ISSUER = "https://keycloak.example.org/realms/master"

    def stale(self) -> bool:
        """True while a read must still see the map from before the last write."""
        if self.stale_left > 0:
            self.stale_left -= 1
            return True
        return time.monotonic() < self.stale_until

    def __init__(self, attributes: dict, secret: str, stale_reads: int = 0, stale_for: float = 0.0,
                 realms: dict | None = None):
        self.attributes = dict(attributes)
        # realms other than master (name -> attributes), read and written as master is,
        # without staleness; their issuer follows their own frontendUrl, as Keycloak's does
        self.realms = {k: dict(v) for k, v in (realms or {}).items()}
        self.secret = secret
        # realm reads right after a write that still return the map from before it, as prod's
        # Keycloak 26.7.3 did once on 2026-10-19 (the next run found the value set)
        self.stale_reads = stale_reads
        self.stale_left = 0
        # the same, for a time rather than a number of reads: staging's Keycloak 26.8.1 on
        # 2026-11-24 still returned the old map after ten reads a second apart, and the realm's
        # issuer with it (the pod started a few minutes later found both set)
        self.stale_for = stale_for
        self.stale_until = 0.0
        self.before_write: dict = {}
        self.calls: list[tuple[str, str, object]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status: int, body: object = None):
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def authorized(self) -> bool:
                return self.headers.get("Authorization") == "Bearer t0ken"

            def body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_POST(self):
                form = self.body().decode()
                fake.calls.append(("POST", self.path, form))
                if self.path == "/realms/master/protocol/openid-connect/token" and f"client_secret={fake.secret}" in form:
                    self.reply(200, {"access_token": "t0ken"})
                else:
                    self.reply(401, {"error": "unauthorized_client"})

            def do_GET(self):
                fake.calls.append(("GET", self.path, None))
                if self.path == "/realms/master/.well-known/openid-configuration":
                    seen = fake.before_write if time.monotonic() < fake.stale_until else fake.attributes
                    front = seen.get("frontendUrl")
                    self.reply(200, {"issuer": f"{front}/realms/master" if front else fake.PUBLIC_ISSUER})
                elif self.path == "/admin/realms/master" and self.authorized():
                    seen = fake.before_write if fake.stale() else fake.attributes
                    self.reply(200, {"realm": "master", "attributes": dict(seen)})
                elif self.path.startswith("/admin/realms/") and self.authorized() \
                        and self.path[len("/admin/realms/"):] in fake.realms:
                    name = self.path[len("/admin/realms/"):]
                    self.reply(200, {"realm": name, "attributes": dict(fake.realms[name])})
                elif self.path.startswith("/realms/") and self.path.endswith("/.well-known/openid-configuration") \
                        and self.path.split("/")[2] in fake.realms:
                    name = self.path.split("/")[2]
                    front = fake.realms[name].get("frontendUrl")
                    self.reply(200, {"issuer": f"{front or 'https://keycloak.example.org'}/realms/{name}"})
                else:
                    self.reply(403)

            def do_PUT(self):
                rep = json.loads(self.body())
                fake.calls.append(("PUT", self.path, rep))
                if self.path == "/admin/realms/master" and self.authorized():
                    fake.before_write = dict(fake.attributes)
                    fake.stale_left = fake.stale_reads
                    fake.stale_until = time.monotonic() + fake.stale_for
                    fake.attributes = rep["attributes"]  # Keycloak replaces the map whole
                    self.reply(204)
                elif self.path.startswith("/admin/realms/") and self.authorized() \
                        and self.path[len("/admin/realms/"):] in fake.realms:
                    fake.realms[self.path[len("/admin/realms/"):]] = rep["attributes"]
                    self.reply(204)
                else:
                    self.reply(403)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def run(self, step: str, url: str, secret: str, **extra: str) -> subprocess.CompletedProcess:
        env = {"PATH": os.environ.get("PATH", ""), "CELINE_KEYCLOAK_BASE_URL": self.url}
        if url:
            env["MASTER_FRONTEND_URL"] = url
        env.update(extra)
        if secret:
            env["CELINE_KEYCLOAK_BOOTSTRAP_CLIENT_SECRET"] = secret
        return subprocess.run([sys.executable, "-"], input=step, capture_output=True, text=True, env=env, timeout=60)

    def puts(self) -> list:
        return [c for c in self.calls if c[0] == "PUT"]


@pytest.fixture
def fake_master():
    masters = []

    def make(attributes: dict, secret: str = SECRET, stale_reads: int = 0, stale_for: float = 0.0,
             realms: dict | None = None) -> FakeMaster:
        masters.append(FakeMaster(attributes, secret, stale_reads, stale_for, realms))
        return masters[-1]

    yield make
    for m in masters:
        m.server.shutdown()


def test_the_step_sets_frontend_url_and_keeps_masters_other_attributes(shell_dev, fake_master):
    master = fake_master({"cibaInterval": "5", "frontendUrl": "https://keycloak.example.org"})
    result = master.run(frontend_url_step(shell_dev), "http://localhost:18080", SECRET)
    assert result.returncode == 0, result.stdout + result.stderr
    assert master.attributes == {"cibaInterval": "5", "frontendUrl": "http://localhost:18080"}
    assert "https://keycloak.example.org -> http://localhost:18080" in result.stdout
    assert SECRET not in result.stdout + result.stderr and "t0ken" not in result.stdout + result.stderr
    # signed in as the bootstrap client, never as the master admin user
    (token,) = [c for c in master.calls if c[0] == "POST"]
    assert "grant_type=client_credentials" in token[2] and "client_id=svc-celine-policies-bootstrap" in token[2]
    assert "password" not in token[2]


def test_the_step_writes_nothing_when_frontend_url_is_already_right(shell_dev, fake_master):
    master = fake_master({"frontendUrl": "http://localhost:18080"})
    result = master.run(frontend_url_step(shell_dev), "http://localhost:18080", SECRET)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no change" in result.stdout and master.puts() == []


def test_a_write_read_back_stale_a_few_times_still_passes(shell_dev, fake_master):
    master = fake_master({"frontendUrl": "https://keycloak.example.org"}, stale_reads=2)
    result = master.run(frontend_url_step(shell_dev), "http://localhost:18080", SECRET)
    assert result.returncode == 0, result.stdout + result.stderr
    assert master.attributes["frontendUrl"] == "http://localhost:18080"
    assert len(master.puts()) == 1


# The read-back waits for a time, not a number of reads: the window and the pause are the
# step's own defaults in the pod, shortened here through the environment.
FAST = {"MASTER_FRONTEND_URL_SETTLE_SECONDS": "3", "MASTER_FRONTEND_URL_SETTLE_PAUSE": "0.1"}


def test_a_write_and_issuer_stale_for_longer_than_ten_reads_still_pass(shell_dev, fake_master):
    # staging, Keycloak 26.8.1, 2026-11-24: still stale after ten reads a second apart
    master = fake_master({"frontendUrl": "https://keycloak.example.org"}, stale_for=1.5)
    result = master.run(frontend_url_step(shell_dev), "http://localhost:18080", SECRET, **FAST)
    assert result.returncode == 0, result.stdout + result.stderr
    reads = [c for c in master.calls if c == ("GET", "/admin/realms/master", None)]
    assert len(reads) > 11 and len(master.puts()) == 1
    assert "-> http://localhost:18080" in result.stdout


def test_a_write_that_never_takes_still_fails_within_the_window(shell_dev, fake_master):
    master = fake_master({"frontendUrl": "https://keycloak.example.org"}, stale_for=3600)
    started = time.monotonic()
    result = master.run(frontend_url_step(shell_dev), "http://localhost:18080", SECRET,
                        MASTER_FRONTEND_URL_SETTLE_SECONDS="1", MASTER_FRONTEND_URL_SETTLE_PAUSE="0.1")
    assert result.returncode == 1 and "did not take" in result.stdout
    assert "within 1s" in result.stdout
    assert time.monotonic() - started < 10  # bounded by the window, not by the fake


def test_the_step_waits_two_minutes_by_default(shell_dev):
    # long enough for what staging measured (over 10 s), short enough for an init container
    step = frontend_url_step(shell_dev)
    assert re.search(r'"MASTER_FRONTEND_URL_SETTLE_SECONDS",\s*"120"', step)
    assert re.search(r'"MASTER_FRONTEND_URL_SETTLE_PAUSE",\s*"3"', step)


def test_without_the_bootstrap_client_secret_master_is_left_alone(shell_dev, fake_master):
    master = fake_master({})
    result = master.run(frontend_url_step(shell_dev), "http://localhost:18080", "")
    assert result.returncode == 0 and "left alone" in result.stdout
    assert master.calls == []


def test_a_rejected_client_fails_the_step_without_printing_the_secret(shell_dev, fake_master):
    secret = "f" * 64  # not the secret the fake master holds
    master = fake_master({})
    result = master.run(frontend_url_step(shell_dev), "http://localhost:18080", secret)
    assert result.returncode == 1 and "HTTP 401" in result.stdout
    assert secret not in result.stdout + result.stderr and master.puts() == []


# ---------------------------------------------------------------------------
# the shell's own realm's Frontend URL (keycloak.realm_frontend_url), and master's override
# ---------------------------------------------------------------------------
# A realm served on another host than KC_HOSTNAME (keycloak.internal_ingress) takes its issuer
# from its own frontendUrl. The same step converges it, as the bootstrap client, for the
# shell's realm only. Master's URL can be named outright (keycloak.master_frontend_url), so a
# shell whose realm moved keeps writing the value the instance's other shells write.

INTERNAL_URL = "https://auth.internal.test"
WAREHOUSE = "celine-warehouse"


def test_no_realm_frontend_url_by_default(shell_dev):
    assert "REALM_FRONTEND_URL" not in env_of(containers(shell_dev)["bootstrap"])


def test_realm_frontend_url_reaches_the_bootstrap_init_only():
    override = (f"keycloak:\n  realm: {WAREHOUSE}\n  realm_frontend_url: {INTERNAL_URL}/\n"
                f"policies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n")
    shell = containers(docs_of(policies_shell(override, env="staging")))
    env = env_of(shell["bootstrap"])
    assert env["REALM_FRONTEND_URL"]["value"] == INTERNAL_URL
    assert env["CELINE_KEYCLOAK_REALM"]["value"] == WAREHOUSE
    assert "REALM_FRONTEND_URL" not in env_of(shell["shell"])


@pytest.mark.parametrize("extra", ["", "  admin_public:\n    enabled: true\n    allow_source_ranges: [192.168.1.47/32]\n"])
def test_master_frontend_url_can_be_named_outright(extra):
    override = (f"domain: example.org\nkeycloak:\n  master_frontend_url: https://auth.public.test\n{extra}"
                f"policies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n")
    shell = containers(docs_of(policies_shell(override, env="staging")))
    assert env_of(shell["bootstrap"])["MASTER_FRONTEND_URL"]["value"] == "https://auth.public.test"


def test_the_step_sets_the_realms_frontend_url_and_leaves_master_alone(shell_dev, fake_master):
    master = fake_master({"frontendUrl": "https://keycloak.example.org"}, realms={WAREHOUSE: {"x": "1"}})
    result = master.run(frontend_url_step(shell_dev), "", SECRET,
                        REALM_FRONTEND_URL=INTERNAL_URL, CELINE_KEYCLOAK_REALM=WAREHOUSE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert master.realms[WAREHOUSE] == {"x": "1", "frontendUrl": INTERNAL_URL}
    assert master.attributes == {"frontendUrl": "https://keycloak.example.org"}
    assert [c[1] for c in master.puts()] == [f"/admin/realms/{WAREHOUSE}"]
    assert f"{WAREHOUSE} frontendUrl: <unset> -> {INTERNAL_URL}" in result.stdout


def test_the_step_converges_master_and_the_realm_together(shell_dev, fake_master):
    master = fake_master({}, realms={WAREHOUSE: {"frontendUrl": INTERNAL_URL}})
    result = master.run(frontend_url_step(shell_dev), "https://auth.public.test", SECRET,
                        REALM_FRONTEND_URL=INTERNAL_URL, CELINE_KEYCLOAK_REALM=WAREHOUSE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert master.attributes == {"frontendUrl": "https://auth.public.test"}
    assert f"{WAREHOUSE} frontendUrl: {INTERNAL_URL}, no change" in result.stdout
    assert [c[1] for c in master.puts()] == ["/admin/realms/master"]


def test_the_realm_step_never_names_master(shell_dev, fake_master):
    master = fake_master({})
    result = master.run(frontend_url_step(shell_dev), "", SECRET,
                        REALM_FRONTEND_URL=INTERNAL_URL, CELINE_KEYCLOAK_REALM="master")
    assert result.returncode == 1 and "master" in result.stdout
    assert master.puts() == []


def test_the_bootstrap_script_runs_the_step_for_a_realm_url_alone():
    override = (f"keycloak:\n  realm: {WAREHOUSE}\n  realm_frontend_url: {INTERNAL_URL}\n"
                f"policies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n")
    script = bootstrap_script(docs_of(policies_shell(override, env="staging")))
    assert '[ -n "$REALM_FRONTEND_URL" ]' in script


# ---------------------------------------------------------------------------
# provisioning, the other in-cluster administrator
# ---------------------------------------------------------------------------


def test_provisioning_reaches_keycloak_inside_the_cluster():
    docs = docs_of(render("0050-celine-services.yaml.gotmpl", "provisioning"))
    (container,) = containers(docs).values()
    assert env_of(container)["CELINE_KEYCLOAK_BASE_URL"]["value"] == INTERNAL


def test_nothing_else_administers_keycloak_through_the_public_host():
    # every CELINE_KEYCLOAK_BASE_URL / keycloak.baseUrl in the environment defaults
    hits = []
    for path in (REPO / "defaults").rglob("*.gotmpl"):
        text = path.read_text()
        for m in re.finditer(r"(CELINE_KEYCLOAK_BASE_URL[^\n]*\n[^\n]*|baseUrl:[^\n]*)", text):
            if "keycloak." in m.group(0) and "https://keycloak." in m.group(0):
                hits.append(f"{path.relative_to(REPO)}: {m.group(0)!r}")
    assert hits == []


# ---------------------------------------------------------------------------
# the admin console on the public host, outside prod (keycloak.admin_public)
# ---------------------------------------------------------------------------
# A browser impersonation must start on the host whose cookies the webapp sees, so an
# environment other than prod may serve `/admin` and `/realms/master` on keycloak.<domain>,
# from an allowlist only. The admin hostname, and master's Frontend URL with it, then move to
# the public host: the port-forward stops serving the console. Prod never renders it.

ALLOWED = "192.168.1.47/32"
ADMIN_PUBLIC = f"keycloak:\n  admin_public:\n    enabled: true\n    allow_source_ranges: [{ALLOWED}]\n"
PUBLIC_INGRESS = "keycloak-keycloakx"
CONSOLE_INGRESS = "keycloak-keycloakx-console"
WHITELIST = "nginx.ingress.kubernetes.io/whitelist-source-range"


def ingress_named(docs: list[dict], name: str) -> dict | None:
    found = [i for i in of_kind(docs, "Ingress") if i["metadata"]["name"] == name]
    assert len(found) <= 1
    return found[0] if found else None


def paths_of(ingress: dict) -> dict[str, str]:
    (rule,) = ingress["spec"]["rules"]
    return {p["path"]: p["pathType"] for p in rule["http"]["paths"]}


@pytest.fixture(scope="module")
def keycloak_admin_public() -> list[dict]:
    return docs_of(render("0020-auth.yaml.gotmpl", "keycloak", env="staging",
                          override="domain: example.org\n" + ADMIN_PUBLIC))


def test_by_default_there_is_no_console_ingress(keycloak_dev, keycloak_staging):
    for docs in (keycloak_dev, keycloak_staging):
        assert ingress_named(docs, CONSOLE_INGRESS) is None


def test_the_console_ingress_serves_admin_and_master_on_the_public_host_from_the_allowlist(keycloak_admin_public):
    console = ingress_named(keycloak_admin_public, CONSOLE_INGRESS)
    assert console is not None
    assert [r["host"] for r in console["spec"]["rules"]] == ["keycloak.example.org"]
    assert paths_of(console) == {"/admin": "Prefix", "/realms/master": "Prefix"}
    assert console["metadata"]["annotations"][WHITELIST] == ALLOWED
    assert console["spec"]["ingressClassName"] == "nginx"
    assert console["spec"]["tls"] == [{"hosts": ["keycloak.example.org"], "secretName": "keycloak-tls"}]


def test_several_ranges_are_joined_with_commas():
    override = ("domain: example.org\nkeycloak:\n  admin_public:\n    enabled: true\n"
                "    allow_source_ranges: [192.168.1.47/32, 10.252.1.0/24]\n")
    console = ingress_named(docs_of(render("0020-auth.yaml.gotmpl", "keycloak", env="staging", override=override)),
                            CONSOLE_INGRESS)
    assert console["metadata"]["annotations"][WHITELIST] == "192.168.1.47/32,10.252.1.0/24"


def test_the_public_realms_ingress_is_unchanged(keycloak_admin_public):
    public = ingress_named(keycloak_admin_public, PUBLIC_INGRESS)
    assert paths_of(public) == {f"/realms/{REALM}": "Prefix", "/resources": "Prefix"}
    assert WHITELIST not in (public["metadata"].get("annotations") or {})


def test_the_admin_hostname_follows_the_flag(keycloak_admin_public):
    env = keycloak_env(keycloak_admin_public)
    assert env["KC_HOSTNAME_ADMIN"]["value"] == "https://keycloak.example.org"
    assert env["KC_HOSTNAME"]["value"] == "https://keycloak.example.org"


def test_masters_frontend_url_follows_the_flag_too():
    override = f"domain: example.org\n{ADMIN_PUBLIC}policies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n"
    shell = containers(docs_of(policies_shell(override, env="staging")))
    assert env_of(shell["bootstrap"])["MASTER_FRONTEND_URL"]["value"] == "https://keycloak.example.org"


@pytest.mark.parametrize("release,helmfile", [("keycloak", "0020-auth.yaml.gotmpl"),
                                              ("policies-shell", "0050-celine-services.yaml.gotmpl")])
@pytest.mark.parametrize("env,extra", [("prod", ""), ("staging", "celine_env: prod\n")])
def test_prod_never_renders_the_admin_console_on_the_public_host(release, helmfile, env, extra):
    override = f"domain: example.org\n{extra}{ADMIN_PUBLIC}policies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n"
    result = render(helmfile, release, override=override, env=env)
    assert result.returncode != 0
    assert "keycloak.admin_public is never enabled in prod" in result.stderr


@pytest.mark.parametrize("ranges", ["", "    allow_source_ranges: []\n", "    allow_source_ranges: 192.168.1.47/32\n",
                                    "    allow_source_ranges: [0.0.0.0/0]\n", "    allow_source_ranges: ['::/0']\n",
                                    "    allow_source_ranges: [192.168.1.47]\n", "    allow_source_ranges: [not-a-range]\n"])
def test_the_allowlist_is_required_and_never_everyone(ranges):
    override = f"domain: example.org\nkeycloak:\n  admin_public:\n    enabled: true\n{ranges}"
    result = render("0020-auth.yaml.gotmpl", "keycloak", env="staging", override=override)
    assert result.returncode != 0
    assert "keycloak.admin_public.allow_source_ranges" in result.stderr


def test_only_ingress_nginx_enforces_the_allowlist():
    # the annotation means nothing to another controller: the console would be open to all
    override = "domain: example.org\ningress_controller:\n  class: traefik\n" + ADMIN_PUBLIC
    result = render("0020-auth.yaml.gotmpl", "keycloak", env="staging", override=override)
    assert result.returncode != 0
    assert "keycloak.admin_public needs ingress-nginx" in result.stderr


def test_the_admin_second_factor_cannot_be_off_with_a_public_console():
    override = (f"domain: example.org\n{ADMIN_PUBLIC}  admin_mfa: false\n"
                f"policies_shell:\n  bootstrap:\n    client_secret: {SECRET}\n")
    result = policies_shell(override, env="staging")
    assert result.returncode != 0
    assert "keycloak.admin_public needs keycloak.admin_mfa" in result.stderr


def test_the_nginx_console_ingress_carries_exactly_todays_annotations(keycloak_admin_public):
    # the Traefik flavor and the realm list must leave the ingress-nginx render as it was
    console = ingress_named(keycloak_admin_public, CONSOLE_INGRESS)
    assert console["metadata"]["annotations"] == {WHITELIST: ALLOWED,
                                                  "nginx.ingress.kubernetes.io/proxy-buffer-size": "128k"}
    assert not of_kind(keycloak_admin_public, "Middleware")


# ---------------------------------------------------------------------------
# the same console behind Traefik (ingress_controller.annotations: traefik)
# ---------------------------------------------------------------------------
# Traefik ignores ingress-nginx's whitelist annotation, so there the allowlist is a Traefik
# Middleware (`ipAllowList`) bound to the console Ingress with `router.middlewares`. The
# keycloakx chart renders no extra manifests, so the Middleware is the release
# keycloak-admin-allowlist's, installed only with keycloak, admin_public and Traefik, and the
# release keycloak `needs` it then. Not auth-setup's: the environment that runs the shared
# Keycloak (identity) installs keycloak alone, without auth-setup.

TRAEFIK = ("ingress_controller:\n  class: traefik\n  annotations: traefik\n"
           "  entrypoint: websecure\n  tls_options: celine-tls\n")
MIDDLEWARE = "keycloak-admin-allowlist"
ALLOWLIST_RELEASE = "keycloak-admin-allowlist"
MIDDLEWARES = "traefik.ingress.kubernetes.io/router.middlewares"
ENTRYPOINTS = "traefik.ingress.kubernetes.io/router.entrypoints"
TLS_OPTIONS = "traefik.ingress.kubernetes.io/router.tls.options"


def traefik_render(release: str, extra: str = ADMIN_PUBLIC, env: str = "staging") -> subprocess.CompletedProcess:
    return render("0020-auth.yaml.gotmpl", release, env=env, override="domain: example.org\n" + TRAEFIK + extra)


@pytest.fixture(scope="module")
def keycloak_traefik_admin_public() -> list[dict]:
    return docs_of(traefik_render("keycloak"))


def allowlist_middlewares(docs: list[dict]) -> list[dict]:
    return [d for d in of_kind(docs, "Middleware") if d["metadata"]["name"] == MIDDLEWARE]


def test_traefik_console_ingress_is_bound_to_the_allowlist_middleware(keycloak_traefik_admin_public):
    console = ingress_named(keycloak_traefik_admin_public, CONSOLE_INGRESS)
    assert console is not None
    assert console["spec"]["ingressClassName"] == "traefik"
    assert [r["host"] for r in console["spec"]["rules"]] == ["keycloak.example.org"]
    assert paths_of(console) == {"/admin": "Prefix", "/realms/master": "Prefix"}
    assert console["spec"]["tls"] == [{"hosts": ["keycloak.example.org"], "secretName": "keycloak-tls"}]
    annotations = console["metadata"]["annotations"]
    assert annotations[MIDDLEWARES] == f"celine-staging-{MIDDLEWARE}@kubernetescrd"
    assert not [k for k in annotations if k.startswith("nginx.ingress.kubernetes.io/")]


def test_traefik_console_ingress_uses_the_public_ingresss_entrypoint_and_tls_options(keycloak_traefik_admin_public):
    public = ingress_named(keycloak_traefik_admin_public, PUBLIC_INGRESS)["metadata"]["annotations"]
    console = ingress_named(keycloak_traefik_admin_public, CONSOLE_INGRESS)["metadata"]["annotations"]
    assert console[ENTRYPOINTS] == public[ENTRYPOINTS] == "websecure"
    assert console[TLS_OPTIONS] == public[TLS_OPTIONS] == "celine-staging-celine-tls@kubernetescrd"
    assert MIDDLEWARES not in public  # the realms' Ingress stays open to everyone


def test_traefik_middleware_admits_exactly_the_allowlist():
    extra = ("keycloak:\n  admin_public:\n    enabled: true\n"
             "    allow_source_ranges: [192.168.1.47/32, 10.252.1.0/24]\n")
    docs = docs_of(traefik_render(ALLOWLIST_RELEASE, extra))
    (middleware,) = allowlist_middlewares(docs)
    assert len(docs) == 1  # the Middleware and nothing else
    assert middleware["apiVersion"] == "traefik.io/v1alpha1"
    assert middleware["spec"] == {"ipAllowList": {"sourceRange": ["192.168.1.47/32", "10.252.1.0/24"]}}
    labels = middleware["metadata"]["labels"]
    assert labels["app.kubernetes.io/name"] == "keycloak-admin-allowlist"
    assert labels["app.kubernetes.io/instance"] == ALLOWLIST_RELEASE
    assert labels["app.kubernetes.io/managed-by"] == "Helm"
    assert labels["helm.sh/chart"].startswith("keycloak-admin-allowlist-")


# When the release is installed: keycloak, admin_public and Traefik annotations, all three.
OFF_CASES = {
    "traefik, admin_public unset": "domain: example.org\n" + TRAEFIK,
    "traefik, admin_public off": ("domain: example.org\n" + TRAEFIK + "keycloak:\n  admin_public:\n"
                                  f"    enabled: false\n    allow_source_ranges: [{ALLOWED}]\n"),
    "nginx, admin_public on": "domain: example.org\n" + ADMIN_PUBLIC,
    "traefik class, nginx annotations": ("domain: example.org\ningress_controller:\n  class: traefik\n"
                                         "  annotations: nginx\n" + ADMIN_PUBLIC),
    "keycloak elsewhere": "domain: example.org\n" + TRAEFIK + ADMIN_PUBLIC + "  enabled: false\n",
}


def test_the_allowlist_release_is_installed_with_keycloak_admin_public_and_traefik():
    found = releases_of("0020-auth.yaml.gotmpl", "domain: example.org\n" + TRAEFIK + ADMIN_PUBLIC, env="staging")
    assert found[ALLOWLIST_RELEASE].get("installed", True) is True
    assert found[ALLOWLIST_RELEASE]["chart"].endswith("/charts/keycloak-admin-allowlist")
    assert found[ALLOWLIST_RELEASE]["labels"]["group"] == "auth"


def test_the_keycloak_release_needs_the_allowlist_release_when_it_is_installed():
    found = releases_of("0020-auth.yaml.gotmpl", "domain: example.org\n" + TRAEFIK + ADMIN_PUBLIC, env="staging")
    assert f"celine-staging/{ALLOWLIST_RELEASE}" in found["keycloak"]["needs"]
    # the allowlist release needs nothing: identity installs it and keycloak alone
    assert not found[ALLOWLIST_RELEASE].get("needs")


@pytest.mark.parametrize("case", list(OFF_CASES))
def test_otherwise_the_allowlist_release_is_not_installed_and_not_needed(case):
    found = releases_of("0020-auth.yaml.gotmpl", OFF_CASES[case], env="staging")
    assert found[ALLOWLIST_RELEASE]["installed"] is False, case
    assert f"celine-staging/{ALLOWLIST_RELEASE}" not in found["keycloak"].get("needs", []), case


def test_traefik_without_admin_public_has_no_console_ingress():
    for case in ("traefik, admin_public unset", "traefik, admin_public off"):
        docs = docs_of(render("0020-auth.yaml.gotmpl", "keycloak", env="staging", override=OFF_CASES[case]))
        assert ingress_named(docs, CONSOLE_INGRESS) is None, case


@pytest.mark.parametrize("case", ["traefik, admin_public on", *OFF_CASES])
def test_auth_setup_never_renders_the_middleware(case):
    override = OFF_CASES.get(case, "domain: example.org\n" + TRAEFIK + ADMIN_PUBLIC)
    # auth-setup has Traefik Middlewares of its own (oauth2-proxy); never the allowlist
    assert not allowlist_middlewares(docs_of(render("0020-auth.yaml.gotmpl", "auth-setup", env="staging",
                                                    override=override))), case


@pytest.mark.parametrize("release", ["keycloak", ALLOWLIST_RELEASE])
@pytest.mark.parametrize("env,extra", [("prod", ""), ("staging", "celine_env: prod\n"), ("staging", "celine_env: ' Prod'\n")])
def test_traefik_prod_never_renders_the_admin_console_on_the_public_host(release, env, extra):
    result = traefik_render(release, extra + ADMIN_PUBLIC, env=env)
    assert result.returncode != 0
    assert "keycloak.admin_public is never enabled in prod" in result.stderr


@pytest.mark.parametrize("release", ["keycloak", ALLOWLIST_RELEASE])
@pytest.mark.parametrize("ranges", ["", "    allow_source_ranges: []\n", "    allow_source_ranges: [0.0.0.0/0]\n",
                                    "    allow_source_ranges: ['::/0']\n", "    allow_source_ranges: [10.0.0.0/8, 0.0.0.0/0]\n",
                                    "    allow_source_ranges: 192.168.1.47/32\n"])
def test_traefik_allowlist_is_required_and_never_everyone(release, ranges):
    result = traefik_render(release, f"keycloak:\n  admin_public:\n    enabled: true\n{ranges}")
    assert result.returncode != 0
    assert "keycloak.admin_public.allow_source_ranges" in result.stderr


@pytest.mark.parametrize("release", ["keycloak", ALLOWLIST_RELEASE])
@pytest.mark.parametrize("ranges", ["    allow_source_ranges: [192.168.1.47]\n", "    allow_source_ranges: [not-a-range]\n"])
def test_traefik_allowlist_entries_are_cidrs(release, ranges):
    result = traefik_render(release, f"keycloak:\n  admin_public:\n    enabled: true\n{ranges}")
    assert result.returncode != 0
    assert "keycloak.admin_public.allow_source_ranges" in result.stderr


# ---------------------------------------------------------------------------
# named realms' consoles only (keycloak.admin_public.realms), never master's
# ---------------------------------------------------------------------------
# With `realms`, the public host serves each listed realm's console and its admin REST API,
# plus the few shared admin endpoints a realm console calls, and nothing of master's. The
# shared list was measured on Keycloak 26.8.1 (2026-11-24): /admin/serverinfo only.

REALMS = ADMIN_PUBLIC + "    realms: [celine-staging]\n"
REALM_PATHS = {
    "/admin/celine-staging/": "Prefix",        # the realm console
    "/admin/realms/celine-staging": "Exact",   # the realm, through the admin REST API
    "/admin/realms/celine-staging/": "Prefix", # everything under it
    "/admin/serverinfo": "Exact",              # shared (measured)
}


@pytest.fixture(scope="module", params=["nginx", "traefik"])
def realm_console(request) -> list[dict]:
    if request.param == "traefik":
        return docs_of(traefik_render("keycloak", REALMS))
    return docs_of(render("0020-auth.yaml.gotmpl", "keycloak", env="staging", override="domain: example.org\n" + REALMS))


def test_with_realms_only_their_consoles_and_the_shared_endpoints_are_routed(realm_console):
    assert paths_of(ingress_named(realm_console, CONSOLE_INGRESS)) == REALM_PATHS


def routed(path: str, paths: dict[str, str]) -> bool:
    """Whether a path reaches Keycloak, under either controller's reading of Prefix: whole
    segments (Kubernetes, ingress-nginx) or a plain string prefix (Traefik's PathPrefix)."""
    for rule, kind in paths.items():
        if kind == "Exact" and path == rule:
            return True
        if kind == "Prefix" and (path == rule or path.startswith(rule)
                                 or path.startswith(rule.rstrip("/") + "/") or path == rule.rstrip("/")):
            return True
    return False


@pytest.mark.parametrize("path", ["/admin", "/admin/", "/admin/master/console/", "/admin/master/console/#/master",
                                  "/admin/realms/master", "/admin/realms/master/users",
                                  "/realms/master", "/realms/master/protocol/openid-connect/token",
                                  "/admin/celine-preprod/console/", "/admin/realms/celine-preprod/users",
                                  "/admin/celine-warehouse/console/", "/admin/realms/celine-staging2/users",
                                  "/admin/realms", "/admin/serverinfo/x"])
def test_with_realms_master_and_other_realms_are_never_routed(path, realm_console):
    console = ingress_named(realm_console, CONSOLE_INGRESS)
    assert not routed(path, paths_of(console)), path
    public = ingress_named(realm_console, PUBLIC_INGRESS)
    assert not any(p.startswith("/realms/master") or p.startswith("/admin") for p in paths_of(public))


@pytest.mark.parametrize("path", ["/admin/celine-staging/console/", "/admin/realms/celine-staging",
                                  "/admin/realms/celine-staging/users", "/admin/serverinfo"])
def test_with_realms_the_realm_console_is_routed(path, realm_console):
    assert routed(path, paths_of(ingress_named(realm_console, CONSOLE_INGRESS))), path


@pytest.mark.parametrize("realms", ["[master]", "[celine-staging, master]"])
def test_master_is_never_a_public_console_realm(realms):
    result = traefik_render("keycloak", ADMIN_PUBLIC + f"    realms: {realms}\n")
    assert result.returncode != 0
    assert "keycloak.admin_public.realms must not name master" in result.stderr


@pytest.mark.parametrize("realms", ["[]", "celine-staging", "['']"])
def test_realms_is_a_non_empty_list_of_names(realms):
    result = traefik_render("keycloak", ADMIN_PUBLIC + f"    realms: {realms}\n")
    assert result.returncode != 0
    assert "keycloak.admin_public.realms" in result.stderr



# ---------------------------------------------------------------------------
# user event metrics (keycloak.user_event_metrics), off unless asked
# ---------------------------------------------------------------------------


def keycloak_command(docs: list[dict]) -> list[str]:
    return containers(docs, "StatefulSet")["keycloak"]["command"]


def test_user_event_metrics_are_off_unless_asked(keycloak_dev):
    assert not [a for a in keycloak_command(keycloak_dev) if "event-metrics" in a or "--features" in a]


def test_user_event_metrics_switch_turns_on_the_feature_and_its_options():
    docs = docs_of(render("0020-auth.yaml.gotmpl", "keycloak", override=(
        "keycloak:\n  user_event_metrics:\n    enabled: true\n"
        "    tags: [realm, clientId]\n    events: [login, login_error]\n")))
    command = keycloak_command(docs)
    assert "--features=user-event-metrics" in command
    assert "--event-metrics-user-enabled=true" in command
    assert "--event-metrics-user-tags=realm,clientId" in command
    assert "--event-metrics-user-events=login,login_error" in command
    # before the realm import, after `start`
    assert command.index("start") < command.index("--event-metrics-user-enabled=true")


@pytest.mark.parametrize("setting", [
    "    enabled: true\n",                       # neither tags nor events
    "    enabled: true\n    tags: [realm]\n",    # tags only
    "    enabled: false\n",
])
def test_user_event_metrics_renders_with_any_subset_of_its_keys(setting):
    docs = docs_of(render("0020-auth.yaml.gotmpl", "keycloak", override="keycloak:\n  user_event_metrics:\n" + setting))
    command = keycloak_command(docs)
    assert ("--event-metrics-user-enabled=true" in command) == ("true" in setting)
    assert not [a for a in command if a.startswith("--event-metrics-user-events")]
