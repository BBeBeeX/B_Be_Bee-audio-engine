#!/usr/bin/env python3
"""Verify that a release archive (.tar.gz/.tgz/.zip) is flat and valid."""
from __future__ import annotations

import argparse
import fnmatch
import os
import sys
import tarfile
import zipfile


def read_archive_entries(archive_path: str) -> list[tuple[str, bool]]:
    lower = archive_path.lower()
    if lower.endswith(".tar.gz") or lower.endswith(".tgz"):
        with tarfile.open(archive_path, "r:gz") as tf:
            return [(m.name, m.isdir()) for m in tf.getmembers()]
    if lower.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            return [(info.filename, info.is_dir()) for info in zf.infolist()]
    raise RuntimeError(
        f"Unsupported archive format (expected .tar.gz, .tgz, or .zip): {archive_path}"
    )


def verify_archive(
    archive_path: str,
    required_names: list[str],
    required_globs: list[str],
) -> int:
    if not os.path.isfile(archive_path):
        raise RuntimeError(f"Archive not found: {archive_path}")

    entries = read_archive_entries(archive_path)
    if not entries:
        raise RuntimeError(f"Archive is empty: {archive_path}")

    errors: list[str] = []
    seen: set[str] = set()

    for name, is_dir in entries:
        if not name:
            errors.append("Empty entry name")
            continue

        if name in seen:
            errors.append(f"Duplicate entry: {name}")
        else:
            seen.add(name)

        if name in (".", "..") or name.startswith("./") or name.startswith("../"):
            errors.append(f"Invalid relative prefix in entry: {name}")
        elif name.startswith("/") or name.startswith("\\"):
            errors.append(f"Absolute path entry not allowed: {name}")
        elif "/" in name or "\\" in name:
            errors.append(f"Nested path entry not allowed (expected flat layout): {name}")

        if is_dir:
            errors.append(f"Directory entry not allowed in flat archive: {name}")

        if name.startswith("._") or name == ".DS_Store":
            errors.append(f"macOS metadata entry not allowed: {name}")

    for req in required_names:
        if req not in seen:
            errors.append(f"Missing required entry: {req}")

    for pattern in required_globs:
        if not any(fnmatch.fnmatchcase(name, pattern) for name in seen):
            errors.append(f"No entry matches required pattern: {pattern}")

    if errors:
        detail = "\n  - ".join(errors)
        raise RuntimeError(
            f"Archive verification failed for {os.path.basename(archive_path)} "
            f"({len(errors)} error(s)):\n  - {detail}"
        )

    return len(entries)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify flat archive entries and required files."
    )
    parser.add_argument("archive", help="Path to .tar.gz, .tgz, or .zip archive")
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="NAME",
        help="Exact top-level filename required in the archive",
    )
    parser.add_argument(
        "--require-glob",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Glob pattern (fnmatchcase) that at least one entry must match",
    )
    args = parser.parse_args()

    try:
        count = verify_archive(args.archive, args.require, args.require_glob)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"[verify-archive] OK: {os.path.basename(args.archive)} ({count} flat entries verified)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
