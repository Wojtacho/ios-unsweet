/*
 * A510F sweetgl round 112: render passes on big targets (at least 1M pixels:
 * the 1080x1920 screen, 1242x2208 layers). Each pass on Midgard loads
 * (preload) and stores its whole draw extent, so a frame's screen target
 * split into ~4 passes costs ~4 full-screen load/stores. Mesa's pan_job.c
 * (mesa-fixup.py) fills this per pass with the reason the pass ended;
 * sweet_drm_pan.c prints and clears it with the 2 s stats window.
 */
#ifndef SWEET_PASS_H
#define SWEET_PASS_H

#include <stdint.h>

#define SWEET_PASS_ROWS 12

struct sweet_pass_row {
	const char *why;                /* string literal (compared by pointer) */
	uint16_t w, h;                  /* the target */
	uint16_t rw, rh;                /* the batch that caused the flush (dependency flushes), else 0 */
	uint32_t n, preload, clear, full, draws;
	uint64_t px;                    /* draw extent pixels, summed */
};

struct sweet_pass_stats {
	uint32_t n, dropped;
	struct sweet_pass_row r[SWEET_PASS_ROWS];
};

extern struct sweet_pass_stats sweet_pass_stats;

/*
 * Round 113: the current draw's window rectangle when it is one quad that
 * covers it without a hole (eagl.c sets it just before the draw and clears
 * it after); Mesa's first draw of a batch turns it into "no preload".
 */
struct sweet_cover {
	int valid;
	float x0, y0, x1, y1;
	int region;                     /* round 145: fills its scissor box, and all earlier draws of the batch are inside it */
};

extern struct sweet_cover sweet_cover;

/* round 149: what Mesa did with the last sweet_cover.region draw */
struct sweet_region {
	int seen;                       /* 1 dropped the draws under it, 2 the batch's first draw, 3 nothing to drop, 4 refused */
	unsigned why;                   /* refused: bits, see sweet_region_note in mesa-fixup.py */
	unsigned draws, jobs, b[4], s[4];       /* the batch: draws, droppable ones, its box; the scissor (min x y, max x y) */
};
extern struct sweet_region sweet_region;
extern uint32_t sweet_dead_draws;       /* round 127: draws made NULL jobs by a later opaque full cover */
extern uint32_t sweet_nopreload_n;      /* passes that skipped the preload (sweet_drm_pan.c prints it) */

/*
 * Round 122: draws that need a Midgard blend shader (Mesa pan_context.c
 * panfrost_get_blend: the format is not fixed-function blendable, a float
 * target, alpha-to-one, several blend constants, or an equation the
 * fixed-function blender cannot do). A blend shader runs per pixel after the
 * fragment shader and is slow on Midgard. sweet_drm_pan.c prints and clears
 * the rows with the stats window; the first combinations are logged once.
 */
#define SWEET_BLEND_ROWS 8

struct sweet_blend_row {
	uint16_t fmt, w, h;
	uint8_t enabled, opaque, func, src, dst, ff;
	uint32_t n;
};

extern struct sweet_blend_row sweet_blend_rows[SWEET_BLEND_ROWS];

/*
 * Round 123: the render pass whose fragment job is submitted next (Mesa
 * pan_job.c sets it just before the submit, sweet_drm_pan.c takes it with
 * the fragment job). With the kernel's per-job GPU time (shared page v2)
 * sweetgl adds up GPU time per kind of pass: "sweetgl: PASSGPU".
 */
struct sweet_pass_cur {
	int valid;
	uint16_t w, h, rw, rh;
	uint8_t pre, clr, ext, draws_q;
	uint32_t draws;
	const char *why;
	uint32_t tag;                   /* round 124: a profiled single draw (session << 12 | index), else 0 */
	uint64_t uid;                   /* round 139: the batch (sweet_draw_uid of its draws) */
};

/* round 139: the first draws of the passes on big offscreen targets (eagl.c), by batch uid */
#define SWEET_PASSDRAWS 64
#define SWEET_PASSDRAW_N 8
struct sweet_passdraw {
	uint64_t uid;
	uint32_t n;
	struct sweet_pd { int16_t x, y; uint16_t w, h, prog, tw, th; uint8_t blend, fn; } d[SWEET_PASSDRAW_N];
};
extern struct sweet_passdraw sweet_passdraw[SWEET_PASSDRAWS];

extern struct sweet_pass_cur sweet_pass_cur;
extern uint32_t sweet_draw_tag;         /* round 124: eagl.c sets it around a profiled draw's flush */

/* round 125: the compiled fragment shader of a profiled draw (Mesa fills it when want is set) */
struct sweet_draw_fs {
	int want, valid;
	uint32_t inst, bundles, quadwords, regs, threads, loops, spills, fills, tls;
	uint8_t fbread, discard, early_z, blendsh;
};
extern struct sweet_draw_fs sweet_draw_fs;
extern uint32_t sweet_blend_n, sweet_blend_dropped;
extern __thread unsigned sweet_blend_wrc;  /* round 126: work registers of the draw's blend shaders */

/*
 * Round 134: open batches, for eagl.c's framebuffer-fetch draws that read
 * the target's memory instead of the tile buffer. A pixel that no earlier
 * draw of the open batch touched still holds in memory exactly what the
 * pass preloads into the tile buffer (a tile is written back only after
 * all of its fragments ran). Mesa pan_job.c gives each batch a row (uid,
 * render target 0's resource, draws, color 0 cleared) from init to
 * cleanup; pan_cmdstream.c counts the draws and leaves the thread's last
 * draw's batch, count and target in sweet_draw_*.
 */
#define SWEET_LIVE_ROWS 128

struct sweet_live_row {
	uint64_t uid;                   /* 0: free */
	const void *rt;                 /* pipe_resource of cbufs[0], NULL: none */
	uint32_t draws;
	uint32_t clear;                 /* color 0 cleared */
};

extern struct sweet_live_row sweet_live[SWEET_LIVE_ROWS];
extern uint64_t sweet_live_uid;         /* the last uid handed out */
extern uint32_t sweet_live_lost;        /* batches that found no free row */
extern __thread uint32_t sweet_draw_seq;
extern __thread uint64_t sweet_draw_uid;
extern __thread uint32_t sweet_draw_n;
extern __thread const void *sweet_draw_rt;

/* 1: rt's only open batch is uid with exactly draws draws and no clear; 0: no open batch on rt; < 0: other */
int sweet_live_probe(const void *rt, uint64_t uid, uint32_t draws);
/* the resource of GL texture tex in the current context (Mesa texobj.c), NULL: none */
void *sweet_tex_resource(unsigned tex);

/*
 * Round 137: the open batch that renders into texture tex stays open over
 * frame flushes until something reads or writes the texture (1), or there is
 * no such batch (0). Counters: batches dropped by a full clear, and how many
 * of them were waiting like this.
 */
int sweet_lazy_writer(unsigned tex);
extern uint32_t sweet_clear_dropped, sweet_lazy_dropped;

/*
 * Round 144: drop the open batch that renders into texture tex (1), or
 * there is none that may be dropped (0). lazy: only one that waits as above.
 */
int sweet_kill_writer(unsigned tex, int lazy);
extern uint32_t sweet_kill_why; /* round 156: why it was refused: 1 no batch, 2 closed, 4 other effects, 8 another target, 16 not waiting */

/*
 * Round 157: w x h pixels (4 bytes each) of 32-bit texture tex as they are in
 * memory now, without waiting for the GPU: only for one drawn frames ago.
 * 0: not possible (another format, an open batch draws into it).
 */
int sweet_peek(unsigned tex, int x, int y, int w, int h, void *out);

#endif
