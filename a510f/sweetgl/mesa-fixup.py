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
   {
      /* round 123: this pass, for the fragment job submitted next */
      uint64_t e0 = 0;
      if (fb->draw_extent.maxx >= fb->draw_extent.minx && fb->draw_extent.maxy >= fb->draw_extent.miny &&
          fb->draw_extent.maxx < w && fb->draw_extent.maxy < h)
         e0 = (uint64_t)(fb->draw_extent.maxx - fb->draw_extent.minx + 1) *
              (fb->draw_extent.maxy - fb->draw_extent.miny + 1);
      struct sweet_pass_cur *c = &sweet_pass_cur;
      c->w = w;
      c->h = h;
      c->rw = sweet_why_w;
      c->rh = sweet_why_h;
      c->pre = fb->rt_count > 0 && fb->rts[0].preload;
      c->clr = fb->rt_count > 0 && fb->rts[0].clear;
      c->ext = w * h ? (uint8_t)(e0 * 100 / ((uint64_t)w * h)) : 0;
      c->draws = b->draw_count;
      c->why = sweet_why;
      c->tag = sweet_draw_tag;
      c->valid = 1;
   }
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

# Round 113 (speed): a batch whose first draw is an opaque quad over the
# whole target (eagl.c's sweet_cover, checked against the state here) does
# not preload the old contents: every pixel is written before anything reads
# it. Round 112: every screen pass preloaded, more than half of them full
# screen (CA starts each swipe frame with the wallpaper).
edit('src/gallium/drivers/panfrost/pan_job.h', [
    ("""struct panfrost_batch {
   struct panfrost_context *ctx;""",
     """struct panfrost_batch {
   struct panfrost_context *ctx;

   /* A510F round 113: the first draw covers the whole target opaquely */
   bool sweet_full_cover;"""),
])
edit('src/gallium/drivers/panfrost/pan_cmdstream.c', [
    ("""#include "pan_cmdstream.h"
""", """#include "pan_cmdstream.h"
#ifdef __APPLE__
#include "sweet_pass.h"
#endif
"""),
    ("""static void
panfrost_single_draw_direct(struct panfrost_batch *batch,""",
     """#ifdef __APPLE__
/* round 113: does this draw (the batch's first) overwrite every pixel of the target? */
static bool
sweet_cover_full(struct panfrost_context *ctx, struct panfrost_batch *batch,
                 const struct pipe_draw_info *info)
{
   if (!sweet_cover.valid || batch->clear || batch->key.nr_cbufs != 1 ||
       !batch->key.cbufs[0].texture || util_framebuffer_get_num_samples(&batch->key) > 1)
      return false;
   if (info->instance_count != 1 ||
       (info->mode != MESA_PRIM_TRIANGLES && info->mode != MESA_PRIM_TRIANGLE_STRIP &&
        info->mode != MESA_PRIM_TRIANGLE_FAN))
      return false;
   const struct panfrost_blend_state *bl = ctx->blend;
   if (!bl || bl->base.logicop_enable || bl->base.alpha_to_coverage ||
       bl->base.rt[0].blend_enable || bl->base.rt[0].colormask != 0xf)
      return false;
   const struct panfrost_zsa_state *zsa = ctx->depth_stencil;
   if (zsa && (zsa->base.alpha_enabled || (zsa->enabled && !zsa->zs_always_passes)))
      return false;
   const struct panfrost_rasterizer *rast = ctx->rasterizer;
   if (!rast || rast->base.rasterizer_discard || rast->base.cull_face != PIPE_FACE_NONE)
      return false;
   unsigned w = batch->key.width, h = batch->key.height;
   if (rast->base.scissor &&
       (ctx->scissor.minx > 0 || ctx->scissor.miny > 0 || ctx->scissor.maxx < w || ctx->scissor.maxy < h))
      return false;
   if ((ctx->sample_mask & 1) == 0)
      return false;
   const struct panfrost_compiled_shader *fs = ctx->prog[MESA_SHADER_FRAGMENT];
   if (!fs || fs->info.fs.can_discard || fs->info.fs.writes_coverage || fs->info.fs.outputs_read)
      return false;
   const float t = 0.25f;
   return sweet_cover.x0 <= t && sweet_cover.y0 <= t && sweet_cover.x1 >= (float)w - t &&
          sweet_cover.y1 >= (float)h - t;
}
#endif

static void
panfrost_single_draw_direct(struct panfrost_batch *batch,"""),
    ("""   if (vertex_count > 0)
      JOBX(launch_draw)(batch, info, drawid_offset, draw, vertex_count);
   batch->draw_count++;""",
     """#ifdef __APPLE__
   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = sweet_cover_full(ctx, batch, info);
#endif
   if (vertex_count > 0)
      JOBX(launch_draw)(batch, info, drawid_offset, draw, vertex_count);
   batch->draw_count++;"""),
])
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""#ifdef __APPLE__
   sweet_pass_note(&fb, batch);
#endif""",
     """#ifdef __APPLE__
   if (batch->sweet_full_cover && fb.rt_count == 1 && fb.rts[0].preload) {
      fb.rts[0].preload = false;
      sweet_nopreload_n++;
   }
   sweet_pass_note(&fb, batch);
#endif"""),
])

# Round 117: GPUs without hierarchical tiling (Mali-T720) pick the tile size
# so that there are fewer than 64 tiles in each direction, but width / 63
# rounds down: 1025-1071 pixels stay at 16-pixel tiles, 65-67 tiles. CA's
# 1056x1068 blur target (66x67 tiles) failed on every frame of a home swipe
# (DATA_INVALID in the tiler job, then its fragment job; ~80 batches per
# 10 s in round 116, each a GPU hard stop + reset, the blur never drawn).
# Round up instead: 1056x1068 gets 32-pixel tiles (33x34), the other sizes
# keep theirs (1080 -> 32, 1920 -> 32, 1194 -> 32, 1008 and below -> 16).
edit('src/panfrost/lib/pan_tiler.c', [
    ("""   best_w = MAX2(best_w, util_next_power_of_two(width / 63));
   best_h = MAX2(best_h, util_next_power_of_two(height / 63));""",
     """   best_w = MAX2(best_w, util_next_power_of_two(DIV_ROUND_UP(width, 63)));
   best_h = MAX2(best_h, util_next_power_of_two(DIV_ROUND_UP(height, 63)));"""),
])


# Round 122 (speed): count draws that need a blend shader (slow on Midgard)
# by format, target size and equation; include/sweet_pass.h.
edit('src/gallium/drivers/panfrost/pan_context.c', [
    ("""#include "panfrost_tracepoints.h"
""",
     """#include "panfrost_tracepoints.h"
#ifdef __APPLE__
#include "sweet_pass.h"
void sweet_drm_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
#endif
"""),
    ("""   /* Otherwise, we need to grab a shader */
   struct pan_blend_state pan_blend = blend->pan;""",
     """   /* Otherwise, we need to grab a shader */
#ifdef __APPLE__
   {
      const struct pan_blend_equation *e = &blend->pan.rts[rti].equation;
      unsigned w = surf->texture ? surf->texture->width0 : 0;
      unsigned h = surf->texture ? surf->texture->height0 : 0;
      struct sweet_blend_row *r = NULL;
      for (unsigned i = 0; i < SWEET_BLEND_ROWS && r == NULL; i++) {
         struct sweet_blend_row *c = &sweet_blend_rows[i];
         if (c->n == 0 || (c->fmt == fmt && c->w == w && c->h == h && c->enabled == e->blend_enable &&
                           c->opaque == info.opaque && c->func == e->rgb_func &&
                           c->src == e->rgb_src_factor && c->dst == e->rgb_dst_factor))
            r = c;
      }
      sweet_blend_n++;
      if (r == NULL) {
         sweet_blend_dropped++;
      } else {
         if (r->n == 0) {
            r->fmt = fmt;
            r->w = w;
            r->h = h;
            r->enabled = e->blend_enable;
            r->opaque = info.opaque;
            r->func = e->rgb_func;
            r->src = e->rgb_src_factor;
            r->dst = e->rgb_dst_factor;
            r->ff = fixed_function;
         }
         r->n++;
      }
      static unsigned logged;
      if (logged < 24 && (r == NULL || r->n == 1)) {
         logged++;
         sweet_drm_log("sweetgl: BLENDSH new: %s %ux%u blend %u opaque %u rgb func %u src %u dst %u "
                       "fixed-function eq %u blendable %u alpha_to_one %u consts 0x%x",
                       util_format_short_name(fmt), w, h, e->blend_enable, info.opaque, e->rgb_func,
                       e->rgb_src_factor, e->rgb_dst_factor, fixed_function,
                       dev->blendable_formats[fmt].internal != 0, blend->base.alpha_to_one,
                       info.constant_mask);
      }
   }
#endif
   struct pan_blend_state pan_blend = blend->pan;"""),
])


# Round 125 (speed): the compiled fragment shader of each profiled draw
# (round 124's DRAWPROF): Midgard stats (instructions, bundles, work
# registers, threads, spills), framebuffer fetch, discard, early-z and
# whether its blending needs a blend shader. include/sweet_pass.h.
edit('src/gallium/drivers/panfrost/pan_cmdstream.c', [
    ("""#ifdef __APPLE__
   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = sweet_cover_full(ctx, batch, info);
#endif""", """#ifdef __APPLE__
   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = sweet_cover_full(ctx, batch, info);
   if (sweet_draw_fs.want) {
      const struct panfrost_compiled_shader *sfs = ctx->prog[MESA_SHADER_FRAGMENT];
      if (sfs && sfs->info.stats.isa == PAN_STAT_MIDGARD) {
         const struct midgard_stats *ms = &sfs->info.stats.midgard;
         sweet_draw_fs.valid = 1;
         sweet_draw_fs.inst = ms->inst;
         sweet_draw_fs.bundles = ms->bundles;
         sweet_draw_fs.quadwords = ms->quadwords;
         sweet_draw_fs.regs = ms->registers;
         sweet_draw_fs.threads = ms->threads;
         sweet_draw_fs.loops = ms->loops;
         sweet_draw_fs.spills = ms->spills;
         sweet_draw_fs.fills = ms->fills;
         sweet_draw_fs.tls = sfs->info.tls_size;
         sweet_draw_fs.fbread = sfs->info.fs.outputs_read != 0;
         sweet_draw_fs.discard = sfs->info.fs.can_discard;
         sweet_draw_fs.early_z = sfs->info.fs.can_early_z;
      }
   }
#endif"""),
])
edit('src/gallium/drivers/panfrost/pan_context.c', [
    ("""      sweet_blend_n++;
      if (r == NULL) {""", """      sweet_blend_n++;
      if (sweet_draw_fs.want)
         sweet_draw_fs.blendsh = 1;
      if (r == NULL) {"""),
])
