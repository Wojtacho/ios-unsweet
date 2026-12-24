/* memlat.h (A510F, round 169), test builds only: SGL_DEFS=-DSGL_MEMLAT times the worker's commands and the stages of a draw,
 * SGL_DEFS=-DSGL_MEMLAT=2 also runs the memory test: how long a load takes. ml_run(log, buf 32 MB, now in s): clock rate by a chain of adds, a load chain through random lines of
 * n KB (L1, L2, DRAM), the same with one line in each 4 KB page (address translation), reading speed. */
#include <stdint.h>
static uint32_t ml_r = 1; static uint32_t ml_rnd(void) { ml_r ^= ml_r << 13; ml_r ^= ml_r >> 17; ml_r ^= ml_r << 5; return ml_r; }
/* one cycle through n places "step" bytes apart, each at a line of its own in its place when spread */
static double ml_chase(char *b, uint32_t n, uint32_t step, int spread, double (*now)(void), uint32_t loads)
{
	static uint32_t ix[65536 * 2];
	uint32_t i;
	if (n > 65536 * 2) n = 65536 * 2;
	for (i = 0; i < n; i++) ix[i] = i;
	for (i = n - 1; i > 0; i--) { uint32_t j = ml_rnd() % i, t = ix[i]; ix[i] = ix[j]; ix[j] = t; }   /* Sattolo: one cycle */
#define ML_AT(k) (b + (uint64_t)(k) * step + (spread ? ((k) * 7 % (step / 64)) * 64 : 0))
	for (i = 0; i < n; i++) *(void **)ML_AT(ix[i]) = ML_AT(ix[(i + 1) % n]);
	void **p = (void **)ML_AT(0); double t;
	for (i = 0; i < n && i < 65536; i++) p = (void **)*p;
	t = now();
	for (i = 0; i < loads; i += 16) { p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; p = *p; }
	t = now() - t; __asm__ volatile("" :: "r"(p));
	return t * 1e9 / loads;
}
static double ml_mhz(double (*now)(void))
{
	uint64_t x = 1, n = 200000; double t = now();
	__asm__ volatile("1: add %0,%0,#1\n add %0,%0,#1\n add %0,%0,#1\n add %0,%0,#1\n add %0,%0,#1\n add %0,%0,#1\n add %0,%0,#1\n add %0,%0,#1\n subs %1,%1,#1\n b.ne 1b\n" : "+r"(x), "+r"(n) :: "cc");
	return 200000. * 9 / (now() - t) / 1e6;   /* 8 dependent adds + subs/branch in one cycle */
}
static double ml_read(char *b, uint32_t len, double (*now)(void))
{
	uint64_t s = 0; uint32_t i; double t = now();
	for (i = 0; i < len; i += 64) { uint64_t a, c; __asm__ volatile("ldp %0,%1,[%2]\n ldp xzr,%1,[%2,#16]\n ldp xzr,%1,[%2,#32]\n ldp xzr,%1,[%2,#48]" : "=&r"(a), "=&r"(c) : "r"(b + i)); s += a; }
	t = now() - t; __asm__ volatile("" :: "r"(s));
	return len / t / 1e6;
}

#ifdef SGL_MEMLAT
#include <sys/mman.h>
#include <unistd.h>
/* SWEETGL backboardd log, every 12 s from second 60 on: the loads at rest and while CoreAnimation draws */
__attribute__((unused)) static void *ml_main(void *arg)
{
	static const uint32_t kb[] = {16, 64, 128, 192, 256, 384, 512, 1024, 8192}, pg[] = {8, 32, 128, 384, 512, 1024, 2048};
	uint32_t len = 8u << 20, i; (void)arg;
	char *b = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
	struct sched_param sp = {.sched_priority = 60};
	pthread_setname_np("sweetgl.memlat");
	pthread_setschedparam(pthread_self(), SCHED_RR, &sp);
	if (b == MAP_FAILED) return NULL;
	sleep(60);
	for (int n = 0; n < 40; n++, sleep(12)) {
		char o[400]; int l = 0; memset(b, 1, len);
		ml_mhz(sgw_now); double mhz = ml_mhz(sgw_now) * 8 / 9;
		for (i = 0; i < 9; i++) l += snprintf(o + l, sizeof(o) - l, " %u=%.0f", kb[i], ml_chase(b, kb[i] * 16, 64, 0, sgw_now, 40000));
		l += snprintf(o + l, sizeof(o) - l, " | pages");
		for (i = 0; i < 7; i++) l += snprintf(o + l, sizeof(o) - l, " %u=%.0f", pg[i], ml_chase(b, pg[i], 4096, 1, sgw_now, 40000));
		double r = ml_read(b, len, sgw_now), t = sgw_now();
		for (i = 0; i < 1000; i++) sgw_now();
		t = (sgw_now() - t) * 1e6;
		sweet_drm_log("sweetgl: MEMLAT cpu %u %.0f MHz, ns a load by KB:%s | read %.0f MB/s | clock call %.0f ns", sgw_cpu(), mhz, o, r, t);
	}
	return NULL;
}

/* what the worker's time goes to: by command (function offset in the library), and inside a draw by stage (ml_stage in eagl.c) */
static struct { void (*fn)(void *); unsigned n; double t; } ml_f[128];
uint64_t ml_st[32], ml_gl; unsigned ml_draws, ml_gln, ml_q[20000]; extern const char *ml_names[32];
/* the core's own counter, 26 MHz; differs between cores: too long a step is not counted */
uint64_t ml_ticks(void) { uint64_t c; __asm__ volatile("isb\n mrs %0, cntvct_el0" : "=r"(c)); return c; }
/* Mesa's part of a draw, marks set by mesa-fixup.py: time since the mark before */
uint64_t ml_m[32], ml_mt; double ml_nc[4];
void ml_mark(int i) { uint64_t t = ml_ticks(), d = t - ml_mt; ml_m[i] += d < 2600000 ? d : 0; ml_mt = t; }
extern const char __dso_handle[];
/* whole draws by where CA's thread last ran: on the worker's four cores or on the others; by draws since the worker changed to them */
static struct { unsigned n; uint64_t t; } ml_cl[2][4];
extern _Atomic int sgw_ca_cpu;
static void ml_draw_done(uint64_t t0, unsigned cpu)
{
	static unsigned cl = 9, since; uint64_t t = ml_ticks() - t0;
	if (sgw_cpu() != cpu || t > 2600000) return;
	since = cl != cpu >> 2 ? 0 : since + 1; cl = cpu >> 2;
	int o = atomic_load_explicit(&sgw_ca_cpu, memory_order_relaxed) >> 2 != (int)cl, b = since < 4 ? 0 : since < 16 ? 1 : since < 64 ? 2 : 3;
	ml_cl[o][b].n++; ml_cl[o][b].t += t;
}
static void sgw_x_draw(void *p);
static void ml_cmd_done(void (*fn)(void *), double t0)
{
	static double next, sum; double t = sgw_now(); unsigned h = (unsigned)((uintptr_t)fn >> 2) % 128, i;
	while (ml_f[h].fn != fn && ml_f[h].fn != NULL) h = (h + 1) % 128;
	ml_f[h].fn = fn; ml_f[h].n++; ml_f[h].t += t - t0; sum += t - t0;
	if (t < next) return;
	if (next != 0 && sum > .5) {
		for (int line = 0; line < 3; line++) {
			char o[240]; int l = 0;
			for (int k = 0; k < 8; k++) {
				unsigned b = 0;
				for (i = 1; i < 128; i++) b = ml_f[i].t > ml_f[b].t ? i : b;
				if (ml_f[b].t <= 0) break;
				l += snprintf(o + l, sizeof(o) - l, " %lx:%u:%.0f", (unsigned long)((const char *)(uintptr_t)ml_f[b].fn - __dso_handle), ml_f[b].n, ml_f[b].t * 1e3);
				ml_f[b].t = -1;
			}
			if (l > 0) sweet_drm_log("sweetgl: WT%d %.0f ms:%s", line, sum * 1e3, o);
		}
		const double hz = 26e6;         /* this phone's cntfrq_el0 reads 0 */
		for (int k = 0; k < 32 && ml_names[k] != NULL && ml_draws > 0;) {
			char o[240]; int l = 0;
			for (; l < 150 && k < 32 && ml_names[k] != NULL; k++) l += snprintf(o + l, sizeof(o) - l, " %s %.1f", ml_names[k], ml_st[k] * 1e6 / hz / ml_draws);
			sweet_drm_log("sweetgl: WS %u draws, us each:%s", ml_draws, o);
		}
		for (int o = 0; o < 2; o++) {
			char b[240]; int l = 0;
			for (int k = 0; k < 4; k++) l += snprintf(b + l, sizeof(b) - l, " %u x %.1f us,", ml_cl[o][k].n, ml_cl[o][k].n ? ml_cl[o][k].t / 26.0 / ml_cl[o][k].n : 0);
			sweet_drm_log("sweetgl: WC draws with CA's thread on the %s four cores, by draws since a change (0-3, 4-15, 16-63, 64+):%s", o ? "other" : "same", b);
		}
		if (ml_gln > 0) {
			static const char *nm[20] = {"main", "validate", "cso+vbuf", "batch", "index", "vertex", "vs rest", "fs rest", "varying", "jobs", "", "vs tex",
			    "vs samp", "vs const", "vs rsd", "", "fs tex", "fs samp", "fs const", "fs rsd"};
			for (int k = 0; k < 20;) {
				char o[240]; int l = 0;
				for (; l < 150 && k < 20; k++) if (nm[k][0]) l += snprintf(o + l, sizeof(o) - l, " %s %.1f,", nm[k], ml_m[k] * 1e6 / hz / ml_gln);
				sweet_drm_log("sweetgl: WM us a real draw:%s", o);
			}
			sweet_drm_log("sweetgl: WM 4 KB of GPU memory: 1024 stores in order %.0f us, jumping %.0f us, 256 loads %.0f us, memset %.0f us", ml_nc[0], ml_nc[1], ml_nc[2], ml_nc[3]);
		}
		sweet_drm_log("sweetgl: WS %u real draws, %.1f us each", ml_gln, ml_gln ? ml_gl * 1e6 / hz / ml_gln : 0);
		for (int line = 0; line < 8; line++) {
			char o[240]; int l = 0;
			for (int k = 0; k < 14; k++) {
				unsigned b = 0;
				for (i = 1; i < 20000; i++) b = ml_q[i] > ml_q[b] ? i : b;
				if (ml_q[b] == 0) break;
				l += snprintf(o + l, sizeof(o) - l, " %u:%.2f", b, ml_draws ? (double)ml_q[b] / ml_draws : 0);
				ml_q[b] = 0;
			}
			if (l > 0) sweet_drm_log("sweetgl: WQ questions a draw by line:%s", o);
		}
	}
	memset(ml_f, 0, sizeof(ml_f)); memset(ml_st, 0, sizeof(ml_st)); memset(ml_q, 0, sizeof(ml_q)); memset(ml_cl, 0, sizeof(ml_cl)); memset(ml_m, 0, sizeof(ml_m)); ml_draws = ml_gln = 0; ml_gl = 0; sum = 0; next = t + 10;
}
#define ML_CMD(fn, call) do { void (*ml_g)(void *) = fn; double ml_t = sgw_now(); unsigned ml_c = sgw_cpu(); uint64_t ml_k = ml_ticks(); call; if (ml_g == sgw_x_draw) ml_draw_done(ml_k, ml_c); ml_cmd_done(ml_g, ml_t); } while (0)
#endif
