/*
 * A510F sweetgl: libdrm + panfrost DRM emulation for Mesa on iOS.
 *
 * Mesa's panfrost driver (src/panfrost/lib/kmod/panfrost_kmod.c,
 * src/gallium/drivers/panfrost) reaches the kernel only through the libdrm
 * calls in include/xf86drm.h and one mmap (pan_kmod.h os_mmap, redirected by
 * mesa-fixup.py to sweet_drm_bo_map). This file answers them in user space
 * on top of the SweetMali user client (xnu patch 0122):
 *
 *   CREATE_BO            sel 10 [size, flags] -> [handle, gpu va, user va, size]
 *   GEM_CLOSE            sel 11 [handle]
 *   (IOSurface import)   sel 12 [surface id] -> as sel 10
 *   SUBMIT               sel 17 [jc, requirements] -> [sequence number]: the
 *                        kernel's job queue runs it in order, the CPU goes on;
 *                        sel 13 (synchronous) when the queue is off
 *   waits                sel 18 [seq, block] -> [done]: WAIT_BO waits for the
 *                        last job that used the bo, syncobjs and sync files
 *                        carry the sequence number of the job that signals them
 *   GET_PARAM            sel 15 [param] -> [value] (panfrost param numbering)
 *   log line             sel 16 (struct input)
 *
 *   MMAP_BO              offset = handle << 32; sweet_drm_bo_map() turns it
 *                        back into the kernel's write-combined user mapping
 *   GET_BO_OFFSET        the bo's GPU VA
 *
 * One device per process; the "fd" is /dev/null. Imported IOSurfaces become
 * prime fds (dups of /dev/null) that drmPrimeFDToHandle maps back.
 */
#include <dlfcn.h>
#include <errno.h>
#include <execinfo.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <mach/thread_info.h>
#include <IOKit/IOKitLib.h>

#include "xf86drm.h"
#include "drm-uapi/panfrost_drm.h"
#include "sweet_drm.h"
#include "sweet_pass.h"

#define SEL_BO_NEW      10
#define SEL_BO_FREE     11
#define SEL_IMPORT      12
#define SEL_SUBMIT      13
#define SEL_PARAM       15
#define SEL_LOG         16
#define SEL_SUBMIT_ASYNC 17
#define SEL_WAIT_SEQ    18
#define SEL_SURF_NATIVE 19      /* round 64: draw a display surface at 1080x1920 */
/*
 * Round 116: IOConnectTrap fast paths (no Mach message; ~75 SweetMali calls
 * per frame cost backboardd ~7 ms of a ~80 ms home-swipe frame, round 115)
 * and the kernel's read-only job queue page: "is job N done?" is a load.
 * Older kernels: trap 3 fails, the selectors stay. SWEETGL_TRAPS=0: off.
 */
#define TRAP_SUBMIT     0       /* (jc, requirements, u64 out[2], display surface ids) */
#define TRAP_WAIT       1       /* (seq, block) */
#define TRAP_FREE       2       /* (handle) */
#define TRAP_HELLO      3
#define TRAP_FRAME      4       /* round 159: (ticket, 0 issued / 1 its jobs are all queued / 2 are there tickets?) */
#define QPAGE_MAGIC     0x4d515753u

#define QPAGE_JOBS      1024
struct qpage {
	uint32_t magic, version;
	volatile uint64_t done, submitted, failed;
	volatile uint32_t job_us[QPAGE_JOBS];   /* version 2 (round 123): GPU us of job seq at [seq % 1024] */
};
static const struct qpage *qpage;
static int traps;
/*
 * The iOS SDK marks IOConnectTrapN unavailable; the Mach trap behind them
 * (iokit_user_client_trap, libsystem_kernel) takes the same arguments.
 * Looked up at run time: missing -> selectors.
 */
typedef kern_return_t (*trap_fn)(mach_port_t, uint32_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t);
static trap_fn trap6;

struct sbo {
	uint64_t gpu, map, size;
	uint64_t seq;                   /* last queued job that used it */
	uint32_t surf;                  /* round 120: imported display-sized IOSurface id, else 0 */
};

struct prime {
	int fd;
	uint32_t handle;
};

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static io_connect_t conn;
static int dev_fd = -1;
static struct sbo *bos;
static uint32_t nbos;
static struct prime primes[64];
static uint32_t next_syncobj = 1;
/*
 * Job queue state. async: -1 not tried yet, 1 sel 17 works, 0 synchronous
 * (old kernel, sweetmali_async=0 or SWEETGL_SYNC=1). Sequence numbers per
 * syncobj handle, and per exported sync file (fd -> seq). Lock held.
 */
static int async = -1;
static uint64_t last_seq;
static uint64_t *sync_seq;
static uint32_t nsync;
static struct { int fd; uint64_t seq; } sfiles[256];
static uint32_t sfile_next;
static uint32_t submits, failed_submits;

static kern_return_t
ktrap(uint32_t index, uintptr_t a, uintptr_t b, uintptr_t c)
{
	return trap6(conn, index, a, b, c, 0, 0, 0);
}

static kern_return_t
ktrap4(uint32_t index, uintptr_t a, uintptr_t b, uintptr_t c, uintptr_t d)
{
	return trap6(conn, index, a, b, c, d, 0, 0);
}

/*
 * Where frame time goes (logged every 2 s of activity): GPU job time as the
 * kernel measured it, wall time spent in the submit call (the job plus
 * kernel overhead; the CPU waits for it, submits are synchronous), the
 * process's CPU time (user, system: includes the panel copy in SwapEnd) and
 * the jobs by kind. Lock held.
 */
static uint64_t win_t0, win_job_us, win_call_ns, win_max_us;
static uint32_t win_n, win_frag;
static uint32_t win_bo_new, win_bo_close, win_imports;  /* round 50: kernel buffer churn */
uint32_t sweet_drm_win_fbfetch, sweet_drm_win_draws;    /* round 52: eagl.c counts */
struct sweet_pass_stats sweet_pass_stats;               /* round 112: Mesa pan_job.c fills it */
struct sweet_blend_row sweet_blend_rows[SWEET_BLEND_ROWS];      /* round 122: Mesa pan_context.c fills it */
struct sweet_pass_cur sweet_pass_cur;                           /* round 123: Mesa pan_job.c sets it */
uint32_t sweet_draw_tag;                                        /* round 124: eagl.c's draw profiler */
struct sweet_draw_fs sweet_draw_fs;                             /* round 125: its fragment shader */
struct sweet_passdraw sweet_passdraw[SWEET_PASSDRAWS];          /* round 139 */
uint32_t sweet_clear_dropped, sweet_lazy_dropped;                /* round 137: batches a full clear dropped */
uint32_t sweet_kill_why;                                        /* round 156: sweet_pass.h */

/*
 * Round 123: GPU time per kind of render pass. Each fragment submit keeps
 * its pass (sweet_pass_cur) with the job's sequence number; the stats
 * window reads the kernel's per-job GPU time from the queue page and adds
 * it up per class (target, preload, clear, extent, draws, why it ended).
 */
#define PQ_N 2048
static struct { uint64_t seq; struct sweet_pass_cur c; } pq[PQ_N];
static uint32_t pq_head, pq_lost;
#define PC_N 40
static struct pclass { struct sweet_pass_cur c; uint32_t n; uint64_t us; } pcls[PC_N];

static uint8_t
ext_q(uint8_t e)
{
	return e < 10 ? 0 : e < 50 ? 1 : e < 90 ? 2 : 3;
}

static uint8_t
draws_q(uint32_t d)
{
	return d < 4 ? 0 : d < 16 ? 1 : d < 64 ? 2 : 3;
}

/*
 * Round 135: the passes of one frame (up to the screen's flush: a 1080x1920
 * pass ended by "Gallium flush"); a frame with over 60 ms of fragment jobs
 * (a swipe frame has ~23) is logged by target: "sweetgl: SPIKE". The frames
 * that brought the widgets back took 150-240 ms of GPU in ~100 jobs.
 */
#define SP_N 96
static struct {
	uint32_t n, logged;
	uint64_t us;
	struct { uint16_t w, h; uint32_t draws, us; const char *why; uint16_t rw, rh; uint64_t uid; } p[SP_N];
} spk;
static double spk_last = -1.0;
static double fr_now;           /* uptime at the last frame's end; round 154: from 261 s (App Library, 45-58 ms) frames over 42 ms too */

#define FE_N 512
static uint64_t fe[FE_N];       /* the last jobs of the newest frames (told in bulk, many frames later) */
static unsigned fe_head, fe_tail, fe_told;
static void spike_end(void);

/* lock held */
static void
spike_add(const struct sweet_pass_cur *c, uint32_t us)
{
	if (spk.n < SP_N) {
		spk.p[spk.n].w = c->w;
		spk.p[spk.n].h = c->h;
		spk.p[spk.n].draws = c->draws;
		spk.p[spk.n].us = us;
		spk.p[spk.n].why = c->why;
		spk.p[spk.n].rw = c->rw;
		spk.p[spk.n].rh = c->rh;
		spk.p[spk.n].uid = c->uid;
	}
	spk.n++;
	spk.us += us;
	/* round 160: with the worker a frame ends where its last job does (fe): the App Library flushes several times a frame */
	if (spk.n < 400 && (fe_head != 0 ||
	    !(c->w == 1080 && c->h == 1920 && c->why != NULL && strcmp(c->why, "Gallium flush") == 0))) {
		return;
	}
	spike_end();
}

/* lock held: the frame is complete */
static void
spike_end(void)
{
	/* round 160: spread over the run (one in 8 frames), or the warm-up uses all of them */
	if (spk.us >= (fr_now > 261.0 ? 42000u : 60000u) && spk.logged < (fr_now > 261.0 ? 400u : 120u) &&
	    (fe_head != 0 ? fe_tail - fe_told >= 8 : fr_now - spk_last >= 0.3)) {
		fe_told = fe_tail;
		spk.logged++;
		spk_last = fr_now;
		/* by target size: passes, ms, draws; the biggest 10 */
		struct { uint16_t w, h; uint32_t n, draws; uint64_t us; } g[24];
		int ng = 0;
		uint32_t m = spk.n < SP_N ? spk.n : SP_N;
		for (uint32_t i = 0; i < m; i++) {
			int k;
			for (k = 0; k < ng; k++) {
				if (g[k].w == spk.p[i].w && g[k].h == spk.p[i].h) {
					break;
				}
			}
			if (k == ng) {
				if (ng == 24) {
					continue;
				}
				g[ng].w = spk.p[i].w;
				g[ng].h = spk.p[i].h;
				g[ng].n = g[ng].draws = 0;
				g[ng].us = 0;
				ng++;
			}
			g[k].n++;
			g[k].draws += spk.p[i].draws;
			g[k].us += spk.p[i].us;
		}
		char line[640];
		int o = snprintf(line, sizeof(line), "sweetgl: SPIKE frame: %llu ms of fragment jobs in %u passes:",
		    (unsigned long long)(spk.us / 1000), spk.n);
		for (int r = 0; r < 10 && o < (int)sizeof(line) - 48; r++) {
			int b = -1;
			for (int k = 0; k < ng; k++) {
				if (g[k].n != 0 && (b < 0 || g[k].us > g[b].us)) {
					b = k;
				}
			}
			if (b < 0) {
				break;
			}
			o += snprintf(line + o, sizeof(line) - (size_t)o, " %ux%u x%u %llu ms (%u draws);", g[b].w, g[b].h, g[b].n,
			    (unsigned long long)(g[b].us / 1000), g[b].draws);
			g[b].n = 0;
		}
		sweet_drm_log("%s", line);
		/* and the 8 most expensive passes on their own, with why they ended */
		for (int r = 0; r < 8; r++) {
			int b = -1;
			for (uint32_t i = 0; i < m; i++) {
				if (spk.p[i].us != 0 && (b < 0 || spk.p[i].us > spk.p[b].us)) {
					b = (int)i;
				}
			}
			if (b < 0 || spk.p[b].us < 2000) {
				break;
			}
			sweet_drm_log("sweetgl: SPIKE   pass %d: %ux%u %u draws %u us, ended: %s%s%.0u%s%.0u", b, spk.p[b].w, spk.p[b].h,
			    spk.p[b].draws, spk.p[b].us, spk.p[b].why ? spk.p[b].why : "?", spk.p[b].rw ? " by " : "",
			    spk.p[b].rw, spk.p[b].rw ? "x" : "", spk.p[b].rh);
			/* round 139: what a slow offscreen pass draws */
			const struct sweet_passdraw *t = &sweet_passdraw[spk.p[b].uid % SWEET_PASSDRAWS];
			if (spk.p[b].us >= 8000 && spk.p[b].uid != 0 && t->uid == spk.p[b].uid) {
				char dl[640] = "";
				for (uint32_t i = 0; i < t->n && i < SWEET_PASSDRAW_N; i++) {
					size_t l = strlen(dl);
					snprintf(dl + l, sizeof(dl) - l, " | prog %u fn %u blend %u box %d,%d %ux%u tex %ux%u", t->d[i].prog,
					    t->d[i].fn, t->d[i].blend, t->d[i].x, t->d[i].y, t->d[i].w, t->d[i].h, t->d[i].tw, t->d[i].th);
				}
				sweet_drm_log("sweetgl: SPIKE   its draws:%s", dl);
			}
			spk.p[b].us = 0;
		}
	}
	spk.n = 0;
	spk.us = 0;
}

/* lock held */
static void
pq_harvest(void)
{
	if (qpage == NULL || qpage->version < 2) {
		return;
	}
	uint64_t done = qpage->done;
	__asm__ volatile ("dmb ish" : : : "memory");
	/* round 135: oldest first (pq_head is the next slot written), so a frame's passes come in order */
	for (uint32_t k = 0; k < PQ_N; k++) {
		uint32_t i = (pq_head + k) % PQ_N;
		if (pq[i].seq == 0 || pq[i].seq > done) {
			continue;
		}
		if (done - pq[i].seq >= QPAGE_JOBS) {
			pq_lost++;
			pq[i].seq = 0;
			continue;
		}
		uint32_t us = qpage->job_us[pq[i].seq % QPAGE_JOBS];
		const struct sweet_pass_cur *c = &pq[i].c;
		while (fe_tail != fe_head && pq[i].seq > fe[fe_tail % FE_N]) {
			fe_tail++;
			spike_end();
		}
		spike_add(c, us);
		if (c->tag != 0) {
			/* round 124: one profiled draw's own pass */
			sweet_drm_log("sweetgl: DRAWGPU %u#%u: %u us (%ux%u pre %u clr %u ext %u%% draws %u)",
			    c->tag >> 12, c->tag & 0xfff, us, c->w, c->h, c->pre, c->clr, c->ext, c->draws);
		}
		struct pclass *k = NULL, *small = NULL;
		for (int j = 0; j < PC_N && k == NULL; j++) {
			struct pclass *q = &pcls[j];
			if (q->n == 0) {
				k = q;
			} else if (q->c.w == c->w && q->c.h == c->h && q->c.pre == c->pre && q->c.clr == c->clr &&
			    ext_q(q->c.ext) == ext_q(c->ext) && draws_q(q->c.draws) == draws_q(c->draws) &&
			    q->c.why == c->why && q->c.rw == c->rw && q->c.rh == c->rh) {
				k = q;
			}
			if (q->n != 0 && (small == NULL || q->us < small->us)) {
				small = q;
			}
		}
		if (k == NULL) {
			k = small;                      /* full: replace the cheapest class */
			k->n = 0;
			k->us = 0;
		}
		if (k->n == 0) {
			k->c = *c;
		}
		k->n++;
		k->us += us;
		pq[i].seq = 0;
	}
}

/* lock held */
static void
pq_log(void)
{
	pq_harvest();
	uint64_t all = 0;
	for (int j = 0; j < PC_N; j++) {
		all += pcls[j].us;
	}
	if (all == 0) {
		return;
	}
	static const char *const eq[4] = { "<10%", "10-49%", "50-89%", ">=90%" };
	static const char *const dq[4] = { "0-3", "4-15", "16-63", "64+" };
	sweet_drm_log("sweetgl: PASSGPU %llu ms of fragment jobs (lost %u); by pass: target pre clr extent draws why: n x avg us",
	    (unsigned long long)(all / 1000), pq_lost);
	pq_lost = 0;
	for (int r = 0; r < 14; r++) {
		int best = -1;
		for (int j = 0; j < PC_N; j++) {
			if (pcls[j].n != 0 && (best < 0 || pcls[j].us > pcls[best].us)) {
				best = j;
			}
		}
		if (best < 0) {
			break;
		}
		struct pclass *k = &pcls[best];
		sweet_drm_log("sweetgl: PASSGPU   %ux%u pre %u clr %u ext %s draws %s (avg %u) %s%s%.0u%s%.0u: %u x %llu us = %llu ms",
		    k->c.w, k->c.h, k->c.pre, k->c.clr, eq[ext_q(k->c.ext)], dq[draws_q(k->c.draws)], k->c.draws,
		    k->c.why ? k->c.why : "?", k->c.rw ? " by " : "", k->c.rw, k->c.rw ? "x" : "", k->c.rh,
		    k->n, (unsigned long long)(k->us / k->n), (unsigned long long)(k->us / 1000));
		k->n = 0;
	}
	memset(pcls, 0, sizeof(pcls));
}
uint32_t sweet_blend_n, sweet_blend_dropped;
__thread unsigned sweet_blend_wrc;                          /* round 126 */
struct sweet_cover sweet_cover;
struct sweet_region sweet_region;                         /* round 113: eagl.c -> Mesa */
uint32_t sweet_nopreload_n;
uint32_t sweet_dead_draws;                                  /* round 127 */
struct sweet_live_row sweet_live[SWEET_LIVE_ROWS];          /* round 134 */
uint64_t sweet_live_uid;
uint32_t sweet_live_lost;
__thread uint32_t sweet_draw_seq;
__thread uint64_t sweet_draw_uid;
__thread uint32_t sweet_draw_n;
__thread const void *sweet_draw_rt;

int
sweet_live_probe(const void *rt, uint64_t uid, uint32_t draws)
{
	if (rt == NULL || __atomic_load_n(&sweet_live_lost, __ATOMIC_RELAXED) != 0) {
		return -1;
	}
	int found = 0;
	for (int i = 0; i < SWEET_LIVE_ROWS; i++) {
		struct sweet_live_row *r = &sweet_live[i];
		uint64_t u = __atomic_load_n(&r->uid, __ATOMIC_ACQUIRE);
		if (u == 0 || r->rt != rt) {
			continue;
		}
		if (u != uid) {
			return -2;
		}
		if (r->draws != draws) {
			return -3;
		}
		if (r->clear != 0) {
			return -4;
		}
		found = 1;
	}
	return found;
}
static struct rusage win_ru;

static uint64_t
now_ns(void)
{
	static mach_timebase_info_data_t tb;
	if (tb.denom == 0) {
		mach_timebase_info(&tb);
	}
	return mach_absolute_time() * tb.numer / tb.denom;
}

static uint64_t
tv_us(struct timeval t)
{
	return (uint64_t)t.tv_sec * 1000000u + (uint64_t)t.tv_usec;
}

/*
 * Round 119: CPU time per thread of this process (backboardd) since the last
 * window, busiest 6: is CoreAnimation's render thread the serial limit?
 * "sweetgl: THREADS in N ms: name cpu ms (sys ms) pri P; ..."
 */
#define THR_MAX 128
static struct { uint64_t id, ns, sys; } thr_prev[THR_MAX];
static int thr_n;
static uint64_t thr_t;

static void
thread_cpu_log(void)
{
	thread_act_array_t th = NULL;
	mach_msg_type_number_t n = 0;
	if (task_threads(mach_task_self(), &th, &n) != KERN_SUCCESS) {
		return;
	}
	static struct { uint64_t id, ns, sys; } cur[THR_MAX];
	struct { uint64_t d, sys; int pri; char name[28]; } top[6];
	int ncur = 0, ntop = 0;
	memset(top, 0, sizeof(top));
	for (mach_msg_type_number_t i = 0; i < n; i++) {
		thread_extended_info_data_t ei;
		thread_identifier_info_data_t ii;
		mach_msg_type_number_t c1 = THREAD_EXTENDED_INFO_COUNT, c2 = THREAD_IDENTIFIER_INFO_COUNT;
		if (thread_info(th[i], THREAD_EXTENDED_INFO, (thread_info_t)&ei, &c1) == KERN_SUCCESS &&
		    thread_info(th[i], THREAD_IDENTIFIER_INFO, (thread_info_t)&ii, &c2) == KERN_SUCCESS) {
			uint64_t ns = ei.pth_user_time + ei.pth_system_time;
			if (ncur < THR_MAX) {
				cur[ncur].id = ii.thread_id;
				cur[ncur].ns = ns;
				cur[ncur].sys = ei.pth_system_time;
				ncur++;
			}
			for (int k = 0; k < thr_n; k++) {
				if (thr_prev[k].id != ii.thread_id || ns <= thr_prev[k].ns) {
					continue;
				}
				uint64_t d = ns - thr_prev[k].ns;
				uint64_t sd = ei.pth_system_time > thr_prev[k].sys ? ei.pth_system_time - thr_prev[k].sys : 0;
				int at = ntop < 6 ? ntop++ : 5;
				if (at == 5 && top[5].d >= d) {
					break;
				}
				while (at > 0 && top[at - 1].d < d) {
					top[at] = top[at - 1];
					at--;
				}
				top[at].d = d;
				top[at].sys = sd;
				top[at].pri = ei.pth_curpri;
				const char *nm = ei.pth_name[0] ? ei.pth_name : "?";
				nm += strncmp(nm, "com.apple.", 10) == 0 ? 10 : 0;
				snprintf(top[at].name, sizeof(top[at].name), "%s", nm);
				break;
			}
		}
		mach_port_deallocate(mach_task_self(), th[i]);
	}
	vm_deallocate(mach_task_self(), (vm_address_t)th, n * sizeof(th[0]));
	memcpy(thr_prev, cur, (size_t)ncur * sizeof(cur[0]));
	thr_n = ncur;
	uint64_t t = now_ns(), span = thr_t ? t - thr_t : 0;
	thr_t = t;
	if (span == 0 || ntop == 0) {
		return;
	}
	char line[190];
	int o = 0;
	for (int i = 0; i < ntop && o < (int)sizeof(line) - 1; i++) {
		o += snprintf(line + o, sizeof(line) - (size_t)o, "%s%.20s %llu (%llu) p%d", i ? "; " : "", top[i].name,
		    (unsigned long long)(top[i].d / 1000000u), (unsigned long long)(top[i].sys / 1000000u), top[i].pri);
	}
	sweet_drm_log("sweetgl: THREADS %u in %llu ms, CPU ms (sys): %s", (unsigned)n,
	    (unsigned long long)(span / 1000000u), line);
}

static void
win_account(uint32_t req, uint64_t job_us, uint64_t call_ns)
{
	uint64_t t = now_ns();
	if (win_t0 == 0) {
		win_t0 = t;
		getrusage(RUSAGE_SELF, &win_ru);
	}
	win_n++;
	win_frag += (req & PANFROST_JD_REQ_FS) != 0;
	win_job_us += job_us;
	win_call_ns += call_ns;
	if (job_us > win_max_us) {
		win_max_us = job_us;
	}
	uint64_t span = t - win_t0;
	if (span < 2000000000ull) {
		return;
	}
	struct rusage ru;
	getrusage(RUSAGE_SELF, &ru);
	uint64_t usr = tv_us(ru.ru_utime) - tv_us(win_ru.ru_utime);
	uint64_t sys = tv_us(ru.ru_stime) - tv_us(win_ru.ru_stime);
	uint64_t span_ms = span / 1000000u;
	sweet_drm_log("sweetgl: time %llu ms: %u jobs (%u fragment), GPU %llu ms (max job %llu ms), "
	    "in submit %llu ms, CPU user %llu ms sys %llu ms, bo new %u close %u, surface imports %u, draws %u, fbfetch flushes %u",
	    (unsigned long long)span_ms, win_n, win_frag, (unsigned long long)(win_job_us / 1000),
	    (unsigned long long)(win_max_us / 1000), (unsigned long long)(win_call_ns / 1000000u),
	    (unsigned long long)(usr / 1000), (unsigned long long)(sys / 1000), win_bo_new, win_bo_close, win_imports,
	    sweet_drm_win_draws, sweet_drm_win_fbfetch);
	/* round 112: render passes on big targets by the reason they ended */
	if (sweet_pass_stats.n != 0) {
		sweet_drm_log("sweetgl: PASS %u passes on big targets (%u not listed, %u skipped the preload, %u hidden draws dropped); per reason: target n preload clear full avg-extent%% draws",
		    sweet_pass_stats.n, sweet_pass_stats.dropped, sweet_nopreload_n, sweet_dead_draws);
		sweet_nopreload_n = 0;
		sweet_dead_draws = 0;
		for (int i = 0; i < SWEET_PASS_ROWS; i++) {
			const struct sweet_pass_row *r = &sweet_pass_stats.r[i];
			if (r->n == 0) {
				continue;
			}
			uint64_t area = (uint64_t)r->w * r->h * r->n;
			sweet_drm_log("sweetgl: PASS   %ux%u n %u pre %u clr %u full %u ext %u%% draws %u | %s%s%.0u%s%.0u",
			    r->w, r->h, r->n, r->preload, r->clear, r->full,
			    (unsigned)(area ? r->px * 100 / area : 0), r->draws, r->why ? r->why : "?",
			    r->rw ? " by " : "", r->rw, r->rw ? "x" : "", r->rh);
		}
		memset(&sweet_pass_stats, 0, sizeof(sweet_pass_stats));
	}
	/* round 122: draws with a Midgard blend shader */
	if (sweet_blend_n != 0) {
		char line[200];
		int o = 0;
		for (int i = 0; i < SWEET_BLEND_ROWS && o < (int)sizeof(line) - 40; i++) {
			const struct sweet_blend_row *r = &sweet_blend_rows[i];
			if (r->n != 0) {
				o += snprintf(line + o, sizeof(line) - o, "%s fmt %u %ux%u b%u o%u %u/%u/%u x%u",
				    o ? ";" : "", r->fmt, r->w, r->h, r->enabled, r->opaque, r->func, r->src, r->dst, r->n);
			}
		}
		sweet_drm_log("sweetgl: BLENDSH %u draws (%u not listed):%s", sweet_blend_n, sweet_blend_dropped, line);
		memset(sweet_blend_rows, 0, sizeof(sweet_blend_rows));
		sweet_blend_n = sweet_blend_dropped = 0;
	}
	pq_log();
	thread_cpu_log();
	win_bo_new = win_bo_close = win_imports = 0;
	sweet_drm_win_draws = sweet_drm_win_fbfetch = 0;
	win_t0 = 0;
	win_n = win_frag = 0;
	win_job_us = win_call_ns = win_max_us = 0;
}

static void connect_dev(void);

/*
 * Round 148: what each frame of a swipe spent its time on. "sweetgl: FRAMES
 * T s:" then per frame, in ms: i = from the last frame's glFlush to this
 * frame's first GL call (swap, vsync tick, commit), r = CA records it,
 * f = glFlush waits for the worker, g = GPU time of its jobs, q = frames the
 * GPU had not finished when it began / when it was submitted. From 183 s
 * (the measured phases) to 330 s. All callers hold the worker's lock.
 * Round 159: f = glFlush waits for the worker to end the frame BEFORE this
 * one, w = the worker's time for this frame, without its waiting for calls;
 * q0 and q1 count the frames the worker still has, too. `to`: the frame's
 * last job (the worker noted it).
 */
static struct { uint64_t from, to; float i, r, f, w; uint8_t q0, q1; } fr_p[16];
static unsigned fr_head, fr_tail;       /* frames put in / told */
static char fr_line[240];

unsigned
sweet_frame_ahead(void)
{
	uint64_t done = qpage != NULL ? qpage->done : UINT64_MAX;
	unsigned n = 0;
	for (unsigned k = fr_tail; k != fr_head; k++) {
		n += fr_p[k % 16].to > done;
	}
	return n;
}

/* round 159: frame tickets: 1 this kernel has them, 0 it does not, -1 no GPU service yet */
int
sweet_drm_tickets(void)
{
	pthread_mutex_lock(&lock);
	if (!conn) {
		connect_dev();
	}
	/* xnu answers a trap number the kernel does not have with success: stage 3 is refused by one that has tickets */
	int r = !conn ? -1 : traps && ktrap(TRAP_FRAME, 0, 2, 0) == KERN_SUCCESS && ktrap(TRAP_FRAME, 0, 3, 0) != KERN_SUCCESS;
	pthread_mutex_unlock(&lock);
	return r;
}

/* flush k was issued (the display thread, before its swap), or its jobs are all queued (the worker) */
void
sweet_drm_ticket(uint64_t k, int submitted)
{
	ktrap(TRAP_FRAME, (uintptr_t)k, submitted ? 1u : 0u, 0);
}

/* the newest job this process queued: a frame ends with it */
uint64_t
sweet_drm_last_job(void)
{
	pthread_mutex_lock(&lock);
	uint64_t s = last_seq;
	if (fe_head - fe_tail >= FE_N) {
		fe_tail++;
	}
	fe[fe_head++ % FE_N] = s;         /* asked once a frame, right after its flush */
	pthread_mutex_unlock(&lock);
	return s;
}

void
sweet_frame_mark(double t0, unsigned ahead0, double tf, double tr, unsigned ahead1, uint64_t to, double busy)
{
	static double last_tr;
	static uint64_t last_to;
	double idle = last_tr != 0 ? (t0 - last_tr) * 1e3 : 0;
	last_tr = tr;
	fr_now = tr;
	uint64_t from = last_to;
	last_to = to;
	if (qpage == NULL || qpage->version < 2 || tr < 183.0 || tr > 330.0) {
		fr_tail = fr_head;
		return;
	}
	uint64_t done = qpage->done;
	__asm__ volatile ("dmb ish" : : : "memory");
	while (fr_tail != fr_head && (fr_p[fr_tail % 16].to <= done || fr_head - fr_tail == 16)) {
		uint64_t us = 0;
		unsigned k = fr_tail++ % 16;
		for (uint64_t q = fr_p[k].from + 1; q <= fr_p[k].to && done - q < QPAGE_JOBS; q++) {
			us += qpage->job_us[q % QPAGE_JOBS];
		}
		size_t l = strlen(fr_line);
		if (l == 0) {
			snprintf(fr_line, sizeof(fr_line), "sweetgl: FRAMES %.2f s:", tr);
			l = strlen(fr_line);
		}
		snprintf(fr_line + l, sizeof(fr_line) - l, " i%.0fr%.0ff%.0fg%.0fq%u%uw%.0f", fr_p[k].i, fr_p[k].r, fr_p[k].f,
		    us * 1e-3, fr_p[k].q0, fr_p[k].q1, fr_p[k].w);
		if (l > 185) {
			sweet_drm_log("%s", fr_line);
			fr_line[0] = 0;
		}
	}
	unsigned k = fr_head++ % 16;
	fr_p[k].from = from;
	fr_p[k].to = to;
	fr_p[k].i = idle > 999 ? 999 : (float)idle;
	fr_p[k].r = (float)((tf - t0) * 1e3);
	fr_p[k].f = (float)((tr - tf) * 1e3);
	fr_p[k].q0 = ahead0 > 9 ? 9 : (uint8_t)ahead0;
	fr_p[k].q1 = ahead1 > 9 ? 9 : (uint8_t)ahead1;
	fr_p[k].w = busy > 0.999 ? 999 : (float)(busy * 1e3);
}

void
sweet_drm_log(const char *fmt, ...)
{
	char line[240];
	va_list ap;
	va_start(ap, fmt);
	int n = vsnprintf(line, sizeof(line), fmt, ap);
	va_end(ap);
	if (n < 0) {
		return;
	}
	if (n >= (int)sizeof(line)) {
		n = sizeof(line) - 1;
	}
	io_connect_t c = conn;
	if (!c) {
		/* early messages (library constructor): open SweetMali now */
		pthread_mutex_lock(&lock);
		if (!conn) {
			connect_dev();
		}
		pthread_mutex_unlock(&lock);
		c = conn;
	}
	if (c) {
		(void)IOConnectCallStructMethod(c, SEL_LOG, line, (size_t)n + 1, NULL, NULL);
	}
}

/* Lock held. The GPU service comes up during boot: callers may retry. */
static void
connect_dev(void)
{
	io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("SweetMali"));
	if (svc == 0) {
		return;
	}
	kern_return_t kr = IOServiceOpen(svc, mach_task_self(), 0, &conn);
	IOObjectRelease(svc);
	if (kr != KERN_SUCCESS) {
		conn = 0;
		return;
	}
	uint64_t in = DRM_PANFROST_PARAM_GPU_PROD_ID, out = 0;
	uint32_t n = 1;
	if (IOConnectCallScalarMethod(conn, SEL_PARAM, &in, 1, &out, &n) != KERN_SUCCESS) {
		IOServiceClose(conn);
		conn = 0;
		return;
	}
	dev_fd = open("/dev/null", O_RDWR | O_CLOEXEC);
	sweet_drm_log("sweetgl: SweetMali open, GPU product 0x%llx", (unsigned long long)out);
	const char *e = getenv("SWEETGL_TRAPS");
	if (e != NULL && e[0] == '0') {
		sweet_drm_log("sweetgl: kernel traps off (SWEETGL_TRAPS=0)");
		return;
	}
	const char *how = "iokit_user_client_trap";
	trap6 = (trap_fn)dlsym(RTLD_DEFAULT, how);
	if (trap6 == NULL) {
		how = "IOConnectTrap6";
		trap6 = (trap_fn)dlsym(RTLD_DEFAULT, how);
	}
	if (trap6 == NULL) {
		sweet_drm_log("sweetgl: no trap entry point found: selectors");
		return;
	}
	kern_return_t hk = ktrap(TRAP_HELLO, 0, 0, 0);
	if (hk != KERN_SUCCESS) {
		sweet_drm_log("sweetgl: no kernel traps (0x%x, older kernel?): selectors", hk);
		return;
	}
	mach_vm_address_t a = 0;
	mach_vm_size_t sz = 0;
	kern_return_t mk = IOConnectMapMemory64(conn, 0, mach_task_self(), &a, &sz, kIOMapAnywhere | kIOMapReadOnly);
	if (mk == KERN_SUCCESS && sz >= sizeof(struct qpage) && ((const struct qpage *)(uintptr_t)a)->magic == QPAGE_MAGIC) {
		qpage = (const struct qpage *)(uintptr_t)a;
	}
	traps = 1;
	sweet_drm_log("sweetgl: kernel traps on (%s), queue page %s (0x%x)", how, qpage != NULL ? "mapped" : "NOT mapped", mk);
}

int
sweet_drm_open(void)
{
	pthread_mutex_lock(&lock);
	if (!conn) {
		connect_dev();
	}
	int fd = conn && dev_fd >= 0 ? dup(dev_fd) : -1;
	pthread_mutex_unlock(&lock);
	return fd;
}

/* Lock held: the bo for a handle, or NULL. */
static struct sbo *
sbo(uint32_t handle)
{
	return handle >= 1 && handle <= nbos && bos[handle - 1].size ? &bos[handle - 1] : NULL;
}

/* Lock held. */
static int
sbo_add(uint32_t handle, uint64_t gpu, uint64_t map, uint64_t size)
{
	if (handle == 0) {
		return -EINVAL;
	}
	if (handle > nbos) {
		uint32_t n = nbos ? nbos : 256;
		while (n < handle) {
			n *= 2;
		}
		struct sbo *b = realloc(bos, n * sizeof(*b));
		if (b == NULL) {
			return -ENOMEM;
		}
		memset(b + nbos, 0, (n - nbos) * sizeof(*b));
		bos = b;
		nbos = n;
	}
	bos[handle - 1] = (struct sbo){ .gpu = gpu, .map = map, .size = size };
	return 0;
}

/* Lock held. */
static void
sync_set(uint32_t h, uint64_t seq)
{
	if (h == 0) {
		return;
	}
	if (h >= nsync) {
		uint32_t n = nsync ? nsync : 256;
		while (n <= h) {
			n *= 2;
		}
		uint64_t *p = realloc(sync_seq, n * sizeof(*p));
		if (p == NULL) {
			return;
		}
		memset(p + nsync, 0, (n - nsync) * sizeof(*p));
		sync_seq = p;
		nsync = n;
	}
	sync_seq[h] = seq;
}

/* Lock held. */
static uint64_t
sync_get(uint32_t h)
{
	return h < nsync ? sync_seq[h] : 0;
}

/*
 * Round 117: who blocks on the GPU. Round 116 (traps): backboardd's render
 * thread still waited 0.7-1.8 s per 10 s for queued jobs in 16-21 blocking
 * waits (45-90 ms each, up to 150 ms) while the GPU worked through ~a frame
 * of jobs: the CPU and the GPU take turns instead of overlapping. Each wait
 * of >= 5 ms is logged (first 60): duration, what for, how many jobs were
 * still ahead, and the callers (image+offset; sweetgl offsets name Mesa
 * functions with the unpadded dylib of the CI artifact). Every 10 s: count
 * and total by kind.
 */
static void
wait_log(uint64_t ms, const char *why, uint64_t size, uint64_t ahead)
{
	static uint32_t told, win_n[3];
	static uint64_t win_t0, win_ms[3];
	int k = why[0] == 'b' ? 0 : why[0] == 's' ? 1 : 2;
	uint64_t now = now_ns();
	if (win_t0 == 0) {
		win_t0 = now;
	}
	win_n[k]++;
	win_ms[k] += ms;
	if (now - win_t0 >= 10000000000ull) {
		sweet_drm_log("sweetgl: blocking waits >= 5 ms/10 s: bo %u = %llu ms, syncobj %u = %llu ms, other %u = %llu ms",
		    win_n[0], (unsigned long long)win_ms[0], win_n[1], (unsigned long long)win_ms[1], win_n[2],
		    (unsigned long long)win_ms[2]);
		memset(win_n, 0, sizeof(win_n));
		memset(win_ms, 0, sizeof(win_ms));
		win_t0 = now;
	}
	if (told >= 60) {
		return;
	}
	told++;
	void *bt[16];
	int n = backtrace(bt, 16);
	char line[230];
	int len = snprintf(line, sizeof(line), "sweetgl: WAIT %llu ms %s %llu KB, %llu jobs ahead |",
	    (unsigned long long)ms, why, (unsigned long long)(size >> 10), (unsigned long long)ahead);
	for (int i = 2; i < n && len > 0 && len < (int)sizeof(line) - 28; i++) {
		Dl_info di;
		if (dladdr(bt[i], &di) && di.dli_fname != NULL) {
			const char *b = strrchr(di.dli_fname, '/');
			b = b != NULL ? b + 1 : di.dli_fname;
			len += snprintf(line + len, sizeof(line) - len, " %.9s+0x%lx", b,
			    (unsigned long)((uintptr_t)bt[i] - (uintptr_t)di.dli_fbase));
		} else {
			len += snprintf(line + len, sizeof(line) - len, " %p", bt[i]);
		}
		if (len >= (int)sizeof(line) - 28 && i + 1 < n) {
			sweet_drm_log("%s", line);
			len = snprintf(line, sizeof(line), "sweetgl: WAIT ...");
		}
	}
	sweet_drm_log("%s", line);
}

static int seq_done_why(uint64_t seq, int block, const char *why, uint64_t size);

/* Job seq done? block: wait for it. No lock held. */
static int
seq_done(uint64_t seq, int block)
{
	return seq_done_why(seq, block, "other", 0);
}

static int
seq_done_why(uint64_t seq, int block, const char *why, uint64_t size)
{
	if (seq == 0 || async != 1) {
		return 1;
	}
	if (qpage != NULL) {
		if (qpage->done >= seq) {
			__atomic_thread_fence(__ATOMIC_ACQUIRE);
			return 1;
		}
		if (!block) {
			return 0;
		}
	}
	if (traps) {
		uint64_t ahead = qpage != NULL ? seq - qpage->done : 0, t0 = now_ns();
		int ok = ktrap(TRAP_WAIT, (uintptr_t)seq, block ? 1u : 0u, 0) == KERN_SUCCESS;
		uint64_t ms = (now_ns() - t0) / 1000000;
		if (block && ms >= 5) {
			wait_log(ms, why, size, ahead);
		}
		return ok;
	}
	uint64_t in[2] = {seq, block ? 1u : 0u}, out = 0;
	uint32_t n = 1;
	kern_return_t kr = IOConnectCallScalarMethod(conn, SEL_WAIT_SEQ, in, 2, &out, &n);
	return kr == KERN_SUCCESS && out != 0;
}

/* Lock held. Reply of sel 10 / 12 -> recorded bo. */
static int
bo_reply(kern_return_t kr, const uint64_t out[4], uint32_t *handle)
{
	if (kr != KERN_SUCCESS) {
		return kr == kIOReturnNoMemory ? -ENOMEM : -EINVAL;
	}
	int err = sbo_add((uint32_t)out[0], out[1], out[2], out[3]);
	if (err == 0) {
		*handle = (uint32_t)out[0];
	}
	return err;
}

static int
create_bo(struct drm_panfrost_create_bo *r)
{
	uint64_t in[2] = {r->size, r->flags}, out[4] = {0};
	uint32_t n = 4;
	pthread_mutex_lock(&lock);
	win_bo_new++;
	kern_return_t kr = IOConnectCallScalarMethod(conn, SEL_BO_NEW, in, 2, out, &n);
	int err = bo_reply(kr, out, &r->handle);
	if (err == 0) {
		r->offset = out[1];
	}
	pthread_mutex_unlock(&lock);
	if (err) {
		sweet_drm_log("sweetgl: CREATE_BO %u bytes flags 0x%x failed: 0x%x", r->size, r->flags, kr);
	}
	return err;
}

static int
close_bo(uint32_t handle)
{
	pthread_mutex_lock(&lock);
	struct sbo *b = sbo(handle);
	int err = -EINVAL;
	if (b != NULL) {
		uint64_t in = handle;
		if (traps) {
			ktrap(TRAP_FREE, (uintptr_t)handle, 0, 0);
		} else {
			IOConnectCallScalarMethod(conn, SEL_BO_FREE, &in, 1, NULL, NULL);
		}
		memset(b, 0, sizeof(*b));
		err = 0;
	}
	pthread_mutex_unlock(&lock);
	return err;
}

static int
get_param(struct drm_panfrost_get_param *p)
{
	if (p->param <= DRM_PANFROST_PARAM_NR_CORE_GROUPS) {
		uint64_t in = p->param, out = 0;
		uint32_t n = 1;
		if (IOConnectCallScalarMethod(conn, SEL_PARAM, &in, 1, &out, &n) != KERN_SUCCESS) {
			return -EINVAL;
		}
		p->value = out;
		return 0;
	}
	switch (p->param) {
	case DRM_PANFROST_PARAM_THREAD_TLS_ALLOC:       /* 0: Mesa uses max threads per core */
	case DRM_PANFROST_PARAM_AFBC_FEATURES:          /* Midgard: no AFBC feature register */
		p->value = 0;
		return 0;
	default:
		return -EINVAL;
	}
}

static int
submit_async(struct drm_panfrost_submit *s)
{
	/*
	 * Round 120: a fragment job names the display-sized surfaces it uses
	 * (CoreAnimation's render targets): the kernel holds it while the panel
	 * copy of an earlier frame of that surface is pending, so the swap
	 * no longer waits for the previous present.
	 */
	uint64_t disp = 0;
	if (s->requirements & 1) {
		const uint32_t *hh = (const uint32_t *)(uintptr_t)s->bo_handles;
		pthread_mutex_lock(&lock);
		for (uint32_t i = 0; hh != NULL && i < s->bo_handle_count; i++) {
			struct sbo *b = sbo(hh[i]);
			if (b == NULL || b->surf == 0 || (uint32_t)disp == b->surf) {
				continue;
			}
			if ((uint32_t)disp == 0) {
				disp = b->surf;
			} else if ((disp >> 32) == 0) {
				disp |= (uint64_t)b->surf << 32;
			}
		}
		pthread_mutex_unlock(&lock);
	}
	uint64_t in[3] = {s->jc, s->requirements, disp}, out[2] = {0, 0};
	uint32_t n = 2;
	uint64_t c0 = now_ns();
	kern_return_t kr = traps ?
	    ktrap4(TRAP_SUBMIT, (uintptr_t)s->jc, (uintptr_t)s->requirements, (uintptr_t)out, (uintptr_t)disp) :
	    IOConnectCallScalarMethod(conn, SEL_SUBMIT_ASYNC, in, 3, out, &n);
	uint64_t seq = out[0];
	uint64_t c1 = now_ns();
	pthread_mutex_lock(&lock);
	if (kr != KERN_SUCCESS) {
		async = 0;
		pthread_mutex_unlock(&lock);
		sweet_drm_log("sweetgl: no job queue (0x%x), synchronous submits", kr);
		return -1;
	}
	if (async != 1) {
		async = 1;
		sweet_drm_log("sweetgl: job queue on, submits do not wait for the GPU");
	}
	last_seq = seq;
	if ((s->requirements & 1) && sweet_pass_cur.valid) {
		/* round 123: this fragment job's pass, for PASSGPU */
		if (pq[pq_head].seq != 0) {
			pq_harvest();
			if (pq[pq_head].seq != 0) {
				pq_lost++;
			}
		}
		pq[pq_head].seq = seq;
		pq[pq_head].c = sweet_pass_cur;
		pq_head = (pq_head + 1) % PQ_N;
		sweet_pass_cur.valid = 0;
	}
	const uint32_t *h = (const uint32_t *)(uintptr_t)s->bo_handles;
	for (uint32_t i = 0; h != NULL && i < s->bo_handle_count; i++) {
		struct sbo *b = sbo(h[i]);
		if (b != NULL) {
			b->seq = seq;
		}
	}
	sync_set(s->out_sync, seq);
	++submits;
	win_account(s->requirements, 0, c1 - c0);
	/*
	 * The kernel counts failed queued jobs (out[1]): when it grows, a job of
	 * ours (an earlier one: the queue runs behind) failed; log the recent
	 * draws and their shaders, as for a failed synchronous submit.
	 */
	static uint64_t failed_seen;
	int dump = n >= 2 && out[1] > failed_seen;
	if (n >= 2) {
		failed_seen = out[1];
	}
	pthread_mutex_unlock(&lock);
	if (dump) {
		extern void sweetgl_draw_ring_dump(void) __attribute__((weak));
		if (sweetgl_draw_ring_dump) {
			sweetgl_draw_ring_dump();
		}
	}
	return 0;
}

static int
submit(struct drm_panfrost_submit *s)
{
	if (async != 0) {
		static int checked;
		if (!checked) {
			checked = 1;
			const char *e = getenv("SWEETGL_SYNC");
			if (e != NULL && e[0] == '1') {
				async = 0;
			}
		}
		if (async != 0 && submit_async(s) == 0) {
			return 0;
		}
	}
	uint64_t in[2] = {s->jc, s->requirements}, out[2] = {0};
	uint32_t n = 2;
	uint64_t c0 = now_ns();
	kern_return_t kr = IOConnectCallScalarMethod(conn, SEL_SUBMIT, in, 2, out, &n);
	uint64_t c1 = now_ns();
	pthread_mutex_lock(&lock);
	uint32_t nr = ++submits, nf = failed_submits += kr != KERN_SUCCESS;
	win_account(s->requirements, out[1], c1 - c0);
	pthread_mutex_unlock(&lock);
	if (kr != KERN_SUCCESS) {
		extern void sweetgl_draw_ring_dump(void) __attribute__((weak));
		if (sweetgl_draw_ring_dump) {
			sweetgl_draw_ring_dump();
		}
	}
	if (kr != KERN_SUCCESS && nf <= 20) {
		sweet_drm_log("sweetgl: submit %u (jc 0x%llx req 0x%x, %u bos) failed: 0x%x status 0x%llx",
		    nr, (unsigned long long)s->jc, s->requirements, s->bo_handle_count, kr,
		    (unsigned long long)out[0]);
	}
	if (nr == 1 || nr == 10 || nr == 100 || nr == 1000 || nr % 10000 == 0) {
		sweet_drm_log("sweetgl: %u submits, %u failed; last req 0x%x took %llu us", nr, nf,
		    s->requirements, (unsigned long long)out[1]);
	}
	/* a failed job has been stopped and the GPU reset: let Mesa carry on */
	return 0;
}

static int
command(unsigned nr, void *data)
{
	switch (nr) {
	case DRM_PANFROST_SUBMIT:
		return submit(data);
	case DRM_PANFROST_WAIT_BO: {
		struct drm_panfrost_wait_bo *w = data;
		pthread_mutex_lock(&lock);
		struct sbo *b = sbo(w->handle);
		uint64_t seq = b ? b->seq : 0, bsize = b ? b->size : 0;
		pthread_mutex_unlock(&lock);
		/*
		 * SWEETGL_WAITBO_BLOCK=1: a "busy?" poll (timeout 0) waits for the
		 * job instead, so Mesa never takes its busy-buffer path (swap in a new
		 * bo, copy): only that path differs from synchronous submits, and
		 * queued jobs fail with DATA_INVALID (test).
		 */
		static int block_polls = -1;
		if (block_polls < 0) {
			const char *e = getenv("SWEETGL_WAITBO_BLOCK");
			block_polls = e != NULL && e[0] == '1';
		}
		return seq_done_why(seq, w->timeout_ns != 0 || block_polls, "bo", bsize) ? 0 : -ETIMEDOUT;
	}
	case DRM_PANFROST_CREATE_BO:
		return create_bo(data);
	case DRM_PANFROST_MMAP_BO: {
		struct drm_panfrost_mmap_bo *m = data;
		pthread_mutex_lock(&lock);
		int ok = sbo(m->handle) != NULL;
		pthread_mutex_unlock(&lock);
		m->offset = (uint64_t)m->handle << 32;
		return ok ? 0 : -EINVAL;
	}
	case DRM_PANFROST_GET_PARAM:
		return get_param(data);
	case DRM_PANFROST_GET_BO_OFFSET: {
		struct drm_panfrost_get_bo_offset *g = data;
		pthread_mutex_lock(&lock);
		struct sbo *b = sbo(g->handle);
		g->offset = b ? b->gpu : 0;
		pthread_mutex_unlock(&lock);
		return b ? 0 : -EINVAL;
	}
	case DRM_PANFROST_MADVISE: {
		struct drm_panfrost_madvise *m = data;
		m->retained = 1;                        /* never purged */
		return 0;
	}
	case DRM_PANFROST_SET_LABEL_BO:
	case DRM_PANFROST_SYNC_BO:                      /* write-combined maps: nothing to flush */
	case DRM_PANFROST_JM_CTX_DESTROY:
		return 0;
	case DRM_PANFROST_JM_CTX_CREATE: {
		struct drm_panfrost_jm_ctx_create *c = data;
		c->handle = 1;
		return 0;
	}
	case DRM_PANFROST_QUERY_BO_INFO: {
		struct drm_panfrost_query_bo_info *q = data;
		q->extra_flags = 0;
		return 0;
	}
	default:
		return -ENOSYS;
	}
}

int
drmIoctl(int fd, unsigned long request, void *arg)
{
	(void)fd;
	if (!conn) {
		errno = ENODEV;
		return -1;
	}
	unsigned nr = (unsigned)(request & 0xff);       /* _IOC number (drm.h has no DRM_IOCTL_NR here) */
	int err;
	if (nr >= DRM_COMMAND_BASE && nr < DRM_COMMAND_END) {
		err = command(nr - DRM_COMMAND_BASE, arg);
	} else if (request == DRM_IOCTL_GEM_CLOSE) {
		win_bo_close++;
		err = close_bo(((struct drm_gem_close *)arg)->handle);
	} else {
		err = -ENOSYS;
	}
	if (err) {
		errno = -err;
		return -1;
	}
	return 0;
}

int
drmCommandWrite(int fd, unsigned long index, void *data, unsigned long size)
{
	(void)fd;
	(void)size;
	int err = conn ? command((unsigned)index, data) : -ENODEV;
	return err;
}

int
drmCommandWriteRead(int fd, unsigned long index, void *data, unsigned long size)
{
	return drmCommandWrite(fd, index, data, size);
}

void *
sweet_drm_bo_map(int fd, uint64_t offset)
{
	(void)fd;
	pthread_mutex_lock(&lock);
	struct sbo *b = sbo((uint32_t)(offset >> 32));
	void *p = b && b->map ? (void *)(uintptr_t)b->map : MAP_FAILED;
	pthread_mutex_unlock(&lock);
	return p;
}

int
sweet_drm_import_iosurface(uint32_t surface_id, uint64_t map, uint32_t *handle, uint64_t *size)
{
	(void)map;
	if (!conn) {
		return -ENODEV;
	}
	win_imports++;
	uint64_t in = surface_id, out[4] = {0};
	uint32_t n = 4;
	pthread_mutex_lock(&lock);
	kern_return_t kr = IOConnectCallScalarMethod(conn, SEL_IMPORT, &in, 1, out, &n);
	int err = bo_reply(kr, out, handle);
	if (err == 0) {
		struct sbo *b = sbo(*handle);
		if (b != NULL) {
			/* round 120: display-sized (1080x1920x4 and up): the kernel's display guard */
			b->surf = out[3] >= 1080ull * 1920 * 4 ? surface_id : 0;
		}
	}
	pthread_mutex_unlock(&lock);
	if (err == 0) {
		*size = out[3];
	}
	return err;
}

/*
 * Round 64: may this surface be drawn at the panel size (1080x1920, top-left)?
 * Yes only for CoreAnimation's display surfaces; the kernel then shows it 1:1.
 * An older kernel answers with an error: no.
 */
int
sweet_drm_surface_native(uint32_t surface_id)
{
	if (!conn) {
		return 0;
	}
	uint64_t in = surface_id, out[1] = {0};
	uint32_t n = 1;
	kern_return_t kr = IOConnectCallScalarMethod(conn, SEL_SURF_NATIVE, &in, 1, out, &n);
	return kr == KERN_SUCCESS && n >= 1 && out[0] == 1;
}

int
sweet_drm_handle_to_fd(uint32_t handle)
{
	int fd = -1;
	pthread_mutex_lock(&lock);
	for (unsigned i = 0; i < sizeof(primes) / sizeof(primes[0]); i++) {
		if (primes[i].fd == 0) {
			fd = dup(dev_fd);
			if (fd >= 0) {
				primes[i] = (struct prime){ .fd = fd, .handle = handle };
			}
			break;
		}
	}
	pthread_mutex_unlock(&lock);
	return fd;
}

void
sweet_drm_close_fd(int fd)
{
	pthread_mutex_lock(&lock);
	for (unsigned i = 0; i < sizeof(primes) / sizeof(primes[0]); i++) {
		if (primes[i].fd == fd && fd > 0) {
			primes[i] = (struct prime){0};
			close(fd);
			break;
		}
	}
	pthread_mutex_unlock(&lock);
}

/* Lock held. */
static struct prime *
prime(int fd)
{
	for (unsigned i = 0; i < sizeof(primes) / sizeof(primes[0]); i++) {
		if (primes[i].fd == fd && fd > 0) {
			return &primes[i];
		}
	}
	return NULL;
}

uint64_t
sweet_drm_prime_size(int fd)
{
	pthread_mutex_lock(&lock);
	struct prime *p = prime(fd);
	struct sbo *b = p ? sbo(p->handle) : NULL;
	uint64_t size = b ? b->size : 0;
	pthread_mutex_unlock(&lock);
	return size;
}

int
drmPrimeFDToHandle(int fd, int prime_fd, uint32_t *handle)
{
	(void)fd;
	pthread_mutex_lock(&lock);
	struct prime *p = prime(prime_fd);
	if (p != NULL) {
		*handle = p->handle;
	}
	pthread_mutex_unlock(&lock);
	return p ? 0 : -EINVAL;
}

int
drmPrimeHandleToFD(int fd, uint32_t handle, uint32_t flags, int *prime_fd)
{
	(void)fd;
	(void)flags;
	*prime_fd = sweet_drm_handle_to_fd(handle);
	return *prime_fd >= 0 ? 0 : -EMFILE;
}

int
drmCloseBufferHandle(int fd, uint32_t handle)
{
	(void)fd;
	return close_bo(handle);
}

static drmVersion version = {
	/* 1.1: HEAP/NOEXEC bo flags, nothing newer (no timestamp or coherency queries) */
	.version_major = 1, .version_minor = 1,
	.name_len = 8, .name = "panfrost",
	.date_len = 8, .date = "20261114",
	.desc_len = 9, .desc = "SweetMali",
};

drmVersionPtr
drmGetVersion(int fd)
{
	(void)fd;
	return conn ? &version : NULL;
}

void
drmFreeVersion(drmVersionPtr v)
{
	(void)v;
}

int
drmGetCap(int fd, uint64_t capability, uint64_t *value)
{
	(void)fd;
	(void)capability;
	*value = 0;
	return -EINVAL;
}

/*
 * Syncobjs carry the sequence number of the job that signals them (0:
 * signalled). Waits go to the kernel (sel 18), conservatively for the
 * newest of the handles.
 */
int
drmSyncobjCreate(int fd, uint32_t flags, uint32_t *handle)
{
	(void)fd;
	(void)flags;
	pthread_mutex_lock(&lock);
	*handle = next_syncobj++;
	sync_set(*handle, 0);
	pthread_mutex_unlock(&lock);
	return 0;
}

int
drmSyncobjDestroy(int fd, uint32_t h)
{
	(void)fd;
	pthread_mutex_lock(&lock);
	sync_set(h, 0);
	pthread_mutex_unlock(&lock);
	return 0;
}
int drmSyncobjHandleToFD(int fd, uint32_t h, int *o) { (void)fd; (void)h; *o = -1; return -ENOSYS; }
int drmSyncobjFDToHandle(int fd, int o, uint32_t *h) { (void)fd; (void)o; (void)h; return -ENOSYS; }

/* A sync file from drmSyncobjExportSyncFile: its sequence number; unknown -> the newest job. */
int
drmSyncobjImportSyncFile(int fd, uint32_t h, int s)
{
	(void)fd;
	pthread_mutex_lock(&lock);
	uint64_t seq = last_seq;
	for (unsigned i = 0; i < sizeof(sfiles) / sizeof(sfiles[0]); i++) {
		if (sfiles[i].fd == s && s > 0) {
			seq = sfiles[i].seq;
			break;
		}
	}
	sync_set(h, seq);
	pthread_mutex_unlock(&lock);
	return 0;
}
/*
 * Panfrost snapshots every flush's out-fence as a sync file (pan_fence.c);
 * failing here logged "export failed" thousands of times and gave CA no
 * fences. Everything has completed already: any fd stands for a signalled
 * fence (ImportSyncFile ignores it).
 */
int
drmSyncobjExportSyncFile(int fd, uint32_t h, int *s)
{
	(void)fd;
	*s = dev_fd >= 0 ? dup(dev_fd) : -1;
	if (*s < 0) {
		return -EMFILE;
	}
	/* fds are reused once closed: forget older entries for this fd */
	pthread_mutex_lock(&lock);
	for (unsigned i = 0; i < sizeof(sfiles) / sizeof(sfiles[0]); i++) {
		if (sfiles[i].fd == *s) {
			sfiles[i].fd = 0;
		}
	}
	sfiles[sfile_next].fd = *s;
	sfiles[sfile_next].seq = sync_get(h);
	sfile_next = (sfile_next + 1) % (sizeof(sfiles) / sizeof(sfiles[0]));
	pthread_mutex_unlock(&lock);
	return 0;
}

int
drmSyncobjReset(int fd, const uint32_t *h, uint32_t n)
{
	(void)fd;
	pthread_mutex_lock(&lock);
	for (uint32_t i = 0; i < n; i++) {
		sync_set(h[i], 0);
	}
	pthread_mutex_unlock(&lock);
	return 0;
}

int
drmSyncobjSignal(int fd, const uint32_t *h, uint32_t n)
{
	return drmSyncobjReset(fd, h, n);
}

int drmSyncobjTimelineSignal(int fd, const uint32_t *h, uint64_t *p, uint32_t n) { (void)fd; (void)h; (void)p; (void)n; return 0; }
int
drmSyncobjTransfer(int fd, uint32_t d, uint64_t dp, uint32_t s, uint64_t sp, uint32_t f)
{
	(void)fd;
	(void)dp;
	(void)sp;
	(void)f;
	pthread_mutex_lock(&lock);
	sync_set(d, sync_get(s));
	pthread_mutex_unlock(&lock);
	return 0;
}

/* Lock not held: the newest sequence number among the handles. */
static uint64_t
sync_max(const uint32_t *h, uint32_t n)
{
	uint64_t seq = 0;
	pthread_mutex_lock(&lock);
	for (uint32_t i = 0; h != NULL && i < n; i++) {
		uint64_t q = sync_get(h[i]);
		if (q > seq) {
			seq = q;
		}
	}
	pthread_mutex_unlock(&lock);
	return seq;
}

int
drmSyncobjQuery2(int fd, uint32_t *h, uint64_t *p, uint32_t n, uint32_t f)
{
	(void)fd;
	(void)f;
	for (uint32_t i = 0; i < n && p; i++) {
		pthread_mutex_lock(&lock);
		uint64_t seq = sync_get(h[i]);
		pthread_mutex_unlock(&lock);
		p[i] = seq_done(seq, 0) ? UINT64_MAX : 0;
	}
	return 0;
}

int drmSyncobjQuery(int fd, uint32_t *h, uint64_t *p, uint32_t n) { return drmSyncobjQuery2(fd, h, p, n, 0); }

int
drmSyncobjWait(int fd, uint32_t *h, unsigned n, int64_t t, unsigned f, uint32_t *s)
{
	(void)fd;
	(void)f;
	if (s) {
		*s = 0;
	}
	/* t: absolute deadline (ns); 0 or past = poll. Any later deadline waits for the job. */
	return seq_done_why(sync_max(h, n), t > 0, "syncobj", 0) ? 0 : -ETIME;
}

int
drmSyncobjTimelineWait(int fd, uint32_t *h, uint64_t *p, unsigned n, int64_t t, unsigned f, uint32_t *s)
{
	(void)p;
	return drmSyncobjWait(fd, h, n, t, f, s);
}

/*
 * CoreAnimation debug output (round 60). SWEETGL_CADBG=N: turn on CA's
 * CA_PRINT_BACKDROPS and CA_PRINT_OFFSCREENS (QuartzCore reads them from the
 * environment) and send what CA writes to stderr into the kernel log, from
 * N seconds after boot for 40 s, at most 600 lines, each distinct line once
 * (the folder background hunt: which backdrops and offscreen passes CA's GL
 * renderer makes and skips). Other lines are read and dropped.
 */
static int ca_dbg_fd = -1;
static unsigned ca_dbg_start_s;

static void *
ca_dbg_reader(void *arg)
{
	(void)arg;
	char buf[4096], line[232];
	size_t ln = 0;
	unsigned sent = 0;
	static uint32_t seen[1024];
	mach_timebase_info_data_t tb;
	mach_timebase_info(&tb);
	for (;;) {
		ssize_t n = read(ca_dbg_fd, buf, sizeof(buf));
		if (n <= 0) {
			return NULL;
		}
		uint64_t s = mach_absolute_time() * tb.numer / tb.denom / 1000000000ull;
		int on = s >= ca_dbg_start_s && s < ca_dbg_start_s + 40 && sent < 600;
		for (ssize_t i = 0; i < n; i++) {
			char c = buf[i];
			if (c == '\n' || ln == sizeof(line) - 1) {
				line[ln] = 0;
				if (on && ln > 0) {
					/* each distinct line once (digits ignored: addresses, times) */
					uint32_t h = 2166136261u;
					for (size_t k = 0; k < ln; k++) {
						if (line[k] < '0' || line[k] > '9') {
							h = (h ^ (uint8_t)line[k]) * 16777619u;
						}
					}
					h |= 1;
					uint32_t *slot = &seen[h % 1024];
					if (*slot != h) {
						*slot = h;
						sweet_drm_log("ca %llu: %s", (unsigned long long)s, line);
						sent++;
					}
				}
				ln = 0;
				if (c == '\n') {
					continue;
				}
			}
			line[ln++] = c == '\t' ? ' ' : c;
		}
	}
}

__attribute__((constructor)) static void
ca_dbg_init(void)
{
	const char *e = getenv("SWEETGL_CADBG");
	if (e == NULL || *e == 0) {
		return;
	}
	ca_dbg_start_s = (unsigned)atoi(e);
	int p[2];
	if (pipe(p) != 0) {
		return;
	}
	setenv("CA_PRINT_BACKDROPS", "1", 1);
	setenv("CA_PRINT_OFFSCREENS", "1", 1);
	dup2(p[1], 2);
	close(p[1]);
	ca_dbg_fd = p[0];
	pthread_t th;
	if (pthread_create(&th, NULL, ca_dbg_reader, NULL) == 0) {
		pthread_detach(th);
	}
	sweet_drm_log("sweetgl: CA debug: backdrops + offscreens, stderr to the log from %u s", ca_dbg_start_s);
}

/*
 * Round 67: CoreAnimation writes CA_PRINT_* through os_log, not stderr
 * (rounds 60 and 66: nothing on stderr). sweetgl is an inserted library, so
 * dyld applies its __interpose section to every image: _os_log_impl comes
 * here first, calls the real one, and QuartzCore's messages (formatted from
 * the os_log argument buffer) go to the kernel log in the SWEETGL_CADBG
 * window (N..N+40 s after boot, each distinct line once, at most 600).
 */
#include <dlfcn.h>
#include <os/log.h>

static pthread_mutex_t ca_log_lock = PTHREAD_MUTEX_INITIALIZER;

static void
ca_log_emit(const char *line)
{
	static uint32_t seen[1024];
	static unsigned sent;
	uint32_t h = 2166136261u;
	for (const char *c = line; *c; c++) {
		if (*c < '0' || *c > '9') {
			h = (h ^ (uint8_t)*c) * 16777619u;
		}
	}
	h |= 1;
	pthread_mutex_lock(&ca_log_lock);
	int fresh = sent < 600 && seen[h % 1024] != h;
	if (fresh) {
		seen[h % 1024] = h;
		sent++;
	}
	pthread_mutex_unlock(&ca_log_lock);
	if (fresh) {
		sweet_drm_log("ca: %s", line);
	}
}

/* printf-style rendering of an os_log format and its argument buffer (type << 4 | flags, size, data) */
static void
ca_log_format(const char *fmt, const uint8_t *buf, uint32_t size, char *out, size_t outlen)
{
	typedef const void *(*copy_fn)(const void *);
	typedef unsigned char (*cstr_fn)(const void *, char *, long, uint32_t);
	typedef void (*release_fn)(const void *);
	static copy_fn cf_copy;
	static cstr_fn cf_cstr;
	static release_fn cf_release;
	if (cf_copy == NULL) {
		cf_copy = (copy_fn)dlsym(RTLD_DEFAULT, "CFCopyDescription");
		cf_cstr = (cstr_fn)dlsym(RTLD_DEFAULT, "CFStringGetCString");
		cf_release = (release_fn)dlsym(RTLD_DEFAULT, "CFRelease");
	}
	size_t o = 0;
	uint32_t pos = 2, n = size >= 2 ? buf[1] : 0, used = 0;
	for (const char *p = fmt; *p != 0 && o + 1 < outlen; p++) {
		if (*p != '%') {
			out[o++] = *p;
			continue;
		}
		p++;
		if (*p == '%') {
			out[o++] = '%';
			continue;
		}
		if (*p == '{') {
			while (*p != 0 && *p != '}') {
				p++;
			}
			if (*p == 0) {
				break;
			}
			p++;
		}
		char spec[24];
		size_t sl = 0;
		spec[sl++] = '%';
		while (*p != 0 && strchr("-+ #0123456789.*hlLqjzt", *p) != NULL) {
			if (strchr("*hlLqjzt", *p) == NULL && sl < 12) {
				spec[sl++] = *p;
			}
			p++;
		}
		if (*p == 0) {
			break;
		}
		char conv = *p;
		/* the next value (count arguments set the precision of a following string) */
		int prec = -1;
		uint8_t type = 0xff, sz = 0;
		const uint8_t *data = NULL;
		while (used < n && pos + 2 <= size) {
			type = buf[pos] >> 4;
			sz = buf[pos + 1];
			data = buf + pos + 2;
			if (pos + 2 + sz > size) {
				data = NULL;
				break;
			}
			pos += 2 + sz;
			used++;
			if (type == 1) {
				int32_t c32 = 0;
				memcpy(&c32, data, sz >= 4 ? 4 : sz);
				prec = c32;
				data = NULL;
				continue;
			}
			break;
		}
		char tmp[200];
		tmp[0] = 0;
		if (data == NULL) {
			snprintf(tmp, sizeof(tmp), "<?>");
		} else if (type == 2 || conv == 's') {
			const char *str = NULL;
			if (sz == 8) {
				memcpy(&str, data, 8);
			}
			if (str == NULL) {
				str = "(null)";
			}
			snprintf(tmp, sizeof(tmp), "%.*s", prec >= 0 && prec < 190 ? prec : 190, str);
		} else if (type == 4 || conv == '@') {
			const void *obj = NULL;
			if (sz == 8) {
				memcpy(&obj, data, 8);
			}
			snprintf(tmp, sizeof(tmp), "(null)");
			if (obj != NULL && cf_copy != NULL && cf_cstr != NULL && cf_release != NULL) {
				const void *d = cf_copy(obj);
				if (d != NULL) {
					if (!cf_cstr(d, tmp, (long)sizeof(tmp), 0x08000100u)) {
						snprintf(tmp, sizeof(tmp), "<object>");
					}
					cf_release(d);
				}
			}
		} else if (strchr("fFeEgGaA", conv) != NULL && sz == 8) {
			double v = 0;
			memcpy(&v, data, 8);
			spec[sl] = conv;
			spec[sl + 1] = 0;
			snprintf(tmp, sizeof(tmp), spec, v);
		} else {
			int64_t v = 0;
			if (sz == 1) {
				int8_t x = 0;
				memcpy(&x, data, 1);
				v = x;
			} else if (sz == 2) {
				int16_t x = 0;
				memcpy(&x, data, 2);
				v = x;
			} else if (sz == 4) {
				int32_t x = 0;
				memcpy(&x, data, 4);
				v = x;
			} else if (sz == 8) {
				memcpy(&v, data, 8);
			}
			if (conv == 'c') {
				snprintf(tmp, sizeof(tmp), "%c", (char)v);
			} else {
				char c2 = strchr("diouxX", conv) != NULL ? conv : 'x';
				if (conv == 'p') {
					spec[sl++] = '#';
				}
				spec[sl] = 'l';
				spec[sl + 1] = 'l';
				spec[sl + 2] = c2;
				spec[sl + 3] = 0;
				snprintf(tmp, sizeof(tmp), spec, (long long)v);
			}
		}
		for (const char *t = tmp; *t != 0 && o + 1 < outlen; t++) {
			out[o++] = *t;
		}
	}
	out[o] = 0;
}

static void
sweet_os_log_impl(void *dso, os_log_t lg, os_log_type_t type, const char *format, uint8_t *buf, uint32_t size)
{
	_os_log_impl(dso, lg, type, format, buf, size);
	if (ca_dbg_start_s == 0 || format == NULL || dso == NULL) {
		return;
	}
	/* round 68: every image (tagged), and how many calls came through at all */
	static volatile uint64_t calls;
	calls++;
	static struct { void *dso; const char *name; } names[32];
	static unsigned nnames;
	const char *name = NULL;
	for (unsigned i = 0; i < 32 && i < nnames; i++) {
		if (names[i].dso == dso) {
			name = names[i].name;
		}
	}
	if (name == NULL) {
		Dl_info di;
		name = "?";
		if (dladdr(dso, &di) != 0 && di.dli_fname != NULL) {
			const char *slash = strrchr(di.dli_fname, '/');
			name = slash != NULL ? slash + 1 : di.dli_fname;
		}
		if (nnames < 32) {
			names[nnames].dso = dso;
			names[nnames].name = name;
			nnames++;
		}
	}
	static mach_timebase_info_data_t tb;
	if (tb.denom == 0) {
		mach_timebase_info(&tb);
	}
	uint64_t s = mach_absolute_time() * tb.numer / tb.denom / 1000000000ull;
	if (s < ca_dbg_start_s || s >= ca_dbg_start_s + 40) {
		return;
	}
	static int told;
	if (!told) {
		told = 1;
		sweet_drm_log("ca: os_log interposer: %llu calls before the window", (unsigned long long)calls);
	}
	char line[220];
	int pre = snprintf(line, sizeof(line), "[%.24s] ", name);
	if (pre < 0 || pre >= (int)sizeof(line)) {
		pre = 0;
	}
	ca_log_format(format, buf, size, line + pre, sizeof(line) - (size_t)pre);
	for (char *c = line; *c != 0; c++) {
		if (*c == 10 || *c == 13) {
			*c = ' ';
		}
	}
	ca_log_emit(line);
}

__attribute__((used, section("__DATA,__interpose")))
static const struct { const void *replacement; const void *replacee; } sweet_interpose_os_log = {
	(const void *)sweet_os_log_impl, (const void *)_os_log_impl
};
