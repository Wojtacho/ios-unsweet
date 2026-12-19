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
extern uint32_t sweet_nopreload_n;      /* passes that skipped the preload (sweet_drm_pan.c prints it) */

#endif
