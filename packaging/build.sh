#!/bin/bash
# Build the wing-headhunter Debian package for this machine's architecture:
#
#   packaging/build.sh VERSION [OUTPUT_FOLDER]
#
# For example: packaging/build.sh 1.0.0 dist
#
# Run it on Debian 13, as root, on the architecture being built (amd64 or arm64): pip downloads the
# dependencies' wheels for this Python and this CPU, checking each against requirements.txt's hashes. The
# release workflow (.github/workflows/release.yml) runs it in Debian 13 containers on GitHub's amd64 and arm64
# machines.
#
# Makes wing-headhunter_VERSION_ARCH.deb in the output folder. The package holds every wheel it installs, so it
# installs without a network.
#
# To update requirements.txt after changing pyproject.toml's dependencies:
#   uv pip compile pyproject.toml --universal --python-version 3.13 --generate-hashes --no-strip-markers -o requirements.txt

set -euo pipefail
# A cache is no use to a one-off build (and in GitHub's container, its folder belongs to another user).
export PIP_NO_CACHE_DIR=1

die() { printf 'build.sh: %s\n' "$*" >&2; exit 1; }

[[ $# -ge 1 ]] || die "usage: packaging/build.sh VERSION [OUTPUT_FOLDER]"
VERSION=$1
OUT=$(realpath -m "${2:-dist}")
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
ARCH=$(dpkg --print-architecture)
PACKAGE=wing-headhunter
PREFIX=/opt/headhunter

[[ $EUID -eq 0 ]] || die "run this as root"
[[ $ARCH == amd64 || $ARCH == arm64 ]] || die "wing-headhunter is built for amd64 and arm64, and this is $ARCH"
python3 -c 'import sys; sys.exit(sys.version_info[:2] != (3, 13))' \
    || die "this needs Debian 13's Python 3.13, and this is $(python3 --version)"
declared=$(sed -n 's/^version *= *"\([^"]*\)".*/\1/p' "$REPO/pyproject.toml" | head -1)
[[ $declared == "$VERSION" ]] || die "pyproject.toml says version $declared, but this is being built as $VERSION"
shown=$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' "$REPO/src/headhunter/__init__.py")
[[ $shown == "$VERSION" ]] || die "src/headhunter/__init__.py says version $shown, but this is being built as $VERSION"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
ROOT=$WORK/root
WHEELS=$ROOT$PREFIX/wheels
mkdir -p "$OUT" "$WHEELS"
python3 -m venv "$WORK/venv"

echo "==> Building Headhunter's wheel"
# From a copy: building writes into the source folder
cp -r "$REPO/pyproject.toml" "$REPO/README.md" "$REPO/LICENSE" "$REPO/src" "$WORK/"
mkdir "$WORK/build-wheel"
"$WORK/venv/bin/pip" wheel --quiet --no-deps --wheel-dir "$WORK/build-wheel" "$WORK"
wheel=("$WORK"/build-wheel/wing_headhunter-"$VERSION"-*.whl)
[[ -f ${wheel[0]} ]] || die "no wheel for wing-headhunter $VERSION was built"
cp "${wheel[0]}" "$WHEELS/"

echo "==> Downloading Headhunter's dependencies, checking each against requirements.txt's hashes"
"$WORK/venv/bin/pip" download --quiet --only-binary=:all: --no-deps --require-hashes \
    -r "$REPO/requirements.txt" -d "$WHEELS"

echo "==> Pinning them for installing offline"
python3 "$REPO/packaging/pin_wheels.py" "$WHEELS" --except wing-headhunter > "$ROOT$PREFIX/requirements.lock"
python3 "$REPO/packaging/pin_wheels.py" "$WHEELS" --only wing-headhunter > "$ROOT$PREFIX/headhunter.lock"

echo "==> Laying out the package"
install -d "$ROOT/usr/lib/systemd/system" "$ROOT/usr/lib/tmpfiles.d" "$ROOT/usr/share/polkit-1/rules.d" \
    "$ROOT/usr/bin" "$ROOT$PREFIX/root/headhunter" "$ROOT/usr/share/doc/$PACKAGE" \
    "$ROOT/usr/share/lintian/overrides" "$ROOT/DEBIAN"
install -m 644 "$REPO"/system/systemd/*.service "$ROOT/usr/lib/systemd/system/"
install -m 644 "$REPO/system/tmpfiles.d/headhunter.conf" "$ROOT/usr/lib/tmpfiles.d/"
install -m 644 "$REPO/system/polkit/50-headhunter.rules" "$ROOT/usr/share/polkit-1/rules.d/"
install -m 755 "$REPO/system/bin/headhunter" "$ROOT/usr/bin/headhunter"
# headhunter-root runs as root, with Debian's Python and only these modules: see system/bin/headhunter-root
install -m 755 "$REPO/system/bin/headhunter-root" "$ROOT$PREFIX/root/headhunter-root"
for module in __init__ root network nicnames; do
    install -m 644 "$REPO/src/headhunter/$module.py" "$ROOT$PREFIX/root/headhunter/"
done
install -m 644 "$REPO/LICENSE" "$ROOT/usr/share/doc/$PACKAGE/copyright"
install -m 644 "$REPO/README.md" "$ROOT/usr/share/doc/$PACKAGE/README.md"
install -m 644 "$REPO/packaging/debian/lintian-overrides" "$ROOT/usr/share/lintian/overrides/$PACKAGE"
MAINTAINER=$(sed -n 's/^Maintainer: //p' "$REPO/packaging/debian/control")
printf '%s (%s) unstable; urgency=medium\n\n  * Headhunter %s: see https://github.com/BRCook/wing-headhunter/releases\n\n -- %s  %s\n' \
    "$PACKAGE" "$VERSION" "$VERSION" "$MAINTAINER" "$(date -R)" | gzip -9n > "$ROOT/usr/share/doc/$PACKAGE/changelog.gz"
for script in postinst prerm postrm; do
    install -m 755 "$REPO/packaging/debian/$script" "$ROOT/DEBIAN/$script"
done
sed -e "s/@VERSION@/$VERSION/" -e "s/@ARCH@/$ARCH/" -e "s/@SIZE@/$(du -sk --exclude=DEBIAN "$ROOT" | cut -f1)/" \
    "$REPO/packaging/debian/control" > "$ROOT/DEBIAN/control"
# dpkg-deb refuses a control file without a final newline, which an editor can easily drop.
[[ -z $(tail -c 1 "$ROOT/DEBIAN/control") ]] || echo >> "$ROOT/DEBIAN/control"

DEB=$OUT/${PACKAGE}_${VERSION}_${ARCH}.deb
dpkg-deb --root-owner-group -Zxz --build "$ROOT" "$DEB" >/dev/null
echo "    $DEB"
