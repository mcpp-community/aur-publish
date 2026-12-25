"""The action against stand-ins: releases, the API and the AUR are directories,
the container runs container.sh with stand-ins for Arch's tools."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import publish  # noqa: E402

DOCKER = r"""
import os, re, subprocess, sys, tempfile
from pathlib import Path
args, volumes, env = sys.argv[1:], {}, {}
for flag, value in zip(args, args[1:]):
    if flag == "--volume":
        source, target = value.split(":")[:2]
        volumes[target] = source
    elif flag == "--env":
        key, _, set_to = value.partition("=")
        env[key] = set_to
box = Path(tempfile.mkdtemp(dir=os.environ["FAKE_STATE"]))
script = Path(volumes["/work/container.sh"]).read_text()
paths = {"/work/pkg": volumes["/work/pkg"], "/work/out": volumes["/work/out"],
         "/repo": volumes["/repo"], "/tmp/": str(box) + "/"}
script = re.sub("|".join(paths), lambda found: paths[found[0]], script)
sys.exit(subprocess.run(["bash", "-c", script], env={**os.environ, **env}).returncode)
"""

TOOLS = {
    "useradd": "exit 0",
    "chown": "exit 0",
    "runuser": 'while [[ "$1" != -- ]]; do shift; done; shift; exec "$@"',
    "pacman": 'echo "pacman $*" >> "$FAKE_STATE/log"',
    "makepkg": r"""
source ./PKGBUILD
if [[ "$1" == --printsrcinfo ]]; then
    printf 'pkgbase = %s\n\tpkgver = %s\n\tpkgrel = %s\n' "$pkgname" "$pkgver" "$pkgrel"
    for x in "${depends[@]}"; do printf '\tdepends = %s\n' "$x"; done
    for x in "${makedepends[@]}"; do printf '\tmakedepends = %s\n' "$x"; done
    printf '\toptdepends = never: installed\n\npkgname = %s\n' "$pkgname"
else
    touch "$pkgname-$pkgver.pkg.tar.zst"
fi
""",
    "vercmp": r"""
python3 -c 'import re, sys
a, b = ([int(n) for n in re.findall(r"\d+", v)] for v in sys.argv[1:])
print((a > b) - (a < b))' "$1" "$2"
""",
    "ssh": 'echo "ssh $*" >> "$FAKE_STATE/log"\n'
           '[[ ! -e "$FAKE_STATE/deny" ]] || { echo "Permission denied (publickey)." >&2; exit 255; }',
}

PKGBUILD = """\
# Maintainer: the project
pkgname=thing-bin
pkgver=0.0.1
pkgrel=1
arch=('x86_64')
url="https://github.com/owner/thing"
depends=('git')
source=("thing-${pkgver}.tar.gz::$url/releases/download/v${pkgver}/thing-${pkgver}.tar.gz"
        "wrapper.sh")
sha256sums=('0000' 'SKIP')

package() {
    install -Dm755 "$srcdir/thing-${pkgver}/thing" "$pkgdir/usr/bin/thing"
}
"""


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.services = self.root / "services"
        self.project = self.root / "project"
        self.state = self.root / "state"
        for directory in ("bin", "state", "project/pkg", "services/aur/rpc/v5"):
            (self.root / directory).mkdir(parents=True)
        for name, body in TOOLS.items():
            self.program(name, "#!/usr/bin/env bash\nset -e\n" + body)
        self.program("docker", f"#!{sys.executable}\n{DOCKER}")
        (self.project / "pkg/PKGBUILD").write_text(PKGBUILD)
        (self.project / "pkg/wrapper.sh").write_text("#!/bin/sh\n")
        (self.project / "check.sh").write_text(
            'echo "checked $AUR_PKGNAME $AUR_PKGVER at $1" >> "$FAKE_STATE/log"\n'
            '[[ ! -e "$FAKE_STATE/broken" ]]\n'
        )
        self.repository("thing-bin")
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.root / "id")],
            check=True,
        )
        self.release("1.0.0")

    def program(self, name: str, text: str) -> None:
        path = self.root / "bin" / name
        path.write_text(text)
        path.chmod(0o755)

    def repository(self, name: str) -> Path:
        path = self.services / "aur" / f"{name}.git"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "master", str(path)], check=True)
        return path

    def release(self, version: str, *, sums: str = "sidecar", latest: bool = True) -> str:
        assets = self.services / f"github/owner/thing/releases/download/v{version}"
        assets.mkdir(parents=True)
        tree = self.root / "tree" / version / f"thing-{version}"
        tree.mkdir(parents=True)
        (tree / "thing").write_text(f"#!/bin/sh\necho {version}\n")
        asset = assets / f"thing-{version}.tar.gz"
        with tarfile.open(asset, "w:gz") as archive:
            archive.add(tree, arcname=tree.name)
        digest = hashlib.sha256(asset.read_bytes()).hexdigest()
        line = f"{digest}  {asset.name}\n"
        if sums == "sidecar":
            (assets / f"{asset.name}.sha256").write_text(line)
        elif sums == "SHA256SUMS":
            (assets / "SHA256SUMS").write_text(f"{'0' * 64}  other\n{line}")
        if latest:
            api = self.services / "api/repos/owner/thing/releases"
            api.mkdir(parents=True, exist_ok=True)
            (api / "latest").write_text(json.dumps({"tag_name": f"v{version}"}))
        return digest

    def listed(self, name: str, version: str) -> None:
        (self.services / f"aur/rpc/v5/info?arg[]={name}").write_text(
            json.dumps({"results": [{"Version": version}]})
        )

    def run_action(self, **inputs: str) -> tuple[int, str]:
        mirrors = {
            "https://github.com": "github",
            "https://api.github.com": "api",
            "https://raw.githubusercontent.com": "raw",
            "https://aur.archlinux.org": "aur",
            "ssh://aur@aur.archlinux.org": "aur",
        }
        environment = {
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "FAKE_STATE": str(self.state),
            "AUR_PUBLISH_MIRROR": ",".join(
                f"{url}={(self.services / part).as_uri()}" for url, part in mirrors.items()
            ),
            "AUR_PUBLISH_DOCKER": str(self.root / "bin/docker"),
            "AUR_PUBLISH_DELAY": "0",
            "GITHUB_WORKSPACE": str(self.project),
            "GITHUB_OUTPUT": str(self.state / "output"),
            "GITHUB_STEP_SUMMARY": str(self.state / "summary"),
            "INPUT_PACKAGE": "pkg",
            "INPUT_CHECK": "check.sh",
            "INPUT_REPOSITORY": "owner/thing",
            "INPUT_PUBLISH": "false",
            "INPUT_VERSION": "",
            "INPUT_SSH_KEY": "",
            "INPUT_SSH_KEY_NAME": "THING_AUR_KEY",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        if inputs.get("publish") in ("true", "create"):
            environment["INPUT_SSH_KEY"] = (self.root / "id").read_text()
        environment.update({f"INPUT_{k.upper()}": v for k, v in inputs.items()})
        said = io.StringIO()
        (self.state / "output").write_text("")
        with mock.patch.dict(os.environ, environment), contextlib.redirect_stdout(said):
            status = publish.main()
        return status, said.getvalue()

    def result(self) -> str:
        lines = (self.state / "output").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines).get("result", "")

    def aur(self, *command: str) -> str:
        return subprocess.run(
            ["git", "--git-dir", str(self.services / "aur/thing-bin.git"), *command],
            capture_output=True, text=True, check=False,
        ).stdout

    def commits(self) -> list[str]:
        return self.aur("log", "--format=%s", "master").splitlines()

    def log(self) -> str:
        path = self.state / "log"
        return path.read_text() if path.exists() else ""


class Publication(Harness):
    def test_first_publication_then_nothing_then_the_next_release(self) -> None:
        status, said = self.run_action(publish="create")
        self.assertEqual((status, self.result()), (0, "published"), said)
        self.assertEqual(self.commits(), ["thing-bin 1.0.0-1"])
        pkgbuild = self.aur("show", "master:PKGBUILD")
        digest = hashlib.sha256(
            (self.services / "github/owner/thing/releases/download/v1.0.0/thing-1.0.0.tar.gz")
            .read_bytes()
        ).hexdigest()
        # Only the version and the checksum differ from the template.
        self.assertEqual(
            pkgbuild, PKGBUILD.replace("0.0.1", "1.0.0").replace("'0000'", f"'{digest}'")
        )
        self.assertIn("pkgver = 1.0.0", self.aur("show", "master:.SRCINFO"))
        self.assertEqual(
            self.aur("ls-tree", "--name-only", "master").split(),
            [".SRCINFO", "PKGBUILD", "wrapper.sh"],
        )
        self.assertIn("pacman -Syu --noconfirm --needed git\n", self.log())
        self.assertIn("checked thing-bin 1.0.0 at /", self.log())

        before = self.log()
        status, said = self.run_action(publish="true")
        self.assertEqual((status, self.result()), (0, "noop"), said)
        self.assertNotIn("pacman", self.log()[len(before):])

        self.release("1.1.0", sums="SHA256SUMS")
        self.listed("thing-bin", "1.1.0-1")
        status, said = self.run_action(publish="true")
        self.assertEqual((status, self.result()), (0, "published"), said)
        self.assertEqual(self.commits(), ["thing-bin 1.1.0-1", "thing-bin 1.0.0-1"])
        self.assertNotIn("::warning::", said)

    def test_a_run_without_the_switch_reports_and_pushes_nothing(self) -> None:
        status, said = self.run_action()
        self.assertEqual((status, self.result()), (0, "report"), said)
        self.assertIn("+pkgver=1.0.0", said)
        self.assertEqual(self.commits(), [])
        self.assertNotIn("ssh ", self.log())

    def test_the_first_publication_is_explicit(self) -> None:
        status, said = self.run_action(publish="true")
        self.assertEqual((status, self.result()), (0, "report"), said)
        self.assertIn("publish 'create'", said)
        self.assertEqual(self.commits(), [])

    def test_an_older_version_is_refused(self) -> None:
        self.assertEqual(self.run_action(publish="create")[0], 0)
        self.release("0.9.0", latest=False)
        status, said = self.run_action(publish="true", version="0.9.0")
        self.assertEqual(status, 1, said)
        self.assertIn("never goes back", said)
        self.assertEqual(self.commits(), ["thing-bin 1.0.0-1"])

    def test_a_packaging_fix_is_a_higher_pkgrel_in_the_template(self) -> None:
        self.assertEqual(self.run_action(publish="create")[0], 0)
        fixed = PKGBUILD.replace("pkgver=0.0.1", "pkgver=1.0.0").replace("pkgrel=1", "pkgrel=2")
        (self.project / "pkg/PKGBUILD").write_text(fixed)
        status, said = self.run_action(publish="true")
        self.assertEqual(status, 0, said)
        self.assertEqual(self.commits()[0], "thing-bin 1.0.0-2")
        self.release("1.1.0")
        self.assertEqual(self.run_action(publish="true")[0], 0)
        self.assertEqual(self.commits()[0], "thing-bin 1.1.0-1")

    def test_a_failing_check_pushes_nothing(self) -> None:
        (self.state / "broken").touch()
        status, said = self.run_action(publish="create")
        self.assertEqual(status, 1, said)
        self.assertEqual(self.commits(), [])

    def test_an_empty_repository_of_a_listed_package_is_not_a_first_publication(self) -> None:
        self.listed("thing-bin", "1.0.0-1")
        status, said = self.run_action(publish="create")
        self.assertEqual(status, 1, said)
        self.assertIn("came back empty", said)
        self.assertEqual(self.commits(), [])

    def test_a_source_package_is_given_the_mcpp_its_release_pins(self) -> None:
        template = PKGBUILD.replace("pkgrel=1", "pkgrel=1\n_mcppver=0")
        (self.project / "pkg/PKGBUILD").write_text(template)
        pinned = self.services / "raw/owner/thing/v1.0.0"
        pinned.mkdir(parents=True)
        (pinned / "xlings.toml").write_text('[dependencies]\nmcpp = "2026.1.2.4"\n')
        (pinned / ".xlings.json").write_text('{"workspace": {"mcpp": "2026.1.2.3"}}')
        status, said = self.run_action(publish="create")
        self.assertEqual(status, 0, said)
        self.assertIn("_mcppver=2026.1.2.4\n", self.aur("show", "master:PKGBUILD"))

    def test_a_release_from_before_the_declaration_pins_it_in_the_state_file(self) -> None:
        template = PKGBUILD.replace("pkgrel=1", "pkgrel=1\n_mcppver=0")
        (self.project / "pkg/PKGBUILD").write_text(template)
        pinned = self.services / "raw/owner/thing/v1.0.0"
        pinned.mkdir(parents=True)
        (pinned / ".xlings.json").write_text('{"workspace": {"mcpp": "2026.1.2.3"}}')
        status, said = self.run_action(publish="create")
        self.assertEqual(status, 0, said)
        self.assertIn("_mcppver=2026.1.2.3\n", self.aur("show", "master:PKGBUILD"))


class Release(Harness):
    def test_a_release_without_the_asset_predates_the_package(self) -> None:
        api = self.services / "api/repos/owner/thing/releases/latest"
        api.write_text(json.dumps({"tag_name": "v0.5.0"}))
        status, said = self.run_action(publish="true")
        self.assertEqual((status, self.result()), (0, "noop"), said)
        self.assertIn("nothing to publish", said)

    def test_an_asset_without_a_checksum_stops(self) -> None:
        self.release("2.0.0", sums="none")
        status, said = self.run_action()
        self.assertEqual(status, 1, said)
        self.assertIn("states no checksum", said)

    def test_another_repository_missing_an_asset_stops(self) -> None:
        status, said = self.run_action(repository="owner/else", version="3.0.0")
        self.assertEqual(status, 1, said)
        self.assertIn("release v3.0.0 of owner/thing holds no thing-3.0.0.tar.gz", said)


class Key(Harness):
    def refused(self, expected: str, **inputs: str) -> str:
        status, said = self.run_action(**inputs)
        self.assertEqual(status, 1, said)
        self.assertIn(expected, said)
        self.assertIn("THING_AUR_KEY", said)
        self.assertNotIn("checked", self.log(), "the key is checked before anything is built")
        return said

    def test_no_secret(self) -> None:
        self.refused("is empty or not set", publish="true", ssh_key="")

    def test_a_public_key(self) -> None:
        public = (self.root / "id.pub").read_text()
        said = self.refused("is not a private key", publish="true", ssh_key=public)
        self.assertNotIn(public.split()[1], said)

    def test_a_key_the_aur_refuses(self) -> None:
        (self.state / "deny").touch()
        said = self.refused("does not accept the key", publish="create")
        self.assertNotIn((self.root / "id").read_text().splitlines()[1], said)
        self.assertIn("StrictHostKeyChecking=yes", self.log())

    def test_the_host_key_is_the_pinned_one(self) -> None:
        listed = subprocess.run(
            ["ssh-keygen", "-lf", str(publish.KNOWN_HOSTS), "-E", "sha256"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("SHA256:RFzBCUItH9LZS0cKB5UE6ceAYhBD5C8GeOBip8Z11+4", listed)


class Native(Harness):
    """An architecture without an Arch image."""

    def test_the_functions_run_and_the_check_sees_the_tree(self) -> None:
        (self.project / "check.sh").write_text(textwrap.dedent("""\
            echo "tree $("$1/usr/bin/thing")" >> "$FAKE_STATE/log"
        """))
        with mock.patch("platform.machine", return_value="aarch64"):
            status, said = self.run_action()
        self.assertEqual((status, self.result()), (0, "report"), said)
        self.assertIn("tree 1.0.0", self.log())

    def test_it_never_publishes(self) -> None:
        with mock.patch("platform.machine", return_value="aarch64"):
            status, said = self.run_action(publish="true")
        self.assertEqual(status, 1, said)
        self.assertIn("x86_64 runner", said)


if __name__ == "__main__":
    unittest.main()
