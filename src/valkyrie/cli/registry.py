import json
import re
from urllib.parse import quote

import click

from valkyrie.cli.client import call
from valkyrie.cli.display import Failure, confirm, done, emit, empty, format_table, json_option, styled


_REGISTRY_PREFIX = "registry-"


@click.group(help="Manage container registry credentials for private task images.")
def registry() -> None:
    pass


def _infer_kind(host: str) -> str:
    if host == "ghcr.io":
        return "ghcr"
    if host == "gcr.io" or host.endswith((".gcr.io", "-docker.pkg.dev")):
        return "gcr"
    if ".dkr.ecr." in host and host.endswith(".amazonaws.com"):
        return "ecr"
    return "basic"


@registry.command(name="add", help="Save registry credentials from a hidden prompt or piped standard input.")
@click.option("--registry", "host", required=True, help="Registry host, such as `ghcr.io` or `docker.io`.")
@click.option(
    "--kind",
    type=click.Choice(["ghcr", "gcr", "ecr", "basic"]),
    help="Credential type. Defaults to the type inferred from the host.",
)
@click.option("--username", help="Registry username. Prompts when omitted in a terminal.")
@click.option("--name", help="Secret name. Defaults to a name derived from the registry host.")
@click.option("--yes", "-y", is_flag=True, help="Allow the hidden credential prompt with `--json`.")
@json_option()
def add_registry(
    host: str, kind: str | None, username: str | None, name: str | None, yes: bool, output_format: str
) -> None:
    host = host.strip().lower()
    if not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?", host) or not (
        host == "localhost" or "." in host or ":" in host
    ):
        raise click.BadParameter("Use a bare registry host, such as ghcr.io.", param_hint="--registry")
    if name is not None and (not name.startswith(_REGISTRY_PREFIX) or name == _REGISTRY_PREFIX):
        raise click.BadParameter(
            f"Use a name starting with `{_REGISTRY_PREFIX}` followed by a suffix.", param_hint="--name"
        )
    default_name = _REGISTRY_PREFIX + re.sub(r"[^a-z0-9]+", "-", host).strip("-")
    stdin = click.get_text_stream("stdin")
    interactive = stdin.isatty()
    if interactive and output_format != "text" and not yes:
        raise click.UsageError("Pipe the password or token on stdin or use --yes to allow prompts with --json.")
    if username is None and interactive:
        username = click.prompt(styled(("? ", "accent"), ("Username", "bold"), err=True), err=True)
    if not username or not username.strip():
        raise click.UsageError("Provide --username when piping a password or token.")
    password = (
        click.prompt(styled(("? ", "accent"), ("Password or token", "bold"), err=True), hide_input=True, err=True)
        if interactive
        else stdin.read()
    ).strip()
    if not password:
        raise click.ClickException("The password or token is empty.")
    payload = json.dumps(
        {"registry": host, "username": username.strip(), "password": password, "kind": kind or _infer_kind(host)}
    )
    entry = call(lambda client: client.secrets.set(name if name is not None else default_name, payload))
    if emit(entry, output_format):
        return
    done(f"Registry secret '{entry.name}' saved.")
    if entry.name == default_name:
        click.echo(f"Task images from {host} automatically use these credentials on supported sandbox providers.")
    click.echo(f'Use registry_secret = "{entry.reference}" to select these credentials explicitly.')


@registry.command(name="list", help="List registry secrets without showing their values.")
@json_option()
def list_registries(output_format: str) -> None:
    entries = [
        entry for entry in call(lambda client: client.secrets.list()).secrets if entry.name.startswith(_REGISTRY_PREFIX)
    ]
    if emit({"secrets": [entry.model_dump(mode="json") for entry in entries]}, output_format):
        return
    if not entries:
        empty("No registries found.")
        return
    format_table(
        [{"Secret": entry.name, "Reference": entry.reference} for entry in entries],
        ["Secret", "Reference"],
        item_name="registry",
    )


@registry.command(name="remove", help="Delete stored registry credentials.")
@click.argument("name", type=str)
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
@json_option()
def remove_registry(name: str, yes: bool, output_format: str) -> None:
    if not confirm(f"Delete registry secret '{name}'? Pulls that depend on it may fail.", yes=yes):
        click.echo("Cancelled.", err=True)
        return
    call(lambda client: client.secrets.remove(name))
    if not emit({"removed": name}, output_format):
        done(f"Registry secret '{name}' removed.")


@registry.command(name="test", help="Test saved registry credentials without checking access to individual images.")
@click.argument("name", type=str)
@json_option()
def test_registry(name: str, output_format: str) -> None:
    result = call(lambda client: client.request_json("POST", f"/secrets/{quote(name, safe='')}/test-registry"))
    if emit(result, output_format):
        if not result["ok"]:
            raise click.exceptions.Exit(1)
        return
    if not result["ok"]:
        raise Failure(result["message"])
    done(result["message"])
