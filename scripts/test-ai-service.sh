#!/usr/bin/env bash

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../apps/ai-service"

python -m pip install --requirement requirements-pip.txt

# The committed test lock targets Linux and Python 3.11.
if uname -s | grep -qiE '^(MINGW|MSYS|CYGWIN)'; then
  python -m pip install --editable ".[test]"
else
  sha256sum --check pylock.test.toml.sha256
  python -m pip install --requirement pylock.test.toml
fi

python -m ruff check .
python -m ruff format --check .
python -m pyright
python -m pytest
