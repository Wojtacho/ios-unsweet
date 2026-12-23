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
	unsigned cmds, draws, waits, wakes, full, frames, by_slot[SGL_SLOTS + 1];
	uint64_t bytes;
	double flush, next;
} sgw_st;
static struct { double t0; unsigned ahead; } sgw_fr;             /* round 148: this frame's first call; under sgw_lock */
unsigned sweet_frame_ahead(void);
void sweet_frame_mark(double t0, unsigned ahead0, double tf, double tr);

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

static void *
sgw_main(void *arg)
{
	(void)arg;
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
		while (pos != end) {
			struct sgw_cmd *c = (struct sgw_cmd *)(void *)(sgw_ring + pos % SGW_RING);
			uint32_t size = c->size;        /* its caller may reuse the bytes once done moves */
			if (c->fn != NULL) {
				c->fn(c + 1);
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
		sgw_fr.ahead = sweet_frame_ahead();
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
		sweet_drm_log("sweetgl: WORKER 10 s: %u flushes (waited %.1f ms), %u calls %u draws %llu KB, %u waits:%s; %u wakes, "
		    "%u ring full", sgw_st.frames, sgw_st.flush * 1e3, sgw_st.cmds, sgw_st.draws,
		    (unsigned long long)(sgw_st.bytes >> 10), sgw_st.waits, top, sgw_st.wakes, sgw_st.full);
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
	bool flush = slot >= 0 && slot < SGL_SLOTS && strcmp(sgl_slot_names[slot], "glFlush") == 0;
	double t0 = flush ? sgw_now() : 0;
	*(void **)sgw_put(fn, sizeof(void *)) = arg;
	sgw_st.waits++;
	sgw_st.by_slot[slot]++;
	uint64_t target = sgw_head;
	sgw_publish();
	pthread_mutex_unlock(&sgw_lock);
	sgw_wait(target);
	if (flush) {
		double t = sgw_now();
		pthread_mutex_lock(&sgw_lock);
		sgw_st.flush += t - t0;
		sgw_st.frames++;
		sweet_frame_mark(sgw_fr.t0, sgw_fr.ahead, t0, t);
		sgw_fr.t0 = 0;
		sgw_log(t);
		pthread_mutex_unlock(&sgw_lock);
	}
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
	struct { GLuint name[SGW_POOL]; int n; } gen[2];        /* textures, framebuffers */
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

/* new names come from a stock: CA makes offscreen targets all the time */
static void
sgw_gen(void *rctx, int kind, int slot, GLsizei n, GLuint *names)
{
	pthread_mutex_lock(&sgw_lock);
	struct sgw_ctx *s = sgw_ctx_of(rctx);
	bool have = s->rctx == rctx && n > 0 && n <= SGW_POOL && names != NULL;
	if (have && s->gen[kind].n >= n) {
		for (GLsizei i = 0; i < n; i++) {
			names[i] = s->gen[kind].name[--s->gen[kind].n];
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
