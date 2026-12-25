#!/usr/bin/env bash
# The functions of a PKGBUILD, run in makepkg's order without makepkg. $1 holds
# the PKGBUILD and src/ with the extracted sources; the package is left in pkg/.
set -eo pipefail

cd "$1"
export startdir="$PWD" srcdir="$PWD/src" pkgdir="$PWD/pkg"
CARCH=$(uname -m)
export CARCH
source ./PKGBUILD
mkdir -p "$pkgdir"
for step in prepare build check package; do
    if declare -F "$step" > /dev/null; then
        (
            cd "$srcdir"
            "$step"
        )
    fi
done
