#!/usr/bin/env sh
# Create or update a job environment: JOB_ENVS_DIR/<name> (default envs/<name>),
# a virtualenv with requirements-<name>.txt. Jobs registered with env="<name>"
# run in its interpreter (see jobs/README.md). The setup-env job (the Set up
# button in /admin) runs this script.
#
#   scripts/setup_job_env.sh autogluon
#
# PYTHON picks its Python version (default 3.13; uv downloads it if missing),
# UV the uv to use (default: the one on PATH). UV_TORCH_BACKEND picks torch's
# build: the setup-env job sets it on Linux from JOB_DEVICE (cpu, or auto: the
# CUDA build that fits the driver); run by hand on Linux without it, cpu, as
# JOB_DEVICE's default asks, so the service takes the environment as current.
# Elsewhere it is unset (macOS has one build). The environment is
# ready once its .ready file, a copy of the requirements it was installed from
# with that backend, is written: last, so a first install that stopped halfway
# is not taken for one. An update that fails keeps the .ready of the install
# before it: the environment goes on serving, and still shows as out of date.
# One whose interpreter no longer resolves (the Python uv kept for it was
# removed) is made again, and so is one installed with another backend, since
# uv keeps an installed torch whichever build the backend names.
set -eu

name="${1:?usage: $0 <env name>, e.g. autogluon}"
root="$(cd "$(dirname "$0")/.." && pwd)"
requirements="$root/requirements-$name.txt"
envs_dir="${JOB_ENVS_DIR:-$root/envs}"
target="$envs_dir/$name"
python="${PYTHON:-3.13}"
uv="${UV:-uv}"
if [ -z "${UV_TORCH_BACKEND+set}" ] && [ "$(uname -s)" = Linux ]; then
    UV_TORCH_BACKEND=cpu
fi
backend="${UV_TORCH_BACKEND:-}"
if [ -n "$backend" ]; then export UV_TORCH_BACKEND; else unset UV_TORCH_BACKEND; fi  # set but empty, uv refuses

[ -f "$requirements" ] || { echo "No $requirements" >&2; exit 1; }
command -v "$uv" >/dev/null 2>&1 || { echo "uv is needed: https://docs.astral.sh/uv/getting-started/installation/" >&2; exit 1; }

mkdir -p "$envs_dir"
previous="$(sed -n 's/^# UV_TORCH_BACKEND=//p' "$target/.ready" 2>/dev/null || true)"
if [ ! -x "$target/bin/python" ] || { [ -f "$target/.ready" ] && [ "$previous" != "$backend" ]; }; then
    "$uv" venv --clear --python "$python" "$target"
fi
"$uv" pip install --python "$target/bin/python" -r "$requirements"
{ cat "$requirements"; [ -z "$backend" ] || echo "# UV_TORCH_BACKEND=$backend"; } > "$target/.ready.new"
mv "$target/.ready.new" "$target/.ready"
echo "Ready: $target/bin/python"
