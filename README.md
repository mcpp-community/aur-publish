# aur-publish

A GitHub Action that keeps packages of the [Arch User Repository](https://aur.archlinux.org) at the
release their project has published. [mcpp](https://github.com/mcpp-community/mcpp) and
[xlings](https://github.com/openxlings/xlings) use it for their `-bin` packages and for those built
from source.

A project keeps a directory for each package, whose `PKGBUILD` is a template, and a script that
checks an installed package. The action writes the version and the checksums, builds, installs and
runs the package in a container of Arch, shows what would change, and pushes.

- Each archive is held to the checksum file of its release.
- A push only goes forward: an older version and a rewritten history are refused.
- Without a switch the project sets, a run reports and pushes nothing.
- One package that fails does not hold up another.

Licensed under Apache-2.0.
