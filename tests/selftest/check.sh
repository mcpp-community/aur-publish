#!/usr/bin/env bash
# $1 is the root that holds the installed package.
set -euo pipefail
home=$(mktemp -d)
said=$(env HOME="$home" MCPP_HOME="$home/.mcpp" "${1%/}/opt/$AUR_PKGNAME/bin/mcpp" --version)
echo "$said"
grep -qF "$AUR_PKGVER" <<<"$said"
