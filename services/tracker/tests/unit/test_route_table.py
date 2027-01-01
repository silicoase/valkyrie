import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest


@pytest.mark.description("Importing an app builds its route table, so no request pays for it.")
@pytest.mark.parametrize("module", ["main", "tracker.executor.control_app"])
def test_route_table_is_built_at_import(module: str) -> None:
    script = dedent(f"""
        from fastapi.routing import _IncludedRouter
        from fastapi.testclient import TestClient

        from {module} import app

        def build_on_request(*_):
            raise AssertionError("route table built on a request")

        _IncludedRouter._build_effective_context = build_on_request
        response = TestClient(app, base_url="http://localhost").get("/no-such-path")
        assert response.status_code == 404, response.text
    """)

    result = subprocess.run(
        [sys.executable, "-c", script], cwd=Path(__file__).parents[2], capture_output=True, text=True
    )

    assert result.returncode == 0, result.stderr
