include $(top_srcdir)/c/mpi/Makefile_prologue.am

SUBDIRS = . sync

noinst_LTLIBRARIES = libomb_one_sided_runtime.la
libomb_one_sided_runtime_la_SOURCES = \
  $(srcdir)/omb_one_sided_buffers.c \
  $(srcdir)/omb_one_sided_core.c \
  $(srcdir)/omb_one_sided_execution.c \
  $(srcdir)/../../../../../annotate/annotate.c \
  $(UTILITIES)

# Same fix as collective/core: mpi_exec_main.c references the annotate.c ROI
# hooks, so without annotate.c here every one-sided binary fails to link and
# the image ships without them (the Oct-06 image did). $(AM_LDFLAGS) pulls in
# -lm5 from Makefile_prologue.am, mirroring pt2pt's LINK line.
libomb_one_sided_runtime_la_LINK = $(LIBTOOL) --mode=link $(CCLD) -o $@ \
  $(libomb_one_sided_runtime_la_OBJECTS) $(AM_LDFLAGS) $(libomb_one_sided_runtime_la_LDFLAGS)
