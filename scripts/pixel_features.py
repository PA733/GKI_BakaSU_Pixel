#!/usr/bin/env python3
"""Resolve Pixel dispatch inputs once, configure Kleaf and verify its actual output."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# workflow_dispatch has 25 input slots. Multi-feature checkboxes can be split
# with named overrides. The single-feature switches always take precedence.
SWITCHES = {
    "use_bakasu": "bakasu", "enable_susfs": "susfs", "use_nomount": "nomount",
    "use_bbg": "bbg", "use_rekernel": "rekernel", "use_zram": "lz4kd",
    "use_bore": "bore", "use_cass": "cass", "use_sbalance": "sbalance",
    "use_schedutil": "schedutil", "use_damon": "damon", "use_adios": "adios",
}
GROUPS = {
    "use_idle": ("teo", "latency_qos"),
    "use_memory": ("mthp", "mglru"),
    "use_builtin_zram": ("builtin_zram", "lz4", "zstd"),
    "use_filesystems": ("tmpfs", "f2fs", "erofs"),
    "use_network": ("bbr3", "cake", "fq_codel"),
    "use_power": ("rcu_lazy", "wq_power"),
}
SPLIT_OPTIONS = set().union(*GROUPS.values()) - {"builtin_zram"}
TUNABLES = {"bore", "cass", "sbalance", "schedutil", "latency_qos", "damon",
            "mthp", "mglru", "bbr3", "cake", "fq_codel", "rcu_lazy"}

# Existing GKI capabilities are prerequisites too. Do not claim a feature
# succeeded just because scripts/config accepted the name.
CONFIGS = {
    "bakasu": ("KSU",),
    "susfs": ("KSU_SUSFS",),
    "nomount": ("NOMOUNT",),
    "bbg": ("BBG",),
    "rekernel": ("REKERNEL", "ANDROID_VENDOR_HOOKS", "ANDROID_BINDER_IPC", "NETFILTER"),
    "lz4kd": ("ZRAM_BACKEND_LZ4KD", "LZ4KD_COMPRESS", "LZ4KD_DECOMPRESS"),
    "bore": ("SCHED_BORE",),
    "cass": ("SCHED_CASS",),
    "sbalance": ("IRQ_SBALANCE",),
    "schedutil": ("CPU_FREQ_GOV_SCHEDUTIL",),
    "teo": ("CPU_IDLE_GOV_TEO",),
    "latency_qos": ("LOVERS_CPU_IDLE",),
    "damon": ("PSI", "DAMON", "DAMON_VADDR", "DAMON_PADDR", "DAMON_SYSFS",
              "DAMON_RECLAIM", "DAMON_RECLAIM_ADAPTIVE"),
    "mthp": ("TRANSPARENT_HUGEPAGE", "TRANSPARENT_HUGEPAGE_MADVISE", "ARM64_CONTPTE"),
    "mglru": ("LRU_GEN", "LRU_GEN_ENABLED"),
    "adios": ("MQ_IOSCHED_ADIOS", "MQ_IOSCHED_DEFAULT_ADIOS"),
    "tmpfs": ("TMPFS", "TMPFS_XATTR", "TMPFS_POSIX_ACL", "TMPFS_INODE64"),
    "f2fs": ("F2FS_FS",),
    "erofs": ("EROFS_FS", "EROFS_FS_ZIP"),
    "bbr3": ("TCP_CONG_ADVANCED", "TCP_CONG_BBR", "TCP_CONG_BBR3", "DEFAULT_BBR3"),
    "cake": ("NET_SCH_CAKE",),
    "fq_codel": ("NET_SCH_FQ_CODEL",),
    "rcu_lazy": ("RCU_LAZY",),
    "wq_power": ("WQ_POWER_EFFICIENT_DEFAULT",),
    "builtin_zram": ("ZRAM_GS", "ZCOMP_CPU", "ZRAM_GS_WRITEBACK", "ZRAM_GS_MULTI_COMP",
                     "ZRAM_GS_SLOWPATH_COMP", "ZRAM_GS_BACKEND_LZO", "ZRAM_GS_BACKEND_LZ4",
                     "ZRAM_GS_BACKEND_LZ4HC", "ZRAM_GS_BACKEND_ZSTD", "ZRAM_GS_BACKEND_DEFLATE",
                     "ZRAM_GS_VENDOR_HOOK", "ZRAM_GS_ANDROID_IOCTL"),
    "lz4": ("ZRAM_BACKEND_LZ4", "ZRAM_DEF_COMP_LZ4", "ZRAM_GS_DEF_COMP_LZ4"),
    "zstd": ("ZRAM_GS_TRACK_ENTRY_ACTIME", "ZRAM_AUTO_RECOMPRESS"),
}


def plan(inputs):
    for key in ("clean_build", *SWITCHES, *GROUPS):
        if type(inputs[key]) is not bool:
            raise ValueError(f"Expected a boolean input for {key}")
    if inputs["clean_build"]:
        return []
    selected = {name for key, name in SWITCHES.items() if inputs[key]}
    for key, values in GROUPS.items():
        if inputs[key]:
            selected.update(values)
    seen = set()
    for item in inputs.get("feature_overrides", "").split(","):
        item = item.strip()
        if not item:
            continue
        name = item[1:]
        if item[0] not in "+-" or name not in SPLIT_OPTIONS or name in seen:
            raise ValueError("Expected unique +name or -name overrides from: "
                             + ", ".join(sorted(SPLIT_OPTIONS)))
        seen.add(name)
        if item.startswith("+"):
            selected.add(name)
        else:
            selected.discard(name)
    if "bakasu" not in selected:
        selected.discard("susfs")
    validate_features(selected)
    return sorted(selected)


def validate_features(features):
    unknown = features - set(CONFIGS)
    if unknown:
        raise ValueError(f"Unknown Pixel features: {sorted(unknown)}")
    if "susfs" in features and "bakasu" not in features:
        raise ValueError("SUSFS requires BakaSU")
    if "builtin_zram" not in features and features.intersection({"lz4", "zstd"}):
        raise ValueError("LZ4 primary and ZSTD recompression require use_builtin_zram")


def get_features():
    values = json.loads(os.environ["PIXEL_FEATURES"])
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError("Expected a JSON list of feature names")
    features = set(values)
    if len(features) != len(values):
        raise ValueError("Duplicate Pixel features")
    validate_features(features)
    return features


def build_features(features, builtin):
    if builtin:
        if "builtin_zram" not in features:
            raise ValueError("Built-in ZRAM was not selected")
        return features - {"lz4kd"}
    return features - set(GROUPS["use_builtin_zram"])


def expected_config(features, builtin, *, clean=False):
    enabled = build_features(features, builtin)
    result = {key: "y" for name in sorted(enabled) for key in CONFIGS.get(name, ())}
    result.update(ZRAM="y" if builtin else "m", ZSMALLOC="y" if builtin else "m")
    if clean:
        if enabled:
            raise ValueError("Clean builds must not request optional features")
        return result
    # Stock already ships fq_codel and RCU_LAZY. Allow either to be opted out
    # of while preserving the RCU implementation and its kernel ABI.
    if "fq_codel" not in enabled:
        result["NET_SCH_FQ_CODEL"] = "n"
    result["RCU_LAZY_DEFAULT_OFF"] = "n" if "rcu_lazy" in enabled else "y"
    if "rekernel" in enabled:
        result["ANDROID_BINDER_IPC_RUST"] = "m"
        result["TRACEPOINTS"] = "y"
    if "bbr3" in enabled:
        result["DEFAULT_TCP_CONG"] = '"bbr3"'
    if "lz4kd" in enabled:
        result.update(ZRAM_DEF_COMP_LZ4KD="y", ZRAM_DEF_COMP='"lz4kd"')
    if "lz4" in enabled:
        result.update(ZRAM_DEF_COMP='"lz4"', ZRAM_GS_DEF_COMP='"lz4"')
    elif builtin:
        result.update(ZRAM_DEF_COMP_LZORLE="y", ZRAM_DEF_COMP='"lzo-rle"',
                      ZRAM_GS_DEF_COMP_LZORLE="y", ZRAM_GS_DEF_COMP='"lzo-rle"')
    return result


def android_lsm_list(common, defconfig):
    lsm = re.search(r'^CONFIG_LSM="([^"]+)"$', defconfig.read_text(), re.M)
    if not lsm:
        lsm = re.search(r'^config LSM\n(?:(?!^config ).)*?^\s+default "([^"]+)"$',
                        (common / "security/Kconfig").read_text(), re.M | re.S)
    if not lsm or "selinux" not in lsm[1].split(","):
        raise ValueError("Cannot determine the default Android LSM list")
    return ",".join(dict.fromkeys([*lsm[1].split(","), "baseband_guard"]))


def configure(common, features, defconfig, builtin):
    if builtin:
        # Reuse the ordinary build's resolved changes, including trusted keys.
        defconfig = defconfig.with_name("ksu.fragment")
    if not defconfig.is_file():
        raise ValueError(f"Missing Pixel configuration: {defconfig}")
    config = expected_config(features, builtin)
    # Derived string options have no prompt. Check them after Kconfig resolves.
    command = [common / "scripts/config", "--file", defconfig]
    actions = {"y": "--enable", "m": "--module", "n": "--disable"}
    for name, value in config.items():
        if value in actions:
            command += [actions[value], name]
    if "bbg" in features:
        command += ["--set-str", "LSM", android_lsm_list(common, defconfig)]
    if builtin and "lz4kd" in features:
        for key in (*CONFIGS["lz4kd"], "ZRAM_DEF_COMP_LZ4KD"):
            command += ["--disable", key]
    subprocess.run(command, cwd=common, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "configure"))
    parser.add_argument("--builtin", action="store_true")
    args = parser.parse_args()
    if args.action == "plan":
        features = plan(json.loads(os.environ["DISPATCH_INPUTS"]))
        print(json.dumps(features, separators=(",", ":")))
        return
    common = Path(os.environ["KERNEL_ROOT"]) / "common"
    configure(common, get_features(), Path(os.environ["DEFCONFIG"]), args.builtin)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Pixel feature configuration failed: {exc}")
