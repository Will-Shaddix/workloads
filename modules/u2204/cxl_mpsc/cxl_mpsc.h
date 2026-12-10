/* SPDX-License-Identifier: GPL-2.0 OR BSD-3-Clause */
/*
 * cxl_mpsc UAPI, shared between the guest driver and the OMPI cxlbuf BTL
 * (docs/cacheable_mpsc_plan.md phases 2/3). Userspace includes this too:
 * only linux/ioctl.h + linux/types.h.
 */
#ifndef CXL_MPSC_H
#define CXL_MPSC_H

#include <linux/ioctl.h>
#include <linux/types.h>

/* DEFAULT per-rank MPSC ring size. The actual ring size is the module param
 * `ring_bytes` (default = this); it MUST equal the BTL's btl_cxlbuf_mpsc_size
 * and the device's mpsc_size for a given run. Slots at [4KiB, ring), slot 0
 * unused padding. */
#define CXL_MPSC_CHUNK_SIZE (1UL << 20)

struct cxl_mpsc_alloc {
	__u32 rank_id;       /* in:  MPI local rank (logging/diagnostics) */
	__u32 core_id;       /* in:  core the rank is bound to (sched_getcpu) */
	__u64 out_phys_addr; /* out: host PA of the allocated 1MiB ring */
};

#define CXL_MPSC_IOC_MAGIC 'C'
#define CXL_MPSC_ALLOC _IOWR(CXL_MPSC_IOC_MAGIC, 1, struct cxl_mpsc_alloc)

#endif /* CXL_MPSC_H */
