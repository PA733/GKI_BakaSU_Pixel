#!/usr/bin/env python3
"""Check the actual Kleaf outputs against Pixel's selected OTA and feature plan."""

import argparse
import hashlib
import json
import os
import re
import ssl
import struct
import subprocess
import sys
import zlib
from pathlib import Path

from pixel_features import TUNABLES, build_features, expected_config, get_features
from pixel_ota import kernel_identity
from prepare_pixel_zram import Elf, vendor_entries, verify_module_signature

# Only these options are exclusive to our integrations. Other features tune
# existing GKI code, so e.g. disabling the TEO *fix* must not disable cpuidle.
EXCLUSIVE = {
    "bakasu": "KSU", "susfs": "KSU_SUSFS", "bbg": "BBG", "nomount": "NOMOUNT",
    "rekernel": "REKERNEL", "bore": "SCHED_BORE", "cass": "SCHED_CASS",
    "sbalance": "IRQ_SBALANCE", "latency_qos": "LOVERS_CPU_IDLE",
    "damon": "DAMON_RECLAIM_ADAPTIVE", "adios": "MQ_IOSCHED_ADIOS",
    "bbr3": "TCP_CONG_BBR3", "lz4kd": "ZRAM_BACKEND_LZ4KD", "zstd": "ZRAM_AUTO_RECOMPRESS",
    "builtin_zram": "ZRAM_GS",
}
SYMBOLS = {
    "bakasu": ("ksu_allowlist_init",),
    "susfs": ("susfs_init",),
    "bbg": ("bbg_init",),
    "nomount": ("nomount_init", "nm_block_isolated_uids", "nm_uids"),
    "rekernel": ("start_rekernel", "rekernel_netlink_start", "register_binder",
                 "register_signal", "register_netfilter", "rekernel_rust_notify",
                 "rekernel_rust_transaction", "RUST_BINDER_LAYOUT"),
    "bore": ("sched_bore_sysctl_init",),
    "cass": ("cass_control_init", "cass_stats_show"),
    "sbalance": ("sbalance_init", "sbalance_workfn"),
    "schedutil": ("sugov_start", "sugov_update_shared"),
    "teo": ("teo_select",),
    "latency_qos": ("lovers_idle_init",),
    "damon": ("adaptive_reclaim", "adaptive_psi_us", "damon_reclaim_enabled_store"),
    "mthp": ("huge_anon_orders_always",),
    "mglru": ("lru_gen_min_ttl",),
    "adios": ("adios_init",),
    "tmpfs": ("shmem_init",),
    "f2fs": ("f2fs_fill_super",),
    "erofs": ("erofs_fc_fill_super",),
    "wq_power": ("wq_power_efficient",),
    "rcu_lazy": ("rcu_async_relax",),
    "bbr3": ("bbr3_register",),
    "cake": ("cake_init",),
    "fq_codel": ("fq_codel_init",),
    "lz4kd": ("lz4kd_encode", "lz4kd_decode"),
    "builtin_zram": ("zs_init", "zs_builtin_ready", "zram_init", "zram_gs_builtin_ready",
                     "zcomp_cpu_init", "zcomp_cpu_builtin_ready", "pixel_zram_builtin",
                     "zram_meminfo_pages", "zram_vh_init", "zram_ioctl"),
    "lz4": ("backend_lz4",),
    "zstd": ("backend_zstd", "zram_auto_work", "auto_recompress_stat_show"),
}
REQUIRED = ("ARM64_4K_PAGES", "MODULE_SIG", "MODULE_SIG_PROTECT", "TRIM_UNUSED_KSYMS",
            "MODVERSIONS", "GENDWARFKSYMS", "EXTENDED_MODVERSIONS", "IKCONFIG")


def ikconfig(image):
    offset = image.index(b"IKCFG_ST\x1f\x8b") + 8
    decoder = zlib.decompressobj(31)
    config = decoder.decompress(image[offset:]).decode()
    if not decoder.eof or not decoder.unused_data.startswith(b"IKCFG_ED"):
        raise ValueError("Truncated or malformed IKCONFIG in Image")
    return config


def check_config(text, features, builtin, *, clean, trust):
    actual = dict(re.findall(r"^CONFIG_(\w+)=(.+)$", text, re.M))
    enabled = build_features(features, builtin)
    expected = expected_config(features, builtin, clean=clean)
    expected.update(dict.fromkeys(REQUIRED, "y"))
    expected["LOCALVERSION"] = '"-4k"'
    expected["SYSTEM_TRUSTED_KEYS"] = '"certs/pixel_a9_stock_gki_cert.pem"' if trust else '""'
    for feature, key in EXCLUSIVE.items():
        if feature not in enabled:
            expected[key] = "n"
    if not clean:
        for feature, key in (("cake", "NET_SCH_CAKE"), ("tmpfs", "TMPFS_INODE64"),
                             ("wq_power", "WQ_POWER_EFFICIENT_DEFAULT")):
            if feature not in enabled:
                expected[key] = "n"
    errors = [f"CONFIG_{key}: expected {value}, got {actual.get(key, 'n')}"
              for key, value in expected.items() if actual.get(key, "n") != value]
    lsms = actual.get("LSM", '""').strip('"').split(",")
    if "selinux" not in lsms or lsms.count("baseband_guard") != int("bbg" in enabled):
        errors.append(f"Invalid LSM list: {lsms}")
    if errors:
        raise ValueError("Kernel configuration mismatch:\n" + "\n".join(errors))
    return expected


def check_symbols(table, enabled, *, tune):
    symbols = {fields[2] for line in table.splitlines() if len(fields := line.split()) >= 3}
    required = {symbol for name in enabled for symbol in SYMBOLS.get(name, ())}
    if tune:
        required.add("lovers_tune_init")
    missing = required - symbols
    if missing:
        raise ValueError(f"Missing linked Pixel symbols: {sorted(missing)}")
    return sorted(required)


# Check the linked initcall order across subsystems, including
# different initcall levels. The code for a callback may be present without
# its registration being in the Image.
INIT_ORDER = {
    "builtin_zram": ("zs_init", "zcomp_cpu_init", "zram_init"),
    "rekernel": ("binder_init", "start_rekernel"),
    "bbr3": ("bbr3_register", "tcp_congestion_default"),
}


def check_initcalls(table, enabled):
    ordered = {}
    for address, name in re.findall(
            r"^([0-9a-fA-F]+)\s+\w\s+__initcall__kmod_\w+__\d+_\d+_(\w+)[0-7]s?$", table, re.M):
        ordered.setdefault(name, []).append(int(address, 16))
    checked = {}
    for feature, names in INIT_ORDER.items():
        if feature not in enabled:
            continue
        if any(len(ordered.get(name, ())) != 1 for name in names):
            raise ValueError(f"Missing or ambiguous {feature} initcalls: {names}")
        addresses = [ordered[name][0] for name in names]
        if addresses != sorted(set(addresses)):
            raise ValueError(f"Incorrect {feature} initcall order: expected {names}")
        checked[feature] = list(names)
    return checked


def read_symvers(text):
    exports = {}
    for line in text.splitlines():
        crc, name, *_ = line.split()
        if name in exports:
            raise ValueError(f"Duplicate export: {name}")
        exports[name] = int(crc, 16)
    if not exports:
        raise ValueError("Empty kernel export table")
    return exports


def check_crcs(rows, exports):
    modules, errors, seen = set(), [], set()
    for line in rows.splitlines():
        module, crc, symbol = line.split("\t")
        if not module or not symbol or (module, symbol) in seen:
            raise ValueError(f"Bad stock module CRC row: {line!r}")
        modules.add(module)
        seen.add((module, symbol))
        if exports.get(symbol) != int(crc, 16):
            actual = f"0x{exports[symbol]:08x}" if symbol in exports else "missing"
            errors.append(f"{module}: {symbol} expected {crc}, got {actual}")
    if not {"wwan", "rfkill", "rust_binder"}.issubset(modules):
        raise ValueError("Stock baseline lacks critical module CRCs")
    if errors:
        raise ValueError(f"{len(errors)} incompatible stock CRCs:\n" + "\n".join(errors[:15]))
    return {"modules": len(modules), "imports": len(seen)}


def check_rust_binder(info, release, exports):
    if (info["name"] != "rust_binder" or info["vermagic"].partition(" ")[0] != release or
            info["binder_transaction"] is not True or "RUST_BINDER_LAYOUT" not in exports or
            exports["RUST_BINDER_LAYOUT"] != info["layout_crc"]):
        raise ValueError("Stock Rust Binder lacks the matching Re-Kernel event or layout")


PIXEL_ZRAM = {"zsmalloc", "zram_gs", "zcomp_gs_cpu"}


def check_builtin_modules(text, builtin):
    names = {Path(path).stem for path in text.splitlines()}
    expected = PIXEL_ZRAM if builtin else set()
    actual = names & (PIXEL_ZRAM | {"zram"})
    if actual != expected:
        raise ValueError(f"Unexpected built-in ZRAM providers: {sorted(actual)}")
    return sorted(actual)


def check_vendor_dlkm(records, available, suffix):
    # Vendor drivers may import from one another and the first-stage ramdisk.
    # Do not permit ramdisk dependencies on these later-loaded modules.
    if not records:
        raise ValueError("Missing vendor_dlkm baseline")
    available = available.copy()
    for name, info in records.items():
        version, _, magic = info["vermagic"].partition(" ")
        if not version.endswith("-4k") or magic != suffix or not info["imports"]:
            raise ValueError(f"Invalid vendor_dlkm module: {name}")
        for symbol, crc in info["exports"].items():
            if available.setdefault(symbol, crc) != crc:
                raise ValueError(f"Conflicting vendor_dlkm export: {symbol}")
    checked = 0
    for name, info in records.items():
        for symbol, crc in info["imports"].items():
            if symbol not in available or available[symbol] != crc:
                raise ValueError(f"{name}: incompatible vendor_dlkm import {symbol}")
            checked += 1
    return {"modules": len(records), "imports": checked}


def check_vendor(entries, exports, release, vendor_dlkm, *, builtin, stock_cert):
    """Match all retained vendor ramdisk imports, including inter-module CRCs."""
    modules = {}
    available = exports.copy()
    removed = PIXEL_ZRAM if builtin else set()
    seen = set()
    # Android vendors build against different compatible GKI revisions.
    # kernel/module/version.c:same_magic skips the release iff CRCs exist.
    # Use the stock GKI allocator as the exact vermagic reference.
    allocators = [e for e in entries if e.name.removeprefix("./") == "lib/modules/zsmalloc.ko"]
    if len(allocators) != 1:
        raise ValueError("Expected one stock ZSMALLOC module")
    verify_module_signature(allocators[0].data, stock_cert)
    allocator = Elf(allocators[0].data).info()
    version, _, suffix = allocator["vermagic"].partition(" ")
    if version != release or allocator["name"] != "zsmalloc" or "modversions" not in suffix.split():
        raise ValueError("Stock ZSMALLOC vermagic mismatch")
    for entry in entries:
        if not entry.name.endswith(".ko"):
            continue
        module = Elf(entry.data)
        info = module.info()
        name = info["name"]
        version, _, flags = info["vermagic"].partition(" ")
        if not version.endswith("-4k") or flags != suffix or name in seen:
            raise ValueError(f"Invalid vendor ramdisk module: {entry.name}")
        # early_mod_check() checks module_layout before its duplicate test.
        # Even the three drivers replaced by built-ins must pass that check
        # when this kernel is used with an untouched vendor ramdisk.
        imports = module.imports()
        if "module_layout" not in imports or imports["module_layout"] != exports.get("module_layout"):
            raise ValueError(f"{name}: incompatible module_layout")
        seen.add(name)
        if name in removed:
            if name == "zsmalloc":
                for symbol, crc in module.exports().items():
                    if exports.get(symbol) != crc:
                        raise ValueError(f"Built-in ZSMALLOC export changed: {symbol}")
            continue
        modules[name] = imports
        for symbol, crc in module.exports().items():
            if available.setdefault(symbol, crc) != crc:
                raise ValueError(f"Conflicting vendor export: {symbol}")
    if not modules or not PIXEL_ZRAM <= seen:
        raise ValueError("Incomplete Pixel vendor_kernel_boot module set")
    checked = 0
    for name, imports in modules.items():
        for symbol, crc in imports.items():
            if available.get(symbol) != crc:
                raise ValueError(f"{name}: incompatible vendor import {symbol}")
            checked += 1
    return {
        "vendor_kernel_boot": {"modules": len(modules), "imports": checked, "layouts_checked": len(seen),
                               "stock_zsmalloc_signature_verified": True},
        "vendor_dlkm": check_vendor_dlkm(vendor_dlkm, available, suffix),
    }


def verify(workspace, kernel, stock, features, *, trust, clean, builtin):
    profile = json.loads((stock / "profile.json").read_text())
    dist = kernel / "bazel-bin/common/kernel_aarch64"
    image = (dist / "Image").read_bytes()
    identity = kernel_identity(image)
    for key, actual in identity.items():
        if actual != str(profile[key]):
            raise ValueError(f"Pixel {key} mismatch: expected {profile[key]}, got {actual}")

    config = ikconfig(image)
    checked = check_config(config, features, builtin, clean=clean, trust=trust)
    cert = ssl.PEM_cert_to_DER_cert((stock / "stock-gki-cert.pem").read_text())
    if (cert in image) != trust:
        raise ValueError("Embedded stock GKI certificate does not match the selection")

    enabled = build_features(features, builtin)
    table = (dist / "System.map").read_text()
    linked = check_symbols(table, enabled, tune=bool(features & (TUNABLES | {"builtin_zram"})))
    initcalls = check_initcalls(table, enabled)
    exports = read_symvers((dist / "vmlinux.symvers").read_text())
    all_exports = read_symvers((dist / "Module.symvers").read_text())
    if not exports.items() <= all_exports.items():
        raise ValueError("Kleaf kernel and module symbol tables disagree")
    critical = (stock / "stock-module-crcs-critical.tsv").read_text()
    system = (stock / "stock-module-crcs.tsv").read_text()
    if not set(critical.splitlines()) <= set(system.splitlines()):
        raise ValueError("Critical and complete stock module baselines disagree")
    report = {
        **identity, "device": profile["device"], "firmware": profile["build"],
        "features": sorted(enabled), "image_sha256": hashlib.sha256(image).hexdigest(),
        "stock_partitions_sha256": profile["partitions"],
        "source_selection": profile["source"],
        "manifest_sha256": hashlib.sha256((stock / "manifest.xml").read_bytes()).hexdigest(),
        "source_commits": {key: profile["revisions"][key] for key in (
            "common", "build/kernel", "prebuilts/kernel-build-tools", "prebuilts/clang/host/linux-x86",
            "prebuilts/rust")},
        "stock_cert_sha256": hashlib.sha256(cert).hexdigest() if trust else None,
        "checked_config": checked, "linked_symbols": linked, "initcall_order": initcalls,
        "kernel_exports": len(exports),
        "builtin_zram_modules": check_builtin_modules((dist / "modules.builtin").read_text(), builtin),
        "critical": check_crcs(critical, exports), "system_dlkm": check_crcs(system, all_exports),
    }
    metadata = json.loads((stock / "stock-module-info.json").read_text())
    verified = metadata["verified_modules"]
    if sorted({row.split("\t")[0] for row in system.splitlines()}) != verified:
        raise ValueError("CRC baseline and verified stock module list differ")
    version, _, flags = metadata["system_vermagic"].partition(" ")
    if version != identity["release"] or "modversions" not in flags.split():
        raise ValueError("Stock system_dlkm vermagic mismatch")
    report["system_dlkm"].update(signatures_verified=len(verified), vermagic=metadata["system_vermagic"])
    if "rekernel" in enabled:
        check_rust_binder(metadata["rust_binder"], identity["release"], exports)
        report["rust_binder"] = metadata["rust_binder"]
    if features & {"lz4kd", "builtin_zram"}:
        data = (stock / "vendor_kernel_boot.img").read_bytes()
        if hashlib.sha256(data).hexdigest() != profile["partitions"]["vendor_kernel_boot"]:
            raise ValueError("Wrong vendor_kernel_boot image")
        vendor_dlkm = json.loads((stock / "vendor-dlkm.json").read_text())
        report.update(check_vendor(vendor_entries(data), all_exports, identity["release"], vendor_dlkm,
                                   builtin=builtin, stock_cert=cert))
    if not clean:
        report["sources"] = json.loads((workspace / "pixel-sources.json").read_text())
    out = workspace / "pixel-verification"
    out.mkdir(exist_ok=True)
    variant = "builtin" if builtin else "standard"
    (out / f"{variant}.config").write_text(config)
    (out / f"{variant}.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    summary = (f"Pixel {variant} • {profile['release']} • {len(linked)} linked symbols • "
               f"{report['system_dlkm']['imports']} system_dlkm CRCs")
    if "vendor_kernel_boot" in report:
        summary += (f" • {report['vendor_kernel_boot']['imports']} vendor ramdisk CRCs"
                    f" • {report['vendor_dlkm']['imports']} vendor_dlkm CRCs")
    print(summary)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as file:
            print(summary + "\n", file=file)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--builtin", action="store_true")
    args = parser.parse_args()
    verify(Path(os.environ["GITHUB_WORKSPACE"]), Path(os.environ["KERNEL_ROOT"]),
           Path(os.environ["RUNNER_TEMP"]) / "pixel-stock", get_features(),
           trust=os.environ["PIXEL_STOCK_CERT"] == "true",
           clean=os.environ["PIXEL_CLEAN_BUILD"] == "true", builtin=args.builtin)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, struct.error, zlib.error, subprocess.CalledProcessError) as exc:
        sys.exit(f"Pixel verification failed: {exc}")
