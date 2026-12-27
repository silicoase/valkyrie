import asyncio
import json
import re
from typing import cast

import httpx
from benchmark_service.sandbox.types import RegistryAuth
from pydantic import BaseModel

from tracker.exceptions import SecretConfigurationError
from tracker.outbound_security import create_public_http_transport, validate_service_url_syntax
from tracker.runtime.secrets import SecretValue
from tracker.services.datasets.env import resolve_registry_auth


_HOST = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?", re.IGNORECASE | re.ASCII)
_BEARER_PARAM = re.compile(r'\b(realm|service)="([^"]*)"', re.IGNORECASE)
_DOCKER_HUB_ALIASES = {"docker.io", "index.docker.io"}
_MAX_TOKEN_RESPONSE_BYTES = 64 * 1024


class RegistryConnectionResult(BaseModel):
    ok: bool
    registry: str
    kind: str
    message: str


async def check_registry_secret(
    name: str, value: SecretValue, *, transport: httpx.AsyncBaseTransport | None = None
) -> RegistryConnectionResult:
    async def read_field(reference: str) -> str | None:
        field = value.get(reference.partition("#")[2]) if isinstance(value, dict) else None
        return field if isinstance(field, str) else None

    try:
        registry_auth = await resolve_registry_auth(name, "invalid.invalid/test", read_field, "Test connection")
        host = await read_field(f"{name}#registry")
        if not host or not _HOST.fullmatch(host):
            raise SecretConfigurationError("Missing or invalid registry host")
        host = host.lower()
        url = httpx.URL(f"https://{'registry-1.docker.io' if host in _DOCKER_HUB_ALIASES else host}/v2/")
        if url.port is not None and not 0 < url.port <= 65535:
            raise ValueError("Invalid registry port")
    except (SecretConfigurationError, ValueError, httpx.InvalidURL):
        return RegistryConnectionResult(
            ok=False,
            registry="",
            kind="",
            message="Save a registry host and valid credentials in Settings → Container Registries or with valkyrie registry add.",
        )

    async def verify() -> tuple[bool, str]:
        if registry_auth.kind == "ecr_role":
            return False, "IAM role credentials can only be checked by a sandbox provider that can assume the role."
        try:
            async with (
                asyncio.timeout(10),
                httpx.AsyncClient(
                    transport=transport if transport is not None else create_public_http_transport(),
                    trust_env=False,
                    follow_redirects=False,
                ) as client,
            ):
                return await _handshake(client, url, registry_auth)
        except (TimeoutError, httpx.HTTPError, httpx.InvalidURL):
            return False, "Tracker could not reach the registry over public HTTPS."

    ok, message = await verify()
    return RegistryConnectionResult(ok=ok, registry=host, kind=registry_auth.kind, message=message)


async def _has_registry_token(response: httpx.Response) -> bool:
    if any(
        encoding.lower() != "identity" for encoding in response.headers.get_list("content-encoding", split_commas=True)
    ):
        return False
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > _MAX_TOKEN_RESPONSE_BYTES:
            return False
        body.extend(chunk)
    try:
        payload: object = json.loads(body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(payload, dict):
        return False
    fields = cast(dict[str, object], payload)
    return any(isinstance(token, str) and token.strip() for token in (fields.get("token"), fields.get("access_token")))


async def _handshake(client: httpx.AsyncClient, url: httpx.URL, credentials: RegistryAuth) -> tuple[bool, str]:
    async with client.stream("GET", url) as response:
        if response.status_code == 200:
            return False, "Registry is reachable without credentials, so the saved credentials could not be verified."
        if response.status_code != 401:
            return False, f"Registry returned HTTP {response.status_code} instead of an authentication challenge."
        challenges = response.headers.get_list("www-authenticate")

    auth = httpx.BasicAuth(credentials.username, credentials.password or "")
    for challenge in challenges:
        if not challenge.lower().startswith("bearer "):
            continue
        fields = {key.lower(): value for key, value in _BEARER_PARAM.findall(challenge[7:])}
        try:
            raw_realm = fields.get("realm", "")
            if "#" in raw_realm:
                raise ValueError("Token endpoint must not contain a fragment")
            validate_service_url_syntax(raw_realm.partition("?")[0])
            realm = httpx.URL(raw_realm)
        except (ValueError, httpx.InvalidURL):
            return False, "Registry did not advertise a valid token endpoint."
        same_origin = (realm.host, realm.port) == (url.host, url.port)
        docker_auth = (
            url.host == "registry-1.docker.io"
            and url.port is None
            and realm.host == "auth.docker.io"
            and realm.port is None
        )
        if realm.scheme != "https" or not (same_origin or docker_auth):
            return (
                False,
                "Registry requested credentials at a different or insecure token endpoint. No credentials were sent.",
            )
        if "service" in fields:
            realm = realm.copy_set_param("service", fields["service"])
        async with client.stream("GET", realm, auth=auth, headers={"Accept-Encoding": "identity"}) as response:
            status = response.status_code
            if status == 200 and not await _has_registry_token(response):
                return False, "Registry token endpoint did not return a valid token."
        break
    else:
        if not any(challenge.lower().split(None, 1)[0:1] == ["basic"] for challenge in challenges):
            return False, "Registry did not offer a supported Basic or Bearer authentication challenge."
        async with client.stream("GET", url, auth=auth) as response:
            status = response.status_code

    if status == 200:
        return True, "Registry authentication succeeded. Access to individual images was not checked."
    return False, f"Registry authentication failed (HTTP {status})."
