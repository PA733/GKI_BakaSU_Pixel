#!/usr/bin/env python3
"""Package verified Pixel kernels and their optional first-stage ramdisks."""

import argparse
import gzip
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

from pixel_ota import kernel_identity, unpack_kernel
from prepare_pixel_zram import (
    lz4kd_vendor,
    make_boot,
    refresh_avb_footer,
    repack_vendor,
    sha256,
    vendor_entries,
)
from verify_pixel import ikconfig


def stock_partition(stock, profile, name):
    data = (stock / (name + ".img")).read_bytes()
    if sha256(data) != profile["partitions"][name]:
        raise ValueError(f"Stock {name} image does not belong to the selected OTA")
    return data


def verify_image(image, report, profile, *, builtin):
    if sha256(image) != report["image_sha256"] or ("builtin_zram" in report["features"]) != builtin:
        raise ValueError("Expected the verified kernel for this variant")
    if (report["firmware"] != profile["build"] or report["device"] != profile["device"] or
            kernel_identity(image)["release"] != profile["release"]):
        raise ValueError("Kernel and selected OTA differ")
    config = set(ikconfig(image).splitlines())
    required = ({"CONFIG_ZRAM=y", "CONFIG_ZSMALLOC=y", "CONFIG_ZRAM_GS=y", "CONFIG_ZCOMP_CPU=y"}
                if builtin else {"CONFIG_ZRAM=m", "CONFIG_ZSMALLOC=m"})
    if not required <= config:
        raise ValueError("Wrong ZRAM driver linkage for this variant")


def repack_boot(original, image, avbtool):
    result = refresh_avb_footer(make_boot(original, image), original, "boot", avbtool)
    if unpack_kernel(result) != image:
        raise ValueError("Repacked boot differs from the verified kernel")
    return result


def save_gzip(path, data):
    path.write_bytes(gzip.compress(data, compresslevel=9, mtime=0))
    if gzip.decompress(path.read_bytes()) != data:
        raise ValueError(f"Corrupt gzip for {path.name}")


def package(workspace, kernel, stock, avbtool, boot_output):
    builtin = boot_output is None
    variant = "builtin" if builtin else "standard"
    profile = json.loads((stock / "profile.json").read_text())
    verification = workspace / f"pixel-verification/{variant}.json"
    report = json.loads(verification.read_text())
    image = (kernel / "bazel-bin/common/kernel_aarch64/Image").read_bytes()
    verify_image(image, report, profile, builtin=builtin)
    boot = repack_boot(stock_partition(stock, profile, "boot"), image, avbtool)
    files = {"boot.img": sha256(boot)}
    manifest = {"device": profile["device"], "firmware": profile["build"], "release": profile["release"],
                "image_sha256": report["image_sha256"], "features": report["features"], "files": files}

    if not builtin:
        if (workspace / "AnyKernel3/Image").read_bytes() != image:
            raise ValueError("AnyKernel3 and verified standard kernel differ")
        save_gzip(boot_output, boot)

    if builtin or "lz4kd" in report["features"]:
        original = stock_partition(stock, profile, "vendor_kernel_boot")
        if builtin:
            out = workspace / "pixel-zram-builtin"
            vendor = repack_vendor(original, vendor_entries(original), None, avbtool, builtin=True)
            manifest.update(variant="google-builtin", vendor_kernel_boot="optional")
        else:
            out = workspace / "pixel-zram-boot"
            bundle = workspace / "pixel-zram-bundle"
            if (bundle / "Image").read_bytes() != image:
                raise ValueError("LZ4KD bundle and verified standard kernel differ")
            vendor, release, digest = lz4kd_vendor(original, image, bundle, avbtool)
            if release != profile["release"]:
                raise ValueError("LZ4KD module and selected OTA release differ")
            manifest.update(variant="lz4kd", vendor_kernel_boot="required", zram_module_sha256=digest)

        out.mkdir()
        if builtin:
            save_gzip(out / "boot.img.gz", boot)
        else:
            shutil.copyfile(boot_output, out / "boot.img.gz")
            shutil.copyfile(bundle / "pixel-lz4kd-config.zip", out / "pixel-lz4kd-config.zip")
        save_gzip(out / "vendor_kernel_boot.img.gz", vendor)
        files["vendor_kernel_boot.img"] = sha256(vendor)
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    report["packaged_sha256"] = files
    report["avbtool_sha256"] = sha256(avbtool.read_bytes())
    verification.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps(manifest, indent=2))
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as file:
            print(artifact_summary(manifest, builtin), file=file)


def artifact_summary(manifest, builtin):
    lines = [f"### {manifest['device']} · {manifest['firmware']} · {'builtin' if builtin else 'standard'}", ""]
    if builtin:
        lines.append("- `-pixel-zram-builtin` 内置 Google ZRAM 与 ZSMALLOC。包内厂商镜像为可选配套。")
    else:
        lines.append("- `-boot` 和 AnyKernel3 配合原厂模块化 Google ZRAM。")
        if "lz4kd" in manifest["features"]:
            lines.append("- 使用 LZ4KD 时，请成对使用 `-pixel-zram-boot` 包内的两个镜像。")
    lines.extend(["", "请解压 `.img.gz` 后使用。仅完成静态校验，镜像不再具有 Google 原厂签名。",
                  "", "下表为解压后文件的 SHA-256。", "",
                  "| 文件 | SHA-256 |", "|---|---|"])
    for name, digest in manifest["files"].items():
        lines.append(f"| `{name}` | `{digest}` |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    variant = parser.add_mutually_exclusive_group(required=True)
    variant.add_argument("--builtin", action="store_true")
    variant.add_argument("--boot-output", type=Path, help="Standard boot.img.gz artifact")
    args = parser.parse_args()
    package(Path(os.environ["GITHUB_WORKSPACE"]), Path(os.environ["KERNEL_ROOT"]),
            Path(os.environ["RUNNER_TEMP"]) / "pixel-stock", Path(os.environ["AVBTOOL"]), args.boot_output)


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, struct.error, subprocess.CalledProcessError) as exc:
        sys.exit(f"Pixel image packaging failed: {exc}")
