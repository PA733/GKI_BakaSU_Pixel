/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * Optional, bounded cold-page maintenance for Android's primary swap device.
 * Included by zram_drv.c. Never override a userspace secondary compressor,
 * reset a disk, mark all pages idle or compete with external post-processing.
 */
#include <linux/workqueue.h>

#undef MODULE_PARAM_PREFIX
#define MODULE_PARAM_PREFIX "zram."

static bool auto_recompress;
static unsigned int auto_recompress_interval_secs = 60;
static unsigned int auto_recompress_cold_age_secs = 600;
static bool auto_ready;
static unsigned long auto_cursor;
static atomic64_t auto_scanned, auto_attempted, auto_recompressed;
static atomic64_t auto_saved_bytes, auto_external_deferred;

static void zram_auto_work(struct work_struct *work);
static DECLARE_DEFERRABLE_WORK(auto_work, zram_auto_work);
static DEFINE_MUTEX(auto_control_lock);

/* init_lock held for write. No changes to a device configured by mmd. */
static bool zram_auto_create(struct zram *zram)
{
	const unsigned int prio = ZRAM_SECONDARY_COMP;
	struct zcomp *comp;
	char *name;

	if (!strcmp(zram->comp_algs[ZRAM_PRIMARY_COMP], "zstd"))
		return false;
	if (zram->comps[prio])
		return !strcmp(zram->comp_algs[prio], "zstd");
	/* Google's separate slow-path slot may already be in use. */
	if (zram->comp_algs[prio] || zram->num_active_comps >= ZRAM_MAX_COMPS)
		return false;

	name = kstrdup("zstd", GFP_KERNEL);
	if (!name)
		return false;
	comp = zcomp_create(name, &zram->params[prio], zram, prio);
	if (IS_ERR(comp)) {
		kfree(name);
		return false;
	}
	comp_algorithm_set(zram, prio, name);
	zram->comps[prio] = comp;
	WRITE_ONCE(zram->num_active_comps, zram->num_active_comps + 1);
	return true;
}

static void zram_auto_scan(struct zram *zram, struct page *page)
{
	const unsigned int prio = ZRAM_SECONDARY_COMP;
	unsigned long pages = zram->disksize >> PAGE_SHIFT;
	unsigned long scanned = 0, attempted = 0, done = 0, saved = 0;
	ktime_t cutoff = ktime_sub(ktime_get_boottime(),
			ktime_set(READ_ONCE(auto_recompress_cold_age_secs), 0));

	if (!pages || pages > U32_MAX)
		return;
	/* Scan at most 256 MiB of address space, try at most 1 MiB of data. */
	while (scanned < min(pages, 65536UL) && attempted < 256 && READ_ONCE(auto_recompress)) {
		unsigned int index;
		ktime_t accessed;
		size_t old;
		u64 left = 1;
		int err = 0;

		cond_resched();
		if (auto_cursor >= pages)
			auto_cursor = 0;
		index = auto_cursor++;
		scanned++;
		if (!zram_slot_trylock(zram, index))
			continue;

		accessed = zram->table[index].ac_time;
		if (!accessed || !ktime_before(accessed, cutoff) ||
		    !zram_allocated(zram, index) || zram_get_priority(zram, index) ||
		    zram_test_flag(zram, index, ZRAM_WB) ||
		    zram_test_flag(zram, index, ZRAM_SAME) ||
		    zram_test_flag(zram, index, ZRAM_PP_SLOT) ||
		    zram_test_flag(zram, index, ZRAM_INCOMPRESSIBLE) ||
		    zram_prefetch_cache_exist(zram, index))
			goto next;

		attempted++;
		old = zram_get_obj_size(zram, index);
		err = recompress_slot(zram, index, page, &left, 0, prio, prio + 1);
		if (!err && zram_get_priority(zram, index) == prio) {
			zram->table[index].ac_time = accessed;
			done++;
			saved += old - zram_get_obj_size(zram, index);
		}
next:
		zram_slot_unlock(zram, index);
		if (err)
			break;
	}
	atomic64_add(scanned, &auto_scanned);
	atomic64_add(attempted, &auto_attempted);
	atomic64_add(done, &auto_recompressed);
	atomic64_add(saved, &auto_saved_bytes);
}

static void zram_auto_work(struct work_struct *work)
{
	struct zram *zram;
	struct page *page;

	if (!mutex_trylock(&zram_index_mutex))
		goto again;
	zram = idr_find(&zram_index_idr, 0);
	if (!zram || !down_write_trylock(&zram->init_lock))
		goto defer;
	if (!init_done(zram) || !zram_auto_create(zram)) {
		up_write(&zram->init_lock);
		goto defer;
	}
	downgrade_write(&zram->init_lock);
	if (atomic_xchg(&zram->pp_in_progress, 1)) {
		up_read(&zram->init_lock);
		goto defer;
	}

	page = alloc_page(GFP_KERNEL | __GFP_NORETRY | __GFP_NOWARN);
	if (page) {
		zram_auto_scan(zram, page);
		__free_page(page);
	}
	atomic_set(&zram->pp_in_progress, 0);
	up_read(&zram->init_lock);
	goto unlock;
defer:
	atomic64_inc(&auto_external_deferred);
unlock:
	mutex_unlock(&zram_index_mutex);
again:
	if (READ_ONCE(auto_recompress))
		queue_delayed_work(system_freezable_power_efficient_wq, &auto_work,
			READ_ONCE(auto_recompress_interval_secs) * HZ);
}

static int zram_auto_timing_set(const char *val, const struct kernel_param *kp)
{
	unsigned int seconds;
	int ret = kstrtouint(val, 0, &seconds);

	if (ret)
		return ret;
	if (seconds < 10 || seconds > 86400)
		return -ERANGE;
	WRITE_ONCE(*(unsigned int *)kp->arg, seconds);
	return 0;
}

static const struct kernel_param_ops auto_timing_ops = {
	.set = zram_auto_timing_set,
	.get = param_get_uint,
};
module_param_cb(auto_recompress_cold_age_secs, &auto_timing_ops,
		&auto_recompress_cold_age_secs, 0600);
module_param_cb(auto_recompress_interval_secs, &auto_timing_ops,
		&auto_recompress_interval_secs, 0600);

static int zram_auto_set(const char *val, const struct kernel_param *kp)
{
	bool on;
	int err = kstrtobool(val, &on);

	if (err)
		return err;
	mutex_lock(&auto_control_lock);
	WRITE_ONCE(auto_recompress, on);
	if (auto_ready) {
		if (on)
			queue_delayed_work(system_freezable_power_efficient_wq, &auto_work, 0);
		else
			cancel_delayed_work_sync(&auto_work);
	}
	mutex_unlock(&auto_control_lock);
	return 0;
}

static const struct kernel_param_ops auto_enable_ops = {
	.set = zram_auto_set,
	.get = param_get_bool,
};
module_param_cb(auto_recompress, &auto_enable_ops, &auto_recompress, 0600);

static void zram_auto_start(void)
{
	mutex_lock(&auto_control_lock);
	auto_ready = true;
	if (auto_recompress)
		queue_delayed_work(system_freezable_power_efficient_wq, &auto_work, 0);
	mutex_unlock(&auto_control_lock);
}

static ssize_t auto_recompress_show(struct device *dev,
				    struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%u\n", !dev_to_zram(dev)->disk->first_minor &&
			  READ_ONCE(auto_recompress));
}

static ssize_t auto_recompress_store(struct device *dev, struct device_attribute *attr,
				     const char *buf, size_t len)
{
	int err;

	if (dev_to_zram(dev)->disk->first_minor)
		return -EOPNOTSUPP;
	err = zram_auto_set(buf, NULL);
	return err ? err : len;
}
static DEVICE_ATTR_RW(auto_recompress);

static ssize_t auto_recompress_stat_show(struct device *dev,
					struct device_attribute *attr, char *buf)
{
	struct zram *zram = dev_to_zram(dev);
	bool ready;

	if (zram->disk->first_minor)
		return -EOPNOTSUPP;
	down_read(&zram->init_lock);
	ready = init_done(zram) && zram->comps[ZRAM_SECONDARY_COMP] &&
		!strcmp(zram->comp_algs[ZRAM_SECONDARY_COMP], "zstd");
	up_read(&zram->init_lock);
	return sysfs_emit(buf, "ready=%u scanned=%lld attempted=%lld recompressed=%lld saved_bytes=%lld external_deferred=%lld\n", ready,
			  atomic64_read(&auto_scanned), atomic64_read(&auto_attempted),
			  atomic64_read(&auto_recompressed), atomic64_read(&auto_saved_bytes),
			  atomic64_read(&auto_external_deferred));
}
static DEVICE_ATTR_RO(auto_recompress_stat);
