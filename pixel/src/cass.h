/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * Capacity Aware Superset Scheduler, adapted from kerneltoast's cass.c
 * Copyright (C) 2023-2025 Sultan Alsawaf <sultan@kerneltoast.com>
 *
 * Fair-class wake placement only. Android's vendor selection has priority
 * in mode 1. Mode 2 allows CASS to pick from the task's active affinity.
 */
#include <linux/proc_fs.h>
#include <linux/seq_file.h>

static int sched_cass __read_mostly = 1;

struct cass_counts {
	unsigned long decisions;
	unsigned long vendor_selected;
	unsigned long fallbacks;
};

static DEFINE_PER_CPU(struct cass_counts, cass_stats);

struct cass_cpu_cand {
	int cpu;
	bool fits;
	bool idle;
	unsigned int exit_lat;
	unsigned long cap;
	unsigned long relative;
	unsigned long overload;
};

static bool cass_cpu_better(const struct cass_cpu_cand *a,
			    const struct cass_cpu_cand *b, int prev, int sync_cpu)
{
	if (a->overload != b->overload)
		return a->overload < b->overload;
	if (a->fits != b->fits)
		return a->fits;
	if (a->idle != b->idle)
		return a->idle;
	if (a->relative != b->relative)
		return a->relative < b->relative;
	if (a->cpu == sync_cpu || b->cpu == sync_cpu)
		return a->cpu == sync_cpu;
	if (a->exit_lat != b->exit_lat)
		return a->exit_lat < b->exit_lat;
	if (a->cap != b->cap)
		return a->fits ? a->cap < b->cap : a->cap > b->cap;
	if (a->cpu == prev || b->cpu == prev)
		return a->cpu == prev;
	return cpus_share_cache(a->cpu, prev) && !cpus_share_cache(b->cpu, prev);
}

static int cass_select_task_rq_fair(struct task_struct *p, int prev, int flags,
				    int vendor_cpu)
{
	struct cass_cpu_cand best = { .cpu = -1 };
	int mode = READ_ONCE(sched_cass);
	int here = smp_processor_id();
	bool sync = (flags & WF_SYNC) && !(current->flags & PF_EXITING);
	unsigned long demand, uc_min;
	int cpu;

	if (!mode || !(flags & WF_TTWU) || (flags & WF_CURRENT_CPU) ||
	    (p->flags & PF_KTHREAD))
		return vendor_cpu;
	if (vendor_cpu < 0 || vendor_cpu >= nr_cpu_ids || !cpu_active(vendor_cpu) ||
	    !cpumask_test_cpu(vendor_cpu, p->cpus_ptr))
		vendor_cpu = -1;
	if (mode == 1 && vendor_cpu >= 0) {
		this_cpu_inc(cass_stats.vendor_selected);
		return vendor_cpu;
	}
	if (!trace_android_rvh_select_task_rq_fair_enabled())
		sync_entity_load_avg(&p->se);

	uc_min = uclamp_eff_value(p, UCLAMP_MIN);
	demand = clamp(task_util_est(p), uc_min,
		       max_t(unsigned long, uc_min, uclamp_eff_value(p, UCLAMP_MAX)));

	rcu_read_lock();
	for_each_cpu_and(cpu, p->cpus_ptr, cpu_active_mask) {
		struct rq *rq = cpu_rq(cpu);
		struct cass_cpu_cand cand = { .cpu = cpu };
		unsigned long hard, cap_max, util, est;
		struct cpuidle_state *state;

		/* Preserve overload information lost by cpu_util_cfs() clipping. */
		util = READ_ONCE(rq->cfs.avg.util_avg);
		if (cpu != task_cpu(p))
			util += task_util(p);
		if (sync && cpu == here && !rt_task(current))
			util -= min(util, task_util(current));
		if (sched_feat(UTIL_EST)) {
			est = READ_ONCE(rq->cfs.avg.util_est) + _task_util_est(p);
			util = max(util, est);
		}
		hard = cpu_util_rt(rq) + cpu_util_dl(rq) + cpu_util_irq(rq);
		cap_max = max(1UL, get_actual_cpu_capacity(cpu));
		cand.cap = cap_max - min(hard, cap_max - 1);
		cand.fits = fits_capacity(demand, cand.cap);
		cand.relative = max(util, uc_min) * SCHED_CAPACITY_SCALE / cand.cap;
		if (cand.relative > SCHED_CAPACITY_SCALE)
			cand.overload = cand.relative - SCHED_CAPACITY_SCALE;
		cand.idle = available_idle_cpu(cpu) || sched_idle_cpu(cpu) ||
			    (sync && cpu == here && READ_ONCE(rq->nr_running) == 1);
		state = cand.idle ? idle_get_state(rq) : NULL;
		cand.exit_lat = state ? state->exit_latency : 0;
		if (best.cpu < 0 || cass_cpu_better(&cand, &best, prev, sync ? here : -1))
			best = cand;
	}
	rcu_read_unlock();
	if (best.cpu < 0)
		this_cpu_inc(cass_stats.fallbacks);
	else
		this_cpu_inc(cass_stats.decisions);
	return best.cpu;
}

static int cass_stats_show(struct seq_file *m, void *unused)
{
	struct cass_counts total = {};
	int cpu;

	for_each_possible_cpu(cpu) {
		struct cass_counts *s = per_cpu_ptr(&cass_stats, cpu);

		total.decisions += READ_ONCE(s->decisions);
		total.vendor_selected += READ_ONCE(s->vendor_selected);
		total.fallbacks += READ_ONCE(s->fallbacks);
	}
	seq_printf(m, "abi=1\nmode=%d\ndecisions=%lu\nvendor_selected=%lu\nfallbacks=%lu\n",
		   READ_ONCE(sched_cass), total.decisions, total.vendor_selected, total.fallbacks);
	return 0;
}

static struct ctl_table cass_sysctls[] = {
	{
		.procname = "sched_cass",
		.data = &sched_cass,
		.maxlen = sizeof(sched_cass),
		.mode = 0644,
		.proc_handler = proc_dointvec_minmax,
		.extra1 = SYSCTL_ZERO,
		.extra2 = SYSCTL_TWO,
	},
};

static int __init cass_control_init(void)
{
	register_sysctl_init("kernel", cass_sysctls);
	if (!proc_create_single("lovers_cass", 0444, NULL, cass_stats_show))
		pr_warn("CASS: statistics unavailable\n");
	return 0;
}
late_initcall(cass_control_init);
