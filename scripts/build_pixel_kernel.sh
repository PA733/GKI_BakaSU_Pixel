#!/usr/bin/env bash
# Pixel 11 A9 uses the OTA's pinned Kleaf configuration, including KMI trimming.
set -euo pipefail

if [[ ${IMAGE_ONLY_COMPAT:-false} != false ]]; then
    echo "::error::Pixel A9 stock compatibility requires KMI trimming" >&2
    exit 1
fi

cd "$KERNEL_ROOT"
fragment=common/arch/arm64/configs/ksu.fragment
case ${1:-} in
    "")
        # Preserve removals expressed as "# CONFIG_FOO is not set". Ignore
        # only diff's expected status 1, never its I/O or invocation errors.
        diff --old-line-format='' --unchanged-line-format='' --new-line-format='%L' \
            "$DEFCONFIG.orig" "$DEFCONFIG" > "$fragment" || [[ $? == 1 ]]
        cp "$DEFCONFIG.orig" "$DEFCONFIG"
        ;;
    --builtin)
        # pixel_features.py amends the previously generated fragment in place.
        test -s "$fragment"
        ;;
    *) echo "Usage: $0 [--builtin]" >&2; exit 2 ;;
esac
cat "$fragment"

# Keep stock SCM stamping for intentional edits in this disposable repo
# checkout. The actual patched contents remain inputs to Kleaf and its cache.
git -C common diff --name-only -z | git -C common update-index --assume-unchanged -z --stdin
if [[ -n "$(git -C common status -uno --porcelain)" ]]; then
    git -C common status -uno --porcelain >&2
    exit 1
fi

read -r -a gc_flags <<< "${BAZEL_GC_FLAGS:-}"
args=(--config=fast --disk_cache="$BAZEL_DISK_CACHE" "${gc_flags[@]}" --config=stamp --lto=none)
if [[ -s "$fragment" ]]; then
    args+=("--defconfig_fragment=//common:arch/arm64/configs/ksu.fragment")
fi
args+=(//common:kernel_aarch64_dist)
if [[ -n "${KLEAF_OUTPUT_ROOT:-}" ]]; then
    python3 "$GITHUB_WORKSPACE/scripts/pixel_kleaf.py" build "${1:-main}" "${args[@]}"
else
    tools/bazel build "${args[@]}"
fi
