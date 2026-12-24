"""Photon 2.0 setup end to end against an in-process Photon API (see conftest.py).

Setup must reuse project credentials that Photon still accepts without any browser sign-in,
replace a refused key (revoking the old one), provision a new project for a first run, save a new
key only once the line is assigned, and never report routing live before the operator has texted
their shared line.
"""
from __future__ import annotations

import argparse

import pytest

from hermes_cli.config import get_env_value, save_env_value
from plugins.platforms.photon import auth as spectrum_auth
from plugins.platforms.photon.v2 import auth as photon_auth
from plugins.platforms.photon.v2 import cli

PROJECT_ID = "pho_prj_00000000000000000000000001"
PHONE = "+15551234567"
LINE = "+16282679185"
_PROJECT = f"/v1/projects/{PROJECT_ID}"
_ASSIGNMENTS = f"{_PROJECT}/platforms/imessage/assignments"


def _args(**overrides) -> argparse.Namespace:
    values = {"project_name": None, "phone": PHONE, "first_name": None, "last_name": None, "email": None,
              "no_browser": True}
    return argparse.Namespace(**{**values, **overrides})


@pytest.fixture
def non_interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)

    def _no_browser_login(_args):
        raise AssertionError("setup must not start a device login here")
    monkeypatch.setattr(cli, "_device_login", _no_browser_login)


def _signed_in() -> None:
    photon_auth._store_pool_record("photon_v2", {
        "access_token": "acc-session", "refresh_token": "ref-session", "expires_at": 4102444800})


def _line_routes(photon_api, *, texted: bool) -> None:
    photon_api.on("GET", f"{_PROJECT}/platforms/imessage", photon_api.shared_mode())
    photon_api.on("GET", _ASSIGNMENTS, {"assignments": [photon_api.assignment(PHONE, LINE, opted_in=texted)]})


def _new_project_routes(photon_api) -> str:
    """Routes for an account with one organization and no project yet; returns the projects path."""
    org_projects = f"/v1/organizations/{photon_api.ORG_ID}/projects"
    photon_api.on("GET", "/v1/organizations", {"acquisitionQuestionnaireExempt": False,
                                               "organizations": [photon_api.organization()],
                                               "ownedOrganizationIds": [photon_api.ORG_ID]})
    photon_api.on("GET", org_projects, {"projects": []})
    photon_api.on("POST", org_projects, (202, photon_api.project()))
    photon_api.on("POST", f"{_PROJECT}/api-keys", (201, photon_api.api_key(secret="pho_sk_new")))
    return org_projects


def test_configured_project_key_needs_no_sign_in(photon_api, non_interactive, monkeypatch, capsys) -> None:
    """PHOTON_PROJECT_ID + PHOTON_API_KEY set by hand: no browser, no new key, routing verified."""
    monkeypatch.setenv("PHOTON_PROJECT_ID", PROJECT_ID)
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_env")
    photon_api.on("GET", _PROJECT, photon_api.project())
    _line_routes(photon_api, texted=True)

    rc = cli.setup(_args())

    out = capsys.readouterr().out
    assert rc == 0 and "setup complete" in out and LINE in out
    assert "restart" not in out.lower()
    assert photon_api.calls("POST", f"{_PROJECT}/api-keys") == []
    assert {r.headers["Authorization"] for r in photon_api.requests} == {"Bearer pho_sk_env"}
    assert get_env_value("PHOTON_ALLOWED_USERS") == PHONE and get_env_value("PHOTON_HOME_CHANNEL") == PHONE


def test_refused_key_is_replaced_and_the_old_one_revoked(photon_api, non_interactive, capsys) -> None:
    photon_auth.store_project_record(project_id=PROJECT_ID, api_key_id="pho_key_old")
    photon_auth.save_runtime_credentials(PROJECT_ID, "pho_sk_old")
    _signed_in()
    photon_api.on("GET", _PROJECT, photon_api.problem(401, "NOT_AUTHENTICATED"), photon_api.project())
    photon_api.on("POST", f"{_PROJECT}/api-keys", (201, photon_api.api_key("pho_key_new", secret="pho_sk_new")))
    photon_api.on("DELETE", f"{_PROJECT}/api-keys/pho_key_old", photon_api.api_key("pho_key_old"))
    _line_routes(photon_api, texted=True)

    rc = cli.setup(_args())

    out = capsys.readouterr().out
    assert rc == 0 and "setup complete" in out and "hermes gateway restart" in out
    assert get_env_value("PHOTON_API_KEY") == "pho_sk_new"
    assert len(photon_api.calls("DELETE", f"{_PROJECT}/api-keys/pho_key_old")) == 1
    assert "pho_sk_new" not in out


def test_a_failed_setup_leaves_the_old_key_working(photon_api, non_interactive, capsys) -> None:
    """The refused key may still work for the gateway, so it is revoked only once a new one replaced it;
    the new key, which nobody will use, is the one that goes."""
    photon_auth.store_project_record(project_id=PROJECT_ID, api_key_id="pho_key_old")
    photon_auth.save_runtime_credentials(PROJECT_ID, "pho_sk_old")
    _signed_in()
    photon_api.on("GET", _PROJECT, photon_api.problem(403, "FORBIDDEN"), photon_api.project())
    photon_api.on("POST", f"{_PROJECT}/api-keys", (201, photon_api.api_key("pho_key_new", secret="pho_sk_new")))
    photon_api.on("DELETE", f"{_PROJECT}/api-keys/pho_key_new", photon_api.api_key("pho_key_new"))
    _line_routes(photon_api, texted=False)
    photon_api.on("GET", _ASSIGNMENTS, {"assignments": []})
    photon_api.on("POST", _ASSIGNMENTS, photon_api.problem(409, "SHARED_LINE_CAP_EXCEEDED", "no seat left"))

    assert cli.setup(_args()) == 1

    assert "no seat left" in capsys.readouterr().err
    assert get_env_value("PHOTON_API_KEY") == "pho_sk_old"
    assert photon_auth.load_project_record()["api_key_id"] == "pho_key_old"
    assert [r.url.path.rsplit("/", 1)[1] for r in photon_api.requests if r.method == "DELETE"] == ["pho_key_new"]


def test_a_number_out_of_shared_lines_can_use_a_project_that_has_it(photon_api, non_interactive, capsys) -> None:
    """The first run records the project it created; ``--project-name`` still picks the other one."""
    other = "pho_prj_00000000000000000000000002"
    _signed_in()
    org_projects = _new_project_routes(photon_api)
    _line_routes(photon_api, texted=False)
    photon_api.on("GET", _ASSIGNMENTS, {"assignments": []})
    photon_api.on("POST", _ASSIGNMENTS, photon_api.problem(409, "SHARED_LINE_HANDLE_LIMIT_REACHED", "no lines left"))
    photon_api.on("DELETE", f"{_PROJECT}/api-keys/pho_key_new", photon_api.api_key("pho_key_new"))

    assert cli.setup(_args()) == 1
    assert "--project-name" in capsys.readouterr().err

    photon_api.on("GET", org_projects, {"projects": [photon_api.project(other, "Side Project")]})
    photon_api.on("POST", f"/v1/projects/{other}/api-keys", (201, photon_api.api_key(secret="pho_sk_other")))
    photon_api.on("GET", f"/v1/projects/{other}/platforms/imessage", photon_api.shared_mode())
    photon_api.on("GET", f"/v1/projects/{other}/platforms/imessage/assignments",
                  {"assignments": [photon_api.assignment(PHONE, LINE, opted_in=True)]})

    assert cli.setup(_args(project_name="Side Project")) == 0
    assert photon_auth.load_runtime_credentials() == (other, "pho_sk_other")


def test_first_setup_creates_a_project_key_and_line(photon_api, non_interactive, capsys) -> None:
    """No first text yet, so routing is not reported live."""
    _signed_in()
    org_projects = _new_project_routes(photon_api)
    _line_routes(photon_api, texted=False)
    photon_api.on("GET", _ASSIGNMENTS, {"assignments": []})
    photon_api.on("POST", _ASSIGNMENTS, photon_api.problem(403, "FORBIDDEN"), (201, photon_api.assignment(PHONE, LINE)))

    rc = cli.setup(_args())

    out = capsys.readouterr().out
    assert rc == 0
    assert "setup complete" not in out and "routing is NOT live" in out and LINE in out
    assert photon_api.body(photon_api.calls("POST", org_projects)[0])["name"] == "Hermes Agent"
    assert get_env_value("PHOTON_PROJECT_ID") == PROJECT_ID
    assert get_env_value("PHOTON_API_KEY") == "pho_sk_new"
    # The minted key cannot take a seat; the assignment falls back to the account.
    assert [r.headers["Authorization"] for r in photon_api.calls("POST", _ASSIGNMENTS)] == [
        "Bearer pho_sk_new", "Bearer acc-session"]


def test_no_line_means_no_switch(photon_api, non_interactive, capsys) -> None:
    """A Spectrum install whose line assignment fails keeps running on Spectrum: nothing is saved."""
    spectrum_auth.store_project_credentials(spectrum_project_id="8f3c-spectrum", project_secret="spectrum-secret")
    _signed_in()
    _new_project_routes(photon_api)
    _line_routes(photon_api, texted=False)
    photon_api.on("GET", _ASSIGNMENTS, {"assignments": []})
    photon_api.on("POST", _ASSIGNMENTS, photon_api.problem(409, "SHARED_LINE_CAP_EXCEEDED", "no seat left"))

    rc = cli.setup(_args(), switching=True)

    assert rc == 1 and "no seat left" in capsys.readouterr().err
    assert get_env_value("PHOTON_API_KEY") is None
    assert spectrum_auth.load_project_credentials() == ("8f3c-spectrum", "spectrum-secret")


def test_switching_needs_a_phone_number(photon_api, non_interactive, capsys) -> None:
    _signed_in()
    _new_project_routes(photon_api)

    rc = cli.setup(_args(phone=None), switching=True)

    assert rc == 1 and "nothing was switched" in capsys.readouterr().err
    assert get_env_value("PHOTON_API_KEY") is None


def test_setup_without_phone_does_not_report_complete(photon_api, non_interactive, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PHOTON_PROJECT_ID", PROJECT_ID)
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_env")
    photon_api.on("GET", _PROJECT, photon_api.project())

    rc = cli.setup(_args(phone=None))

    out = capsys.readouterr().out
    assert rc == 0
    assert "setup complete" not in out
    assert "routing is NOT live" in out and "--phone" in out
    assert photon_api.calls("GET", _ASSIGNMENTS) == []


def test_a_dedicated_line_needs_no_assignment(photon_api, non_interactive, monkeypatch, capsys) -> None:
    monkeypatch.setenv("PHOTON_PROJECT_ID", PROJECT_ID)
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_env")
    photon_api.on("GET", _PROJECT, photon_api.project())
    photon_api.on("GET", f"{_PROJECT}/platforms/imessage", {"dedicatedLineAvailableNow": True, "mode": "dedicated"})

    rc = cli.setup(_args())

    assert rc == 0 and "setup complete" in capsys.readouterr().out
    assert photon_api.calls("GET", _ASSIGNMENTS) == []


@pytest.mark.parametrize("texted, row", [(True, "✓ live"), (False, "✗ not live")])
def test_status_reads_the_line_and_routing_from_photon(photon_api, monkeypatch, capsys, texted, row) -> None:
    """Credentials set by hand: the line is looked up, and the opt-in decides the routing row."""
    save_env_value("PHOTON_HOME_CHANNEL", PHONE)
    monkeypatch.setenv("PHOTON_PROJECT_ID", PROJECT_ID)
    monkeypatch.setenv("PHOTON_API_KEY", "pho_sk_env")
    photon_api.on("GET", _ASSIGNMENTS, {"assignments": [photon_api.assignment(PHONE, LINE, opted_in=texted)]})

    assert cli.status(_args()) == 0

    out = capsys.readouterr().out
    assert LINE in out and row in out and "pho_sk_env" not in out
