/* A510F sweetgl: panfrost DRM emulation over SweetMali (sweet_drm_pan.c). */
#ifndef SWEET_DRM_H
#define SWEET_DRM_H

#include <stdint.h>

/* A "DRM fd" for the panfrost winsys (dup of /dev/null), or -1 without SweetMali. */
int sweet_drm_open(void);

/* The kernel's user mapping of the bo behind a panfrost mmap offset (MAP_FAILED if none). */
void *sweet_drm_bo_map(int fd, uint64_t offset);

/* Size of the bo behind a prime fd from sweet_drm_handle_to_fd (Mesa's lseek). */
uint64_t sweet_drm_prime_size(int fd);

/* A GEM handle for an IOSurface's memory: 0 or -errno. */
int sweet_drm_import_iosurface(uint32_t surface_id, uint64_t map, uint32_t *handle, uint64_t *size);
int sweet_drm_surface_native(uint32_t surface_id);

/* A prime fd for a handle (panfrost imports by fd only); close with sweet_drm_close_fd. */
int sweet_drm_handle_to_fd(uint32_t handle);
void sweet_drm_close_fd(int fd);

/* round 148: one frame of CA (worker.h, under its lock): the first call, glFlush, its return; frames the GPU has not
 * done. Round 159: those after its flush, its last job and the worker's time in it. */
unsigned sweet_frame_ahead(void);
void sweet_frame_mark(double t0, unsigned ahead0, double tf, double tr, unsigned ahead1, uint64_t to, double busy);

/* printf-style line to the kernel log (SweetMali selector 16). */
void sweet_drm_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

#endif
