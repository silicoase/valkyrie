_DOCKER_HUB_ALIASES = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})


def image_registry_host(image: str) -> str:
    first, separator, _ = image.partition("/")
    if separator and ("." in first or ":" in first or first == "localhost" or first != first.lower()):
        return first.lower()
    return "docker.io"


def registry_hosts_match(left: str, right: str) -> bool:
    left, right = left.lower(), right.lower()
    return left == right or (left in _DOCKER_HUB_ALIASES and right in _DOCKER_HUB_ALIASES)
