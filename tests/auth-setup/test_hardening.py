"""oauth2-proxy hardening: PKCE, the accepted signing algorithms, the trusted proxies.

From v7.15, oauth2-proxy warns that with `reverse_proxy` on and no `trusted_proxy_ips`, every
caller may set X-Forwarded-*. `auth_setup.trusted_proxy_ips` names the ingress controller's
pods, and a value that is not an IPv4 address or CIDR stops the render. Restricting the
signing algorithms to RS256, the only one the realms sign with (`auth_setup.signing_algs`), is
opt-in like the trusted proxies: oauth2-proxy older than v7.15 refuses to start with either
key. PKCE (S256) is on unless an environment turns it off.

    task test:auth-setup
"""

from __future__ import annotations

import pytest

from test_allowed_groups import cfg_of
from test_admin_mfa import render


def test_pkce_s256_by_default():
    assert 'code_challenge_method = "S256"' in cfg_of()


def test_pkce_can_be_turned_off():
    assert "code_challenge_method" not in cfg_of('auth_setup:\n  code_challenge_method: ""\n')


def test_unset_the_providers_signing_algorithms():
    # Opt-in: oauth2-proxy older than v7.15 refuses to start with the key.
    assert "oidc_enabled_signing_algs" not in cfg_of()


def test_set_only_those_signing_algorithms():
    cfg = cfg_of("auth_setup:\n  signing_algs: [RS256]\n")
    assert 'oidc_enabled_signing_algs = [ "RS256" ]' in cfg


def test_unset_no_trusted_proxy_line():
    assert "trusted_proxy_ips" not in cfg_of()


def test_set_the_trusted_proxies_are_listed():
    cfg = cfg_of("auth_setup:\n  trusted_proxy_ips: [10.42.0.0/16, 192.168.1.10]\n")
    assert 'trusted_proxy_ips = [ "10.42.0.0/16", "192.168.1.10" ]' in cfg


@pytest.mark.parametrize("value", ["10.42.0.0/16", "[not-a-cidr]", "[10.42.0.0/33]", "['10.42.0/16']"])
def test_a_value_that_is_not_a_list_of_cidrs_stops_the_render(value):
    result = render("true", f"auth_setup:\n  trusted_proxy_ips: {value}\n")
    assert result.returncode != 0
    assert "auth_setup.trusted_proxy_ips" in result.stderr
