#ifndef __COMMON_ROI_H__
#define __COMMON_ROI_H__

#include <stdint.h>

void annotate_init_();
void annotate_term_();
void annotate_synchronize_(uint64_t expected);

void region_begin_(const char* region);
void region_end_(const char* region);

void roi_begin_();
void roi_end_();

/* Per-region gem5 measurement markers. roi_measure_begin_ resets gem5's stat
 * accumulators (incl. simSeconds); roi_measure_end_ dumps a stats snapshot. Use
 * them to bracket a benchmark's *measured* loop (after warmup) so latency is
 * read from gem5's simSeconds -- immune to the guest clock, which does not
 * resolve microsecond timing under gem5 / across checkpoint-restore. No-ops in
 * the PAPI and native (non-gem5) builds. */
void roi_measure_begin_();
void roi_measure_end_();

void thread_init_();

#endif // __COMMON_ROI_H__
