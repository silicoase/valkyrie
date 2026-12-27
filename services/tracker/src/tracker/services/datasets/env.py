import re
from collections.abc import Awaitable, Callable, Mapping
from typing import cast

from benchmark_service.sandbox.registry import image_registry_host, registry_hosts_match
from benchmark_service.sandbox.types import RegistryAuth, RegistryAuthKind
from pydantic import ValidationError

from tracker.exceptions import (
    SecretAccessDeniedError,
    SecretConfigurationError,
    SecretDecryptionError,
    SecretNotFoundError,
)
from tracker.runtime.secrets import TENANT_SECRET_ROOT, SecretStore, secret_display_name, secret_set_instruction

TEMPLATE = re.compile(r"\$\{([^}:]+)(?::-(.*))?\}")

SecretReader = Callable[[str], Awaitable[str | None]]


class _SecretFieldError(SecretConfigurationError):
    pass


def secret_reader(store: SecretStore, stored_names: Callable[[str], list[str]]) -> SecretReader:
    async def read(name: str) -> str | None:
        reference = name
        name, separator, field = name.partition("#")
        display = secret_display_name(name)
        selected_field = field if separator else name
        try:
            candidates = stored_names(name)
        except ValueError:
            raise SecretConfigurationError(
                f"This run may not reference secret '{display}'. "
                "Set it with `valkyrie secret set` and use the printed reference."
            ) from None
        failures: list[SecretConfigurationError | SecretAccessDeniedError] = []
        for stored in candidates:
            try:
                value = await store.get(stored)
            except (SecretConfigurationError, SecretAccessDeniedError) as error:
                failures.append(error)
                continue
            if isinstance(value, dict):
                if selected_field in value:
                    return str(value[selected_field])
                failures.append(
                    _SecretFieldError(
                        f"Secret '{secret_display_name(stored)}' has no JSON field '{selected_field}'. "
                        f"Set a JSON object containing '{selected_field}'. {secret_set_instruction(name)}"
                    )
                )
                continue
            if separator:
                failures.append(
                    _SecretFieldError(
                        f"Secret '{secret_display_name(stored)}' is not a JSON object, so field '{selected_field}' cannot be read. "
                        "Remove #field from the reference."
                    )
                )
                continue
            return str(value)
        detail = " ".join(dict.fromkeys(str(error.args[0]) for error in failures))
        checked = ", ".join(dict.fromkeys(secret_display_name(candidate) for candidate in candidates))
        primary: SecretConfigurationError | SecretAccessDeniedError | None = next(
            (error for error in failures if isinstance(error, SecretAccessDeniedError)), None
        )
        if (
            len(candidates) == 2
            and candidates[0].startswith(TENANT_SECRET_ROOT)
            and candidates[1] == name
            and isinstance(failures[0], SecretNotFoundError)
            and isinstance(failures[1], (SecretNotFoundError, SecretAccessDeniedError))
        ):
            primary = failures[0]
            detail = str(primary.args[0])
        if primary is None:
            primary = next(
                (error for error in failures if not isinstance(error, SecretNotFoundError)),
                failures[0] if failures else None,
            )
        error_type = type(primary) if primary is not None else SecretNotFoundError
        raise error_type(
            f"Secret reference '{secret_display_name(reference)}' could not be resolved. Checked names: {checked}. {detail}"
        ) from primary

    return read


async def resolve_env(
    env: Mapping[str, str], read_secret: SecretReader | None, setting: str
) -> tuple[dict[str, str], list[str]]:
    resolved: dict[str, str] = {}
    from_secrets: list[str] = []
    for key, value in env.items():
        template = TEMPLATE.fullmatch(value)
        if template is None:
            resolved[key] = value
            continue
        name, default = template.groups()
        try:
            secret = await read_secret(name) if read_secret is not None else None
        except (SecretConfigurationError, SecretAccessDeniedError, SecretDecryptionError) as error:
            if isinstance(error, (SecretConfigurationError, SecretAccessDeniedError)) and default is not None:
                resolved[key] = default
                continue
            raise type(error)(f"{setting} sets {key}: {error.args[0]}") from error
        if secret is not None:
            resolved[key] = secret
            from_secrets.append(key)
        elif default is not None:
            resolved[key] = default
        else:
            raise SecretConfigurationError(
                f"{setting} sets {key} from the secret '{secret_display_name(name)}', which this run can't read. "
                f"{secret_set_instruction(name.partition('#')[0])}"
            )
    return resolved, from_secrets


def default_registry_secret_name(image: str) -> str:
    return "registry-" + re.sub(r"[^a-z0-9]+", "-", image_registry_host(image)).strip("-")


def infer_registry_kind(registry: str) -> RegistryAuthKind:
    host = registry.lower()
    if host == "ghcr.io":
        return "ghcr"
    if host == "gcr.io" or host.endswith(".gcr.io") or host.endswith("-docker.pkg.dev"):
        return "gcr"
    if ".dkr.ecr." in host and host.endswith(".amazonaws.com"):
        return "ecr"
    return "basic"


async def _optional_secret_field(read_secret: SecretReader, secret_name: str, field: str) -> str | None:
    try:
        return await read_secret(f"{secret_name}#{field}")
    except _SecretFieldError as error:
        if f"has no JSON field '{field}'" in str(error):
            return None
        raise


async def resolve_registry_auth(
    secret_name: str,
    image: str,
    read_secret: SecretReader | None,
    setting: str,
    *,
    require_matching_host: bool = False,
) -> RegistryAuth:
    display = secret_display_name(secret_name)
    if read_secret is None:
        raise SecretConfigurationError(
            f"{setting} uses registry_secret '{display}', which this run can't read. "
            f"{secret_set_instruction(secret_name)}"
        )
    setup = "Run `valkyrie registry add` or configure it in Settings > Container Registries."
    invalid_fields = (
        f"{setting}: Registry secret '{display}' must be a JSON object with 'username' and 'password'. {setup}"
    )
    try:
        username = await read_secret(f"{secret_name}#username")
        if require_matching_host and username is None:
            raise SecretNotFoundError(f"Registry secret '{display}' was not found.")
        registry = await _optional_secret_field(read_secret, secret_name, "registry")
        host = image_registry_host(image)
        if require_matching_host and (registry is None or not registry_hosts_match(registry, host)):
            raise SecretConfigurationError(
                f"Registry secret '{display}' must specify the image's registry host for automatic matching. {setup}"
            )
        registry = registry or host
        raw_kind = await _optional_secret_field(read_secret, secret_name, "kind")
        kind = raw_kind or infer_registry_kind(registry)
        password = (
            await _optional_secret_field(read_secret, secret_name, "password")
            if kind == "ecr_role"
            else await read_secret(f"{secret_name}#password")
        )
    except _SecretFieldError:
        raise SecretConfigurationError(invalid_fields) from None
    except (SecretConfigurationError, SecretAccessDeniedError, SecretDecryptionError) as error:
        raise type(error)(f"{setting}: {error.args[0]}") from error
    if not username or (not password and kind != "ecr_role"):
        raise SecretConfigurationError(invalid_fields)
    try:
        return RegistryAuth(
            registry=registry,
            username=username,
            password=password,
            kind=cast(RegistryAuthKind, kind),
        )
    except ValidationError:
        raise SecretConfigurationError(
            f"{setting}: Registry secret '{display}' has an invalid host or kind. {setup}"
        ) from None


async def resolve_registry_auth_for_image(
    secret_name: str | None,
    image: str,
    read_secret: SecretReader | None,
    setting: str,
    *,
    allow_implicit: bool = True,
) -> RegistryAuth | None:
    if secret_name is not None:
        return await resolve_registry_auth(secret_name, image, read_secret, setting)
    if not allow_implicit or read_secret is None:
        return None
    try:
        return await resolve_registry_auth(
            default_registry_secret_name(image), image, read_secret, setting, require_matching_host=True
        )
    except SecretNotFoundError:
        return None
