#!/usr/bin/env bash
set -Eeuo pipefail

src=$(cd -- "$(dirname -- "$0")" && pwd)
repo=$(git -C "$src" rev-parse --show-toplevel)
revision=$(git -C "$repo" rev-parse HEAD)
runtime_image=$(awk '$1 == "x-release-runtime:" {print $3}' "$src/compose.yaml")
dashboard_image=$(awk '$1 == "x-release-dashboard:" {print $3}' "$src/compose.yaml")
: "${runtime_image:?Missing release runtime image}" "${dashboard_image:?Missing release dashboard image}"
if [[ ${1:-} == images ]]; then
  printf '%s %s\n' "$runtime_image" "$dashboard_image"
  exit
fi
label="org.opencontainers.image.revision=$revision"
ctx=$(mktemp -d)
trap 'rm -rf -- "$ctx"' EXIT
mkdir -p "$ctx/upstream" "$ctx/model" "$ctx/deploy"
git -C "$repo" archive HEAD server | tar xf - -C "$ctx/upstream"

if [[ ${1:-} == projects ]]; then
  docker buildx build --platform linux/amd64 --load --label "$label" -t "$runtime_image" \
    -f "$src/Dockerfile.projects" "$ctx/upstream"
  docker buildx build --platform linux/amd64 --load --label "$label" -t "$dashboard_image" \
    -f "$src/Dockerfile.dashboard" "$ctx/upstream"
  exit
fi
cp "$src"/{Dockerfile.*,requirements.lock,prepare_upstream.py,gateway.py,embeddings.py,local_extraction.py} "$ctx/deploy/"
base=https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78
curl -fsSL --retry 2 -o "$ctx/model/tokenizer.json" "$base/tokenizer.json?download=true"
curl -fsSL --retry 2 -o "$ctx/model/model.onnx" "$base/onnx/model_quantized.onnx?download=true"
(cd "$ctx/model" && shasum -a 256 -c <<'HASHES'
0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39  tokenizer.json
f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193  model.onnx
HASHES
)

docker buildx build --platform linux/amd64 --load --label "$label" -t "$runtime_image" -f "$ctx/deploy/Dockerfile.runtime" "$ctx"
docker buildx build --platform linux/amd64 --load --label "$label" -t "$dashboard_image" -f "$src/Dockerfile.dashboard" "$ctx/upstream"
if [[ ${1:-} == apps ]]; then
  exit
fi
docker buildx build --platform linux/amd64 --load -t mem0-production-inference:llamacpp1.1.0-1 -f "$ctx/deploy/Dockerfile.inference" "$ctx/deploy"
docker buildx build --platform linux/amd64 --load -t mem0-production-postgres:17-pgvector0.8.2-1 -f "$ctx/deploy/Dockerfile.postgres" "$ctx/deploy"
