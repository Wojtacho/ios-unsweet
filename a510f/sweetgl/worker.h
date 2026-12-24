/*
 * Round 138: the queue behind gen-worker.py's dispatch table (worker.c).
 *
 * CoreAnimation's display thread spent ~18 of its ~40 ms per swipe frame
 * inside GL (Mesa, eagl.c, the ioctls). Its calls go into a ring now; one
 * thread runs them in order through sgl_dispatch, with the context current
 * there. The caller waits only for results and in glFlush (the swap that
 * follows needs the frame's jobs submitted).
 *
 * Client vertex data and indices are copied when a draw is queued: CA's
 * vertex ring is reused before the worker gets there. Client vertex pointers
 * are therefore only kept here (struct sgw_ctx) and set by each draw.
 *
 * Round 159: at a frame's end the caller waited in glFenceSync and glFlush
 * until the worker had run the whole frame (~13 of ~32 ms on the home
 * screen), only so that the swap found the frame's jobs queued. With the
 * kernel's frame tickets (sweet_drm_pan.c) it goes on at once, and the
 * present waits in the kernel for what is still to come. It is at most one
 * frame ahead of the worker. CoreAnimation ends a frame for the display with
 * a fence and a flush; a flush without a fence (snapshots: somebody reads
 * the result) waits as before. SWEETGL_AHEAD=0: everything waits.
 */
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#ifdef __APPLE__
#include <pthread/qos.h>
#endif
#include "sgw.h"

void sweet_drm_log(const char *fmt, ...);

#define SGW_RING (1u << 20)
#define SGW_COPY_MAX (SGW_RING / 8)
#define SGW_BATCH 4096          /* bytes queued before the worker is told */
#define SGW_SPIN 3000            /* looks (~40 us on the A53) before a thread sleeps: a wake-up costs more */

struct sgw_cmd { void (*fn)(void *); uint32_t size, pad; };     /* 16 bytes; the arguments follow */

static uint8_t sgw_ring[SGW_RING] __attribute__((aligned(64)));
/* what the worker writes and what the callers write: on cache lines of their own */
static _Atomic uint64_t sgw_done __attribute__((aligned(64)));
static _Atomic int sgw_asleep;
static _Atomic uint64_t sgw_pub __attribute__((aligned(64)));
static _Atomic uint64_t sgw_want = UINT64_MAX;
static uint64_t sgw_head __attribute__((aligned(64)));          /* written so far; under sgw_lock */
static uint64_t sgw_seen;                                       /* sgw_done when last looked at; under sgw_lock */
static pthread_mutex_t sgw_lock = PTHREAD_MUTEX_INITIALIZER;    /* the callers' side */
static pthread_mutex_t sgw_mx = PTHREAD_MUTEX_INITIALIZER;      /* sleeping */
static pthread_cond_t sgw_work = PTHREAD_COND_INITIALIZER, sgw_ready = PTHREAD_COND_INITIALIZER;
static __thread bool sgw_self;

static struct {
	unsigned cmds, draws, waits, wakes, full, frames, ahead, by_slot[SGL_SLOTS + 1];
	uint64_t bytes;
	double flush, next;
	unsigned hops, far;                     /* round 169: the worker went on on another core, on one of the other four */
} sgw_st;
static struct { double t0; unsigned ahead; } sgw_fr;             /* round 148: this frame's first call; under sgw_lock */
unsigned sweet_frame_ahead(void);
void sweet_frame_mark(double t0, unsigned ahead0, double tf, double tr, unsigned ahead1, uint64_t to, double busy);
int sweet_drm_tickets(void);
void sweet_drm_ticket(uint64_t k, int submitted);
uint64_t sweet_drm_last_job(void);
/*
 * Round 159: flushes sweet_frame_mark has not been told about, oldest first;
 * under sgw_lock, but the worker fills in job and busy before sgw_done passes end.
 */
#define SGW_FRAMES 8
static struct sgw_frame { double t0, tf, tr; unsigned q0, q1; uint64_t end, job; double busy; } sgw_fq[SGW_FRAMES];
static unsigned sgw_fh, sgw_ft;         /* put in, told */
static uint64_t sgw_tk, sgw_fl_end;     /* tickets given out; where the last flush ends in the queue */
static double sgw_dry, sgw_fl_t;        /* the worker's: time without work since its last flush, that flush's end */

static double
sgw_now(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (double)ts.tv_sec + ts.tv_nsec * 1e-9;
}

static inline void
sgw_relax(void)
{
#ifdef __aarch64__
	__asm__ volatile("isb");
#else
	__asm__ volatile("" ::: "memory");
#endif
}

/* round 169: the core this runs on (iOS keeps its number in TPIDR_EL0); 0-3 and 4-7 share a cache each */
static inline unsigned
sgw_cpu(void)
{
#ifdef __APPLE__
	uint64_t c;
	__asm__ volatile("mrs %0, TPIDR_EL0" : "=r"(c));
	return (unsigned)(c & 0xfff);
#else
	return 0;
#endif
}
#ifdef SGL_MEMLAT
_Atomic int sgw_ca_cpu;
#include "memlat.h"
#else
#define ML_CMD(fn, call) call
#endif

static void *
sgw_main(void *arg)
{
	(void)arg;
	unsigned cpu = 0;
	sgw_self = true;
#ifdef __APPLE__
	pthread_setname_np("sweetgl.worker");
	/* not below what waits for it */
	struct sched_param sp = {.sched_priority = 60};
	int e = pthread_setschedparam(pthread_self(), SCHED_RR, &sp);
	if (e != 0) {
		pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
	}
	sweet_drm_log("sweetgl: WORKER runs CA's GL calls (priority 60: %d)", e);
#endif
	uint64_t pos = 0;
	for (;;) {
		uint64_t end = atomic_load(&sgw_pub);
		double dry = end == pos ? sgw_now() : 0;
		for (int i = 0; end == pos && i < SGW_SPIN; i++) {
			sgw_relax();
			end = atomic_load(&sgw_pub);
		}
		if (end == pos) {
			pthread_mutex_lock(&sgw_mx);
			atomic_store(&sgw_asleep, 1);
			while ((end = atomic_load(&sgw_pub)) == pos) {
				pthread_cond_wait(&sgw_work, &sgw_mx);
			}
			atomic_store(&sgw_asleep, 0);
			pthread_mutex_unlock(&sgw_mx);
		}
		sgw_dry += dry != 0 ? sgw_now() - dry : 0;
		while (pos != end) {
			struct sgw_cmd *c = (struct sgw_cmd *)(void *)(sgw_ring + pos % SGW_RING);
			uint32_t size = c->size;        /* its caller may reuse the bytes once done moves */
			unsigned now = sgw_cpu();
			if (now != cpu) {
				sgw_st.hops++;
				sgw_st.far += (now ^ cpu) >> 2 & 1;
				cpu = now;
			}
			if (c->fn != NULL) {
				ML_CMD(c->fn, c->fn(c + 1));
			}
			pos += size;
			atomic_store(&sgw_done, pos);
			if (pos >= atomic_load(&sgw_want)) {
				pthread_mutex_lock(&sgw_mx);
				atomic_store(&sgw_want, UINT64_MAX);
				pthread_cond_broadcast(&sgw_ready);
				pthread_mutex_unlock(&sgw_mx);
			}
		}
	}
	return NULL;
}

static int sgw_state = -1;

static void
sgw_start(void)
{
	const char *e = getenv("SWEETGL_WORKER");
	pthread_attr_t a;
	pthread_t th;
	pthread_attr_init(&a);
	pthread_attr_setdetachstate(&a, PTHREAD_CREATE_DETACHED);
	pthread_attr_setstacksize(&a, 4u << 20);        /* Mesa compiles shaders on it */
	sgw_state = !(e != NULL && e[0] == '0') && pthread_create(&th, &a, sgw_main, NULL) == 0;
	pthread_attr_destroy(&a);
#if defined(SGL_MEMLAT) && SGL_MEMLAT > 1
	pthread_t ml;
	pthread_create(&ml, NULL, ml_main, NULL);
#endif
}

bool
sgw_on(void)
{
	static pthread_once_t once = PTHREAD_ONCE_INIT;
	pthread_once(&once, sgw_start);
	return sgw_state == 1;
}

/* the queue's bytes up to sgw_head are the worker's */
static void
sgw_publish(void)
{
#ifdef SGL_MEMLAT
	atomic_store_explicit(&sgw_ca_cpu, (int)sgw_cpu(), memory_order_relaxed);
#endif
	if (atomic_load_explicit(&sgw_pub, memory_order_relaxed) == sgw_head) {
		return;
	}
	atomic_store(&sgw_pub, sgw_head);
	if (atomic_load(&sgw_asleep)) {
		pthread_mutex_lock(&sgw_mx);
		pthread_cond_signal(&sgw_work);
		pthread_mutex_unlock(&sgw_mx);
		sgw_st.wakes++;
	}
}

static void
sgw_wait(uint64_t target)
{
	for (int i = 0; i < SGW_SPIN; i++) {
		if (atomic_load(&sgw_done) >= target) {
			return;
		}
		sgw_relax();
	}
	pthread_mutex_lock(&sgw_mx);
	while (atomic_load(&sgw_done) < target) {
		if (atomic_load(&sgw_want) > target) {
			atomic_store(&sgw_want, target);
		}
		if (atomic_load(&sgw_done) >= target) {
			break;
		}
		pthread_cond_wait(&sgw_ready, &sgw_mx);
	}
	pthread_mutex_unlock(&sgw_mx);
}

/* room for a command with size bytes of arguments; takes sgw_lock until sgw_end */
static void *
sgw_put_locked(void (*fn)(void *), size_t size)
{
	uint32_t n = (uint32_t)((sizeof(struct sgw_cmd) + size + 15) & ~(size_t)15);
	uint32_t at = (uint32_t)(sgw_head % SGW_RING), pad = at + n > SGW_RING ? SGW_RING - at : 0;
	if (sgw_head + pad + n - sgw_seen > SGW_RING) {
		sgw_seen = atomic_load(&sgw_done);
		if (sgw_head + pad + n - sgw_seen > SGW_RING) {
			sgw_st.full++;
			sgw_publish();
			sgw_wait(sgw_head + pad + n - SGW_RING);
			sgw_seen = atomic_load(&sgw_done);
		}
	}
	if (pad != 0) {
		*(struct sgw_cmd *)(void *)(sgw_ring + at) = (struct sgw_cmd){NULL, pad, 0};
		sgw_head += pad;
		at = 0;
	}
	struct sgw_cmd *c = (struct sgw_cmd *)(void *)(sgw_ring + at);
	*c = (struct sgw_cmd){fn, n, 0};
	sgw_head += n;
	sgw_st.cmds++;
	sgw_st.bytes += n;
	return c + 1;
}

static void *
sgw_put(void (*fn)(void *), size_t size)
{
	pthread_mutex_lock(&sgw_lock);
	if (sgw_fr.t0 == 0) {
		sgw_fr.t0 = sgw_now();
		sgw_fr.ahead = sweet_frame_ahead() + (sgw_fh - sgw_ft);
	}
	return sgw_put_locked(fn, size);
}

static void
sgw_end(void)
{
	if (sgw_head - atomic_load_explicit(&sgw_pub, memory_order_relaxed) >= SGW_BATCH) {
		sgw_publish();
	}
	pthread_mutex_unlock(&sgw_lock);
}

static void
sgw_log(double t)
{
	if (t < sgw_st.next) {
		return;
	}
	if (sgw_st.next != 0) {
		char top[320] = "";
		for (int k = 0; k < 8; k++) {
			int b = 0;
			for (int i = 1; i <= SGL_SLOTS; i++) {
				b = sgw_st.by_slot[i] > sgw_st.by_slot[b] ? i : b;
			}
			if (sgw_st.by_slot[b] == 0) {
				break;
			}
			size_t l = strlen(top);
			snprintf(top + l, sizeof(top) - l, " %s %u", b == SGL_SLOTS ? "EAGL" : sgl_slot_names[b], sgw_st.by_slot[b]);
			sgw_st.by_slot[b] = 0;
		}
		sweet_drm_log("sweetgl: WORKER 10 s: %u flushes (%u ahead, waited %.1f ms), %u calls %u draws %llu KB, %u waits:%s; "
		    "%u wakes, %u ring full", sgw_st.frames, sgw_st.ahead, sgw_st.flush * 1e3, sgw_st.cmds, sgw_st.draws,
		    (unsigned long long)(sgw_st.bytes >> 10), sgw_st.waits, top, sgw_st.wakes, sgw_st.full);
		sweet_drm_log("sweetgl: WORKER cores: %u changes, %u to the other four, in %u flushes", sgw_st.hops, sgw_st.far, sgw_st.frames);
	}
	memset(&sgw_st, 0, sizeof(sgw_st));
	sgw_st.next = t + 10.0;
}

/* run fn(&arg) on the worker and wait; slot: for the counters */
static void
sgw_wait_call(int slot, void (*fn)(void *), void *arg)
{
	if (sgw_self) {
		fn(&arg);
		return;
	}
	*(void **)sgw_put(fn, sizeof(void *)) = arg;
	sgw_st.waits++;
	sgw_st.by_slot[slot]++;
	uint64_t target = sgw_head;
	sgw_publish();
	pthread_mutex_unlock(&sgw_lock);
	sgw_wait(target);
}

/* round 159: may the caller go on before the worker is through with a frame? */
bool
sgw_ahead(void)
{
	static _Atomic int st = -1;
	int a = atomic_load_explicit(&st, memory_order_relaxed);
	if (a < 0) {
		const char *e = getenv("SWEETGL_AHEAD");
		a = !sgw_on() || (e != NULL && e[0] == '0') ? 0 : sweet_drm_tickets();
		if (a >= 0) {           /* else: asked too early, the GPU service is not up */
			atomic_store(&st, a);
			sweet_drm_log("sweetgl: AHEAD %s", a ? "on: the caller goes on at a frame's end" : "off: glFlush waits for the worker");
		}
	}
	return a > 0;
}

/* eagl.c, round 154: fn(a) on the worker, in its place among the calls; does not wait */
struct sgw_note { void (*fn)(uint64_t); uint64_t a; };
static void sgw_x_note(void *p) { struct sgw_note *c = p; c->fn(c->a); }
void sgw_post(void (*fn)(uint64_t), uint64_t a);

void
sgw_post(void (*fn)(uint64_t), uint64_t a)
{
	if (!sgw_on() || sgw_self) {
		fn(a);
		return;
	}
	struct sgw_note *c = sgw_put(sgw_x_note, sizeof(*c));
	c->fn = fn;
	c->a = a;
	sgw_end();
}

struct sgw_ext { void (*fn)(void *); void *arg; };

static void
sgw_ext_run(void *p)
{
	struct sgw_ext *e = *(struct sgw_ext **)p;
	e->fn(e->arg);
}

/* eagl.c: fn(arg) where the GL contexts are current, after everything queued */
void
sgw_call(void (*fn)(void *), void *arg)
{
	if (!sgw_on() || sgw_self) {
		fn(arg);
		return;
	}
	struct sgw_ext e = {fn, arg};
	sgw_wait_call(SGL_SLOTS, sgw_ext_run, &e);
}

/* ---- vertex state ---- */

struct sgw_attr { bool on, client; GLint size; GLenum type; GLboolean norm; GLsizei stride; const uint8_t *ptr; };
#define SGW_ATTRS 16
#define SGW_POOL 32
static struct sgw_ctx {
	void *rctx;
	GLuint abuf, ebuf;
	bool odd;               /* vertex state not followed here: draws wait */
	struct sgw_attr a[SGW_ATTRS];
	struct { GLuint name[SGW_POOL + SGW_POOL / 2]; int n; } gen[2]; /* textures, framebuffers */
	/* round 159: the next ones; st 0 none, 1 the worker makes them, 2 there */
	struct sgw_more { _Atomic int st; GLuint name[SGW_POOL]; } more[2];
	bool fenced;            /* round 159: glFenceSync came, no draw since */
} sgw_ctxs[32];

/* under sgw_lock */
static struct sgw_ctx *
sgw_ctx_of(void *rctx)
{
	static struct sgw_ctx none = {.odd = true};
	static struct sgw_ctx *last = &none;
	if (last->rctx == rctx) {
		return last;
	}
	for (int k = 0; k < 2; k++) {
		for (size_t i = 0; i < sizeof(sgw_ctxs) / sizeof(sgw_ctxs[0]); i++) {
			if (sgw_ctxs[i].rctx == (k == 0 ? rctx : NULL)) {
				sgw_ctxs[i].rctx = rctx;
				return last = &sgw_ctxs[i];
			}
		}
	}
	return &none;           /* eagl.c has at most 32 contexts */
}

void
sgw_ctx_gone(void *rctx)
{
	pthread_mutex_lock(&sgw_lock);
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	if (s->rctx == rctx) {
		memset(s, 0, sizeof(*s));
	}
	pthread_mutex_unlock(&sgw_lock);
}

static void
sgw_odd(void *rctx)
{
	pthread_mutex_lock(&sgw_lock);
	sgw_ctx_of(rctx)->odd = true;
	pthread_mutex_unlock(&sgw_lock);
}

typedef void (*sgw_vap_fn)(void *, GLuint, GLint, GLenum, GLboolean, GLsizei, const void *);
typedef void (*sgw_u2_fn)(void *, GLenum, GLuint);
#define SGW_VAP ((sgw_vap_fn)sgl_dispatch[SLOT_VertexAttribPointerARB])

struct sgw_ptr { GLuint i; GLint size; GLenum type; GLboolean norm; GLsizei stride; const void *ptr; };
struct sgw_draw {
	void *rctx;
	GLenum mode, type;
	GLint first;
	GLsizei count;
	const void *indices;
	GLuint abuf;            /* CA's array buffer: client pointers need 0 */
	uint8_t elements, draw, n;
	struct sgw_ptr *p;      /* n of them */
};

static void
sgw_run_draw(struct sgw_draw *d)
{
	if (d->n > 0) {
		if (d->abuf != 0) {
			((sgw_u2_fn)sgl_dispatch[SLOT_BindBuffer])(d->rctx, GL_ARRAY_BUFFER, 0);
		}
		for (int k = 0; k < d->n; k++) {
			SGW_VAP(d->rctx, d->p[k].i, d->p[k].size, d->p[k].type, d->p[k].norm, d->p[k].stride, d->p[k].ptr);
		}
		if (d->abuf != 0) {
			((sgw_u2_fn)sgl_dispatch[SLOT_BindBuffer])(d->rctx, GL_ARRAY_BUFFER, d->abuf);
		}
	}
	if (!d->draw) {
		return;
	}
	if (d->elements) {
		((void (*)(void *, GLenum, GLsizei, GLenum, const void *))sgl_dispatch[SLOT_DrawElements])(d->rctx, d->mode,
		    d->count, d->type, d->indices);
	} else {
		((void (*)(void *, GLenum, GLint, GLsizei))sgl_dispatch[SLOT_DrawArrays])(d->rctx, d->mode, d->first, d->count);
	}
}

/* queued: the pointers follow the struct */
static void sgw_x_draw(void *p) { struct sgw_draw *d = p; d->p = (struct sgw_ptr *)(void *)(d + 1); sgw_run_draw(d); }
static void sgw_x_draw_wait(void *p) { sgw_run_draw(*(struct sgw_draw **)p); }

static size_t
sgw_elem(const struct sgw_attr *a)
{
	size_t t = 0;
	switch (a->type) {
	case GL_BYTE: case GL_UNSIGNED_BYTE: t = 1; break;
	case GL_SHORT: case GL_UNSIGNED_SHORT: case GL_HALF_FLOAT: case 0x8D61: t = 2; break;
	case GL_FLOAT: case GL_FIXED: case GL_INT: case GL_UNSIGNED_INT: t = 4; break;
	default: return 0;
	}
	return a->size >= 1 && a->size <= 4 ? t * (size_t)a->size : 0;
}

/* the client pointers as CA gave them (under sgw_lock) */
static void
sgw_real(struct sgw_draw *d, const struct sgw_ctx *s)
{
	d->abuf = s->abuf;
	for (GLuint i = 0; i < SGW_ATTRS; i++) {
		const struct sgw_attr *a = &s->a[i];
		if (a->client) {
			d->p[d->n++] = (struct sgw_ptr){i, a->size, a->type, a->norm, a->stride, a->ptr};
		}
	}
}

static void
sgw_real_arrays(void *rctx)
{
	struct sgw_ptr pt[SGW_ATTRS];
	struct sgw_draw d = {.rctx = rctx, .p = pt}, *p = &d;
	pthread_mutex_lock(&sgw_lock);
	sgw_real(&d, sgw_ctx_of(rctx));
	pthread_mutex_unlock(&sgw_lock);
	sgw_wait_call(SLOT_VertexAttribPointerARB, sgw_x_draw_wait, p);
}

static void
sgw_draw(void *rctx, GLenum mode, GLint first, GLsizei count, GLenum type, const void *indices, bool elements)
{
	struct sgw_draw d = {.rctx = rctx, .mode = mode, .type = type, .first = first, .count = count, .indices = indices,
	    .elements = elements, .draw = 1};
	struct sgw_ptr pt[SGW_ATTRS];
	pthread_mutex_lock(&sgw_lock);
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	s->fenced = false;
	sgw_st.draws++;
	size_t isz = type == GL_UNSIGNED_BYTE ? 1 : type == GL_UNSIGNED_SHORT ? 2 : 4, ibytes = 0;
	uint64_t lo = 0, hi = 0;
	int client = 0;
	bool ok = !s->odd && count > 0 && count <= 65536 && first >= 0;
	for (int i = 0; i < SGW_ATTRS; i++) {
		client += s->a[i].on && s->a[i].client;
	}
	if (ok && elements && s->ebuf == 0) {
		ok = indices != NULL && (type == GL_UNSIGNED_BYTE || type == GL_UNSIGNED_SHORT || type == GL_UNSIGNED_INT);
		ibytes = ok ? isz * (size_t)count : 0;
		lo = UINT64_MAX;
		for (GLsizei k = 0; ok && k < count; k++) {
			uint32_t v = isz == 1 ? ((const uint8_t *)indices)[k] : isz == 2 ? ((const uint16_t *)indices)[k] :
			    ((const uint32_t *)indices)[k];
			lo = v < lo ? v : lo;
			hi = v > hi ? v : hi;
		}
	} else if (ok && elements) {
		ok = !client;           /* indices in a buffer, vertices not: their range is unknown */
	} else {
		lo = (uint64_t)first;
		hi = (uint64_t)first + (uint64_t)(count > 0 ? count - 1 : 0);
	}
	/* the attributes' bytes; attributes of one interleaved vertex share a copy */
	struct { const uint8_t *from; size_t bytes, at; size_t stride; } r[SGW_ATTRS];
	int nr = 0, of[SGW_ATTRS] = {0};
	size_t total = (ibytes + 15) & ~(size_t)15;
	for (GLuint i = 0; ok && i < SGW_ATTRS; i++) {
		const struct sgw_attr *a = &s->a[i];
		size_t el = sgw_elem(a), st = a->stride > 0 ? (size_t)a->stride : el;
		if (!a->on || !a->client) {
			continue;
		}
		if (el == 0 || a->ptr == NULL || a->stride < 0) {
			ok = false;
			break;
		}
		const uint8_t *b = a->ptr + lo * st, *e = a->ptr + hi * st + el;
		int k = 0;
		for (; k < nr; k++) {
			const uint8_t *rb = r[k].from, *re = rb + r[k].bytes;
			const uint8_t *nb = b < rb ? b : rb, *ne = e > re ? e : re;
			if (r[k].stride == st && (size_t)(ne - nb) <= (size_t)(hi - lo + 1) * st) {
				r[k].from = nb;
				r[k].bytes = (size_t)(ne - nb);
				break;
			}
		}
		if (k == nr) {
			r[nr].from = b;
			r[nr].bytes = (size_t)(e - b);
			r[nr++].stride = st;
		}
		of[i] = k;
	}
	for (int k = 0; ok && k < nr; k++) {
		r[k].at = total;
		total += (r[k].bytes + 15 + 16) & ~(size_t)15;
		ok = total <= SGW_COPY_MAX;
	}
	if (!ok) {
		d.p = pt;
		sgw_real(&d, s);
		pthread_mutex_unlock(&sgw_lock);
		sgw_wait_call(elements ? SLOT_DrawElements : SLOT_DrawArrays, sgw_x_draw_wait, &d);
		return;
	}
	struct sgw_draw *q = sgw_put_locked(sgw_x_draw, sizeof(d) + (size_t)client * sizeof(struct sgw_ptr) + 16 + total);
	struct sgw_ptr *qp = (struct sgw_ptr *)(void *)(q + 1);
	uint8_t *data = (uint8_t *)(((uintptr_t)(qp + client) + 15) & ~(uintptr_t)15);
	if (ibytes != 0) {
		memcpy(data, indices, ibytes);
		d.indices = data;
	}
	for (int k = 0; k < nr; k++) {
		r[k].at += (uintptr_t)r[k].from & 15;           /* same alignment as CA's */
		memcpy(data + r[k].at, r[k].from, r[k].bytes);
	}
	d.abuf = s->abuf;
	for (GLuint i = 0; i < SGW_ATTRS; i++) {
		const struct sgw_attr *a = &s->a[i];
		if (a->on && a->client) {
			/* where vertex 0 would be: the draw's vertex numbers stay */
			uintptr_t v0 = (uintptr_t)(data + r[of[i]].at) + ((uintptr_t)a->ptr - (uintptr_t)r[of[i]].from);
			qp[d.n++] = (struct sgw_ptr){i, a->size, a->type, a->norm, a->stride, (const void *)v0};
		}
	}
	*q = d;
	sgw_end();
}

static void
sgw_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{
	sgw_draw(rctx, mode, first, count, 0, NULL, false);
}

static void
sgw_DrawElements(void *rctx, GLenum mode, GLsizei count, GLenum type, const void *indices)
{
	sgw_draw(rctx, mode, 0, count, type, indices, true);
}

static void
sgw_VertexAttribPointerARB(void *rctx, GLuint i, GLint size, GLenum type, GLboolean norm, GLsizei stride, const void *ptr)
{
	pthread_mutex_lock(&sgw_lock);
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	if (i < SGW_ATTRS) {
		s->a[i] = (struct sgw_attr){s->a[i].on, s->abuf == 0 && ptr != NULL, size, type, norm, stride, ptr};
		if (s->a[i].client && !s->odd) {
			pthread_mutex_unlock(&sgw_lock);        /* set by the draws that use it */
			return;
		}
	}
	struct sgw_draw *d = sgw_put_locked(sgw_x_draw, sizeof(*d) + sizeof(struct sgw_ptr));
	*d = (struct sgw_draw){.rctx = rctx, .n = 1};
	*(struct sgw_ptr *)(void *)(d + 1) = (struct sgw_ptr){i, size, type, norm, stride, ptr};
	sgw_end();
}

struct sgw_u2 { void *rctx; GLenum a; GLuint b; };
static void sgw_x_en(void *p) { struct sgw_u2 *c = p; ((void (*)(void *, GLuint))sgl_dispatch[c->a])(c->rctx, c->b); }
static void sgw_x_bb(void *p) { struct sgw_u2 *c = p; ((sgw_u2_fn)sgl_dispatch[SLOT_BindBuffer])(c->rctx, c->a, c->b); }

static void
sgw_en(void *rctx, int slot, GLuint i, bool on)
{
	struct sgw_u2 *c = sgw_put(sgw_x_en, sizeof(*c));
	*c = (struct sgw_u2){rctx, (GLenum)slot, i};
	if (i < SGW_ATTRS) {
		sgw_ctx_of(rctx)->a[i].on = on;
	}
	sgw_end();
}

static void sgw_EnableVertexAttribArrayARB(void *rctx, GLuint i) { sgw_en(rctx, SLOT_EnableVertexAttribArrayARB, i, true); }
static void sgw_DisableVertexAttribArrayARB(void *rctx, GLuint i) { sgw_en(rctx, SLOT_DisableVertexAttribArrayARB, i, false); }

static void
sgw_BindVertexArray(void *rctx, GLuint v)
{
	struct sgw_u2 *c = sgw_put(sgw_x_en, sizeof(*c));
	*c = (struct sgw_u2){rctx, SLOT_BindVertexArray, v};
	sgw_ctx_of(rctx)->odd |= v != 0;
	sgw_end();
}

static void
sgw_BindBuffer(void *rctx, GLenum target, GLuint b)
{
	struct sgw_u2 *c = sgw_put(sgw_x_bb, sizeof(*c));
	*c = (struct sgw_u2){rctx, target, b};
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	if (target == GL_ARRAY_BUFFER) {
		s->abuf = b;
	} else if (target == GL_ELEMENT_ARRAY_BUFFER) {
		s->ebuf = b;
	}
	sgw_end();
}

struct sgw_names { void *rctx; GLsizei n; int slot; GLuint *names; };

static void
sgw_x_names(void *p)
{
	struct sgw_names *c = *(struct sgw_names **)p;
	((void (*)(void *, GLsizei, GLuint *))sgl_dispatch[c->slot])(c->rctx, c->n, c->names);
}

static void
sgw_DeleteBuffers(void *rctx, GLsizei n, const GLuint *names)
{
	struct sgw_names c = {rctx, n, SLOT_DeleteBuffers, (GLuint *)(uintptr_t)names};
	pthread_mutex_lock(&sgw_lock);
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	for (GLsizei i = 0; i < n && names != NULL; i++) {
		s->abuf = s->abuf == names[i] ? 0 : s->abuf;
		s->ebuf = s->ebuf == names[i] ? 0 : s->ebuf;
	}
	pthread_mutex_unlock(&sgw_lock);
	sgw_wait_call(SLOT_DeleteBuffers, sgw_x_names, &c);
}

/* round 159: the worker fills the next stock */
struct sgw_fill_c { void *rctx; int slot; struct sgw_more *m; };

static void
sgw_x_more(void *p)
{
	struct sgw_fill_c *c = p;
	((void (*)(void *, GLsizei, GLuint *))sgl_dispatch[c->slot])(c->rctx, SGW_POOL, c->m->name);
	atomic_store(&c->m->st, 2);
}

/* new names come from a stock: CA makes offscreen targets all the time */
static void
sgw_gen(void *rctx, int kind, int slot, GLsizei n, GLuint *names)
{
	bool ahead = sgw_ahead();
	pthread_mutex_lock(&sgw_lock);
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	bool have = s->rctx == rctx && n > 0 && n <= SGW_POOL && names != NULL;
	if (have && atomic_load(&s->more[kind].st) == 2 && s->gen[kind].n <= SGW_POOL / 2) {
		for (int i = 0; i < SGW_POOL; i++) {
			if (s->more[kind].name[i] != 0) {
				s->gen[kind].name[s->gen[kind].n++] = s->more[kind].name[i];
			}
		}
		atomic_store(&s->more[kind].st, 0);
	}
	if (have && s->gen[kind].n >= n) {
		for (GLsizei i = 0; i < n; i++) {
			names[i] = s->gen[kind].name[--s->gen[kind].n];
		}
		if (ahead && s->gen[kind].n <= SGW_POOL / 2 && atomic_load(&s->more[kind].st) == 0) {
			atomic_store(&s->more[kind].st, 1);
			*(struct sgw_fill_c *)sgw_put_locked(sgw_x_more, sizeof(struct sgw_fill_c)) =
			    (struct sgw_fill_c){rctx, slot, &s->more[kind]};
		}
		pthread_mutex_unlock(&sgw_lock);
		return;
	}
	pthread_mutex_unlock(&sgw_lock);
	struct sgw_names c = {rctx, n, slot, names};
	sgw_wait_call(slot, sgw_x_names, &c);
	if (have) {
		GLuint more[SGW_POOL] = {0};
		c = (struct sgw_names){rctx, SGW_POOL, slot, more};
		sgw_wait_call(slot, sgw_x_names, &c);
		pthread_mutex_lock(&sgw_lock);
		s = sgw_ctx_of(rctx);
		for (int i = 0; s->rctx == rctx && i < SGW_POOL && s->gen[kind].n < SGW_POOL; i++) {
			if (more[i] != 0) {
				s->gen[kind].name[s->gen[kind].n++] = more[i];
			}
		}
		pthread_mutex_unlock(&sgw_lock);
	}
}

static void sgw_GenTextures(void *rctx, GLsizei n, GLuint *t) { sgw_gen(rctx, 0, SLOT_GenTextures, n, t); }
static void sgw_GenFramebuffersEXT(void *rctx, GLsizei n, GLuint *f) { sgw_gen(rctx, 1, SLOT_GenFramebuffersEXT, n, f); }

struct sgw_tex { void *rctx; GLenum target; GLint level, ifmt; GLsizei w, h; GLint border; GLenum fmt, type; const void *px; };

static void
sgw_run_tex(const struct sgw_tex *c)
{
	((void (*)(void *, GLenum, GLint, GLint, GLsizei, GLsizei, GLint, GLenum, GLenum, const void *))
	    sgl_dispatch[SLOT_TexImage2D])(c->rctx, c->target, c->level, c->ifmt, c->w, c->h, c->border, c->fmt, c->type, c->px);
}

static void sgw_x_tex(void *p) { sgw_run_tex(p); }
static void sgw_x_tex_wait(void *p) { sgw_run_tex(*(struct sgw_tex **)p); }

static void
sgw_TexImage2D(void *rctx, GLenum target, GLint level, GLint ifmt, GLsizei w, GLsizei h, GLint border, GLenum fmt,
    GLenum type, const void *px)
{
	struct sgw_tex c = {rctx, target, level, ifmt, w, h, border, fmt, type, px};
	if (px != NULL) {
		sgw_wait_call(SLOT_TexImage2D, sgw_x_tex_wait, &c);     /* reads CA's pixels */
		return;
	}
	*(struct sgw_tex *)sgw_put(sgw_x_tex, sizeof(c)) = c;
	sgw_end();
}

/*
 * Round 139: CA asks for errors 2-3 times a frame, and each question waited
 * for the queue. It gets the last error the worker found, a little late.
 */
static _Atomic GLenum sgw_err;
struct sgw_rc { void *rctx; };

static void
sgw_x_err(void *p)
{
	GLenum e = ((GLenum (*)(void *))sgl_dispatch[SLOT_GetError])(((struct sgw_rc *)p)->rctx);
	if (e != GL_NO_ERROR) {
		atomic_store(&sgw_err, e);
	}
}

static GLenum
sgw_GetError(void *rctx)
{
	((struct sgw_rc *)sgw_put(sgw_x_err, sizeof(struct sgw_rc)))->rctx = rctx;
	sgw_end();
	return atomic_exchange(&sgw_err, GL_NO_ERROR);
}

/* ---- round 159: a frame's end ---- */

/* sgw_lock held: tell about the flushes the worker is through with */
static void
sgw_tell(void)
{
	uint64_t done = atomic_load(&sgw_done);
	while (sgw_ft != sgw_fh && sgw_fq[sgw_ft % SGW_FRAMES].tr != 0 && sgw_fq[sgw_ft % SGW_FRAMES].end <= done) {
		const struct sgw_frame *f = &sgw_fq[sgw_ft++ % SGW_FRAMES];
		sweet_frame_mark(f->t0, f->q0, f->tf, f->tr, f->q1, f->job, f->busy);
	}
}

struct sgw_fl { void *rctx; uint64_t k; struct sgw_frame *f; };

static void
sgw_x_flush(void *p)
{
	struct sgw_fl *c = p;
	((void (*)(void *))sgl_dispatch[SLOT_Flush])(c->rctx);
	if (c->k != 0) {
		sweet_drm_ticket(c->k, 1);              /* its jobs are all queued */
	}
	double t = sgw_now();
	if (c->f != NULL) {
		c->f->job = sweet_drm_last_job();
		c->f->busy = sgw_fl_t != 0 ? t - sgw_fl_t - sgw_dry : 0;
	}
	sgw_fl_t = t;
	sgw_dry = 0;
}

static void
sgw_Flush(void *rctx)
{
	if (sgw_self) {
		((void (*)(void *))sgl_dispatch[SLOT_Flush])(rctx);
		return;
	}
	bool on = sgw_ahead();
	struct sgw_fl *c = sgw_put(sgw_x_flush, sizeof(*c));
	double tf = sgw_now();
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	bool go = on && s->fenced;
	s->fenced = false;
	uint64_t before = sgw_fl_end, mine = sgw_head, k = on ? ++sgw_tk : 0;
	struct sgw_frame *f = sgw_fh - sgw_ft < SGW_FRAMES ? &sgw_fq[sgw_fh++ % SGW_FRAMES] : NULL;
	if (f != NULL) {
		*f = (struct sgw_frame){.t0 = sgw_fr.t0, .q0 = sgw_fr.ahead, .tf = tf, .end = mine};
	}
	*c = (struct sgw_fl){rctx, k, f};
	sgw_fr.t0 = 0;
	sgw_fl_end = mine;
	sgw_st.frames++;
	sgw_st.ahead += go;
	if (!go) {
		sgw_st.waits++;
		sgw_st.by_slot[SLOT_Flush]++;
	}
	sgw_publish();          /* now: the swap that follows may wait for these jobs */
	pthread_mutex_unlock(&sgw_lock);
	sgw_wait(go ? before : mine);
	if (k != 0) {
		sweet_drm_ticket(k, 0);
	}
	double tr = sgw_now();
	pthread_mutex_lock(&sgw_lock);
	sgw_st.flush += tr - tf;
	sgw_tell();
	if (f != NULL) {
		f->q1 = sweet_frame_ahead() + (sgw_fh - sgw_ft) - 1;
		f->tr = tr;
		sgw_tell();
	}
	sgw_log(tr);
	pthread_mutex_unlock(&sgw_lock);
}

/*
 * Fences: the caller gets one of these at once, the worker makes the real
 * one. A pointer from elsewhere is Mesa's own (AHEAD off, or none was free).
 */
#define SGW_SYNCS 256
#define SGW_SYNC_FAILED ((GLsync)(uintptr_t)1)
static struct sgw_sync { _Atomic(GLsync) real; _Atomic int used; } sgw_syncs[SGW_SYNCS];

static struct sgw_sync *
sgw_sync_of(GLsync y)
{
	uintptr_t at = (uintptr_t)y - (uintptr_t)sgw_syncs;
	return at < sizeof(sgw_syncs) && at % sizeof(sgw_syncs[0]) == 0 ? &sgw_syncs[at / sizeof(sgw_syncs[0])] : NULL;
}

struct sgw_fence { void *rctx; GLenum cond; GLbitfield flags; struct sgw_sync *y; GLsync r; };

static void
sgw_run_fence(struct sgw_fence *c)
{
	c->r = ((GLsync (*)(void *, GLenum, GLbitfield))sgl_dispatch[SLOT_FenceSync])(c->rctx, c->cond, c->flags);
	if (c->y != NULL) {
		atomic_store(&c->y->real, c->r != NULL ? c->r : SGW_SYNC_FAILED);
	}
}

static void sgw_x_fence(void *p) { sgw_run_fence(p); }
static void sgw_x_fence_wait(void *p) { sgw_run_fence(*(struct sgw_fence **)p); }

static GLsync
sgw_FenceSync(void *rctx, GLenum cond, GLbitfield flags)
{
	struct sgw_fence a = {rctx, cond, flags, NULL, NULL};
	if (sgw_ahead() && !sgw_self) {
		static unsigned next;
		struct sgw_fence *c = sgw_put(sgw_x_fence, sizeof(*c));
		for (int i = 0; i < SGW_SYNCS && a.y == NULL; i++) {
			struct sgw_sync *y = &sgw_syncs[next++ % SGW_SYNCS];
			a.y = atomic_load(&y->used) == 0 ? y : NULL;
		}
		*c = a;
		if (a.y != NULL) {
			atomic_store(&a.y->real, NULL);
			atomic_store(&a.y->used, 1);
			sgw_ctx_of(rctx)->fenced = true;
			sgw_end();
			return (GLsync)a.y;
		}
		((struct sgw_cmd *)(void *)c)[-1].fn = NULL;    /* none free: no command after all */
		sgw_end();
	}
	sgw_wait_call(SLOT_FenceSync, sgw_x_fence_wait, &a);
	return a.r;
}

struct sgw_syn { void *rctx; GLsync y; GLbitfield flags; GLuint64 timeout; GLenum pname; GLsizei size, *len; GLint *val; int op; GLenum r; };
enum { SGW_DELETE, SGW_CLIENT_WAIT, SGW_SERVER_WAIT, SGW_GET, SGW_IS };

/* on the worker: every fence made before this call has its real one */
static void
sgw_run_sync(struct sgw_syn *c)
{
	struct sgw_sync *y = sgw_sync_of(c->y);
	GLsync g = y != NULL ? atomic_load(&y->real) : c->y;
	bool none = y != NULL && (g == NULL || g == SGW_SYNC_FAILED);   /* could not be made: as if it had passed */
	switch (c->op) {
	case SGW_DELETE:
		if (!none) {
			((void (*)(void *, GLsync))sgl_dispatch[SLOT_DeleteSync])(c->rctx, g);
		}
		if (y != NULL) {
			atomic_store(&y->used, 0);
		}
		break;
	case SGW_CLIENT_WAIT:
		c->r = none ? GL_ALREADY_SIGNALED : ((GLenum (*)(void *, GLsync, GLbitfield, GLuint64))
		    sgl_dispatch[SLOT_ClientWaitSync])(c->rctx, g, c->flags, c->timeout);
		break;
	case SGW_SERVER_WAIT:
		if (!none) {
			((void (*)(void *, GLsync, GLbitfield, GLuint64))sgl_dispatch[SLOT_WaitSync])(c->rctx, g, c->flags, c->timeout);
		}
		break;
	case SGW_GET:
		if (!none) {
			((void (*)(void *, GLsync, GLenum, GLsizei, GLsizei *, GLint *))sgl_dispatch[SLOT_GetSynciv])(c->rctx, g,
			    c->pname, c->size, c->len, c->val);
		} else if (c->size > 0 && c->val != NULL) {
			c->val[0] = c->pname == GL_SYNC_STATUS ? GL_SIGNALED : 0;
			if (c->len != NULL) {
				*c->len = 1;
			}
		}
		break;
	default:
		c->r = none ? GL_TRUE : ((GLboolean (*)(void *, GLsync))sgl_dispatch[SLOT_IsSync])(c->rctx, g);
	}
}

static void sgw_x_sync(void *p) { sgw_run_sync(p); }
static void sgw_x_sync_wait(void *p) { sgw_run_sync(*(struct sgw_syn **)p); }

static void
sgw_DeleteSync(void *rctx, GLsync y)
{
	*(struct sgw_syn *)sgw_put(sgw_x_sync, sizeof(struct sgw_syn)) = (struct sgw_syn){.rctx = rctx, .y = y, .op = SGW_DELETE};
	sgw_end();
}

static GLenum
sgw_ClientWaitSync(void *rctx, GLsync y, GLbitfield flags, GLuint64 timeout)
{
	struct sgw_sync *q = sgw_sync_of(y);
	if (q != NULL && timeout == 0 && atomic_load(&q->real) == NULL) {
		/* only asks, and the worker has not come to it */
		pthread_mutex_lock(&sgw_lock);
		sgw_publish();
		pthread_mutex_unlock(&sgw_lock);
		return GL_TIMEOUT_EXPIRED;
	}
	struct sgw_syn a = {.rctx = rctx, .y = y, .flags = flags, .timeout = timeout, .op = SGW_CLIENT_WAIT};
	sgw_wait_call(SLOT_ClientWaitSync, sgw_x_sync_wait, &a);
	return a.r;
}

static void
sgw_WaitSync(void *rctx, GLsync y, GLbitfield flags, GLuint64 timeout)
{
	struct sgw_syn a = {.rctx = rctx, .y = y, .flags = flags, .timeout = timeout, .op = SGW_SERVER_WAIT};
	sgw_wait_call(SLOT_WaitSync, sgw_x_sync_wait, &a);
}

static void
sgw_GetSynciv(void *rctx, GLsync y, GLenum pname, GLsizei size, GLsizei *len, GLint *val)
{
	struct sgw_syn a = {.rctx = rctx, .y = y, .pname = pname, .size = size, .len = len, .val = val, .op = SGW_GET};
	sgw_wait_call(SLOT_GetSynciv, sgw_x_sync_wait, &a);
}

static GLboolean
sgw_IsSync(void *rctx, GLsync y)
{
	struct sgw_syn a = {.rctx = rctx, .y = y, .op = SGW_IS};
	sgw_wait_call(SLOT_IsSync, sgw_x_sync_wait, &a);
	return (GLboolean)a.r;
}

/* names for a debugger, and each one waited for the worker (3-5 a second) */
static void
sgw_LabelObjectEXT(void *rctx, GLenum type, GLuint object, GLsizei length, const GLchar *label)
{
	(void)rctx;
	(void)type;
	(void)object;
	(void)length;
	(void)label;
}
