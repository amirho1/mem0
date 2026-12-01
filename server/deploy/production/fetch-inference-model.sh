#!/usr/bin/env bash
set -Eeuo pipefail

folder=${1:?Provide the target model directory}
mkdir -p "$folder"
part=$(mktemp "$folder/.qwen3.XXXXXXXX")
trap 'rm -f -- "$part"' EXIT
source=https://huggingface.co/Qwen/Qwen3-0.6B-GGUF/resolve/23749fefcc72300e3a2ad315e1317431b06b590a/Qwen3-0.6B-Q8_0.gguf
curl -fsSL --retry 2 -o "$part" "$source?download=true"
printf '%s  %s\n' 9465e63a22add5354d9bb4b99e90117043c7124007664907259bd16d043bb031 "$part" | shasum -a 256 -c
chmod 444 "$part"
mv -- "$part" "$folder/qwen3.gguf"
