# Pixel 11 GKI 的选项与产物

入口为 [Pixel 11 GKI from stock OTA](../.github/workflows/kernel-a16-6-12-pixel-a9.yml)。适用于工作流支持的 4 KiB、Android 16 GKI 6.12 固件。默认选择 Pixel 11 Pro XL（`kodiak`），也可选 `cubs`、`grizzly` 或 `yogi`。固件编号留空时取该机型最新的全球稳定版，地区版请填完整 Build ID。不要跨机型、版本或 slot 混搭镜像。

## 如何选择

下表以 [Lovers Kernel BakaSU 的功能列表](https://github.com/lovers-jp/Lovers_Kernel_BakaSU/blob/85209e114f74fdfa37c65083702aad91de25a997/README.md#features) 为范围。本项目在所选 OTA 的 Android Common Kernel 上分别接入这些功能。具体实现、调参接口和固件基线可能与参考内核不同。

默认勾选表中的功能。GitHub Actions 的 [workflow_dispatch 最多接受 25 个输入](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onworkflow_dispatchinputs)。相关功能共用复选框，`feature_overrides` 可以单独开关组内的每一项。使用英文逗号分隔，`+` 表示启用，`-` 表示关闭。重复名称、未知名称和依赖不完整的设置会在下载 OTA 前报错。

| 构建选项 | 可单独调整的名称 | 实际行为 |
|---|---|---|
| `use_bore` | 独立复选框 | 基于 Android EEVDF 的 BORE 突发时长评分和权重调整，保留组调度。 |
| `use_cass` | 独立复选框 | 按负载、容量、亲和性和空闲状态选核。默认尊重 Android 厂商返回的有效 CPU。 |
| `use_sbalance` | 独立复选框 | SBalance 按 CPU 容量分配可移动 IRQ，记录采样、迁移及恢复次数。运行时默认关闭。 |
| `use_schedutil` | 独立复选框 | 为支持频率不变性的 schedutil 策略缩短升频等待、限制频繁降频，保留驱动的直接 adjust_perf 路径。 |
| `use_idle` | `teo`、`latency_qos` | 修复 TEO 对 tick 截断空闲时段的统计。提供 CPU 延迟 QoS 请求，初始值 -1 表示释放。 |
| `use_damon` | 独立复选框 | DAMON/DAMOS 根据内存压力、页再访问及区域活跃度调整回收配额、最小冷却时间和采样间隔。保留用户设置的配额上限与水位线。 |
| `use_memory` | `mthp`、`mglru` | 未指定 `thp_anon` 时启用 64 KiB 匿名 mTHP，保留 PMD 级 madvise 策略。MGLRU 初始保护窗口为 500 ms。 |
| `use_builtin_zram` | `lz4`、`zstd` | 额外构建内置 Google ZRAM 和 ZSMALLOC 的内核。默认 LZ4 主压缩，提供冷页 ZSTD 重压缩控制。两个策略可独立取消。 |
| `use_zram` | 独立复选框 | 额外输出 LZ4KD 模块及配套镜像。与 `use_builtin_zram` 可同时选，生成不同产物。 |
| `use_adios` | 独立复选框 | 接入 ADIOS 3.3.0，设为支持该调度器的块设备的默认选择。 |
| `use_filesystems` | `tmpfs`、`f2fs`、`erofs` | TMPFS 增加 xattr、POSIX ACL 和 64 位 inode 支持。F2FS 修正元数据页连续性和超级块校验。EROFS 修正缓冲区调整、LZ4 边界和 xattr 资源释放。 |
| `use_network` | `bbr3`、`cake`、`fq_codel` | 使用独立的 GKI 兼容 `bbr3` 拥塞控制，保留原有 `bbr`。编入 CAKE、fq_codel，不自动替换接口队列。 |
| `use_power` | `rcu_lazy`、`wq_power` | 启用延迟 RCU 回调和节能工作队列的默认策略。取消 `rcu_lazy` 时保留原厂实现并设置默认停用。 |
| `use_bakasu` | 独立复选框 | 内置 BakaSU。`kernelsu_branch` 留空时每次构建先查询上游默认分支的最新提交，再按提交号查找缓存。也可指定分支或提交。关闭时跳过 SUSFS。 |
| `enable_susfs` | 独立复选框 | 接入与 BakaSU 匹配的 SUSFS。 |
| `use_nomount` | 独立复选框 | 内置 NoMount v2.2.0，支持 UID 隔离。规则由配套的 protocol 22 元模块管理。 |
| `use_bbg` | 独立复选框 | 将 Baseband Guard 加入原有 LSM 列表，保留 SELinux 和已有顺序。 |
| `use_rekernel` | 独立复选框 | 内置 Re-Kernel，提供 C Binder、Rust Binder、信号和网络事件支持。 |

- 保持默认选项，填写 `-cake,-teo,-zstd`，即可保留 BBRv3、fq_codel、CPU 延迟控制和内置 LZ4，同时关闭 CAKE、TEO 修复和自动重压缩。
- 取消 `use_network`，填写 `+bbr3` 可单独启用 BBRv3。`+lz4` 和 `+zstd` 需要勾选 `use_builtin_zram`。关闭 `lz4` 时主压缩回到 `lzo-rle`，关闭 `zstd` 时仍保留原厂手动选择 ZSTD 的能力。
- 原厂已有的基础功能，如 TMPFS、TEO、MGLRU 和 schedutil，会保留。取消复选框仅跳过对应的扩展或修复。与这些选项相关的运行时开关仍由系统或管理员决定。
- `clean_build` 默认为关。开启后忽略功能、分组覆盖值和 `cve_2026_43499_patch`，继续遵守 `inject_stock_gki_cert`。CVE 选项默认为关，证书默认为开。关闭原厂证书仅供诊断，可能影响原厂模块加载。

## 两个内核与三种使用方式

| 产物后缀 | 对应内核 | 使用范围 |
|---|---|---|
| `-pixel-zram-builtin` | `builtin` | 包内 `boot.img.gz` 包含 Google ZRAM、ZSMALLOC、CPU 压缩后端、Android ioctl 和慢速压缩通道。包含 SHA-256 清单和可选的同版 `vendor_kernel_boot.img.gz`。 |
| `-boot` 与标准 AnyKernel3 | `standard` | 保留原厂 `vendor_kernel_boot`、`system_dlkm` 和 `vendor_dlkm`，继续使用原厂 ZRAM 模块。 |
| `-pixel-zram-boot` | `standard` | 使用同一包内的 `boot.img.gz` 和 `vendor_kernel_boot.img.gz`。后者用本次构建签名的 `zram.ko` 替换厂商 ZRAM 驱动，保留原厂 `zsmalloc.ko`。详见 [LZ4KD 说明](../zram/PIXEL-LZ4KD.md)。 |
| `-pixel-zram` | `standard` | LZ4KD 模块、符号表和从原厂备份重新打包的工具。 |

内置版的目标是仅替换 `boot` 中的内核。原厂加载清单仍会请求 `zsmalloc`、`zram_gs` 和 `zcomp_gs_cpu`。内核只对成功完成初始化的同名内置驱动返回 `-EEXIST`，拒绝加载第二份，保留签名、ELF、版本和模块信息检查。[Android libmodprobe](https://android.googlesource.com/platform/system/core/+/refs/heads/main/libmodprobe/libmodprobe_ext.cpp) 将该返回值视为已加载。可选的同版厂商镜像则从第一阶段 ramdisk 和依赖表中移除这三个驱动。若有其他模块依赖被移除的驱动，打包会失败。

上述兼容处理只经过静态验证，实际启动仍待对应设备确认。不要将内置版与 LZ4KD 的配置包或替换模块混用。保留同一固件的原厂镜像和原始分区备份，切换方案时恢复对应的原厂分区。重打包镜像无法保留 Google 的原厂签名。

## 运行时边界

- `/proc/lovers_tune` 报告已编入的能力。`/proc/lovers_cass` 和 `/proc/lovers_sbalance` 分别提供选核与中断统计。BORE 和 CASS 使用 `kernel.sched_bore` 和 `kernel.sched_cass`。CASS 模式 0 关闭，1 优先保留厂商结果，2 使用 CASS 选核。
- `/sys/module/sbalance/parameters/` 提供 `enabled`、`poll_ms`、`threshold`。`/sys/module/lovers_idle/parameters/lovers_latency_limit_us` 取 -1 时释放 QoS 请求，0 是真实的延迟上限。
- `/sys/module/damon_reclaim/parameters/` 提供 `adaptive_reclaim`、`intervals_autotune` 和统计参数。自适应逻辑跟随 DAMON_RECLAIM 的启停，不会主动开启回收线程。
- `/sys/block/zram0/auto_recompress` 和 `auto_recompress_stat` 仅出现在启用 `zstd` 的内置版。`/sys/module/zram/parameters/` 下还有 `auto_recompress`、`auto_recompress_interval_secs` 和 `auto_recompress_cold_age_secs`。后台任务默认关闭。打开后默认每 60 秒检查一次，只处理超过 600 秒未访问的页。每轮最多扫描 65,536 个槽、尝试 256 页，避开并发写回和用户已选择的其他副压缩器。Android 的 mmd 仍可在初始化时选择算法。
- 冷页判断使用 Google 驱动的 `ZRAM_GS_TRACK_ENTRY_ACTIME`。即使后台任务关闭，每个槽也会记录 8 字节的访问时间。按 4 KiB 页计算，每 1 GiB 配置的 ZRAM 容量会多占用 2 MiB 元数据。无需这项功能时可在构建时填写 `-zstd`，保留内置 ZRAM 和 LZ4 主压缩。
- Re-Kernel 固定使用 11.7 的 Generic Netlink 协议。客户端需支持名为 `rekernel` 的 family。修改监控集合和接收事件需要 `CAP_NET_ADMIN`。Rust Binder 仅报告其事务跟踪点实际发出的事件，异步调用保留事务码，接口名留空。未启用依赖 C Binder 私有队列的异步清理。
- BakaSU Manager、NoMount 元模块和 Lovers Kernel Tuner 均为外部工具。此 Action 不打包应用、不启用应用侧学习，实际可用项取决于对应应用、固件和调频策略。

## 自托管 Runner 的缓存

Pixel A9 在 `${XDG_CACHE_HOME:-$HOME/.cache}/pixel-gki/$GITHUB_REPOSITORY_ID/` 下保留以下数据。首次构建填充本机缓存。不同 Runner 只有在共享该目录时才能复用下载内容。固件任务仍通过本次运行的 artifact 把原厂基线交给构建任务，因此两个任务可以在不同主机运行。

| 目录 | 复用条件和清理规则 |
|---|---|
| `firmware-v1/` | 每次查询官方 OTA 列表，按机型、Build ID、URL、官方 SHA256、分区选择和解析脚本版本匹配。命中后复核所有文件的摘要、启动镜像分区哈希和清单提交。最多 2 GiB。 |
| `sources-v1/` | 按上游地址、完整提交号、历史和稀疏检出选项保存 Git 数据。每次在私有目录重新检出。分支或短提交号仍从上游解析。最多 4 GiB。 |
| `patches-v1/` | 按 SHA256 保存并校验下载的补丁。最多 64 MiB。 |
| `repo-v1/$RUNNER_ARCH/android16-6.12/` | 同步时按 OTA 固定提交补齐 Git 对象。更新和复制期间加锁。同一文件系统上用硬链接共享 Git pack，其他元数据独立。上次超过 64 GiB 时下次同步重建。 |
| `work-v1/$RUNNER_ARCH/<工作区编号>/` | 按 Runner 名和工作区路径隔离。每次创建干净的 `kernel/`，同步时并行删除上一份源码。`out/` 保存 Kleaf 中间文件和 Bazel 本地输出。清单变更、切换 Clean 模式、上次编译中断或失败、超过 14 天或 40 GiB 时，下次构建重建输出。 |
| `v1/$RUNNER_ARCH/android16-6.12-kmi*/` | 保留原有 Bazel 磁盘缓存。支持自动回收的 Bazel 按 30 GiB 和 14 天清理。 |

固件、Git 依赖和补丁缓存超过 30 天未使用会失效，写入时优先保留最近使用的条目。容量限制按目录分别生效，构建期间需要为新旧源码和临时文件预留额外空间。手动清理前请先确认没有任务使用相应目录。

Kleaf 在 `--config=fast` 下保留增量编译结果。只有路径、文件模式和内容 SHA256 都一致的常规源文件才会恢复之前的修改时间，避免重新检出导致 Make 全量编译。版本标记、OTA 清单核对、内核和模块验证照常执行。GitHub Actions 摘要分别显示下载缓存命中、同步前已存在的提交数、耗时和目录占用。Kleaf 的相同文件数只反映输入是否相同，实际编译复用情况看同一行的 Bazel 统计和耗时。

## 静态验证与来源

`pixel-stock-<设备代号>-<Build ID>` 中保存原厂版本、源码清单、证书与模块基线。`-pixel-verification` 中的 `standard.json`、`builtin.json` 及同名 `.config` 分别记录实际内核的 Image SHA-256、选中功能、上游版本、关键符号和校验数量。仅构建标准版时只有一组文件。

1. 验证 OTA 设备、Build ID 和分区哈希。校验系统模块的名称、`vermagic` 和签名，提取符号版本。涉及 ZRAM 时读取 `vendor_kernel_boot` 和 `vendor_dlkm`，排除单独的 16 KiB 模块。额外核对厂商 ramdisk 中的 `zsmalloc.ko` 签名，以及包括三个可替换驱动在内的所有早期模块的 `module_layout`。
2. 比对原厂内核标识、页大小、KMI 代数、源码提交及工具链清单。本次构建使用的可选源码提交号记录在 `pixel-sources.json` 中，远程补丁另校验 SHA-256。补丁冲突、意外的源码布局或缺失依赖会中止构建。
3. 从产出的 Image 提取配置并核对证书，检查 `System.map`、`modules.builtin`、`vmlinux.symvers` 和 `Module.symvers`。保留签名保护、符号裁剪和模块版本检查。Re-Kernel 额外核对原厂 Rust Binder 的事务事件和布局 CRC。检查 Binder 与 Re-Kernel、BBRv3 与默认拥塞控制、ZSMALLOC 与压缩后端及 ZRAM 的初始化顺序。
4. 使用固件源码清单中的 `avbtool` 生成并验证无签名的 AVB 哈希页脚。回读镜像，对照已验证的内核、分区尺寸、ramdisk 和 AVB 元数据。工作流不会启动内核、刷写设备或测量性能。

Actions 运行摘要列出各方案的用途和解压后镜像的 SHA-256。验证记录还包括原厂分区哈希、源码清单选择依据、工具链提交和 `avbtool` 哈希。若 Android CI 没有发布清单，报告会明确标出所用的公开 superproject 快照及推断依据。

本地可用 Python 3.11 或更新版本、PyYAML、OpenSSL、gzip 和 lz4 运行以下测试。`KERNEL_ROOT` 指向已完成 `repo sync` 的 Android 内核工作区。在仓库根目录执行，未提供 `avbtool` 时会跳过 AVB 集成测试。

```bash
AVBTOOL="$KERNEL_ROOT/prebuilts/kernel-build-tools/linux-x86/bin/avbtool" \
    python3 -m unittest discover -s tests -v
```

源码和补丁的版本集中在 [pixel_sources.py](../scripts/pixel_sources.py)。调度适配参考了 [BORE 7](https://github.com/firelzrd/bore-scheduler/tree/575c13bd2d8a0d96a2d445a87d5a71d20890b631)、Sultan Alsawaf 的 [CASS](https://github.com/kerneltoast/android_kernel_google_zumapro/blob/13942b9ba1ac452728278bbce1b16ce881d7ea23/kernel/sched/cass.c) 和 [SBalance](https://github.com/kerneltoast/android_kernel_google_zumapro/blob/13942b9ba1ac452728278bbce1b16ce881d7ea23/kernel/irq/sbalance.c)。BORE 使用 GKI 保留字段，不改变公开的 `task_struct` 布局。mTHP 和 BBRv3 来自 [Bernkastel 的 6.12 补丁](https://github.com/Arushingu/Bernkastel/tree/aec970d4c9b37f76a3bd29af48107ba97184988f/patches)。BBRv3 保留 GKI 的共享 TCP 数据结构，部分依赖新 TCP 事件和逐包采样字段的上游逻辑受 6.12 接口限制。

存储使用 [ADIOS](https://github.com/firelzrd/adios/tree/8e7feddde8a3bc5206f6592eaa16908be59bed68)。DAMON、F2FS 和 EROFS 的上游修复在 [patches](patches/) 中保留了提交和作者信息。内置 ZRAM 基于 [Google Pixel 的 GS 驱动源码](https://github.com/GrapheneOS/kernel_pixel/tree/0ba4747f81af52027f52ce821f4d4b8b704a9acc/private/google-modules/soc/gs/drivers/block/zram)，基线为 spacecraft 厂商构建 `16922310`。本项目为它提供内核内构建规则、独立压缩实例、重复加载检查和可选冷页控制。
