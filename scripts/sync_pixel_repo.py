"""Sync the pinned Pixel manifest, keeping only Git data on self-hosted runners."""

import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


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


if __name__ == "__main__":
    env = os.environ
    cache = None
    if env["PIXEL_RUNNER_ENVIRONMENT"] == "self-hosted":
        base = Path(env.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        cache = (base / "pixel-gki" / env["GITHUB_REPOSITORY_ID"] / "repo-v1"
                 / env["RUNNER_ARCH"] / "android16-6.12")
    sync(Path.cwd(), Path(env["RUNNER_TEMP"]) / "pixel-stock/manifest.xml", cache)
