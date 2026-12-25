#!/usr/bin/env bash
# Runs as root inside archlinux:base-devel. /work/pkg is the package, /repo the
# project, /work/out takes .SRCINFO.
set -euo pipefail

useradd --create-home builder
cp -a /work/pkg /tmp/pkg
chown -R builder:builder /tmp/pkg
as_builder() { runuser -u builder -- env HOME=/home/builder bash -c "cd /tmp/pkg && $1"; }

as_builder 'makepkg --printsrcinfo' > /work/out/SRCINFO
if [[ -n "$AUR_HELD" ]]; then
    version=$(awk -F' = ' '$1 == "\tepoch" { e = $2 ":" } $1 == "\tpkgver" { v = $2 }
                           $1 == "\tpkgrel" { r = $2 } END { print e v "-" r }' /work/out/SRCINFO)
    if (( $(vercmp "$version" "$AUR_HELD") < 0 )); then
        echo "$version" > /work/out/downgrade
        exit 0
    fi
fi

mapfile -t needed < <(awk -F' = ' '$1 ~ /^\t(make|check)?depends(_x86_64)?$/ { print $2 }' \
    /work/out/SRCINFO)
pacman -Syu --noconfirm --needed "${needed[@]}"
as_builder 'makepkg --noconfirm'
pacman -U --noconfirm /tmp/pkg/*.pkg.tar.*

mkdir /tmp/check
cd /tmp/check
bash "/repo/$AUR_CHECK" /
