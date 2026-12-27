# Private registry example

Before pointing a full dataset at your private registry, use this hello-world task to check that Valkyrie can pull and run an image from it.

1. To give the task an image to pull, build and push the example image from the repository root. Replace `REGISTRY_NAMESPACE` with the GitHub user or organization that owns the private package.

   ```bash
   IMAGE=ghcr.io/REGISTRY_NAMESPACE/valkyrie-private-registry-example:v1

   docker login ghcr.io

   docker build --platform linux/amd64 --tag "$IMAGE" \
     ./examples/datasets/private-registry/image

   docker push "$IMAGE"
   ```

2. To let Valkyrie pull the image, replace `REGISTRY_USERNAME` with the username for your pull-only token and enter the token when prompted.

   ```bash
   valkyrie registry add --registry ghcr.io --username REGISTRY_USERNAME
   ```

3. To point the task at your image, set `[environment].docker_image` in [`private-registry-hello/task.toml`](private-registry-hello/task.toml) to the image's full name. If you used a custom secret name, set `[environment].registry_secret` to the reference printed by the CLI.
4. Once the task points to your image, push the dataset and run the included solution with a connected Modal provider.

   ```bash
   valkyrie dataset push examples/private-registry \
     ./examples/datasets/private-registry --tag v1

   valkyrie run start --agent oracle --dataset examples/private-registry@v1 \
     --provider modal --follow
   ```

5. To confirm the task used your image, check the grade for `private-registry-hello`. A reward of `1` means the verifier found the image's marker file and the output `Hello, world!`.
