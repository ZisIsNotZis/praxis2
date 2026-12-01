#!/usr/bin/env bash
# Build a relocatable preview payload from the same wheel used by uvx.
set -euo pipefail

wheel="$(cd -- "$(dirname -- "$1")" && pwd)/$(basename -- "$1")"
version=$(basename "$wheel" | cut -d- -f2)
platform=$(uname -s)
architecture=$(uname -m)
stage="$PWD/.tmp/unix-runtime"
mkdir "$stage"
export UV_PYTHON_INSTALL_DIR="$stage/runtime"

uv python install 3.13 --no-bin
python=$(uv python find --managed-python 3.13)
uv pip install --python "$python" --target "$stage/site-packages" "$wheel"
"$python" packaging/ripgrep.py "$stage/tools"

cat > "$stage/praxis2" <<'LAUNCHER'
#!/usr/bin/env bash
set -euo pipefail
app=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
for python in "$app"/runtime/cpython-*/bin/python3.13; do
  PATH="$app/tools:$PATH" PYTHONPATH="$app/site-packages" exec "$python" -m praxis2 "$@"
done
LAUNCHER
chmod +x "$stage/praxis2"
"$stage/praxis2" --version
tar -C "$stage" -czf ".tmp/release/Praxis2-${version}-${platform}-${architecture}.tar.gz" runtime site-packages tools praxis2
