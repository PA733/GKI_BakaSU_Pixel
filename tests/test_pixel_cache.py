from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from scripts import pixel_cache as cache, pixel_kleaf as kleaf, pixel_ota as ota
from scripts.sync_pixel_repo import available_pins

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]):
    import pixel_sources as sources


class TemporaryCache(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(redirect_stdout(io.StringIO()))
        self.root = Path(temp.name)
        self.cache = self.root / "cache"
        self.summary = self.root / "summary"
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.summary),
                                     GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_GLOBAL=os.devnull))


class CacheTest(TemporaryCache):
    def test_concurrent_readers_get_one_complete_entry(self):
        writes = []

        def populate(entry):
            writes.append(entry)
            time.sleep(0.02)
            (entry / "ready").touch()

        def use(_):
            return cache.cached(self.cache, cache.key("download"), 1,
                                lambda path: (path / "ready").exists(), populate)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(use, range(4))), 3)
        self.assertEqual(len(writes), 1)

    def test_failed_download_is_not_published(self):
        def fail(entry):
            (entry / "partial").touch()
            raise ValueError("bad hash")

        with self.assertRaisesRegex(ValueError, "bad hash"):
            cache.cached(self.cache, cache.key("input"), 1, None, fail)
        self.assertFalse((self.cache / cache.key("input")).exists())

    def test_pruning_keeps_newest_and_ignores_unmanaged_paths(self):
        for i, name in enumerate((cache.key("old"), cache.key("large"), cache.key("new"), "other")):
            entry = self.cache / name
            entry.mkdir(parents=True)
            (entry / "data").write_bytes(b"x" * 600000)
            stamp = 1 if i == 0 else time.time() + i
            os.utime(entry, (stamp, stamp))
        cache.prune(self.cache, 1)
        self.assertEqual({p.name for p in self.cache.iterdir()}, {cache.key("new"), "other"})

    def test_patch_cache_rechecks_digest_and_never_shares_working_files(self):
        digest = hashlib.sha256(b"original").hexdigest()
        path = self.root / "patch"

        def download(args, check):
            self.assertTrue(check)
            Path(args[-1]).write_bytes(b"original")

        with patch.object(sources, "subprocess") as process:
            process.run.side_effect = download
            self.assertFalse(sources.fetch_patch(self.cache, path, "url", digest))
            path.write_bytes(b"modified")
            self.assertTrue(sources.fetch_patch(self.cache, path, "url", digest))
            self.assertEqual(path.read_bytes(), b"original")
            (self.cache / "patches-v1" / digest / "patch").write_bytes(b"corrupt")
            self.assertFalse(sources.fetch_patch(self.cache, path, "url", digest))
            self.assertEqual(process.run.call_count, 2)


class SourceCache(TemporaryCache):
    def setUp(self):
        super().setUp()
        self.origin = self.root / "origin"
        self.origin.mkdir()
        self.url = self.origin.as_uri()
        sources.git(self.origin, "init", "-q", "-b", "main")
        sources.git(self.origin, "config", "uploadpack.allowFilter", "true")
        self.commit("first")
        sources.git(self.origin, "tag", "base")
        self.pin = self.commit("second")

    def commit(self, value):
        (self.origin / "wanted").write_text(value)
        (self.origin / "other").write_text("omitted")
        sources.git(self.origin, "add", ".")
        sources.git(self.origin, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", value)
        return sources.git(self.origin, "rev-parse", "HEAD")

    def test_offline_checkout_preserves_full_shallow_and_sparse_modes(self):
        cases = [(True, ()), (False, ()), (False, ("/wanted",))]
        for i, (history, sparse) in enumerate(cases):
            path = self.root / f"cold{i}"
            self.assertEqual(sources.cached_checkout(self.cache, path, self.url, self.pin, history, sparse),
                             (self.pin, False))
            (path / "wanted").write_text("patched")
        self.origin.rename(self.root / "offline")
        for i, (history, sparse) in enumerate(cases):
            path = self.root / f"warm{i}"
            self.assertEqual(sources.cached_checkout(self.cache, path, self.url, self.pin, history, sparse),
                             (self.pin, True))
            self.assertEqual((path / "wanted").read_text(), "second")
            self.assertEqual((path / "other").exists(), not sparse)
            self.assertEqual(sources.git(path, "rev-list", "--count", "HEAD"), "2" if history else "1")
            if history:
                self.assertEqual(sources.git(path, "tag"), "base")

    def test_broken_git_cache_cannot_check_out_the_parent(self):
        sources.cached_checkout(self.cache, self.root / "first", self.url, self.pin, True)
        next((self.cache / "sources-v1").glob("*/git/HEAD")).unlink()
        parent = self.root / "second"
        # The parent is a valid Git checkout containing the same commit.
        sources.checkout(parent, self.url, self.pin, True)
        (parent / "wanted").write_text("keep local edit")
        self.assertEqual(sources.cached_checkout(self.cache, parent / "child", self.url, self.pin, True),
                         (self.pin, False))
        self.assertEqual((parent / "wanted").read_text(), "keep local edit")

    def test_bakasu_default_tracks_remote_head_before_cache_lookup(self):
        name, _, revision = sources.REPOS["bakasu"]
        self.enterContext(patch.dict(sources.REPOS, bakasu=(name, self.url, revision)))
        self.enterContext(patch.object(sources, "ANYKERNEL", ("AnyKernel3", self.url, self.pin)))

        def build(label, expected, branch=""):
            workspace = self.root / label
            kernel = workspace / "kernel"
            kernel.mkdir(parents=True)
            sources.fetch(workspace, kernel, {"bakasu"}, branch, cache=self.cache)
            pins = json.loads((workspace / "pixel-sources.json").read_text())
            self.assertEqual(pins["KernelSU"], expected)
            self.assertEqual(sources.git(kernel / name, "rev-parse", "HEAD"), expected)

        build("initial", self.pin)
        sources.git(self.origin, "checkout", "-qb", "next")
        tip = self.commit("third")
        build("updated", tip)
        build("pinned", self.pin, self.pin)
        build("explicit", self.pin, "main")
        self.origin.rename(self.root / "offline")
        with self.assertRaises(sources.subprocess.CalledProcessError):
            build("unreachable", tip)

    def test_moving_branch_is_always_refreshed(self):
        for name in ("one", "two"):
            expected = self.commit(name)
            self.assertEqual(sources.cached_checkout(self.cache, self.root / name, self.url,
                                                      "main", True, ()), (expected, False))

    def test_repo_hit_requires_exact_commit(self):
        manifest = self.root / "manifest.xml"
        manifest.write_text(f'<manifest><project path="common" revision="{self.pin}"/>'
                            f'<project name="unknown" revision="{self.pin}"/></manifest>')
        self.assertEqual(available_pins(self.cache, manifest), (0, 2))
        projects = self.cache / ".repo/projects"
        projects.mkdir(parents=True)
        (projects / "common.git").symlink_to(self.origin / ".git")
        self.assertEqual(available_pins(self.cache, manifest), (1, 2))
        manifest.write_text(manifest.read_text().replace(self.pin, "0" * 40))
        self.assertEqual(available_pins(self.cache, manifest), (0, 2))


class FirmwareCache(TemporaryCache):
    def setUp(self):
        super().setUp()
        self.created = self.enterContext(patch.object(ota, "create_profile", side_effect=self.profile))

    def profile(self, device, build, url, digest, work, output, vendor):
        files = ["stock-gki-cert.pem", "stock-module-info.json", "stock-module-crcs.tsv",
                 "stock-module-crcs-critical.tsv"]
        (work / "boot.img").write_bytes(b"boot")
        partitions = {"boot": cache.digest(work / "boot.img")}
        if vendor:
            files.append("vendor-dlkm.json")
            (work / "vendor_kernel_boot.img").write_bytes(b"vendor")
            partitions["vendor_kernel_boot"] = cache.digest(work / "vendor_kernel_boot.img")
        for name in files:
            (output / name).write_text(name)
        pins = {name: "1" * 40 for name in ("common", "build/kernel", "prebuilts/clang/host/linux-x86",
                                            "prebuilts/rust", "prebuilts/kernel-build-tools")}
        xml = "".join(f'<project name="{name}" revision="{sha}"/>' for name, sha in pins.items())
        (output / "manifest.xml").write_text(f"<manifest>{xml}</manifest>")
        (output / "profile.json").write_text(json.dumps(dict(
            device=device, build=build, ota_url=url, ota_sha256=digest,
            common=pins["common"], revisions=pins, partitions=partitions)))

    def prepare(self, vendor=True, digest="a" * 64):
        dest = Path(tempfile.mkdtemp(dir=self.root))
        out, work = dest / "output", dest / "work"
        out.mkdir()
        ota.prepare_profile("kodiak", "BUILD", "url", digest, work, out, vendor, self.cache)
        self.assertEqual((work / "boot.img").read_bytes(), b"boot")
        self.assertEqual((work / "vendor_kernel_boot.img").exists(), vendor)
        self.assertEqual((out / "vendor-dlkm.json").exists(), vendor)
        self.assertFalse((out / "checksums.json").exists())
        return work

    def test_profile_reuse_and_recovery(self):
        (self.prepare() / "boot.img").write_bytes(b"private edit")
        self.prepare()
        self.assertEqual(self.created.call_count, 1)
        self.assertIn("命中", self.summary.read_text())
        entry = next((self.cache / "firmware-v1").glob("*/boot.img")).parent
        (entry / "boot.img").write_bytes(b"bad cached image")
        self.prepare()
        self.assertEqual(self.created.call_count, 2)
        (entry / "stock-module-crcs.tsv").unlink()
        self.prepare()
        self.assertEqual(self.created.call_count, 3)

    def test_different_partition_sets_and_otas_do_not_mix(self):
        self.prepare()
        self.prepare(vendor=False)
        self.prepare(digest="b" * 64)
        self.prepare()
        self.assertEqual(self.created.call_count, 3)


class KleafCache(TemporaryCache):
    def setUp(self):
        super().setUp()
        self.manifest = self.root / "manifest.xml"
        self.manifest.write_text("first")

    def prepare(self, runner="runner"):
        return kleaf.prepare(self.cache, self.manifest, "workspace", runner, "X64")

    def test_fresh_sources_stable_output_isolated_by_runner_and_manifest(self):
        kernel, out = self.prepare()
        (kernel / "patched").touch()
        (out / "finished").write_text(kleaf.version(self.manifest))
        (out / "marker").touch()
        self.assertNotEqual(self.prepare("runner2")[1], out)
        self.assertEqual(self.prepare(), (kernel, out))
        self.assertTrue((out / "marker").exists())
        self.assertFalse((kernel / "patched").exists())
        self.manifest.write_text("other toolchain")
        self.prepare()
        self.assertFalse((out / "marker").exists())

    def test_clean_build_and_expiration_reset_intermediate_outputs(self):
        with patch.dict(os.environ, PIXEL_CLEAN_BUILD="false"):
            _, out = self.prepare()
            (out / "finished").write_text(kleaf.version(self.manifest))
            with patch.dict(os.environ, PIXEL_CLEAN_BUILD="true"):
                self.prepare()
                self.assertFalse((out / "finished").exists())
            (out / "finished").write_text(kleaf.version(self.manifest))
            os.utime(out / "finished", (1, 1))
            self.prepare()
            self.assertFalse((out / "finished").exists())

    def test_timestamps_are_restored_only_for_equal_regular_inputs(self):
        kernel, _ = self.prepare()
        common = kernel / "common"
        (common / ".git").mkdir(parents=True)
        (common / ".git/config").touch()
        (common / "link").symlink_to(self.manifest)
        for name in ("same", "changed", "mode"):
            path = common / name
            path.write_text("before")
            os.utime(path, (1, 1))
        previous, count = kleaf.source_times(kernel, {})
        self.assertEqual((len(previous), count), (3, 0))
        (common / "same").touch()
        (common / "changed").write_text("after")
        os.utime(common / "changed", (1, 1))
        (common / "mode").touch()
        (common / "mode").chmod(0o700)
        current, count = kleaf.source_times(kernel, previous, finished_ns=2_000_000_000)
        self.assertEqual(count, 1)
        self.assertEqual(current["common/same"], previous["common/same"])
        self.assertGreater((common / "changed").stat().st_mtime, 1)
        self.assertGreater((common / "mode").stat().st_mtime, 1)

    def test_real_make_incremental_rebuild_and_interrupted_build(self):
        kernel, out = self.prepare()
        def checkout(value):
            (kernel / "common").mkdir()
            (kernel / "common/input").write_text(value)
            (kernel / "tools").mkdir()
            bazel = kernel / "tools/bazel"
            bazel.write_text("""#!/bin/bash
set -eu
[[ $1 == --output_root=* && $2 == build && $3 == --config=fast ]] || exit 17
out=${1#--output_root=}
make -f - OUT="$out" <<'MAKE'
$(OUT)/result: common/input
	cp $< $@
	echo built >> $(OUT)/records
MAKE
echo 'INFO: 99 processes: 12 disk cache hit, 87 internal.' >&2
""")
            bazel.chmod(0o755)
        for value in ("same", "same", "updated"):
            self.prepare()
            checkout(value)
            kleaf.build(kernel, out, self.manifest, ["--config=fast"])
            self.assertEqual((out / "result").read_text(), value)
        self.assertEqual((out / "records").read_text().splitlines(), ["built", "built"])
        self.assertIn("12 disk cache hit", self.summary.read_text())
        with self.assertRaises(SystemExit) as error:
            kleaf.build(kernel, out, self.manifest, ["--invalid"])
        self.assertEqual(error.exception.code, 17)
        self.prepare()
        self.assertFalse((out / "records").exists())
