// SPDX-License-Identifier: GPL-2.0-only
/*
 * Capacity-aware IRQ balancing based on SBalance.
 * Copyright (C) 2023-2024 Sultan Alsawaf <sultan@kerneltoast.com>.
 * Keep statistics outside irq_desc so the Android KMI stays unchanged.
 * The single freezable worker moves at most one IRQ per sample and restores
 * only affinities it still owns. No worker is scheduled until enabled.
 */
#include <linux/interrupt.h>
#include <linux/irq.h>
#include <linux/irqdesc.h>
#include <linux/kernel_stat.h>
#include <linux/moduleparam.h>
#include <linux/proc_fs.h>
#include <linux/sched/isolation.h>
#include <linux/seq_file.h>
#include <linux/slab.h>
#include <linux/workqueue.h>
#include "../sched/sched.h"
#include "internals.h"

struct bal_irq {
	struct irqaction *action; /* identity only, never dereferenced */
	cpumask_t original;
	unsigned int count;
	int cpu;
	bool moved;
	bool affinity_set;
};

struct bal_cpu {
	unsigned long last;
	unsigned long delta;
	unsigned long capacity;
};

static DEFINE_PER_CPU(struct bal_cpu, bal_cpus);
static struct bal_irq *samples;
static unsigned int nr_samples;
static bool ready, enabled, primed;
static unsigned int poll_ms = 1000;
static unsigned int threshold = 1000;
static atomic64_t polls, moves, restores, external, errors;

module_param(poll_ms, uint, 0644);
module_param(threshold, uint, 0644);

static unsigned long scaled(unsigned long count, struct bal_cpu *cpu)
{
	return count * SCHED_CAPACITY_SCALE / cpu->capacity;
}

static bool owns_affinity(struct irq_desc *desc, struct bal_irq *s)
{
	return s->action == desc->action && s->moved &&
	       cpumask_equal(irq_data_get_affinity_mask(&desc->irq_data), cpumask_of(s->cpu));
}

static bool movable(unsigned int irq, struct irq_desc *desc)
{
	return desc->action && !desc->affinity_hint && irq_can_set_affinity_usr(irq) &&
	       !irqd_is_setaffinity_pending(&desc->irq_data) &&
	       irq_can_move_pcntxt(&desc->irq_data);
}

/* Called with the CPU hotplug and sparse IRQ locks held. */
static void balance_irqs(void)
{
	unsigned long best_gain = 0, flags;
	unsigned int irq, best_irq = nr_samples;
	int cpu, dest = -1;
	cpumask_t active;
	struct irq_desc *desc;
	struct bal_irq *s;

	cpumask_and(&active, cpu_active_mask, housekeeping_cpumask(HK_TYPE_MANAGED_IRQ));
	cpumask_and(&active, &active, housekeeping_cpumask(HK_TYPE_DOMAIN));
	for_each_cpu(cpu, &active) {
		struct bal_cpu *c = per_cpu_ptr(&bal_cpus, cpu);
		unsigned long total = kstat_cpu_irqs_sum(cpu);

		c->delta = total - c->last;
		c->last = total;
		c->capacity = max(1UL, READ_ONCE(cpu_rq(cpu)->cpu_capacity));
	}

	for_each_active_irq(irq) {
		const struct cpumask *affinity, *effective;
		struct bal_cpu *from;
		unsigned int count, delta;
		unsigned long load;
		int src;

		if (irq >= nr_samples)
			break;
		s = &samples[irq];
		desc = irq_to_desc(irq);
		raw_spin_lock_irqsave(&desc->lock, flags);
		if (s->moved && !owns_affinity(desc, s)) {
			s->moved = false;
			s->action = NULL;
			atomic64_inc(&external);
		}
		if (!movable(irq, desc) || irqd_irq_disabled(&desc->irq_data))
			goto next;
		affinity = irq_data_get_affinity_mask(&desc->irq_data);
		effective = irq_data_get_effective_affinity_mask(&desc->irq_data);
		if (cpumask_weight(effective) != 1)
			goto next;
		src = cpumask_first(effective);
		if (!cpumask_test_cpu(src, &active))
			goto next;
		count = irq_desc_kstat_cpu(desc, src);
		if (!s->moved) {
			/* Never widen a driver's or userspace's requested CPU set. */
			if (cpumask_weight(affinity) <= 1)
				goto next;
			cpumask_copy(&s->original, affinity);
			s->affinity_set = irqd_affinity_was_set(&desc->irq_data);
		} else if (s->cpu != src) {
			goto next;
		}
		delta = count - s->count;
		s->count = count;
		if (!primed || s->action != desc->action || s->cpu != src) {
			s->action = desc->action;
			s->cpu = src;
			goto next;
		}
		from = per_cpu_ptr(&bal_cpus, src);
		if (!delta || delta > from->delta)
			goto next;
		load = scaled(from->delta, from);
		for_each_cpu_and(cpu, &active, &s->original) {
			struct bal_cpu *to = per_cpu_ptr(&bal_cpus, cpu);
			unsigned long after;

			if (cpu == src || load <= scaled(to->delta, to) + READ_ONCE(threshold))
				continue;
			after = max(scaled(from->delta - delta, from), scaled(to->delta + delta, to));
			if (after < load && load - after > best_gain) {
				best_irq = irq;
				best_gain = load - after;
				dest = cpu;
			}
		}
next:
		raw_spin_unlock_irqrestore(&desc->lock, flags);
	}
	primed = true;
	if (dest < 0)
		return;

	s = &samples[best_irq];
	desc = irq_to_desc(best_irq);
	raw_spin_lock_irqsave(&desc->lock, flags);
	if (movable(best_irq, desc) && s->action == desc->action &&
	    !irqd_irq_disabled(&desc->irq_data) &&
	    (s->moved ? owns_affinity(desc, s) :
	     cpumask_equal(irq_data_get_affinity_mask(&desc->irq_data), &s->original))) {
		if (!irq_set_affinity_locked(&desc->irq_data, cpumask_of(dest), false)) {
			s->cpu = dest;
			s->count = irq_desc_kstat_cpu(desc, dest);
			s->moved = true;
			atomic64_inc(&moves);
		} else {
			atomic64_inc(&errors);
		}
	}
	raw_spin_unlock_irqrestore(&desc->lock, flags);
}

static void sbalance_workfn(struct work_struct *work);
static DECLARE_DELAYED_WORK(sbalance_work, sbalance_workfn);

static void sbalance_workfn(struct work_struct *work)
{
	unsigned int size = READ_ONCE(nr_irqs);

	if (size > nr_samples) {
		struct bal_irq *new = kvcalloc(size, sizeof(*new), GFP_KERNEL);

		if (!new) {
			atomic64_inc(&errors);
			goto again;
		}
		if (samples)
			memcpy(new, samples, nr_samples * sizeof(*new));
		kvfree(samples);
		samples = new;
		nr_samples = size;
	}
	cpus_read_lock();
	irq_lock_sparse();
	atomic64_inc(&polls);
	balance_irqs();
	irq_unlock_sparse();
	cpus_read_unlock();
again:
	if (READ_ONCE(enabled))
		queue_delayed_work(system_freezable_power_efficient_wq, &sbalance_work,
			msecs_to_jiffies(clamp(READ_ONCE(poll_ms), 100U, 60000U)));
}

static void sbalance_stop(void)
{
	unsigned long flags;
	unsigned int irq;

	cancel_delayed_work_sync(&sbalance_work);
	cpus_read_lock();
	irq_lock_sparse();
	for_each_active_irq(irq) {
		struct irq_desc *desc = irq_to_desc(irq);
		struct bal_irq *s;

		if (irq >= nr_samples)
			break;
		s = &samples[irq];
		if (!s->moved)
			continue;
		raw_spin_lock_irqsave(&desc->lock, flags);
		if (owns_affinity(desc, s) && movable(irq, desc)) {
			if (irq_set_affinity_locked(&desc->irq_data, &s->original, false)) {
				atomic64_inc(&errors);
			} else {
				if (!s->affinity_set)
					irqd_clear(&desc->irq_data, IRQD_AFFINITY_SET);
				atomic64_inc(&restores);
			}
		} else {
			atomic64_inc(&external);
		}
		raw_spin_unlock_irqrestore(&desc->lock, flags);
	}
	irq_unlock_sparse();
	cpus_read_unlock();
	kvfree(samples);
	samples = NULL;
	nr_samples = 0;
	primed = false;
}

static int sbalance_set(const char *val, const struct kernel_param *kp)
{
	bool on;
	int err = kstrtobool(val, &on);

	if (err || on == enabled)
		return err;
	WRITE_ONCE(enabled, on);
	if (ready) {
		if (on)
			queue_delayed_work(system_freezable_power_efficient_wq, &sbalance_work, 0);
		else
			sbalance_stop();
	}
	return 0;
}

static const struct kernel_param_ops enabled_ops = {
	.set = sbalance_set,
	.get = param_get_bool,
};
module_param_cb(enabled, &enabled_ops, &enabled, 0644);

static int sbalance_show(struct seq_file *m, void *unused)
{
	seq_printf(m, "abi=1\nenabled=%u\npoll_ms=%u\nthreshold=%u\n",
		   READ_ONCE(enabled), clamp(READ_ONCE(poll_ms), 100U, 60000U), READ_ONCE(threshold));
	seq_printf(m, "polls=%lld\nmoves=%lld\nrestores=%lld\nexternal=%lld\nerrors=%lld\n",
		   atomic64_read(&polls), atomic64_read(&moves), atomic64_read(&restores),
		   atomic64_read(&external), atomic64_read(&errors));
	return 0;
}

static int __init sbalance_init(void)
{
	if (!proc_create_single("lovers_sbalance", 0444, NULL, sbalance_show))
		pr_warn("sbalance: statistics unavailable\n");
	ready = true;
	if (enabled)
		queue_delayed_work(system_freezable_power_efficient_wq, &sbalance_work, 0);
	return 0;
}
late_initcall(sbalance_init);
