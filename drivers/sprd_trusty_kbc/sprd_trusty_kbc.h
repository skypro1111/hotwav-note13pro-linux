/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _SPRD_TRUSTY_KBC_H
#define _SPRD_TRUSTY_KBC_H

#include <linux/types.h>

#define KBC_FLAG_PMSYS	BIT(0)
#define KBC_FLAG_MODEM	BIT(1)

struct kbc_img_info {
	u64 addr;
	u32 len;
	u32 maplen;
	u8 footer[64];
	char part_name[32];
} __packed;

struct kbc_verify_table {
	struct kbc_img_info img[4];
	u32 flag;
	u32 is_packed;
	u32 reserved[2];
} __packed;

int sprd_kbc_unlock_ddr(u32 flag);
int sprd_kbc_verify_and_start(const struct kbc_verify_table *table);
int sprd_kbc_start_pmsys(void);
int sprd_kbc_start_modem(void);

#endif /* _SPRD_TRUSTY_KBC_H */
