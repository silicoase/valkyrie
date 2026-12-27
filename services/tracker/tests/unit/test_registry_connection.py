from collections.abc import AsyncIterator, Mapping

import httpx
import pytest

from tracker.runtime.secrets import SecretValue
from tracker.services.registries import check_registry_secret


@pytest.mark.description("The registry test checks Docker Hub credentials at its trusted Bearer token endpoint.")
@pytest.mark.parametrize("status", [200, 401])
@pytest.mark.parametrize("host", ["docker.io", "index.docker.io"])
async def test_bearer_registry_auth(status: int, host: str) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "registry-1.docker.io":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="https://auth.docker.io/token",service="registry.docker.io"'
                },
            )
        return httpx.Response(status, json={"token": "registry-token"})

    result = await check_registry_secret(
        "registry-docker-io",
        {"registry": host, "username": "example", "password": "test-value"},
        transport=httpx.MockTransport(handle),
    )

    assert result.ok is (status == 200)
    assert result.registry == host
    assert "test-value" not in result.model_dump_json()
    assert "registry-token" not in result.model_dump_json()
    assert [str(request.url) for request in requests] == [
        "https://registry-1.docker.io/v2/",
        "https://auth.docker.io/token?service=registry.docker.io",
    ]
    assert "authorization" not in requests[0].headers
    assert requests[1].headers["authorization"] == "Basic ZXhhbXBsZTp0ZXN0LXZhbHVl"


@pytest.mark.description("A Bearer realm keeps its query parameters and uses the advertised service when present.")
@pytest.mark.parametrize(("service", "expected_service"), [("", "original"), (',service="registry"', "registry")])
async def test_bearer_realm_query(service: str, expected_service: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Bearer realm="https://registry.example.com/token?tenant=one&service=original"' + service
                    )
                },
            )
        assert request.url.path == "/token"
        assert request.url.params.get_list("tenant") == ["one"]
        assert request.url.params.get_list("service") == [expected_service]
        assert "authorization" in request.headers
        return httpx.Response(200, json={"access_token": "registry-token"})

    result = await check_registry_secret(
        "registry-example",
        {"registry": "registry.example.com", "username": "example", "password": "test-value"},
        transport=httpx.MockTransport(handle),
    )

    assert result.ok


@pytest.mark.description(
    "A successful Bearer endpoint status without a nonempty string token does not verify credentials."
)
@pytest.mark.parametrize(
    "body", [b"", b"<html>Sign in</html>", b"[]", b"{}", b'{"token": 1, "access_token": " "}', b" " * 65537]
)
async def test_bearer_response_requires_token(body: bytes) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/":
            return httpx.Response(
                401, headers={"WWW-Authenticate": 'Bearer realm="https://registry.example.com/token"'}
            )
        return httpx.Response(200, content=body)

    result = await check_registry_secret(
        "registry-example",
        {"registry": "registry.example.com", "username": "example", "password": "test-value"},
        transport=httpx.MockTransport(handle),
    )

    assert not result.ok
    assert "did not return a valid token" in result.message


@pytest.mark.description(
    "The Bearer token exchange requests identity encoding and rejects compressed bodies without reading them."
)
async def test_bearer_response_rejects_compression() -> None:
    body_read = False

    class CompressedResponseStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal body_read
            body_read = True
            yield b""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/":
            return httpx.Response(
                401, headers={"WWW-Authenticate": 'Bearer realm="https://registry.example.com/token"'}
            )
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=CompressedResponseStream())

    result = await check_registry_secret(
        "registry-example",
        {"registry": "registry.example.com", "username": "example", "password": "test-value"},
        transport=httpx.MockTransport(handle),
    )

    assert not result.ok
    assert "did not return a valid token" in result.message
    assert not body_read


@pytest.mark.description("The registry test sends Basic credentials only after the same host challenges for them.")
async def test_basic_registry_auth() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://registry.example.com/v2/"
        if "authorization" not in request.headers:
            return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="registry"'})
        assert request.headers["authorization"] == "Basic ZXhhbXBsZTp0ZXN0LXZhbHVl"
        return httpx.Response(200)

    result = await check_registry_secret(
        "registry-example",
        {"registry": "registry.example.com", "username": "example", "password": "test-value"},
        transport=httpx.MockTransport(handle),
    )

    assert result.ok


@pytest.mark.description("An invalid registry secret or an IAM role never triggers an HTTP request.")
@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("test-value", "Save a registry host"),
        ({"username": "example", "password": "test-value"}, "Save a registry host"),
        ({"registry": "registry.example.com", "username": "example", "kind": "ecr_role"}, "can assume the role"),
    ],
)
async def test_registry_credentials_without_http(value: SecretValue, message: str) -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected network request.")

    result = await check_registry_secret("registry-example", value, transport=httpx.MockTransport(handle))

    assert not result.ok
    assert message in result.message
    assert "test-value" not in result.model_dump_json()


@pytest.mark.description("Anonymous success and untrusted token destinations do not verify or receive credentials.")
@pytest.mark.parametrize(
    ("status", "headers", "message"),
    [
        (200, {}, "without credentials"),
        (
            401,
            {"WWW-Authenticate": 'Bearer realm="https://other.example.com/token?tenant=one"'},
            "No credentials were sent",
        ),
        (
            401,
            {"WWW-Authenticate": 'Bearer realm="http://registry.example.com/token?tenant=one"'},
            "No credentials were sent",
        ),
        (302, {"Location": "https://other.example.com/v2/"}, "HTTP 302"),
    ],
)
async def test_registry_checks_without_sending_credentials(
    status: int, headers: Mapping[str, str], message: str
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://registry.example.com/v2/"
        assert "authorization" not in request.headers
        return httpx.Response(status, headers=headers)

    result = await check_registry_secret(
        "registry-example",
        {"registry": "registry.example.com", "username": "example", "password": "test-value"},
        transport=httpx.MockTransport(handle),
    )

    assert not result.ok
    assert message in result.message
