# Custom harness rollout loop example

Reference Valkyrie agent implementing a minimal, stdlib-only multi-turn tool-use rollout loop.

## Push and run

```bash
valk agent push ./examples/agents/custom-harness

valk run start --agent custom-harness --dataset ./examples/datasets/custom-harness-eval \
  --model openai/gpt-4o -k max_turns 15 -k temperature 0.0 --follow
```

## Custom model endpoints

- Pass `-k base_url https://your-endpoint.example.com/v1` and `-s CUSTOM_API_KEY YOUR_SECRET` to evaluate any OpenAI-compatible server.
- Without `base_url`, the harness uses `MODEL_GATEWAY_URL` and `MODEL_GATEWAY_API_KEY` when present, or falls back to `OPENAI_API_KEY`.

## Inspect a run

- To see which tools the harness called and what they returned, [open the task's Trace tab](https://docs.valkyrie.vals.ai/runs/results-and-outputs#view-a-task-trace). It reads the ATIF v1.7 file at `atif/trajectory.json`.
- The raw messages and summary remain available under `custom-harness/` in the task's files.
- To add traces to a different harness, follow [Export a task trace](https://docs.valkyrie.vals.ai/agents/package-an-agent#export-a-task-trace).
