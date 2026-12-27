#!/usr/bin/env bash
# Build the Python environments the checks run in. CI and local development
# both install through this script, so they get the same packages.
#
#   tools/test_env.sh venv [ENV...]         local: build .venv-ENV with uv
#                                           (default: minimum latest)
#   tools/test_env.sh install ENV [PYTHON]  install into an existing Python
#                                           (CI; default PYTHON: python)
#
# ENV is one of:
#   minimum  the oldest supported Home Assistant
#   latest   the newest Home Assistant release
#   beta     the newest Home Assistant, pre-releases included: the next
#            release while it is in beta, otherwise the same as latest
#
# Each comes with the test package made for that Home Assistant.
#
# Every package is installed under the package constraints of the Home
# Assistant being tested, which is how Home Assistant itself installs an
# integration's requirements. Without them pip takes the newest release of
# everything Home Assistant does not pin in its own metadata, and a library
# that moved on breaks an older Home Assistant's test package (habluetooth
# 10.0 did, 2026-12).
set -euo pipefail

# A test package pins the one Home Assistant release it was cut from. There
# are two, and an environment holds one of them, never both:
#
# - pytest-homeassistant is Home Assistant's own, released with every Home
#   Assistant release from 2026.11 on.
# - pytest-homeassistant-custom-component is the community's, for the
#   releases before that. Its last one (0.13.375) is for 2026.10.4.
#
# tests/ha_harness.py imports the helpers from whichever is installed.

# The oldest supported Home Assistant (hacs.json "homeassistant", 2026.3.0).
# 0.13.317 is its first test package (it pins Home Assistant 2026.3.1). Raise
# this with hacs.json; from 2026.11 on it becomes pytest-homeassistant==<that
# release>.
MINIMUM_TEST_PACKAGE="pytest-homeassistant-custom-component==0.13.317"
# The newest release, and for "beta" the newest pre-release if that is newer.
# The floor keeps pip off the 0.1 releases of an unrelated project that had
# this name in 2020.
LATEST_TEST_PACKAGE="pytest-homeassistant>=2026.11"

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

# install ENV PYTHON: install ENV's packages into PYTHON's environment.
install() {
  local env="$1" py="$2" test_package pre="" name ha constraints tmp
  case "$env" in
    minimum) test_package="$MINIMUM_TEST_PACKAGE" ;;
    latest) test_package="$LATEST_TEST_PACKAGE" ;;
    beta) test_package="$LATEST_TEST_PACKAGE" pre="--pre" ;;
    *) usage ;;
  esac
  name="${test_package%%[=<>!~ ]*}"
  tmp="$(mktemp -d)"

  # The test package and its Home Assistant first and alone, without their
  # dependencies: Home Assistant's package constraints ship inside it, and
  # everything else is installed under them. From here on both are pinned to
  # the versions just chosen (an exact pin also admits a pre-release).
  "$py" -m pip install --no-deps $pre "$test_package"
  test_package="$name==$("$py" -c '
import sys
from importlib.metadata import version
print(version(sys.argv[1]))
' "$name")"
  ha="$("$py" -c '
import re, sys
from importlib.metadata import requires
pins = [r for r in requires(sys.argv[1]) or [] if re.match(r"homeassistant\s*==", r)]
print(pins[0].split(";")[0].replace(" ", ""))
' "$name")"
  "$py" -m pip install --no-deps "$ha"
  constraints="$("$py" -c '
from importlib.util import find_spec
from pathlib import Path
print(Path(find_spec("homeassistant").origin).with_name("package_constraints.txt"))
')"

  # The integration's own requirements, as Home Assistant reads them.
  "$py" -c '
import json, sys
print("\n".join(json.load(open(sys.argv[1]))["requirements"]))
' "$root/custom_components/bravia_tv_grpc/manifest.json" > "$tmp/manifest.txt"

  "$py" -m pip install -c "$constraints" "$ha" "$test_package" \
    -r "$root/requirements-dev.txt" -r "$tmp/manifest.txt"
  rm -rf "$tmp"

  echo "== $env: installed"
  "$py" -m pip list 2>/dev/null \
    | grep -i -E '^(homeassistant|pytest-homeassistant|pytest-homeassistant-custom-component|grpcio|protobuf|aiohttp|habluetooth) '
}

# venv ENV: build .venv-ENV on a Python that uv manages. The system's own
# Python (Homebrew's, for one) can be upgraded or removed under a venv.
venv() {
  local env="$1" dir="$root/.venv-$1" version
  command -v uv >/dev/null || {
    echo "uv is needed to build the local environments: https://docs.astral.sh/uv/" >&2
    exit 1
  }
  version="$(tr -d '[:space:]' < "$root/.python-version")"
  uv venv --clear --seed --python "$version" --python-preference only-managed "$dir"
  install "$env" "$dir/bin/python"
  if [ "$env" = latest ]; then
    # The linter too, so every check CI runs can run from this one.
    "$dir/bin/python" -m pip install -r "$root/requirements-lint.txt"
  fi
}

case "${1:-}" in
  install)
    [ $# -ge 2 ] || usage
    install "$2" "${3:-python}"
    ;;
  venv)
    shift
    [ $# -gt 0 ] || set -- minimum latest
    for env in "$@"; do
      case "$env" in minimum | latest | beta) ;; *) usage ;; esac
    done
    for env in "$@"; do venv "$env"; done
    echo
    echo "Built: $(printf '.venv-%s ' "$@")"
    echo "Run the suite with, for example: .venv-latest/bin/pytest tests/ -q"
    ;;
  *) usage ;;
esac
