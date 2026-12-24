#!/usr/bin/env python3
"""A510F sweetgl: changes to the Mesa tree (mesa-26.2.4) for panfrost on iOS.

usage: mesa-fixup.py MESA_DIR

Each change is a literal replacement that must match exactly once, so a
different Mesa version fails here instead of building something unexpected.
"""
import os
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


# Round 126 (speed): framebuffer-fetch shaders on Midgard. Round 125: CA's
# darkenSourceOver programs (the dock: 1080x261, ~7 ms a swipe frame; each
# icon label ~0.4 ms) cost 16-25 ns a pixel against 2-5 for a plain
# texture draw. Mesa put the tile buffer wait (a branch the thread sits on
# until the earlier fragments of its pixel are written) in a block of its
# own at the very start of the shader, so no texture fetch or varying load
# ran before it. Now each block's work that does not depend on a
# framebuffer read (load_output) moves in front of the first read, and the
# wait is emitted in a block of its own just before that read.
edit('src/panfrost/compiler/midgard/compiler.h', [
    ("""   /* List of midgard_instructions emitted for the current block */
   midgard_block *current_block;""",
     """   /* List of midgard_instructions emitted for the current block */
   midgard_block *current_block;

   /* A510F round 126: a framebuffer-fetch shader still owes its tile
    * buffer wait (emitted before the first load_output) */
   bool tilebuf_wait_pending;"""),
])
edit('src/panfrost/compiler/midgard/midgard_compile.c', [
    ("""static midgard_block *
emit_block_init(compiler_context *ctx)
{""",
     """/* A510F round 126: in each block, the instructions between the first
 * framebuffer read and the first one that cannot be reordered (output store,
 * terminate, jump) that do not depend on a read move in front of the first
 * read, in their order. */
static bool
sweet_src_not_dep(nir_src *src, void *data)
{
   return !BITSET_TEST((BITSET_WORD *)data, src->ssa->index);
}

static bool
sweet_is_fb_read(nir_instr *instr)
{
   return instr->type == nir_instr_type_intrinsic &&
          nir_instr_as_intrinsic(instr)->intrinsic == nir_intrinsic_load_output;
}

static void
sweet_fb_reads_late(nir_shader *nir)
{
   nir_foreach_function_impl(impl, nir) {
      BITSET_WORD *dep = calloc(BITSET_WORDS(impl->ssa_alloc) + 1, sizeof(BITSET_WORD));
      if (dep == NULL)
         continue;

      nir_foreach_block(block, impl) {
         nir_instr *first = NULL;
         nir_foreach_instr(instr, block) {
            if (sweet_is_fb_read(instr)) {
               first = instr;
               break;
            }
         }
         if (first == NULL)
            continue;

         for (nir_instr *it = first, *next; it != NULL; it = next) {
            next = nir_instr_next(it);
            bool read = sweet_is_fb_read(it);
            if (!read) {
               if (it->type == nir_instr_type_jump || it->type == nir_instr_type_call)
                  break;
               if (it->type == nir_instr_type_intrinsic &&
                   !(nir_intrinsic_infos[nir_instr_as_intrinsic(it)->intrinsic].flags &
                     NIR_INTRINSIC_CAN_REORDER))
                  break;
            }
            if (read || !nir_foreach_src(it, sweet_src_not_dep, dep)) {
               nir_def *d = nir_instr_def(it);
               if (d != NULL)
                  BITSET_SET(dep, d->index);
            } else {
               nir_instr_move(nir_before_instr(first), it);
            }
         }
      }
      free(dep);
   }
}

static midgard_block *
emit_block_init(compiler_context *ctx)
{"""),
    ("""   /* Optimisation passes */
   optimise_nir(nir, ctx->quirks, inputs->is_blend);
""", """   /* Optimisation passes */
   optimise_nir(nir, ctx->quirks, inputs->is_blend);

   if (nir->info.stage == MESA_SHADER_FRAGMENT && nir->info.outputs_read &&
       !inputs->is_blend)
      sweet_fb_reads_late(nir);
"""),
    ("""      if (nir->info.outputs_read && !inputs->is_blend) {
         emit_block_init(ctx);

         struct midgard_instruction wait = v_branch(false, false);
         wait.branch.target_type = TARGET_TILEBUF_WAIT;

         emit_mir_instruction(ctx, &wait);

         ++ctx->instruction_count;
      }
""", """      /* A510F round 126: the wait goes in front of the first load_output */
      ctx->tilebuf_wait_pending = nir->info.outputs_read && !inputs->is_blend;
"""),
    ("""   case nir_intrinsic_load_output: {
      reg = nir_def_index(&instr->def);
""", """   case nir_intrinsic_load_output: {
      /* A510F round 126: the tile buffer wait, alone in its block (it
       * branches to itself until the tile buffer is ready), just before
       * the first read; reads inside control flow each get one until a
       * read in the top-level code has had it */
      if (ctx->tilebuf_wait_pending) {
         if (!list_is_empty(&ctx->current_block->instructions))
            schedule_barrier(ctx);

         struct midgard_instruction wait = v_branch(false, false);
         wait.branch.target_type = TARGET_TILEBUF_WAIT;
         emit_mir_instruction(ctx, &wait);
         ++ctx->instruction_count;
         schedule_barrier(ctx);

         if (instr->instr.block->cf_node.parent->type == nir_cf_node_function)
            ctx->tilebuf_wait_pending = false;
      }

      reg = nir_def_index(&instr->def);
"""),
])


# Round 126 (speed): a draw with a Midgard blend shader asked for at least 8
# work registers ("TODO: Reduce this limit?"), which halves the threads a
# core keeps in flight (4 registers or fewer: the most). CA's source-atop
# draw on the 1194x1164 blur target (2 work registers) costs ~3.5-7 ms a
# swipe frame. The count is now the larger of the fragment shader's and
# the blend shader's own (pan_blend_cso.c records it per variant).
edit('src/gallium/drivers/panfrost/pan_context.c', [
    ("""   uint64_t address = shader->address;
   pthread_mutex_unlock(&dev->blend_shaders.lock);""",
     """   uint64_t address = shader->address;
#ifdef __APPLE__
   sweet_blend_wrc = MAX2(sweet_blend_wrc, shader->work_reg_count);
#endif
   pthread_mutex_unlock(&dev->blend_shaders.lock);"""),
])
edit('src/gallium/drivers/panfrost/pan_cmdstream.c', [
    ("""   uint64_t blend_shaders[PIPE_MAX_COLOR_BUFS] = {0};
   panfrost_get_blend_shaders(batch, blend_shaders);

   panfrost_emit_frag_shader(ctx, (struct mali_renderer_state_packed *)xfer.cpu,""",
     """   uint64_t blend_shaders[PIPE_MAX_COLOR_BUFS] = {0};
#ifdef __APPLE__
   sweet_blend_wrc = 0;
#endif
   panfrost_get_blend_shaders(batch, blend_shaders);

   panfrost_emit_frag_shader(ctx, (struct mali_renderer_state_packed *)xfer.cpu,"""),
    ("""         if (has_blend_shader)
            cfg.properties.work_register_count =
               MAX2(fs->info.work_reg_count, 8);""",
     """         if (has_blend_shader)
#ifdef __APPLE__
            cfg.properties.work_register_count =
               MAX2(fs->info.work_reg_count, sweet_blend_wrc ? sweet_blend_wrc : 8);
#else
            cfg.properties.work_register_count =
               MAX2(fs->info.work_reg_count, 8);
#endif"""),
])


# Round 127 (speed): draws hidden by a later opaque full-target draw. Round
# 125: every swipe frame's first screen pass starts with four opaque
# full-screen color fills (CA's window backgrounds) that the wallpaper,
# itself opaque and full screen, then overwrites: ~1.5 ms of fill each.
# When a draw covers the whole target opaquely (sweet_cover_full, as round
# 113's preload skip), the tiler jobs of the batch's earlier draws whose only
# effect is color become NULL jobs (their dependencies still resolve), and
# if every earlier draw was like that the pass skips its preload as well.
edit('src/gallium/drivers/panfrost/pan_job.h', [
    ("""   /* A510F round 113: the first draw covers the whole target opaquely */
   bool sweet_full_cover;""",
     """   /* A510F round 113: the first draw covers the whole target opaquely */
   bool sweet_full_cover;

   /* A510F round 127: tiler job headers of the color-only draws so far;
    * sweet_unkillable: a draw had another effect (depth/stencil, query...) */
   void *sweet_jobs[96];
   unsigned sweet_njobs;
   bool sweet_unkillable;"""),
])
edit('src/gallium/drivers/panfrost/pan_cmdstream.c', [
    ("""   const float t = 0.25f;
   return sweet_cover.x0 <= t && sweet_cover.y0 <= t && sweet_cover.x1 >= (float)w - t &&
          sweet_cover.y1 >= (float)h - t;
}
#endif
""", """   const float t = 0.25f;
   return sweet_cover.x0 <= t && sweet_cover.y0 <= t && sweet_cover.x1 >= (float)w - t &&
          sweet_cover.y1 >= (float)h - t;
}

#if PAN_ARCH <= 5
/* round 127: is color the draw's only effect? */
static bool
sweet_color_only(struct panfrost_context *ctx)
{
   const struct panfrost_zsa_state *zsa = ctx->depth_stencil;
   if (zsa && zsa->writes_zs)
      return false;
   if (panfrost_occlusion_query_active(ctx) || ctx->streamout.num_targets > 0)
      return false;
   const struct panfrost_compiled_shader *fs = ctx->prog[MESA_SHADER_FRAGMENT];
   const struct panfrost_compiled_shader *vs = ctx->prog[MESA_SHADER_VERTEX];
   return !(fs && fs->info.writes_global) && !(vs && vs->info.writes_global);
}

/* round 127: the earlier color-only draws are hidden: their tiler jobs do nothing */
static void
sweet_kill_covered(struct panfrost_batch *batch)
{
   for (unsigned i = 0; i < batch->sweet_njobs; i++) {
      uint32_t *w = (uint32_t *)batch->sweet_jobs[i];
      w[4] = (w[4] & ~(0x7fu << 1)) | ((uint32_t)MALI_JOB_TYPE_NULL << 1);
   }
   sweet_dead_draws += batch->sweet_njobs;
   batch->sweet_njobs = 0;
   if (!batch->sweet_unkillable)
      batch->sweet_full_cover = true;
}
#endif
#endif
"""),
    ("""#ifdef __APPLE__
   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = sweet_cover_full(ctx, batch, info);
   if (sweet_draw_fs.want) {""", """#ifdef __APPLE__
   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = sweet_cover_full(ctx, batch, info);
#if PAN_ARCH <= 5
   else if (vertex_count > 0 && batch->sweet_njobs > 0 && sweet_cover_full(ctx, batch, info))
      sweet_kill_covered(batch);
#endif
   if (sweet_draw_fs.want) {"""),
    ("""   if (vertex_count > 0)
      JOBX(launch_draw)(batch, info, drawid_offset, draw, vertex_count);
   batch->draw_count++;""", """   if (vertex_count > 0)
      JOBX(launch_draw)(batch, info, drawid_offset, draw, vertex_count);
#if defined(__APPLE__) && PAN_ARCH <= 5
   if (vertex_count > 0) {
      void *tj = batch->jm.jobs.vtc_jc.prev_job;
      if (tj != NULL && batch->sweet_njobs < ARRAY_SIZE(batch->sweet_jobs) && sweet_color_only(ctx))
         batch->sweet_jobs[batch->sweet_njobs++] = tj;
      else
         batch->sweet_unkillable = true;
   }
#endif
   batch->draw_count++;"""),
])

# Round 134 (speed): open batches for eagl.c's framebuffer-fetch draws that
# read the target's memory (include/sweet_pass.h). Round 133: the label
# shadows (prog 42, ~0.45 ms each, ~11 a frame) and the status bar gradient
# (prog 19, ~6.4 ms) are framebuffer-fetch "darken" draws at ~20 ns/px
# against 2-5 ns/px for a texture read; Midgard's tile-buffer read itself is
# the cost (round 126 moved the wait: no change). Each batch gets a uid and
# a row in sweet_live from init to cleanup with its render target, draw
# count and whether color 0 is cleared; each draw leaves the thread's last
# batch, count and target in sweet_draw_*. sweet_tex_resource() gives the
# resource of a GL texture so eagl.c can ask about the batch of the texture
# it is about to read.
edit('src/gallium/drivers/panfrost/pan_job.h', [
    ("""   bool sweet_unkillable;""",
     """   bool sweet_unkillable;

   /* A510F round 134: row in sweet_live + 1 (0: none), and the batch's uid */
   unsigned sweet_row;
   uint64_t sweet_uid;"""),
])
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""static int
panfrost_batch_init(struct panfrost_context *ctx,""",
     """#ifdef __APPLE__
#include "sweet_pass.h"

/* round 134: a row in sweet_live for this new batch */
static void
sweet_live_open(struct panfrost_batch *batch)
{
   const void *rt = batch->key.nr_cbufs > 0 ? (const void *)batch->key.cbufs[0].texture : NULL;
   batch->sweet_uid = __atomic_add_fetch(&sweet_live_uid, 1, __ATOMIC_RELAXED);
   batch->sweet_row = 0;
   for (unsigned i = 0; i < SWEET_LIVE_ROWS; i++) {
      struct sweet_live_row *r = &sweet_live[i];
      uint64_t free_uid = 0;
      if (__atomic_load_n(&r->uid, __ATOMIC_RELAXED) == 0 &&
          __atomic_compare_exchange_n(&r->uid, &free_uid, batch->sweet_uid, false, __ATOMIC_ACQ_REL,
                                      __ATOMIC_RELAXED)) {
         r->rt = rt;
         r->draws = 0;
         r->clear = 0;
         batch->sweet_row = i + 1;
         return;
      }
   }
   __atomic_add_fetch(&sweet_live_lost, 1, __ATOMIC_RELAXED);
}

static void
sweet_live_close(struct panfrost_batch *batch)
{
   if (batch->sweet_row) {
      struct sweet_live_row *r = &sweet_live[batch->sweet_row - 1];
      r->rt = NULL;
      __atomic_store_n(&r->uid, 0, __ATOMIC_RELEASE);
      batch->sweet_row = 0;
   }
}
#endif

static int
panfrost_batch_init(struct panfrost_context *ctx,"""),
    ("""   util_copy_framebuffer_state(&batch->key, key);""",
     """   util_copy_framebuffer_state(&batch->key, key);
#ifdef __APPLE__
   sweet_live_open(batch);
#endif"""),
    ("""   assert(batch->seqnum);

   if (ctx->batch == batch)
      ctx->batch = NULL;""",
     """   assert(batch->seqnum);
#ifdef __APPLE__
   sweet_live_close(batch);
#endif

   if (ctx->batch == batch)
      ctx->batch = NULL;"""),
    ("""   batch->clear |= buffers;
   batch->resolve |= buffers;""",
     """   batch->clear |= buffers;
   batch->resolve |= buffers;
#ifdef __APPLE__
   if (batch->sweet_row && (buffers & PIPE_CLEAR_COLOR0))
      sweet_live[batch->sweet_row - 1].clear = 1;
#endif"""),
])
edit('src/gallium/drivers/panfrost/pan_cmdstream.c', [
    ("""   batch->draw_count++;
}

static bool
panfrost_compatible_batch_state""",
     """   batch->draw_count++;
#ifdef __APPLE__
   sweet_draw_seq++;
   sweet_draw_uid = batch->sweet_uid;
   sweet_draw_n = batch->draw_count;
   sweet_draw_rt = batch->key.nr_cbufs > 0 ? (const void *)batch->key.cbufs[0].texture : NULL;
   if (batch->sweet_row)
      sweet_live[batch->sweet_row - 1].draws = batch->draw_count;
#endif
}

static bool
panfrost_compatible_batch_state"""),
    ("""   JOBX(launch_draw_indirect)(batch, &tmp_info, drawid_offset, indirect);
   batch->draw_count++;""",
     """   JOBX(launch_draw_indirect)(batch, &tmp_info, drawid_offset, indirect);
   batch->draw_count++;
#ifdef __APPLE__
   sweet_draw_seq++;
   sweet_draw_uid = batch->sweet_uid;
   sweet_draw_n = batch->draw_count;
   sweet_draw_rt = batch->key.nr_cbufs > 0 ? (const void *)batch->key.cbufs[0].texture : NULL;
   if (batch->sweet_row)
      sweet_live[batch->sweet_row - 1].draws = batch->draw_count;
#endif"""),
])
edit('src/mesa/main/texobj.c', [
    ("""                           "glTexturePageCommitmentEXT");
}""",
     """                           "glTexturePageCommitmentEXT");
}

#ifdef __APPLE__
/* A510F round 134 (sweet_pass.h): the resource of texture tex in the current context */
void *sweet_tex_resource(unsigned tex);

void *
sweet_tex_resource(unsigned tex)
{
   GET_CURRENT_CONTEXT(ctx);
   if (ctx == NULL || tex == 0)
      return NULL;
   struct gl_texture_object *t = _mesa_lookup_texture(ctx, tex);
   return t != NULL ? (void *)t->pt : NULL;
}
#endif"""),
])

# Round 137 (speed): a batch that nobody may need. eagl.c draws the home
# screen's masked wallpaper layer (1194x1163, ~7.4 ms) from its own copy when
# the target would hold the same pixels again; the target's batch then stays
# open ("lazy"): the frame's flush skips it, anything that reads or writes
# the target still submits it first (the usual dependencies), and a full
# clear or the end of the target drops it. A full color clear now drops every batch
# whose draws only had color as their effect (round 127's list) instead of
# drawing a quad over them. include/sweet_pass.h.
edit('src/gallium/drivers/panfrost/pan_job.h', [
    ("""   unsigned sweet_row;
   uint64_t sweet_uid;""", """   unsigned sweet_row;
   uint64_t sweet_uid;

   /* A510F round 137: a frame flush leaves this batch open */
   bool sweet_lazy;"""),
    ("""struct panfrost_batch *panfrost_get_batch_for_fbo(struct panfrost_context *ctx);""",
     """struct panfrost_batch *panfrost_get_batch_for_fbo(struct panfrost_context *ctx);

/* A510F round 137: drop a batch that a full clear is about to overwrite (true: dropped) */
bool sweet_drop_cleared(struct panfrost_context *ctx, struct panfrost_batch *batch,
                        unsigned buffers, uint32_t color_mask);"""),
])
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""void
panfrost_flush_all_batches(struct panfrost_context *ctx, const char *reason)
{""", """#ifdef __APPLE__
static bool
sweet_only_color0(const struct panfrost_batch *batch)
{
   return !batch->sweet_unkillable && batch->compute_count == 0 && batch->key.nr_cbufs == 1 &&
          batch->key.cbufs[0].texture != NULL && batch->key.zsbuf.texture == NULL;
}

bool
sweet_drop_cleared(struct panfrost_context *ctx, struct panfrost_batch *batch,
                   unsigned buffers, uint32_t color_mask)
{
   if (!(buffers & PIPE_CLEAR_COLOR0) || (color_mask & 0xf) != 0xf || !sweet_only_color0(batch))
      return false;
   if (batch->sweet_lazy)
      sweet_lazy_dropped++;
   sweet_clear_dropped++;
   panfrost_batch_cleanup(ctx, batch);
   return true;
}

/* the open batch that renders into prsrc may wait until something needs it (false: there is none) */
bool sweet_lazy_batch(struct pipe_context *pipe, struct pipe_resource *prsrc);

bool
sweet_lazy_batch(struct pipe_context *pipe, struct pipe_resource *prsrc)
{
   struct panfrost_context *ctx = pan_context(pipe);
   struct hash_entry *ent = _mesa_hash_table_search(ctx->writers, pan_resource(prsrc));
   struct panfrost_batch *batch = ent ? ent->data : NULL;
   if (!batch || !batch->seqnum || !sweet_only_color0(batch) || batch->key.cbufs[0].texture != prsrc)
      return false;
   batch->sweet_lazy = true;
   return true;
}
#endif

void
panfrost_flush_all_batches(struct panfrost_context *ctx, const char *reason)
{"""),
    ("""   SWEET_WHY(sweet_all);
   panfrost_batch_submit(ctx, batch);

   for (unsigned i = 0; i < PAN_MAX_BATCHES; i++) {
      if (ctx->batches.slots[i].seqnum) {""", """#ifdef __APPLE__
   /* round 157: nor does a blit submit what waits; if it reads or writes that, the usual dependencies do */
   const bool sweet_frame = strcmp(reason, "Gallium flush") == 0 || strcmp(reason, "Blit") == 0;
#else
   const bool sweet_frame = false;
#endif
   SWEET_WHY(sweet_all);
   if (!(sweet_frame && batch->sweet_lazy))
      panfrost_batch_submit(ctx, batch);

   for (unsigned i = 0; i < PAN_MAX_BATCHES; i++) {
      if (sweet_frame && ctx->batches.slots[i].sweet_lazy) {
#ifdef __APPLE__
         /* its texture is gone (only the batch holds it): nobody can ask for it */
         if (p_atomic_read(&ctx->batches.slots[i].key.cbufs[0].texture->reference.count) == 1) {
            sweet_lazy_dropped++;
            panfrost_batch_cleanup(ctx, &ctx->batches.slots[i]);
         }
#endif
         continue;
      }
      if (ctx->batches.slots[i].seqnum) {"""),
])
edit('src/gallium/drivers/panfrost/pan_context.c', [
    ("""   /* At the start of the batch, we can clear for free */
   if (batch->draw_count == 0) {""", """#ifdef __APPLE__
   if (batch->draw_count > 0 && !scissor_state &&
       sweet_drop_cleared(ctx, batch, buffers, color_clear_mask)) {
      batch = panfrost_get_batch_for_fbo(ctx);
      if (!batch)
         return;
   }
#endif

   /* At the start of the batch, we can clear for free */
   if (batch->draw_count == 0) {"""),
])
edit('src/mesa/main/texobj.c', [
    ("""   struct gl_texture_object *t = _mesa_lookup_texture(ctx, tex);
   return t != NULL ? (void *)t->pt : NULL;
}""", """   struct gl_texture_object *t = _mesa_lookup_texture(ctx, tex);
   return t != NULL ? (void *)t->pt : NULL;
}

/* A510F round 137 (sweet_pass.h): the open batch that renders into texture tex may wait */
bool sweet_lazy_batch(struct pipe_context *pipe, struct pipe_resource *prsrc);
int sweet_lazy_writer(unsigned tex);

int
sweet_lazy_writer(unsigned tex)
{
   GET_CURRENT_CONTEXT(ctx);
   void *rsrc = sweet_tex_resource(tex);
   return rsrc != NULL && sweet_lazy_batch(ctx->pipe, rsrc);
}"""),
])

# Round 139: which batch a pass was, for the draw list of slow passes (sweet_pass.h)
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""      c->tag = sweet_draw_tag;
""", """      c->tag = sweet_draw_tag;
      c->uid = b->sweet_uid;
"""),
])

# Round 144 (speed): eagl.c drops the open batch of a texture whose old
# content nobody needs (it puts back what is needed itself). include/sweet_pass.h.
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""/* the open batch that renders into prsrc may wait until something needs it (false: there is none) */""",
     """/* drop the open batch that renders into prsrc; lazy: only one that waits like below (false: nothing dropped) */
bool sweet_kill_batch(struct pipe_context *pipe, struct pipe_resource *prsrc, bool lazy);

bool
sweet_kill_batch(struct pipe_context *pipe, struct pipe_resource *prsrc, bool lazy)
{
   struct panfrost_context *ctx = pan_context(pipe);
   struct hash_entry *ent = _mesa_hash_table_search(ctx->writers, pan_resource(prsrc));
   struct panfrost_batch *batch = ent ? ent->data : NULL;
   /* round 156: why not, a bit each (sweet_pass.h) */
   sweet_kill_why = !batch ? 1 : (!batch->seqnum ? 2 : 0) | (!sweet_only_color0(batch) ? 4 : 0) |
                    (batch->key.cbufs[0].texture != prsrc ? 8 : 0) | (lazy && !batch->sweet_lazy ? 16 : 0);
   if (sweet_kill_why != 0)
      return false;
   if (batch->sweet_lazy)
      sweet_lazy_dropped++;
   sweet_clear_dropped++;
   panfrost_batch_cleanup(ctx, batch);
   return true;
}

/* the open batch that renders into prsrc may wait until something needs it (false: there is none) */"""),
])
edit('src/mesa/main/texobj.c', [
    ("""/* A510F round 137 (sweet_pass.h): the open batch that renders into texture tex may wait */""",
     """/* A510F round 144 (sweet_pass.h): drop the open batch that renders into texture tex */
bool sweet_kill_batch(struct pipe_context *pipe, struct pipe_resource *prsrc, bool lazy);
int sweet_kill_writer(unsigned tex, int lazy);

int
sweet_kill_writer(unsigned tex, int lazy)
{
   GET_CURRENT_CONTEXT(ctx);
   void *rsrc = sweet_tex_resource(tex);
   return rsrc != NULL && sweet_kill_batch(ctx->pipe, rsrc, lazy != 0);
}

/* A510F round 137 (sweet_pass.h): the open batch that renders into texture tex may wait */"""),
])

# Round 145 (speed): an opaque draw that fills its scissor box, with every
# earlier draw of the batch inside that box (eagl.c knows their real bounds:
# sweet_cover.region), hides them as a full-target one does. The scissors
# Mesa has seen are up to 2 px wider than the draws (eagl.c's own ones).
edit('src/gallium/drivers/panfrost/pan_cmdstream.c', [
    ("""   unsigned w = batch->key.width, h = batch->key.height;
   if (rast->base.scissor &&""", """   unsigned w = batch->key.width, h = batch->key.height;
   if (sweet_cover.region) {
      const struct pipe_scissor_state *ss = &ctx->scissor;
      const struct panfrost_compiled_shader *rfs = ctx->prog[MESA_SHADER_FRAGMENT];
      return rast->base.scissor && (ctx->sample_mask & 1) && rfs && !rfs->info.fs.can_discard &&
             !rfs->info.fs.writes_coverage && !rfs->info.fs.outputs_read &&
             batch->minx + 4 >= ss->minx && batch->miny + 4 >= ss->miny &&
             batch->maxx <= ss->maxx + 4u && batch->maxy <= ss->maxy + 4u;
   }
   if (rast->base.scissor &&"""),
    ("""   if (!batch->sweet_unkillable)
      batch->sweet_full_cover = true;""", """   if (!batch->sweet_unkillable && !sweet_cover.region)
      batch->sweet_full_cover = true;"""),
    ("""   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = sweet_cover_full(ctx, batch, info);
#if PAN_ARCH <= 5""", """   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = !sweet_cover.region && sweet_cover_full(ctx, batch, info);
#if PAN_ARCH <= 5"""),
])

# Round 147 (speed): a scissored clear is drawn as a quad of the scissor's size
# but with the rasterizer's scissor off, so panfrost took the whole target as
# touched: a 48x48 clear loaded and stored all of 1194x1164 (3.3 ms).
edit('src/mesa/state_tracker/st_cb_clear.c', [
    ("""   st->clear.raster.multisample = st->state.fb_num_samples > 1;
""", """   st->clear.raster.multisample = st->state.fb_num_samples > 1;
   st->clear.raster.scissor = ctx->Scissor.EnableFlags & 1;
"""),
])

# Round 149 (measuring): why a clipped frame's fill from the cache (round 145)
# does not drop the wallpaper under it: every condition of sweet_cover_full.
edit('src/gallium/drivers/panfrost/pan_cmdstream.c', [
    ("""#if PAN_ARCH <= 5
/* round 127: is color the draw's only effect? */""", """/* round 149: bits of the conditions a region draw failed */
static void
sweet_region_note(struct panfrost_context *ctx, struct panfrost_batch *batch, const struct pipe_draw_info *info)
{
   struct sweet_region *r = &sweet_region;
   const struct panfrost_blend_state *bl = ctx->blend;
   const struct panfrost_zsa_state *zsa = ctx->depth_stencil;
   const struct panfrost_rasterizer *rast = ctx->rasterizer;
   const struct pipe_scissor_state *ss = &ctx->scissor;
   const struct panfrost_compiled_shader *fs = ctx->prog[MESA_SHADER_FRAGMENT];
   unsigned w = 0;
   w |= !sweet_cover.valid ? 1 : 0;
   w |= batch->clear ? 2 : 0;
   w |= batch->key.nr_cbufs != 1 || !batch->key.cbufs[0].texture || util_framebuffer_get_num_samples(&batch->key) > 1 ? 4 : 0;
   w |= info->instance_count != 1 ? 8 : 0;
   w |= !bl || bl->base.logicop_enable || bl->base.alpha_to_coverage || bl->base.rt[0].blend_enable ||
        bl->base.rt[0].colormask != 0xf ? 0x10 : 0;
   w |= zsa && (zsa->base.alpha_enabled || (zsa->enabled && !zsa->zs_always_passes)) ? 0x20 : 0;
   w |= !rast || rast->base.rasterizer_discard || rast->base.cull_face != PIPE_FACE_NONE ? 0x40 : 0;
   w |= !rast || !rast->base.scissor ? 0x80 : 0;
   w |= !(ctx->sample_mask & 1) ? 0x100 : 0;
   w |= !fs || fs->info.fs.can_discard || fs->info.fs.writes_coverage || fs->info.fs.outputs_read ? 0x200 : 0;
   w |= batch->minx + 4 < ss->minx || batch->miny + 4 < ss->miny ? 0x400 : 0;
   w |= batch->maxx > ss->maxx + 4u || batch->maxy > ss->maxy + 4u ? 0x800 : 0;
   w |= batch->sweet_unkillable ? 0x1000 : 0;
   r->why = w;
   r->draws = batch->draw_count;
   r->jobs = batch->sweet_njobs;
   r->b[0] = batch->minx;
   r->b[1] = batch->miny;
   r->b[2] = batch->maxx;
   r->b[3] = batch->maxy;
   r->s[0] = ss->minx;
   r->s[1] = ss->miny;
   r->s[2] = ss->maxx;
   r->s[3] = ss->maxy;
   r->seen = batch->draw_count == 0 ? 2 : batch->sweet_njobs == 0 ? 3 : 4;
}

#if PAN_ARCH <= 5
/* round 127: is color the draw's only effect? */"""),
    ("""   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = !sweet_cover.region""", """   if (sweet_cover.region && vertex_count > 0)
      sweet_region_note(ctx, batch, info);
   if (batch->draw_count == 0 && vertex_count > 0)
      batch->sweet_full_cover = !sweet_cover.region"""),
    ("""   if (!batch->sweet_unkillable && !sweet_cover.region)
      batch->sweet_full_cover = true;""", """   if (sweet_cover.region)
      sweet_region.seen = 1;
   if (!batch->sweet_unkillable && !sweet_cover.region)
      batch->sweet_full_cover = true;"""),
])

# Round 157 (speed): the pixels of a small texture the GPU finished long ago,
# read without waiting for anything (eagl.c counts the frames): what a folder
# icon's backdrop shows tells more than how often it was drawn. sweet_pass.h.
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""/* drop the open batch that renders into prsrc; lazy: only one that waits like below (false: nothing dropped) */""",
     """/* round 157: no open batch renders into prsrc */
bool sweet_no_writer(struct pipe_context *pipe, struct pipe_resource *prsrc);

bool
sweet_no_writer(struct pipe_context *pipe, struct pipe_resource *prsrc)
{
   return _mesa_hash_table_search(pan_context(pipe)->writers, pan_resource(prsrc)) == NULL;
}

/* drop the open batch that renders into prsrc; lazy: only one that waits like below (false: nothing dropped) */"""),
])
edit('src/mesa/main/texobj.c', [
    ("""/* A510F round 144 (sweet_pass.h): drop the open batch that renders into texture tex */""",
     """/* A510F round 157 (sweet_pass.h): a box of texture tex as it is in memory now */
bool sweet_no_writer(struct pipe_context *pipe, struct pipe_resource *prsrc);
int sweet_peek(unsigned tex, int x, int y, int w, int h, void *out);

int
sweet_peek(unsigned tex, int x, int y, int w, int h, void *out)
{
   GET_CURRENT_CONTEXT(ctx);
   struct pipe_resource *rsrc = sweet_tex_resource(tex);
   if (rsrc == NULL || rsrc->target != PIPE_TEXTURE_2D || rsrc->nr_samples > 1 || x < 0 || y < 0 || w <= 0 || h <= 0 ||
       x + w > (int)rsrc->width0 || y + h > (int)rsrc->height0 || !sweet_no_writer(ctx->pipe, rsrc))
      return 0;
   switch (rsrc->format) {
   case PIPE_FORMAT_R8G8B8A8_UNORM:
   case PIPE_FORMAT_B8G8R8A8_UNORM:
   case PIPE_FORMAT_R8G8B8X8_UNORM:
   case PIPE_FORMAT_B8G8R8X8_UNORM:
      break;
   default:
      return 0;
   }
   struct pipe_transfer *xfer = NULL;
   const uint8_t *map = pipe_texture_map(ctx->pipe, rsrc, 0, 0, PIPE_MAP_READ | PIPE_MAP_UNSYNCHRONIZED, x, y, w, h, &xfer);
   if (map == NULL)
      return 0;
   for (int i = 0; i < h; i++)
      memcpy((uint8_t *)out + (size_t)i * w * 4, map + (size_t)i * xfer->stride, (size_t)w * 4);
   pipe_texture_unmap(ctx->pipe, xfer);
   return 1 + (int)rsrc->format;
}

/* A510F round 144 (sweet_pass.h): drop the open batch that renders into texture tex */"""),
])

# Round 158 (log): a large layer that was drawn after all (eagl.c "LAY").
edit('src/gallium/drivers/panfrost/pan_job.c', [
    ("""      c->uid = b->sweet_uid;
      c->valid = 1;
""", """      c->uid = b->sweet_uid;
      c->valid = 1;
      extern void sweetgl_layer_drawn(int lazy, unsigned w, unsigned h, unsigned draws, const char *why, unsigned rw, unsigned rh);
      if (w == 1194 && h == 1164 && c->clr && e0 * 10 >= (uint64_t)w * h * 5 && b->draw_count >= 4 && b->draw_count < 16)
         sweetgl_layer_drawn(b->sweet_lazy, w, h, b->draw_count, sweet_why, sweet_why_w, sweet_why_h);
"""),
])

# Round 161 (speed): eagl.c's bookkeeping asks ~70 GL state questions per
# draw (glGet*, glIsEnabled); each goes through the dispatch table and
# Mesa's hashed parameter table. These answer the common ones straight from
# the context and pass everything else on. Every 1021st answer (all with
# SWEETGL_QCHECK=1) is compared with Mesa's own; differences are logged.
p = M + '/src/mesa/main/get.c'
s = open(p, encoding='utf-8').read()
assert 'sweet_q_int' not in s
s += r'''
/* ---- A510F round 161: cheap state queries for sweetgl's eagl.c ---- */
#include <stdio.h>
#include <stdlib.h>
#include "arrayobj.h"

void sweet_q_int(GLenum pname, GLint *v);
GLboolean sweet_q_enabled(GLenum cap);
void sweet_q_attribiv(GLuint index, GLenum pname, GLint *v);
void sweet_q_attribptr(GLuint index, GLenum pname, void **v);
void sweet_q_bool(GLenum pname, GLboolean *v);
void sweet_q_fbatt(GLenum target, GLenum att, GLenum pname, GLint *v);

static int sweet_q_left = 1, sweet_q_every;
static unsigned sweet_q_bad, sweet_q_done;

#ifdef __APPLE__
extern void sweet_drm_log(const char *fmt, ...);
#else
#define sweet_drm_log(...) (fprintf(stderr, __VA_ARGS__), fputc('\n', stderr))
#endif

static bool
sweet_q_due(void)
{
   if (sweet_q_every == 0) {
      const char *e = getenv("SWEETGL_QCHECK");
      sweet_q_every = e != NULL && e[0] == '1' ? 1 : 1021;
   }
   sweet_q_left = sweet_q_every;
   if (++sweet_q_done == 1000 || sweet_q_done % 20000 == 0)
      sweet_drm_log("sweetgl: QCHECK %u answers checked, %u wrong", sweet_q_done, sweet_q_bad);
   return true;
}

static inline bool
sweet_q_checking(void)
{
   return unlikely(--sweet_q_left <= 0) && sweet_q_due();
}

static void
sweet_q_differ(const char *fn, unsigned a, unsigned b, int got, int want)
{
   if (sweet_q_bad++ < 40)
      sweet_drm_log("sweetgl: QCHECK %s(0x%x, 0x%x) %d, Mesa says %d", fn, a, b, got, want);
}

/* how many values, 0: not one of ours */
static inline int
sweet_q_int1(const struct gl_context *ctx, GLenum pname, GLint *v)
{
   switch (pname) {
   case GL_CURRENT_PROGRAM:
      v[0] = ctx->Shader.ActiveProgram ? ctx->Shader.ActiveProgram->Name : 0;
      return 1;
   case GL_VIEWPORT:
      v[0] = lroundf(ctx->ViewportArray[0].X);
      v[1] = lroundf(ctx->ViewportArray[0].Y);
      v[2] = lroundf(ctx->ViewportArray[0].Width);
      v[3] = lroundf(ctx->ViewportArray[0].Height);
      return 4;
   case GL_SCISSOR_BOX:
      v[0] = ctx->Scissor.ScissorArray[0].X;
      v[1] = ctx->Scissor.ScissorArray[0].Y;
      v[2] = ctx->Scissor.ScissorArray[0].Width;
      v[3] = ctx->Scissor.ScissorArray[0].Height;
      return 4;
   case GL_TEXTURE_BINDING_2D:
      v[0] = ctx->Texture.Unit[ctx->Texture.CurrentUnit].CurrentTex[TEXTURE_2D_INDEX]->Name;
      return 1;
   case GL_ACTIVE_TEXTURE:
      v[0] = GL_TEXTURE0 + ctx->Texture.CurrentUnit;
      return 1;
   case GL_DRAW_FRAMEBUFFER_BINDING:
      v[0] = ctx->DrawBuffer->Name;
      return 1;
   case GL_READ_FRAMEBUFFER_BINDING:
      v[0] = ctx->ReadBuffer->Name;
      return 1;
   case GL_ELEMENT_ARRAY_BUFFER_BINDING:
      v[0] = ctx->Array.VAO->IndexBufferObj ? ctx->Array.VAO->IndexBufferObj->Name : 0;
      return 1;
   case GL_ARRAY_BUFFER_BINDING:
      v[0] = ctx->Array.ArrayBufferObj ? ctx->Array.ArrayBufferObj->Name : 0;
      return 1;
   case GL_BLEND_SRC_RGB:
      v[0] = ctx->Color.Blend[0].SrcRGB;
      return 1;
   case GL_BLEND_DST_RGB:
      v[0] = ctx->Color.Blend[0].DstRGB;
      return 1;
   case GL_BLEND_SRC_ALPHA:
      v[0] = ctx->Color.Blend[0].SrcA;
      return 1;
   case GL_BLEND_DST_ALPHA:
      v[0] = ctx->Color.Blend[0].DstA;
      return 1;
   case GL_BLEND_EQUATION_RGB:
      v[0] = ctx->Color.Blend[0].EquationRGB;
      return 1;
   case GL_BLEND_EQUATION_ALPHA:
      v[0] = ctx->Color.Blend[0].EquationA;
      return 1;
   default:
      return 0;
   }
}

void
sweet_q_int(GLenum pname, GLint *v)
{
   GET_CURRENT_CONTEXT(ctx);
   int n = ctx != NULL ? sweet_q_int1(ctx, pname, v) : 0;
   if (n == 0) {
      _mesa_GetIntegerv(pname, v);
      return;
   }
   if (sweet_q_checking()) {
      GLint w[4] = {0};
      _mesa_GetIntegerv(pname, w);
      for (int i = 0; i < n; i++) {
         if (w[i] != v[i])
            sweet_q_differ("GetIntegerv", pname, i, v[i], w[i]);
      }
   }
}

GLboolean
sweet_q_enabled(GLenum cap)
{
   GET_CURRENT_CONTEXT(ctx);
   GLboolean r;
   if (ctx == NULL)
      return _mesa_IsEnabled(cap);
   switch (cap) {
   case GL_SCISSOR_TEST:
      r = ctx->Scissor.EnableFlags & 1;
      break;
   case GL_BLEND:
      r = ctx->Color.BlendEnabled & 1;
      break;
   case GL_CULL_FACE:
      r = ctx->Polygon.CullFlag;
      break;
   case GL_DEPTH_TEST:
      r = ctx->Depth.Test;
      break;
   case GL_STENCIL_TEST:
      r = ctx->Stencil.Enabled;
      break;
   case GL_DITHER:
      r = ctx->Color.DitherFlag;
      break;
   case GL_POLYGON_OFFSET_FILL:
      r = ctx->Polygon.OffsetFill;
      break;
   case GL_SAMPLE_ALPHA_TO_COVERAGE:
      r = ctx->Multisample.SampleAlphaToCoverage;
      break;
   case GL_SAMPLE_COVERAGE:
      r = ctx->Multisample.SampleCoverage;
      break;
   default:
      return _mesa_IsEnabled(cap);
   }
   if (sweet_q_checking() && !!r != !!_mesa_IsEnabled(cap))
      sweet_q_differ("IsEnabled", cap, 0, r, !r);
   return r;
}

void
sweet_q_attribiv(GLuint index, GLenum pname, GLint *v)
{
   GET_CURRENT_CONTEXT(ctx);
   if (ctx == NULL || index >= ctx->Const.Program[MESA_SHADER_VERTEX].MaxAttribs) {
      _mesa_GetVertexAttribiv(index, pname, v);
      return;
   }
   const struct gl_vertex_array_object *vao = ctx->Array.VAO;
   const struct gl_array_attributes *a = &vao->VertexAttrib[VERT_ATTRIB_GENERIC(index)];
   switch (pname) {
   case GL_VERTEX_ATTRIB_ARRAY_ENABLED:
      v[0] = !!(vao->Enabled & VERT_BIT_GENERIC(index));
      break;
   case GL_VERTEX_ATTRIB_ARRAY_SIZE:
      v[0] = a->Format.User.Bgra ? GL_BGRA : a->Format.User.Size;
      break;
   case GL_VERTEX_ATTRIB_ARRAY_STRIDE:
      v[0] = a->Stride;
      break;
   case GL_VERTEX_ATTRIB_ARRAY_TYPE:
      v[0] = a->Format.User.Type;
      break;
   case GL_VERTEX_ATTRIB_ARRAY_NORMALIZED:
      v[0] = a->Format.User.Normalized;
      break;
   case GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING: {
      const struct gl_buffer_object *b = vao->BufferBinding[a->BufferBindingIndex].BufferObj;
      v[0] = b ? b->Name : 0;
      break;
   }
   default:
      _mesa_GetVertexAttribiv(index, pname, v);
      return;
   }
   if (sweet_q_checking()) {
      GLint w[4] = {0};
      _mesa_GetVertexAttribiv(index, pname, w);
      if (w[0] != v[0])
         sweet_q_differ("GetVertexAttribiv", index, pname, v[0], w[0]);
   }
}

void
sweet_q_attribptr(GLuint index, GLenum pname, void **v)
{
   GET_CURRENT_CONTEXT(ctx);
   if (ctx == NULL || index >= ctx->Const.Program[MESA_SHADER_VERTEX].MaxAttribs ||
       pname != GL_VERTEX_ATTRIB_ARRAY_POINTER) {
      _mesa_GetVertexAttribPointerv(index, pname, v);
      return;
   }
   *v = (void *)ctx->Array.VAO->VertexAttrib[VERT_ATTRIB_GENERIC(index)].Ptr;
}

void
sweet_q_bool(GLenum pname, GLboolean *v)
{
   GET_CURRENT_CONTEXT(ctx);
   if (ctx == NULL || pname != GL_COLOR_WRITEMASK) {
      _mesa_GetBooleanv(pname, v);
      return;
   }
   for (int i = 0; i < 4; i++)
      v[i] = GET_COLORMASK_BIT(ctx->Color.ColorMask, 0, i);
   if (sweet_q_checking()) {
      GLboolean w[4] = {0};
      _mesa_GetBooleanv(pname, w);
      for (int i = 0; i < 4; i++) {
         if (!!w[i] != !!v[i])
            sweet_q_differ("GetBooleanv", pname, i, v[i], w[i]);
      }
   }
}

void
sweet_q_fbatt(GLenum target, GLenum att, GLenum pname, GLint *v)
{
   GET_CURRENT_CONTEXT(ctx);
   const struct gl_framebuffer *fb = ctx == NULL ? NULL : target == GL_READ_FRAMEBUFFER ? ctx->ReadBuffer :
      target == GL_FRAMEBUFFER || target == GL_DRAW_FRAMEBUFFER ? ctx->DrawBuffer : NULL;
   if (fb == NULL || fb->Name == 0 || att != GL_COLOR_ATTACHMENT0) {
      _mesa_GetFramebufferAttachmentParameteriv(target, att, pname, v);
      return;
   }
   const struct gl_renderbuffer_attachment *a = &fb->Attachment[BUFFER_COLOR0];
   if (pname == GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE) {
      v[0] = a->Type;
   } else if (pname == GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME && a->Type == GL_TEXTURE) {
      v[0] = a->Texture->Name;
   } else if (pname == GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME && a->Type == GL_RENDERBUFFER) {
      v[0] = a->Renderbuffer->Name;
   } else {
      _mesa_GetFramebufferAttachmentParameteriv(target, att, pname, v);
      return;
   }
   if (sweet_q_checking()) {
      GLint w = 0;
      _mesa_GetFramebufferAttachmentParameteriv(target, att, pname, &w);
      if (w != v[0])
         sweet_q_differ("GetFramebufferAttachmentParameteriv", target, pname, v[0], w);
   }
}
'''
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('mesa-fixup: src/mesa/main/get.c')

# Round 168 (speed): every uniform variable starts on a vec4 boundary. Midgard reads a uniform from a register only if its
# address is a multiple of 16 (mir_is_pushable_ubo), else with a load each time; Mesa packs them without gaps, so one vec2 or
# float in front (sgl_fb_scale, sgl_rect_scale, noise_scale) made loads of all that follow. Only the start of a variable moves:
# elements of arrays and matrices and members of structures keep the packing the shader's own offsets count on.
edit('src/compiler/glsl/gl_nir_link_uniforms.c', [
    ("""   if (consts->PackedDriverUniformStorage) {
      for (unsigned i = 0; i < num_params; i++) {
""", """   if (consts->PackedDriverUniformStorage) {
      if (!glsl_type_is_struct_or_ifc(glsl_without_array(state->current_var->type))) {
         while (params->NumParameterValues % 4 != 0)
            params->ParameterValues[params->NumParameterValues++].u = 0;
      }
      for (unsigned i = 0; i < num_params; i++) {
""")])

# round 169, test builds only (SGL_DEFS=-DSGL_MEMLAT): what Mesa's part of a draw goes to ("sweetgl: WM", printed by memlat.h), and
# what writes to a buffer of the GPU cost (its memory is not cached)
if 'SGL_MEMLAT' in os.environ.get('SGL_DEFS', ''):
    edit('src/mesa/state_tracker/st_draw.c', [
        ("""void
st_prepare_draw(struct gl_context *ctx, const st_state_bitset state_mask)
{
   struct st_context *st = ctx->st;
""", """extern void ml_mark(int i);
void
st_prepare_draw(struct gl_context *ctx, const st_state_bitset state_mask)
{
   struct st_context *st = ctx->st;
   ml_mark(0);
"""),
        ("""   st_validate_state(st, state_mask);
   st_context_add_work(st);
""", """   st_validate_state(st, state_mask);
   st_context_add_work(st);
   ml_mark(1);
""")])
    p = M + '/src/gallium/drivers/panfrost/pan_cmdstream.c'
    s = open(p, encoding='utf-8').read()
    def one(a, b, n=1):
        global s
        assert s.count(a) == n, (s.count(a), a)
        s = s.replace(a, b)
    one("""   ctx->draw_calls++;

   if (indirect && indirect->buffer) {""", """   ctx->draw_calls++;
   ml_mark(2);

   if (indirect && indirect->buffer) {""")
    one("""   panfrost_update_active_prim(ctx, info);

   /* Take into account a negative bias */""", """   ml_mark(3);
#if PAN_ARCH == 4
   {
      extern uint64_t ml_ticks(void);
      extern double ml_nc[4];
      static unsigned k;
      if (++k % 4096 == 0) {
         struct pan_ptr t = pan_pool_alloc_aligned(&batch->pool.base, 4096, 64);
         volatile uint32_t *w = t.cpu;
         volatile uint64_t *d = t.cpu;
         uint64_t a = ml_ticks(), x = 0;
         for (int i = 0; i < 1024; i++) w[i] = i;
         uint64_t b = ml_ticks();
         for (int i = 0; i < 1024; i++) w[(i * 5) & 1023] = i;
         uint64_t c = ml_ticks();
         for (int i = 0; i < 256; i++) x += d[i * 2];
         uint64_t e = ml_ticks();
         memset(t.cpu, (int)x, 4096);
         __asm__ volatile("" ::: "memory");
         uint64_t f = ml_ticks();
         ml_nc[0] = (b - a) / 26.0; ml_nc[1] = (c - b) / 26.0; ml_nc[2] = (e - c) / 26.0; ml_nc[3] = (f - e) / 26.0;
         ml_mark(31);
      }
   }
#endif
   panfrost_update_active_prim(ctx, info);

   /* Take into account a negative bias */""")
    one("""   panfrost_statistics_record(ctx, info, draw);

   panfrost_update_state_3d(batch);
   panfrost_update_shader_state(batch, MESA_SHADER_VERTEX);
   panfrost_update_shader_state(batch, MESA_SHADER_FRAGMENT);
   panfrost_clean_state_3d(ctx);
""", """   panfrost_statistics_record(ctx, info, draw);

   ml_mark(4);
   panfrost_update_state_3d(batch);
   ml_mark(5);
   panfrost_update_shader_state(batch, MESA_SHADER_VERTEX);
   ml_mark(6);
   panfrost_update_shader_state(batch, MESA_SHADER_FRAGMENT);
   panfrost_clean_state_3d(ctx);
   ml_mark(7);
""")
    one("""                                    info->mode == MESA_PRIM_POINTS);
#endif
""", """                                    info->mode == MESA_PRIM_POINTS);
#endif
   ml_mark(8);
""")
    one("""      JOBX(launch_draw)(batch, info, drawid_offset, draw, vertex_count);
""", """      JOBX(launch_draw)(batch, info, drawid_offset, draw, vertex_count);
   ml_mark(9);
""")
    one("""      batch->textures[st] = panfrost_emit_texture_descriptors(batch, st);
   }
""", """      batch->textures[st] = panfrost_emit_texture_descriptors(batch, st);
   }
   ml_mark(11 + (st == MESA_SHADER_FRAGMENT ? 5 : 0));
""")
    one("""      batch->samplers[st] = panfrost_emit_sampler_descriptors(batch, st);
   }
""", """      batch->samplers[st] = panfrost_emit_sampler_descriptors(batch, st);
   }
   ml_mark(12 + (st == MESA_SHADER_FRAGMENT ? 5 : 0));
""")
    one("""         &batch->nr_push_uniforms[st]);
   }

#if PAN_ARCH <= 7
""", """         &batch->nr_push_uniforms[st]);
   }
   ml_mark(13 + (st == MESA_SHADER_FRAGMENT ? 5 : 0));

#if PAN_ARCH <= 7
""")
    one("""      batch->rsd[st] = panfrost_emit_frag_shader_meta(batch);
   }
""", """      batch->rsd[st] = panfrost_emit_frag_shader_meta(batch);
   }
   ml_mark(14 + (st == MESA_SHADER_FRAGMENT ? 5 : 0));
""")
    i = s.index('\nstatic', s.rindex('#include "'))
    s = s[:i] + '\nextern void ml_mark(int i);\n' + s[i:]
    open(p, 'w', encoding='utf-8', newline='\n').write(s)

