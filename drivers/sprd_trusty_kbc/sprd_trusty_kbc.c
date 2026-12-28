// SPDX-License-Identifier: GPL-2.0
/*
 * Minimal Unisoc Trusty Virtio/TIPC + KernelBootCP (KBC) bridge for mainline Linux.
 *
 * On stock Unisoc UMS9230 (T606) devices running stock sml_a + trustos_a (TEE v2.1.1),
 * the 5 APB register bits controlling PMSYS (AON_APB+0x008c[0]) and LTE modem
 * (PMU_APB+0x0330[25], 0x0818[1], 0x0b98[11], AON_APB+0x0174[10]) are protected by
 * hardware bit-level APB firewalls (REG_FW_AON_APB / REG_FW_AON_PMU).
 *
 * This driver communicates with the official Trusty TA "com.android.trusty.kernelbootcp"
 * over Trusty virtio/TIPC v1 to:
 *   1) Unlock CP DDR firewall (KERNEL_BOOTCP_UNLOCK_DDR, cmd=2)
 *   2) Verify OEM AVB2-signed firmware images in DDR and release CP reset
 *      (KERNEL_BOOTCP_VERIFY_ALL, cmd=0)
 *
 * Critical PM QoS guard:
 *   Trusty's kbc_start_cp() sleeps 50ms (1x for PMSYS, 4x for MODEM) using ARM Secure
 *   Physical Timer CNTPS (PPI 29). Neither SML nor TrustOS saves/restores CNTPS across
 *   PSCI CPU_SUSPEND (cpu-pd-lit, exit latency 1500us); stock Android relies on
 *   trusty-pm.ko vetoing CPU_SUSPEND via SMC 0xbc00000c (timer_is_empty).
 *   We hold cpu_latency_qos_add_request(&qos, 100) across every KBC transaction (and
 *   until SMC 0xbc00000c reports empty on all CPUs), allowing WFI (1us) while blocking
 *   cpu-pd-lit (1500us).
 */

#include <linux/arm-smccc.h>
#include <linux/cpumask.h>
#include <linux/delay.h>
#include <linux/gfp.h>
#include <linux/io.h>
#include <linux/kobject.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/pm_qos.h>
#include <linux/slab.h>
#include <linux/sysfs.h>
#include <linux/virtio_ring.h>
#include <linux/workqueue.h>
#include <asm/byteorder.h>
#include <asm/pgtable.h>
#include <asm/sysreg.h>

#include "sprd_trusty_kbc.h"

#define SMC_FC_TIMER_IS_EMPTY		0xbc00000c
#define SMC_SC_RESTART_LAST		0x3c000000
#define SMC_SC_NOP			0x3c000003
#define SMC_SC_SHARED_LOG_VERSION	0x33000000
#define SMC_SC_SHARED_LOG_ADD		0x33000001
#define SMC_SC_SHARED_LOG_RM		0x33000002
#define SMC_SC_VIRTIO_GET_DESCR		0x32000014
#define SMC_SC_VIRTIO_START		0x32000015
#define SMC_SC_VIRTIO_STOP		0x32000016
#define SMC_SC_VDEV_KICK_VQ		0x32000018

#define SM_ERR_INTERRUPTED		-3
#define SM_ERR_CPU_IDLE			-13
#define SM_ERR_NOP_INTERRUPTED		-14
#define SM_ERR_NOP_DONE			-15

#define TIPC_CTRL_ADDR			53
#define TIPC_LOCAL_ADDR			1000
#define TIPC_CTRL_MSGTYPE_GO_ONLINE	1
#define TIPC_CTRL_MSGTYPE_CONN_REQ	3
#define TIPC_CTRL_MSGTYPE_CONN_RSP	4

#define KBC_CMD_VERIFY_ALL		0
#define KBC_CMD_UNLOCK_DDR		2

#define VRING_NUM			64
#define RX_BUF_COUNT			16
#define BUF_SIZE			4096
#define AVB0_MAGIC			0x30425641U /* "AVB0" little-endian */

struct log_rb {
	u32 alloc;
	u32 put;
	u32 sz;
	char data[];
};

struct fw_rsc_hdr_vdev {
	u32 type;
	u32 id;
	u32 notifyid;
	u32 dfeatures;
	u32 gfeatures;
	u32 config_len;
	u8 status;
	u8 num_of_vrings;
	u8 reserved[2];
} __packed;

struct fw_rsc_vring_trusty {
	u32 da;
	u32 align;
	u32 num;
	u32 notifyid;
	u32 pa_hi;
} __packed;

struct tipc_msg_hdr {
	u32 src;
	u32 dst;
	u32 reserved;
	u16 len;
	u16 flags;
} __packed;

struct tipc_ctrl_hdr {
	u32 type;
	u32 body_len;
} __packed;

struct tipc_conn_rsp {
	u32 target;
	u32 status;
	u32 remote;
	u32 max_msg_size;
	u32 max_msg_cnt;
} __packed;

/* OEM AVB2 footers from HOTWAV Note 13 Pro stock partitions (slot a/b identical) */
static const u8 footer_l_modem[64] = {
	0x41, 0x56, 0x42, 0x66, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0xe3, 0x9d, 0x18, 0x00, 0x00, 0x00, 0x00, 0x00, 0xe3, 0xa0, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x08, 0x40, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
};
static const u8 footer_l_gdsp[64] = {
	0x41, 0x56, 0x42, 0x66, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x24, 0xe0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x24, 0xe0, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x08, 0x40, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
};
static const u8 footer_l_ldsp[64] = {
	0x41, 0x56, 0x42, 0x66, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x30, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x30, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x08, 0x40, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
};
static const u8 footer_pm_sys[64] = {
	0x41, 0x56, 0x42, 0x66, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x09, 0xbc, 0xf0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x09, 0xc0, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x08, 0x40, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
};

struct sprd_kbc_ctx {
	struct mutex lock;
	/* shared log */
	struct page *log_pages;
	u64 *log_pfn_list;
	u32 log_get;
	bool log_registered;
	/* virtio */
	struct page *descr_page;
	int descr_sz;
	struct page *rx_vr_pages;
	struct page *tx_vr_pages;
	struct vring rx_vr;
	struct vring tx_vr;
	u16 rx_last_used;
	u16 tx_last_used;
	u16 tx_next_desc;
	void *rx_bufs[RX_BUF_COUNT];
	void *tx_buf;
	bool virtio_started;
	/* TIPC channel */
	u32 kbc_remote_addr;
	bool kbc_connected;
	bool ddr_unlocked;
	struct kobject *kobj;
};

/*
 * Trusty's vqueue_destroy() does not reset last_avail_idx across VIRTIO_STOP/START.
 * Default to 0 for normal fresh boot; override only if reloading without rebooting.
 */
static int tx_init_idx;
module_param(tx_init_idx, int, 0444);
MODULE_PARM_DESC(tx_init_idx, "Initial TX vring avail idx (0 on fresh boot)");

static int rx_init_idx;
module_param(rx_init_idx, int, 0444);
MODULE_PARM_DESC(rx_init_idx, "Initial RX vring avail idx (0 on fresh boot)");

static struct sprd_kbc_ctx *g_ctx;

static s32 trusty_smc32(u32 smcnr, u32 a0, u32 a1, u32 a2)
{
	struct arm_smccc_res res;

	arm_smccc_smc(smcnr, a0, a1, a2, 0, 0, 0, 0, &res);
	return (s32)res.a0;
}

static bool trusty_cpu_timer_empty(int cpu)
{
	return trusty_smc32(SMC_FC_TIMER_IS_EMPTY, cpu, 0, 0) != 0;
}

static void dcache_civac_range(void *va, size_t sz)
{
	unsigned long addr = (unsigned long)va & ~63UL;
	unsigned long end = (unsigned long)va + sz;

	dsb(sy);
	for (; addr < end; addr += 64)
		asm volatile("dc civac, %0" :: "r"(addr) : "memory");
	dsb(sy);
}

static void trusty_dump_log(struct sprd_kbc_ctx *ctx)
{
	struct log_rb *rb;
	u32 put, sz, pos;
	char line[256];
	int idx = 0;

	if (!ctx || !ctx->log_registered)
		return;

	rb = page_address(ctx->log_pages);
	dcache_civac_range(rb, 4 * PAGE_SIZE);
	rmb();
	put = rb->put;
	sz = rb->sz;
	if (!sz || sz > 16384 || put == ctx->log_get)
		return;

	if (put - ctx->log_get > sz)
		ctx->log_get = put - sz;

	for (pos = ctx->log_get; pos != put; pos++) {
		char c = rb->data[pos % sz];

		if (c == '\n' || idx >= 250) {
			line[idx] = '\0';
			if (idx > 0)
				pr_info("trusty: %s\n", line);
			idx = 0;
		} else if (c >= 0x20 && c < 0x7f) {
			line[idx++] = c;
		}
	}
	if (idx > 0) {
		line[idx] = '\0';
		pr_info("trusty: %s\n", line);
	}
	ctx->log_get = put;
}

static s32 trusty_std_call32(struct sprd_kbc_ctx *ctx, u32 smcnr, u32 a0, u32 a1, u32 a2)
{
	s32 ret;
	int tries = 0;

	ret = trusty_smc32(smcnr, a0, a1, a2);
	while (ret == SM_ERR_INTERRUPTED || ret == SM_ERR_CPU_IDLE) {
		if (ret == SM_ERR_CPU_IDLE)
			usleep_range(100, 500);
		ret = trusty_smc32(SMC_SC_RESTART_LAST, 0, 0, 0);
		if (++tries > 5000) {
			pr_err("sprd_kbc: smc 0x%x timeout (ret=%d)\n", smcnr, ret);
			break;
		}
	}
	trusty_dump_log(ctx);
	return ret;
}

static u64 encode_page_info(struct page *page, pgprot_t pgprot)
{
	u64 mair = read_sysreg(mair_el1);
	u64 prot = pgprot_val(pgprot);
	u64 attr = (mair >> ((prot & PTE_ATTRINDX_MASK) * 2)) & 0xffULL;
	u64 pa = page_to_phys(page);
	u64 info = (pa | prot) & 0x0000ffffffffffffULL;

	info |= (attr << 48);
	return info;
}

static s32 trusty_call32_mem_buf(struct sprd_kbc_ctx *ctx, u32 smcnr,
				 struct page *page, u32 size, pgprot_t pgprot)
{
	u64 info = encode_page_info(page, pgprot);

	return trusty_std_call32(ctx, smcnr, (u32)info, (u32)(info >> 32), size);
}

static long trusty_nop_on_cpu(void *arg)
{
	struct sprd_kbc_ctx *ctx = arg;
	int i;
	long any = 0;

	for (i = 0; i < 64; i++) {
		s32 ret = trusty_std_call32(ctx, SMC_SC_NOP, 0, 0, 0);

		if (ret == SM_ERR_NOP_DONE || ret == 0)
			break;
		any = 1;
		if (ret != SM_ERR_NOP_INTERRUPTED && ret != 1) {
			pr_warn("sprd_kbc: SMC_SC_NOP unexpected ret=%d\n", ret);
			break;
		}
	}
	return any;
}

static void trusty_pump_nop(struct sprd_kbc_ctx *ctx, int rounds)
{
	int r, cpu;

	for (r = 0; r < rounds; r++) {
		long progressed = 0;

		for_each_online_cpu(cpu)
			progressed |= work_on_cpu(cpu, trusty_nop_on_cpu, ctx);
		if (!progressed)
			break;
	}
}

static void rx_requeue(struct sprd_kbc_ctx *ctx, u16 desc_idx)
{
	struct vring *vr = &ctx->rx_vr;
	u16 avail_idx = vr->avail->idx;

	vr->desc[desc_idx].addr = virt_to_phys(ctx->rx_bufs[desc_idx]);
	vr->desc[desc_idx].len = BUF_SIZE;
	vr->desc[desc_idx].flags = VRING_DESC_F_WRITE;
	vr->desc[desc_idx].next = 0;
	vr->avail->ring[avail_idx % VRING_NUM] = desc_idx;
	mb();
	vr->avail->idx = avail_idx + 1;
	dcache_civac_range(ctx->rx_bufs[desc_idx], BUF_SIZE);
	dcache_civac_range(page_address(ctx->rx_vr_pages), 2 * PAGE_SIZE);
}

static int tx_send_raw(struct sprd_kbc_ctx *ctx, const void *data, size_t len)
{
	struct vring *vr = &ctx->tx_vr;
	u16 idx = ctx->tx_next_desc % VRING_NUM;
	u16 avail_idx = vr->avail->idx;
	s32 ret;

	if (len > BUF_SIZE)
		return -EMSGSIZE;

	memcpy(ctx->tx_buf, data, len);
	vr->desc[idx].addr = virt_to_phys(ctx->tx_buf);
	vr->desc[idx].len = len;
	vr->desc[idx].flags = 0;
	vr->desc[idx].next = 0;
	vr->avail->ring[avail_idx % VRING_NUM] = idx;
	mb();
	vr->avail->idx = avail_idx + 1;
	ctx->tx_next_desc++;
	dcache_civac_range(ctx->tx_buf, BUF_SIZE);
	dcache_civac_range(page_address(ctx->tx_vr_pages), 2 * PAGE_SIZE);

	ret = trusty_std_call32(ctx, SMC_SC_VDEV_KICK_VQ, 0, 2, 0);
	dcache_civac_range(page_address(ctx->tx_vr_pages), 2 * PAGE_SIZE);
	dcache_civac_range(page_address(ctx->rx_vr_pages), 2 * PAGE_SIZE);
	pr_info("sprd_kbc: KICK TX(0,2) ret=%d tx_avail=%u tx_used=%u rx_used=%u\n",
		ret, ctx->tx_vr.avail->idx, ctx->tx_vr.used->idx, ctx->rx_vr.used->idx);
	trusty_pump_nop(ctx, 4);
	dcache_civac_range(page_address(ctx->tx_vr_pages), 2 * PAGE_SIZE);
	dcache_civac_range(page_address(ctx->rx_vr_pages), 2 * PAGE_SIZE);
	ctx->tx_last_used = ctx->tx_vr.used->idx;
	return 0;
}

static int rx_wait_msg(struct sprd_kbc_ctx *ctx, void *out, size_t out_max,
		       struct tipc_msg_hdr *out_hdr, int timeout_ms)
{
	struct vring *vr = &ctx->rx_vr;
	int elapsed = 0;

	while (elapsed < timeout_ms) {
		dcache_civac_range(page_address(ctx->rx_vr_pages), 2 * PAGE_SIZE);
		rmb();
		if (vr->used->idx != ctx->rx_last_used) {
			u16 slot = ctx->rx_last_used % VRING_NUM;
			u32 desc_id = vr->used->ring[slot].id;
			u32 used_len = vr->used->ring[slot].len;
			u8 *buf = ctx->rx_bufs[desc_id];
			struct tipc_msg_hdr *hdr;
			int copy_len;

			dcache_civac_range(buf, BUF_SIZE);
			hdr = (struct tipc_msg_hdr *)buf;

			ctx->rx_last_used++;
			if (used_len < sizeof(*hdr)) {
				rx_requeue(ctx, desc_id);
				continue;
			}
			if (out_hdr)
				*out_hdr = *hdr;
			copy_len = min_t(int, hdr->len, out_max);
			if (out && copy_len > 0)
				memcpy(out, buf + sizeof(*hdr), copy_len);
			rx_requeue(ctx, desc_id);
			trusty_std_call32(ctx, SMC_SC_VDEV_KICK_VQ, 0, 1, 0);
			return hdr->len;
		}
		trusty_pump_nop(ctx, 1);
		msleep(10);
		elapsed += 10;
	}
	return -ETIMEDOUT;
}

static int tipc_connect_kbc(struct sprd_kbc_ctx *ctx)
{
	u8 req[sizeof(struct tipc_msg_hdr) + sizeof(struct tipc_ctrl_hdr) + 256];
	struct tipc_msg_hdr *hdr = (struct tipc_msg_hdr *)req;
	struct tipc_ctrl_hdr *ctrl = (struct tipc_ctrl_hdr *)(hdr + 1);
	char *name = (char *)(ctrl + 1);
	u8 rsp_buf[64];
	struct tipc_msg_hdr rx_hdr;
	int ret, len, tries;

	memset(req, 0, sizeof(req));
	hdr->src = TIPC_LOCAL_ADDR;
	hdr->dst = TIPC_CTRL_ADDR;
	hdr->len = sizeof(*ctrl) + 256;
	ctrl->type = TIPC_CTRL_MSGTYPE_CONN_REQ;
	ctrl->body_len = 256;
	strscpy(name, "com.android.trusty.kernelbootcp", 256);

	ret = tx_send_raw(ctx, req, sizeof(req));
	if (ret < 0)
		return ret;

	for (tries = 0; tries < 8; tries++) {
		len = rx_wait_msg(ctx, rsp_buf, sizeof(rsp_buf), &rx_hdr, 1000);
		if (len < 0) {
			pr_err("sprd_kbc: CONN_RSP timeout (%d)\n", len);
			return len;
		}
		if (len >= sizeof(struct tipc_ctrl_hdr)) {
			struct tipc_ctrl_hdr *rctrl = (struct tipc_ctrl_hdr *)rsp_buf;

			if (rctrl->type == TIPC_CTRL_MSGTYPE_GO_ONLINE) {
				pr_info("sprd_kbc: got TIPC GO_ONLINE\n");
				continue;
			}
			if (rctrl->type == TIPC_CTRL_MSGTYPE_CONN_RSP &&
			    len >= sizeof(struct tipc_ctrl_hdr) + sizeof(struct tipc_conn_rsp)) {
				struct tipc_conn_rsp *crsp = (struct tipc_conn_rsp *)(rctrl + 1);

				pr_info("sprd_kbc: connected to kernelbootcp remote=%u status=%u\n",
					crsp->remote, crsp->status);
				if (crsp->status == 0) {
					ctx->kbc_remote_addr = crsp->remote;
					ctx->kbc_connected = true;
					return 0;
				}
				return -ECONNREFUSED;
			}
		}
	}
	return -EPROTO;
}

/*
 * Mandatory pre-flight check: verify every non-empty image has "AVB0" at
 * addr + vbmeta_offset in DDR before invoking Trusty (a mismatch causes
 * Trusty to panic with brk #0).
 */
static int kbc_preflight_check_avb0(const struct kbc_verify_table *table)
{
	int i;

	for (i = 0; i < 4; i++) {
		const struct kbc_img_info *img = &table->img[i];
		u64 vb_off;
		u32 magic;
		void *p;

		if (!img->len)
			continue;
		if (memcmp(img->footer, "AVBf", 4) != 0) {
			pr_err("sprd_kbc: img[%d] (%s) missing AVBf footer\n",
			       i, img->part_name);
			return -EINVAL;
		}
		vb_off = be64_to_cpup((const __be64 *)(img->footer + 20));
		p = memremap(img->addr + vb_off, 4, MEMREMAP_WC);
		if (!p) {
			pr_err("sprd_kbc: img[%d] (%s) failed to map 0x%llx\n",
			       i, img->part_name, img->addr + vb_off);
			return -ENOMEM;
		}
		magic = *(const u32 *)p;
		memunmap(p);
		if (magic != AVB0_MAGIC) {
			pr_err("sprd_kbc: img[%d] (%s) at 0x%llx+0x%llx has 0x%08x != AVB0; aborting!\n",
			       i, img->part_name, img->addr, vb_off, magic);
			return -EINVAL;
		}
	}
	return 0;
}

static int kbc_send_cmd_locked(struct sprd_kbc_ctx *ctx, u32 cmd,
			       const struct kbc_verify_table *table)
{
	u8 msg[sizeof(struct tipc_msg_hdr) + 4 + sizeof(struct kbc_verify_table)];
	struct tipc_msg_hdr *hdr = (struct tipc_msg_hdr *)msg;
	u32 *pcmd = (u32 *)(hdr + 1);
	struct kbc_verify_table *ptbl = (struct kbc_verify_table *)(pcmd + 1);
	u32 rsp[4] = {0};
	struct tipc_msg_hdr rx_hdr;
	struct pm_qos_request qos;
	int ret, len;

	if (cmd == KBC_CMD_VERIFY_ALL) {
		ret = kbc_preflight_check_avb0(table);
		if (ret < 0)
			return ret;
	}

	/*
	 * Block PSCI CPU_SUSPEND (cpu-pd-lit, latency=1500us) while allowing WFI (1us),
	 * so Trusty's 50ms CNTPS timers inside kbc_start_cp() are never wiped.
	 */
	memset(&qos, 0, sizeof(qos));
	cpu_latency_qos_add_request(&qos, 100);

	if (!ctx->kbc_connected) {
		ret = tipc_connect_kbc(ctx);
		if (ret < 0)
			goto out_qos;
	}

	memset(msg, 0, sizeof(msg));
	hdr->src = TIPC_LOCAL_ADDR;
	hdr->dst = ctx->kbc_remote_addr;
	hdr->len = 4 + sizeof(*table);
	*pcmd = cmd;
	memcpy(ptbl, table, sizeof(*table));

	pr_info("sprd_kbc: sending cmd=%u flag=0x%x to remote=%u\n",
		cmd, table->flag, ctx->kbc_remote_addr);
	ret = tx_send_raw(ctx, msg, sizeof(msg));
	if (ret < 0)
		goto out_qos;

	len = rx_wait_msg(ctx, rsp, sizeof(rsp), &rx_hdr, 10000);
	if (len < 0) {
		pr_err("sprd_kbc: cmd=%u reply timeout (%d)\n", cmd, len);
		ret = len;
		goto out_qos;
	}
	pr_info("sprd_kbc: cmd=%u reply len=%d rsp[0]=0x%x rsp[1]=%d\n",
		cmd, len, rsp[0], (s32)rsp[1]);
	if (len >= 8 && (s32)rsp[1] < 0) {
		ret = (s32)rsp[1];
		goto out_qos;
	}
	ret = 0;

out_qos:
	cpu_latency_qos_remove_request(&qos);
	return ret;
}

int sprd_kbc_unlock_ddr(u32 flag)
{
	struct kbc_verify_table tbl;
	int ret;

	if (!g_ctx)
		return -ENODEV;

	memset(&tbl, 0, sizeof(tbl));
	tbl.flag = flag;

	mutex_lock(&g_ctx->lock);
	ret = kbc_send_cmd_locked(g_ctx, KBC_CMD_UNLOCK_DDR, &tbl);
	if (ret == 0)
		g_ctx->ddr_unlocked = true;
	mutex_unlock(&g_ctx->lock);
	return ret;
}
EXPORT_SYMBOL_GPL(sprd_kbc_unlock_ddr);

int sprd_kbc_verify_and_start(const struct kbc_verify_table *table)
{
	int ret;

	if (!g_ctx || !table)
		return -EINVAL;

	mutex_lock(&g_ctx->lock);
	if (!g_ctx->ddr_unlocked) {
		struct kbc_verify_table utbl;

		memset(&utbl, 0, sizeof(utbl));
		ret = kbc_send_cmd_locked(g_ctx, KBC_CMD_UNLOCK_DDR, &utbl);
		if (ret < 0) {
			mutex_unlock(&g_ctx->lock);
			return ret;
		}
		g_ctx->ddr_unlocked = true;
	}
	ret = kbc_send_cmd_locked(g_ctx, KBC_CMD_VERIFY_ALL, table);
	mutex_unlock(&g_ctx->lock);
	return ret;
}
EXPORT_SYMBOL_GPL(sprd_kbc_verify_and_start);

int sprd_kbc_start_pmsys(void)
{
	struct kbc_verify_table tbl;

	memset(&tbl, 0, sizeof(tbl));
	tbl.img[0].addr = 0x88040000ULL;
	tbl.img[0].len = 0x9c840;
	tbl.img[0].maplen = 0x9d000;
	memcpy(tbl.img[0].footer, footer_pm_sys, 64);
	strscpy(tbl.img[0].part_name, "pm_sys", sizeof(tbl.img[0].part_name));
	tbl.flag = KBC_FLAG_PMSYS;
	return sprd_kbc_verify_and_start(&tbl);
}
EXPORT_SYMBOL_GPL(sprd_kbc_start_pmsys);

int sprd_kbc_start_modem(void)
{
	struct kbc_verify_table tbl;

	memset(&tbl, 0, sizeof(tbl));
	/* 0: l_modem */
	tbl.img[0].addr = 0x8b000000ULL;
	tbl.img[0].len = 0xe3a840;
	tbl.img[0].maplen = 0xe3b000;
	memcpy(tbl.img[0].footer, footer_l_modem, 64);
	strscpy(tbl.img[0].part_name, "l_modem", sizeof(tbl.img[0].part_name));
	/* 1: l_gdsp */
	tbl.img[1].addr = 0x89620000ULL;
	tbl.img[1].len = 0x24e840;
	tbl.img[1].maplen = 0x24f000;
	memcpy(tbl.img[1].footer, footer_l_gdsp, 64);
	strscpy(tbl.img[1].part_name, "l_gdsp", sizeof(tbl.img[1].part_name));
	/* 2: l_ldsp */
	tbl.img[2].addr = 0x89aa8000ULL;
	tbl.img[2].len = 0x300840;
	tbl.img[2].maplen = 0x301000;
	memcpy(tbl.img[2].footer, footer_l_ldsp, 64);
	strscpy(tbl.img[2].part_name, "l_ldsp", sizeof(tbl.img[2].part_name));
	tbl.flag = KBC_FLAG_MODEM;
	return sprd_kbc_verify_and_start(&tbl);
}
EXPORT_SYMBOL_GPL(sprd_kbc_start_modem);

static ssize_t action_store(struct kobject *kobj, struct kobj_attribute *attr,
			    const char *buf, size_t count)
{
	int ret = 0;

	if (sysfs_streq(buf, "unlock0"))
		ret = sprd_kbc_unlock_ddr(0);
	else if (sysfs_streq(buf, "unlock_pmsys"))
		ret = sprd_kbc_unlock_ddr(KBC_FLAG_PMSYS);
	else if (sysfs_streq(buf, "unlock_modem"))
		ret = sprd_kbc_unlock_ddr(KBC_FLAG_MODEM);
	else if (sysfs_streq(buf, "start_pmsys"))
		ret = sprd_kbc_start_pmsys();
	else if (sysfs_streq(buf, "start_modem"))
		ret = sprd_kbc_start_modem();
	else
		return -EINVAL;

	pr_info("sprd_kbc: action done, ret=%d\n", ret);
	return ret < 0 ? ret : count;
}

static ssize_t status_show(struct kobject *kobj, struct kobj_attribute *attr,
			   char *buf)
{
	int cpu, len = 0;

	if (!g_ctx)
		return sysfs_emit(buf, "uninitialized\n");

	len += sysfs_emit_at(buf, len,
			     "connected=%d remote=%u ddr_unlocked=%d tx=%u/%u rx=%u/%u\n",
			     g_ctx->kbc_connected, g_ctx->kbc_remote_addr,
			     g_ctx->ddr_unlocked,
			     g_ctx->tx_vr.avail->idx, g_ctx->tx_vr.used->idx,
			     g_ctx->rx_vr.avail->idx, g_ctx->rx_vr.used->idx);
	len += sysfs_emit_at(buf, len, "timer_empty:");
	for_each_online_cpu(cpu)
		len += sysfs_emit_at(buf, len, " cpu%d=%d", cpu,
				     trusty_cpu_timer_empty(cpu));
	len += sysfs_emit_at(buf, len, "\n");
	return len;
}

static struct kobj_attribute action_attr = __ATTR_WO(action);
static struct kobj_attribute status_attr = __ATTR_RO(status);

static int __init sprd_kbc_init(void)
{
	struct sprd_kbc_ctx *ctx;
	u8 *descr;
	u32 vdev_off;
	struct fw_rsc_hdr_vdev *vdev;
	struct fw_rsc_vring_trusty *vr_rsc;
	phys_addr_t rx_pa, tx_pa;
	struct pm_qos_request qos;
	s32 ret;
	int i;

	ctx = kzalloc(sizeof(*ctx), GFP_KERNEL);
	if (!ctx)
		return -ENOMEM;
	mutex_init(&ctx->lock);

	memset(&qos, 0, sizeof(qos));
	cpu_latency_qos_add_request(&qos, 100);

	/* 1. Register Trusty shared log */
	if (trusty_std_call32(ctx, SMC_SC_SHARED_LOG_VERSION, 1, 0, 0) == 1) {
		ctx->log_pages = alloc_pages(GFP_KERNEL | __GFP_ZERO, 2);
		ctx->log_pfn_list = (u64 *)__get_free_page(GFP_KERNEL | __GFP_ZERO);
		if (ctx->log_pages && ctx->log_pfn_list) {
			phys_addr_t pfn_pa = virt_to_phys(ctx->log_pfn_list);

			for (i = 0; i < 4; i++)
				ctx->log_pfn_list[i] = page_to_pfn(ctx->log_pages + i);
			ret = trusty_std_call32(ctx, SMC_SC_SHARED_LOG_ADD,
						lower_32_bits(pfn_pa),
						upper_32_bits(pfn_pa), 4);
			if (ret == 0) {
				ctx->log_registered = true;
				trusty_dump_log(ctx);
			}
		}
	}

	/* 2. Get Trusty virtio resource table */
	ctx->descr_page = alloc_page(GFP_KERNEL | __GFP_ZERO);
	if (!ctx->descr_page) {
		ret = -ENOMEM;
		goto err;
	}
	ret = trusty_call32_mem_buf(ctx, SMC_SC_VIRTIO_GET_DESCR,
				    ctx->descr_page, PAGE_SIZE, PAGE_KERNEL);
	if (ret <= 0) {
		pr_err("sprd_kbc: VIRTIO_GET_DESCR failed: %d\n", ret);
		ret = -ENODEV;
		goto err;
	}
	ctx->descr_sz = ret;
	descr = page_address(ctx->descr_page);
	vdev_off = *(u32 *)(descr + 16);
	vdev = (struct fw_rsc_hdr_vdev *)(descr + vdev_off);
	vr_rsc = (struct fw_rsc_vring_trusty *)(vdev + 1);
	pr_info("sprd_kbc: vdev id=%u notifyid=%u vrings=%u vr0(num=%u nid=%u) vr1(num=%u nid=%u)\n",
		vdev->id, vdev->notifyid, vdev->num_of_vrings,
		vr_rsc[0].num, vr_rsc[0].notifyid, vr_rsc[1].num, vr_rsc[1].notifyid);

	/* 3. Allocate RX and TX vrings (2 pages each for num=64, align=4096) */
	ctx->rx_vr_pages = alloc_pages(GFP_KERNEL | __GFP_ZERO, 1);
	ctx->tx_vr_pages = alloc_pages(GFP_KERNEL | __GFP_ZERO, 1);
	ctx->tx_buf = (void *)__get_free_page(GFP_KERNEL | __GFP_ZERO);
	if (!ctx->rx_vr_pages || !ctx->tx_vr_pages || !ctx->tx_buf) {
		ret = -ENOMEM;
		goto err;
	}
	vring_init(&ctx->rx_vr, VRING_NUM, page_address(ctx->rx_vr_pages), PAGE_SIZE);
	vring_init(&ctx->tx_vr, VRING_NUM, page_address(ctx->tx_vr_pages), PAGE_SIZE);

	ctx->tx_vr.avail->idx = tx_init_idx;
	ctx->tx_next_desc = tx_init_idx;
	ctx->rx_vr.avail->idx = rx_init_idx;
	for (i = 0; i < RX_BUF_COUNT; i++) {
		ctx->rx_bufs[i] = (void *)__get_free_page(GFP_KERNEL | __GFP_ZERO);
		if (!ctx->rx_bufs[i]) {
			ret = -ENOMEM;
			goto err;
		}
		rx_requeue(ctx, i);
	}

	rx_pa = page_to_phys(ctx->rx_vr_pages);
	tx_pa = page_to_phys(ctx->tx_vr_pages);
	vr_rsc[0].da = lower_32_bits(rx_pa);
	vr_rsc[0].pa_hi = upper_32_bits(rx_pa);
	vr_rsc[1].da = lower_32_bits(tx_pa);
	vr_rsc[1].pa_hi = upper_32_bits(tx_pa);
	vdev->status = 0x7; /* ACKNOWLEDGE | DRIVER | DRIVER_OK */
	mb();

	/* 4. Start Trusty virtio */
	ret = trusty_call32_mem_buf(ctx, SMC_SC_VIRTIO_START,
				    ctx->descr_page, ctx->descr_sz, PAGE_KERNEL);
	if (ret != 0) {
		pr_err("sprd_kbc: VIRTIO_START failed: %d\n", ret);
		ret = -EIO;
		goto err;
	}
	ctx->virtio_started = true;
	trusty_pump_nop(ctx, 4);

	/* 5. Expose /sys/kernel/sprd_kbc/{action,status} */
	ctx->kobj = kobject_create_and_add("sprd_kbc", kernel_kobj);
	if (ctx->kobj) {
		if (sysfs_create_file(ctx->kobj, &action_attr.attr))
			pr_warn("sprd_kbc: failed to create action sysfs\n");
		if (sysfs_create_file(ctx->kobj, &status_attr.attr))
			pr_warn("sprd_kbc: failed to create status sysfs\n");
	}

	g_ctx = ctx;
	cpu_latency_qos_remove_request(&qos);
	pr_info("sprd_kbc: initialized (tx_init_idx=%d rx_init_idx=%d)\n",
		tx_init_idx, rx_init_idx);
	return 0;

err:
	cpu_latency_qos_remove_request(&qos);
	if (ctx->virtio_started)
		trusty_call32_mem_buf(ctx, SMC_SC_VIRTIO_STOP,
				      ctx->descr_page, ctx->descr_sz, PAGE_KERNEL);
	for (i = 0; i < RX_BUF_COUNT; i++)
		if (ctx->rx_bufs[i])
			free_page((unsigned long)ctx->rx_bufs[i]);
	if (ctx->tx_buf)
		free_page((unsigned long)ctx->tx_buf);
	if (ctx->tx_vr_pages)
		__free_pages(ctx->tx_vr_pages, 1);
	if (ctx->rx_vr_pages)
		__free_pages(ctx->rx_vr_pages, 1);
	if (ctx->descr_page)
		__free_page(ctx->descr_page);
	if (ctx->log_registered) {
		phys_addr_t pfn_pa = virt_to_phys(ctx->log_pfn_list);

		trusty_std_call32(ctx, SMC_SC_SHARED_LOG_RM,
				  lower_32_bits(pfn_pa), upper_32_bits(pfn_pa), 0);
	}
	if (ctx->log_pfn_list)
		free_page((unsigned long)ctx->log_pfn_list);
	if (ctx->log_pages)
		__free_pages(ctx->log_pages, 2);
	kfree(ctx);
	return ret;
}

static void __exit sprd_kbc_exit(void)
{
	struct sprd_kbc_ctx *ctx = g_ctx;
	int i;

	if (!ctx)
		return;
	g_ctx = NULL;

	if (ctx->kobj) {
		sysfs_remove_file(ctx->kobj, &action_attr.attr);
		sysfs_remove_file(ctx->kobj, &status_attr.attr);
		kobject_put(ctx->kobj);
	}
	if (ctx->virtio_started)
		trusty_call32_mem_buf(ctx, SMC_SC_VIRTIO_STOP,
				      ctx->descr_page, ctx->descr_sz, PAGE_KERNEL);
	for (i = 0; i < RX_BUF_COUNT; i++)
		if (ctx->rx_bufs[i])
			free_page((unsigned long)ctx->rx_bufs[i]);
	if (ctx->tx_buf)
		free_page((unsigned long)ctx->tx_buf);
	if (ctx->tx_vr_pages)
		__free_pages(ctx->tx_vr_pages, 1);
	if (ctx->rx_vr_pages)
		__free_pages(ctx->rx_vr_pages, 1);
	if (ctx->descr_page)
		__free_page(ctx->descr_page);
	if (ctx->log_registered) {
		phys_addr_t pfn_pa = virt_to_phys(ctx->log_pfn_list);

		trusty_std_call32(ctx, SMC_SC_SHARED_LOG_RM,
				  lower_32_bits(pfn_pa), upper_32_bits(pfn_pa), 0);
	}
	if (ctx->log_pfn_list)
		free_page((unsigned long)ctx->log_pfn_list);
	if (ctx->log_pages)
		__free_pages(ctx->log_pages, 2);
	kfree(ctx);
}

module_init(sprd_kbc_init);
module_exit(sprd_kbc_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Unisoc Trusty KernelBootCP (KBC) bridge for UMS9230");
