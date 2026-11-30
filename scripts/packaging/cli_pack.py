#!/usr/bin/env python3
"""Pack the ``aio`` CLI as npm would publish it, and check the version it reports.

A release gives ``aionto-sdk`` and ``@terminal-research/aion`` one version,
and the npm package's ``package.json`` holds it. This builds
``libs/aion-chat-ui`` into its ``dist/`` - which ``npm pack`` packs - packs it
into a scratch directory, unpacks the tarball there and runs the packed
``bin/aio --version``: it has to print the version ``package.json`` holds.
The tarball is the file ``npm publish`` uploads, so this is the CLI a user
installs, not the source tree.

Run with the interpreter on the path, after ``npm ci`` in ``libs/aion-chat-ui``
- ``make chat-pack-check`` does both. Needs ``node`` and ``npm``. Exit status
is 0 when the packed CLI reports the version, 1 otherwise.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CHAT_UI = Path(__file__).resolve().parents[2] / "libs" / "aion-chat-ui"


def packed_version(scratch: Path) -> str:
    """Build and pack the CLI into ``scratch``, unpack it there, and return what its ``aio --version`` prints."""
    subprocess.run(["npm", "run", "build"], cwd=CHAT_UI, check=True, stdout=subprocess.DEVNULL)
    subprocess.run(
        ["npm", "pack", "--silent", "--pack-destination", str(scratch)],
        cwd=CHAT_UI,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    [tarball] = scratch.glob("*.tgz")
    with tarfile.open(tarball) as archive:
        archive.extractall(scratch, filter="data")
    completed = subprocess.run(
        ["node", str(scratch / "package" / "bin" / "aio"), "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def main() -> int:
    """Compare the packed CLI's version with the one ``package.json`` holds."""
    expected = json.loads((CHAT_UI / "package.json").read_text())["version"]
    with tempfile.TemporaryDirectory(prefix="aio-pack-") as scratch:
        try:
            packed = packed_version(Path(scratch))
        except subprocess.CalledProcessError as error:
            print(f"cli_pack: `{' '.join(error.cmd)}` failed with exit status {error.returncode}", file=sys.stderr)
            return 1
    if packed != expected:
        print(f"cli_pack: the packed aio --version prints {packed!r}; package.json holds {expected!r}", file=sys.stderr)
        return 1
    print(f"packed aio --version is {packed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
