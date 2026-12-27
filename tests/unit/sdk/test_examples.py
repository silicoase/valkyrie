import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from valkyrie.sdk.harbor_dataset import dataset_problems
from valkyrie.sdk.metric_script import read_metric_script
from valkyrie.sdk.models.agents import AgentContract
from valkyrie.sdk.task_archive import find_task_folders, task_problems

EXAMPLES = Path(__file__).parents[3] / "examples"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.description("Built-in example agents and datasets.")
class TestExamples:
    @pytest.mark.description("Every example agent contract parses and declares an optional ATIF trace artifact.")
    @pytest.mark.parametrize("agent_name", ["opencode", "custom-harness"])
    def test_example_agent_contracts(self, agent_name: str) -> None:
        contract = AgentContract.from_directory(EXAMPLES / "agents" / agent_name)
        assert contract.name == agent_name
        assert "{problem_statement_path}" in contract.run_cmd
        trace = next(
            artifact
            for artifact in contract.output_artifacts
            if not isinstance(artifact, str) and artifact.path == "atif/trajectory.json"
        )
        assert trace.source == f"/logs/{agent_name}/atif/trajectory.json"
        assert not trace.required

    @pytest.mark.description("Every example dataset passes task folder discovery, packing checks, and metric checks.")
    @pytest.mark.parametrize(
        ("relative_path", "expected_tasks"),
        [
            ("hello", ["hello-world"]),
            ("datasets/opencode-llm-judge", ["incident-postmortem", "refactor-ttl-cache"]),
            ("datasets/custom-harness-eval", ["fix-csv-aggregator", "fix-rate-limiter"]),
            ("datasets/harbor-project", ["json-schema-validator", "log-parser"]),
            ("datasets/private-registry", ["private-registry-hello"]),
        ],
    )
    def test_example_datasets(self, relative_path: str, expected_tasks: list[str]) -> None:
        root = EXAMPLES / relative_path
        folders = find_task_folders(root)
        assert sorted(folders) == expected_tasks
        for folder in folders.values():
            assert task_problems(folder) == []
        read_metric_script(root)

    @pytest.mark.description("The Harbor project example satisfies the Harbor dataset standard checks.")
    def test_harbor_project_passes_dataset_check(self, tmp_path: Path) -> None:
        copy = tmp_path / "harbor-project"
        shutil.copytree(EXAMPLES / "datasets/harbor-project", copy)
        for test_script in copy.glob("*/tests/test.sh"):
            test_script.chmod(0o755)
        assert dataset_problems(copy) == []

    @pytest.mark.description("The custom harness never sends OPENAI_API_KEY to a custom base URL.")
    def test_custom_harness_base_url_requires_custom_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _load_module("example_custom_harness_endpoint", EXAMPLES / "agents/custom-harness/harness.py")
        monkeypatch.setenv("OPENAI_API_KEY", "openai-secret")
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="CUSTOM_API_KEY"):
            harness.resolve_endpoint("openai/gpt-4o", "https://custom.example.com/v1")

    @pytest.mark.description("The custom harness rollout executes tool calls, stops on finish, and writes artifacts.")
    def test_custom_harness_rollout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = _load_module("example_custom_harness", EXAMPLES / "agents/custom-harness/harness.py")
        target = tmp_path / "out.txt"
        responses = iter(
            [
                {
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {
                                            "name": "write_file",
                                            "arguments": json.dumps({"path": str(target), "content": "ok"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
                {
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-2",
                                        "type": "function",
                                        "function": {
                                            "name": "finish",
                                            "arguments": json.dumps({"summary": "wrote file"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
            ]
        )
        monkeypatch.setattr(harness, "chat_completion", lambda *_args, **_kwargs: next(responses))
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")

        summary = harness.run_rollout(
            problem_statement="Write ok",
            task_id="smoke-1",
            model="openai/gpt-4o",
            max_turns=5,
            temperature=0.0,
            base_url="",
            logs_dir=tmp_path / "logs",
        )

        assert target.read_text(encoding="utf-8") == "ok"
        assert summary["turns"] == 2
        assert summary["tool_calls"] == 2
        assert summary["stop_reason"] == "finish_tool"
        assert (tmp_path / "logs/trajectory.json").is_file()
        assert (tmp_path / "logs/summary.json").is_file()

        trace = json.loads((tmp_path / "logs/atif/trajectory.json").read_text(encoding="utf-8"))
        assert trace["schema_version"] == "ATIF-v1.7"
        assert trace["session_id"] == "smoke-1"
        assert trace["agent"] == {"name": "custom-harness", "version": "1"}
        steps = trace["steps"]
        assert [(step["step_id"], step["source"]) for step in steps] == [
            (1, "system"),
            (2, "user"),
            (3, "agent"),
            (4, "agent"),
        ]
        assert steps[1]["message"] == "Write ok"
        assert steps[2]["message"] == ""
        assert steps[2]["tool_calls"] == [
            {
                "tool_call_id": "call-1",
                "function_name": "write_file",
                "arguments": {"path": str(target), "content": "ok"},
            }
        ]
        assert steps[2]["observation"]["results"][0]["source_call_id"] == "call-1"

    @pytest.mark.description("The OpenCode export links tool results and skips empty or malformed sessions.")
    @pytest.mark.parametrize("session_kind", ["normal", "empty", "malformed"])
    def test_opencode_atif_export(self, session_kind: str) -> None:
        jq = shutil.which("jq")
        if jq is None:
            pytest.skip("jq is required to run the OpenCode converter.")
        session = {
            "info": {"id": "test-session", "version": "1"},
            "messages": [
                {"info": {"role": "user"}, "parts": [{"type": "text", "text": "Read the file."}]},
                {
                    "info": {"role": "assistant"},
                    "parts": [
                        {
                            "type": "tool",
                            "callID": "read-1",
                            "tool": "read",
                            "state": {"input": {"path": "test.txt"}, "output": "ok"},
                        }
                    ],
                },
            ],
        }
        payload = {"normal": json.dumps(session), "empty": '{"messages":[]}', "malformed": "{"}[session_kind]
        result = subprocess.run(
            [jq, "-e", "--arg", "session_id", "fallback", "-f", str(EXAMPLES / "agents/opencode/atif.jq")],
            input=payload,
            text=True,
            capture_output=True,
            check=False,
        )

        if session_kind != "normal":
            assert result.returncode != 0
            assert not result.stdout
            return

        assert result.returncode == 0, result.stderr
        trace = json.loads(result.stdout)
        assert trace["schema_version"] == "ATIF-v1.7"
        assert trace["session_id"] == "test-session"
        assert trace["agent"] == {"name": "opencode", "version": "1"}
        assert trace["steps"] == [
            {"step_id": 1, "source": "user", "message": "Read the file."},
            {
                "step_id": 2,
                "source": "agent",
                "message": "",
                "tool_calls": [{"tool_call_id": "read-1", "function_name": "read", "arguments": {"path": "test.txt"}}],
                "observation": {"results": [{"source_call_id": "read-1", "content": "ok"}]},
            },
        ]

    @pytest.mark.description("The LLM judge verifier aggregates criterion verdicts and writes reward outputs.")
    def test_llm_judge_verifier(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        judge = _load_module(
            "example_llm_judge",
            EXAMPLES / "datasets/opencode-llm-judge/refactor-ttl-cache/tests/judge.py",
        )
        sample_file = tmp_path / "cache.py"
        sample_file.write_text("import time\n", encoding="utf-8")
        rubric_path = tmp_path / "rubric.json"
        rubric_path.write_text(
            json.dumps(
                {
                    "files": [str(sample_file)],
                    "criteria": [
                        {"id": "c1", "description": "first"},
                        {"id": "c2", "description": "second"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        verdicts = iter([(1, "pass"), (0, "fail")])
        monkeypatch.setattr(judge, "call_judge", lambda *_args, **_kwargs: next(verdicts))
        monkeypatch.setenv("MODEL_GATEWAY_URL", "https://gateway.example.com")
        monkeypatch.setenv("MODEL_GATEWAY_API_KEY", "token")

        reward = judge.evaluate(rubric_path, tmp_path / "out")

        assert reward == 0.5
        assert (tmp_path / "out/reward.txt").read_text(encoding="utf-8").strip() == "0.5000"
        assert json.loads((tmp_path / "out/reward.json").read_text(encoding="utf-8")) == {"reward": 0.5}
        details = json.loads((tmp_path / "out/judge_details.json").read_text(encoding="utf-8"))
        assert [check["result"] for check in details["checks"]] == [1, 0]
