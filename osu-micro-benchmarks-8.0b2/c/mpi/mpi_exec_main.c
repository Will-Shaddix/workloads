/*
 * Copyright (c) 2002-2025 the Network-Based Computing Laboratory
 * (NBCL), The Ohio State University.
 *
 * Contact: Dr. D. K. Panda (panda@cse.ohio-state.edu)
 *
 * For detailed copyright and licensing information, please refer to the
 * copyright file COPYRIGHT in the top level OMB directory.
 */

#include "omb_general_util.h"
#include "../../../annotate/include/annotate.h"

/* The entry symbol to invoke is provided per-target via -DOMB_ENTRY_SYM=... */
#ifndef OMB_ENTRY_SYM
#error                                                                         \
    "OMB_ENTRY_SYM must be defined to the entry function symbol (e.g., omb_entry_osu_allgather)"
#endif

extern int OMB_ENTRY_SYM(omb_env_t *ctx);

int main(int argc, char *argv[])
{
    omb_env_t ctx;
    int rc;

    omb_env_init(&ctx, &argc, &argv, OMB_OWNS_RESOURCES);
    annotate_init_();
    roi_begin_();
    /* roi_begin_() -> m5_work_begin -> the gem5 exit handler increments its
     * mss_flag from 0 to 1 and setMSSFlag(1). mssFlag is serialized (system.cc)
     * and read back as 1 on restore, so annotate_synchronize_ MUST wait for 1,
     * not 0 -- matching NPB (LU ssor.f90 / IS is.c use annotate_synchronize_(1)
     * for their first ROI). With 0 the spin `while (mssFlag != 0)` never exits
     * on restore (mssFlag is 1), hanging before the benchmark ever runs. */
    annotate_synchronize_(1);
    rc = OMB_ENTRY_SYM(&ctx);
    roi_end_();
    omb_mpi_finalize(ctx.omb_init);
    annotate_term_();
    if (!ctx.rank && EXIT_SUCCESS != rc && OMB_ERR_BAD_USAGE != rc) {
        fprintf(stderr, "%s exited with %d: %s\n", OMB_NAME, rc,
                omb_strerror(rc));
    }
    return normalize_exit_code(rc);
}
