#!/bin/sh
# Check the style, with the image test.sh built for the same SERVER.
cd "$(dirname "$0")" || exit 1
exec docker run --rm -v "$PWD":/work "ma-audioflow-test${SERVER:+-$SERVER}" sh -c \
  '/app/venv/bin/ruff check --no-cache --output-format concise . && /app/venv/bin/ruff format --no-cache --check .'
