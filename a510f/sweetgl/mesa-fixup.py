#!/usr/bin/env python3
"""A510F sweetgl: changes to the Mesa tree (mesa-26.2.4) for panfrost on iOS.

usage: mesa-fixup.py MESA_DIR

Each change is a literal replacement that must match exactly once, so a
different Mesa version fails here instead of building something unexpected.
"""
import sys

M = sys.argv[1]


def edit(path, pairs):
    p = M + '/' + path
    s = open(p, encoding='utf-8').read()
    for a, b in pairs:
        n = s.count(a)
        assert n == 1, '%s: %d matches for %r' % (path, n, a[:80])
        s = s.replace(a, b)
    open(p, 'w', encoding='utf-8', newline='\n').write(s)
    print('mesa-fixup:', path)


# bo CPU mappings: the kernel already mapped every bo into the process
# (SweetMali selector 10); mmap of the DRM fd becomes a lookup, munmap a no-op
edit('src/panfrost/lib/kmod/pan_kmod.h', [
    ("""static inline void *
pan_kmod_bo_mmap(struct pan_kmod_bo *bo, int prot, int flags, void *host_addr)
{""",
     """#ifdef __APPLE__
void *sweet_drm_bo_map(int fd, uint64_t offset);
#endif

static inline void *
pan_kmod_bo_mmap(struct pan_kmod_bo *bo, int prot, int flags, void *host_addr)
{"""),
    ("""   host_addr =
      os_mmap(host_addr, bo->size, prot, flags, bo->dev->fd, mmap_offset);""",
     """#ifdef __APPLE__
   host_addr = sweet_drm_bo_map(bo->dev->fd, (uint64_t)mmap_offset);
#else
   host_addr =
      os_mmap(host_addr, bo->size, prot, flags, bo->dev->fd, mmap_offset);
#endif"""),
])

edit('src/gallium/drivers/panfrost/pan_bo.c', [
    ("""   if (os_munmap((void *)(uintptr_t)bo->ptr.cpu, panfrost_bo_size(bo))) {""",
     """#ifdef __APPLE__
   if (0) {     /* the kernel's mapping goes away with the bo */
#else
   if (os_munmap((void *)(uintptr_t)bo->ptr.cpu, panfrost_bo_size(bo))) {
#endif"""),
])

# imported IOSurfaces: the prime "fd" is a dup of /dev/null, its size comes
# from the emulation instead of lseek
edit('src/panfrost/lib/kmod/pan_kmod.c', [
    ("""      size_t size = lseek(fd, 0, SEEK_END);""",
     """#ifdef __APPLE__
      extern uint64_t sweet_drm_prime_size(int fd);
      size_t size = sweet_drm_prime_size(fd);
#else
      size_t size = lseek(fd, 0, SEEK_END);
#endif"""),
])

# perf-counter thread (never started here): no sched_setscheduler on Darwin
edit('src/panfrost/lib/kmod/panfrost_kmod.c', [
    ('''   int ret = sched_setscheduler(0, SCHED_FIFO, &rt_params);''',
     '''#ifdef __APPLE__
   (void)rt_params;
   int ret = -1;
#else
   int ret = sched_setscheduler(0, SCHED_FIFO, &rt_params);
#endif'''),
])

# tiler heap: SweetMali bos are wired memory; 128 MiB of a 1.7 GB phone is
# too much for the small scenes CoreAnimation draws
edit('src/gallium/drivers/panfrost/pan_device.c', [
    ("""         dev, 128 * 1024 * 1024, PAN_BO_INVISIBLE | PAN_BO_GROWABLE, "Tiler heap");""",
     """#ifdef __APPLE__
         dev, 32 * 1024 * 1024, PAN_BO_INVISIBLE | PAN_BO_GROWABLE, "Tiler heap");
#else
         dev, 128 * 1024 * 1024, PAN_BO_INVISIBLE | PAN_BO_GROWABLE, "Tiler heap");
#endif"""),
])

# Round 112 (speed): why each render pass on a big target ends. Round 110:
# the 1080x1920 screen target takes ~4 fragment jobs a frame at ~5 ms each
# (each pass loads and stores its draw extent). Every submit of a batch on a
# target of at least 1M pixels is counted by flush reason, preload, clear,
# draw extent and draws (include/sweet_pass.h); sweet_drm_pan.c prints it.
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""static void panfrost_batch_submit(struct panfrost_context *ctx,
                                  struct panfrost_batch *batch);""",
     """static void panfrost_batch_submit(struct panfrost_context *ctx,
                                  struct panfrost_batch *batch);

#ifdef __APPLE__
#include "sweet_pass.h"
static const char *sweet_why = "other";
static unsigned sweet_why_w, sweet_why_h;
#define SWEET_WHY(s) (sweet_why = (s), sweet_why_w = sweet_why_h = 0)
#define SWEET_WHY_BY(s, b) (sweet_why = (s), sweet_why_w = (b)->key.width, sweet_why_h = (b)->key.height)

static void
sweet_pass_note(const struct pan_fb_info *fb, const struct panfrost_batch *b)
{
   unsigned w = fb->width, h = fb->height;
   if (w * h >= 1000000) {
      struct sweet_pass_stats *st = &sweet_pass_stats;
      uint64_t ex = 0;
      if (fb->draw_extent.maxx >= fb->draw_extent.minx && fb->draw_extent.maxy >= fb->draw_extent.miny &&
          fb->draw_extent.maxx < w && fb->draw_extent.maxy < h)
         ex = (uint64_t)(fb->draw_extent.maxx - fb->draw_extent.minx + 1) *
              (fb->draw_extent.maxy - fb->draw_extent.miny + 1);
      bool pre = fb->rt_count > 0 && fb->rts[0].preload;
      bool clr = fb->rt_count > 0 && fb->rts[0].clear;
      struct sweet_pass_row *r = NULL;
      for (unsigned i = 0; i < SWEET_PASS_ROWS && r == NULL; i++) {
         struct sweet_pass_row *c = &st->r[i];
         if (c->n == 0 || (c->why == sweet_why && c->w == w && c->h == h && c->rw == sweet_why_w &&
                           c->rh == sweet_why_h))
            r = c;
      }
      st->n++;
      if (r == NULL) {
         st->dropped++;
      } else {
         r->why = sweet_why;
         r->w = w;
         r->h = h;
         r->rw = sweet_why_w;
         r->rh = sweet_why_h;
         r->n++;
         r->preload += pre;
         r->clear += clr;
         r->full += ex * 10 >= (uint64_t)w * h * 9;
         r->draws += b->draw_count;
         r->px += ex;
      }
   }
   SWEET_WHY("other");
}
#else
#define SWEET_WHY(s) ((void)0)
#define SWEET_WHY_BY(s, b) ((void)0)
#endif"""),
    ("""      perf_debug(ctx, "Flushing batch due to seqnum overflow");""",
     """      perf_debug(ctx, "Flushing batch due to seqnum overflow");
      SWEET_WHY("too many targets (LRU)");"""),
    ("""      perf_debug(ctx, "Flushing the current FBO due to: %s", reason);""",
     """      perf_debug(ctx, "Flushing the current FBO due to: %s", reason);
      SWEET_WHY(reason);"""),
    ("""   if (writer != NULL && writer != batch)
      panfrost_batch_submit(ctx, writer);""",
     """   if (writer != NULL && writer != batch) {
      SWEET_WHY_BY(writes ? "written by another target" : "read by another target", batch);
      panfrost_batch_submit(ctx, writer);
   }"""),
    ("""         if (panfrost_batch_uses_resource(other_batch, rsrc))
            panfrost_batch_submit(ctx, other_batch);""",
     """         if (panfrost_batch_uses_resource(other_batch, rsrc)) {
            SWEET_WHY_BY("a resource it uses is written", batch);
            panfrost_batch_submit(ctx, other_batch);
         }"""),
    ("""   perf_debug(ctx, "Flushing everything due to: %s", reason);""",
     """   perf_debug(ctx, "Flushing everything due to: %s", reason);
   const char *sweet_all = reason;
   (void)sweet_all;"""),
    ("""   panfrost_batch_submit(ctx, batch);

   for (unsigned i = 0; i < PAN_MAX_BATCHES; i++) {
      if (ctx->batches.slots[i].seqnum)
         panfrost_batch_submit(ctx, &ctx->batches.slots[i]);
   }""",
     """   SWEET_WHY(sweet_all);
   panfrost_batch_submit(ctx, batch);

   for (unsigned i = 0; i < PAN_MAX_BATCHES; i++) {
      if (ctx->batches.slots[i].seqnum) {
         SWEET_WHY(sweet_all);
         panfrost_batch_submit(ctx, &ctx->batches.slots[i]);
      }
   }"""),
    ("""      perf_debug(ctx, "Flushing writer due to: %s", reason);""",
     """      perf_debug(ctx, "Flushing writer due to: %s", reason);
      SWEET_WHY(reason);"""),
    ("""      perf_debug(ctx, "Flushing user due to: %s", reason);""",
     """      perf_debug(ctx, "Flushing user due to: %s", reason);
      SWEET_WHY(reason);"""),
    ("""   panfrost_batch_to_fb_info(batch, &fb, rts, &zs, &s, false);""",
     """   panfrost_batch_to_fb_info(batch, &fb, rts, &zs, &s, false);
#ifdef __APPLE__
   sweet_pass_note(&fb, batch);
#endif"""),
])
