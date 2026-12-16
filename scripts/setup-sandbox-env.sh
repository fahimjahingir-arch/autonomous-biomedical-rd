#!/usr/bin/env bash
# Create .venv-sci: the only interpreter the sandbox jail will launch.
# It must be built on the host /usr/bin/python3, because the jail mounts only /usr and this venv.
set -euo pipefail
cd "$(dirname "$0")/.."
UV="${UV:-uv}"
"$UV" venv --python /usr/bin/python3 .venv-sci
"$UV" pip install --python .venv-sci/bin/python -r sandbox-requirements.txt
echo "sandbox interpreter: $(pwd)/.venv-sci/bin/python"
