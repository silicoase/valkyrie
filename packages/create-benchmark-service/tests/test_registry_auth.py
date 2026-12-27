from __future__ import annotations

# pyright: reportPrivateUsage=false

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from aiodocker.exceptions import DockerError
from pydantic import ValidationError

from benchmark_service.sandbox.daytona import DaytonaProviderConfig, DaytonaSandboxProvider
from benchmark_service.sandbox.daytona_v2 import DaytonaV2ProviderConfig, DaytonaV2SandboxProvider
from benchmark_service.sandbox.local.docker import DockerRootImageSource, DockerSandboxProvider
from benchmark_service.sandbox.modal import ModalProviderConfig, ModalSandboxProvider
from benchmark_service.sandbox.types import (
    ExecResult,
    ImageSource,
    RegistryAuth,
    Resources,
    SandboxCreateRequest,
    UnsupportedSandboxConfigError,
)
from benchmark_service.sandbox.vals_sandbox import ValsSandboxProvider, ValsSandboxProviderConfig


def _request(source: ImageSource) -> SandboxCreateRequest:
    return SandboxCreateRequest(
        source=source,
        resources=Resources(vcpu=1, memory=1, disk=10),
        name="registry-test",
        labels={},
        env_vars={},
        auto_stop_interval=0,
        create_timeout=60,
    )


@pytest.mark.description("RegistryAuth validates hosts and passwords and hides passwords from repr.")
def test_registry_auth_validation_and_repr() -> None:
    auth = RegistryAuth(registry="ghcr.io", username="octocat", password="secret-token", kind="ghcr")
    assert "secret-token" not in repr(auth)
    assert (
        RegistryAuth(
            registry="123456789012.dkr.ecr.us-east-1.amazonaws.com",
            username="arn:aws:iam::123456789012:role/pull",
            kind="ecr_role",
        ).password
        is None
    )
    for payload in (
        {"registry": "https://ghcr.io", "username": "u", "password": "p"},
        {"registry": "ghcr.io/org", "username": "u", "password": "p"},
        {"registry": "ghcr.io", "username": "u", "kind": "basic"},
    ):
        with pytest.raises(ValidationError):
            RegistryAuth.model_validate(payload)


@pytest.mark.asyncio
@pytest.mark.description(
    "Daytona v2 configures project registry credentials before pulling private images and surfaces 403 errors."
)
async def test_daytona_v2_private_registry_pull() -> None:
    recorded: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append((request.method, request.url.path, json.loads(request.content.decode())))
        if request.url.path.endswith("/forbidden.example.com"):
            return httpx.Response(403, json={"message": "forbidden"})
        return httpx.Response(200, json={"host": "ghcr.io"})

    provider = DaytonaV2SandboxProvider(
        DaytonaV2ProviderConfig(DAYTONA_V2_API_KEY="dtn_test"),
        transport=httpx.MockTransport(handler),
    )
    assert provider.capabilities.private_registries is True
    try:
        provider._client.images.pull = AsyncMock(return_value=SimpleNamespace(id="img_1", status="pending", error=None))
        provider._client.images.get = AsyncMock(return_value=SimpleNamespace(id="img_1", status="ready", error=None))
        source = ImageSource(
            image="ghcr.io/acme/task:v1",
            registry_auth=RegistryAuth(registry="ghcr.io", username="bot", password="tok", kind="ghcr"),
        )
        image_id = await provider._image(source, "us-east-ash-1", asyncio.get_running_loop().time() + 30)
        assert image_id == "img_1"
        assert recorded == [("PUT", "/registries/ghcr.io", {"kind": "ghcr", "username": "bot", "password": "tok"})]
        provider._client.images.pull.assert_awaited_once_with(
            "ghcr.io/acme/task:v1", region="us-east-ash-1", wait=False
        )

        forbidden_source = ImageSource(
            image="forbidden.example.com/acme/task:v1",
            registry_auth=RegistryAuth(registry="forbidden.example.com", username="bot", password="tok"),
        )
        with pytest.raises(UnsupportedSandboxConfigError):
            await provider._image(forbidden_source, "us-east-ash-1", asyncio.get_running_loop().time() + 30)
    finally:
        await provider.close()


@pytest.mark.description("Modal passes registry credentials via Secret.from_dict and rejects ecr_role.")
def test_modal_private_registry_resolution() -> None:
    provider = ModalSandboxProvider(ModalProviderConfig(MODAL_TOKEN_ID="ak-test", MODAL_TOKEN_SECRET="as-test"))
    assert provider.capabilities.private_registries is True
    sentinel_secret = object()
    sentinel_image = object()
    with (
        patch("benchmark_service.sandbox.modal.Secret.from_dict", return_value=sentinel_secret) as mock_secret,
        patch("benchmark_service.sandbox.modal.Image.from_registry", return_value=sentinel_image) as mock_from_registry,
    ):
        resolved = provider._resolve_image(
            ImageSource(
                image="ghcr.io/acme/task:v1",
                registry_auth=RegistryAuth(registry="ghcr.io", username="bot", password="tok", kind="ghcr"),
            ),
            MagicMock(),
        )
    assert resolved is sentinel_image
    mock_secret.assert_called_once_with({"REGISTRY_USERNAME": "bot", "REGISTRY_PASSWORD": "tok"})
    mock_from_registry.assert_called_once_with("ghcr.io/acme/task:v1", secret=sentinel_secret)

    with pytest.raises(UnsupportedSandboxConfigError):
        provider._resolve_image(
            ImageSource(
                image="123456789012.dkr.ecr.us-east-1.amazonaws.com/repo:v1",
                registry_auth=RegistryAuth(
                    registry="123456789012.dkr.ecr.us-east-1.amazonaws.com",
                    username="arn:aws:iam::123456789012:role/pull",
                    kind="ecr_role",
                ),
            ),
            MagicMock(),
        )


@pytest.mark.asyncio
@pytest.mark.description(
    "Local Docker pulls private images with an ephemeral DOCKER_CONFIG, Docker Hub key normalization, and context."
)
async def test_local_docker_private_registry_pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docker_client = MagicMock()
    docker_client.images.inspect = AsyncMock(side_effect=DockerError(404, "not found"))
    provider = DockerSandboxProvider.__new__(DockerSandboxProvider)
    provider._docker = docker_client
    provider._docker_host = None
    assert provider.capabilities.private_registries is True
    existing_config = tmp_path / "docker-config"
    (existing_config / "contexts" / "meta").mkdir(parents=True)
    (existing_config / "config.json").write_text(json.dumps({"currentContext": "colima", "credsStore": "osxkeychain"}))
    monkeypatch.setenv("DOCKER_CONFIG", str(existing_config))
    captured_args: list[tuple[str, ...]] = []
    captured_env: list[dict[str, str] | None] = []
    captured_config: list[dict[str, object]] = []
    captured_links: list[bool] = []

    async def fake_cli(*args: str, extra_env: dict[str, str] | None = None) -> MagicMock:
        captured_args.append(args)
        captured_env.append(extra_env)
        if extra_env and "DOCKER_CONFIG" in extra_env:
            cfg_path = Path(extra_env["DOCKER_CONFIG"])
            captured_config.append(json.loads((cfg_path / "config.json").read_text()))
            captured_links.append((cfg_path / "contexts").is_symlink())
        process = MagicMock()
        process.returncode = 0
        process.communicate = AsyncMock(return_value=(b"", b""))
        return process

    with patch.object(provider, "_docker_cli", side_effect=fake_cli):
        await provider._ensure_image(
            "acme/private-task:v1",
            RegistryAuth(registry="docker.io", username="bot", password="tok", kind="basic"),
        )
    expected_token = base64.b64encode(b"bot:tok").decode("ascii")
    assert captured_args == [("pull", "--quiet", "acme/private-task:v1")]
    assert captured_config == [
        {
            "auths": {"https://index.docker.io/v1/": {"auth": expected_token}},
            "currentContext": "colima",
        }
    ]
    assert captured_links == [True]
    extra_env = captured_env[0]
    assert extra_env is not None
    assert not Path(extra_env["DOCKER_CONFIG"]).exists()

    with pytest.raises(UnsupportedSandboxConfigError):
        await provider._ensure_image(
            "123456789012.dkr.ecr.us-east-1.amazonaws.com/repo:v1",
            RegistryAuth(
                registry="123456789012.dkr.ecr.us-east-1.amazonaws.com",
                username="arn:aws:iam::123456789012:role/pull",
                kind="ecr_role",
            ),
        )


@pytest.mark.description("Local Docker inspects the authenticated image user and runs setup as root when requested.")
@pytest.mark.parametrize("user", ["1000:1000", ""])
async def test_local_docker_private_image_user(user: str) -> None:
    docker = MagicMock()
    docker.images.inspect = AsyncMock(return_value={"Config": {"User": user}})
    docker.containers.run = AsyncMock(return_value=SimpleNamespace(id="container"))
    provider = DockerSandboxProvider.__new__(DockerSandboxProvider)
    provider._docker = docker
    source = DockerRootImageSource(
        image="ghcr.io/acme/task:v1",
        registry_auth=RegistryAuth(registry="ghcr.io", username="bot", password="tok"),
    )
    sandbox = MagicMock()
    sandbox.exec = AsyncMock(return_value=ExecResult(exit_code=0, output=""))
    with (
        patch.object(provider, "_ensure_image", new_callable=AsyncMock) as pull,
        patch.object(provider, "get_sandbox", new_callable=AsyncMock, return_value=sandbox),
    ):
        assert await provider.image_user(source) == user
        await provider.create_sandbox(_request(source))
    assert pull.await_count == 2
    pull.assert_awaited_with(source.image, source.registry_auth)
    assert docker.containers.run.await_args is not None
    assert docker.containers.run.await_args.args[0]["User"] == "root"


@pytest.mark.asyncio
@pytest.mark.description("Providers without private registry support reject ImageSource.registry_auth explicitly.")
async def test_unsupported_providers_reject_registry_auth() -> None:
    source = ImageSource(
        image="ghcr.io/acme/task:v1",
        registry_auth=RegistryAuth(registry="ghcr.io", username="bot", password="tok", kind="ghcr"),
    )
    vals_provider = ValsSandboxProvider(
        ValsSandboxProviderConfig(VALS_SANDBOX_API_URL="https://sandbox.example.com", VALS_SANDBOX_API_KEY="key")
    )
    assert vals_provider.capabilities.private_registries is False
    try:
        with pytest.raises(UnsupportedSandboxConfigError):
            await vals_provider._template(_request(source), asyncio.get_running_loop().time() + 30)
    finally:
        await vals_provider.close()

    daytona_v0 = DaytonaSandboxProvider(
        DaytonaProviderConfig(DAYTONA_API_KEY="key", DAYTONA_API_URL="https://app.daytona.io/api", DAYTONA_TARGET="us")
    )
    assert daytona_v0.capabilities.private_registries is False
    with pytest.raises(UnsupportedSandboxConfigError):
        await daytona_v0.create_sandbox(_request(source))
