// SPDX-License-Identifier: GPL-2.0-only
/* Report compiled capabilities only. No governor or queue is changed here. */
#include <linux/init.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#ifdef CONFIG_ZRAM_GS
#include <linux/pixel_zram.h>
#endif

static int lovers_tune_show(struct seq_file *m, void *unused)
{
	seq_puts(m, "abi=1\nseries=pixel11-gki\n");
	seq_puts(m, "image_only_delta=1\n");
	seq_printf(m, "bore=%d\n", IS_ENABLED(CONFIG_SCHED_BORE));
	seq_printf(m, "cass=%d\n", IS_ENABLED(CONFIG_SCHED_CASS));
	seq_printf(m, "sbalance=%d\n", IS_ENABLED(CONFIG_IRQ_SBALANCE));
	seq_printf(m, "schedutil=%d\n", PIXEL_SCHEDUTIL);
	seq_printf(m, "idle_qos=%d\n", IS_ENABLED(CONFIG_LOVERS_CPU_IDLE));
	seq_printf(m, "damon_adaptive=%d\n", IS_ENABLED(CONFIG_DAMON_RECLAIM_ADAPTIVE));
	seq_printf(m, "mthp=%d\n", PIXEL_MTHP);
	seq_printf(m, "mglru=%d\n", PIXEL_MGLRU);
	seq_printf(m, "bbr3=%d\n", IS_ENABLED(CONFIG_TCP_CONG_BBR3));
	seq_printf(m, "fq_codel=%d\n", IS_ENABLED(CONFIG_NET_SCH_FQ_CODEL));
	seq_printf(m, "cake=%d\n", IS_ENABLED(CONFIG_NET_SCH_CAKE));
	seq_printf(m, "rcu_lazy=%d\n", IS_ENABLED(CONFIG_RCU_LAZY) &&
		   !IS_ENABLED(CONFIG_RCU_LAZY_DEFAULT_OFF));
	seq_printf(m, "zram_builtin=%d\n", IS_BUILTIN(CONFIG_ZRAM));
	seq_printf(m, "zram_module=%d\n", IS_MODULE(CONFIG_ZRAM));
	seq_printf(m, "zram_google=%d\n", IS_ENABLED(CONFIG_ZRAM_GS));
	seq_printf(m, "legacy_zram_compat=%d\n", IS_MODULE(CONFIG_ZRAM) ||
		   IS_ENABLED(CONFIG_ZRAM_GS));
#ifdef CONFIG_ZRAM_GS
	seq_printf(m, "zram_ready=%d\n", zs_builtin_ready && zcomp_cpu_builtin_ready &&
		   zram_gs_builtin_ready);
#endif
	seq_printf(m, "zram_auto_configured=%d\n", IS_ENABLED(CONFIG_ZRAM_AUTO_RECOMPRESS));
	return 0;
}

static int __init lovers_tune_init(void)
{
	return proc_create_single("lovers_tune", 0444, NULL, lovers_tune_show) ? 0 : -ENOMEM;
}
late_initcall(lovers_tune_init);
