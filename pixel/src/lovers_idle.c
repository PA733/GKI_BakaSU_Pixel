// SPDX-License-Identifier: GPL-2.0-only
/* Global CPU latency QoS request. -1 releases our request, 0 is a real limit. */
#include <linux/init.h>
#include <linux/moduleparam.h>
#include <linux/pm_qos.h>

static struct pm_qos_request request;
static int lovers_latency_limit_us = PM_QOS_DEFAULT_VALUE;
static bool ready;

static void apply_limit(int limit)
{
	if (cpu_latency_qos_request_active(&request)) {
		if (limit == PM_QOS_DEFAULT_VALUE)
			cpu_latency_qos_remove_request(&request);
		else
			cpu_latency_qos_update_request(&request, limit);
	} else if (limit != PM_QOS_DEFAULT_VALUE) {
		cpu_latency_qos_add_request(&request, limit);
	}
}

static int lovers_idle_limit_set(const char *value, const struct kernel_param *kp)
{
	int limit, ret = kstrtoint(value, 10, &limit);

	if (ret)
		return ret;
	if (limit < PM_QOS_DEFAULT_VALUE)
		return -ERANGE;
	if (ready)
		apply_limit(limit);
	lovers_latency_limit_us = limit;
	return 0;
}

static const struct kernel_param_ops limit_ops = {
	.set = lovers_idle_limit_set,
	.get = param_get_int,
};
module_param_cb(lovers_latency_limit_us, &limit_ops, &lovers_latency_limit_us, 0644);

static int __init lovers_idle_init(void)
{
	ready = true;
	apply_limit(lovers_latency_limit_us);
	return 0;
}
late_initcall(lovers_idle_init);
