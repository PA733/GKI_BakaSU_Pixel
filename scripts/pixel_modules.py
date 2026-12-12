"""Extract the stock module CRCs and their signing certificate for the Pixel GKI build."""
import argparse
import json
import re
import subprocess
from pathlib import Path

from prepare_pixel_zram import Elf, verified_certificate


MODULES = ("wwan", "rfkill", "rust_binder")
COMPRESSED = {".xz": "xz", ".gz": "gzip", ".zst": "zstd", ".lz4": "lz4"}


def read_module(path):
    if path.suffix in COMPRESSED:
        return subprocess.check_output([COMPRESSED[path.suffix], "-dc", path])
    return path.read_bytes()


def module_paths(root):
    for path in sorted(root.rglob("*.ko*")):
        if "16k-mode" in path.relative_to(root).parts:
            continue
        plain = path.with_suffix("") if path.suffix in COMPRESSED else path
        if plain.suffix == ".ko" and path.is_file():
            yield plain.stem, path


def stock_module_paths(root):
    found, names = {}, set()
    for stem, path in module_paths(root):
        name = stem.replace("-", "_")
        if name in names or not re.fullmatch(r"[\w.-]+", stem, re.ASCII):
            raise ValueError(f"Ambiguous stock module: {path}")
        found[stem] = path
        names.add(name)
    if missing := set(MODULES) - found.keys():
        raise ValueError(f"Missing stock modules: {sorted(missing)}")
    return found


def vendor_records(root):
    """Record only the Pixel 4 KiB ABI, excluding the separate 16k-mode tree."""
    records = {}
    for _, path in module_paths(root):
        elf = Elf(read_module(path))
        info = elf.info()
        name = info["name"]
        if not info["vermagic"].partition(" ")[0].endswith("-4k") or name in records:
            raise ValueError(f"Ambiguous Pixel 4 KiB vendor module: {path}")
        records[name] = {"vermagic": info["vermagic"], "imports": elf.imports(), "exports": elf.exports()}
    if not records:
        raise ValueError("Missing 4 KiB vendor_dlkm modules")
    return records


def system_records(root):
    modules = {}
    rows = {}
    vermagic = None
    for name, path in stock_module_paths(root).items():
        data = read_module(path)
        elf = Elf(data)
        info = elf.info()
        if info["name"] != name.replace("-", "_"):
            raise ValueError(f"Stock system module name mismatch: {path}")
        if vermagic is None:
            vermagic = info["vermagic"]
        if info["vermagic"] != vermagic:
            raise ValueError(f"Stock system module vermagic mismatch: {path}")
        rows[name] = "".join(f"{name}\t0x{crc:08x}\t{symbol}\n"
                             for symbol, crc in sorted(elf.imports().items()))
        modules[name] = data
    rust = Elf(modules["rust_binder"])
    events = rust.sections.get("__tracepoints_strings", b"").split(b"\0")
    metadata = {
        "verified_modules": sorted(modules),
        "system_vermagic": vermagic,
        "rust_binder": {
            "name": rust.info()["name"],
            "vermagic": rust.info()["vermagic"],
            "layout_crc": rust.imports().get("RUST_BINDER_LAYOUT"),
            "binder_transaction": b"binder_transaction" in events and
                                  bool(rust.sections.get("__tracepoints_ptrs")),
        },
    }
    return modules, rows, metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("modules", type=Path)
    parser.add_argument("kernel", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--vendor", type=Path, help="Extracted vendor_dlkm")
    args = parser.parse_args()
    modules, rows, metadata = system_records(args.modules)
    cert = verified_certificate(args.kernel.read_bytes(), modules.values())
    if args.vendor is not None:
        records = vendor_records(args.vendor)
        (args.output / "vendor-dlkm.json").write_text(json.dumps(records, sort_keys=True) + "\n")
    (args.output / "stock-module-info.json").write_text(json.dumps(metadata, indent=2) + "\n")
    (args.output / "stock-gki-cert.pem").write_text(cert)
    (args.output / "stock-module-crcs-critical.tsv").write_text("".join(rows[n] for n in MODULES))
    (args.output / "stock-module-crcs.tsv").write_text("".join(rows.values()))


if __name__ == "__main__":
    main()
