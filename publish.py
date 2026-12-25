#!/usr/bin/env python3
"""Keep one package of the Arch User Repository at a published GitHub release.

The package directory holds a PKGBUILD that is a template. The version, the
mcpp a source package builds with and the checksums of release archives are
written into a copy of it. The copy is built, installed and checked, compared
with what the AUR holds, and pushed when the run is told to publish.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
KNOWN_HOSTS = HERE / "aur.archlinux.org.known_hosts"
IMAGE = "archlinux:base-devel"
AUR = "https://aur.archlinux.org"
AUR_SSH = "ssh://aur@aur.archlinux.org"
AUTHOR = "github-actions[bot]"
AUTHOR_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
ATTEMPTS = 5
# A failure that says one of these passes by itself: the AUR under maintenance,
# a gateway, a dropped connection.
TRANSIENT = (
    "maintenance",
    "temporarily unavailable",
    "service unavailable",
    "timed out",
    "timeout",
    "connection reset",
    "connection closed",
    "remote end hung up",
    "ssh_exchange_identification",
    "502",
    "503",
    "504",
)
RELEASE_ASSET = re.compile(
    r"https://github\.com/([^/]+/[^/]+)/releases/download/([^/]+)/([^/?#]+)"
)


class Failure(Exception):
    """A reason to stop, worded for the person who reads the log."""


class NotReleased(Exception):
    """The release holds no asset the package is made of."""


def endpoint(url: str) -> str:
    """The URL to use. AUR_PUBLISH_MIRROR (`prefix=replacement`, comma
    separated) lets the tests stand in for the services."""
    for rule in filter(None, os.environ.get("AUR_PUBLISH_MIRROR", "").split(",")):
        prefix, replacement = rule.split("=", 1)
        if url.startswith(prefix):
            return replacement + url[len(prefix):]
    return url


def pause(attempt: int) -> None:
    time.sleep(float(os.environ.get("AUR_PUBLISH_DELAY", "10")) * 2**attempt)


def environment(**extra: str) -> dict[str, str]:
    """The environment of every program the action starts: without the key."""
    env = {k: v for k, v in os.environ.items() if k not in ("INPUT_SSH_KEY", "INPUT_TOKEN")}
    env.update(extra)
    return env


def run(argv: list[str], *, cwd: Path | None = None, retry: bool = False, **extra: str) -> str:
    for attempt in range(ATTEMPTS):
        done = subprocess.run(
            argv, cwd=cwd, env=environment(**extra), capture_output=True, text=True
        )
        if done.returncode == 0:
            return done.stdout
        detail = done.stderr.strip() or done.stdout.strip()
        transient = any(mark in detail.lower() for mark in TRANSIENT)
        if not (retry and transient) or attempt == ATTEMPTS - 1:
            break
        pause(attempt)
    raise Failure(f"`{' '.join(argv[:2])}` failed: {detail}")


def fetch(url: str, *, head: bool = False) -> bytes | None:
    """The body at a URL, or None where there is nothing."""
    request = urllib.request.Request(endpoint(url), method="HEAD" if head else "GET")
    token = os.environ.get("INPUT_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return b"" if head else response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code < 500 and error.code != 429:
                raise Failure(f"{url}: HTTP {error.code}") from error
            cause: Exception = error
        except urllib.error.URLError as error:
            if isinstance(error.reason, FileNotFoundError):
                return None
            cause = error
        except (TimeoutError, ConnectionError) as error:
            cause = error
        if attempt < ATTEMPTS - 1:
            pause(attempt)
    raise Failure(f"{url}: {cause}")


# ── the template ────────────────────────────────────────────────────────

FIELDS = r"""
source "$1" >&2 || exit 1
emit() { printf '%s\0%s\0' "$1" "$2"; }
for x in "${pkgname[@]}"; do emit pkgname "$x"; done
for x in "${arch[@]}"; do emit arch "$x"; done
for s in '' "${arch[@]/#/_}"; do
    v="source$s[@]"; for x in "${!v}"; do emit "source$s" "$x"; done
    v="sha256sums$s[@]"; for x in "${!v}"; do emit "sha256sums$s" "$x"; done
done
"""


def fields(pkgbuild: Path) -> dict[str, list[str]]:
    """The arrays of a PKGBUILD, as bash reads them."""
    out = run(["bash", "-c", FIELDS, "bash", str(pkgbuild)], cwd=pkgbuild.parent)
    parts = out.split("\0")[:-1]
    found: dict[str, list[str]] = {}
    for key, value in zip(parts[::2], parts[1::2]):
        found.setdefault(key, []).append(value)
    return found


def source_entry(entry: str) -> tuple[str, str]:
    """(file name, location) of one `source` entry."""
    name, separator, location = entry.partition("::")
    if not separator:
        name, location = entry.rstrip("/").rsplit("/", 1)[-1], entry
    return name, location


def assign(text: str, key: str, value: str) -> str:
    changed, count = re.subn(rf"(?m)^{key}=.*$", lambda _: f"{key}={value}", text, count=1)
    if not count:
        raise Failure(f"the PKGBUILD has no `{key}=` line")
    return changed


def release_digest(url: str, repository: str) -> str:
    """The SHA-256 a release states for one of its assets."""
    match = RELEASE_ASSET.fullmatch(url)
    assert match
    owner, tag, asset = match.groups()
    for sums in (f"{url}.sha256", f"https://github.com/{owner}/releases/download/{tag}/SHA256SUMS"):
        body = fetch(sums)
        for line in (body or b"").decode("utf-8", "replace").splitlines():
            stated = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(?:\./)?(\S+)", line.strip())
            if stated and stated[2] == asset:
                return stated[1].lower()
    if fetch(url, head=True) is not None:
        raise Failure(f"release {tag} of {owner} states no checksum for {asset}")
    if owner == repository:
        raise NotReleased(f"release {tag} holds no {asset}")
    raise Failure(f"release {tag} of {owner} holds no {asset}")


def fill_checksums(pkgbuild: Path, repository: str) -> None:
    found = fields(pkgbuild)
    text = pkgbuild.read_text(encoding="utf-8")
    for suffix in [""] + [f"_{a}" for a in found.get("arch", [])]:
        sources = found.get(f"source{suffix}", [])
        if not sources:
            continue
        array = re.search(rf"(?ms)^sha256sums{suffix}=\((.*?)\)", text)
        quoted = list(re.finditer(r"'[^']*'|\"[^\"]*\"", array[1])) if array else []
        if len(quoted) != len(sources):
            raise Failure(
                f"`sha256sums{suffix}=(...)` must hold one quoted entry for each "
                f"of the {len(sources)} entries of `source{suffix}`"
            )
        body = array[1]
        for entry, place in reversed(list(zip(sources, quoted))):
            location = source_entry(entry)[1]
            if RELEASE_ASSET.fullmatch(location):
                digest = release_digest(location, repository)
                body = f"{body[:place.start()]}'{digest}'{body[place.end():]}"
        text = text[:array.start(1)] + body + text[array.end(1):]
    pkgbuild.write_text(text, encoding="utf-8")


def released_version(repository: str) -> str:
    url = f"https://api.github.com/repos/{repository}/releases/latest"
    body = fetch(url)
    if body is None:
        raise Failure(f"{repository} has no published release")
    return json.loads(body)["tag_name"].removeprefix("v")


def build_mcpp(repository: str, version: str) -> str:
    """The mcpp the released tree pins, which a source package builds with: that of its
    xlings.toml, or of the .xlings.json a project had before it."""
    tree = f"https://raw.githubusercontent.com/{repository}/v{version}"
    if body := fetch(f"{tree}/xlings.toml"):
        pinned = tomllib.loads(body.decode("utf-8")).get("dependencies", {}).get("mcpp")
    else:
        body = fetch(f"{tree}/.xlings.json")
        pinned = json.loads(body).get("workspace", {}).get("mcpp") if body else None
    if not isinstance(pinned, str):
        raise Failure(f"v{version} of {repository} pins no mcpp in xlings.toml or .xlings.json")
    return pinned


def render(template: Path, target: Path, repository: str, version: str) -> str:
    """Write the package of `version` into `target` and return its name."""
    if not (template / "PKGBUILD").is_file():
        raise Failure(f"{template} holds no PKGBUILD")
    target.mkdir()
    for item in sorted(template.iterdir()):
        if item.name == ".SRCINFO":
            continue
        if not item.is_file():
            raise Failure(f"{item}: a package directory holds files only")
        shutil.copy(item, target / item.name)
    pkgbuild = target / "PKGBUILD"
    text = pkgbuild.read_text(encoding="utf-8")
    # A packaging fix of a released version is made in the template, by giving
    # that pkgver a higher pkgrel.
    stated = re.search(r"(?m)^pkgver=['\"]?([^'\"\s#]+)", text)
    if not stated or stated[1] != version:
        text = assign(text, "pkgrel", "1")
    text = assign(text, "pkgver", version)
    if re.search(r"(?m)^_mcppver=", text):
        text = assign(text, "_mcppver", build_mcpp(repository, version))
    pkgbuild.write_text(text, encoding="utf-8")
    names = fields(pkgbuild).get("pkgname", [])
    if len(names) != 1:
        raise Failure("the PKGBUILD must name exactly one package")
    fill_checksums(pkgbuild, repository)
    return names[0]


# ── the AUR ─────────────────────────────────────────────────────────────


def full_version(srcinfo: Path) -> str:
    text = srcinfo.read_text(encoding="utf-8")
    values = {}
    for key in ("epoch", "pkgver", "pkgrel"):
        match = re.search(rf"(?m)^\s*{key}\s*=\s*(\S+)\s*$", text)
        values[key] = match[1] if match else None
    if not values["pkgver"] or not values["pkgrel"]:
        raise Failure(f"{srcinfo} states no pkgver and pkgrel")
    prefix = f"{values['epoch']}:" if values["epoch"] else ""
    return f"{prefix}{values['pkgver']}-{values['pkgrel']}"


def rpc_version(name: str) -> str | None:
    body = fetch(f"{AUR}/rpc/v5/info?arg[]={name}")
    rows = json.loads(body)["results"] if body else []
    return rows[0]["Version"] if rows else None


def clone(name: str, into: Path) -> str | None:
    """Clone the AUR repository. The version it holds, or None before the first
    publication."""
    run(["git", "clone", "--quiet", endpoint(f"{AUR}/{name}.git"), str(into)], retry=True)
    empty = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=into, capture_output=True
    ).returncode
    if not empty:
        if not (into / ".SRCINFO").is_file():
            raise Failure(f"the AUR repository of {name} holds no .SRCINFO")
        return full_version(into / ".SRCINFO")
    if rpc_version(name) is not None:
        raise Failure(f"the AUR lists {name} but its repository came back empty")
    return None


def same_files(package: Path, repository: Path) -> bool:
    tracked = set(run(["git", "ls-files", "-z"], cwd=repository).split("\0")) - {""}
    wanted = {p.name for p in package.iterdir()}
    if tracked != wanted | {".SRCINFO"}:
        return False
    return all((package / n).read_bytes() == (repository / n).read_bytes() for n in wanted)


def stage(package: Path, srcinfo: Path, repository: Path) -> str:
    for name in run(["git", "ls-files", "-z"], cwd=repository).split("\0"):
        if name:
            run(["git", "rm", "--quiet", "--force", "--", name], cwd=repository)
    for item in package.iterdir():
        shutil.copy(item, repository / item.name)
    shutil.copy(srcinfo, repository / ".SRCINFO")
    run(["git", "add", "--all"], cwd=repository)
    return run(["git", "diff", "--cached", "--no-ext-diff"], cwd=repository)


def ssh(key_file: Path) -> list[str]:
    return [
        "ssh", "-F", "/dev/null", "-i", str(key_file), "-l", "aur",
        "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
    ]


def check_key(key: str, secret: str, into: Path) -> Path:
    """Write the key where git can use it, after it has been shown to be one
    the AUR accepts."""
    if not key.strip():
        raise Failure(
            f"the secret {secret} is empty or not set. Add the private key of an AUR "
            f"account to the repository's secrets as {secret}."
        )
    path = into / "key"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(key.replace("\r", "").strip("\n") + "\n")
    read = subprocess.run(
        ["ssh-keygen", "-y", "-P", "", "-f", str(path)],
        env=environment(), capture_output=True,
    )
    if read.returncode:
        raise Failure(
            f"the secret {secret} is not a private key without a passphrase. Store the "
            f"private key file, not the .pub file, as {secret}."
        )
    try:
        run(ssh(path) + ["aur.archlinux.org", "help"], retry=True)
    except Failure as error:
        if "permission denied" in str(error).lower():
            raise Failure(
                f"the AUR does not accept the key of the secret {secret}. Add its public "
                f"key to the AUR account under My Account > SSH Public Key."
            ) from error
        raise
    return path


def push(repository: Path, name: str, version: str, key_file: Path) -> None:
    run(["git", "config", "user.name", AUTHOR], cwd=repository)
    run(["git", "config", "user.email", AUTHOR_EMAIL], cwd=repository)
    run(["git", "commit", "--quiet", "--message", f"{name} {version}"], cwd=repository)
    head = run(["git", "rev-parse", "HEAD"], cwd=repository).strip()
    run(
        ["git", "push", "--quiet", endpoint(f"{AUR_SSH}/{name}.git"), "HEAD:master"],
        cwd=repository, retry=True, GIT_SSH_COMMAND=shlex.join(ssh(key_file)),
    )
    public = endpoint(f"{AUR}/{name}.git")
    for attempt in range(ATTEMPTS):
        remote = run(["git", "ls-remote", public, "refs/heads/master"], retry=True).split()
        if remote and remote[0] == head:
            break
        if attempt == ATTEMPTS - 1:
            raise Failure(f"{public} does not show the pushed commit {head}")
        pause(attempt)
    # The AUR refreshes its index on its own schedule; the push is in either way.
    for attempt in range(20):
        if rpc_version(name) == version:
            return
        time.sleep(float(os.environ.get("AUR_PUBLISH_DELAY", "10")) * 1.5)
    print(f"::warning::{name} {version} is pushed; the AUR's index does not show it yet.")


# ── building and checking ───────────────────────────────────────────────


def in_container(package: Path, out: Path, workspace: Path, check: Path, **extra: str) -> None:
    command = [
        os.environ.get("AUR_PUBLISH_DOCKER", "docker"), "run", "--rm",
        "--volume", f"{package}:/work/pkg:ro",
        "--volume", f"{out}:/work/out",
        "--volume", f"{workspace}:/repo:ro",
        "--volume", f"{HERE / 'container.sh'}:/work/container.sh:ro",
        "--env", f"AUR_CHECK={check.relative_to(workspace)}",
    ]
    for key, value in extra.items():
        command += ["--env", f"{key}={value}"]
    command += [IMAGE, "bash", "/work/container.sh"]
    if subprocess.run(command, env=environment()).returncode:
        raise Failure("the package did not build, install and pass its check")


def natively(package: Path, work: Path, check: Path, **extra: str) -> None:
    """The steps of the PKGBUILD without makepkg, for an architecture that has
    no Arch image. Nothing is installed: the check is given the package's tree."""
    start = work / "native"
    shutil.copytree(package, start)
    (start / "src").mkdir()
    found = fields(start / "PKGBUILD")
    for suffix in ("", f"_{platform.machine()}"):
        sums = found.get(f"sha256sums{suffix}", [])
        for entry, digest in zip(found.get(f"source{suffix}", []), sums):
            name, location = source_entry(entry)
            if "://" in location:
                body = fetch(location)
                if body is None or hashlib.sha256(body).hexdigest() != digest:
                    raise Failure(f"{location} does not have the checksum of its release")
                (start / name).write_bytes(body)
            shutil.copy(start / name, start / "src" / name)
            if re.search(r"\.(tar(\.\w+)?|tgz)$", name):
                run(["tar", "-xf", str(start / name), "-C", str(start / "src")])
    for command in (
        ["bash", str(HERE / "native.sh"), str(start)],
        ["bash", str(check), str(start / "pkg")],
    ):
        if subprocess.run(command, cwd=work, env=environment(**extra)).returncode:
            raise Failure("the package did not build and pass its check")


# ── the run ─────────────────────────────────────────────────────────────


def report(text: str) -> None:
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(text + "\n")


def output(**values: str) -> None:
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as file:
            file.writelines(f"{k}={v}\n" for k, v in values.items())


def publish(work: Path) -> None:
    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or os.getcwd()).resolve()
    repository = os.environ.get("INPUT_REPOSITORY") or os.environ["GITHUB_REPOSITORY"]
    switch = os.environ.get("INPUT_PUBLISH") or "false"
    if switch not in ("false", "true", "create"):
        raise Failure(f"`publish` is false, true or create, not {switch!r}")
    check = (workspace / os.environ["INPUT_CHECK"]).resolve()
    if not check.is_file() or workspace not in check.parents:
        raise Failure(f"no check script at {os.environ['INPUT_CHECK']}")
    containers = platform.machine() == "x86_64"
    if switch != "false" and not containers:
        raise Failure("publishing needs an x86_64 runner")
    key_file = None
    if switch != "false":
        secret = os.environ.get("INPUT_SSH_KEY_NAME") or "AUR_SSH_PRIVATE_KEY"
        key_file = check_key(os.environ.get("INPUT_SSH_KEY", ""), secret, work)

    version = os.environ.get("INPUT_VERSION", "").removeprefix("v") or released_version(repository)
    if not re.fullmatch(r"\d[0-9A-Za-z.]*", version):
        raise Failure(f"{version!r} is not a version")
    package = work / "package"
    try:
        name = render(workspace / os.environ["INPUT_PACKAGE"], package, repository, version)
    except NotReleased as absent:
        print(f"::notice::{absent}: nothing to publish.")
        report(f"{os.environ['INPUT_PACKAGE']}: {absent}; nothing to publish.")
        output(result="noop", version=version)
        return
    held = clone(name, work / "aur")
    if held is not None and same_files(package, work / "aur"):
        report(f"{name}: the AUR already holds {held}.")
        output(result="noop", version=version)
        return

    env = {"AUR_PKGNAME": name, "AUR_PKGVER": version}
    if not containers:
        natively(package, work, check, **env)
        report(f"{name} {version}: built and checked on {platform.machine()}.")
        output(result="report", version=version)
        return

    out = work / "out"
    out.mkdir()
    in_container(package, out, workspace, check, AUR_HELD=held or "", **env)
    if (out / "downgrade").is_file():
        raise Failure(
            f"{name}: the AUR holds {held}, newer than {(out / 'downgrade').read_text().strip()}. "
            f"A publication never goes back."
        )
    built = full_version(out / "SRCINFO")
    diff = stage(package, out / "SRCINFO", work / "aur")
    state = f"the AUR holds {held}" if held else "not on the AUR yet"
    report(f"{name} {built}: built, installed and checked; {state}.\n\n```diff\n{diff}```")

    if key_file is None or (held is None and switch != "create"):
        if held is None and switch == "true":
            print(
                f"::warning::{name} is not on the AUR yet: its first publication is made by "
                f"a run with publish 'create'."
            )
        report(f"{name}: nothing pushed.")
        output(result="report", version=version)
        return
    push(work / "aur", name, built, key_file)
    report(f"{name} {built}: published.")
    output(result="published", version=version)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="aur-publish-", ignore_cleanup_errors=True) as work:
        try:
            publish(Path(work).resolve())
        except (Failure, NotReleased) as failure:
            # One annotation is one line.
            print("::error::" + str(failure).replace("\n", "%0A"))
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
