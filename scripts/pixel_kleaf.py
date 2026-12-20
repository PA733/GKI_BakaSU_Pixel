"""Keep Kleaf's incremental output private to one self-hosted runner workspace."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

if __package__:
    from . import pixel_cache
else:
    import pixel_cache


def version(manifest):
    return pixel_cache.key(pixel_cache.digest(manifest), os.getenv("PIXEL_CLEAN_BUILD", "false"))


def prepare(base, manifest, workspace, runner, arch):
    # One checkout path per runner, stable for Bazel's execroot. A runner
    # processes one job at a time. Never reuse the patched source directory.
    slot = base / "work-v1" / arch / pixel_cache.key(workspace, runner)[:16]
    kernel, previous, out = slot / "kernel", slot / "previous", slot / "out"
    slot.mkdir(parents=True, exist_ok=True)
    if previous.exists():  # Interrupted during last job's cleanup.
        shutil.rmtree(previous)
    previous.mkdir()
    if kernel.exists():
        kernel.rename(previous / "kernel")
    kernel.mkdir()

    # Never carry partial outputs or different toolchains into another build.
    stamp = out / "finished"
    reuse = (stamp.is_file() and stamp.read_text() == version(manifest) and
             time.time() - stamp.stat().st_mtime < 14 * 86400 and
             int(subprocess.check_output(["du", "-sm", out]).split()[0]) <= 40960)
    if out.exists() and not reuse:
        out.rename(previous / "out")
    out.mkdir(exist_ok=True)
    return kernel, out


def source_times(kernel, previous, finished_ns=0):
    """Give Kbuild the previous mtime only for byte-identical regular files.

    A fresh repo checkout otherwise makes every .c and .h newer than its .o.
    Never backdate changed inputs, follow symlinks or modify Git metadata.
    """
    current = {}
    reused = 0
    for project in ("common", "KernelSU", "Baseband-guard"):
        top = kernel / project
        if top.is_symlink():
            continue
        for directory, dirs, files in os.walk(top):
            if ".git" in dirs:
                dirs.remove(".git")
            for filename in files:
                path = Path(directory) / filename
                info = path.lstat()
                if filename == ".git" or not stat.S_ISREG(info.st_mode):
                    continue
                key = str(path.relative_to(kernel))
                signature = [info.st_mode, pixel_cache.digest(path)]
                old = previous.get(key)
                mtime = info.st_mtime_ns
                if (isinstance(old, list) and len(old) == 3 and old[:2] == signature
                        and isinstance(old[2], int) and 0 < old[2] <= mtime):
                    mtime = old[2]
                    if mtime != info.st_mtime_ns:
                        os.utime(path, ns=(info.st_atime_ns, mtime))
                    reused += 1
                elif mtime <= finished_ns:
                    # Some patches copy files with preserved timestamps. A
                    # changed file must remain newer than the old build.
                    os.utime(path)
                    mtime = path.stat().st_mtime_ns
                current[key] = [*signature, mtime]
    return current, reused


def build(kernel, out, manifest, args, variant="main"):
    start = time.monotonic()
    stamp = out / "finished"
    index = out / "source-times.json"
    previous = {}
    finished_ns = stamp.stat().st_mtime_ns if stamp.is_file() else 0
    if finished_ns and index.is_file():
        try:
            saved = json.loads(index.read_text())
            if isinstance(saved, dict):
                previous = saved
        except (OSError, ValueError):
            print("::warning::Ignoring unreadable source time index")
    stamp.unlink(missing_ok=True)
    current, reused = source_times(kernel, previous, finished_ns)
    print(f"Kleaf: {reused}/{len(current)} unchanged source files", flush=True)
    command = ["tools/bazel", f"--output_root={out}", "build", *args]
    stats = ""
    with subprocess.Popen(command, cwd=kernel, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace") as proc:
        for line in proc.stdout:
            print(line, end="", flush=True)
            if match := re.search(r"INFO: (\d+ processes: .*)", line):
                stats = match[1]
    if proc.returncode:
        raise SystemExit(proc.returncode)
    index.write_text(json.dumps(current))
    stamp.write_text(version(manifest))
    label = "Kleaf 内置 ZRAM" if variant == "--builtin" else "Kleaf 主内核"
    pixel_cache.report(label, f"相同源文件 {reused}/{len(current)} · {stats or '无 Bazel 统计'}",
                       start, out)


if __name__ == "__main__":
    env = os.environ
    manifest = Path(env["RUNNER_TEMP"]) / "pixel-stock/manifest.xml"
    if sys.argv[1] == "prepare":
        kernel, out = prepare(pixel_cache.root(), manifest, env["GITHUB_WORKSPACE"],
                              env["RUNNER_NAME"], env["RUNNER_ARCH"])
        with open(env["GITHUB_ENV"], "a") as stream:
            print(f"KLEAF_OUTPUT_ROOT={out}", file=stream)
        print(kernel)
    elif sys.argv[1] == "build":
        build(Path(env["KERNEL_ROOT"]), Path(env["KLEAF_OUTPUT_ROOT"]), manifest, sys.argv[3:], sys.argv[2])
    else:
        raise SystemExit("Expected prepare or build")
