# OpenCode agent example

Reference Valkyrie agent contract that runs [OpenCode](https://github.com/anomalyco/opencode) inside a task sandbox.

## Push and run

```bash
valk agent push ./examples/agents/opencode

valk run start --agent opencode --dataset ./examples/datasets/opencode-llm-judge \
  --model anthropic/claude-sonnet-4-6 -s ANTHROPIC_API_KEY ANTHROPIC_API_KEY --follow
```

## Configuration

- Pass `--model` as `provider/model`, such as `anthropic/claude-sonnet-4-6` or `openai/gpt-4o`.
- Pass `-k variant high` to set reasoning effort when supported by the provider.
- When `MODEL_GATEWAY_URL` and `MODEL_GATEWAY_API_KEY` are set, requests route through the Valkyrie Model Gateway automatically.
- Otherwise, pass your provider key with `-s`, such as `-s ANTHROPIC_API_KEY ANTHROPIC_API_KEY`.

## Inspect a run

- To see OpenCode's steps and tool results, [open the task's Trace tab](https://docs.valkyrie.vals.ai/runs/results-and-outputs#view-a-task-trace). When OpenCode exports a session with steps, this example writes ATIF v1.7 to `atif/trajectory.json`.
- The native events, session export, and summary remain available under `opencode/` in the task's files.
- To add traces to a different agent, follow [Export a task trace](https://docs.valkyrie.vals.ai/agents/package-an-agent#export-a-task-trace).
