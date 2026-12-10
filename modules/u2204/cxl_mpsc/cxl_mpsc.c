// SPDX-License-Identifier: GPL-2.0
/*
 * cxl_mpsc: per-NUMA-node reserved-memory allocator for cacheable MPSC
 * receive rings (docs/cacheable_mpsc_plan.md phase 2).
 *
 * The gem5 run script (--host-mpsc) reserves the top of each NUMA node's
 * memory range via /reserved-memory children (compatible "gem5,cxl-mpsc",
 * no-map, numa-node-id). This driver exposes them through /dev/cxl_mpsc:
 *
 *   ioctl(CXL_MPSC_ALLOC {rank, core}) -> carve one 1MiB ring from the pool
 *       of the core's NUMA node (cpu_to_node), return its physical address
 *   mmap                               -> map that ring CACHEABLE into the
 *       caller. Plain remap_pfn_range with the default vm_page_prot; never
 *       io_remap_pfn_range/pgprot_noncached -- the whole point is that the
 *       receiver's poll loop hits its own cache.
 *   close                              -> ring returned to the pool
 *
 * The BTL registers the returned PA with the gem5 device itself (handshake
 * v2, magic 0xC0020000|rank); this driver never touches the device.
 */
#include <linux/bitmap.h>
#include <linux/fs.h>
#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/numa.h>
#include <linux/of.h>
#include <linux/of_address.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/topology.h>
#include <linux/uaccess.h>

#include "cxl_mpsc.h"

#define DEV_NAME "cxl_mpsc"
#define DEV_MODE ((umode_t)0666) /* all users RW, like gem5_bridge */

/* Per-rank MPSC ring size. Settable at modprobe (ring_bytes=...) so it can
 * match the BTL's btl_cxlbuf_mpsc_size and the device's mpsc_size for a given
 * run. Default = CXL_MPSC_CHUNK_SIZE (1MiB). Read-only after load; the pool
 * bitmap granularity and the mmap size cap both derive from it. */
static unsigned long ring_bytes = CXL_MPSC_CHUNK_SIZE;
module_param(ring_bytes, ulong, 0444);
MODULE_PARM_DESC(ring_bytes,
	"Per-rank MPSC ring size in bytes (default 1MiB); must match btl_cxlbuf_mpsc_size / device mpsc_size");
#define CHUNK_SIZE ring_bytes

struct cxl_mpsc_pool {
	phys_addr_t base;
	resource_size_t size;
	unsigned long *bitmap; /* one bit per CHUNK_SIZE ring */
	unsigned int nchunks;
	spinlock_t lock;
	bool present;
};

/* Indexed by Linux NUMA node id: the DTB's numa-node-id properties define
 * the kernel's node ids, and the run script stamps the SAME ids on the
 * gem5,cxl-mpsc children, so no extra mapping is needed. */
static struct cxl_mpsc_pool pools[MAX_NUMNODES];

/* One allocation per fd; the PA is stashed here between ioctl and mmap. */
struct cxl_mpsc_session {
	phys_addr_t pa; /* 0 = nothing allocated on this fd yet */
	int nid;
	unsigned int chunk;
};

static int cxl_mpsc_alloc_from(int nid, phys_addr_t *pa, unsigned int *chunk)
{
	struct cxl_mpsc_pool *pool = &pools[nid];
	unsigned int c;

	if (!pool->present)
		return -ENOSPC;

	spin_lock(&pool->lock);
	c = find_first_zero_bit(pool->bitmap, pool->nchunks);
	if (c >= pool->nchunks) {
		spin_unlock(&pool->lock);
		return -ENOSPC;
	}
	set_bit(c, pool->bitmap);
	spin_unlock(&pool->lock);

	*pa = pool->base + (phys_addr_t)c * CHUNK_SIZE;
	*chunk = c;
	return 0;
}

static void cxl_mpsc_free_chunk(int nid, unsigned int chunk)
{
	spin_lock(&pools[nid].lock);
	clear_bit(chunk, pools[nid].bitmap);
	spin_unlock(&pools[nid].lock);
}

static long cxl_mpsc_ioctl(struct file *filp, unsigned int cmd,
			   unsigned long arg)
{
	struct cxl_mpsc_session *ses = filp->private_data;
	struct cxl_mpsc_alloc req;
	int nid, i, ret;

	if (cmd != CXL_MPSC_ALLOC)
		return -ENOTTY;
	if (copy_from_user(&req, (void __user *)arg, sizeof(req)))
		return -EFAULT;
	if (ses->pa)
		return -EBUSY; /* one ring per fd; open another fd for more */
	if (req.core_id >= nr_cpu_ids)
		return -EINVAL;

	nid = cpu_to_node(req.core_id);
	if (nid < 0 || nid >= MAX_NUMNODES)
		nid = 0;

	ret = cxl_mpsc_alloc_from(nid, &ses->pa, &ses->chunk);
	if (ret) {
		/* Node-local pool absent/full: fall back to any pool, loudly.
		 * The ring still works, it just polls a remote node's HN. */
		for (i = 0; i < MAX_NUMNODES; i++) {
			if (i == nid)
				continue;
			ret = cxl_mpsc_alloc_from(i, &ses->pa, &ses->chunk);
			if (!ret) {
				pr_warn("cxl_mpsc: rank %u core %u: node %d pool absent/full, fell back to node %d\n",
					req.rank_id, req.core_id, nid, i);
				nid = i;
				break;
			}
		}
		if (ret)
			return ret;
	}
	ses->nid = nid;

	req.out_phys_addr = ses->pa;
	if (copy_to_user((void __user *)arg, &req, sizeof(req))) {
		cxl_mpsc_free_chunk(ses->nid, ses->chunk);
		ses->pa = 0;
		return -EFAULT;
	}

	pr_info("cxl_mpsc: rank %u core %u -> node %d ring @ %pa\n",
		req.rank_id, req.core_id, nid, &ses->pa);
	return 0;
}

static int cxl_mpsc_mmap(struct file *filp, struct vm_area_struct *vma)
{
	struct cxl_mpsc_session *ses = filp->private_data;
	size_t size = vma->vm_end - vma->vm_start;

	if (!ses->pa)
		return -ENXIO; /* CXL_MPSC_ALLOC must come first */
	if (vma->vm_pgoff || size > CHUNK_SIZE)
		return -EINVAL;

	/* Cacheable on purpose: default vm_page_prot, plain remap_pfn_range.
	 * The range is no-map so this VMA is the only alias (no attribute
	 * mismatch). PTEs are populated eagerly (VM_PFNMAP), which also keeps
	 * the mapping checkpoint-friendly. */
	if (remap_pfn_range(vma, vma->vm_start, ses->pa >> PAGE_SHIFT, size,
			    vma->vm_page_prot))
		return -EAGAIN;
	return 0;
}

static int cxl_mpsc_open(struct inode *inode, struct file *filp)
{
	struct cxl_mpsc_session *ses;

	ses = kzalloc(sizeof(*ses), GFP_KERNEL);
	if (!ses)
		return -ENOMEM;
	filp->private_data = ses;
	return 0;
}

static int cxl_mpsc_release(struct inode *inode, struct file *filp)
{
	struct cxl_mpsc_session *ses = filp->private_data;

	if (ses->pa)
		cxl_mpsc_free_chunk(ses->nid, ses->chunk);
	kfree(ses);
	return 0;
}

static const struct file_operations cxl_mpsc_fops = {
	.owner = THIS_MODULE,
	.open = cxl_mpsc_open,
	.release = cxl_mpsc_release,
	.unlocked_ioctl = cxl_mpsc_ioctl,
	.mmap = cxl_mpsc_mmap,
};

static struct miscdevice cxl_mpsc_miscdevice = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = DEV_NAME,
	.mode = DEV_MODE,
	.fops = &cxl_mpsc_fops,
};

static void cxl_mpsc_free_pools(void)
{
	int i;

	for (i = 0; i < MAX_NUMNODES; i++) {
		if (pools[i].present) {
			bitmap_free(pools[i].bitmap);
			pools[i].present = false;
		}
	}
}

static int __init cxl_mpsc_init(void)
{
	struct device_node *np;
	int npools = 0;

	/* ring_bytes drives the pool bitmap granularity and the mmap size cap;
	 * it must be a non-zero page multiple or the carving/mmap math breaks. */
	if (ring_bytes == 0 || (ring_bytes & ~PAGE_MASK)) {
		pr_err("cxl_mpsc: ring_bytes=%lu must be a non-zero multiple of PAGE_SIZE\n",
		       ring_bytes);
		return -EINVAL;
	}

	for_each_compatible_node(np, NULL, "gem5,cxl-mpsc") {
		struct resource res;
		u32 nid = 0;

		if (of_address_to_resource(np, 0, &res)) {
			pr_warn("cxl_mpsc: %pOF: bad reg property, skipping\n",
				np);
			continue;
		}
		of_property_read_u32(np, "numa-node-id", &nid);
		if (nid >= MAX_NUMNODES) {
			pr_warn("cxl_mpsc: %pOF: numa-node-id %u out of range, skipping\n",
				np, nid);
			continue;
		}
		if (pools[nid].present) {
			pr_warn("cxl_mpsc: %pOF: duplicate pool for node %u, skipping\n",
				np, nid);
			continue;
		}

		pools[nid].base = res.start;
		pools[nid].size = resource_size(&res);
		pools[nid].nchunks = pools[nid].size / CHUNK_SIZE;
		pools[nid].bitmap =
			bitmap_zalloc(pools[nid].nchunks, GFP_KERNEL);
		if (!pools[nid].bitmap) {
			of_node_put(np);
			cxl_mpsc_free_pools();
			return -ENOMEM;
		}
		spin_lock_init(&pools[nid].lock);
		pools[nid].present = true;
		npools++;

		pr_info("cxl_mpsc: node %u pool [%pa, +0x%llx) = %u x %lu-byte rings\n",
			nid, &pools[nid].base,
			(unsigned long long)pools[nid].size,
			pools[nid].nchunks, ring_bytes);
	}

	if (!npools) {
		pr_info("cxl_mpsc: no gem5,cxl-mpsc reserved-memory nodes in the DT (booted without --host-mpsc?); not registering\n");
		return -ENODEV;
	}

	if (misc_register(&cxl_mpsc_miscdevice) < 0) {
		pr_err("cxl_mpsc: failed to register misc device\n");
		cxl_mpsc_free_pools();
		return -ENODEV;
	}

	pr_info("cxl_mpsc: registered /dev/%s with %d pool(s)\n", DEV_NAME,
		npools);
	return 0;
}

static void __exit cxl_mpsc_exit(void)
{
	misc_deregister(&cxl_mpsc_miscdevice);
	cxl_mpsc_free_pools();
}

module_init(cxl_mpsc_init);
module_exit(cxl_mpsc_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION(
	"Per-NUMA-node reserved-memory allocator for cacheable CXL MPSC rings");
