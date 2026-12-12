/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * Android EEVDF port of BORE burst scoring and smoothing.
 * Copyright (C) 2021-2025 Masahito Suzuki <firelzrd@gmail.com>
 * Included by fair.c. Keep the stock time accounting, group scheduling,
 * proxy execution and delayed dequeue paths. All updates hold the rq lock.
 */
#define bore_burst_time(p)	((p)->__kabi_reserved3)
#define bore_sleep_start(p)	((p)->__kabi_reserved4)

static int sched_bore __read_mostly = 1;
static int sched_bore_max_penalty __read_mostly = CONFIG_SCHED_BORE_MAX_PENALTY;
static int sched_credit_cap_us __read_mostly;
static int bore_penalty_limit = 39;
static int bore_credit_limit = 16000;

static struct ctl_table sched_bore_sysctls[] = {
	{
		.procname = "sched_bore",
		.data = &sched_bore,
		.maxlen = sizeof(sched_bore),
		.mode = 0644,
		.proc_handler = proc_dointvec_minmax,
		.extra1 = SYSCTL_ZERO,
		.extra2 = SYSCTL_ONE,
	},
	{
		.procname = "sched_bore_max_penalty",
		.data = &sched_bore_max_penalty,
		.maxlen = sizeof(sched_bore_max_penalty),
		.mode = 0644,
		.proc_handler = proc_dointvec_minmax,
		.extra1 = SYSCTL_ZERO,
		.extra2 = &bore_penalty_limit,
	},
	{
		.procname = "sched_credit_cap_us",
		.data = &sched_credit_cap_us,
		.maxlen = sizeof(sched_credit_cap_us),
		.mode = 0644,
		.proc_handler = proc_dointvec_minmax,
		.extra1 = SYSCTL_ZERO,
		.extra2 = &bore_credit_limit,
	},
};

static int __init sched_bore_sysctl_init(void)
{
	register_sysctl_init("kernel", sched_bore_sysctls);
	return 0;
}
late_initcall(sched_bore_sysctl_init);

/* Fixed-point log2, offset 24, scale 1.5. One penalty step is one nice level. */
static u16 bore_penalty(u64 ns)
{
	unsigned int bits = fls64(ns);
	u32 fraction;

	if (bits < 24)
		return 0;
	fraction = (ns >> (bits - 9)) & 0xff;
	return ((bits - 24) * 256 + fraction) * 3 / 2;
}

static void reweight_entity(struct cfs_rq *cfs_rq, struct sched_entity *se,
			    unsigned long weight);

static void bore_adjust(struct cfs_rq *cfs_rq, struct task_struct *p)
{
	struct bore_stats *stats = task_bore_stats(p);
	int score = max(stats->prev, stats->curr) >> 8;
	int prio = p->static_prio - MAX_RT_PRIO;
	unsigned long weight;

	score = min(score, READ_ONCE(sched_bore_max_penalty));
	if (!READ_ONCE(sched_bore))
		score = 0;
	if (score == stats->score)
		return;
	stats->score = score;
	prio = clamp(prio + score, 0, NICE_WIDTH - 1);
	weight = scale_load(sched_prio_to_weight[prio]);
	if (p->se.load.weight == weight)
		return;

	/* reweight_entity() commits any outstanding runtime via update_curr(). */
	stats->updating = true;
	reweight_entity(cfs_rq, &p->se, weight);
	stats->updating = false;
}

static void update_curr_bore(struct cfs_rq *cfs_rq, struct task_struct *p, u64 delta)
{
	if ((p->flags & PF_KTHREAD) || task_has_idle_policy(p) ||
	    task_bore_stats(p)->updating)
		return;
	bore_burst_time(p) += delta;
	task_bore_stats(p)->curr = bore_penalty(bore_burst_time(p));
	bore_adjust(cfs_rq, p);
}

static void restart_burst_bore(struct cfs_rq *cfs_rq, struct task_struct *p)
{
	struct bore_stats *stats = task_bore_stats(p);

	if ((p->flags & PF_KTHREAD) || task_has_idle_policy(p))
		return;
	/* Smooth rising penalties, but react immediately to a shorter burst. */
	stats->prev = stats->curr > stats->prev ?
		(stats->prev + stats->curr + 1) / 2 : stats->curr;
	stats->curr = 0;
	bore_burst_time(p) = 0;
	bore_sleep_start(p) = rq_clock(rq_of(cfs_rq));
	bore_adjust(cfs_rq, p);
}

static u64 bore_wake_credit(struct cfs_rq *cfs_rq, struct sched_entity *se)
{
	struct task_struct *p = task_of(se);
	u64 start = bore_sleep_start(p);
	u64 now = rq_clock(rq_of(cfs_rq));
	u64 limit = (u64)READ_ONCE(sched_credit_cap_us) * NSEC_PER_USEC;

	bore_sleep_start(p) = 0;
	if (!READ_ONCE(sched_bore) || !start || now <= start)
		return 0;
	return calc_delta_fair(min(now - start, limit), se);
}

static void reset_task_bore(struct task_struct *p)
{
	bore_burst_time(p) = 0;
	bore_sleep_start(p) = 0;
	*task_bore_stats(p) = (struct bore_stats){};
}
