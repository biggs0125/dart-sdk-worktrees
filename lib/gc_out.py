#!/usr/bin/env python3
"""Removes the build output directory from idle Dart SDK worktrees.

Only <worktree>/<out> is removed (and recreated empty); sources, uncommitted
changes and branches are untouched. A worktree is idle when all of these are
older than the cutoff:
  - its last commit, checkout or index update,
  - its last build, or last run of a built `dart` binary,
  - the last edit to any uncommitted file.
"""

from __future__ import annotations

import argparse
import glob
import os
import shutil
import stat
import subprocess
import sys
import time
from typing import Iterator

from seed_out import _format_bytes


# Output dirs are moved here (inside the worktrees dir) before being deleted, so
# an interrupted run never leaves a worktree with a partial build.
_TRASH_DIR_NAME = ".nw-gc-trash"

_SECONDS_PER_DAY = 24 * 60 * 60


def _git(worktree: str, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", worktree, *args])


def _mtimes(paths: list[str]) -> Iterator[float]:
    for path in paths:
        try:
            yield os.lstat(path).st_mtime
        except FileNotFoundError:
            continue


def _git_activity(worktree: str) -> Iterator[float]:
    git_dir = os.fsdecode(
        _git(worktree, "rev-parse", "--absolute-git-dir")
    ).rstrip("\n")
    yield from _mtimes(
        [os.path.join(git_dir, f) for f in ("HEAD", "index", "logs/HEAD")]
    )


def _edit_activity(worktree: str) -> Iterator[float]:
    uncommitted = _git(
        worktree, "ls-files", "-z", "--modified", "--others",
        "--exclude-standard",
    )
    yield from _mtimes([
        os.path.join(worktree, os.fsdecode(p))
        for p in uncommitted.split(b"\0") if p
    ])


def _build_activity(out_dir: str) -> Iterator[float]:
    """Yields times of builds and of runs of the built binaries."""
    out_dir = glob.escape(out_dir)
    for pattern in ("*", "*/*", "*/.siso*", "*/.ninja*", "*/dart-sdk/bin/dart"):
        for path in glob.glob(os.path.join(out_dir, pattern)):
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            yield st.st_mtime
            # Listing a directory updates its atime, so only files count.
            if stat.S_ISREG(st.st_mode):
                yield st.st_atime


def _last_used(worktree: str, out_dir: str, cutoff: float) -> float:
    last_used = max(*_git_activity(worktree), *_build_activity(out_dir))
    # Finding uncommitted files can take a while, so skip it if not needed.
    if last_used <= cutoff:
        last_used = max(last_used, *_edit_activity(worktree), 0)
    return last_used


def _disk_usage(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_blocks * 512
            except FileNotFoundError:
                continue
    return total


def _worktrees_with_output(
    worktrees_dir: str, out_dir_name: str
) -> Iterator[tuple[str, str, str]]:
    for name in sorted(os.listdir(worktrees_dir)):
        worktree = os.path.join(worktrees_dir, name)
        out_dir = os.path.join(worktree, out_dir_name)
        if (
            os.path.isfile(os.path.join(worktree, ".git"))
            and os.path.isdir(out_dir)
            and not os.path.islink(out_dir)
            and os.listdir(out_dir)
        ):
            yield name, worktree, out_dir


def _remove_output(out_dir: str, trash_dir: str, name: str) -> None:
    os.makedirs(trash_dir, exist_ok=True)
    os.rename(out_dir, os.path.join(trash_dir, name))
    os.mkdir(out_dir)
    shutil.rmtree(trash_dir)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worktrees-dir", required=True)
    parser.add_argument(
        "--out-dir-name", required=True, help="e.g. 'out' or 'xcodebuild'"
    )
    parser.add_argument("--days", required=True, type=int)
    parser.add_argument(
        "--keep",
        action="append",
        default=[],
        help="Checkout whose output is kept even if idle (repeatable)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    trash_dir = os.path.join(args.worktrees_dir, _TRASH_DIR_NAME)
    if os.path.isdir(trash_dir) and not args.dry_run:
        shutil.rmtree(trash_dir)

    keep = {os.path.realpath(p) for p in args.keep}
    now = time.time()
    cutoff = now - args.days * _SECONDS_PER_DAY
    freed = 0
    for name, worktree, out_dir in _worktrees_with_output(
        args.worktrees_dir, args.out_dir_name
    ):
        if os.path.realpath(worktree) in keep:
            print(f"    {name}: kept (in use by ds or this shell)")
            continue
        try:
            last_used = _last_used(worktree, out_dir, cutoff)
        except subprocess.CalledProcessError:
            print(f"    {name}: kept (git failed)", file=sys.stderr)
            continue
        idle_days = max(0, int((now - last_used) / _SECONDS_PER_DAY))
        if last_used > cutoff:
            print(f"    {name}: kept (idle {idle_days}d)")
            continue
        size = _disk_usage(out_dir)
        if not args.dry_run:
            _remove_output(out_dir, trash_dir, name)
        freed += size
        verb = "would remove" if args.dry_run else "removed"
        print(
            f"    {name}: {verb} {args.out_dir_name}/ "
            f"({_format_bytes(size)}, idle {idle_days}d)"
        )

    if not freed:
        print("    nothing to remove")
    elif args.dry_run:
        print(f"    would free {_format_bytes(freed)}")
    else:
        print(
            f"    freed {_format_bytes(freed)}; "
            "re-seed a worktree with: nw -e <name>"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
