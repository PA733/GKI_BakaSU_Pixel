#!/usr/bin/env python3
"""Fetch and integrate pinned, optional sources for Pixel android16-6.12."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from pixel_features import TUNABLES, get_features

ROOT = Path(__file__).resolve().parents[1]
PIXEL = ROOT / "pixel"

ANYKERNEL = ("AnyKernel3", "https://github.com/coolzyd9107/AnyKernel3.git",
             "6bed0b71d6ece078250258c2a89365b628b88048")

# feature: (workspace path, upstream, revision). KSU and BBG use Git history
# in Kbuild, so those two checkouts must not be shallow.
GOOGLE_GS = Path("private/google-modules/soc/gs")
GS_FILES = (f"/{GOOGLE_GS}/drivers/block/zram/", f"/{GOOGLE_GS}/include/trace/events/zram.h")
REPOS = {
    "builtin_zram": ("Google-Pixel", "https://github.com/GrapheneOS/kernel_pixel.git",
                     "0ba4747f81af52027f52ce821f4d4b8b704a9acc"),
    "bakasu": ("KernelSU", "https://github.com/Baka-SU/BakaSU.git",
               "ee6f4c6d95aceb355856382e933b796e32df47d1"),
    "susfs": ("susfs4ksu", "https://gitlab.com/simonpunk/susfs4ksu.git",
              "13815a70fb2f25e01783d4dccf5aa031e9facdbc"),
    "unicode": ("Action-Build", "https://github.com/Numbersf/Action-Build.git",
                "af51d063a8d685d95609980116d6ed4fc82b43ae"),
    "lz4kd": ("SukiSU_patch", "https://github.com/ShirkNeko/SukiSU_patch.git",
              "4ee085a39e3c95e44c9cac7af040e83bf926e6fa"),
    "bbg": ("Baseband-guard", "https://github.com/vc-teahouse/Baseband-guard.git",
            "48d9fdea643bcb41d204541400e9d8656b97a54f"),
    "rekernel": ("Re-Kernel", "https://github.com/Sakion-Team/Re-Kernel.git",
                 "ac08296174d7fb2801c0eee1084f067a34f8a0fe"),
    "nomount": ("nomount", "https://github.com/maxsteeel/nomount.git",
                "bf1847f98fed382369c43bfd652cd93774b9b8e3"),
}

# Large GPL patches are downloaded as data, verified before use and applied
# without fuzz. Never run an upstream setup script on the self-hosted runner.
PATCHES = {
    "adios": (
        "firelzrd/adios/8e7feddde8a3bc5206f6592eaa16908be59bed68/"
        "patches/stable/0001-linux6.12.44-ADIOS-3.3.0.patch",
        "ecfa33c53e09ea9ef7cd4d2df3dc7f5a49e467f1b8da74e945367f01ed95c315",
    ),
    "bbr3": (
        "Arushingu/Bernkastel/aec970d4c9b37f76a3bd29af48107ba97184988f/"
        "patches/bbrv3-gki-6.12.patch",
        "465fa05efaa7eb08b8cba80052e52edd2a9791b48538f7fde4dfa1b132e6f1f4",
    ),
}

SOURCES = {
    "bore": "kernel/sched/bore.h",
    "cass": "kernel/sched/cass.h",
    "sbalance": "kernel/irq/sbalance.c",
    "latency_qos": "drivers/cpuidle/lovers_idle.c",
    "damon": "mm/damon/reclaim-adaptive.h",
}


def git(path, *args):
    return subprocess.check_output(["git", "-C", path, *args], text=True).strip()


def checkout(path, url, revision, full_history, *, sparse=()):
    if full_history:
        subprocess.run(["git", "clone", "--no-checkout", url, path], check=True)
        if re.fullmatch(r"[a-fA-F0-9]{7,40}", revision):
            ref = revision
        else:
            git(path, "check-ref-format", "--branch", revision)
            ref = f"refs/remotes/origin/{revision}"
        commit = git(path, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    else:
        path.mkdir()
        git(path, "init", "-q")
        git(path, "remote", "add", "origin", url)
        options = []
        if sparse:
            git(path, "sparse-checkout", "set", "--no-cone", *sparse)
            options.append("--filter=blob:none")
        git(path, "fetch", "-q", "--depth=1", "--no-tags", *options, "origin", revision)
        commit = git(path, "rev-parse", "FETCH_HEAD")
    if re.fullmatch(r"[a-fA-F0-9]{40}", revision) and commit != revision.lower():
        raise ValueError(f"Wrong commit for {url}: {commit}, expected {revision}")
    git(path, "checkout", "-q", "--detach", commit)
    print(f"{path.name}: {commit}")
    return commit


def check_digest(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"SHA256 mismatch for {path.name}")


def prepare_anykernel(path, *, clean):
    """Remove the upstream root-specific branding for rootless builds."""
    script = path / "anykernel.sh"
    body, marker, _ = script.read_text().partition('ui_print "Our Telegram Channel:"')
    label = "Clean GKI kernel build" if clean else "Pixel GKI kernel build"
    body, count = re.subn(r"^kernel\.string=.*$", "kernel.string=" + label, body, flags=re.M)
    if count != 1 or not marker or "BakaSU" in body or "ReSukiSU" in body:
        raise ValueError("Unexpected AnyKernel3 installer layout")
    script.write_text(body)
    (path / "banner").unlink(missing_ok=True)


def fetch(workspace, kernel, features, branch, *, clean=False):
    if clean and features:
        raise ValueError("Refusing optional sources for a clean build")
    name, url, revision = ANYKERNEL
    pins = {name: checkout(workspace / name, url, revision, False)}
    if "bakasu" not in features:
        prepare_anykernel(workspace / name, clean=clean)
    for feature, (name, url, revision) in REPOS.items():
        if ("susfs" if feature == "unicode" else feature) not in features:
            continue
        if feature == "bakasu" and branch:
            revision = branch
        if feature == "susfs":
            config = dict(line.split("=", 1) for line in (workspace / "config/config").read_text().splitlines()
                          if "=" in line and not line.startswith("#"))
            if config.get("custom") == "true" and config.get("gki-android16-6.12"):
                revision = config["gki-android16-6.12"]
                if not re.fullmatch(r"[a-fA-F0-9]{40}", revision):
                    raise ValueError("Custom SUSFS revision must be a full commit ID")
        history = feature in {"bakasu", "bbg"}
        dest = (kernel if history else workspace) / name
        pins[name] = checkout(dest, url, revision, history,
                              sparse=GS_FILES if feature == "builtin_zram" else ())
    for feature, (url, digest) in PATCHES.items():
        if feature in features:
            path = workspace / f"{feature}.patch"
            subprocess.run(["curl", "-fsSL", "--retry", "3", "--max-time", "120",
                            f"https://raw.githubusercontent.com/{url}", "-o", path], check=True)
            check_digest(path, digest)
            pins[feature] = {"source": url, "sha256": digest}
    (workspace / "pixel-sources.json").write_text(json.dumps(pins, indent=2) + "\n")


def apply_patch(common, path, *, allow_upstream=False):
    command = ["git", "apply", "--whitespace=nowarn"]
    # git apply from a subdirectory of an unrelated checkout can report
    # success while skipping every file. Only accept the actual kernel root.
    if Path(git(common, "rev-parse", "--show-toplevel")) != common.resolve():
        raise ValueError(f"Expected a Git checkout at {common}")
    reverse = [*command, "--check", "--reverse", path]
    if allow_upstream and subprocess.run(reverse, cwd=common, stderr=subprocess.DEVNULL).returncode == 0:
        print(f"Already upstream: {path.name}")
        return
    print(f"Applying {path.name}", flush=True)
    result = subprocess.run([*command, path], cwd=common, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        raise ValueError(f"Patch {path.name} failed: {result.stderr.strip()}")
    subprocess.run(reverse, cwd=common, check=True)


def append(path, line):
    if line not in path.read_text().splitlines():
        with path.open("a") as out:
            out.write("\n" + line + "\n")


def add_driver(common, path, config, source, *, symlink=False):
    dest = common / path
    if symlink:
        dest.symlink_to(os.path.relpath(source, dest.parent), target_is_directory=True)
    else:
        shutil.copytree(source, dest)
    append(dest.parent / "Makefile", f"obj-$(CONFIG_{config}) += {dest.name}/")
    append(dest.parent / "Kconfig", f'source "{path}/Kconfig"')


def drivers(workspace, common, features):
    if "bakasu" in features:
        add_driver(common, "drivers/kernelsu", "KSU", common.parent / "KernelSU/kernel", symlink=True)
    if "bbg" in features:
        add_driver(common, "security/baseband-guard", "BBG", common.parent / "Baseband-guard", symlink=True)
    if "rekernel" in features:
        add_driver(common, "drivers/rekernel", "REKERNEL", workspace / "Re-Kernel/LKM-Source")
        install_source(common, "drivers/rekernel/rekernel_rust_binder.c")
        apply_patch(common, PIXEL / "patches/rekernel.patch")
    if "nomount" in features:
        add_driver(common, "fs/nomount", "NOMOUNT", workspace / "nomount/kernel/src")
        # Keep the kernel's normal compiler optimizations and stack protector.
        apply_patch(common, PIXEL / "patches/nomount.patch")


def install_source(common, dest):
    if (common / dest).exists():
        raise ValueError(f"Refusing to overwrite {dest}")
    shutil.copyfile(PIXEL / "src" / Path(dest).name, common / dest)


def patches(workspace, common, features):
    if "bore" in features:
        header = (common / "include/linux/sched.h").read_text()
        slots = "\n".join(f"\tANDROID_KABI_RESERVE({i});" for i in (3, 4, 5))
        if slots not in header.partition("struct task_struct {")[2].partition("\n};")[0]:
            raise ValueError("BORE requires unused GKI task_struct slots 3 through 5")
    for feature, dest in SOURCES.items():
        if feature in features:
            install_source(common, dest)
    if "damon" in features:
        apply_patch(common, PIXEL / "patches/damon-parameter-context.patch", allow_upstream=True)
    for name, (_, digest) in PATCHES.items():
        if name in features:
            path = workspace / f"{name}.patch"
            check_digest(path, digest)
            apply_patch(common, path)
    for name in ("adios", "bbr3", "bore", "cass", "sbalance", "schedutil", "teo",
                 "latency_qos", "damon", "mthp", "mglru"):
        if name in features:
            path = PIXEL / f"patches/{name}.patch"
            apply_patch(common, path, allow_upstream=name == "teo")
    for fs, fixes in {"erofs": ("buffer", "lz4", "xattr"), "f2fs": ("meta-pages", "super-crc")}.items():
        if fs in features:
            for fix in fixes:
                apply_patch(common, PIXEL / f"patches/{fs}-{fix}.patch", allow_upstream=True)
    if features & (TUNABLES | {"builtin_zram"}):
        install_source(common, "kernel/lovers_tune.c")
        append(common / "kernel/Makefile", "obj-y += lovers_tune.o")
        # These patches tune existing GKI capabilities without a new Kconfig.
        for name in ("schedutil", "mthp", "mglru"):
            flag = f"-DPIXEL_{name.upper()}={int(name in features)}"
            append(common / "kernel/Makefile", f"CFLAGS_lovers_tune.o += {flag}")


def builtin(workspace, common, features):
    if "builtin_zram" not in features:
        raise ValueError("Built-in ZRAM was not selected")
    # Build Google's Pixel implementation instead of a second generic driver.
    # The stock boot chain supplies the CPU backend and no EH module.
    source = workspace / "Google-Pixel" / GOOGLE_GS
    dest = common / "drivers/block/zram/gs"
    dest.mkdir()
    for path in (source / "drivers/block/zram").iterdir():
        if (path.name == "Kconfig" or path.suffix in (".c", ".h")) and path.stem != "zcomp_eh":
            shutil.copyfile(path, dest / path.name)
    header = "include/trace/events/zram.h"
    (dest / header).parent.mkdir(parents=True)
    shutil.copyfile(source / header, dest / header)
    shutil.copyfile(PIXEL / "src/gs-Makefile", dest / "Makefile")
    install_source(common, "include/linux/pixel_zram.h")
    append(dest.parent / "Kconfig", 'source "drivers/block/zram/gs/Kconfig"')
    apply_patch(common, PIXEL / "patches/google-zram.patch")
    apply_patch(common, PIXEL / "patches/zsmalloc-builtin.patch")
    modules = common / "modules.bzl"
    data = modules.read_text()
    for name in ("drivers/block/zram/zram.ko", "mm/zsmalloc.ko"):
        # Remove both the module output and the unprotected-module entry.
        data, count = re.subn(r'^[ \t]*"' + re.escape(name) + r'",[ \t]*\n', "", data, flags=re.M)
        if count != 2 or name in data:
            raise ValueError(f"Unexpected Kleaf module list for {name}")
    modules.write_text(data)
    if "zstd" in features:
        install_source(common, "drivers/block/zram/gs/auto-recompress.h")
        apply_patch(common, PIXEL / "patches/zram-recompress.patch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fetch", "drivers", "patches", "builtin"))
    args = parser.parse_args()
    workspace = Path(os.environ["GITHUB_WORKSPACE"])
    kernel = Path(os.environ["KERNEL_ROOT"])
    features = get_features()
    if args.action == "fetch":
        fetch(workspace, kernel, features, os.getenv("KSU_BRANCH", ""),
              clean=os.environ["PIXEL_CLEAN_BUILD"] == "true")
    elif args.action == "drivers":
        drivers(workspace, kernel / "common", features)
    elif args.action == "builtin":
        builtin(workspace, kernel / "common", features)
    else:
        patches(workspace, kernel / "common", features)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Pixel source preparation failed: {exc}")
