"""Check release metadata and source bytes without importing the application.

Run with python -I deploy/check_release.py on a Linux CI worker. This checks
consistency within a checkout. Trust in the checkout itself is established
separately, for example through protected branches and code review.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


ALLOWED = (
    "cogs/alliance.py",
    "cogs/bot_operations.py",
    "cogs/changes.py",
    "cogs/gift_hub.py",
    "cogs/gift_operations.py",
    "cogs/health_hub.py",
    "cogs/member_history_hub.py",
    "cogs/member_hub.py",
    "cogs/operations_home.py",
    "cogs/ops_hub.py",
    "cogs/permission_management.py",
    "cogs/player_hub.py",
    "cogs/portfolio_hub.py",
    "cogs/statistics.py",
    "cogs/system_monitor_hub.py",
    "utils/alliance_permissions.py",
    "utils/discord_panel.py",
    "utils/operations_home.py",
    "utils/panel_navigation.py",
    "utils/permissions.py",
)
MAX_MANIFEST = 8 * 1024
MAX_SOURCE = 512 * 1024
MAX_TOTAL = 2 * 1024 * 1024


class InvalidRelease(Exception):
    pass


def read_regular(path, limit):
    """Open each directory and the leaf without following symbolic links."""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise InvalidRelease(f"Expected a bounded regular file: {path.name}")
        with os.fdopen(fd, "rb", closefd=False) as source:
            data = source.read(limit + 1)
        if len(data) != info.st_size:
            raise InvalidRelease(f"Changed size while reading: {path.name}")
        return data
    finally:
        os.close(fd)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidRelease("Duplicate JSON key")
        result[key] = value
    return result


def check_release(root):
    path = Path(__file__).absolute().with_name("release.json")
    release = json.loads(read_regular(path, MAX_MANIFEST).decode("utf-8"),
                         object_pairs_hook=unique_object)
    if not isinstance(release, dict) or set(release) != {"schema", "sequence", "version", "files"}:
        raise InvalidRelease("Invalid release keys")
    if type(release["schema"]) is not int or release["schema"] != 1:
        raise InvalidRelease("Unsupported schema")
    sequence, version, files = release["sequence"], release["version"], release["files"]
    if type(sequence) is not int or not 1 <= sequence <= 2**63 - 1:
        raise InvalidRelease("Invalid release sequence")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,2}", version):
        raise InvalidRelease("Invalid version")
    if not isinstance(files, dict) or set(files) != set(ALLOWED):
        raise InvalidRelease("Unexpected or missing release paths")

    total = 0
    for name in ALLOWED:
        digest = files[name]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise InvalidRelease(f"Invalid SHA-256 for {name}")
        data = read_regular(root.absolute() / name, MAX_SOURCE)
        total += len(data)
        if total > MAX_TOTAL:
            raise InvalidRelease("Combined size exceeds release limit")
        if hashlib.sha256(data).hexdigest() != digest:
            raise InvalidRelease(f"SHA-256 mismatch for {name}")
        try:
            compile(data.decode("utf-8-sig"), name, "exec", dont_inherit=True)
        except (SyntaxError, ValueError, OverflowError, RecursionError) as error:
            raise InvalidRelease(f"Invalid Python source: {name}") from error
    print(f"Verified {version} (sequence {sequence}): {len(files)} files, {total} bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).absolute().parent.parent,
                        help="application root containing cogs/ and utils/")
    args = parser.parse_args()
    try:
        check_release(args.root)
    except InvalidRelease as error:
        print(f"Release check failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError) as error:
        print(f"Release input missing, unsafe or malformed ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
