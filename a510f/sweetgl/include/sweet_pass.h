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
};

extern struct sweet_cover sweet_cover;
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
};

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

#endif
