#!/bin/bash
# Toolpath CAM Kit setup for macOS. Double-click to install for this account.
#
# Installs the locked dependencies and the bundled kit wheel with the bundled uv
# into a versioned release under the kit root, then hands over to the release's own Python
# (`python -m camkit.install setup`), which installs the Fusion add-in, the
# personal skills and the `camkit` launcher. Extra arguments go to that step
# (for example --addins-dir <folder>). Nothing here edits shell profiles, PATH
# or agent settings.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
read -r version < "$here/VERSION"
read -r python_version < "$here/project/.python-version"
root="${CAMKIT_HOME:-$HOME/Library/Application Support/Toolpath/CAMKit}"
release="$root/releases/$version"
uv="$here/uv/uv"

pause() {
  if [ -t 0 ]; then
    read -r -p "Press Return to close this window. " _ || true
  fi
}
on_exit() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo
    echo "Setup did not finish (exit $status). Fix the problem above and run it again;"
    echo "it resumes where it stopped and keeps your previous install meanwhile."
  fi
  pause
}
trap on_exit EXIT

# With CAMKIT_HOME set, setup never falls back to the default add-in and skills
# folders. Say so before anything is downloaded (camkit.install checks it too).
if [ -n "${CAMKIT_HOME:-}" ]; then
  missing=""
  for flag in --addins-dir --claude-skills-dir --codex-skills-dir; do
    found=0
    for arg in ${1+"$@"}; do
      case "$arg" in "$flag" | "$flag"=*) found=1 ;; esac
    done
    [ "$found" -eq 1 ] || missing="${missing:+$missing, }$flag"
  done
  if [ -n "$missing" ]; then
    echo "error [targets_required]: The kit root $root is not the default one (CAMKIT_HOME), so setup won't write to the default Fusion add-ins or skills folders. Pass $missing." >&2
    exit 2
  fi
fi

# Use only the kit's own uv settings: drop inherited uv and Python settings.
for name in $(compgen -e); do
  case "$name" in UV_*) unset "$name" ;; esac
done
unset VIRTUAL_ENV CONDA_PREFIX PYTHONHOME PYTHONPATH

export UV_PYTHON_INSTALL_DIR="$root/python"
export UV_PYTHON_BIN_DIR="$root/python-bin"
export UV_PYTHON_INSTALL_BIN=0
export UV_CACHE_DIR="$root/uv-cache"
export UV_PROJECT_ENVIRONMENT="$release/venv"
export UV_PYTHON_PREFERENCE=only-managed
export UV_NO_MODIFY_PATH=1
export UV_NO_CONFIG=1
export UV_LINK_MODE=copy

echo "Toolpath CAM Kit $version setup"
echo "Installing for this account into: $root"
echo
echo "Downloading Python $python_version and the kit's locked Python packages."
echo "This needs internet once per kit version; afterwards the kit runs offline."

mkdir -p "$release"
rm -rf "$release/project.incoming"
cp -R "$here/project" "$release/project.incoming"
rm -rf "$release/project"
mv "$release/project.incoming" "$release/project"

"$uv" python install "$python_version"
# Locked runtime dependencies, each checked against its hash in uv.lock.
# --inexact keeps the installed kit in place, so rerunning setup for the
# installed version leaves it working if a later step fails.
"$uv" sync --locked --no-dev --no-install-project --inexact --project "$release/project"

# The kit itself: the wheel built at packaging time, checked against
# bundle.json before it is installed. No build backend is fetched here.
python="$release/venv/bin/python"
wheels=("$here"/wheel/*.whl)
wheel="${wheels[0]}"
"$python" -I -c "import hashlib,json,os,sys;b,p=sys.argv[1:3];w=json.load(open(os.path.join(b,'bundle.json'),encoding='utf-8'))['wheel'];d=hashlib.sha256(open(p,'rb').read()).hexdigest();ok=os.path.basename(p)==os.path.basename(w['file']) and d==w['sha256'];sys.exit(0 if ok else 'kit wheel does not match bundle.json: '+p)" "$here" "$wheel"
"$uv" pip install --offline --no-deps --reinstall-package toolpath-cam-kit \
  --python "$python" "$wheel"

echo
"$python" -I -m camkit.install setup \
  --bundle "$here" --version "$version" ${1+"$@"}

if [ -t 0 ]; then
  echo
  read -r -p "Store your Toolpath API key now? You can do it later with 'camkit auth set'. [y/N] " answer || answer=
  case "$answer" in
    [yY]*) "$python" -I -m camkit.auth set || true ;;
  esac
fi
