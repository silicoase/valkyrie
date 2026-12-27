import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from time import monotonic

IMAGES = Path(__file__).resolve().parents[1] / "docs" / "images"
OUTPUT = IMAGES / "private-registry-workflow.png"
PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Private registry workflow renderer</title>
<link rel="icon" href="data:,">
<p id="status">Rendering private registry workflow…</p>
<script>
window.EXCALIDRAW_ASSET_PATH =
  "https://cdn.jsdelivr.net/npm/@excalidraw/excalidraw@0.18.0/dist/prod/";
</script>
<script type="importmap">
{
  "imports": {
    "react": "https://esm.sh/react@19.0.0",
    "react-dom": "https://esm.sh/react-dom@19.0.0",
    "react/jsx-runtime": "https://esm.sh/react@19.0.0/jsx-runtime"
  }
}
</script>
<script type="module">
import { convertToExcalidrawElements, exportToBlob }
  from "https://esm.sh/@excalidraw/excalidraw@0.18.0?external=react,react-dom";

const ink = "#172d49";
const muted = "#39516b";
const blue = "#255fb8";
const colors = {
  docker: ["#eaf4ff", "#80aadc"],
  registry: ["#fff4df", "#ca9b57"],
  admin: ["#f1edfc", "#aa96cf"],
  valkyrie: ["#eaf7ef", "#86b29b"],
  dataset: ["#f1edfc", "#aa96cf"],
  sandbox: ["#eaf4ff", "#80aadc"],
};
const outlines = {
  registry: '<path d="M3 7 12 2l9 5v10l-9 5-9-5zM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5"/>',
  admin: '<circle cx="9" cy="7" r="3"/><path d="M3 20v-2a6 6 0 0 1 6-6h2m3 5 2 2 5-5"/>',
  dataset: '<path d="M6 2h8l4 4v16H6zm8 0v5h4M9 11h6m-6 4h6m-6 3h4"/>',
  sandbox: '<rect x="2" y="4" width="20" height="16" rx="3"/><path d="m6 8 4 4-4 4m7 0h5"/>',
};
const skeleton = [];
const files = {};

function text(x, y, label, fontSize, strokeColor = ink) {
  skeleton.push({ type: "text", x, y, text: label, fontSize, fontFamily: 5, strokeColor });
}

function step(y, number, title) {
  skeleton.push({
    type: "ellipse", x: 20, y: y + 35, width: 37, height: 37,
    backgroundColor: blue, fillStyle: "solid", strokeColor: blue, roughness: 0.5,
  });
  text(31, y + 39, number, 24, "#ffffff");
  text(70, y + 40, title, 25);
}

function card(x, y, kind, title, details, width = 220) {
  const [backgroundColor, strokeColor] = colors[kind];
  skeleton.push({
    type: "rectangle", x, y, width, height: 111, backgroundColor,
    strokeColor, fillStyle: "solid", roughness: 0.6, roundness: { type: 3 },
  });
  skeleton.push({
    type: "image", x: x + 14, y: y + 15, width: 30, height: 30, fileId: kind,
    status: "saved",
  });
  text(x + 52, y + 17, title, kind === "sandbox" ? 19 : 21);
  text(x + 15, y + 53, details, 18, muted);
}

function arrow(x, y, width, label = "", labelX = 0) {
  skeleton.push({
    type: "arrow", x, y, points: [[0, 0], [width, 0]], strokeColor: blue,
    strokeWidth: 2, roughness: 0.65, endArrowhead: "arrow",
  });
  if (label) text(labelX, y - 32, label, 20, muted);
}

async function icon(name, source, crop = false) {
  const image = new Image();
  image.src = source;
  await image.decode();
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 128;
  const ctx = canvas.getContext("2d");
  if (crop) {
    ctx.drawImage(image, 0, 0, image.height, image.height, 0, 0, 128, 128);
  } else {
    ctx.drawImage(image, 0, 0, 128, 128);
  }
  files[name] = {
    id: name, mimeType: "image/png", dataURL: canvas.toDataURL("image/png"), created: 0,
  };
}

function svgSource(markup) {
  return "data:image/svg+xml," + encodeURIComponent(markup);
}

async function render() {
  const docker = await (
    await fetch("https://cdn.jsdelivr.net/npm/simple-icons@13.0.0/icons/docker.svg")
  ).text();
  await Promise.all([
    icon("docker", svgSource(docker.replace("<svg ", '<svg fill="#2174c4" '))),
    icon("valkyrie", "/valkyrie-logo.png", true),
    ...Object.entries(outlines).map(([name, path]) => icon(name, svgSource(
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" ' +
      'stroke="#274563" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">' +
      path + '</svg>'
    ))),
  ]);

  step(20, "1", "Publish image");
  card(270, 20, "docker", "Local machine", "docker build\\n--platform linux/amd64", 232);
  arrow(517, 80, 268, "docker push", 578);
  card(800, 20, "registry", "Private registry", "GHCR · Docker Hub · ECR", 248);

  step(156, "2", "Save access");
  card(270, 156, "admin", "Org admin", "valkyrie registry add\\nor Container Registries", 232);
  arrow(517, 216, 268, "Pull-only credential", 550);
  card(800, 156, "valkyrie", "Valkyrie", "Saves pull access", 248);

  step(292, "3", "Publish dataset");
  card(270, 292, "dataset", "Dataset", "task.toml\\nwith docker_image", 232);
  arrow(517, 352, 268, "valkyrie dataset push", 545);
  card(800, 292, "valkyrie", "Valkyrie", "Stores task files only", 248);

  step(428, "4", "Run task");
  card(270, 428, "valkyrie", "Valkyrie", "Supplies the pull\\ncredential");
  arrow(496, 484, 34);
  card(536, 428, "sandbox", "Sandbox provider", "Modal · Daytona v2\\nLocal Docker", 227);
  arrow(769, 484, 25);
  card(800, 428, "registry", "Private registry", "Serves the image", 248);
  text(527, 551, "Pulls image and runs task", 20, muted);

  const elements = convertToExcalidrawElements(skeleton)
    .map((element, i) => ({ ...element, seed: (i + 1) * 1123 }));
  const blob = await exportToBlob({
    elements, files, mimeType: "image/png", exportPadding: 28,
    appState: { exportBackground: true, viewBackgroundColor: "#fcfdff" },
    getDimensions: (width, height) => ({ width: 2 * width, height: 2 * height, scale: 2 }),
  });
  const response = await fetch("/output", { method: "POST", body: blob });
  if (!response.ok) throw new Error("Could not save the diagram");
  document.getElementById("status").textContent = "Saved private-registry-workflow.png";
  const img = document.createElement("img");
  img.src = URL.createObjectURL(blob);
  img.alt = "Private registry workflow";
  img.style.maxWidth = "100%";
  document.body.append(img);
}

render().catch(error => {
  document.getElementById("status").textContent = String(error);
  console.error(error);
});
</script>
</html>
"""


class Renderer(BaseHTTPRequestHandler):
    finished = False

    def do_GET(self) -> None:
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            body = PAGE.encode()
        elif self.path == "/valkyrie-logo.png":
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            body = (IMAGES / "valkyrie-logo-light.png").read_bytes()
        else:
            self.send_error(404)
            return
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/output" or self.headers.get_content_type() != "image/png":
            self.send_error(400)
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not body.startswith(b"\x89PNG\r\n\x1a\n"):
            self.send_error(400)
            return
        OUTPUT.write_bytes(body)
        self.send_response(204)
        self.end_headers()
        Renderer.finished = True


def main() -> None:
    parser = argparse.ArgumentParser(description="Render the private registry diagram in a browser.")
    parser.add_argument("--port", type=int, default=8127)
    args = parser.parse_args()
    with HTTPServer(("127.0.0.1", args.port), Renderer) as server:
        print(f"Open http://127.0.0.1:{server.server_port} to render {OUTPUT.name}.", flush=True)
        server.timeout = 1
        deadline = monotonic() + 120
        while not Renderer.finished and monotonic() < deadline:
            server.handle_request()
    if not Renderer.finished:
        raise SystemExit("Diagram render did not finish.")
    print(OUTPUT)


if __name__ == "__main__":
    main()
