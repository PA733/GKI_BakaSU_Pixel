"""Offline coverage for the two module formats carried by Pixel OTAs."""
import gzip
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]):
    import pixel_modules as stock
    from prepare_pixel_zram import Elf, split_signature
    from verify_pixel import check_crcs, check_vendor, read_symvers


def module(**sections):
    """Minimal little-endian EM_AARCH64 relocatable with named data sections."""
    data = bytearray(64)
    data[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<HHI", data, 16, 1, 183, 1)
    strings = b"\0.shstrtab\0"
    headers = [bytes(64)]
    for name, payload in sections.items():
        headers.append(struct.pack("<IIQQQQIIQQ", len(strings), 1, 0, 0, len(data), len(payload), 0, 0, 1, 0))
        strings += name.encode() + b"\0"
        data.extend(payload)
    headers.append(struct.pack("<IIQQQQIIQQ", 1, 3, 0, 0, len(data), len(strings), 0, 0, 1, 0))
    data.extend(strings)
    struct.pack_into("<Q", data, 40, len(data))
    struct.pack_into("<HHH", data, 58, 64, len(headers), len(headers) - 1)
    return bytes(data) + b"".join(headers)


def vendor_ko(name, version="vendor-4k"):
    return module(**{
        ".modinfo": f"name={name}\0vermagic={version} SMP modversions aarch64\0".encode(),
        "__version_ext_crcs": struct.pack("<I", 0x1234),
        "__version_ext_names": b"module_layout\0",
    })


class VersionTests(unittest.TestCase):
    def test_extended_and_legacy_versions_match(self):
        expected = {"module_layout": 0x1234, "x.1": 0xfedcba98}
        android = module(__version_ext_names=b"module_layout\0x.1\0\0",
                         __version_ext_crcs=struct.pack("<II", *expected.values()))
        legacy = module(__versions=b"".join(struct.pack("<Q56s", crc, name.encode())
                                            for name, crc in expected.items()))
        self.assertEqual(Elf(android).imports(), expected)
        self.assertEqual(Elf(legacy).imports(), expected)

    def test_partial_empty_duplicate_or_malformed_records_fail(self):
        for names, crcs in ((b"x\0", b""), (b"", bytes(4)), (b"abc", bytes(4)),
                            (b"X\0X\0", bytes(8)), (b"x\ty\0", bytes(4)), (b"X\0Z\0", bytes(4))):
            data = module(__version_ext_names=names, __version_ext_crcs=crcs)
            with self.subTest(names=names), self.assertRaises(ValueError):
                Elf(data).imports()
        for data in (module(), module(__versions=bytes(63)), module(__version_ext_names=b"X\0"),
                     module(__version_ext_crcs=bytes(4), __versions=bytes(64)), module()[:-1]):
            with self.assertRaises(ValueError):
                Elf(data).imports()

    def test_rejects_bad_signature_headers_and_truncated_modules(self):
        magic = b"~Module signature appended~\n"
        header = struct.pack(">8BI", 0, 0, 2, 0, 0, 0, 0, 0, 2)
        self.assertEqual(split_signature(b"elfab" + header + magic), (b"elf", b"ab"))
        for data in (b"", magic, b"ab" + header + magic, b"elfab" + bytes(12) + magic,
                     b"elfab" + header[:7] + b"\x01" + header[8:] + magic):
            with self.assertRaises(ValueError):
                split_signature(data)

    def test_crc_verification_rejects_missing_ambiguous_and_changed_symbols(self):
        exports = read_symvers("0x1234\tx\tvmlinux\tEXPORT_SYMBOL\n")
        rows = "".join(f"{name}\t0x1234\tx\n" for name in stock.MODULES)
        self.assertEqual(check_crcs(rows, exports), {"modules": 3, "imports": 3})
        for listing in (rows + rows, rows.splitlines()[0], rows.replace("1234", "0"), rows.replace("x\n", "y\n")):
            with self.assertRaises(ValueError):
                check_crcs(listing, exports)
        for text in ("", "0x1 x\n0x1 x\n"):
            with self.assertRaises(ValueError):
                read_symvers(text)


class ModuleDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_checks_every_module_including_compressed_entries(self):
        for name in stock.MODULES:
            (self.root / f"{name}.ko").touch()
        (self.root / "extra.ko.gz").write_bytes(gzip.compress(b"payload"))
        (self.root / "extra.ko.backup").touch()
        paths = stock.stock_module_paths(self.root)
        self.assertEqual(set(paths), {*stock.MODULES, "extra"})
        self.assertEqual(stock.read_module(paths["extra"]), b"payload")
        (self.root / "extra.ko").touch()
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            stock.stock_module_paths(self.root)

    def test_requires_all_critical_modules(self):
        (self.root / "rfkill.ko").touch()
        with self.assertRaisesRegex(ValueError, "rust_binder"):
            stock.stock_module_paths(self.root)

    def test_system_metadata_requires_consistent_names_and_versions(self):
        for name in stock.MODULES:
            (self.root / f"{name}.ko").write_bytes(vendor_ko(name))
        path = self.root / "test-driver.ko"
        path.write_bytes(vendor_ko("test_driver"))
        modules, rows, metadata = stock.system_records(self.root)
        self.assertEqual(sorted(modules), metadata["verified_modules"])
        self.assertEqual(set(modules), set(rows))
        self.assertIn("vendor-4k", metadata["system_vermagic"])
        self.assertFalse(metadata["rust_binder"]["binder_transaction"])
        for invalid in (vendor_ko("other"), vendor_ko("test_driver", "wrong-4k")):
            path.write_bytes(invalid)
            with self.assertRaisesRegex(ValueError, "mismatch"):
                stock.system_records(self.root)
        (self.root / "test_driver.ko").touch()
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            stock.stock_module_paths(self.root)

    @patch("verify_pixel.verify_module_signature")
    def test_stock_boot_with_builtin_providers_still_needs_matching_layouts(self, check_signature):
        entries = [SimpleNamespace(name=f"lib/modules/{name}.ko", data=vendor_ko(name))
                   for name in ("zsmalloc", "zcomp_gs_cpu", "zram_gs", "other")]
        exports = {"module_layout": 0x1234}
        later = {"display": {"vermagic": "vendor-4k SMP modversions aarch64",
                             "exports": {}, "imports": exports.copy()}}

        def verify():
            return check_vendor(entries, exports, "vendor-4k", later, builtin=True, stock_cert=b"cert")

        result = verify()["vendor_kernel_boot"]
        self.assertEqual(result["modules"], 1)
        self.assertEqual(result["layouts_checked"], 4)
        check_signature.assert_called_once_with(entries[0].data, b"cert")
        for entry in entries[:3]:
            before = entry.data
            entry.data = before.replace(struct.pack("<I", 0x1234), bytes(4))
            with self.assertRaisesRegex(ValueError, "module_layout"):
                verify()
            entry.data = before

    def test_vendor_selects_4k_tree_and_rejects_duplicates(self):
        extra = self.root / "16k-mode"
        extra.mkdir()
        (extra / "bad.ko").write_bytes(b"unrelated ABI")
        with self.assertRaisesRegex(ValueError, "Missing"):
            stock.vendor_records(self.root)
        (self.root / "driver.ko").write_bytes(vendor_ko("driver"))
        records = stock.vendor_records(self.root)
        self.assertEqual(records["driver"]["imports"], {"module_layout": 0x1234})
        for data in (vendor_ko("driver"), vendor_ko("other", "vendor-16k")):
            (self.root / "other.ko").write_bytes(data)
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                stock.vendor_records(self.root)


if __name__ == "__main__":
    unittest.main()
