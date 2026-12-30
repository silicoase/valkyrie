# Ultimatum Game

Two independently selected agents split $10 in one native Valkyrie task. The proposer offers a whole dollar amount and the responder accepts or rejects it.

- Both programs start together in separate Compose services. The responder waits for the proposer to publish the offer.
- The proposer writes to a volume that the responder can only read. The responder writes its decision in its own service.
- The benchmark grades the pair once. The score is 1 for agreement and 0 for rejection, with both payoffs in the result metadata.
- An invalid offer or a decision that names a different amount fails grading. These scripted agents assume the other player follows the rules.

## Try it locally

From the repository root, run the Docker integration test with Docker Compose available. It uses the host Docker daemon and needs no model credentials.

```sh
(cd services/tracker && uv run --frozen python -m pytest -q tests/integration/docker/test_ultimatum.py)
```

| Offer | Minimum | Decision | Proposer | Responder |
| --- | --- | --- | --- | --- |
| $3 | $3 | Accept | $7 | $3 |
| $3 | $4 | Reject | $0 | $0 |

## Run through Tracker

Use a Tracker and CLI with agent slots enabled. Choose a provider that supports nested Docker and can pull the images in [service.py](service.py) and [compose.yaml](compose.yaml).

1. Start the benchmark service where Tracker can reach it. For a Tracker on the same machine, run this from the repository root.

   ```sh
   uv run uvicorn examples.ultimatum.service:app --port 8001
   ```

2. In a second terminal, register the service and upload both packages. The commands replace any existing service or agent aliases with these names.

   ```sh
   uv run valk benchmark service set ultimatum http://localhost:8001
   uv run valk agent push examples/ultimatum/proposer
   uv run valk agent push examples/ultimatum/responder
   ```

3. Set `PROVIDER` to your configured nested Docker provider. Valkyrie's local Docker provider cannot run nested Docker.

   ```sh
   uv run valk run start --benchmark ultimatum --provider "$PROVIDER" \
     --slot proposer offer --slot responder threshold \
     --slot-kwarg proposer amount 3 --slot-kwarg responder minimum 3
   ```

Change `minimum` to 4 for a rejection. To use a model, replace the corresponding scripted package with a published agent that accepts a model and set `--slot-model SLOT MODEL`.
