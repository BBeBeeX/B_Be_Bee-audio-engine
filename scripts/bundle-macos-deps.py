#!/usr/bin/env python3
"""
Bundle and verify macOS dynamic library dependencies for BBeBee audio-engine.

Modes:
  bundle-macos-deps.py <target_dir>
      Bundle all transitive non-system dylibs for audio-engine and libmpv.2.dylib
      flat into <target_dir>, rewrite all Mach-O IDs/deps to @loader_path/<basename>,
      strip foreign LC_RPATH entries, ad-hoc codesign, and verify the directory.

  bundle-macos-deps.py --libmpv-only <target_dir>
      Same bundling and verification, without requiring audio-engine in <target_dir>.

  bundle-macos-deps.py --verify-dir <target_dir> [--libmpv-only]
      Verify an already-staged directory without modifying it.

  bundle-macos-deps.py --verify-archive <archive.tar.gz>
      Extract <archive.tar.gz> into a fresh temporary directory, verify Mach-O
      references/RPATHs/signatures, and run clean-env audio-engine smoke tests.
"""

import argparse
from collections import deque
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile


FORBIDDEN_PATH_TOKENS = ("/opt/homebrew", "/usr/local", "Cellar")
ALLOWED_RPATHS = ("@executable_path", "@loader_path")


def is_system_lib(dep: str) -> bool:
    return dep.startswith("/usr/lib/") or dep.startswith("/System/")


def run_checked(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        detail = "\n".join(part for part in (res.stdout.strip(), res.stderr.strip()) if part)
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\n{detail}")
    return res


def get_dylib_id(path: str) -> str | None:
    out = run_checked(["otool", "-D", path]).stdout
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if len(lines) <= 1:
        return None
    return lines[1]


def get_deps(path: str, is_exe: bool) -> list[str]:
    out = run_checked(["otool", "-L", path]).stdout
    lines = out.splitlines()[1:]
    dylib_id = None if is_exe else get_dylib_id(path)
    skipped_self_id = False
    deps: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            continue
        dep = re.sub(r"\s+\(compatibility version .*$", "", stripped)
        if not is_exe and dylib_id and not skipped_self_id and dep == dylib_id:
            skipped_self_id = True
            continue
        if not is_system_lib(dep):
            deps.append(dep)
    return deps


def get_rpaths(path: str) -> list[str]:
    out = run_checked(["otool", "-l", path]).stdout
    rpaths: list[str] = []
    lines = out.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].strip() == "cmd LC_RPATH":
            j = i + 1
            while j < len(lines) and j <= i + 5:
                candidate = lines[j].strip()
                if candidate.startswith("cmd ") or candidate.startswith("Load command "):
                    break
                m = re.match(r"^path\s+(.+?)\s+\(offset\s+\d+\)$", candidate)
                if m:
                    rpaths.append(m.group(1).strip())
                    break
                j += 1
        i += 1
    return rpaths


def build_cellar_index() -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for root in ("/opt/homebrew/Cellar", "/usr/local/Cellar"):
        if not os.path.isdir(root):
            continue
        for dirpath, _, filenames in os.walk(root):
            for name in filenames:
                if name.endswith(".dylib"):
                    index.setdefault(name, []).append(os.path.join(dirpath, name))
    return index


class CellarLookup:
    def __init__(self) -> None:
        self._index: dict[str, list[str]] | None = None

    def find(self, basename: str) -> str | None:
        if self._index is None:
            self._index = build_cellar_index()
        matches = self._index.get(basename, [])
        for match in matches:
            if os.path.exists(match):
                return match
        return None


def expand_rpath(rpath: str, loader_dirs: list[str], exe_dir: str) -> list[str]:
    if rpath.startswith("@loader_path"):
        suffix = rpath[len("@loader_path"):].lstrip("/")
        return [os.path.normpath(os.path.join(d, suffix)) for d in loader_dirs]
    if rpath.startswith("@executable_path"):
        suffix = rpath[len("@executable_path"):].lstrip("/")
        return [os.path.normpath(os.path.join(exe_dir, suffix))]
    return [rpath]


def resolve_dep(
    dep: str,
    referring_staged: str,
    orig_source: str,
    real_source: str,
    target_dir: str,
    cellar: CellarLookup,
) -> str:
    dep_base = os.path.basename(dep)
    loader_dirs = []
    for src in (orig_source, real_source, referring_staged):
        d = os.path.dirname(src)
        if d and d not in loader_dirs:
            loader_dirs.append(d)

    candidates: list[str] = []
    if dep.startswith("@loader_path/"):
        sub = dep[len("@loader_path/"):]
        for d in loader_dirs:
            candidates.append(os.path.normpath(os.path.join(d, sub)))
        candidates.append(os.path.join(target_dir, dep_base))
    elif dep.startswith("@executable_path/"):
        sub = dep[len("@executable_path/"):]
        candidates.append(os.path.normpath(os.path.join(target_dir, sub)))
        candidates.append(os.path.join(target_dir, dep_base))
    elif dep.startswith("@rpath/"):
        sub = dep[len("@rpath/"):]
        candidates.append(os.path.join(target_dir, sub))
        candidates.append(os.path.join(target_dir, dep_base))
        for rp in get_rpaths(referring_staged):
            for rp_dir in expand_rpath(rp, loader_dirs, target_dir):
                candidates.append(os.path.normpath(os.path.join(rp_dir, sub)))
                candidates.append(os.path.normpath(os.path.join(rp_dir, dep_base)))
        candidates.append(os.path.join("/opt/homebrew/lib", dep_base))
        candidates.append(os.path.join("/usr/local/lib", dep_base))
        candidates.extend(sorted(glob.glob(f"/opt/homebrew/opt/*/lib/{dep_base}")))
        candidates.extend(sorted(glob.glob(f"/usr/local/opt/*/lib/{dep_base}")))
        cellar_hit = cellar.find(dep_base)
        if cellar_hit:
            candidates.append(cellar_hit)
    else:
        candidates.append(dep)

    for cand in candidates:
        if os.path.exists(cand):
            return cand

    raise RuntimeError(
        f"Unresolved dynamic library dependency '{dep}' referenced by '{referring_staged}'"
    )


def normalize_libmpv_entries(target_dir: str) -> str:
    mpv_path = os.path.join(target_dir, "libmpv.2.dylib")
    if not os.path.lexists(mpv_path):
        raise RuntimeError(f"Required entry missing: {mpv_path}")

    if os.path.islink(mpv_path):
        real_mpv = os.path.realpath(mpv_path)
        if not os.path.isfile(real_mpv):
            raise RuntimeError(f"Broken libmpv.2.dylib symlink target: {real_mpv}")
        tmp_mpv = os.path.join(target_dir, ".libmpv.2.dylib.tmp")
        shutil.copyfile(real_mpv, tmp_mpv)
        os.unlink(mpv_path)
        os.replace(tmp_mpv, mpv_path)

    if not os.path.isfile(mpv_path):
        raise RuntimeError(f"libmpv.2.dylib is not a regular file: {mpv_path}")
    os.chmod(mpv_path, 0o755)

    mpv_symlink = os.path.join(target_dir, "libmpv.dylib")
    if os.path.lexists(mpv_symlink):
        if not os.path.islink(mpv_symlink) or os.readlink(mpv_symlink) != "libmpv.2.dylib":
            os.unlink(mpv_symlink)
            os.symlink("libmpv.2.dylib", mpv_symlink)
    else:
        os.symlink("libmpv.2.dylib", mpv_symlink)

    return mpv_path


def bundle_macos(target_dir: str, require_exe: bool = True) -> None:
    target_dir = os.path.abspath(target_dir)
    exe_path = os.path.join(target_dir, "audio-engine")
    if require_exe and not os.path.isfile(exe_path):
        raise RuntimeError(f"Required executable missing: {exe_path}")

    mpv_path = normalize_libmpv_entries(target_dir)

    print(f"[bundle-macos] Collecting transitive dependencies into {target_dir}...")
    real_to_canonical: dict[str, str] = {os.path.realpath(mpv_path): "libmpv.2.dylib"}

    initial_dylibs = sorted(
        name
        for name in os.listdir(target_dir)
        if name.endswith(".dylib")
        and os.path.isfile(os.path.join(target_dir, name))
        and not os.path.islink(os.path.join(target_dir, name))
    )
    for name in initial_dylibs:
        real_p = os.path.realpath(os.path.join(target_dir, name))
        real_to_canonical.setdefault(real_p, name)

    queue: deque[tuple[str, str, str, bool]] = deque()
    if os.path.isfile(exe_path):
        queue.append((exe_path, exe_path, os.path.realpath(exe_path), True))
    for name in initial_dylibs:
        full = os.path.join(target_dir, name)
        queue.append((full, full, os.path.realpath(full), False))

    visited_staged: set[str] = set()
    cellar = CellarLookup()

    while queue:
        staged_path, orig_src, real_src, is_exe = queue.popleft()
        staged_norm = os.path.abspath(staged_path)
        if staged_norm in visited_staged:
            continue
        visited_staged.add(staged_norm)

        for dep in get_deps(staged_path, is_exe):
            dep_base = os.path.basename(dep)
            existing = os.path.join(target_dir, dep_base)
            if os.path.exists(existing):
                existing_real = os.path.realpath(existing)
                if os.path.dirname(existing_real) == target_dir and os.path.isfile(existing_real):
                    if existing_real not in visited_staged:
                        queue.append((existing_real, existing_real, existing_real, False))
                    continue

            if os.path.islink(existing):
                os.unlink(existing)

            resolved = resolve_dep(dep, staged_path, orig_src, real_src, target_dir, cellar)
            dep_real = os.path.realpath(resolved)
            if dep_real in real_to_canonical:
                canonical = real_to_canonical[dep_real]
                if dep_base != canonical and not os.path.lexists(existing):
                    os.symlink(canonical, existing)
                    print(f"  ~ Linked {dep_base} -> {canonical}")
                continue

            shutil.copyfile(dep_real, existing)
            os.chmod(existing, 0o755)
            real_to_canonical[dep_real] = dep_base
            print(f"  + Copied {dep_base} (from {dep_real})")
            queue.append((existing, resolved, dep_real, False))

    regular_dylibs = sorted(
        os.path.join(target_dir, name)
        for name in os.listdir(target_dir)
        if name.endswith(".dylib")
        and os.path.isfile(os.path.join(target_dir, name))
        and not os.path.islink(os.path.join(target_dir, name))
    )
    all_binaries = ([exe_path] if os.path.isfile(exe_path) else []) + regular_dylibs
    print(f"[bundle-macos] Rewriting Mach-O IDs, load paths, and RPATHs for {len(all_binaries)} binaries...")

    for b in all_binaries:
        base = os.path.basename(b)
        is_exe = base == "audio-engine"
        os.chmod(b, 0o755)

        if not is_exe:
            desired_id = f"@loader_path/{base}"
            if get_dylib_id(b) != desired_id:
                run_checked(["install_name_tool", "-id", desired_id, b])

        for rp in get_rpaths(b):
            if rp not in ALLOWED_RPATHS:
                run_checked(["install_name_tool", "-delete_rpath", rp, b])

        remaining_rpaths = set(get_rpaths(b))
        for required_rp in ALLOWED_RPATHS:
            if required_rp not in remaining_rpaths:
                run_checked(["install_name_tool", "-add_rpath", required_rp, b])

        seen_deps: set[str] = set()
        for dep in get_deps(b, is_exe):
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            target_dep = f"@loader_path/{os.path.basename(dep)}"
            if dep != target_dep:
                run_checked(["install_name_tool", "-change", dep, target_dep, b])

    print("[bundle-macos] Ad-hoc codesigning all binaries...")
    for b in all_binaries:
        run_checked(["codesign", "--force", "--sign", "-", b])

    verify_bundle_dir(target_dir, require_exe=require_exe)
    print(f"[bundle-macos] Complete! macOS bundle in {target_dir} is self-contained and verified.")


def has_forbidden_token(value: str) -> bool:
    return any(tok in value for tok in FORBIDDEN_PATH_TOKENS)


def verify_bundle_dir(target_dir: str, require_exe: bool = True) -> None:
    target_dir = os.path.abspath(target_dir)
    if not os.path.isdir(target_dir):
        raise RuntimeError(f"Target directory does not exist: {target_dir}")

    errors: list[str] = []

    for entry in sorted(os.listdir(target_dir)):
        full = os.path.join(target_dir, entry)
        if os.path.isdir(full) and not os.path.islink(full):
            errors.append(f"Unexpected subdirectory in flat bundle: {entry}/")

    mpv2 = os.path.join(target_dir, "libmpv.2.dylib")
    if not os.path.isfile(mpv2) or os.path.islink(mpv2):
        errors.append("libmpv.2.dylib must exist as a regular file")

    mpv_alias = os.path.join(target_dir, "libmpv.dylib")
    if not os.path.lexists(mpv_alias):
        errors.append("libmpv.dylib missing")
    else:
        resolved_alias = os.path.realpath(mpv_alias)
        if not os.path.isfile(resolved_alias) or os.path.dirname(resolved_alias) != os.path.realpath(target_dir):
            errors.append(f"libmpv.dylib does not resolve inside bundle: {resolved_alias}")

    exe_path = os.path.join(target_dir, "audio-engine")
    if require_exe:
        if not os.path.isfile(exe_path) or os.path.islink(exe_path):
            errors.append("audio-engine executable missing or is a symlink")
        elif (os.stat(exe_path).st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)) == 0:
            errors.append("audio-engine is missing executable permission bit")

    regular_dylibs = sorted(
        os.path.join(target_dir, name)
        for name in os.listdir(target_dir)
        if name.endswith(".dylib")
        and os.path.isfile(os.path.join(target_dir, name))
        and not os.path.islink(os.path.join(target_dir, name))
    )
    symlink_dylibs = sorted(
        os.path.join(target_dir, name)
        for name in os.listdir(target_dir)
        if name.endswith(".dylib") and os.path.islink(os.path.join(target_dir, name))
    )

    for link in symlink_dylibs:
        target = os.readlink(link)
        if os.path.isabs(target):
            errors.append(f"Symlink {os.path.basename(link)} uses absolute target: {target}")
        resolved = os.path.realpath(link)
        if not os.path.isfile(resolved) or os.path.dirname(resolved) != os.path.realpath(target_dir):
            errors.append(f"Symlink {os.path.basename(link)} -> {target} escapes bundle or is dangling")

    macho_files = ([exe_path] if require_exe and os.path.isfile(exe_path) else []) + regular_dylibs
    for path in macho_files:
        base = os.path.basename(path)
        is_exe = base == "audio-engine"

        if not is_exe:
            dylib_id = get_dylib_id(path)
            expected_id = f"@loader_path/{base}"
            if dylib_id != expected_id:
                errors.append(f"{base}: LC_ID_DYLIB is '{dylib_id}', expected '{expected_id}'")
            if dylib_id and has_forbidden_token(dylib_id):
                errors.append(f"{base}: LC_ID_DYLIB contains forbidden path token: {dylib_id}")

        for dep in get_deps(path, is_exe):
            if has_forbidden_token(dep):
                errors.append(f"{base}: external dependency path forbidden: {dep}")
                continue
            if not dep.startswith("@loader_path/"):
                errors.append(f"{base}: non-system dependency must use @loader_path/: {dep}")
                continue
            rel = dep[len("@loader_path/"):]
            if not os.path.exists(os.path.join(target_dir, rel)):
                errors.append(f"{base}: bundled dependency missing for {dep}")

        for rp in get_rpaths(path):
            if has_forbidden_token(rp) or rp not in ALLOWED_RPATHS:
                errors.append(f"{base}: disallowed LC_RPATH '{rp}'")

    sign_targets = macho_files + symlink_dylibs
    for path in sign_targets:
        res = subprocess.run(["codesign", "--verify", "--strict", path], capture_output=True, text=True)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            errors.append(f"{os.path.basename(path)}: codesign --verify --strict failed: {detail}")

    if errors:
        formatted = "\n  - ".join(errors)
        raise RuntimeError(f"macOS bundle verification failed ({len(errors)} error(s)):\n  - {formatted}")

    print(f"[verify-bundle] OK: {len(macho_files)} Mach-O files and {len(symlink_dylibs)} symlinks verified.")


def verify_archive(archive_path: str) -> None:
    archive_path = os.path.abspath(archive_path)
    if not os.path.isfile(archive_path):
        raise RuntimeError(f"Archive not found: {archive_path}")

    entries = [line for line in run_checked(["tar", "-tzf", archive_path]).stdout.splitlines() if line]
    if not entries:
        raise RuntimeError(f"Archive is empty: {archive_path}")
    bad_entries = [
        e for e in entries
        if e == "." or e.startswith("./") or e.startswith("/") or "/" in e or e.startswith("._")
    ]
    if bad_entries:
        raise RuntimeError(
            "Archive contains invalid entry names (expected flat top-level filenames without './'): "
            + ", ".join(bad_entries[:10])
        )

    temp_dir = tempfile.mkdtemp(prefix="bbebee-macos-smoke-")
    try:
        print(f"[verify-archive] Extracting {archive_path} -> {temp_dir}...")
        run_checked(["tar", "-xzf", archive_path, "-C", temp_dir])
        verify_bundle_dir(temp_dir, require_exe=True)

        clean_env = dict(os.environ)
        for var in (
            "DYLD_LIBRARY_PATH",
            "DYLD_FALLBACK_LIBRARY_PATH",
            "DYLD_FRAMEWORK_PATH",
            "DYLD_INSERT_LIBRARIES",
        ):
            clean_env.pop(var, None)

        exe_path = os.path.join(temp_dir, "audio-engine")

        print("[verify-archive] Running --version smoke test without DYLD_LIBRARY_PATH...")
        ver_res = subprocess.run(
            [exe_path, "--version"],
            env=clean_env,
            cwd=temp_dir,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if ver_res.returncode != 0 or "audio-engine" not in ver_res.stdout:
            raise RuntimeError(
                f"--version smoke test failed (code={ver_res.returncode}):\n"
                f"stdout={ver_res.stdout.strip()}\nstderr={ver_res.stderr.strip()}"
            )
        print(f"  [OK] {ver_res.stdout.strip()}")

        print("[verify-archive] Running init/dispose IPC smoke test (mpvAvailable=true)...")
        ipc_input = '{"action":"init","config":{"fftSize":128,"deviceId":"default"}}\n{"action":"dispose"}\n'
        ipc_res = subprocess.run(
            [exe_path],
            input=ipc_input,
            env=clean_env,
            cwd=temp_dir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if ipc_res.returncode != 0:
            raise RuntimeError(
                f"IPC smoke test exited with code {ipc_res.returncode}:\n"
                f"stdout={ipc_res.stdout.strip()}\nstderr={ipc_res.stderr.strip()}"
            )

        ready_msg = None
        for line in ipc_res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and parsed.get("type") == "ready":
                ready_msg = parsed
                break

        if not ready_msg or ready_msg.get("mpvAvailable") is not True:
            raise RuntimeError(
                f"IPC smoke test did not report ready with mpvAvailable=true.\n"
                f"ready={ready_msg}\nstdout={ipc_res.stdout.strip()}\nstderr={ipc_res.stderr.strip()}"
            )
        print(f"  [OK] ready received: {json.dumps(ready_msg)}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Bundle and verify macOS BBeBee audio-engine dependencies.")
    parser.add_argument("target_dir", nargs="?", help="Directory to bundle")
    parser.add_argument("--libmpv-only", action="store_true", help="Do not require audio-engine executable")
    parser.add_argument("--verify-dir", metavar="DIR", help="Verify an existing staged directory")
    parser.add_argument("--verify-archive", metavar="TAR_GZ", help="Extract and smoke-test a .tar.gz archive")
    args = parser.parse_args()

    try:
        if args.verify_archive:
            verify_archive(args.verify_archive)
        elif args.verify_dir:
            verify_bundle_dir(args.verify_dir, require_exe=not args.libmpv_only)
        else:
            target = args.target_dir or "resources/macos"
            bundle_macos(target, require_exe=not args.libmpv_only)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
