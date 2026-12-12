import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import pixel_features as features
    import pixel_sources as sources
    import verify_pixel as verify
    from package_pixel import artifact_summary, stock_partition, verify_image


def inputs(**changes):
    defaults = dict.fromkeys([*features.SWITCHES, *features.GROUPS], True)
    defaults.update(clean_build=False, feature_overrides="")
    return defaults | changes


def configuration(options, *, builtin=False, clean=False, trust=True):
    config = features.expected_config(options, builtin, clean=clean)
    config.update(dict.fromkeys(verify.REQUIRED, "y"))
    config["SYSTEM_TRUSTED_KEYS"] = '"certs/pixel_a9_stock_gki_cert.pem"' if trust else '""'
    config["LOCALVERSION"] = '"-4k"'
    config["LSM"] = '"selinux,baseband_guard"' if "bbg" in options else '"selinux"'
    return "".join(f"CONFIG_{k}={v}\n" for k, v in config.items() if v != "n")


class DispatchTests(unittest.TestCase):
    @unittest.skipIf(yaml is None, "PyYAML is required to inspect the workflow file")
    def test_actual_dispatch_form_and_defaults(self):
        path = ROOT / ".github/workflows/kernel-a16-6-12-pixel-a9.yml"
        doc = yaml.safe_load(path.read_text())
        fields = doc.get("on", doc.get(True))["workflow_dispatch"]["inputs"]
        self.assertLessEqual(len(fields), 25)
        defaults = {k: v["default"] for k, v in fields.items()}
        self.assertEqual(defaults, inputs(device="Pixel 11 Pro XL / kodiak", firmware_build="",
                                          kernelsu_branch="", cve_2026_43499_patch=False,
                                          inject_stock_gki_cert=True))
        self.assertEqual(set(features.plan(defaults)), set(features.CONFIGS))
        for name, field in fields.items():
            if isinstance(defaults[name], bool):
                self.assertEqual(field["type"], "boolean")

    def test_clean_ignores_all_feature_defaults_and_overrides(self):
        self.assertEqual(features.plan(inputs(clean_build=True, feature_overrides="+cake,-teo")), [])

    def test_individual_switches_can_be_disabled(self):
        for switch, name in features.SWITCHES.items():
            with self.subTest(switch=switch):
                actual = set(features.plan(inputs(**{switch: False})))
                removed = {"bakasu", "susfs"} if name == "bakasu" else {name}
                self.assertEqual(actual, set(features.plan(inputs())) - removed)

    def test_split_features_can_be_selected_independently(self):
        for group, names in features.GROUPS.items():
            self.assertTrue(set(features.plan(inputs(**{group: False}))).isdisjoint(names))
            for name in names:
                if name == "builtin_zram":
                    continue
                with self.subTest(name=name):
                    disabled = set(features.plan(inputs(feature_overrides="-" + name)))
                    self.assertEqual(disabled, set(features.plan(inputs())) - {name})
                    if group != "use_builtin_zram":
                        selected = features.plan(inputs(**{group: False}, feature_overrides="+" + name))
                        self.assertEqual(set(selected).intersection(names), {name})

    def test_susfs_does_not_force_root_and_lz4kd_is_independent(self):
        plan = features.plan(inputs(use_bakasu=False, use_zram=False))
        self.assertTrue(set(plan).isdisjoint({"bakasu", "susfs", "lz4kd"}))
        self.assertTrue({"builtin_zram", "lz4", "zstd", "nomount", "bbg"} <= set(plan))

    def test_bad_values_are_rejected_before_downloading(self):
        for invalid in ("-unknown", "cake", "+teo,-teo", "-cake,+cake", "-bore", "+builtin_zram",
                        "+cake\nother=value", "$(touch bad)"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                features.plan(inputs(feature_overrides=invalid))
        with self.assertRaises(ValueError):
            features.plan(inputs(use_builtin_zram=False, feature_overrides="+zstd"))
        with self.assertRaises(ValueError):
            features.plan(inputs(use_damon="false"))
        for values in ("cake", ["bogus"], ["susfs"], ["cake", "cake"], {"bakasu": True}, [True]):
            with patch.dict(os.environ, PIXEL_FEATURES=json.dumps(values)), self.assertRaises(ValueError):
                features.get_features()


class ConfigurationTests(unittest.TestCase):
    def test_zram_linkage_and_policy(self):
        options = set(features.plan(inputs()))
        modular = features.expected_config(options, False)
        builtin = features.expected_config(options, True)
        for key in ("ZRAM", "ZSMALLOC"):
            self.assertEqual(modular[key], "m")
            self.assertEqual(builtin[key], "y")
        self.assertEqual(modular["ZRAM_DEF_COMP"], '"lz4kd"')
        self.assertNotIn("ZRAM_AUTO_RECOMPRESS", modular)
        self.assertEqual(builtin["ZRAM_DEF_COMP"], '"lz4"')
        self.assertEqual(builtin["ZRAM_GS_DEF_COMP"], '"lz4"')
        self.assertEqual(builtin["ZRAM_GS_ANDROID_IOCTL"], "y")
        self.assertEqual(builtin["ZRAM_GS_TRACK_ENTRY_ACTIME"], "y")
        self.assertEqual(builtin["ZCOMP_CPU"], "y")
        self.assertNotIn("ZRAM_GS", modular)
        self.assertNotIn("ZRAM_BACKEND_LZ4KD", builtin)
        self.assertEqual(builtin["ZRAM_AUTO_RECOMPRESS"], "y")
        opted_out = features.expected_config(options - {"lz4", "zstd", "lz4kd"}, True)
        self.assertEqual(opted_out["ZRAM_DEF_COMP"], '"lzo-rle"')
        self.assertEqual(opted_out["ZRAM_GS_DEF_COMP"], '"lzo-rle"')
        self.assertNotIn("ZRAM_GS_TRACK_ENTRY_ACTIME", opted_out)
        self.assertNotIn("ZRAM_AUTO_RECOMPRESS", opted_out)
        with self.assertRaises(ValueError):
            features.expected_config(set(), True)

    def test_clean_keeps_stock_network_and_rcu(self):
        self.assertEqual(features.expected_config(set(), False, clean=True), {"ZRAM": "m", "ZSMALLOC": "m"})
        disabled = features.expected_config(set(), False)
        self.assertEqual(disabled["NET_SCH_FQ_CODEL"], "n")
        self.assertEqual(disabled["RCU_LAZY_DEFAULT_OFF"], "y")

    def test_bbg_preserves_the_actual_lsm_order(self):
        with tempfile.TemporaryDirectory() as directory:
            common = Path(directory)
            config = common / "gki_defconfig"
            config.write_text('CONFIG_LSM="bpf,selinux,test"\n')
            self.assertEqual(features.android_lsm_list(common, config), "bpf,selinux,test,baseband_guard")
            config.write_text('CONFIG_LSM="selinux,baseband_guard,bpf"\n')
            self.assertEqual(features.android_lsm_list(common, config), "selinux,baseband_guard,bpf")
            config.write_text('CONFIG_LSM="other"\n')
            with self.assertRaises(ValueError):
                features.android_lsm_list(common, config)

    def test_clean_fetches_only_pinned_packaging_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(sources, "checkout", return_value=sources.ANYKERNEL[2]) as checkout, \
                    patch.object(sources, "prepare_anykernel") as prepare:
                sources.fetch(root, root / "kernel", set(), "", clean=True)
                checkout.assert_called_once_with(root / "AnyKernel3", *sources.ANYKERNEL[1:], False)
                prepare.assert_called_once_with(root / "AnyKernel3", clean=True)
                with self.assertRaises(ValueError):
                    sources.fetch(root, root / "kernel", {"rekernel"}, "", clean=True)

    def test_rootless_packaging_preserves_the_installer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "anykernel.sh"
            script.write_text('kernel.string=BakaSU\nwrite_boot\nui_print "Our Telegram Channel:"\n')
            (root / "banner").touch()
            sources.prepare_anykernel(root, clean=False)
            self.assertEqual(script.read_text(), "kernel.string=Pixel GKI kernel build\nwrite_boot\n")
            self.assertFalse((root / "banner").exists())
            with self.assertRaises(ValueError):
                sources.prepare_anykernel(root, clean=True)

    def test_selective_fetch_preserves_user_commit_and_skips_deselected_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            branch = "feature/new-kernel"
            with patch.object(sources, "checkout", return_value="abc123") as checkout:
                sources.fetch(root, root / "kernel", {"bakasu", "builtin_zram"}, branch)
            self.assertEqual(checkout.call_count, 3)
            paths = {call.args[0]: call for call in checkout.call_args_list}
            self.assertEqual(paths[root / "Google-Pixel"].kwargs["sparse"], sources.GS_FILES)
            self.assertEqual(paths[root / "kernel/KernelSU"].args[2:], (branch, True))
            self.assertEqual(set(json.loads((root / "pixel-sources.json").read_text())),
                             {"KernelSU", "AnyKernel3", "Google-Pixel"})

    def test_untrusted_patches_fail_before_application(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "payload"
            path.write_bytes(b"checked")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            sources.check_digest(path, digest)
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA256"):
                sources.check_digest(path, digest)

    def test_git_patch_does_not_accept_partial_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", root], check=True)
            change = root / "test.patch"
            change.write_text("--- a/test\n+++ b/test\n@@ -1 +1 @@\n-old\n+new\n")
            source = root / "test"
            source.write_text("old\n")
            sources.apply_patch(root, change)
            self.assertEqual(source.read_text(), "new\n")
            sources.apply_patch(root, change, allow_upstream=True)
            source.write_text("something else\n")
            with self.assertRaisesRegex(ValueError, "test.patch failed"):
                sources.apply_patch(root, change, allow_upstream=True)
            nested = root / "other"
            nested.mkdir()
            with self.assertRaisesRegex(ValueError, "Git checkout"):
                sources.apply_patch(nested, change, allow_upstream=True)


class VerificationTests(unittest.TestCase):
    def test_checks_effective_config_not_just_fragment(self):
        options = set(features.plan(inputs()))
        for builtin in (True, False):
            config = configuration(options, builtin=builtin)
            verify.check_config(config, options, builtin, clean=False, trust=True)
            for flag in ("CONFIG_REKERNEL=y", "CONFIG_MODULE_SIG_PROTECT=y", "CONFIG_DEFAULT_TCP_CONG=",
                         "baseband_guard", "CONFIG_SCHED_CASS=y", "CONFIG_ZSMALLOC="):
                with self.subTest(flag=flag, builtin=builtin), self.assertRaises(ValueError):
                    verify.check_config(config.replace(flag, "invalid"), options, builtin, clean=False, trust=True)

    def test_clean_diagnostic_cannot_gain_features(self):
        config = configuration(set(), clean=True, trust=False)
        verify.check_config(config, set(), False, clean=True, trust=False)
        with self.assertRaises(ValueError):
            verify.check_config(config, set(), False, clean=True, trust=True)
        with self.assertRaises(ValueError):
            verify.check_config(config + "CONFIG_KSU=y\n", set(), False, clean=True, trust=False)

    def test_ikconfig_checks_both_markers(self):
        text = b"CONFIG_TEST=y\n"
        raw = b"imageIKCFG_ST" + zlib.compress(text, wbits=31) + b"IKCFG_ED"
        self.assertEqual(verify.ikconfig(raw), text.decode())
        with self.assertRaises(ValueError):
            verify.ikconfig(raw[:-2])

    def test_rekernel_requires_both_binder_drivers_and_all_linked_parts(self):
        names = verify.SYMBOLS["rekernel"]
        table = "".join("1234 T " + name + "\n" for name in names)
        verify.check_symbols(table, {"rekernel"}, tune=False)
        for missing in names:
            with self.subTest(symbol=missing), self.assertRaises(ValueError):
                verify.check_symbols(table.replace(missing, ""), {"rekernel"}, tune=False)

    def test_dependencies_are_initialized_before_their_consumers(self):
        for feature, names in verify.INIT_ORDER.items():
            with self.subTest(feature=feature):
                rows = [f"ffff{i:04x} d __initcall__kmod_a_b__913_141_{name}6\n"
                        for i, name in enumerate(names)]
                actual = verify.check_initcalls("".join(rows), {feature})
                self.assertEqual(actual[feature], list(names))
                for bad in (rows[1:], rows + [rows[0]], [rows[0].replace("0000", "5678"), *rows[1:]]):
                    with self.assertRaises(ValueError):
                        verify.check_initcalls("".join(bad), {feature})
                self.assertEqual(verify.check_initcalls("", set()), {})

    def test_rust_binder_requires_the_stock_event_and_versioned_layout(self):
        record = {"name": "rust_binder", "vermagic": "kernel-4k SMP modversions aarch64",
                  "layout_crc": 123, "binder_transaction": True}
        exports = {"RUST_BINDER_LAYOUT": 123}
        verify.check_rust_binder(record, "kernel-4k", exports)
        for override in ({"name": "binder"}, {"vermagic": "different SMP"}, {"layout_crc": 7},
                         {"binder_transaction": False}):
            with self.assertRaises(ValueError):
                verify.check_rust_binder(record | override, "kernel-4k", exports)
        with self.assertRaises(ValueError):
            verify.check_rust_binder(record, "kernel-4k", {})

    def test_mismatched_and_missing_stock_crcs_are_rejected(self):
        table = verify.read_symvers("0xabcdef01\tname\tvmlinux\tEXPORT_SYMBOL\n")
        entries = "".join(f"{mod}\t0xABCDEF01\tname\n" for mod in ("wwan", "rfkill", "rust_binder"))
        self.assertEqual(verify.check_crcs(entries, table)["imports"], 3)
        for bad in ("", entries.replace("wwan", "other"), entries + entries,
                    entries.replace("name", "missing"), entries.replace("EF01", "EF02")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                verify.check_crcs(bad, table)

    def test_builtin_requires_all_three_providers_and_no_generic_driver(self):
        providers = {"zram_gs", "zcomp_gs_cpu", "zsmalloc"}

        def modules(names):
            return "".join(f"kernel/drivers/{name}.ko\n" for name in names)

        self.assertEqual(set(verify.check_builtin_modules(modules(providers), True)), providers)
        for missing in providers:
            with self.assertRaises(ValueError):
                verify.check_builtin_modules(modules(providers - {missing}), True)
        with self.assertRaises(ValueError):
            verify.check_builtin_modules(modules(providers | {"zram"}), True)
        with self.assertRaises(ValueError):
            verify.check_builtin_modules(modules(providers), False)

    def test_vendor_dlkm_only_accepts_matching_4k_module_dependencies(self):
        suffix = "SMP modversions aarch64"
        records = {
            "client": {"vermagic": "vendor-4k " + suffix, "imports": {"provider_api": 1}, "exports": {}},
            "provider": {"vermagic": "vendor-4k " + suffix, "imports": {"core_api": 2},
                         "exports": {"provider_api": 1}},
        }
        exports = {"core_api": 2}
        self.assertEqual(verify.check_vendor_dlkm(records, exports, suffix), {"modules": 2, "imports": 2})
        self.assertEqual(exports, {"core_api": 2})
        for bad in ({}, {"core_api": 3}, {"core_api": 2, "provider_api": 4}):
            with self.assertRaises(ValueError):
                verify.check_vendor_dlkm(records, bad, suffix)
        records["client"]["vermagic"] = "vendor " + suffix
        with self.assertRaises(ValueError):
            verify.check_vendor_dlkm(records, exports, suffix)

    def test_summary_distinguishes_the_three_image_options(self):
        manifest = {"device": "kodiak", "firmware": "BUILD", "features": [], "files": {"boot.img": "hash"}}
        standard = artifact_summary(manifest, False)
        self.assertIn("AnyKernel3", standard)
        self.assertNotIn("-pixel-zram-", standard)
        self.assertIn("hash", standard)
        self.assertIn("-pixel-zram-boot", artifact_summary(manifest | {"features": ["lz4kd"]}, False))
        builtin = artifact_summary(manifest | {"features": ["builtin_zram"]}, True)
        self.assertIn("-pixel-zram-builtin", builtin)
        self.assertNotIn("AnyKernel3", builtin)
        self.assertNotIn("LZ4KD", builtin)

    def test_refuses_cross_variant_or_cross_firmware_images(self):
        with self.assertRaisesRegex(ValueError, "verified kernel"):
            verify_image(b"new", {"image_sha256": "old", "features": ["builtin_zram"]}, {}, builtin=True)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "boot.img").write_bytes(b"different OTA")
            with self.assertRaisesRegex(ValueError, "selected OTA"):
                stock_partition(root, {"partitions": {"boot": "bad"}}, "boot")


if __name__ == "__main__":
    unittest.main()
