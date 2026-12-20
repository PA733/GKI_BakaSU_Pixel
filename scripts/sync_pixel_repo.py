"""Sync the pinned Pixel manifest, keeping only Git data on self-hosted runners."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

if __package__:
    from . import pixel_cache
else:
    import pixel_cache


def copy_git_file(src, dst):
    # Git never edits pack contents in place. Keep refs, indexes, shallow
    # boundaries and config private, even when the runner shares a filesystem.
    if src.endswith(".pack") and Path(src).parent.name == "pack":
        try:
            os.link(src, dst)
            return dst
        except OSError:
            pass  # Separate volumes or a filesystem without hard links.
    return shutil.copy2(src, dst)


def available_pins(cache, manifest):
    projects = ET.parse(manifest).findall("project")
    available = 0
    for project in projects:
        name = project.get("path", project.get("name"))
        git_dir = cache / ".repo/projects" / (name + ".git")
        if git_dir.is_dir() and subprocess.run(
                ["git", f"--git-dir={git_dir}", "cat-file", "-e", project.get("revision") + "^{commit}"],
                stderr=subprocess.DEVNULL).returncode == 0:
            available += 1
    return available, len(projects)


def sync(workspace, manifest, cache=None):
    repo = os.environ["REPO"]
    jobs = subprocess.check_output(["nproc"], text=True).strip()

    def fetch(root, *options):
        def run(*args):
            subprocess.run([repo, *args], cwd=root, check=True)

        # Retain the AOSP base URL for relative fetch URLs in the OTA manifest.
        init = ("init", "--depth=1", "--repo-rev=v2.16")
        run(*init, "-u", "https://android.googlesource.com/kernel/manifest",
            "-b", "common-android16-6.12-sp")
        shutil.copyfile(manifest, root / ".repo/manifests/pixel-stock.xml")
        run(*init, "-m", "pixel-stock.xml")
        run("sync", "-c", "-j" + jobs, "--no-tags", "--fail-fast", *options)

    if cache is None:
        fetch(workspace, "-d")
        return

    cache.mkdir(parents=True, exist_ok=True)
    with (cache / "sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        objects = cache / ".repo"
        if objects.is_dir() and int(subprocess.check_output(["du", "-sm", objects]).split()[0]) > 65536:
            print("Pixel repo cache exceeds 64 GiB, refreshing before sync", flush=True)
            shutil.rmtree(objects)
        pins = available_pins(cache, manifest)
        print(f"Pixel repo cache: {cache} (existing projects: "
              f"{(cache / '.repo/projects').is_dir()})", flush=True)
        # Network-only sync keeps patched worktrees out of the shared cache.
        # All project revisions are full SHAs, so cached pins need no fetch.
        fetch(cache, "-n", "--optimized-fetch")
        with tempfile.TemporaryDirectory(dir=workspace) as staging:
            snapshot = Path(staging) / ".repo"
            shutil.copytree(cache / ".repo", snapshot, symlinks=True,
                            copy_function=copy_git_file)
            snapshot.rename(workspace / ".repo")

    # Checkout can run concurrently with the next job's cache update.
    subprocess.run([repo, "sync", "-l", "-d", "-j" + jobs, "--fail-fast"],
                   cwd=workspace, check=True)
    return pins


def main():
    start = time.monotonic()
    env = os.environ
    workspace = Path.cwd()
    manifest = Path(env["RUNNER_TEMP"]) / "pixel-stock/manifest.xml"
    base = pixel_cache.root()
    if base is None:
        sync(workspace, manifest)
        return

    cache = base / "repo-v1" / env["RUNNER_ARCH"] / "android16-6.12"
    # Only remove a previous checkout inside this runner's dedicated slot.
    with ThreadPoolExecutor(max_workers=1) as pool:
        cleanup = None
        if env.get("KLEAF_OUTPUT_ROOT"):
            previous = workspace.parent / "previous"
            if (workspace.is_relative_to(base / "work-v1") and workspace.name == "kernel"
                    and previous.is_dir()):
                cleanup = pool.submit(shutil.rmtree, previous)
        available, total = sync(workspace, manifest, cache)
        if cleanup:
            cleanup.result()
    pixel_cache.report("repo", f"同步前已有提交 {available}/{total}", start, cache)


if __name__ == "__main__":
    main()
