include $(top_srcdir)/c/mpi/Makefile_prologue.am

noinst_LTLIBRARIES = libomb_collective_runtime.la
libomb_collective_runtime_la_SOURCES = \
  $(srcdir)/omb_coll_buffers.c \
  $(srcdir)/omb_coll_core.c \
  $(srcdir)/omb_coll_iterations.c \
  $(srcdir)/../../../../../annotate/annotate.c \
  $(UTILITIES)

# annotate.c (above) DEFINES roi_begin_/roi_end_/annotate_init_/synchronize_/
# term_, which mpi_exec_main.c references. pt2pt/core compiles it in the same
# way; without it the collective binaries fail to link ("undefined reference to
# roi_begin_" etc.) and the whole OSU make install aborts -- which is why the
# July-24 image shipped with pt2pt only. Also mirror pt2pt's LINK line by
# adding $(AM_LDFLAGS) (pulls in -lm5 from Makefile_prologue.am).
libomb_collective_runtime_la_LINK = $(LIBTOOL) --mode=link $(CCLD) -o $@ \
  $(libomb_collective_runtime_la_OBJECTS) $(AM_LDFLAGS) $(libomb_collective_runtime_la_LDFLAGS)
