/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * Mobile DAMOS policy for reclaim.c. Runs in kdamond's aggregation callback.
 * The configured quotas remain ceilings. Never start a reclaim thread or
 * override the watermarks on behalf of userspace.
 */
#include <linux/jiffies.h>
#include <linux/psi.h>
#include <linux/vmstat.h>

static bool adaptive_reclaim = true;
static bool intervals_autotune = true;
static unsigned int adaptive_mode;
static unsigned long adaptive_quota_sz, adaptive_min_age_us;
static unsigned long adaptive_psi_us, adaptive_refault_pages, adaptive_backoffs;
static unsigned long adaptive_sample_interval, adaptive_aggr_interval;
static unsigned long intervals_access_bp, intervals_tunings;

module_param(adaptive_reclaim, bool, 0600);
module_param(intervals_autotune, bool, 0600);
module_param(adaptive_mode, uint, 0400);
module_param(adaptive_quota_sz, ulong, 0400);
module_param(adaptive_min_age_us, ulong, 0400);
module_param(adaptive_psi_us, ulong, 0400);
module_param(adaptive_refault_pages, ulong, 0400);
module_param(adaptive_backoffs, ulong, 0400);
module_param(adaptive_sample_interval, ulong, 0400);
module_param(adaptive_aggr_interval, ulong, 0400);
module_param(intervals_access_bp, ulong, 0400);
module_param(intervals_tunings, ulong, 0400);

static struct damon_attrs baseline_attrs;
static unsigned long baseline_quota, baseline_age;
static unsigned long last_sample, last_refaults;
static u64 last_psi;

static u64 reclaim_psi_us(void)
{
	if (static_branch_likely(&psi_disabled))
		return 0;
	return div_u64(READ_ONCE(psi_system.total[PSI_AVGS][PSI_MEM_SOME]),
		       NSEC_PER_USEC);
}

static unsigned long reclaim_refaults(void)
{
	return global_node_page_state(WORKINGSET_REFAULT_FILE) +
	       global_node_page_state(WORKINGSET_REFAULT_ANON);
}

static void adaptive_reset(struct damon_ctx *c)
{
	struct damos *s;

	baseline_attrs = c->attrs;
	damon_for_each_scheme(s, c) {
		baseline_quota = s->quota.sz;
		baseline_age = s->pattern.min_age_region * c->attrs.aggr_interval;
	}
	last_psi = reclaim_psi_us();
	last_refaults = reclaim_refaults();
	last_sample = jiffies;
	adaptive_mode = 0;
	adaptive_quota_sz = baseline_quota;
	adaptive_min_age_us = baseline_age;
	adaptive_sample_interval = c->attrs.sample_interval;
	adaptive_aggr_interval = c->attrs.aggr_interval;
}

/* Return average region access frequency in basis points. */
static unsigned long access_frequency(struct damon_ctx *c)
{
	struct damon_target *t;
	struct damon_region *r;
	u64 accesses = 0, regions = 0;

	if (!c->attrs.sample_interval)
		return 0;
	damon_for_each_target(t, c) {
		damon_for_each_region(r, t) {
			accesses += r->nr_accesses;
			regions++;
		}
	}
	return regions ? div64_u64(accesses * 10000,
			regions * max(1U, damon_max_nr_accesses(&c->attrs))) : 0;
}

static void damon_reclaim_adaptive_update(struct damon_ctx *c)
{
	struct damon_attrs attrs = baseline_attrs;
	unsigned long elapsed = jiffies - last_sample;
	unsigned long quota = baseline_quota, age = baseline_age;
	unsigned long refaults, seconds;
	unsigned int mode = 0;
	struct damos *s;
	u64 psi;

	if (!attrs.aggr_interval || elapsed < 5 * HZ)
		return;
	seconds = elapsed / HZ;
	psi = reclaim_psi_us();
	refaults = reclaim_refaults();
	adaptive_psi_us = psi >= last_psi ? (psi - last_psi) / seconds : 0;
	adaptive_refault_pages = refaults >= last_refaults ?
		(refaults - last_refaults) / seconds : 0;
	last_psi = psi;
	last_refaults = refaults;
	last_sample = jiffies;

	if (READ_ONCE(adaptive_reclaim)) {
		/* Back off when recently reclaimed pages are needed again or
		 * memory stalls consume over 5% of the observation window.
		 */
		if (adaptive_refault_pages >= 1024 || adaptive_psi_us >= 50000) {
			mode = 2;
			if (quota >= 4 * PAGE_SIZE)
				quota /= 4;
			age = min(age, ULONG_MAX / 2) * 2;
			adaptive_backoffs++;
		} else if (adaptive_psi_us < 1000) {
			mode = 1;
			if (quota >= 2 * PAGE_SIZE)
				quota /= 2;
		}
	}

	if (READ_ONCE(intervals_autotune)) {
		intervals_access_bp = access_frequency(c);
		/* Preserve samples per aggregation while reducing monitoring
		 * overhead for a quiet working set. Never sample faster than
		 * the user's baseline.
		 */
		if (intervals_access_bp < 100 && attrs.sample_interval &&
		    attrs.aggr_interval <= USEC_PER_SEC / 2) {
			attrs.sample_interval *= 2;
			attrs.aggr_interval *= 2;
		}
	}
	if (attrs.sample_interval != c->attrs.sample_interval ||
	    attrs.aggr_interval != c->attrs.aggr_interval) {
		if (damon_set_attrs(c, &attrs))
			return;
		intervals_tunings++;
	}

	damon_for_each_scheme(s, c) {
		s->quota.sz = quota;
		s->pattern.min_age_region = min_t(unsigned long, UINT_MAX,
			age / attrs.aggr_interval + !!(age % attrs.aggr_interval));
	}
	adaptive_mode = mode;
	adaptive_quota_sz = quota;
	adaptive_min_age_us = age;
	adaptive_sample_interval = attrs.sample_interval;
	adaptive_aggr_interval = attrs.aggr_interval;
}
