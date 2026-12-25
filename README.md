# aur-publish

A GitHub Action that keeps packages of the [Arch User Repository](https://aur.archlinux.org) at the
release their project has published. [mcpp](https://github.com/mcpp-community/mcpp) and
[xlings](https://github.com/openxlings/xlings) use it for their `-bin` packages and for those built
from source.

A project keeps a directory for each package, whose `PKGBUILD` is a template, and a script that
checks an installed package. The action writes the version and the checksums, builds, installs and
runs the package in a container of Arch, shows what would change, and pushes.

```yaml
- uses: actions/checkout@v4
- uses: mcpp-community/aur-publish@v1
  with:
    package: packaging/aur/thing-bin     # PKGBUILD and the files beside it
    check: packaging/aur/check.sh        # bash check.sh <root of the installed package>
    publish: 'true'                      # false (default), true, or create
    ssh-key: ${{ secrets.AUR_SSH_PRIVATE_KEY }}
    ssh-key-name: AUR_SSH_PRIVATE_KEY    # for messages
```

Further inputs: `version` (default: the latest release) and `repository` (default: this one).

- Written into the template: `pkgver`; `pkgrel` 1, or the template's own where it already states
  that version; `_mcppver`, where there is one, from the release's `xlings.toml` (or `.xlings.json`); and in
  `sha256sums` the checksum of each release asset, from `<asset>.sha256` or `SHA256SUMS`.
- A release without an asset of the package is left alone.
- A push only goes forward: an older version and a rewritten history are refused.
- `publish: false` reports the difference and reads no key. The first publication of a package
  needs `create`.
- The check runs as root with `AUR_PKGNAME` and `AUR_PKGVER`, and `/` as its argument. On a runner
  that is not x86_64, for which Arch has no image, the functions of the `PKGBUILD` run directly, the
  argument is the package's tree, and nothing is published.
- A project runs one job per package, so that one failing package does not hold up another.

Licensed under Apache-2.0.
Copyright (c) 2026-present  mcpp community, speakshen@163.com
