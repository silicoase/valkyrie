from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from benchmark_service import DockerfileSource, ImageSource, RegistryAuth
from benchmark_service.sandbox.local.docker import DockerRootImageSource, DockerSandboxProvider
from pydantic import ValidationError

from tracker.clients.dataset_tasks import DatasetTaskService
from tracker.exceptions import SecretConfigurationError, SecretNotFoundError
from tracker.runtime.secrets import SecretValue
from tracker.services.datasets.config import EnvironmentConfig
from tracker.services.datasets.env import (
    default_registry_secret_name,
    resolve_registry_auth,
    resolve_registry_auth_for_image,
    secret_reader,
)
from tracker.services.datasets.image_config import ImageConfig
from tracker.services.datasets.retrieve_task import TaskFolderResponse
from tracker.services.datasets.separate_verifier import grade_separately
from tracker.services.datasets.source import LocalFolderSource
from tracker.types import ActiveNativeOutput


class FakeSecretStore:
    def __init__(self, values: dict[str, SecretValue]) -> None:
        self._values = values

    async def get(self, name: str) -> SecretValue:
        if name not in self._values:
            raise SecretNotFoundError(f"Secret '{name}' not found.")
        return self._values[name]


@pytest.mark.description("EnvironmentConfig validates registry_secret syntax and requires docker_image.")
def test_environment_config_registry_secret_validation() -> None:
    valid = EnvironmentConfig(docker_image="ghcr.io/acme/task:v1", registry_secret="acme-ghcr")
    assert valid.registry_secret == "acme-ghcr"
    for kwargs in (
        {"registry_secret": "acme-ghcr"},
        {"docker_image": "ghcr.io/acme/task:v1", "registry_secret": ""},
        {"docker_image": "ghcr.io/acme/task:v1", "registry_secret": "bad name"},
        {"docker_image": "ghcr.io/acme/task:v1", "registry_secret": "acme#password"},
    ):
        with pytest.raises(ValidationError):
            EnvironmentConfig(**kwargs)


@pytest.mark.description("Registry lookup keys derive from the image host and default to Docker Hub.")
@pytest.mark.parametrize(
    ("image", "name"),
    [
        ("GHCR.IO/acme/task:v1", "registry-ghcr-io"),
        ("LocalRegistry/acme/task:v1", "registry-localregistry"),
        ("index.docker.io/acme/task:v1", "registry-index-docker-io"),
        ("myorg/task:v1", "registry-docker-io"),
        ("registry.example:5000/acme/task:v1", "registry-registry-example-5000"),
    ],
)
def test_default_registry_secret_name(image: str, name: str) -> None:
    assert default_registry_secret_name(image) == name


@pytest.mark.description("An image uses its exact matching registry secret or pulls anonymously if none is saved.")
async def test_resolve_registry_auth_automatically() -> None:
    reader = secret_reader(
        FakeSecretStore({"registry-ghcr-io": {"registry": "ghcr.io", "username": "bot", "password": "token"}}),
        lambda name: [name],
    )

    auth = await resolve_registry_auth_for_image(None, "ghcr.io/acme/task:v1", reader, "environment")
    missing = await resolve_registry_auth_for_image(None, "myorg/task:v1", reader, "environment")

    assert auth == RegistryAuth(registry="ghcr.io", username="bot", password="token", kind="ghcr")
    assert missing is None


@pytest.mark.description("An automatic Docker Hub login accepts aliases without renaming the saved secret.")
async def test_auto_match_accepts_docker_hub_alias() -> None:
    reader = secret_reader(
        FakeSecretStore(
            {"registry-index-docker-io": {"registry": "registry-1.docker.io", "username": "bot", "password": "token"}}
        ),
        lambda name: [name],
    )

    auth = await resolve_registry_auth_for_image(None, "index.docker.io/acme/task:v1", reader, "environment")

    assert auth == RegistryAuth(registry="registry-1.docker.io", username="bot", password="token")


@pytest.mark.description("An optional secret reader can return no value to allow an anonymous pull.")
async def test_auto_match_handles_a_reader_returning_none() -> None:
    async def read_secret(_name: str) -> str | None:
        return None

    assert await resolve_registry_auth_for_image(None, "ghcr.io/acme/task:v1", read_secret, "environment") is None


@pytest.mark.description("An automatic match rejects credentials declared for a different host with the same key.")
async def test_auto_match_rejects_a_registry_host_collision() -> None:
    reader = secret_reader(
        FakeSecretStore({"registry-a-b-test": {"registry": "a-b.test", "username": "bot", "password": "token"}}),
        lambda name: [name],
    )

    with pytest.raises(SecretConfigurationError, match="must specify the image's registry host"):
        await resolve_registry_auth_for_image(None, "a.b-test/org/task:v1", reader, "environment")


@pytest.mark.description(
    "Malformed registry secrets explain how to save credentials without exposing the stored value."
)
@pytest.mark.parametrize("value", ["a-raw-token", {"username": "bot"}])
async def test_registry_secret_shape_error(value: SecretValue) -> None:
    reader = secret_reader(FakeSecretStore({"creds": value}), lambda name: [name])

    with pytest.raises(SecretConfigurationError, match="must be a JSON object with 'username' and 'password'") as error:
        await resolve_registry_auth("creds", "ghcr.io/acme/task:v1", reader, "environment")

    assert "valkyrie registry add" in str(error.value)
    assert "a-raw-token" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.description(
    "resolve_registry_auth resolves explicit and inferred fields, supports ecr_role, and reports missing secrets."
)
async def test_resolve_registry_auth_cases() -> None:
    store = FakeSecretStore(
        {
            "ghcr-creds": {"username": "bot", "password": "ghp_secret"},
            "ecr-role": {"username": "arn:aws:iam::123456789012:role/pull", "kind": "ecr_role"},
            "custom": {
                "registry": "registry.internal.example",
                "username": "ci",
                "password": "pw",
                "kind": "basic",
            },
            "bad-kind": {"username": "ci", "password": "pw", "kind": "unknown"},
        }
    )
    reader = secret_reader(store, lambda name: [name])

    ghcr = await resolve_registry_auth("ghcr-creds", "ghcr.io/acme/app:1", reader, "[environment].registry_secret")
    assert (ghcr.registry, ghcr.username, ghcr.password, ghcr.kind) == ("ghcr.io", "bot", "ghp_secret", "ghcr")

    ecr = await resolve_registry_auth(
        "ecr-role",
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/acme/app:1",
        reader,
        "[environment].registry_secret",
    )
    assert (ecr.registry, ecr.username, ecr.password, ecr.kind) == (
        "123456789012.dkr.ecr.us-east-1.amazonaws.com",
        "arn:aws:iam::123456789012:role/pull",
        None,
        "ecr_role",
    )

    custom = await resolve_registry_auth("custom", "ubuntu:24.04", reader, "[environment].registry_secret")
    assert (custom.registry, custom.username, custom.password, custom.kind) == (
        "registry.internal.example",
        "ci",
        "pw",
        "basic",
    )

    with pytest.raises(SecretConfigurationError):
        await resolve_registry_auth("bad-kind", "ghcr.io/acme/app:1", reader, "[environment].registry_secret")

    with pytest.raises(SecretNotFoundError):
        await resolve_registry_auth("missing", "ghcr.io/acme/app:1", reader, "[environment].registry_secret")

    with pytest.raises(SecretConfigurationError):
        await resolve_registry_auth("ghcr-creds", "ghcr.io/acme/app:1", None, "[environment].registry_secret")


@pytest.mark.parametrize(("supports_private_registries", "explicit"), [(True, False), (False, False), (False, True)])
@pytest.mark.description("Only providers with private registry support receive implicit task and verifier credentials.")
async def test_dataset_task_registry_capability(
    tmp_path: Path, supports_private_registries: bool, explicit: bool
) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "instruction.md").write_text("Solve the task.\n")
    reference = 'registry_secret = "explicit"\n' if explicit else ""
    (task_dir / "task.toml").write_text(
        f'[environment]\ndocker_image = "ghcr.io/acme/task:v1"\n{reference}'
        '[verifier]\nenvironment_mode = "separate"\n'
        f'[verifier.environment]\ndocker_image = "ghcr.io/acme/verifier:v1"\n{reference}'
    )
    (task_dir / "tests").mkdir()
    (task_dir / "tests" / "test.sh").write_text("#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n")
    credentials: SecretValue = {"registry": "ghcr.io", "username": "pull-bot", "password": "test-password"}
    store = FakeSecretStore({"explicit": credentials, "registry-ghcr-io": credentials})
    reader = AsyncMock(side_effect=secret_reader(store, lambda name: [name]))

    async with DatasetTaskService(
        LocalFolderSource(tmp_path), read_secret=reader, auto_registry_auth=supports_private_registries
    ) as service:
        resolved = await service._task("task")

    assert isinstance(resolved.response.source, ImageSource)
    if supports_private_registries or explicit:
        assert resolved.response.source.registry_auth is not None
        assert resolved.verifier_registry_auth is not None
        assert resolved.response.source.registry_auth.username == resolved.verifier_registry_auth.username == "pull-bot"
    else:
        assert resolved.response.source.registry_auth is None
        assert resolved.verifier_registry_auth is None
        reader.assert_not_called()


def _write_registry_task(task: Path, config: str) -> None:
    (task / "tests").mkdir(parents=True)
    (task / "tests" / "test.sh").write_text("#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n")
    (task / "instruction.md").write_text("Solve the task.")
    (task / "task.toml").write_text(config)


@pytest.mark.description("A regrade reads credentials only for the agent or verifier image its separate verifier uses.")
@pytest.mark.parametrize("own_image", [False, True])
async def test_regrade_resolves_selected_image_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_image: bool
) -> None:
    monkeypatch.setattr("tracker.clients.dataset_tasks.image_config", AsyncMock(return_value=None))
    _write_registry_task(
        tmp_path / "task",
        '[environment]\ndocker_image = "ghcr.io/acme/agent:v1"\nregistry_secret = "agent"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
        + (
            '[verifier.environment]\ndocker_image = "ghcr.io/acme/verifier:v1"\nregistry_secret = "verifier"\n'
            if own_image
            else ""
        ),
    )
    selected = "verifier" if own_image else "agent"
    reader = AsyncMock(
        side_effect=secret_reader(
            FakeSecretStore({selected: {"username": selected, "password": "test-password"}}), lambda name: [name]
        )
    )
    async with DatasetTaskService(LocalFolderSource(tmp_path), read_secret=reader, regrade_only=True) as service:
        assert not await service.regrade_requirements(["task"])
        assert {call.args[0].split("#")[0] for call in reader.await_args_list} == {selected}
        reader.reset_mock()
        resolved = await service._task("task")  # pyright: ignore[reportPrivateUsage]

    assert isinstance(resolved.response.source, ImageSource)
    if own_image:
        assert resolved.response.source.registry_auth is None
        assert resolved.verifier_image is not None
        assert isinstance(resolved.verifier_image.source, ImageSource)
        auth = resolved.verifier_image.source.registry_auth
    else:
        assert resolved.verifier_image is None
        auth = resolved.response.source.registry_auth
    assert auth is not None and auth.username == selected
    assert resolved.secret_values == ["test-password"]
    assert {call.args[0].split("#")[0] for call in reader.await_args_list} == {selected}


@pytest.mark.description("Regrade preflight rejects a missing registry secret for an inherited agent image.")
async def test_regrade_requirements_rejects_missing_inherited_registry_secret(tmp_path: Path) -> None:
    _write_registry_task(
        tmp_path / "task",
        '[environment]\ndocker_image = "ghcr.io/acme/agent:v1"\nregistry_secret = "agent"\n'
        '[verifier]\nenvironment_mode = "separate"\n',
    )
    async with DatasetTaskService(
        LocalFolderSource(tmp_path),
        read_secret=secret_reader(FakeSecretStore({}), lambda name: [name]),
        regrade_only=True,
    ) as service:
        with pytest.raises(SecretNotFoundError, match=r"\[environment\]\.registry_secret"):
            await service.regrade_requirements(["task"])


@pytest.mark.description("A step keeps task verifier credentials for an inherited image and applies its own resources.")
async def test_step_resource_override_inherits_image_credentials(tmp_path: Path) -> None:
    task = tmp_path / "task"
    _write_registry_task(
        task,
        '[environment]\ndocker_image = "ghcr.io/acme/agent:v1"\n'
        '[verifier.environment]\ndocker_image = "ghcr.io/acme/verifier:v1"\nregistry_secret = "verifier"\n'
        '[[steps]]\nname = "one"\n[steps.verifier.environment]\ncpus = 3\n',
    )
    (task / "steps" / "one").mkdir(parents=True)
    (task / "steps" / "one" / "instruction.md").write_text("Solve this step.")
    reader = secret_reader(
        FakeSecretStore({"verifier": {"username": "verifier", "password": "test-password"}}), lambda name: [name]
    )
    async with DatasetTaskService(LocalFolderSource(tmp_path), read_secret=reader) as service:
        resolved = await service._task("task")  # pyright: ignore[reportPrivateUsage]

    step = resolved.steps["one"]
    assert step.verifier.environment is not None and step.verifier.environment.cpus == 3
    assert step.verifier_registry_auth is not None and step.verifier_registry_auth.username == "verifier"
    assert resolved.secret_values == ["test-password"]


@pytest.mark.description("A public non-root image with auto-matched credentials keeps root setup and its agent user.")
async def test_public_image_user_with_registry_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_registry_task(
        tmp_path / "task",
        '[environment]\ndocker_image = "ghcr.io/acme/agent:v1"\n',
    )
    registry = AsyncMock(return_value=ImageConfig("1000:1000", None))
    monkeypatch.setattr("tracker.clients.dataset_tasks.image_config", registry)
    reader = secret_reader(
        FakeSecretStore(
            {"registry-ghcr-io": {"registry": "ghcr.io", "username": "agent", "password": "test-password"}}
        ),
        lambda name: [name],
    )
    async with DatasetTaskService(LocalFolderSource(tmp_path), read_secret=reader, auto_registry_auth=True) as service:
        response = await service.retrieve_task("task")
        assert isinstance(response, TaskFolderResponse)
        assert response.agent_user == response.image_user == "1000:1000"
        assert isinstance(response.source, DockerfileSource)
        assert Path(response.source.dockerfile).read_text() == "FROM ghcr.io/acme/agent:v1\nUSER root\n"
    registry.assert_awaited_once_with("ghcr.io/acme/agent:v1")


@pytest.mark.description("A private local Docker image keeps its authenticated source and original agent user.")
async def test_private_docker_image_user(tmp_path: Path) -> None:
    _write_registry_task(
        tmp_path / "task",
        '[environment]\ndocker_image = "ghcr.io/acme/agent:v1"\nregistry_secret = "agent"\n',
    )
    docker = MagicMock(spec=DockerSandboxProvider)
    docker.image_user = AsyncMock(return_value="1000:1000")
    reader = secret_reader(
        FakeSecretStore({"agent": {"username": "agent", "password": "test-password"}}), lambda name: [name]
    )
    async with DatasetTaskService(LocalFolderSource(tmp_path), read_secret=reader, local_docker=docker) as service:
        response = await service.retrieve_task("task")

    assert isinstance(response, TaskFolderResponse)
    assert isinstance(response.source, DockerRootImageSource)
    auth = response.source.registry_auth
    assert auth == RegistryAuth(registry="ghcr.io", username="agent", password="test-password", kind="ghcr")
    docker.image_user.assert_awaited_once_with(ImageSource(image="ghcr.io/acme/agent:v1", registry_auth=auth))
    assert response.agent_user == response.image_user == "1000:1000"


@pytest.mark.asyncio
@pytest.mark.description(
    "DatasetTaskService attaches resolved RegistryAuth to task and verifier ImageSources and strips DB output."
)
async def test_dataset_task_service_attaches_registry_auth(tmp_path: Path) -> None:
    task_dir = tmp_path / "private-task"
    task_dir.mkdir()
    (task_dir / "instruction.md").write_text("Solve the task.\n")
    (task_dir / "task.toml").write_text(
        "\n".join(
            [
                "[environment]",
                'docker_image = "ghcr.io/acme/private-task:v1"',
                'registry_secret = "acme-ghcr"',
                "[verifier]",
                'environment_mode = "separate"',
                "[verifier.environment]",
                'docker_image = "ghcr.io/acme/private-verifier:v1"',
                'registry_secret = "acme-verifier-ghcr"',
            ]
        )
        + "\n"
    )
    tests_dir = task_dir / "tests"
    tests_dir.mkdir()
    (tests_dir / "test.sh").write_text("#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n")

    store = FakeSecretStore(
        {
            "acme-ghcr": {"username": "pull-bot", "password": "super-secret-password"},
            "acme-verifier-ghcr": {"username": "verifier-bot", "password": "verifier-secret-password"},
        }
    )
    service = DatasetTaskService(
        LocalFolderSource(tmp_path),
        read_secret=secret_reader(store, lambda name: [name]),
    )
    resolved = await service._task("private-task")
    source: Any = resolved.response.source
    assert isinstance(source, ImageSource)
    assert source.registry_auth is not None
    assert source.registry_auth.registry == "ghcr.io"
    assert source.registry_auth.username == "pull-bot"
    assert source.registry_auth.password == "super-secret-password"
    assert source.registry_auth.kind == "ghcr"
    assert "super-secret-password" in resolved.secret_values
    assert resolved.verifier_registry_auth is not None
    assert resolved.verifier_registry_auth.username == "verifier-bot"
    assert "verifier-secret-password" in resolved.secret_values

    native_output = ActiveNativeOutput(
        attempt_started_at=datetime.now(UTC),
        sandbox_id="sb_1",
        runtime_source=source,
        output_path="/workspace/out.json",
    )
    assert isinstance(native_output.runtime_source, ImageSource)
    assert native_output.runtime_source.registry_auth is None
    assert "super-secret-password" not in str(native_output.model_dump(mode="json"))

    provider = MagicMock()
    created_requests: list[Any] = []

    async def capture_create(request: Any) -> Any:
        created_requests.append(request)
        raise RuntimeError("stop-after-create")

    provider.create_sandbox = AsyncMock(side_effect=capture_create)
    config = service._config("private-task", task_dir)
    with pytest.raises(RuntimeError, match="stop-after-create"):
        await grade_separately(
            "private-task",
            config,
            {},
            {},
            tests_dir,
            {},
            source,
            None,
            provider,
            [],
            [],
            verifier_registry_auth=resolved.verifier_registry_auth,
        )
    assert len(created_requests) == 1
    assert isinstance(created_requests[0].source, ImageSource)
    assert created_requests[0].source.registry_auth == RegistryAuth(
        registry="ghcr.io",
        username="verifier-bot",
        password="verifier-secret-password",
        kind="ghcr",
    )
