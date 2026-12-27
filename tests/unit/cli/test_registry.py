import json

import httpx
import pytest
from click.testing import CliRunner

from valkyrie.cli.main import cli

from tests.unit.cli.conftest import MockTracker

_ENTRY = {"name": "registry-ghcr-io", "reference": "registry-ghcr-io"}


@pytest.mark.description(
    "Registry add stores typed credentials under the host's default name without printing the token."
)
def test_add_registry(tracker: MockTracker) -> None:
    tracker.reply("PUT", "/secrets/registry-ghcr-io", httpx.Response(200, json=_ENTRY))

    result = CliRunner().invoke(
        cli, ["registry", "add", "--registry", "GHCR.IO", "--username", "bot", "--json"], input="test-token\n"
    )

    assert result.exit_code == 0, result.output
    assert json.loads(json.loads(tracker.requests[0].content)["value"]) == {
        "registry": "ghcr.io",
        "username": "bot",
        "password": "test-token",
        "kind": "ghcr",
    }
    assert json.loads(result.stdout)["name"] == "registry-ghcr-io"
    assert "test-token" not in result.output


@pytest.mark.description("An empty credential or invalid host is rejected without writing a secret.")
@pytest.mark.parametrize(("host", "value"), [("ghcr.io", ""), ("https://ghcr.io", "test-token")])
def test_rejects_invalid_credentials(tracker: MockTracker, host: str, value: str) -> None:
    result = CliRunner().invoke(cli, ["registry", "add", "--registry", host, "--username", "bot"], input=value)

    assert result.exit_code != 0
    assert not tracker.requests


@pytest.mark.description("Registry list returns only names with the registry prefix, including an empty list.")
@pytest.mark.parametrize("registries", [[], [_ENTRY]])
def test_lists_only_registry_secrets(tracker: MockTracker, registries: list[dict[str, str]]) -> None:
    tracker.reply(
        "GET", "/secrets", httpx.Response(200, json={"secrets": [*registries, {"name": "other", "reference": "other"}]})
    )

    result = CliRunner().invoke(cli, ["registry", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert [entry["name"] for entry in json.loads(result.stdout)["secrets"]] == [entry["name"] for entry in registries]


@pytest.mark.description("Registry remove sends a delete request only when confirmed.")
@pytest.mark.parametrize(("flags", "deleted"), [([], False), (["--yes", "--json"], True)])
def test_removes_only_with_confirmation(tracker: MockTracker, flags: list[str], deleted: bool) -> None:
    tracker.reply("DELETE", "/secrets/registry-ghcr-io", httpx.Response(200, json=_ENTRY))

    result = CliRunner().invoke(cli, ["registry", "remove", "registry-ghcr-io", *flags], input="n\n")

    assert result.exit_code == 0, result.output
    assert [request.method for request in tracker.requests] == (["DELETE"] if deleted else [])


@pytest.mark.description("Registry test reports Tracker's result and exits unsuccessfully when the check fails.")
@pytest.mark.parametrize(("ok", "flags"), [(True, []), (False, []), (False, ["--json"])])
def test_registry_connection(tracker: MockTracker, ok: bool, flags: list[str]) -> None:
    message = "Registry authentication succeeded." if ok else "Registry authentication failed."
    body = {"ok": ok, "registry": "ghcr.io", "kind": "ghcr", "message": message}
    tracker.reply("POST", "/secrets/registry-ghcr-io/test-registry", httpx.Response(200, json=body))

    result = CliRunner().invoke(cli, ["registry", "test", "registry-ghcr-io", *flags])

    assert result.exit_code == (0 if ok else 1), result.output
    if flags:
        assert json.loads(result.stdout) == body
    else:
        assert message in result.stderr
