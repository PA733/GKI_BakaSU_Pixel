// SPDX-License-Identifier: GPL-2.0-only
/*
 * Pixel's rust_binder.ko supplies a different binder_transaction event from
 * C Binder. Observe only that module's event with its declared callback ABI.
 * The driver publishes RUST_BINDER_LAYOUT before issuing any transactions.
 */
#include <linux/notifier.h>
#include <linux/tracepoint.h>
#include "rekernel_internal.h"
#include "../android/binder/rust_binder.h"
#include "../android/binder/rust_binder_events.h"

static void rekernel_rust_transaction(void *unused, bool reply,
				      rust_binder_transaction transaction,
				      struct task_struct *thread)
{
	struct task_struct *target;
	char msg[PACKET_SIZE];
	bool oneway;
	uid_t uid;
	int len;

	if (!rekernel_netlink_ready())
		return;

	/* A process can drop its task reference during deferred release. */
	rcu_read_lock();
	target = rust_binder_process_task(rust_binder_transaction_to_proc(transaction));
	if (!target || same_thread_group(current, target))
		goto out;
	uid = task_uid(target).val;
	if ((reply ? uid > MAX_SYSTEM_UID : uid <= MIN_USERAPP_UID) ||
	    !line_is_frozen(target))
		goto out;

	/* Rust's public event exposes code and flags but no interface token. */
	oneway = !reply && (rust_binder_transaction_flags(transaction) & TF_ONE_WAY);
	len = scnprintf(msg, sizeof(msg),
			"type=Binder,bindertype=%s,oneway=%d,from_pid=%d,from=%d,target_pid=%d,target=%d,rpc_name=%s,code=%d;",
			reply ? "reply" : "transaction", oneway, task_tgid_nr(current),
			current_uid().val, task_tgid_nr(target), uid,
			reply ? "SYNC_BINDER_REPLY" : oneway ? "" : "SYNC_BINDER",
			oneway ? (int)rust_binder_transaction_code(transaction) : -1);
	rcu_read_unlock();
	sendMessage(msg, len);
	return;
out:
	rcu_read_unlock();
}

static void rekernel_find_transaction(struct tracepoint *tp, struct module *mod, void *data)
{
	struct tracepoint **transaction = data;

	if (!strcmp(tp->name, "binder_transaction"))
		*transaction = tp;
}

/* The tracepoint notifier serializes module removal and probe registration. */
static int rekernel_rust_notify(struct notifier_block *nb, unsigned long event, void *data)
{
	struct module *mod = ((struct tp_module *)data)->mod;
	struct tracepoint *tp = NULL;
	int err;

	if (strcmp(mod->name, "rust_binder"))
		return NOTIFY_DONE;
	for_each_tracepoint_in_module(mod, rekernel_find_transaction, &tp);
	if (!tp) {
		pr_warn("Re-Kernel: missing rust_binder transaction tracepoint\n");
		return NOTIFY_DONE;
	}

	check_trace_callback_type_binder_transaction(rekernel_rust_transaction);
	if (event == MODULE_STATE_COMING) {
		err = tracepoint_probe_register(tp, rekernel_rust_transaction, NULL);
		if (err)
			pr_warn("Re-Kernel: rust_binder notification unavailable (%d)\n", err);
	} else if (event == MODULE_STATE_GOING) {
		if (!tracepoint_probe_unregister(tp, rekernel_rust_transaction, NULL))
			tracepoint_synchronize_unregister();
	}
	/* An optional listener must never prevent the stock module from loading. */
	return NOTIFY_OK;
}

static struct notifier_block rust_binder_notifier = {
	.notifier_call = rekernel_rust_notify,
};

int rekernel_register_rust_binder(void)
{
	return register_tracepoint_module_notifier(&rust_binder_notifier);
}

void rekernel_unregister_rust_binder(void)
{
	unregister_tracepoint_module_notifier(&rust_binder_notifier);
}
