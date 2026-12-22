#!/bin/sh
# Rebuild all six emoji, or only those named: npm ci && sh emoji/make.sh [wave ...]
set -eu
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
node emoji/render.mjs "$work" "$@"
uv run -q --script emoji/build_gifs.py "$work" emoji/gifs "$@"
uv run -q --script emoji/preview.py emoji/gifs emoji/gifs
