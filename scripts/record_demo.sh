#!/usr/bin/env bash
# Records docs/demo.gif from docs/demo.tape (vhs). Runs the offline demo once beforehand to warm up
# Docker images and Terraform providers, so the recording shows only the flow (no downloads).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

for bin in vhs ttyd ffmpeg; do
  command -v "$bin" >/dev/null 2>&1 || {
    echo "'$bin' não encontrado. Instale o vhs (https://github.com/charmbracelet/vhs) com ttyd e ffmpeg." >&2
    echo "Alternativa sem vhs: asciinema rec -c 'make demo-offline' docs/demo.cast" >&2
    exit 1
  }
done

echo "aquecendo o ambiente (não gravado)..."
bash scripts/demo.sh --offline >/dev/null
make -s down >/dev/null

vhs docs/demo.tape
echo "gerado: docs/demo.gif"
