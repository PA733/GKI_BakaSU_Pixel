import datetime
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from scripts.pixel_ota import extract_partitions, releases, select_ota, snapshot_manifest


class FirmwareSelection(unittest.TestCase):
    def setUp(self):
        march = datetime.date(2026, 3, 1)
        april = datetime.date(2026, 4, 1)
        self.rows = {"GLOBAL.1": (march, None), "GLOBAL.2": (march, None),
                     "CANADA.3": (april, "Canada")}

    def test_latest_global_in_catalogue_order(self):
        self.assertEqual(select_ota(self.rows, ""), "GLOBAL.2")

    def test_select_specific_region_and_reject_unknown(self):
        self.assertEqual(select_ota(self.rows, "canada.3"), "CANADA.3")
        with self.assertRaises(ValueError):
            select_ota(self.rows, "UNKNOWN")

    def test_catalogue_rejects_wrong_model_host_or_digest(self):
        digest = "a" * 64
        row = (f'<tr><td>Android (CP4A.261205.008.B2, December 2026)</td>'
               f'<td><a href="https://dl.google.com/dl/android/aosp/kodiak-ota-cp4a.261205.008.b2-aaaaaaaa.zip">'
               f'Download</a></td><td>{digest}</td></tr>')
        self.assertEqual(select_ota(releases(row, "kodiak"), ""), "CP4A.261205.008.B2")
        self.assertFalse(releases(row, "yogi"))
        self.assertFalse(releases(row.replace("dl.google.com", "example.org"), "kodiak"))
        with self.assertRaisesRegex(ValueError, "Malformed"):
            releases(row.replace(digest, "b" * 64), "kodiak")


class PartitionSelection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.metadata = {"pre-device": "kodiak", "post-build": "google/kodiak/kodiak:17/BUILD.1/release"}
        self.corrupt = None
        self.requested = []

    def dumper(self, args, **options):
        self.assertTrue(options["check"])
        self.assertEqual(args[0], "payload-dumper")
        command = args[1]
        if command == "metadata":
            (self.work / "metadata_info.json").write_text(json.dumps({"properties": self.metadata}))
            return
        names = args[args.index("-p") + 1].split(",")
        self.requested.append(names)
        if command == "list":
            records = {n: {"hash": hashlib.sha256(n.encode()).hexdigest()} for n in names}
            (self.work / "partitions_info.json").write_text(json.dumps(records))
            return
        self.assertEqual(command, "extract")
        for name in names:
            (self.work / f"{name}.img").write_bytes(b"other" if name == self.corrupt else name.encode())

    def extract(self, vendor):
        with patch("scripts.pixel_ota.subprocess.run", self.dumper):
            return extract_partitions("url", "kodiak", "BUILD.1", self.work, include_vendor_kernel_boot=vendor)

    def test_extracts_exactly_the_partitions_that_will_be_checked(self):
        for vendor in (False, True):
            self.requested.clear()
            expected = ["boot", "system_dlkm"]
            if vendor:
                expected.extend(["vendor_kernel_boot", "vendor_dlkm"])
            self.assertEqual(list(self.extract(vendor)), expected)
            self.assertEqual(self.requested, [expected, expected])

    def test_rejects_mismatched_model_or_build_before_extraction(self):
        for name in ("pre-device", "post-build"):
            with patch.dict(self.metadata, {name: "bad"}), self.assertRaisesRegex(ValueError, "metadata"):
                self.extract(True)
        self.assertFalse(self.requested)

    def test_vendor_dlkm_and_vendor_ramdisk_hashes_are_checked(self):
        for name in ("vendor_kernel_boot", "vendor_dlkm"):
            self.corrupt = name
            with self.assertRaisesRegex(ValueError, name):
                self.extract(True)


class SnapshotManifest(unittest.TestCase):
    def setUp(self):
        self.pins = {name: f"{i:040x}" for i, name in enumerate((
            "common", "build/kernel", "prebuilts/clang/host/linux-x86", "prebuilts/rust",
            "prebuilts/kernel-build-tools"), 1)}
        self.root = ET.Element("manifest")
        ET.SubElement(self.root, "superproject", name="kernel/superproject", revision="moving")
        for path in self.pins:
            project = ET.SubElement(self.root, "project", name=path)
            if path == "build/kernel":
                ET.SubElement(project, "linkfile", src="kleaf/bazel.sh", dest="tools/bazel")

    def test_pins_every_project_and_keeps_bazel_link(self):
        rendered = ET.fromstring(snapshot_manifest(ET.tostring(self.root), self.pins, self.pins["common"]))
        self.assertIsNone(rendered.find("superproject"))
        self.assertEqual(rendered.find("project/linkfile").get("dest"), "tools/bazel")
        self.assertEqual({p.get("name"): p.get("revision") for p in rendered}, self.pins)

    def test_rejects_duplicate_tools_project(self):
        ET.SubElement(self.root, "project", name="prebuilts/kernel-build-tools")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            snapshot_manifest(ET.tostring(self.root), self.pins, self.pins["common"])

    def test_rejects_wrong_kernel_or_incomplete_template(self):
        with self.assertRaises(ValueError):
            snapshot_manifest(ET.tostring(self.root), self.pins, "deadbeef")
        self.root.remove(self.root.find("project"))
        with self.assertRaises(ValueError):
            snapshot_manifest(ET.tostring(self.root), self.pins, self.pins["common"])
