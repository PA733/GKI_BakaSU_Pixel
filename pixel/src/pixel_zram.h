/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef _LINUX_PIXEL_ZRAM_H
#define _LINUX_PIXEL_ZRAM_H

#include <linux/types.h>

/* Published only after the corresponding initcall has succeeded. */
extern bool zs_builtin_ready;
extern bool zcomp_cpu_builtin_ready;
extern bool zram_gs_builtin_ready;
bool pixel_zram_builtin(const char *name);
unsigned long zram_meminfo_pages(void);

#endif /* _LINUX_PIXEL_ZRAM_H */
