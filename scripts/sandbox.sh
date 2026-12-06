#!/usr/bin/env bash
# Installs Headhunter in a self-contained sandbox in ~/headhunter-sandbox, for testing a release.
# It runs from a clone of the repository in ~/headhunter-sandbox/src. To set one up:
#
#   git clone https://github.com/BRCook/wing-headhunter ~/headhunter-sandbox/src
#   ~/headhunter-sandbox/src/scripts/sandbox.sh
#
#   sandbox.sh                Install the latest main from GitHub
#   sandbox.sh v0.2.0         Install a tag, branch or commit from GitHub
#   sandbox.sh --offline ...  Install without internet, from what earlier runs fetched
#
# Every run with internet keeps a copy of every package it installs in ~/headhunter-sandbox/wheels.
# Without internet, the script installs from that copy, and from the commits already fetched
# into the clone. It goes offline on its own when it can't reach GitHub. The copy only suits
# a machine of the same architecture and Python version, so make it on the machine itself.
#
# netaudio comes from the latest release of BRCook/netaudio. Set NETAUDIO_WHEEL to a wheel's
# path or URL to install that one.
#
# Running it again replaces the installed Headhunter and keeps the sandbox's database.
# To remove everything: rm -rf ~/headhunter-sandbox
set -euo pipefail

SANDBOX="$HOME/headhunter-sandbox"
SOURCE="$SANDBOX/src"
WHEELS="$SANDBOX/wheels"
NETAUDIO_RELEASE="https://api.github.com/repos/BRCook/netaudio/releases/latest"

# Everything runs from this function, which bash reads in full before starting. Updating the
# clone below can replace this file while it runs.
main() {
    local here version commit python wheel release offline=false
    here="$(cd "$(dirname "$0")/.." && pwd)"
    if [ "$here" != "$SOURCE" ]; then
        echo "Run this from the sandbox's clone, $SOURCE. To set it up:" >&2
        echo "  git clone https://github.com/BRCook/wing-headhunter $SOURCE" >&2
        exit 1
    fi
    if [ "${1:-}" = "--offline" ]; then
        offline=true
        shift
    fi
    version="${1:-main}"

    # The clone follows main, so this script stays current. The version to install is
    # exported from it to $SANDBOX/build.
    if ! $offline && ! git -C "$SOURCE" fetch --quiet --tags --force origin 2>/dev/null; then
        echo "Can't reach GitHub; installing from what earlier runs fetched"
        offline=true
    fi
    git -C "$SOURCE" checkout --quiet --detach origin/main
    if git -C "$SOURCE" rev-parse --verify --quiet "origin/$version^{commit}" >/dev/null; then
        commit="origin/$version"
    elif git -C "$SOURCE" rev-parse --verify --quiet "$version^{commit}" >/dev/null; then
        commit="$version"
    else
        echo "No version called $version in the clone" >&2
        exit 1
    fi
    echo "Headhunter $version ($(git -C "$SOURCE" describe --tags --always "$commit"))"
    rm -rf "$SANDBOX/build"
    mkdir -p "$SANDBOX/build" "$SANDBOX/data" "$WHEELS"
    git -C "$SOURCE" archive "$commit" | tar -x -C "$SANDBOX/build"

    if [ ! -x "$SANDBOX/venv/bin/python" ]; then
        echo "Creating the Python environment"
        python3 -m venv "$SANDBOX/venv"
    fi
    python="$SANDBOX/venv/bin/python"

    if $offline; then
        if ! ls "$WHEELS"/netaudio-*.whl >/dev/null 2>&1; then
            echo "There are no saved packages yet. Run this once with internet first." >&2
            exit 1
        fi
    else
        "$python" -m pip install --quiet --upgrade pip
        wheel="${NETAUDIO_WHEEL:-}"
        if [ -z "$wheel" ]; then
            echo "Finding the latest netaudio release for $(uname -m)"
            if ! release=$(curl -fsSL "$NETAUDIO_RELEASE"); then
                echo "Could not reach GitHub to find the netaudio release" >&2
                exit 1
            fi
            wheel=$(printf '%s' "$release" | "$python" -c '
import json, platform, sys
assets = json.load(sys.stdin)["assets"]
urls = [a["browser_download_url"] for a in assets if a["name"].endswith(".whl") and platform.machine() in a["name"]]
print(urls[0] if urls else "")
')
            if [ -z "$wheel" ]; then
                echo "No netaudio wheel for $(uname -m) in the latest release" >&2
                exit 1
            fi
        fi
        echo "Saving netaudio from $wheel, and every package needed, in $WHEELS"
        rm -f "$WHEELS"/netaudio-*.whl
        "$python" -m pip download --quiet --dest "$WHEELS" "$wheel"
        "$python" -m pip download --quiet --dest "$WHEELS" "$SANDBOX/build" hatchling
    fi

    # Install from the saved packages only, online or not, so an offline install matches
    local from=(--no-index --find-links "$WHEELS")
    wheel=$(ls -t "$WHEELS"/netaudio-*.whl | head -1)
    echo "Installing $(basename "$wheel")"
    "$python" -m pip install --quiet "${from[@]}" --force-reinstall --no-deps "$wheel"
    "$python" -m pip install --quiet "${from[@]}" "$wheel"

    echo "Installing Headhunter"
    "$python" -m pip install --quiet "${from[@]}" --force-reinstall --no-deps "$SANDBOX/build"
    "$python" -m pip install --quiet "${from[@]}" "$SANDBOX/build"

    cat > "$SANDBOX/headhunter" <<EOF
#!/usr/bin/env bash
# Runs the sandbox's Headhunter, with its own database in $SANDBOX/data
export XDG_DATA_HOME="$SANDBOX/data"
exec "$SANDBOX/venv/bin/headhunter" "\$@"
EOF
    chmod +x "$SANDBOX/headhunter"

    echo
    echo "Sandbox ready. Run it with: $SANDBOX/headhunter run"
    echo "Its database is in $SANDBOX/data. To remove everything: rm -rf $SANDBOX"
}

main "$@"
