/*
 * SweetMali: kernel driver for the A510F's Mali-T720 MP2 (Exynos 7580),
 * shaped after Linux panfrost (drivers/gpu/drm/panfrost) so that Mesa's
 * panfrost driver can sit on top of it through a small DRM emulation layer
 * in user space (as joranv1/ios-sailfish did for freedreno / SweetGPU).
 *
 * Hardware (a510f/NOTES.md, GPU milestones 1 and 2a): Mali at 0x11400000,
 * G3D power domain PMU 0x10464060/64 (S-Boot leaves it on, BUCK4 1.0 V),
 * CMU_G3D 0x11460000 (GPU clocked from aclk_g3d_400), CMU_TOP 0x10010000.
 * GPU_ID 0x07201000: 2 shader cores, 1 tiler, 1 L2, 3 job slots, 4 AS.
 *
 * One GPU address space (AS0) for every client, 4-level Mali LPAE tables
 * grown on demand (io-pgtable-arm ARM_MALI_LPAE: table type 3, leaf type 1,
 * HAP rw bits 6/7, outer shareable, attr 0; MEMATTR 0x888D88), MMU lock +
 * FLUSH_PT after each change (panfrost_mmu.c). Submits are synchronous: the
 * call returns when the job chain is done, which keeps the vertex/tiler ->
 * fragment ordering Mesa expects without fences. A failing job is
 * hard-stopped and the GPU reset and set up again.
 *
 * User client (IOServiceOpen type 0), selectors:
 *   10 BO_NEW     in [size, flags]  out [handle, gpu_va, user_va, size]
 *   11 BO_FREE    in [handle]
 *   12 IMPORT     in [IOSurface id] out [handle, gpu_va, user_va, size]
 *   13 SUBMIT     in [jc, requirements (bit 0 = fragment)]  out [js status, us]
 *   14 WAIT       in [handle, timeout]  (no-op)
 *   17 SUBMIT_ASYNC in [jc, requirements(, display surface ids)]  out [sequence number]  (job queue)
 *   18 WAIT_SEQ   in [seq, block]  out [done]
 *   15 GET_PARAM  in [panfrost DRM_PANFROST_PARAM_*]  out [value]
 *
 * Round 116, fast paths (IOConnectTrapN: no Mach message, ~5 us instead of
 * ~50 us on these cores; sweetgl made ~75 SweetMali calls per frame):
 *   trap 0 SUBMIT_ASYNC (jc, requirements, user u64[2] <- [seq, failed jobs], display surface id)
 *   trap 1 WAIT_SEQ     (seq, block) -> kIOReturnSuccess when done, else kIOReturnTimeout
 *   trap 2 BO_FREE      (handle)
 *   trap 3 HELLO        () -> kIOReturnSuccess
 * and clientMemoryForType 0: one read-only page (MaliShared) with the queue's
 * done / submitted sequence numbers, so "is job N done?" needs no kernel call.
 */
#include <pexpert/arm64/board_config.h>
#if defined(ARM64_BOARD_CONFIG_SWEET)
#include <IOKit/IOService.h>
#include <IOKit/IOUserClient.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <libkern/c++/OSArray.h>
#include <pexpert/pexpert.h>
#include <kern/clock.h>
#include <IOKit/system.h>
#include <sys/proc.h>

extern "C" void sweet_mali_publish(IOService *provider);

#if defined(SWEET_GIC_V2)
#include "SweetSurface.h"

extern "C" vm_offset_t ml_io_map(vm_offset_t phys_addr, vm_size_t size);
extern "C" vm_offset_t ml_vtophys(vm_offset_t va);

#define MALI_PA         0x11400000u
#define PMU_PD_PA       0x10464000u
#define CMU_G3D_PA      0x11460000u
#define CMU_TOP_PA      0x10010000u

#define GPU_ID                  0x000
#define GPU_IRQ_RAWSTAT         0x020
#define GPU_IRQ_CLEAR           0x024
#define GPU_IRQ_MASK            0x028
#define GPU_COMMAND             0x030
#define GPU_STATUS              0x034
#define SHADER_PRESENT          0x100
#define TILER_PRESENT           0x110
#define L2_PRESENT              0x120
#define SHADER_READY            0x140
#define TILER_READY             0x150
#define L2_READY                0x160
#define SHADER_PWRON            0x180
#define TILER_PWRON             0x190
#define L2_PWRON                0x1a0
#define GPU_SHADER_CONFIG       0xf04           /* implementation specific (quirks) */
#define JOB_INT_RAWSTAT         0x1000
#define JOB_INT_CLEAR           0x1004
#define JOB_INT_MASK            0x1008
#define JS(n, r)                (0x1800 + (n) * 0x80 + (r))
#define JS_HEAD                 0x00
#define JS_STATUS               0x24
#define JS_COMMAND              0x20
#define JS_HEAD_NEXT            0x40
#define JS_AFFINITY_NEXT        0x50
#define JS_CONFIG_NEXT          0x58
#define JS_COMMAND_NEXT         0x60
#define MMU_INT_RAWSTAT         0x2000
#define MMU_INT_CLEAR           0x2004
#define MMU_INT_MASK            0x2008
#define AS(n, r)                (0x2400 + (n) * 0x40 + (r))
#define AS_TRANSTAB_LO          0x00
#define AS_TRANSTAB_HI          0x04
#define AS_MEMATTR_LO           0x08
#define AS_MEMATTR_HI           0x0c
#define AS_LOCKADDR_LO          0x10
#define AS_LOCKADDR_HI          0x14
#define AS_COMMAND              0x18
#define AS_FAULTSTATUS          0x1c
#define AS_FAULTADDRESS_LO      0x20
#define AS_FAULTADDRESS_HI      0x24
#define AS_STATUS               0x28

#define AS_COMMAND_UPDATE       1
#define AS_COMMAND_LOCK         2
#define AS_COMMAND_FLUSH_PT     4
#define AS_COMMAND_FLUSH_MEM    5

#define MALI_PTE_LEAF           (1ull | (3ull << 6) | (2ull << 8))      /* type 1, HAP rw, outer shareable, attr 0 */
#define MALI_PTE_TABLE          3ull
#define MALI_VA_BASE            0x10000000ull   /* GPU VAs handed out from here (MMU_FEATURES: 33-bit VA) */
#define MALI_VA_LIMIT           0x1f0000000ull
#define MALI_MAX_TABLES         2048    /* each L3 table maps 2 MB */
#define MALI_TIMEOUT_MS         2000

static vm_offset_t g_gpu, g_pmu, g_g3d, g_top;
static bool g_pll_on, g_pll_failed;
extern "C" volatile uint32_t a510f_g3d_vsel;    /* a510f_touch.c */
extern "C" uint32_t a510f_g3d_mhz;
static IOLock *g_lock;
/*
 * Round 114: the GPU page tables, VA allocator and AS0 MMU commands have their
 * own lock. g_lock is held by the queue worker for the whole of every GPU job
 * (up to ~60 ms), and BO_NEW/BO_FREE took it for gpu_map/gpu_unmap: a buffer
 * allocation in backboardd waited for the running job (BO_NEW up to 107 ms,
 * round 112). Mapping unused VA while a job runs is what Linux panfrost does.
 * Lock order: g_lock, then g_mmu (the reset after a failed job takes both).
 */
static IOLock *g_mmu;
/*
 * Round 115: what each slow frame waited on. Since the last present
 * (SweetFramebuffer calls sweetmali_frame_mark): time in BO_NEW, BO_FREE,
 * IMPORT, submits, WAIT_SEQ, the GPU's job time and how long jobs sat in
 * the queue. Gaps over 60 ms keep the 10 worst per 10 s, printed with the
 * call stats ("SWEET MALI slow frames").
 */
enum { FR_NEW, FR_FREE, FR_IMP, FR_SUB, FR_WAIT, FR_OTHER, FR_GPU, FR_QWAIT, FR_N };
static uint64_t g_fr[FR_N];            /* mach time units, FR_GPU/FR_QWAIT in us */
static uint32_t g_fr_jobs, g_fr_newn;
struct MaliSlow { uint32_t gap_ms, ms[FR_N], jobs, newn; };
static MaliSlow g_slow[10];
static uint32_t g_slow_n, g_slow_seen;
static IOSimpleLock *g_slow_lock;
void sweetmali_frame_mark(uint64_t gap_abs);     /* called by SweetFramebuffer present (0144) */
/*
 * Round 116: the G3D clock changes while running, for clock A/B tests in one
 * boot. The autopilot's "g3d MHZ" (sweet_mmc.c, 0110) writes
 * a510f_g3d_req = (count << 16) | MHz; the queue worker applies it before its
 * next job (GPU idle, g_lock held): 400 = the aclk_g3d_400 bus clock (PLL
 * parked), 534 / 668 = the G3D PLL, at the 1.1 V the touch thread set for the
 * boot clock. Never faster than the boot clock (a510f_g3d_mhz). Every "g3d"
 * line, even with the current clock, ends a measurement phase: one
 * "SWEET MALI phase" line with frames, frame gaps and GPU time by job kind.
 */
extern "C" volatile uint32_t a510f_g3d_req;     /* sweet_mmc.c (0110) */
static uint32_t g_mhz_now = 400, g_mhz_want, g_req_seen;
static struct {
	uint64_t t0;                    /* mach time the phase began */
	uint32_t frames, fast;          /* presents 1..250 ms apart; of them <= 34 ms */
	uint64_t gap_us;
	uint32_t fj, vj, failed;        /* fragment / vertex+tiler jobs, failed jobs */
	uint64_t f_us, v_us;
	uint32_t sf, sv;                /* the same on 1080x1920 (the screen) */
	uint64_t sf_us, sv_us;
	uint32_t n;                     /* phase number */
	/*
	 * Round 121: swipe frames only: presents with >= 10 GPU jobs since the
	 * last one, 1..120 ms after it (the ~10 Hz 4-job frames between swipes
	 * made the plain average meaningless). Gap bins <=17, 34, 50, 67, 100, 120.
	 */
	uint32_t big, big_bin[6];
	uint64_t big_us;
	/*
	 * Round 159: frames that moved, as the panel got them: presents 1..120 ms
	 * apart with >= 5 ms of GPU work. Gap bins <= 25 ms, < 42, < 58, longer.
	 */
	uint32_t mo, mo_bin[4];
	uint64_t mo_us;
} g_ph;
/*
 * Round 116: where the memory of a failing job came from. Every bo handed out
 * by BO_NEW / IMPORT is noted (GPU VA, size, how: fresh, spare, pool, pool
 * one size step up, import) in a ring; a failed job's log names the origin
 * of the bo holding its framebuffer descriptor and of its polygon list.
 */
#define BON_N 512
enum { BON_FRESH, BON_SPARE, BON_POOL, BON_POOL_UP, BON_IMPORT, BON_IMPORT_POOL };
static const char *const bon_name[] = { "fresh", "spare", "pool", "pool step up", "import", "import pool" };
static struct { uint64_t va, size, at; uint32_t how; } g_bon[BON_N];
static volatile SInt32 g_bon_next;
/*
 * Round 116: one page shared read-only with every client (clientMemoryForType
 * 0): the job queue's sequence numbers. sweetgl reads done >= seq itself
 * instead of asking with WAIT_SEQ (2900-4500 calls per 10 s while swiping).
 */
#define MALI_SHARED_JOBS        1024
struct MaliShared {
	uint32_t magic, version;
	volatile uint64_t done, submitted, failed;
	/*
	 * Version 2 (round 123): each job's GPU time in us at [seq % 1024],
	 * written before `done` passes seq; sweetgl adds them up per kind of
	 * render pass (it knows the pass, the kernel only the job).
	 */
	volatile uint32_t job_us[MALI_SHARED_JOBS];
};
#define MALI_SHARED_MAGIC       0x4d515753u     /* "SWQM" */
static IOBufferMemoryDescriptor *g_shared_md;
static MaliShared *g_shared;
static uint64_t *g_l0;
static uint64_t g_l0_pa;
static SInt64 g_bo_bytes;
static SInt32 g_bo_count;
extern "C" void sweet_mali_bo_stats(uint64_t *bytes, uint32_t *count);
extern "C" void
sweet_mali_bo_stats(uint64_t *bytes, uint32_t *count)
{
	*bytes = (uint64_t)g_bo_bytes;
	*count = (uint32_t)g_bo_count;
}

/*
 * GPU VA allocator (A510F): 64 KB granules, first fit from the bottom, freed
 * ranges reused. A bump pointer never gave VA back: Mesa's bo churn (and
 * IOSurface imports) used up the page-table pool (512 tables = 1 GB of VA)
 * and every CREATE_BO failed with no memory, crashing backboardd and
 * leaving the restarted one without a GPU screen. Lock held.
 */
#define VA_GRAN         0x10000ull
#define VA_SLOTS        ((MALI_VA_LIMIT - MALI_VA_BASE) / VA_GRAN)
static uint64_t g_va_bits[(VA_SLOTS + 63) / 64];
static uint64_t g_va_used;      /* granules in use */

static inline bool
va_bit(uint64_t i)
{
	return (g_va_bits[i / 64] >> (i % 64)) & 1;
}

static void
va_set(uint64_t first, uint64_t n, bool on)
{
	for (uint64_t i = first; i < first + n; i++) {
		if (on) {
			g_va_bits[i / 64] |= 1ull << (i % 64);
		} else {
			g_va_bits[i / 64] &= ~(1ull << (i % 64));
		}
	}
	g_va_used = on ? g_va_used + n : g_va_used - n;
}

static uint64_t
va_alloc(uint64_t size)
{
	uint64_t n = (size + VA_GRAN - 1) / VA_GRAN, run = 0;
	for (uint64_t i = 0; i < VA_SLOTS; i++) {
		if (g_va_bits[i / 64] == ~0ull && i % 64 == 0) {
			i += 63;
			run = 0;
			continue;
		}
		run = va_bit(i) ? 0 : run + 1;
		if (run == n) {
			uint64_t first = i + 1 - n;
			va_set(first, n, true);
			return MALI_VA_BASE + first * VA_GRAN;
		}
	}
	return 0;
}

/*
 * Shader code (BOs Mesa creates without PANFROST_BO_NOEXEC) lives in one
 * 16 MiB-aligned 16 MiB window: Midgard's program counter is 24 bits, so a
 * fragment shader and the blend shader it jumps to must share the upper
 * address bits (Linux panfrost keeps executable BOs from crossing 16 MiB;
 * Mesa saw INSTR_INVALID_PC "when blend shader BOs were allocated far
 * apart"). Spread over the whole VA range by the first-fit allocator, they
 * did not: js0 status 0x50 fragment faults, broken frames after a wake.
 */
#define EXEC_VA_BASE    0x0f000000ull
#define EXEC_VA_SIZE    0x01000000ull
#define EXEC_GRAN       0x4000ull
#define EXEC_SLOTS      (EXEC_VA_SIZE / EXEC_GRAN)
static uint64_t g_exec_bits[EXEC_SLOTS / 64];
static uint64_t g_exec_used;

static uint64_t
va_alloc_exec(uint64_t size)
{
	uint64_t n = (size + EXEC_GRAN - 1) / EXEC_GRAN, run = 0;
	for (uint64_t i = 0; i < EXEC_SLOTS; i++) {
		run = ((g_exec_bits[i / 64] >> (i % 64)) & 1) ? 0 : run + 1;
		if (run == n) {
			uint64_t first = i + 1 - n;
			for (uint64_t k = first; k <= i; k++) {
				g_exec_bits[k / 64] |= 1ull << (k % 64);
			}
			g_exec_used += n;
			return EXEC_VA_BASE + first * EXEC_GRAN;
		}
	}
	return 0;
}

static void
va_free(uint64_t va, uint64_t size)
{
	if (va >= EXEC_VA_BASE && va < EXEC_VA_BASE + EXEC_VA_SIZE) {
		uint64_t first = (va - EXEC_VA_BASE) / EXEC_GRAN, n = (size + EXEC_GRAN - 1) / EXEC_GRAN;
		for (uint64_t k = first; k < first + n; k++) {
			g_exec_bits[k / 64] &= ~(1ull << (k % 64));
		}
		g_exec_used -= n;
		return;
	}
	va_set((va - MALI_VA_BASE) / VA_GRAN, (size + VA_GRAN - 1) / VA_GRAN, false);
}
static uint32_t g_shader, g_tiler, g_l2;
static bool g_ready;
static struct { uint64_t pa; uint64_t *va; } g_tables[MALI_MAX_TABLES];
static unsigned g_ntables;
static uint8_t *g_pool;
static unsigned g_pool_left;
static uint32_t g_jobs, g_faults;
static uint64_t g_fault_head;

static inline uint32_t
rd(vm_offset_t b, uint32_t o)
{
	uint32_t v = *(volatile uint32_t *)(b + o);
	__asm__ volatile ("dmb oshld" ::: "memory");
	return v;
}

static inline void
wr(vm_offset_t b, uint32_t o, uint32_t v)
{
	__asm__ volatile ("dmb oshst" ::: "memory");
	*(volatile uint32_t *)(b + o) = v;
}

static bool
poll(vm_offset_t b, uint32_t off, uint32_t mask, uint32_t want, int ms)
{
	for (int i = 0; i < ms * 10; i++) {
		if ((rd(b, off) & mask) == want) {
			return true;
		}
		IODelay(100);
	}
	return false;
}

static void
dc_civac(const void *p, size_t len)
{
	uintptr_t a = (uintptr_t)p & ~(uintptr_t)63, end = (uintptr_t)p + len;
	for (; a < end; a += 64) {
		__asm__ volatile ("dc civac, %0" : : "r"(a) : "memory");
	}
	__asm__ volatile ("dsb sy" : : : "memory");
}

/* ---- page tables ---------------------------------------------------- */

/* A zeroed 4 KB table (from 16 KB kernel pages), remembered by its PA. */
static uint64_t *
table_alloc(uint64_t *pa)
{
	if (g_ntables >= MALI_MAX_TABLES) {
		return NULL;
	}
	if (g_pool_left == 0) {
		g_pool = (uint8_t *)IOMallocAligned(16384, 16384);
		if (g_pool == NULL) {
			return NULL;
		}
		bzero(g_pool, 16384);
		dc_civac(g_pool, 16384);
		g_pool_left = 4;
	}
	uint64_t *t = (uint64_t *)(void *)(g_pool + (4 - g_pool_left) * 4096);
	g_pool_left--;
	*pa = ml_vtophys((vm_offset_t)t) & ~0xfffull;
	g_tables[g_ntables].pa = *pa;
	g_tables[g_ntables].va = t;
	g_ntables++;
	return t;
}

static uint64_t *
table_va(uint64_t pa)
{
	for (unsigned i = 0; i < g_ntables; i++) {
		if (g_tables[i].pa == pa) {
			return g_tables[i].va;
		}
	}
	return NULL;
}

/* Leaf entry for va (tables created on the way when create). */
static uint64_t *
pte(uint64_t va, bool create)
{
	uint64_t *t = g_l0;
	for (int lvl = 0; lvl < 3; lvl++) {
		unsigned idx = (unsigned)((va >> (39 - 9 * lvl)) & 0x1ff);
		uint64_t e = t[idx];
		if ((e & 3) != MALI_PTE_TABLE) {
			if (!create) {
				return NULL;
			}
			uint64_t npa;
			uint64_t *n = table_alloc(&npa);
			if (n == NULL) {
				return NULL;
			}
			t[idx] = npa | MALI_PTE_TABLE;
			dc_civac(&t[idx], 8);
			t = n;
		} else {
			t = table_va(e & 0xfffffffff000ull);
			if (t == NULL) {
				return NULL;
			}
		}
	}
	return &t[(va >> 12) & 0x1ff];
}

static bool
as_wait(void)
{
	return poll(g_gpu, AS(0, AS_STATUS), 1, 0, 100);
}

/* panfrost_mmu.c lock_region + operation (log2 region, at least 32 KB). */
static void
as_op(uint64_t va, uint64_t size, uint32_t cmd)
{
	uint64_t end = va + size - 1;
	unsigned width = 15;
	while (width < 63 && ((va >> width) != (end >> width))) {
		width++;
	}
	uint64_t region = (va & ~((1ull << width) - 1)) | (width - 1);
	as_wait();
	wr(g_gpu, AS(0, AS_LOCKADDR_LO), (uint32_t)region);
	wr(g_gpu, AS(0, AS_LOCKADDR_HI), (uint32_t)(region >> 32));
	wr(g_gpu, AS(0, AS_COMMAND), AS_COMMAND_LOCK);
	as_wait();
	wr(g_gpu, AS(0, AS_COMMAND), cmd);
	as_wait();
}

/* Map/unmap the 4 KB pages of md at va. Lock held. */
static bool
gpu_map(uint64_t va, IOMemoryDescriptor *md, uint64_t size)
{
	for (uint64_t off = 0; off < size; off += 4096) {
		IOByteCount len = 0;
		addr64_t pa = md->getPhysicalSegment(off, &len, kIOMemoryMapperNone);
		uint64_t *p = pte(va + off, true);
		if (pa == 0 || p == NULL) {
			return false;
		}
		*p = (pa & ~0xfffull) | MALI_PTE_LEAF;
		dc_civac(p, 8);
	}
	as_op(va, size, AS_COMMAND_FLUSH_PT);
	return true;
}

static void
gpu_unmap(uint64_t va, uint64_t size)
{
	for (uint64_t off = 0; off < size; off += 4096) {
		uint64_t *p = pte(va + off, false);
		if (p != NULL) {
			*p = 0;
			dc_civac(p, 8);
		}
	}
	as_op(va, size, AS_COMMAND_FLUSH_PT);
}

/* ---- GPU bring-up ----------------------------------------------------- */

static void
as_setup(void)
{
	uint64_t transtab = g_l0_pa | 4 | 3;            /* READ_INNER | ADRMODE_TABLE */
	as_wait();
	wr(g_gpu, AS(0, AS_TRANSTAB_LO), (uint32_t)transtab);
	wr(g_gpu, AS(0, AS_TRANSTAB_HI), (uint32_t)(transtab >> 32));
	wr(g_gpu, AS(0, AS_MEMATTR_LO), 0x00888d88u);
	wr(g_gpu, AS(0, AS_MEMATTR_HI), 0);
	wr(g_gpu, AS(0, AS_COMMAND), AS_COMMAND_UPDATE);
	as_wait();
}

/* Soft reset, power the cores, AS0, cycle counter. Lock held (or init). */
static bool
gpu_reset(void)
{
	wr(g_gpu, GPU_IRQ_MASK, 0);
	wr(g_gpu, JOB_INT_MASK, 0);
	wr(g_gpu, MMU_INT_MASK, 0);
	wr(g_gpu, GPU_IRQ_CLEAR, 0xffffffffu);
	wr(g_gpu, GPU_COMMAND, 1);                      /* SOFT_RESET */
	bool reset = poll(g_gpu, GPU_IRQ_RAWSTAT, 1u << 8, 1u << 8, 100);
	wr(g_gpu, GPU_IRQ_CLEAR, 0xffffffffu);
	/*
	 * T720 errata, as Linux panfrost_gpu_init_quirks() after the reset:
	 * HW_ISSUE_10797 -> SC_ENABLE_TEXGRD_FLAGS (bit 25), and T60x/T62x/T72x
	 * without GPUCORE_1619 -> SC_LS_ATTR_CHECK_DISABLE (bit 18).
	 */
	wr(g_gpu, GPU_SHADER_CONFIG, (1u << 25) | (1u << 18));
	wr(g_gpu, L2_PWRON, g_l2);
	bool l2 = poll(g_gpu, L2_READY, g_l2, g_l2, 100);
	wr(g_gpu, TILER_PWRON, g_tiler);
	bool tiler = poll(g_gpu, TILER_READY, g_tiler, g_tiler, 100);
	wr(g_gpu, SHADER_PWRON, g_shader);
	bool shader = poll(g_gpu, SHADER_READY, g_shader, g_shader, 100);
	wr(g_gpu, JOB_INT_CLEAR, 0xffffffffu);
	wr(g_gpu, MMU_INT_CLEAR, 0xffffffffu);
	as_setup();
	wr(g_gpu, GPU_COMMAND, 5);                      /* CYCLE_COUNT_START */
	return reset && l2 && tiler && shader;
}

static bool
gpu_power_clock(void)
{
	if ((rd(g_pmu, 0x64) & 0xf) != 0xf) {
		wr(g_pmu, 0x60, 0xf);
		if (!poll(g_pmu, 0x64, 0xf, 0xf, 100)) {
			return false;
		}
	}
	wr(g_top, 0x800, rd(g_top, 0x800) | (1u << 14));        /* aclk_g3d_400 gate */
	wr(g_g3d, 0x208, rd(g_g3d, 0x208) | 1u);                /* mout_g3d = aclk_g3d_400 */
	bool muxed = poll(g_g3d, 0x408, 0x7, 0x2, 10);
	wr(g_g3d, 0x600, (rd(g_g3d, 0x600) & ~0x77u) | (2u << 4));      /* aclk /1, pclk /3 */
	poll(g_g3d, 0x700, 0xffffffffu, 0, 10);
	wr(g_g3d, 0x800, rd(g_g3d, 0x800) | 0xb3u);
	wr(g_g3d, 0x900, rd(g_g3d, 0x900) | 0x11u);
	g_pll_on = false;                                       /* back on the bus clock */
	return muxed;
}

/*
 * A510F: the G3D PLL at Samsung's speeds (gpu_exynos7580.c gpu_set_clock,
 * clk-exynos7580.c table_g3d, pll 2551x: CON0 0x100 = enable 31, locked 29,
 * M [21:12], P [9:4], S [2:0], 26 MHz in; S-Boot left it at 266 MHz,
 * 0xa010a0d1). As Samsung: park the GPU on aclk_g3d_400, set the PLL, wait
 * for lock, switch back. Only once the touch thread has raised BUCK4 and
 * read it back (a510f_g3d_vsel, a510f_touch.c), and only between jobs.
 * Lock held, GPU idle.
 */
static void phase_end(uint32_t next_mhz);

/* Round 116: back to the 400 MHz bus clock (the PLL stays locked, unused). */
static void
gpu_park(void)
{
	wr(g_g3d, 0x208, rd(g_g3d, 0x208) | 1u);                /* mout_g3d = aclk_g3d_400 */
	bool parked = poll(g_g3d, 0x408, 0x7, 0x2, 10);
	if (parked) {
		g_pll_on = false;
		g_mhz_now = 400;
	}
	IOLog("SWEET MALI: G3D clock 400 MHz (bus clock): mux stat 0x%x -> %s\n", rd(g_g3d, 0x408),
	    parked ? "on" : "FAILED, stays on the PLL");
}

static void
gpu_pll(void)
{
	uint32_t req = a510f_g3d_req;
	if (req != g_req_seen) {
		/* round 116: autopilot "g3d MHZ": end the phase, then the new clock */
		g_req_seen = req;
		uint32_t want = req & 0xffff;
		want = want <= 400 ? 400 : want <= 534 ? 534 : 668;
		if (want > a510f_g3d_mhz) {
			want = a510f_g3d_mhz > 400 ? a510f_g3d_mhz : 400;
		}
		phase_end(want);
		g_mhz_want = want;
	}
	uint32_t mhz = g_mhz_want ? g_mhz_want : a510f_g3d_mhz;
	if (g_pll_failed || a510f_g3d_vsel == 0 || mhz == g_mhz_now) {
		return;
	}
	if (mhz <= 400) {
		gpu_park();
		return;
	}
	uint32_t m;
	switch (mhz) {
	case 800: m = 400; break;
	case 734: m = 367; break;
	case 668: m = 334; break;
	case 534: m = 267; break;
	default:
		IOLog("SWEET MALI: G3D clock %u MHz not in Samsung's table, staying at 400\n", mhz);
		g_pll_failed = true;
		return;
	}
	uint32_t before = rd(g_g3d, 0x100);
	wr(g_g3d, 0x208, rd(g_g3d, 0x208) | 1u);                /* park: mout_g3d = aclk_g3d_400 */
	bool parked = poll(g_g3d, 0x408, 0x7, 0x2, 10);
	wr(g_g3d, 0x600, (rd(g_g3d, 0x600) & ~0x77u) | (3u << 4));      /* aclk /1, pclk /4 */
	poll(g_g3d, 0x700, 0xffffffffu, 0, 10);
	uint32_t con = (1u << 31) | (m << 12) | (13u << 4);
	bool locked = false, muxed = false;
	if (parked) {
		wr(g_g3d, 0x100, con);
		locked = poll(g_g3d, 0x100, 1u << 29, 1u << 29, 5);
	}
	if (locked) {
		wr(g_g3d, 0x200, rd(g_g3d, 0x200) | 1u);        /* mout_g3d_pll = PLL output */
		wr(g_g3d, 0x208, rd(g_g3d, 0x208) & ~1u);       /* mout_g3d = g3d_pll */
		muxed = poll(g_g3d, 0x408, 0x7, 0x1, 10);
		if (!muxed) {
			wr(g_g3d, 0x208, rd(g_g3d, 0x208) | 1u);        /* back to the bus clock */
			poll(g_g3d, 0x408, 0x7, 0x2, 10);
		}
	}
	g_pll_on = muxed;
	g_pll_failed = !muxed;
	g_mhz_now = muxed ? mhz : 400;
	IOLog("SWEET MALI: G3D clock %u MHz: pll 0x%08x -> 0x%08x (parked %d locked %d), mux stat 0x%x, div 0x%x, buck4 0x%x -> %s\n",
	    mhz, before, rd(g_g3d, 0x100), parked, locked, rd(g_g3d, 0x408), rd(g_g3d, 0x600), a510f_g3d_vsel,
	    muxed ? "on" : "FAILED, staying at 400");
}

/* ---- jobs ------------------------------------------------------------- */

/* Run one job chain to completion. Lock held. Returns 0 or an error code. */
static IOReturn
gpu_run(uint64_t jc, uint32_t req, uint32_t *status_out, uint64_t *us_out)
{
	gpu_pll();                                      /* no job in flight: submits are synchronous */
	unsigned js = (req & 1) ? 0 : 1;                /* PANFROST_JD_REQ_FS -> slot 0 */
	uint32_t done = 1u << js, err = 1u << (16 + js);
	uint64_t t0 = mach_absolute_time();
	wr(g_gpu, JOB_INT_CLEAR, done | err);
	wr(g_gpu, MMU_INT_CLEAR, 1);
	/*
	 * Mesa wrote the job descriptors and (for shader variants compiled at
	 * draw time) the shader code through write-combined mappings just
	 * before this call: drain them to memory before the GPU reads them.
	 * Without it the GPU could fetch a shader that had not landed yet
	 * (INSTR_INVALID_PC, js status 0x50, fragment jobs, native fbfetch).
	 */
	__asm__ volatile ("dsb sy" : : : "memory");
	wr(g_gpu, JS(js, JS_HEAD_NEXT), (uint32_t)jc);
	wr(g_gpu, JS(js, JS_HEAD_NEXT) + 4, (uint32_t)(jc >> 32));
	wr(g_gpu, JS(js, JS_AFFINITY_NEXT), g_shader);
	wr(g_gpu, JS(js, JS_AFFINITY_NEXT) + 4, 0);
	/* AS0, priority 8, clean+invalidate at start and end, START_MMU (T720 HW_ISSUE_10649) */
	wr(g_gpu, JS(js, JS_CONFIG_NEXT), (8u << 16) | (3u << 8) | (3u << 12) | (1u << 10));
	wr(g_gpu, JS(js, JS_COMMAND_NEXT), 1);
	uint32_t raw = 0, mmu = 0;
	uint64_t deadline;
	nanoseconds_to_absolutetime((uint64_t)MALI_TIMEOUT_MS * 1000000ull, &deadline);
	deadline += t0;
	for (int spin = 0;; spin++) {
		raw = rd(g_gpu, JOB_INT_RAWSTAT);
		mmu = rd(g_gpu, MMU_INT_RAWSTAT);
		if ((raw & (done | err)) || (mmu & 1) || mach_absolute_time() > deadline) {
			break;
		}
		if (spin < 2000) {                      /* 20 ms: IOSleep(1) left the GPU idle 1-2 ms per job */
			IODelay(10);
		} else {
			IOSleep(1);
		}
	}
	uint64_t ns = 0;
	absolutetime_to_nanoseconds(mach_absolute_time() - t0, &ns);
	uint32_t status = rd(g_gpu, JS(js, JS_STATUS));
	if (us_out) {
		*us_out = ns / 1000;
	}
	g_jobs++;
	if ((raw & done) && !(raw & err) && !(mmu & 1)) {
		wr(g_gpu, JOB_INT_CLEAR, done);
		if (status_out) {
			*status_out = 1;
		}
		return kIOReturnSuccess;
	}
	g_faults++;
	g_fault_head = rd(g_gpu, JS(js, JS_HEAD));
	if (g_faults <= 300) {
		char name[32];
		proc_selfname(name, sizeof(name));
		IOLog("SWEET MALI: %s job 0x%llx js%u %s: irq 0x%x mmu 0x%x status 0x%x head 0x%x | AS0 fault 0x%x at 0x%x%08x (%llu us)\n",
		    name, jc, js, (raw & err) ? "error" : (mmu & 1) ? "MMU fault" : "TIMEOUT", raw, mmu, status,
		    rd(g_gpu, JS(js, JS_HEAD)), rd(g_gpu, AS(0, AS_FAULTSTATUS)),
		    rd(g_gpu, AS(0, AS_FAULTADDRESS_HI)), rd(g_gpu, AS(0, AS_FAULTADDRESS_LO)), ns / 1000);
	}
	if (status_out) {
		*status_out = status ? status : 0xffff;
	}
	wr(g_gpu, JS(js, JS_COMMAND), 3);               /* HARD_STOP */
	IOSleep(1);
	IOLockLock(g_mmu);                              /* no page-table update during the reset */
	gpu_reset();
	IOLockUnlock(g_mmu);
	return kIOReturnIOError;
}

/*
 * Job queue (A510F): SUBMIT_ASYNC (17) queues a job chain and returns its
 * sequence number at once, a worker thread runs the queue in order (so the
 * vertex/tiler -> fragment order Mesa relies on still holds without fences)
 * and WAIT_SEQ (18) blocks until a sequence number is done. The CPU builds
 * the next render pass while the GPU runs this one. Anything that unmaps
 * GPU memory waits for the queue to drain first; the panel copy waits for
 * the jobs queued before its swap (sweet_mali_wait_seq). Boot-arg
 * sweetmali_async=0: synchronous submits only.
 */
#define MALI_QLEN               64
extern "C" kern_return_t kernel_thread_start(void (*)(void *, int), void *, thread_t *);
extern "C" void thread_deallocate(thread_t);
static IOLock *g_qlock;
static struct { uint64_t jc; uint32_t req; uint64_t t; uint32_t fbd[2048]; bool fbd_ok; uint64_t disp; } g_q[MALI_QLEN];

/*
 * Round 120: the display guard. A fragment job that uses one of
 * CoreAnimation's display surfaces (sweetgl names it at submit) waits here
 * while the panel copy of an EARLIER frame of that surface is still pending
 * (SweetFramebuffer: sweet_fb_surface_busy). So the swap no longer has to
 * wait for the previous present: CoreAnimation builds the next frame while
 * the GPU and the copy finish the last one, and only the GPU's writes into a
 * surface still being copied wait. 100 ms at most (then it runs anyway).
 * `disp`: up to two surface ids (low and high 32 bits), the job's
 * display-sized imported surfaces.
 */
extern "C" bool sweet_fb_surface_busy(uint32_t id, uint64_t seq);     /* SweetFramebuffer.cpp */
extern "C" void sweet_fb_pend_ready(uint64_t ticket, uint64_t seq);     /* the same */
/*
 * Round 159: frame tickets. CoreAnimation's display thread no longer waits at
 * a frame's end until sweetgl's worker has queued the frame's GPU jobs: it
 * swaps and builds the next frame meanwhile. A swap can then come before its
 * frame's jobs, so "the newest job" says nothing about it. sweetgl numbers its
 * flushes, and trap 4 tells that one was issued (display thread, before the
 * swap) and that its jobs are all queued (worker). A swap that finds the
 * newest ticket still open keeps its number; the present waits for that
 * ticket, then for its jobs. One client at a time (backboardd); the numbers
 * here are base + the client's own, so they never go back. Under g_qlock.
 */
#define MALI_TICKETS            64
#define MALI_TICKET_MS          5000    /* a present waits this long at most (the worker compiles shaders) */
static struct {
	const void *owner;              /* its user client; only compared */
	task_t      task;
	uint64_t    base, issued, submitted;
	uint64_t    seq[MALI_TICKETS];  /* [ticket % 64]: the newest job when its jobs were queued */
	uint32_t    waits, timeouts;    /* presents that came before their frame's jobs, this phase */
	uint64_t    wait_us;
} g_tk;
static IOLock *g_guard_lock;
static uint32_t g_guard_gen;
static uint32_t g_guard_n, g_guard_timeouts;
static uint64_t g_guard_us;

extern "C" void
sweet_mali_guard_wake(void)
{
	if (g_guard_lock == NULL) {
		return;
	}
	IOLockLock(g_guard_lock);
	g_guard_gen++;
	IOLockWakeup(g_guard_lock, &g_guard_gen, false);
	IOLockUnlock(g_guard_lock);
}

static void
mali_guard_wait(uint64_t disp, uint64_t seq)
{
	uint32_t id = (uint32_t)disp, id2 = (uint32_t)(disp >> 32);
	if (g_guard_lock == NULL) {
		return;
	}
	uint64_t t0 = mach_absolute_time(), deadline = 0;
	clock_interval_to_deadline(100, kMillisecondScale, &deadline);
	bool waited = false;
	IOLockLock(g_guard_lock);
	while ((id != 0 && sweet_fb_surface_busy(id, seq)) || (id2 != 0 && sweet_fb_surface_busy(id2, seq))) {
		waited = true;
		if (IOLockSleepDeadline(g_guard_lock, &g_guard_gen, deadline, THREAD_UNINT) == THREAD_TIMED_OUT) {
			g_guard_timeouts++;
			break;
		}
	}
	IOLockUnlock(g_guard_lock);
	if (waited) {
		uint64_t ns = 0;
		absolutetime_to_nanoseconds(mach_absolute_time() - t0, &ns);
		g_guard_n++;
		g_guard_us += ns / 1000;
	}
}
static uint32_t g_q_delay_us;                   /* sweetmali_qdelay: wait before each job (test) */
static uint64_t g_q_empty_us, g_q_lockw_us;     /* worker: asleep on an empty queue, waiting for g_lock (round 102) */
static uint32_t g_q_dumps;

extern "C" uint64_t phystokv(uint64_t pa);       /* osfmk/arm/pmap.c */
static uint32_t g_q_failed_total;               /* failed queued jobs since boot (SUBMIT_ASYNC out[1]) */

/* The 32-byte job header at GPU VA va as memory holds it now (0 if unmapped). */
static bool
mali_peek(uint64_t va, uint32_t w[8])
{
	uint64_t *e = pte(va & ~0xfffull, false);
	if (e == NULL || (*e & 1) == 0) {
		return false;
	}
	/*
	 * Through the kernel's physical aperture: no new mapping. (ml_io_map
	 * left one behind, and freeing the bo later panicked in
	 * pmap_assert_free: "a Kernel CPU mapping".)
	 */
	vm_offset_t m = (vm_offset_t)phystokv((uint64_t)(*e & 0xfffffffff000ull));
	if (m == 0) {
		return false;
	}
	dc_civac((const void *)(m + (va & 0xfe0)), 32);
	for (int i = 0; i < 8; i++) {
		w[i] = *(volatile uint32_t *)(m + ((va & 0xfe0) + 4 * i));
	}
	return true;
}

static void
mali_dump_at(const char *what, uint64_t va)
{
	uint32_t a[8], b[8];
	if (!mali_peek(va, a) || !mali_peek(va + 32, b)) {
		IOLog("SWEET MALI: dump %s 0x%llx: not mapped\n", what, va);
		return;
	}
	IOLog("SWEET MALI: dump %s 0x%llx: %08x %08x %08x %08x %08x %08x %08x %08x | %08x %08x %08x %08x %08x %08x %08x %08x\n",
	    what, va, a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]);
}

/* A failed queued job: what the GPU read, and the same words 3 ms later. */
static void
mali_fault_dump(uint64_t jc, uint64_t head, uint64_t age_us, uint32_t depth)
{
	/* the first job whole (a write-value job's target), and what the faulting job found invalid */
	mali_dump_at("jc+64", jc);
	uint32_t h[8];
	if (head != 0 && mali_peek(head, h) && (h[2] | h[3]) != 0) {
		mali_dump_at("at fault pointer", ((uint64_t)h[3] << 32) | h[2]);
	}
	uint64_t vas[2] = {jc, head};
	for (int k = 0; k < 2; k++) {
		uint32_t a[8], b[8];
		if (!mali_peek(vas[k], a)) {
			IOLog("SWEET MALI: dump %s 0x%llx: not mapped\n", k ? "head" : "jc", vas[k]);
			continue;
		}
		IODelay(3000);
		mali_peek(vas[k], b);
		bool same = memcmp(a, b, sizeof(a)) == 0;
		IOLog("SWEET MALI: dump %s 0x%llx (queued %llu us, depth %u): %08x %08x %08x %08x %08x %08x %08x %08x%s\n",
		    k ? "head" : "jc", vas[k], age_us, depth, a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7],
		    same ? "" : " | CHANGED 3 ms later");
		if (!same) {
			IOLog("SWEET MALI: dump %s now %08x %08x %08x %08x %08x %08x %08x %08x\n",
			    k ? "head" : "jc", b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]);
		}
	}
}

/* Round 116: the noted bo a GPU VA lies in (newest note first). */
static bool
bon_find(uint64_t va, uint32_t *how, uint64_t *age_ms, uint64_t *base, uint64_t *size)
{
	uint32_t next = (uint32_t)g_bon_next;
	uint64_t now = mach_absolute_time();
	for (uint32_t k = 1; k <= BON_N; k++) {
		uint32_t i = (next - k) % BON_N;
		if (g_bon[i].size != 0 && va >= g_bon[i].va && va < g_bon[i].va + g_bon[i].size) {
			uint64_t ns = 0;
			absolutetime_to_nanoseconds(now - g_bon[i].at, &ns);
			*how = g_bon[i].how;
			*age_ms = ns / 1000000;
			*base = g_bon[i].va;
			*size = g_bon[i].size;
			return true;
		}
	}
	return false;
}

static void
bon_describe(uint64_t va, char *out, size_t len)
{
	uint32_t how = 0;
	uint64_t age = 0, base = 0, size = 0;
	if (va == 0) {
		strlcpy(out, "-", len);
	} else if (!bon_find(va, &how, &age, &base, &size)) {
		strlcpy(out, "no noted bo", len);
	} else {
		snprintf(out, len, "bo 0x%llx+%lluK (%s, handed out %llu ms before)", base, size >> 10,
		    how < sizeof(bon_name) / sizeof(bon_name[0]) ? bon_name[how] : "?", age);
	}
}

/*
 * Round 116: a failed job's framebuffer descriptor and polygon list, and the
 * bos they live in. The failing tiler jobs (DATA_INVALID at the FBD, the
 * 1056x1068 variable-blur target) grew from 82 (r114) to 460 (r115) when the
 * bo pool began to hand out bos one size step up: is reused memory behind it?
 */
static void
mali_fail_origin(uint64_t jc, uint64_t head)
{
	static uint32_t told;
	if (told >= 40) {
		return;
	}
	told++;
	uint64_t fbd = jc & ~0xffffull;                 /* Mesa's pool bo of the batch: the FBD first */
	uint32_t h[8];
	uint64_t fp = 0;
	if (head != 0 && mali_peek(head, h)) {
		fp = ((uint64_t)h[3] << 32) | h[2];     /* job header fault pointer */
	}
	uint32_t t[16];
	bool tok = mali_peek(fbd + 0xc0, t) && mali_peek(fbd + 0xe0, t + 8);
	uint64_t list = tok ? (((uint64_t)t[3] << 32) | t[2]) : 0;
	char da[100], dl[100], df[100];
	bon_describe(fbd, da, sizeof(da));
	bon_describe(list, dl, sizeof(dl));
	bon_describe(fp, df, sizeof(df));
	IOLog("SWEET MALI: failed job jc 0x%llx: FBD in %s | polygon list 0x%llx size 0x%x mask 0x%x in %s | heap 0x%x%08x..0x%x%08x | fault pointer 0x%llx in %s\n",
	    jc, da, list, tok ? t[0] : 0, tok ? (t[1] & 0xffff) : 0, dl, tok ? t[7] : 0, tok ? t[6] : 0,
	    tok ? t[9] : 0, tok ? t[8] : 0, fp, df);
}

/* Round 116: the measurement phase that ends now ("g3d" autopilot line), then a new one. */
static void
phase_end(uint32_t next_mhz)
{
	uint64_t now = mach_absolute_time(), ns = 0;
	if (g_ph.t0 != 0) {
		absolutetime_to_nanoseconds(now - g_ph.t0, &ns);
		IOLog("SWEET MALI phase %u: G3D %u MHz, %llu ms: %u frames, avg gap %llu ms, %u <= 34 ms | GPU fragment %u jobs %llu ms, "
		    "vertex/tiler %u jobs %llu ms, failed %u | 1080x1920 fragment %u x %llu us, vertex/tiler %u x %llu us\n",
		    g_ph.n, g_mhz_now, ns / 1000000, g_ph.frames, g_ph.frames ? g_ph.gap_us / 1000 / g_ph.frames : 0, g_ph.fast,
		    g_ph.fj, g_ph.f_us / 1000, g_ph.vj, g_ph.v_us / 1000, g_ph.failed,
		    g_ph.sf, g_ph.sf ? g_ph.sf_us / g_ph.sf : 0, g_ph.sv, g_ph.sv ? g_ph.sv_us / g_ph.sv : 0);
		uint64_t fps10 = g_ph.big_us ? (uint64_t)g_ph.big * 10000000ull / g_ph.big_us : 0;
		IOLog("SWEET MALI phase %u swipe frames: %u, %llu.%llu fps (avg gap %llu ms) | gaps <=17 ms %u, <=34 %u, <=50 %u, <=67 %u, <=100 %u, <=120 %u\n",
		    g_ph.n, g_ph.big, fps10 / 10, fps10 % 10, g_ph.big ? g_ph.big_us / 1000 / g_ph.big : 0,
		    g_ph.big_bin[0], g_ph.big_bin[1], g_ph.big_bin[2], g_ph.big_bin[3], g_ph.big_bin[4], g_ph.big_bin[5]);
		fps10 = g_ph.mo_us ? (uint64_t)g_ph.mo * 10000000ull / g_ph.mo_us : 0;
		IOLog("SWEET MALI phase %u motion: %u frames, %llu.%llu fps on the panel | gaps <=25 ms %u, <42 %u, <58 %u, longer %u | "
		    "presents before their jobs %u (%llu ms, %u timeouts)\n",
		    g_ph.n, g_ph.mo, fps10 / 10, fps10 % 10, g_ph.mo_bin[0], g_ph.mo_bin[1], g_ph.mo_bin[2], g_ph.mo_bin[3],
		    g_tk.waits, g_tk.wait_us / 1000, g_tk.timeouts);
	}
	g_tk.waits = g_tk.timeouts = 0;
	g_tk.wait_us = 0;
	uint32_t n = g_ph.n + 1;
	bzero(&g_ph, sizeof(g_ph));
	g_ph.n = n;
	g_ph.t0 = now;
	IOLog("SWEET MALI phase %u begins: G3D %u MHz\n", n, next_mhz);
}

static uint64_t g_q_submitted, g_q_done;        /* sequence numbers; g_qlock */
static bool g_q_on;
static uint64_t g_q_t0, g_q_busy_us, g_q_max_us, g_q_wait_us;
static uint32_t g_q_n, g_q_frag, g_q_depth_max, g_q_failed;

static void
mali_queue_worker(__unused void *arg, __unused int wres)
{
	IOLockLock(g_qlock);
	for (;;) {
		uint64_t idle0 = mach_absolute_time();
		while (g_q_done == g_q_submitted) {
			IOLockSleep(g_qlock, &g_q_submitted, THREAD_UNINT);
		}
		{
			/* round 102: the GPU's idle time, split: nothing queued vs. waiting for g_lock */
			uint64_t ns = 0;
			absolutetime_to_nanoseconds(mach_absolute_time() - idle0, &ns);
			g_q_empty_us += ns / 1000;
		}
		uint64_t seq = g_q_done + 1;
		uint64_t jc = g_q[seq % MALI_QLEN].jc;
		uint64_t queued_at = g_q[seq % MALI_QLEN].t;
		static uint32_t fbd_at_submit[2048];         /* worker only */
		bool fbd_ok = g_q[seq % MALI_QLEN].fbd_ok;
		if (fbd_ok) {
			memcpy(fbd_at_submit, g_q[seq % MALI_QLEN].fbd, sizeof(fbd_at_submit));
		}
		uint32_t req = g_q[seq % MALI_QLEN].req;
		uint64_t disp = g_q[seq % MALI_QLEN].disp;
		uint32_t depth = (uint32_t)(g_q_submitted - g_q_done);
		IOLockUnlock(g_qlock);
		uint32_t status = 0;
		uint64_t us = 0;
		if (disp != 0 && (req & 1)) {
			mali_guard_wait(disp, seq);     /* round 120: not into a surface the panel copy still reads */
		}
		{
			uint64_t l0 = mach_absolute_time(), ns = 0;
			IOLockLock(g_lock);
			absolutetime_to_nanoseconds(mach_absolute_time() - l0, &ns);
			g_q_lockw_us += ns / 1000;
		}
		if (g_q_delay_us) {
			IODelay(g_q_delay_us);
		}
		uint64_t age_ns = 0;
		absolutetime_to_nanoseconds(mach_absolute_time() - queued_at, &age_ns);
		IOReturn r = gpu_run(jc, req, &status, &us);
		g_fr[FR_GPU] += us;
		g_fr[FR_QWAIT] += age_ns / 1000;
		g_fr_jobs++;
		if (r != kIOReturnSuccess) {
			g_ph.failed++;
			mali_fail_origin(jc, g_fault_head);
		}
		/*
		 * DATA_INVALID (0x58) on a queued job whose descriptors did not change
		 * since submit (round 22 fingerprints): transient GPU state, not bad
		 * data. The GPU was reset; run the chain once more (as Linux panfrost
		 * resubmits jobs after a reset).
		 */
		/*
		 * The last successful job's pool (2 KB) per FBD size (word 11: the
		 * failing ones all have 042b041f = 1056x1068); a failure prints the
		 * words that differ from the last good job of the same size.
		 */
		{
			static uint32_t good_key[8], good_buf[8][512];
			static int good_n;
			uint32_t key = fbd_at_submit[11];
			int slot = -1;
			for (int g = 0; g < good_n; g++) {
				if (good_key[g] == key) {
					slot = g;
				}
			}
			/* the tiler context (FBD +0xC0: polygon list size, hierarchy mask, list, body, heap start/end) */
			if (fbd_ok && key != 0) {
				/* separate budgets: round 35's 12 entries all went to good jobs */
				static uint32_t ctx_keys[2][12];
				static int ctx_n[2];
				int bad = r != kIOReturnSuccess;
				bool seen = false;
				for (int g = 0; g < ctx_n[bad]; g++) {
					seen |= ctx_keys[bad][g] == key;
				}
				if (!seen && ctx_n[bad] < 12) {
					ctx_keys[bad][ctx_n[bad]++] = key;
					if (bad) {
						const uint32_t *w = &fbd_at_submit[32];
						IOLog("SWEET MALI: FAILED FBD %08x words +0x80..+0xff: %08x %08x %08x %08x %08x %08x %08x %08x  %08x %08x %08x %08x %08x %08x %08x %08x  %08x %08x %08x %08x %08x %08x %08x %08x  %08x %08x %08x %08x %08x %08x %08x %08x\n",
						    key, w[0], w[1], w[2], w[3], w[4], w[5], w[6], w[7], w[8], w[9], w[10], w[11], w[12], w[13], w[14], w[15],
						    w[16], w[17], w[18], w[19], w[20], w[21], w[22], w[23], w[24], w[25], w[26], w[27], w[28], w[29], w[30], w[31]);
					}
					const uint32_t *t = &fbd_at_submit[48];
					IOLog("SWEET MALI: %s job, FBD size %08x params %08x %08x: tiler ctx size %u mask 0x%x list 0x%x%08x body 0x%x%08x heap 0x%x%08x..0x%x%08x\n",
					    r == kIOReturnSuccess ? "good" : "FAILED", key, fbd_at_submit[8], fbd_at_submit[9],
					    t[0], t[1] & 0xffff, t[3], t[2], t[5], t[4], t[7], t[6], t[9], t[8]);
				}
			}
			if (r == kIOReturnSuccess && fbd_ok && key != 0) {
				if (slot < 0) {
					slot = good_n < 8 ? good_n++ : (int)(key % 8);
					good_key[slot] = key;
				}
				memcpy(good_buf[slot], fbd_at_submit, sizeof(good_buf[slot]));
			} else if (r != kIOReturnSuccess && fbd_ok) {
				static unsigned told;
				if (told++ < 30) {
					if (slot < 0) {
						IOLog("SWEET MALI: failed job jc +0x%llx: no good job with FBD size %08x yet\n", jc & 0xffff, key);
					} else {
						char where[300];
						where[0] = 0;
						int nd = 0, shown = 0;
						for (int k = 0; k < 512; k++) {
							if (good_buf[slot][k] != fbd_at_submit[k]) {
								nd++;
								if (shown < 10) {
									shown++;
									char one[40];
									snprintf(one, sizeof(one), " +0x%x %x/%x", k * 4, good_buf[slot][k], fbd_at_submit[k]);
									strlcat(where, one, sizeof(where));
								}
							}
						}
						IOLog("SWEET MALI: failed job jc +0x%llx vs last good with FBD size %08x: %d of 512 words differ (good/bad):%s\n",
						    jc & 0xffff, key, nd, where);
					}
				}
			}
		}
		if (r != kIOReturnSuccess && g_q_dumps < 12) {
			g_q_dumps++;
			mali_fault_dump(jc, g_fault_head, age_ns / 1000, depth);
			static uint32_t now_[2048];
			uint64_t base = jc & ~0xffffull;
			bool ok = fbd_ok;
			for (int k = 0; k < 256 && ok; k++) {
				ok = mali_peek(base + 32 * k, &now_[8 * k]);
			}
			int ndiff = 0, shown = 0;
			char where[220];
			where[0] = 0;
			for (int k = 0; ok && k < 2048; k++) {
				if (now_[k] != fbd_at_submit[k]) {
					ndiff++;
					if (shown < 6) {
						shown++;
						char one[40];
						snprintf(one, sizeof(one), " +0x%x %x->%x", k * 4, fbd_at_submit[k], now_[k]);
						strlcat(where, one, sizeof(where));
					}
				}
			}
			if (ok) {
				IOLog("SWEET MALI: pool 0x%llx (jc +0x%llx): %d of 2048 words changed since submit:%s\n",
				    base, jc - base, ndiff, ndiff ? where : " none");
			}
			if (ok) {
				bool same = memcmp(now_, fbd_at_submit, 64) == 0;
				IOLog("SWEET MALI: pool 0x%llx at submit %08x %08x %08x %08x %08x %08x %08x %08x | %08x %08x %08x %08x -> %s\n",
				    base, fbd_at_submit[0], fbd_at_submit[1], fbd_at_submit[2], fbd_at_submit[3], fbd_at_submit[4],
				    fbd_at_submit[5], fbd_at_submit[6], fbd_at_submit[7], fbd_at_submit[8], fbd_at_submit[9],
				    fbd_at_submit[10], fbd_at_submit[11], same ? "UNCHANGED since submit" : "CHANGED since submit");
			}
		}
		IOLockUnlock(g_lock);
		/*
		 * Round 52: GPU time per render target. Word 11 of the job's pool
		 * (the FBD: (height-1) << 16 | (width-1)) keys the job; every 10 s
		 * the 8 targets that took the most GPU time are logged.
		 */
		{
			/*
			 * Round 116: fragment and vertex/tiler time apart ("f jobs/ms v
			 * jobs/ms"), and the phase totals (autopilot "g3d").
			 */
			static struct { uint32_t key, n, frag; uint64_t us, fus; } tgt[24];
			static uint64_t tgt_t0;
			uint32_t w8[8] = {0, 0, 0, 0, 0, 0, 0, 0};
			uint32_t key = mali_peek((jc & ~0xffffull) + 32, w8) ? w8[3] : 0;
			int slot = -1;
			for (int i = 0; i < 24; i++) {
				if (tgt[i].n != 0 && tgt[i].key == key) {
					slot = i;
					break;
				}
				if (slot < 0 && tgt[i].n == 0) {
					slot = i;
				}
			}
			if (slot >= 0) {
				tgt[slot].key = key;
				tgt[slot].n++;
				tgt[slot].frag += req & 1;
				tgt[slot].us += us;
				tgt[slot].fus += (req & 1) ? us : 0;
			}
			bool screen = key == ((1919u << 16) | 1079u);
			if (req & 1) {
				g_ph.fj++;
				g_ph.f_us += us;
				g_ph.sf += screen;
				g_ph.sf_us += screen ? us : 0;
			} else {
				g_ph.vj++;
				g_ph.v_us += us;
				g_ph.sv += screen;
				g_ph.sv_us += screen ? us : 0;
			}
			uint64_t tnow = mach_absolute_time(), tns = 0;
			if (tgt_t0 == 0) {
				tgt_t0 = tnow;
			}
			absolutetime_to_nanoseconds(tnow - tgt_t0, &tns);
			if (tns >= 10000000000ull) {
				char line[400];
				line[0] = 0;
				for (int r2 = 0; r2 < 8; r2++) {
					int best = -1;
					for (int i = 0; i < 24; i++) {
						if (tgt[i].n != 0 && (best < 0 || tgt[i].us > tgt[best].us)) {
							best = i;
						}
					}
					if (best < 0) {
						break;
					}
					char one[64];
					snprintf(one, sizeof(one), " %ux%u f %u/%llu v %u/%llu;",
					    (tgt[best].key & 0xffff) + 1, (tgt[best].key >> 16) + 1, tgt[best].frag,
					    tgt[best].fus / 1000, tgt[best].n - tgt[best].frag, (tgt[best].us - tgt[best].fus) / 1000);
					strlcat(line, one, sizeof(line));
					tgt[best].n = 0;
				}
				IOLog("SWEET MALI: GPU time by target (10 s, fragment jobs/ms, vertex+tiler jobs/ms):%s\n", line);
				bzero(tgt, sizeof(tgt));
				tgt_t0 = 0;
			}
		}
		IOLockLock(g_qlock);
		g_q_done = seq;
		if (g_shared != NULL) {
			g_shared->failed = g_q_failed_total + (r != kIOReturnSuccess);
			g_shared->job_us[seq % MALI_SHARED_JOBS] = (uint32_t)(us > 0xffffffffull ? 0xffffffffull : us);
			__asm__ volatile ("dmb ish" : : : "memory");    /* the job's results before its seq */
			g_shared->done = seq;
		}
		IOLockWakeup(g_qlock, &g_q_done, false);
		IOLockWakeup(g_qlock, &g_q_submitted, false);   /* a submitter waiting for room */
		uint64_t now = mach_absolute_time(), ns = 0;
		if (g_q_t0 == 0) {
			g_q_t0 = now;
		}
		g_q_n++;
		g_q_frag += req & 1;
		g_q_busy_us += us;
		g_q_failed += r != kIOReturnSuccess;
		g_q_failed_total += r != kIOReturnSuccess;
		if (us > g_q_max_us) {
			g_q_max_us = us;
		}
		if (depth > g_q_depth_max) {
			g_q_depth_max = depth;
		}
		absolutetime_to_nanoseconds(now - g_q_t0, &ns);
		if (ns >= 2000000000ull) {
			IOLog("SWEET MALI: queue %llu ms: %u jobs (%u fragment, %u failed), GPU busy %llu ms (max job %llu ms), deepest queue %u, waits %llu ms, queue empty %llu ms, g_lock wait %llu ms, display guard %u = %llu ms (%u timeouts)\n",
			    ns / 1000000, g_q_n, g_q_frag, g_q_failed, g_q_busy_us / 1000, g_q_max_us / 1000,
			    g_q_depth_max, g_q_wait_us / 1000, g_q_empty_us / 1000, g_q_lockw_us / 1000,
			    g_guard_n, g_guard_us / 1000, g_guard_timeouts);
			g_q_empty_us = g_q_lockw_us = 0;
			g_guard_n = g_guard_timeouts = 0;
			g_guard_us = 0;
			g_q_t0 = 0;
			g_q_n = g_q_frag = g_q_failed = g_q_depth_max = 0;
			g_q_busy_us = g_q_max_us = g_q_wait_us = 0;
		}
	}
}

/* Queue a job chain: its sequence number, 0 if the queue is off. */
static uint64_t
mali_queue_submit(uint64_t jc, uint32_t req, uint64_t disp = 0)
{
	if (!g_q_on) {
		return 0;
	}
	IOLockLock(g_qlock);
	while (g_q_submitted - g_q_done >= MALI_QLEN - 1) {
		IOLockSleep(g_qlock, &g_q_submitted, THREAD_UNINT);
	}
	uint64_t seq = ++g_q_submitted;
	if (g_shared != NULL) {
		g_shared->submitted = seq;
	}
	g_q[seq % MALI_QLEN].jc = jc;
	g_q[seq % MALI_QLEN].req = req;
	g_q[seq % MALI_QLEN].disp = disp;
	g_q[seq % MALI_QLEN].t = mach_absolute_time();
	/*
	 * The first 64 bytes of the job's 64 KB-aligned pool bo (where queued
	 * jobs found their framebuffer descriptor bad) as they are at submit, to
	 * compare when the job fails: changed in the queue, or bad from the start.
	 */
	/*
	 * Round 46: off unless boot-arg sweetmali_fp=1. The CPU profile showed
	 * these 256 page-table walks + cache flushes per job (under g_qlock, in
	 * backboardd's submit call) as backboardd's biggest kernel cost, and the
	 * DATA_INVALID failures they were for are gone (rounds 36-45).
	 */
	static int fp = -1;
	if (fp < 0) {
		int v = 0;
		(void)PE_parse_boot_argn("sweetmali_fp", &v, sizeof(v));
		fp = v;
	}
	g_q[seq % MALI_QLEN].fbd_ok = false;
	if (fp) {
		uint64_t base = jc & ~0xffffull;
		bool ok = true;
		for (int k = 0; k < 256 && ok; k++) {         /* 8 KB: the job descriptors too */
			ok = mali_peek(base + 32 * k, &g_q[seq % MALI_QLEN].fbd[8 * k]);
		}
		g_q[seq % MALI_QLEN].fbd_ok = ok;
	}
	IOLockWakeup(g_qlock, &g_q_submitted, false);
	IOLockUnlock(g_qlock);
	return seq;
}

/* Wait until job seq is done (poll only: true if done). */
static bool
mali_queue_wait(uint64_t seq, bool poll)
{
	if (!g_q_on) {
		return true;
	}
	IOLockLock(g_qlock);
	uint64_t t0 = mach_absolute_time();
	bool waited = false;
	while (g_q_done < seq && seq <= g_q_submitted && !poll) {
		waited = true;
		IOLockSleep(g_qlock, &g_q_done, THREAD_UNINT);
	}
	bool done = g_q_done >= seq || seq > g_q_submitted;
	if (waited) {
		uint64_t ns = 0;
		absolutetime_to_nanoseconds(mach_absolute_time() - t0, &ns);
		g_q_wait_us += ns / 1000;
	}
	IOLockUnlock(g_qlock);
	return done;
}

static uint64_t
mali_queue_last(void)
{
	if (!g_q_on) {
		return 0;
	}
	IOLockLock(g_qlock);
	uint64_t seq = g_q_submitted;
	IOLockUnlock(g_qlock);
	return seq;
}

/* ---- round 159: frame tickets (g_tk) ---- */

/* g_qlock held: the jobs of every ticket up to k are queued */
static void
mali_ticket_reach(uint64_t k)
{
	if (k <= g_tk.submitted) {
		return;
	}
	if (k - g_tk.submitted > MALI_TICKETS) {
		g_tk.submitted = k - MALI_TICKETS;
	}
	while (g_tk.submitted < k) {
		g_tk.submitted++;
		g_tk.seq[g_tk.submitted % MALI_TICKETS] = g_q_submitted;
	}
	IOLockWakeup(g_qlock, &g_tk.submitted, false);
}

/* ticket n of client: issued (stage 0), or its jobs are all queued (1); 2 asks whether there are tickets */
static bool
mali_ticket(const void *client, task_t task, uint64_t n, uint32_t stage)
{
	if (!g_q_on || stage > 2 || n > UINT32_MAX) {
		return false;
	}
	if (stage == 2) {
		return true;
	}
	IOLockLock(g_qlock);
	if (g_tk.owner != client) {
		mali_ticket_reach(g_tk.issued);         /* nobody submits the old owner's any more */
		g_tk.owner = client;
		g_tk.task = task;
		g_tk.base = g_tk.issued;
	}
	uint64_t k = g_tk.base + n, seq = g_q_submitted;
	if (k > g_tk.issued) {
		g_tk.issued = k;
	}
	if (stage == 1) {
		mali_ticket_reach(k);
	}
	IOLockUnlock(g_qlock);
	if (stage == 1) {
		sweet_fb_pend_ready(k, seq);
	}
	return true;
}

/* the client goes away (or died): a present may be waiting for its frame */
static void
mali_ticket_close(const void *client)
{
	if (g_qlock == NULL) {
		return;
	}
	IOLockLock(g_qlock);
	if (g_tk.owner == client) {
		mali_ticket_reach(g_tk.issued);
		g_tk.owner = NULL;
		g_tk.task = NULL;
	}
	IOLockUnlock(g_qlock);
}

extern "C" uint64_t sweet_mali_swap_ticket(uint64_t *seq);
extern "C" bool sweet_mali_ticket_seq(uint64_t ticket, uint64_t *seq);
extern "C" uint64_t sweet_mali_ticket_wait(uint64_t ticket);

/* a swap: the ticket whose jobs are still to come, or 0 and the newest job (then all of the frame is queued) */
extern "C" uint64_t
sweet_mali_swap_ticket(uint64_t *seq)
{
	uint64_t k = 0;
	*seq = 0;
	if (!g_q_on) {
		return 0;
	}
	IOLockLock(g_qlock);
	if (g_tk.owner != NULL && g_tk.task == current_task() && g_tk.submitted < g_tk.issued) {
		k = g_tk.issued;
	} else {
		*seq = g_q_submitted;
	}
	IOLockUnlock(g_qlock);
	return k;
}

/* false while the ticket's jobs are not all queued; else the last of them (or a later job) */
extern "C" bool
sweet_mali_ticket_seq(uint64_t ticket, uint64_t *seq)
{
	IOLockLock(g_qlock);
	bool ok = g_tk.submitted >= ticket;
	*seq = !ok ? 0 : g_tk.submitted - ticket < MALI_TICKETS ? g_tk.seq[ticket % MALI_TICKETS] : g_q_submitted;
	IOLockUnlock(g_qlock);
	return ok;
}

/* the same, waiting for them */
extern "C" uint64_t
sweet_mali_ticket_wait(uint64_t ticket)
{
	uint64_t t0 = mach_absolute_time(), deadline = 0, seq = 0, ns = 0;
	bool waited = false;
	clock_interval_to_deadline(MALI_TICKET_MS, kMillisecondScale, &deadline);
	IOLockLock(g_qlock);
	while (g_tk.submitted < ticket) {
		waited = true;
		if (IOLockSleepDeadline(g_qlock, &g_tk.submitted, deadline, THREAD_UNINT) == THREAD_TIMED_OUT &&
		    g_tk.submitted < ticket) {
			g_tk.timeouts++;
			break;
		}
	}
	seq = g_tk.submitted >= ticket && g_tk.submitted - ticket < MALI_TICKETS ? g_tk.seq[ticket % MALI_TICKETS] : g_q_submitted;
	if (waited) {
		absolutetime_to_nanoseconds(mach_absolute_time() - t0, &ns);
		g_tk.waits++;
		g_tk.wait_us += ns / 1000;
	}
	IOLockUnlock(g_qlock);
	return seq;
}

/* Every queued job done (before GPU memory goes away, or a synchronous submit). */
static void
mali_queue_idle(void)
{
	mali_queue_wait(mali_queue_last(), false);
}

extern "C" uint64_t sweet_mali_seq(void);
extern "C" void sweet_mali_wait_seq(uint64_t seq);
extern "C" uint64_t
sweet_mali_seq(void)
{
	return mali_queue_last();
}
extern "C" void
sweet_mali_wait_seq(uint64_t seq)
{
	if (seq != 0) {
		mali_queue_wait(seq, false);
	}
}

static void
mali_queue_start(void)
{
	uint32_t on = 1;
	PE_parse_boot_argn("sweetmali_async", &on, sizeof(on));
	PE_parse_boot_argn("sweetmali_qdelay", &g_q_delay_us, sizeof(g_q_delay_us));
	g_qlock = IOLockAlloc();
	g_guard_lock = IOLockAlloc();                   /* round 120: display guard */
	if (!on || g_qlock == NULL) {
		IOLog("SWEET MALI: job queue off, synchronous submits\n");
		return;
	}
	thread_t th;
	if (kernel_thread_start(mali_queue_worker, NULL, &th) != KERN_SUCCESS) {
		IOLog("SWEET MALI: job queue worker not started, synchronous submits\n");
		return;
	}
	thread_deallocate(th);
	g_q_on = true;
	IOLog("SWEET MALI: job queue on (%u entries)\n", MALI_QLEN);
}

/* ---- buffer objects ---------------------------------------------------- */

class SweetMaliBO : public OSObject {
	OSDeclareDefaultStructors(SweetMaliBO);
public:
	IOMemoryDescriptor *md;
	IOMemoryMap        *userMap;
	SweetSurface       *surface;
	uint64_t            gpuVA, size;
	uint64_t            vaSize;         /* VA reserved: size, plus an unmapped guard after ordinary bos */
	bool                owned;          /* allocated by bo_new (counted in g_bo_bytes) */
	bool                exec;           /* asked for as executable (shader window) */
	bool                spare;          /* round 116: bo_new took a pre-zeroed spare */
	uint64_t            idleSeq;        /* round 108: known done GPU queue seq when freed from the pool */
	bool init() APPLE_KEXT_OVERRIDE { md = NULL; userMap = NULL; surface = NULL; gpuVA = 0; size = 0; vaSize = 0; owned = false; exec = false; spare = false; idleSeq = 0; return OSObject::init(); }
	void free() APPLE_KEXT_OVERRIDE;
};

OSDefineMetaClassAndStructors(SweetMaliBO, OSObject);

void
SweetMaliBO::free()
{
	if (gpuVA != 0) {
		if (idleSeq == 0 || !mali_queue_wait(idleSeq, true)) {
			mali_queue_idle();              /* no queued job still reads it */
		}
		IOLockLock(g_mmu);
		gpu_unmap(gpuVA, size);
		va_free(gpuVA, vaSize ? vaSize : size);
		IOLockUnlock(g_mmu);
	}
	if (owned) {
		OSAddAtomic64(-(SInt64)size, &g_bo_bytes);
		OSDecrementAtomic(&g_bo_count);
	}
	OSSafeReleaseNULL(userMap);
	OSSafeReleaseNULL(md);
	OSSafeReleaseNULL(surface);
	OSObject::free();
}

void
sweetmali_frame_mark(uint64_t gap_abs)
{
	uint64_t v[FR_N];
	for (int i = 0; i < FR_N; i++) {
		v[i] = g_fr[i];
		g_fr[i] = 0;
	}
	uint32_t jobs = g_fr_jobs, newn = g_fr_newn;
	g_fr_jobs = g_fr_newn = 0;
	uint64_t gap = 0;
	absolutetime_to_nanoseconds(gap_abs, &gap);
	if (gap > 0 && gap <= 250ull * 1000000) {      /* round 116: the phase's frames (as SWEET FPS counts them) */
		g_ph.frames++;
		g_ph.gap_us += gap / 1000;
		g_ph.fast += gap <= 34ull * 1000000;
	}
	if (gap > 0 && gap <= 120ull * 1000000 && jobs >= 10) {
		uint64_t ms = gap / 1000000;
		g_ph.big++;
		g_ph.big_us += gap / 1000;
		g_ph.big_bin[ms <= 17 ? 0 : ms <= 34 ? 1 : ms <= 50 ? 2 : ms <= 67 ? 3 : ms <= 100 ? 4 : 5]++;
	}
	if (gap > 0 && gap <= 120ull * 1000000 && v[FR_GPU] >= 5000) {         /* round 159 */
		uint64_t us = gap / 1000;
		g_ph.mo++;
		g_ph.mo_us += us;
		g_ph.mo_bin[us <= 25000 ? 0 : us < 42000 ? 1 : us < 58000 ? 2 : 3]++;
	}
	if (gap < 60ull * 1000000 || gap > 250ull * 1000000 || g_slow_lock == NULL) {
		return;                                 /* fast, or idle (not a frame of an animation) */
	}
	MaliSlow f;
	f.gap_ms = (uint32_t)(gap / 1000000);
	for (int i = 0; i < FR_N; i++) {
		uint64_t ns = 0;
		if (i == FR_GPU || i == FR_QWAIT) {
			ns = v[i] * 1000;
		} else {
			absolutetime_to_nanoseconds(v[i], &ns);
		}
		f.ms[i] = (uint32_t)(ns / 1000000);
	}
	f.jobs = jobs;
	f.newn = newn;
	IOSimpleLockLock(g_slow_lock);
	g_slow_seen++;
	uint32_t at = g_slow_n;
	if (g_slow_n == 10) {
		at = 0;
		for (uint32_t i = 1; i < 10; i++) {
			if (g_slow[i].gap_ms < g_slow[at].gap_ms) {
				at = i;
			}
		}
		if (g_slow[at].gap_ms >= f.gap_ms) {
			at = 10;
		}
	} else {
		g_slow_n++;
	}
	if (at < 10) {
		g_slow[at] = f;
	}
	IOSimpleLockUnlock(g_slow_lock);
}

/*
 * Round 115: bo size steps. Ordinary bos (not shader ones: the shader window
 * is small) are made in steps: 16 KB up to 64 KB, then 4 steps per power of
 * two (at most 25% bigger, ~12% on average), so a freed bo fits later
 * requests of nearby sizes (r114: sizes 16K-5.5M, pool hits 3-22 of ~100).
 * sweetmali_class=0: exact sizes.
 */
static int g_class_on = -1;

static uint64_t
bo_class(uint64_t s)
{
	s = (s + 16383) & ~16383ull;
	if (g_class_on <= 0 || s <= 65536) {
		return s;
	}
	unsigned b = 63 - (unsigned)__builtin_clzll(s);
	uint64_t step = 1ull << (b - 2);
	return (s + step - 1) & ~(step - 1);
}

/*
 * Round 115: bos released on the spare thread. Freeing a bo unmaps it page
 * by page, unwires its memory and, if the GPU may still use it, waits for the
 * whole job queue: BO_FREE up to 87 ms in backboardd (r114, pool full or
 * entries too old). Up to 256 wait here; inline when the list is full.
 */
#define DEFER_N 256
static OSObject *g_defer[DEFER_N];
static uint32_t g_defer_n, g_defer_total, g_defer_inline;
static bool g_defer_on;
static IOLock *g_spare_lock;

static void
bo_release_later(OSObject *bo)
{
	if (g_defer_on) {
		IOLockLock(g_spare_lock);
		if (g_defer_n < DEFER_N) {
			g_defer[g_defer_n++] = bo;
			g_defer_total++;
			IOLockWakeup(g_spare_lock, &g_spare_lock, false);
			IOLockUnlock(g_spare_lock);
			return;
		}
		g_defer_inline++;
		IOLockUnlock(g_spare_lock);
	}
	bo->release();
}

/*
 * Round 114: zeroed, cache-clean memory made ahead of time. BO_NEW zeroed and
 * cleaned every new bo in full while backboardd waited (bzero and
 * FlushPoC_DcacheRegion are near the top of its kernel profile, round 112).
 * Sizes that missed at least twice in the last 3 s get one spare (two when
 * they missed 6+ times), made by a background thread in 1 MB steps; spares
 * not taken within 3 s are freed. At most 16 MB of spares (RAM is tight while
 * swiping), bos of at most 8 MB. sweetmali_spare=0: off.
 */
#define SPARE_N       12
#define SPARE_BYTES   (16ull << 20)
#define SPARE_MAX_BO  (8ull << 20)
#define SPARE_MISS_N  64
#define SPARE_WINDOW_NS (3ull * NSEC_PER_SEC)
static struct { IOBufferMemoryDescriptor *md; uint64_t size, at; } g_spare[SPARE_N];
static uint32_t g_spare_n;
static uint64_t g_spare_bytes;
static struct { uint64_t size, at; } g_miss[SPARE_MISS_N];
static uint32_t g_miss_next;
static int g_spare_on = -1;
/* BO_NEW time split (mach time units) and counts, printed with the call stats */
static struct { uint64_t alloc, zero, flush, lockw, gpumap, usermap; uint32_t n, spare_hit; } g_bn;

static IOBufferMemoryDescriptor *
spare_take(uint64_t size)
{
	if (g_spare_on <= 0 || g_spare_lock == NULL) {
		return NULL;
	}
	IOBufferMemoryDescriptor *md = NULL;
	IOLockLock(g_spare_lock);
	for (uint32_t i = 0; i < g_spare_n; i++) {
		if (g_spare[i].size == size) {
			md = g_spare[i].md;
			g_spare_bytes -= size;
			g_spare[i] = g_spare[--g_spare_n];
			break;
		}
	}
	IOLockUnlock(g_spare_lock);
	return md;
}

static void
spare_miss(uint64_t size)
{
	if (g_spare_on <= 0 || g_spare_lock == NULL || size > SPARE_MAX_BO) {
		return;
	}
	IOLockLock(g_spare_lock);
	g_miss[g_miss_next % SPARE_MISS_N].size = size;
	g_miss[g_miss_next % SPARE_MISS_N].at = mach_absolute_time();
	g_miss_next++;
	IOLockWakeup(g_spare_lock, &g_spare_lock, false);
	IOLockUnlock(g_spare_lock);
}

/* how many spares of size are wanted now (lock held) */
static uint32_t
spare_wanted(uint64_t size, uint64_t now)
{
	uint32_t c = 0;
	for (uint32_t i = 0; i < SPARE_MISS_N; i++) {
		uint64_t ns = 0;
		if (g_miss[i].size != size || g_miss[i].at == 0) {
			continue;
		}
		absolutetime_to_nanoseconds(now - g_miss[i].at, &ns);
		c += ns < SPARE_WINDOW_NS;
	}
	return c >= 6 ? 2 : c >= 2 ? 1 : 0;
}

static void
spare_thread(void *, int)
{
	for (;;) {
		/* free spares that went unused, then make one wanted spare per pass */
		IOBufferMemoryDescriptor *drop[SPARE_N];
		OSObject *rel[64];
		uint32_t nd = 0, nr = 0;
		uint64_t make = 0;
		IOLockLock(g_spare_lock);
		while (g_defer_n > 0 && nr < 64) {
			rel[nr++] = g_defer[--g_defer_n];
		}
		if (nr > 0) {
			IOLockUnlock(g_spare_lock);
			for (uint32_t i = 0; i < nr; i++) {
				rel[i]->release();      /* may wait for the GPU queue: fine here */
			}
			continue;
		}
		uint64_t now = mach_absolute_time();
		for (uint32_t i = 0; i < g_spare_n;) {
			uint64_t ns = 0;
			absolutetime_to_nanoseconds(now - g_spare[i].at, &ns);
			if (ns > SPARE_WINDOW_NS && spare_wanted(g_spare[i].size, now) == 0) {
				drop[nd++] = g_spare[i].md;
				g_spare_bytes -= g_spare[i].size;
				g_spare[i] = g_spare[--g_spare_n];
			} else {
				i++;
			}
		}
		for (uint32_t i = 0; g_spare_on > 0 && i < SPARE_MISS_N && make == 0; i++) {
			uint64_t sz = g_miss[i].size;
			if (sz == 0 || g_spare_n >= SPARE_N || g_spare_bytes + sz > SPARE_BYTES) {
				continue;
			}
			uint32_t have = 0;
			for (uint32_t k = 0; k < g_spare_n; k++) {
				have += g_spare[k].size == sz;
			}
			if (have < spare_wanted(sz, now)) {
				make = sz;
				g_spare_bytes += sz;            /* reserved while it is made */
			}
		}
		if (make == 0) {
			if (nd == 0) {
				uint64_t dl = 0;
				clock_interval_to_deadline(500, kMillisecondScale, &dl);
				IOLockSleepDeadline(g_spare_lock, &g_spare_lock, dl, THREAD_UNINT);
			}
			IOLockUnlock(g_spare_lock);
			for (uint32_t i = 0; i < nd; i++) {
				drop[i]->release();
			}
			continue;
		}
		IOLockUnlock(g_spare_lock);
		for (uint32_t i = 0; i < nd; i++) {
			drop[i]->release();
		}
		IOBufferMemoryDescriptor *md = IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task,
		    kIODirectionInOut | kIOMemoryKernelUserShared, make, 16384);
		if (md != NULL) {
			uint8_t *p = (uint8_t *)md->getBytesNoCopy();
			for (uint64_t off = 0; off < make; off += (1ull << 20)) {
				uint64_t n = make - off < (1ull << 20) ? make - off : (1ull << 20);
				bzero(p + off, n);
				dc_civac(p + off, n);
				IOSleep(1);                     /* never hog a CPU */
			}
		}
		IOLockLock(g_spare_lock);
		if (md != NULL && g_spare_n < SPARE_N) {
			g_spare[g_spare_n].md = md;
			g_spare[g_spare_n].size = make;
			g_spare[g_spare_n].at = mach_absolute_time();
			g_spare_n++;
			md = NULL;
		} else {
			g_spare_bytes -= make;
		}
		IOLockUnlock(g_spare_lock);
		OSSafeReleaseNULL(md);
	}
}

static void
spare_start(void)
{
	/*
	 * Round 116: size steps off unless sweetmali_class=1. With them (r115)
	 * failed GPU jobs went 82 -> 460 per round with no speed gain.
	 */
	int v = 1, d = 1, c = 0;
	PE_parse_boot_argn("sweetmali_spare", &v, sizeof(v));
	PE_parse_boot_argn("sweetmali_defer", &d, sizeof(d));
	PE_parse_boot_argn("sweetmali_class", &c, sizeof(c));
	g_class_on = c != 0;
	g_slow_lock = IOSimpleLockAlloc();
	g_spare_lock = IOLockAlloc();
	thread_t th;
	bool started = g_spare_lock != NULL && kernel_thread_start(spare_thread, NULL, &th) == KERN_SUCCESS;
	if (started) {
		thread_deallocate(th);
	}
	g_spare_on = started && v != 0;
	g_defer_on = started && d != 0;
	IOLog("SWEET MALI: spare bo memory %s, frees on the spare thread %s, bo size steps %s\n",
	    g_spare_on > 0 ? "on" : "off", g_defer_on ? "on" : "off", g_class_on > 0 ? "on" : "off");
}

/* GPU-map md (size rounded to 4 KB) and map it into task. */
static SweetMaliBO *
bo_make(IOMemoryDescriptor *md, uint64_t size, task_t task, IOOptionBits cache, bool exec)
{
	SweetMaliBO *bo = OSTypeAlloc(SweetMaliBO);
	if (bo == NULL || !bo->init()) {
		OSSafeReleaseNULL(bo);
		return NULL;
	}
	bo->md = md;
	md->retain();
	bo->exec = exec;
	bo->size = (size + 4095) & ~4095ull;
	uint64_t tl0 = mach_absolute_time();
	IOLockLock(g_mmu);
	uint64_t tl1 = mach_absolute_time();
	g_bn.lockw += tl1 - tl0;
	uint64_t va = exec ? va_alloc_exec(bo->size) : 0;
	if (exec && va == 0) {
		static unsigned full;
		if (full++ < 5) {
			IOLog("SWEET MALI: shader window full (%llu KB used), %llu bytes elsewhere\n",
			    g_exec_used * EXEC_GRAN >> 10, bo->size);
		}
	}
	bo->vaSize = bo->size;
	if (va == 0) {
		/*
		 * A510F: an unmapped 64 KB guard after each ordinary bo. Queued jobs
		 * found their framebuffer descriptor (offset 0 of a pool bo) zeroed:
		 * a job writing past the end of the bo before it would now take an
		 * MMU fault at the guard (logged with the address) instead.
		 */
		bo->vaSize = bo->size + VA_GRAN;
		va = va_alloc(bo->vaSize);
	}
	bool ok = va != 0 && gpu_map(va, md, bo->size);
	if (ok) {
		bo->gpuVA = va;
	} else if (va != 0) {
		gpu_unmap(va, bo->size);        /* the pages mapped before it failed */
		va_free(va, bo->vaSize);
	}
	if (!ok) {
		static unsigned logged;
		if (logged++ < 10) {
			IOLog("SWEET MALI: no GPU mapping for %llu bytes: %s, VA in use %llu MB, %u page tables\n",
			    bo->size, va == 0 ? "VA full" : "page tables full", g_va_used * VA_GRAN >> 20, g_ntables);
		}
	}
	IOLockUnlock(g_mmu);
	uint64_t tl2 = mach_absolute_time();
	g_bn.gpumap += tl2 - tl1;
	if (ok && task != NULL) {
		bo->userMap = md->createMappingInTask(task, 0, kIOMapAnywhere | cache);
		ok = bo->userMap != NULL;
	}
	g_bn.usermap += mach_absolute_time() - tl2;
	if (!ok) {
		bo->release();
		return NULL;
	}
	return bo;
}

static SweetMaliBO *
bo_new(uint64_t size, task_t task, bool exec)
{
	if (size == 0 || size > (256ull << 20)) {
		return NULL;
	}
	size = (size + 16383) & ~16383ull;
	uint64_t t0 = mach_absolute_time();
	IOBufferMemoryDescriptor *md = task != NULL ? spare_take(size) : NULL;
	bool from_spare = md != NULL;
	if (md != NULL) {
		g_bn.spare_hit++;
	} else {
		if (task != NULL) {
			spare_miss(size);
		}
		md = IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task,
		    kIODirectionInOut | kIOMemoryKernelUserShared, size, 16384);
		if (md == NULL) {
			return NULL;
		}
		uint64_t t1 = mach_absolute_time();
		g_bn.alloc += t1 - t0;
		bzero(md->getBytesNoCopy(), size);
		uint64_t t2 = mach_absolute_time();
		g_bn.zero += t2 - t1;
		dc_civac(md->getBytesNoCopy(), size);
		g_bn.flush += mach_absolute_time() - t2;
	}
	g_bn.n++;
	SweetMaliBO *bo = bo_make(md, size, task, kIOMapWriteCombineCache, exec);
	md->release();
	if (bo != NULL) {
		bo->owned = true;
		bo->spare = from_spare;
		OSAddAtomic64((SInt64)bo->size, &g_bo_bytes);
		OSIncrementAtomic(&g_bo_count);
	}
	return bo;
}

/* ---- self-test ---------------------------------------------------------- */

/* The milestone 2a WRITE_VALUE job, through the BO and submit paths. */
static void
mali_selftest(void)
{
	SweetMaliBO *bo = bo_new(16384, NULL, true);
	if (bo == NULL) {
		IOLog("SWEET MALI: self-test: no BO\n");
		return;
	}
	uint8_t *mem = (uint8_t *)OSDynamicCast(IOBufferMemoryDescriptor, bo->md)->getBytesNoCopy();
	uint32_t *w = (uint32_t *)(void *)mem;
	w[4] = 1u | (2u << 1) | (1u << 16);             /* 64-bit, WRITE_VALUE, index 1 */
	uint64_t target = bo->gpuVA + 0x100, pattern = 0xaaaaaaaaaaaaaaaaull;
	memcpy(mem + 0x20, &target, 8);
	w[0x28 / 4] = 1;                                /* cycle counter */
	memcpy(mem + 0x100, &pattern, 8);
	dc_civac(mem, 16384);
	uint32_t status = 0;
	uint64_t us = 0;
	IOLockLock(g_lock);
	IOReturn r = gpu_run(bo->gpuVA, 0, &status, &us);
	IOLockUnlock(g_lock);
	dc_civac(mem, 16384);
	uint64_t result;
	memcpy(&result, mem + 0x100, 8);
	IOLog("SWEET MALI: self-test job at gpu 0x%llx: 0x%x in %llu us, header 0x%x, cycles 0x%llx -> %s\n",
	    bo->gpuVA, r, us, w[0], result, (r == kIOReturnSuccess && result != pattern) ? "ok" : "FAILED");
	bo->release();
}

/*
 * Milestone 2c: the GPU draws. One FRAGMENT job with no draws clears a 64x64
 * RGBA8 linear render target to a known colour. Midgard v4 (T720) uses the
 * single framebuffer descriptor (Mesa genxml v4.xml "Framebuffer", 320 bytes;
 * pan_desc.c pan_emit_fbd for PAN_ARCH == 4): local storage at 0, parameters
 * at 32, tiler context at 192, weights at 256. With no draws the tiler is
 * "disabled"; T720 has no hierarchical tiling, so hierarchy mask USER (0xfff),
 * polygon list size 512 + 4, heap start = end = polygon list, and the body's
 * first word is the T720 magic 0xa0000000 (pan_cmdstream.c). Fragment job
 * bounds are in 16-pixel tiles; RGBA8 clear colour is R | G << 8 | B << 16 |
 * A << 24 replicated four times (pan_clear.c).
 */
#define DRAW_W          64
#define DRAW_H          64
#define DRAW_FBD        0x100
#define DRAW_PLIST      0x1000
#define DRAW_RT         0x4000
#define DRAW_COLOUR     0xffc08040u     /* R 0x40 G 0x80 B 0xc0 A 0xff */

static void
mali_draw_test(void)
{
	SweetMaliBO *bo = bo_new(0x8000, NULL, true);
	if (bo == NULL) {
		IOLog("SWEET MALI: draw test: no BO\n");
		return;
	}
	uint8_t *mem = (uint8_t *)OSDynamicCast(IOBufferMemoryDescriptor, bo->md)->getBytesNoCopy();
	uint64_t va = bo->gpuVA, fbd = va + DRAW_FBD, plist = va + DRAW_PLIST, rt = va + DRAW_RT;
	uint32_t *rtw = (uint32_t *)(void *)(mem + DRAW_RT);
	for (int i = 0; i < DRAW_W * DRAW_H; i++) {
		rtw[i] = 0xaaaaaaaau;
	}

	/* fragment job: header + payload */
	uint32_t *j = (uint32_t *)(void *)mem;
	j[4] = 1u | (9u << 1) | (1u << 16);             /* 64-bit, FRAGMENT, index 1 */
	j[8] = 0;                                       /* tile min x, y */
	j[9] = ((DRAW_W - 1) >> 4) | (((DRAW_H - 1) >> 4) << 16);
	j[10] = (uint32_t)fbd;
	j[11] = (uint32_t)(fbd >> 32);

	/* framebuffer descriptor */
	uint32_t *f = (uint32_t *)(void *)(mem + DRAW_FBD);
	f[1] = 31;                                      /* WLS instances: none (log2 0x80000000) */
	uint32_t *p = f + 8;                            /* parameters */
	p[0] = 1u                                       /* internal format R8G8B8A8 */
	    | (0x688u << 6)                             /* swizzle RGBA */
	    | (19u << 18)                               /* writeback R8G8B8A8 */
	    | (2u << 26)                                /* block format linear */
	    | (1u << 28) | (1u << 29) | (1u << 31);     /* dither, clean pixel write, colour write */
	p[1] = (2u << 11) | (5u << 18);                 /* tie-break -180 in 0 out, ZS D24S8 (default) */
	p[2] = 0;
	p[3] = (DRAW_W - 1) | ((DRAW_H - 1) << 16);
	p[12] = (uint32_t)rt;                           /* colour writeback */
	p[13] = (uint32_t)(rt >> 32);
	p[14] = DRAW_W * 4;
	for (int i = 24; i < 28; i++) {
		p[i] = DRAW_COLOUR;
	}
	uint32_t *t = f + 48;                           /* tiler context */
	t[0] = 512 + 4;
	t[1] = 0xfff;
	t[2] = (uint32_t)plist;
	t[3] = (uint32_t)(plist >> 32);
	t[4] = (uint32_t)(plist + 512);
	t[5] = (uint32_t)((plist + 512) >> 32);
	t[6] = t[8] = (uint32_t)plist;
	t[7] = t[9] = (uint32_t)(plist >> 32);
	*(uint32_t *)(void *)(mem + DRAW_PLIST + 512) = 0xa0000000u;

	dc_civac(mem, 0x8000);
	uint32_t status = 0;
	uint64_t us = 0;
	IOLockLock(g_lock);
	IOReturn r = gpu_run(va, 1, &status, &us);      /* fragment: slot 0 */
	IOLockUnlock(g_lock);
	dc_civac(mem, 0x8000);
	int good = 0, untouched = 0;
	for (int i = 0; i < DRAW_W * DRAW_H; i++) {
		good += rtw[i] == DRAW_COLOUR;
		untouched += rtw[i] == 0xaaaaaaaau;
	}
	IOLog("SWEET MALI: draw test: fragment job 0x%x in %llu us, header 0x%x | pixels %d/%d = 0x%08x, %d untouched, first 0x%08x last 0x%08x -> %s\n",
	    r, us, j[0], good, DRAW_W * DRAW_H, DRAW_COLOUR, untouched, rtw[0], rtw[DRAW_W * DRAW_H - 1],
	    (r == kIOReturnSuccess && good == DRAW_W * DRAW_H) ? "THE GPU DREW" : "FAILED");
	bo->release();
}

/* ---- user client ---------------------------------------------------------- */

static const uint32_t mali_param_reg[] = {
	/* DRM_PANFROST_PARAM_*: 0 GPU_PROD_ID and 1 GPU_REVISION are derived */
	0, 0, SHADER_PRESENT, TILER_PRESENT, L2_PRESENT, 0xe00 /* STACK_PRESENT */,
	0x018 /* AS */, 0x01c /* JS */, 0x004 /* L2_FEATURES */, 0x008 /* CORE */, 0x00c /* TILER */,
	0x010 /* MEM */, 0x014 /* MMU */, 0x0ac /* THREAD */, 0x0a0, 0x0a4, 0x0a8, 0x300 /* COHERENCY */,
	0x0b0, 0x0b4, 0x0b8, 0x0bc,
	0x0c0, 0x0c4, 0x0c8, 0x0cc, 0x0d0, 0x0d4, 0x0d8, 0x0dc, 0x0e0, 0x0e4, 0x0e8, 0x0ec, 0x0f0, 0x0f4, 0x0f8, 0x0fc,
};

/*
 * Round 115: entries kept 4 s (was 2) and owned ones up to 48 MB (was 32),
 * 128 entries; with under 96 MB free RAM: 1 s and 16 MB (Safari).
 */
#define MALI_POOL_N      128
#define MALI_POOL_BYTES  (48ull << 20)
#define MALI_POOL_AGE_NS (4ull * NSEC_PER_SEC)
#define MALI_POOL_LOW_BYTES  (16ull << 20)
#define MALI_POOL_LOW_AGE_NS (1ull * NSEC_PER_SEC)
#define MALI_LOW_FREE    (96ull << 20)
extern "C" unsigned int vm_page_free_count;
static int g_pool_on = -1;
static uint32_t g_pool_hit, g_pool_miss, g_imp_hit, g_imp_miss;
/* round 115: pool misses (no entry of the size / one still in GPU use), drops (age / bytes / full), bigger-step hits */
static uint32_t g_pm_none, g_pm_busy, g_pd_age, g_pd_bytes, g_pd_full, g_pool_up;

class SweetMaliUserClient : public IOUserClient {
	OSDeclareDefaultStructors(SweetMaliUserClient);
	task_t   fTask;
	OSArray *fBOs;
	IOReturn boReply(SweetMaliBO *bo, IOExternalMethodArguments *args, uint32_t how);
	IOReturn dispatchMethod(uint32_t selector, IOExternalMethodArguments *args);
	/*
	 * Round 108: freed bos are kept (GPU- and task-mapped) and handed out again.
	 * BO_NEW took ~8 ms (wired allocation, zero, cache clean, two mappings) and
	 * every BO_FREE waited for the whole GPU queue; ~1-1.5 s of backboardd's
	 * time per 10 s of swiping (round 106). An entry is reused only once the
	 * GPU queue has passed the seq it was freed at; owned bos of the same size
	 * and exec kind for BO_NEW (not zeroed again: Mesa reuses its own cached bos
	 * as they are), imports of the same IOSurface for IMPORT. Entries go after
	 * 2 s, and owned ones over 32 MB, oldest first. sweetmali_pool=0 off.
	 */
	struct PoolEnt { SweetMaliBO *bo; uint64_t seq, at; };
	PoolEnt  fPool[MALI_POOL_N];
	uint32_t fPoolN;
	uint64_t fPoolBytes;
	IOLock  *fPoolLock;
	void     poolPut(SweetMaliBO *bo);
	SweetMaliBO *poolTake(uint64_t size, bool exec, SweetSurface *surface);
	void     poolReap(SweetMaliBO **drop, uint32_t *ndrop, bool all);
public:
	bool initWithTask(task_t owningTask, void *securityID, UInt32 type) APPLE_KEXT_OVERRIDE;
	IOReturn clientClose(void) APPLE_KEXT_OVERRIDE;
	void free(void) APPLE_KEXT_OVERRIDE;
	IOReturn externalMethod(uint32_t selector, IOExternalMethodArguments *args,
	    IOExternalMethodDispatch *dispatch, OSObject *target, void *reference) APPLE_KEXT_OVERRIDE;
	IOExternalTrap *getTargetAndTrapForIndex(IOService **targetP, UInt32 index) APPLE_KEXT_OVERRIDE;
	IOReturn clientMemoryForType(UInt32 type, IOOptionBits *options, IOMemoryDescriptor **memory) APPLE_KEXT_OVERRIDE;
	IOReturn trapSubmit(void *jc, void *req, void *out, void *disp, void *, void *);
	IOReturn trapWait(void *seq, void *block, void *, void *, void *, void *);
	IOReturn trapFree(void *handle, void *, void *, void *, void *, void *);
	IOReturn trapHello(void *, void *, void *, void *, void *, void *);
	IOReturn trapFrame(void *ticket, void *stage, void *, void *, void *, void *);
};

OSDefineMetaClassAndStructors(SweetMaliUserClient, IOUserClient);

bool
SweetMaliUserClient::initWithTask(task_t owningTask, void *securityID, UInt32 type)
{
	if (!IOUserClient::initWithTask(owningTask, securityID, type)) {
		return false;
	}
	fTask = owningTask;
	fBOs = OSArray::withCapacity(64);
	fPoolN = 0;
	fPoolBytes = 0;
	fPoolLock = IOLockAlloc();
	if (g_pool_on < 0) {
		int v = 1;
		PE_parse_boot_argn("sweetmali_pool", &v, sizeof(v));
		g_pool_on = v;
		IOLog("SWEET MALI: bo pool %s\n", v ? "on" : "off (sweetmali_pool=0)");
	}
	return fBOs != NULL && fPoolLock != NULL;
}

/* Pool lock held. Moves entries to drop[] (released by the caller, unlocked). */
void
SweetMaliUserClient::poolReap(SweetMaliBO **drop, uint32_t *ndrop, bool all)
{
	uint64_t now = mach_absolute_time();
	uint32_t j = 0;
	bool low = (uint64_t)vm_page_free_count * 16384ull < MALI_LOW_FREE;
	uint64_t max_age = low ? MALI_POOL_LOW_AGE_NS : MALI_POOL_AGE_NS;
	uint64_t max_bytes = low ? MALI_POOL_LOW_BYTES : MALI_POOL_BYTES;
	for (uint32_t i = 0; i < fPoolN; i++) {
		PoolEnt e = fPool[i];
		uint64_t age = 0;
		absolutetime_to_nanoseconds(now - e.at, &age);
		bool over = e.bo->owned && fPoolBytes > max_bytes;
		if (all || ((age > max_age || over) && mali_queue_wait(e.seq, true))) {
			if (!all) {
				if (age > max_age) {
					g_pd_age++;
				} else {
					g_pd_bytes++;
				}
			}
			if (e.bo->owned) {
				fPoolBytes -= e.bo->size;
			}
			if (!all) {
				e.bo->idleSeq = e.seq;          /* free() needs no queue drain */
			}
			drop[(*ndrop)++] = e.bo;
		} else {
			fPool[j++] = e;
		}
	}
	fPoolN = j;
}

void
SweetMaliUserClient::poolPut(SweetMaliBO *bo)
{
	SweetMaliBO *drop[MALI_POOL_N + 1];
	uint32_t nd = 0;
	IOLockLock(fPoolLock);
	poolReap(drop, &nd, false);
	if (fPoolN >= MALI_POOL_N) {
		g_pd_full++;
		drop[nd++] = fPool[0].bo;               /* oldest; free() drains the queue if needed */
		if (fPool[0].bo->owned) {
			fPoolBytes -= fPool[0].bo->size;
		}
		memmove(&fPool[0], &fPool[1], (fPoolN - 1) * sizeof(fPool[0]));
		fPoolN--;
	}
	fPool[fPoolN].bo = bo;
	fPool[fPoolN].seq = mali_queue_last();
	fPool[fPoolN].at = mach_absolute_time();
	fPoolN++;
	if (bo->owned) {
		fPoolBytes += bo->size;
	}
	IOLockUnlock(fPoolLock);
	for (uint32_t i = 0; i < nd; i++) {
		bo_release_later(drop[i]);
	}
}

/* An idle pooled bo: owned of size/exec (surface NULL), or an import of surface. +1 or NULL. */
SweetMaliBO *
SweetMaliUserClient::poolTake(uint64_t size, bool exec, SweetSurface *surface)
{
	SweetMaliBO *drop[MALI_POOL_N + 1];
	uint32_t nd = 0;
	SweetMaliBO *got = NULL;
	/* round 115: or the next size step up (ordinary bos), when no exact one is idle */
	uint64_t up = surface == NULL && !exec && g_class_on > 0 ? bo_class(size + 16384) : 0;
	int alt = -1;
	bool busy = false;
	IOLockLock(fPoolLock);
	for (uint32_t i = fPoolN; i-- > 0;) {           /* newest first */
		SweetMaliBO *bo = fPool[i].bo;
		bool match = surface != NULL ? (bo->surface == surface && !bo->owned) :
		    (bo->owned && bo->size == size && bo->exec == exec);
		bool near = up != 0 && bo->owned && !bo->exec && bo->size == up;
		if (!match && !near) {
			continue;
		}
		if (!mali_queue_wait(fPool[i].seq, true)) {
			busy = true;
			continue;
		}
		if (near) {
			if (alt < 0) {
				alt = (int)i;
			}
			continue;
		}
		alt = (int)i;
		up = 0;
		break;
	}
	if (alt >= 0) {
		uint32_t i = (uint32_t)alt;
		got = fPool[i].bo;
		got->idleSeq = 0;
		if (got->owned) {
			fPoolBytes -= got->size;
		}
		if (up != 0) {
			g_pool_up++;
		}
		memmove(&fPool[i], &fPool[i + 1], (fPoolN - i - 1) * sizeof(fPool[0]));
		fPoolN--;
	} else if (surface == NULL) {
		if (busy) {
			g_pm_busy++;
		} else {
			g_pm_none++;
		}
	}
	poolReap(drop, &nd, false);
	IOLockUnlock(fPoolLock);
	for (uint32_t i = 0; i < nd; i++) {
		bo_release_later(drop[i]);
	}
	return got;
}

IOReturn
SweetMaliUserClient::clientClose(void)
{
	mali_ticket_close(this);        /* round 159 */
	if (fBOs != NULL) {
		fBOs->flushCollection();
	}
	if (fPoolLock != NULL) {
		SweetMaliBO *drop[MALI_POOL_N + 1];
		uint32_t nd = 0;
		IOLockLock(fPoolLock);
		poolReap(drop, &nd, true);
		IOLockUnlock(fPoolLock);
		for (uint32_t i = 0; i < nd; i++) {
			drop[i]->release();
		}
	}
	terminate();
	return kIOReturnSuccess;
}

void
SweetMaliUserClient::free(void)
{
	OSSafeReleaseNULL(fBOs);
	if (fPoolLock != NULL) {
		IOLockFree(fPoolLock);
		fPoolLock = NULL;
	}
	IOUserClient::free();
}

IOReturn
SweetMaliUserClient::boReply(SweetMaliBO *bo, IOExternalMethodArguments *args, uint32_t how)
{
	if (bo == NULL) {
		return kIOReturnNoMemory;
	}
	{
		/* round 116: note where the bo came from (failed jobs name it) */
		uint32_t i = (uint32_t)OSIncrementAtomic(&g_bon_next) % BON_N;
		g_bon[i].size = 0;
		g_bon[i].va = bo->gpuVA;
		g_bon[i].at = mach_absolute_time();
		g_bon[i].how = how == BON_FRESH && bo->spare ? BON_SPARE : how;
		g_bon[i].size = bo->size;
	}
	/* handle = slot + 1; reuse freed slots (OSArray holds the BO) */
	unsigned slot = fBOs->getCount();
	for (unsigned i = 0; i < fBOs->getCount(); i++) {
		if (OSDynamicCast(SweetMaliBO, fBOs->getObject(i)) == NULL) {
			slot = i;
			break;
		}
	}
	if (slot < fBOs->getCount()) {
		fBOs->replaceObject(slot, bo);
	} else {
		fBOs->setObject(bo);
	}
	bo->release();
	if (args->scalarOutputCount < 4) {
		return kIOReturnBadArgument;
	}
	args->scalarOutput[0] = slot + 1;
	args->scalarOutput[1] = bo->gpuVA;
	args->scalarOutput[2] = bo->userMap ? bo->userMap->getAddress() : 0;
	args->scalarOutput[3] = bo->size;
	return kIOReturnSuccess;
}

/*
 * A510F (round 108): calls by selector, count and time, logged every 10 s
 * ("SWEET MALI calls:") while the GPU is in use: which kernel calls a
 * backboardd frame spends its time in. sweetmali_calls=0 off.
 */
#define MALI_NSEL 24
static uint32_t g_call_n[MALI_NSEL];
static uint64_t g_call_abs[MALI_NSEL], g_call_max[MALI_NSEL], g_call_logged_at;
static int g_call_log = -1;

/*
 * Round 116: one kernel call (selector, or trap n as 20 + n) of t0..t1 counted;
 * every 10 s the calls line and the BO / pool / slow frame lines.
 */
static void
call_account(uint32_t selector, uint64_t t0, uint64_t t1)
{
	uint64_t dt = t1 - t0;
	uint32_t i = selector < MALI_NSEL ? selector : 0;
	{
		int b = (selector == 10) ? FR_NEW : (selector == 11 || selector == 22) ? FR_FREE : selector == 12 ? FR_IMP :
		    (selector == 13 || selector == 17 || selector == 20) ? FR_SUB : (selector == 18 || selector == 21) ? FR_WAIT : FR_OTHER;
		g_fr[b] += dt;
	}
	OSIncrementAtomic((volatile SInt32 *)&g_call_n[i]);
	OSAddAtomic64((SInt64)dt, (volatile SInt64 *)&g_call_abs[i]);
	if (dt > g_call_max[i]) {
		g_call_max[i] = dt;
	}
	uint64_t since = 0;
	absolutetime_to_nanoseconds(t1 - g_call_logged_at, &since);
	if (since >= 10ull * NSEC_PER_SEC) {
		g_call_logged_at = t1;
		char line[400];
		int len = snprintf(line, sizeof(line), "SWEET MALI calls/10 s (sel n total-ms max-us):");
		for (uint32_t k = 0; k < MALI_NSEL && len > 0 && len < (int)sizeof(line); k++) {
			uint32_t n = g_call_n[k];
			if (n == 0) {
				continue;
			}
			uint64_t tot = 0, mx = 0;
			absolutetime_to_nanoseconds(g_call_abs[k], &tot);
			absolutetime_to_nanoseconds(g_call_max[k], &mx);
			len += snprintf(line + len, sizeof(line) - len, " %u:%u %llu %llu", k, n, tot / 1000000, mx / 1000);
			g_call_n[k] = 0;
			g_call_abs[k] = 0;
			g_call_max[k] = 0;
		}
		IOLog("%s | pool new %u/%u import %u/%u\n", line, g_pool_hit, g_pool_hit + g_pool_miss, g_imp_hit, g_imp_hit + g_imp_miss);
		g_pool_hit = g_pool_miss = g_imp_hit = g_imp_miss = 0;
		/* round 114: where fresh BO_NEW time goes, and the sizes that missed */
		uint64_t a = 0, z = 0, f = 0, lw = 0, gm = 0, um = 0;
		absolutetime_to_nanoseconds(g_bn.alloc, &a);
		absolutetime_to_nanoseconds(g_bn.zero, &z);
		absolutetime_to_nanoseconds(g_bn.flush, &f);
		absolutetime_to_nanoseconds(g_bn.lockw, &lw);
		absolutetime_to_nanoseconds(g_bn.gpumap, &gm);
		absolutetime_to_nanoseconds(g_bn.usermap, &um);
		char sizes[160];
		sizes[0] = 0;
		if (g_spare_lock != NULL) {
			IOLockLock(g_spare_lock);
			uint64_t now = mach_absolute_time();
			for (uint32_t i = 0, shown = 0; i < SPARE_MISS_N && shown < 8; i++) {
				uint64_t sz = g_miss[i].size;
				bool dup = false;
				for (uint32_t k = 0; k < i; k++) {
					dup |= g_miss[k].size == sz;
				}
				uint64_t ns = 0;
				absolutetime_to_nanoseconds(now - g_miss[i].at, &ns);
				if (sz == 0 || dup || ns > 10ull * NSEC_PER_SEC) {
					continue;
				}
				uint32_t c = 0;
				for (uint32_t k = 0; k < SPARE_MISS_N; k++) {
					c += g_miss[k].size == sz;
				}
				char one[24];
				snprintf(one, sizeof(one), " %lluK:%u", sz >> 10, c);
				strlcat(sizes, one, sizeof(sizes));
				shown++;
			}
			IOLockUnlock(g_spare_lock);
		}
		IOLog("SWEET MALI BO_NEW/10 s: %u (spare %u), ms: alloc %llu zero %llu flush %llu, mmu lock wait %llu, gpu map %llu, task map %llu | spares %u = %llu KB | missed:%s\n",
		    g_bn.n, g_bn.spare_hit, a / 1000000, z / 1000000, f / 1000000, lw / 1000000, gm / 1000000, um / 1000000,
		    g_spare_n, g_spare_bytes >> 10, sizes);
		bzero(&g_bn, sizeof(g_bn));
		/* round 115: pool misses/drops, frees moved to the spare thread, slow frames */
		IOLog("SWEET MALI pool/10 s: hits a step up %u, misses: none %u busy %u, drops: age %u bytes %u full %u | "
		    "frees later %u (inline, list full %u), %u waiting | free RAM %llu MB\n",
		    g_pool_up, g_pm_none, g_pm_busy, g_pd_age, g_pd_bytes, g_pd_full, g_defer_total, g_defer_inline,
		    g_defer_n, (uint64_t)vm_page_free_count * 16384ull >> 20);
		g_pool_up = g_pm_none = g_pm_busy = g_pd_age = g_pd_bytes = g_pd_full = 0;
		g_defer_total = g_defer_inline = 0;
		if (g_slow_lock != NULL) {
			MaliSlow sl[10];
			uint32_t n, seen;
			IOSimpleLockLock(g_slow_lock);
			n = g_slow_n;
			seen = g_slow_seen;
			memcpy(sl, g_slow, sizeof(sl));
			g_slow_n = g_slow_seen = 0;
			IOSimpleLockUnlock(g_slow_lock);
			for (uint32_t k = 0; k < n; k++) {      /* worst first */
				uint32_t w = k;
				for (uint32_t q = k + 1; q < n; q++) {
					if (sl[q].gap_ms > sl[w].gap_ms) {
						w = q;
					}
				}
				MaliSlow t = sl[k];
				sl[k] = sl[w];
				sl[w] = t;
			}
			for (uint32_t k = 0; k < n; k++) {
				IOLog("SWEET MALI slow frame %u/%u: %u ms | calls ms: new %u (%u) free %u import %u submit %u wait %u other %u | "
				    "GPU %u ms in %u jobs, queued %u ms\n",
				    k + 1, seen, sl[k].gap_ms, sl[k].ms[FR_NEW], sl[k].newn, sl[k].ms[FR_FREE], sl[k].ms[FR_IMP],
				    sl[k].ms[FR_SUB], sl[k].ms[FR_WAIT], sl[k].ms[FR_OTHER], sl[k].ms[FR_GPU], sl[k].jobs,
				    sl[k].ms[FR_QWAIT]);
			}
		}
	}
}

static bool
call_log_on(void)
{
	if (g_call_log < 0) {
		int v = 1;
		PE_parse_boot_argn("sweetmali_calls", &v, sizeof(v));
		g_call_log = v;
	}
	return g_call_log != 0;
}

IOReturn
SweetMaliUserClient::externalMethod(uint32_t selector, IOExternalMethodArguments *args,
    IOExternalMethodDispatch *, OSObject *, void *)
{
	if (!call_log_on()) {
		return dispatchMethod(selector, args);
	}
	uint64_t t0 = mach_absolute_time();
	IOReturn ret = dispatchMethod(selector, args);
	call_account(selector, t0, mach_absolute_time());
	return ret;
}

/*
 * Round 116: IOConnectTrapN entry points (no Mach message: the trap finds the
 * user client by its port name and calls straight in). Same work as
 * selectors 17, 18 and 11.
 */
static IOExternalTrap sweet_mali_traps[] = {
	{ NULL, (IOTrap) & SweetMaliUserClient::trapSubmit },
	{ NULL, (IOTrap) & SweetMaliUserClient::trapWait },
	{ NULL, (IOTrap) & SweetMaliUserClient::trapFree },
	{ NULL, (IOTrap) & SweetMaliUserClient::trapHello },
	{ NULL, (IOTrap) & SweetMaliUserClient::trapFrame },
};

IOExternalTrap *
SweetMaliUserClient::getTargetAndTrapForIndex(IOService **targetP, UInt32 index)
{
	if (index >= sizeof(sweet_mali_traps) / sizeof(sweet_mali_traps[0]) || !g_ready) {
		return NULL;
	}
	*targetP = this;
	return &sweet_mali_traps[index];
}

/* trap 0: (jc, requirements, user u64[2] <- [seq, failed jobs so far], display surface id or 0) */
IOReturn
SweetMaliUserClient::trapSubmit(void *jc, void *req, void *out, void *disp, void *, void *)
{
	uint64_t t0 = mach_absolute_time();
	__asm__ volatile ("dsb sy" : : : "memory");     /* as sel 17: drain this CPU's write-combined writes */
	uint64_t seq = mali_queue_submit((uint64_t)jc, (uint32_t)(uintptr_t)req, (uint64_t)(uintptr_t)disp);
	if (seq == 0) {
		return kIOReturnUnsupported;
	}
	uint64_t o[2] = { seq, g_q_failed_total };
	IOReturn ret = copyout(o, (user_addr_t)(uintptr_t)out, sizeof(o)) == 0 ? kIOReturnSuccess : kIOReturnBadArgument;
	if (call_log_on()) {
		call_account(20, t0, mach_absolute_time());
	}
	return ret;
}

/* trap 1: (seq, block) -> success when that job is done */
IOReturn
SweetMaliUserClient::trapWait(void *seq, void *block, void *, void *, void *, void *)
{
	uint64_t t0 = mach_absolute_time();
	bool done = mali_queue_wait((uint64_t)seq, block == NULL);
	if (call_log_on()) {
		call_account(21, t0, mach_absolute_time());
	}
	return done ? kIOReturnSuccess : kIOReturnTimeout;
}

/* trap 2: (handle) */
IOReturn
SweetMaliUserClient::trapFree(void *handle, void *, void *, void *, void *, void *)
{
	uint64_t t0 = mach_absolute_time();
	uint64_t in[1] = { (uint64_t)handle };
	IOExternalMethodArguments a;
	bzero(&a, sizeof(a));
	a.scalarInput = in;
	a.scalarInputCount = 1;
	IOReturn ret = dispatchMethod(11, &a);
	if (call_log_on()) {
		call_account(22, t0, mach_absolute_time());
	}
	return ret;
}

/* trap 3: () -> success: this kernel has the traps and the shared page */
IOReturn
SweetMaliUserClient::trapHello(void *, void *, void *, void *, void *, void *)
{
	return g_shared != NULL ? kIOReturnSuccess : kIOReturnUnsupported;
}

/* trap 4: (ticket, stage), round 159: see mali_ticket */
IOReturn
SweetMaliUserClient::trapFrame(void *ticket, void *stage, void *, void *, void *, void *)
{
	return mali_ticket(this, fTask, (uint64_t)ticket, (uint32_t)(uintptr_t)stage) ? kIOReturnSuccess : kIOReturnUnsupported;
}

/* type 0: the read-only MaliShared page (job queue sequence numbers) */
IOReturn
SweetMaliUserClient::clientMemoryForType(UInt32 type, IOOptionBits *options, IOMemoryDescriptor **memory)
{
	if (type != 0 || g_shared_md == NULL) {
		return kIOReturnBadArgument;
	}
	g_shared_md->retain();
	*memory = g_shared_md;
	*options = kIOMapReadOnly;
	return kIOReturnSuccess;
}

IOReturn
SweetMaliUserClient::dispatchMethod(uint32_t selector, IOExternalMethodArguments *args)
{
	if (!g_ready) {
		return kIOReturnNotReady;
	}
	const uint64_t *in = args->scalarInput;
	uint32_t nin = args->scalarInputCount;
	switch (selector) {
	case 10:                                        /* BO_NEW */
		if (nin < 2) {
			return kIOReturnBadArgument;
		}
		if (in[0] == 0 || in[0] > (256ull << 20)) {
			return kIOReturnBadArgument;
		}
		{
			bool exec = (in[1] & 1) == 0;           /* 1: PANFROST_BO_NOEXEC */
			uint64_t sz = exec ? (in[0] + 16383) & ~16383ull : bo_class(in[0]);
			g_fr_newn++;
			if (g_pool_on > 0) {
				uint32_t up0 = g_pool_up;
				SweetMaliBO *bo = poolTake(sz, exec, NULL);
				if (bo != NULL) {
					g_pool_hit++;
					return boReply(bo, args, g_pool_up != up0 ? BON_POOL_UP : BON_POOL);
				}
				g_pool_miss++;
			}
			return boReply(bo_new(sz, fTask, exec), args, BON_FRESH);
		}
	case 11: {                                      /* BO_FREE */
		if (nin < 1 || in[0] == 0 || in[0] > fBOs->getCount()) {
			return kIOReturnBadArgument;
		}
		SweetMaliBO *old = g_pool_on > 0 ? OSDynamicCast(SweetMaliBO, fBOs->getObject((unsigned)in[0] - 1)) : NULL;
		if (old != NULL) {
			old->retain();
		}
		/* a non-BO placeholder keeps the other handles stable; boReply reuses it */
		OSNumber *empty = OSNumber::withNumber((unsigned long long)0, 32);
		fBOs->replaceObject((unsigned)in[0] - 1, empty);
		OSSafeReleaseNULL(empty);
		if (old != NULL) {
			poolPut(old);                   /* takes the reference */
		}
		return kIOReturnSuccess;
	}
	case 12: {                                      /* IMPORT IOSurface */
		if (nin < 1) {
			return kIOReturnBadArgument;
		}
		SweetSurface *s = sweet_surface_copy((uint32_t)in[0]);
		if (s == NULL || s->memory == NULL) {
			OSSafeReleaseNULL(s);
			return kIOReturnNotFound;
		}
		if (g_pool_on > 0) {
			SweetMaliBO *pooled = poolTake(0, false, s);
			if (pooled != NULL) {
				g_imp_hit++;
				s->release();           /* the pooled bo holds the surface */
				return boReply(pooled, args, BON_IMPORT_POOL);
			}
			g_imp_miss++;
		}
		SweetMaliBO *bo = bo_make(s->memory, s->memory->getLength(), fTask,
		    (s->wrapped || s->display) ? kIOMapDefaultCache : kIOMapWriteCombineCache, false);
		if (bo != NULL) {
			bo->surface = s;
			s->gpuImported = 1;      /* CPU locks of it wait for the GPU (round 60) */
		} else {
			s->release();
		}
		return boReply(bo, args, BON_IMPORT);
	}
	case 19: {                                      /* SURF_NATIVE (round 64) */
		/*
		 * sweetgl asks to draw a surface at panel size: only CoreAnimation's
		 * display surfaces (backboardd, full iPhone 8 Plus size). Out: 1 if the
		 * surface is now drawn and shown at 1080x1920, else 0. Boot-arg
		 * sweetfb_native=0: always 0.
		 */
		static int allow = -1;
		if (allow < 0) {
			int v = 1;
			PE_parse_boot_argn("sweetfb_native", &v, sizeof(v));
			allow = v != 0;
		}
		if (nin < 1 || args->scalarOutputCount < 1) {
			return kIOReturnBadArgument;
		}
		SweetSurface *s = sweet_surface_copy((uint32_t)in[0]);
		bool ok = allow && s != NULL && s->display && s->width == 1242 && s->height == 2208 &&
		    s->bytesPerRow >= 1080 * 4;
		if (ok) {
			s->nativeFit = 1;
		}
		OSSafeReleaseNULL(s);
		args->scalarOutput[0] = ok ? 1 : 0;
		args->scalarOutputCount = 1;
		return kIOReturnSuccess;
	}
	case 13: {                                      /* SUBMIT */
		if (nin < 2 || args->scalarOutputCount < 2) {
			return kIOReturnBadArgument;
		}
		uint32_t status = 0;
		uint64_t us = 0;
		mali_queue_idle();                      /* after everything queued before it */
		IOLockLock(g_lock);
		IOReturn r = gpu_run(in[0], (uint32_t)in[1], &status, &us);
		IOLockUnlock(g_lock);
		args->scalarOutput[0] = status;
		args->scalarOutput[1] = us;
		return r;
	}
	case 17: {                                      /* SUBMIT_ASYNC: in [jc, req] out [seq] */
		if (nin < 2 || args->scalarOutputCount < 1) {
			return kIOReturnBadArgument;
		}
		/*
		 * Mesa wrote the job descriptors through write-combined mappings on
		 * this CPU; the worker's dsb runs on another one and does not drain
		 * them (DATA_INVALID_FAULT 0x58 on fresh jobs). Drain here.
		 */
		__asm__ volatile ("dsb sy" : : : "memory");
		uint64_t seq = mali_queue_submit(in[0], (uint32_t)in[1], nin >= 3 ? in[2] : 0);
		if (seq == 0) {
			return kIOReturnUnsupported;
		}
		args->scalarOutput[0] = seq;
		if (args->scalarOutputCount >= 2) {
			args->scalarOutput[1] = g_q_failed_total;   /* the caller logs its last draws when this grows */
		}
		return kIOReturnSuccess;
	}
	case 18: {                                      /* WAIT_SEQ: in [seq, block] out [done] */
		if (nin < 2 || args->scalarOutputCount < 1) {
			return kIOReturnBadArgument;
		}
		bool done = mali_queue_wait(in[0], in[1] == 0);
		args->scalarOutput[0] = done;
		return done ? kIOReturnSuccess : kIOReturnTimeout;
	}
	case 14:                                        /* WAIT: submits are synchronous */
		return kIOReturnSuccess;
	case 15: {                                      /* GET_PARAM */
		if (nin < 1 || args->scalarOutputCount < 1) {
			return kIOReturnBadArgument;
		}
		uint64_t p = in[0], v = 0;
		uint32_t id = rd(g_gpu, GPU_ID);
		if (p == 0) {
			v = id >> 16;
		} else if (p == 1) {
			v = id & 0xffff;
		} else if (p == 5) {                    /* STACK_PRESENT: not on Midgard */
			v = 0;
		} else if (p == 17) {                   /* COHERENCY_FEATURES: not on Midgard (panfrost: ACE-Lite) */
			v = 1;
		} else if (p < sizeof(mali_param_reg) / sizeof(mali_param_reg[0])) {
			v = rd(g_gpu, mali_param_reg[p]);
		} else if (p == 38) {                   /* NR_CORE_GROUPS */
			v = 1;
		}
		args->scalarOutput[0] = v;
		return kIOReturnSuccess;
	}
	case 16: {                                      /* LOG: one line from sweetgl to the kernel log */
		if (args->structureInput == NULL || args->structureInputSize == 0) {
			return kIOReturnBadArgument;
		}
		char line[240], name[32];
		size_t n = args->structureInputSize < sizeof(line) - 1 ? args->structureInputSize : sizeof(line) - 1;
		memcpy(line, args->structureInput, n);
		line[n] = '\0';
		while (n > 0 && (line[n - 1] == '\n' || line[n - 1] == '\0')) {
			line[--n] = '\0';
		}
		proc_selfname(name, sizeof(name));
		IOLog("SWEETGL %s: %s\n", name, line);
		return kIOReturnSuccess;
	}
	default:
		return kIOReturnUnsupported;
	}
}

class SweetMali : public IOService {
	OSDeclareDefaultStructors(SweetMali);
public:
	IOReturn newUserClient(task_t owningTask, void *securityID, UInt32 type, IOUserClient **handler) APPLE_KEXT_OVERRIDE;
};

OSDefineMetaClassAndStructors(SweetMali, IOService);

IOReturn
SweetMali::newUserClient(task_t owningTask, void *securityID, UInt32 type, IOUserClient **handler)
{
	SweetMaliUserClient *uc = OSTypeAlloc(SweetMaliUserClient);
	if (uc == NULL) {
		return kIOReturnNoMemory;
	}
	if (!uc->initWithTask(owningTask, securityID, type) || !uc->attach(this)) {
		uc->release();
		return kIOReturnError;
	}
	if (!uc->start(this)) {
		uc->detach(this);
		uc->release();
		return kIOReturnError;
	}
	*handler = uc;
	return kIOReturnSuccess;
}

static bool
mali_init(void)
{
	g_gpu = ml_io_map(MALI_PA, 0x5000);
	g_pmu = ml_io_map(PMU_PD_PA, 0x1000);
	g_g3d = ml_io_map(CMU_G3D_PA, 0x1000);
	g_top = ml_io_map(CMU_TOP_PA, 0x1000);
	g_lock = IOLockAlloc();
	g_mmu = IOLockAlloc();
	if (!g_gpu || !g_pmu || !g_g3d || !g_top || !g_lock || !g_mmu) {
		return false;
	}
	if (!gpu_power_clock()) {
		IOLog("SWEET MALI: no GPU power/clock (pd st 0x%x mux stat 0x%x)\n", rd(g_pmu, 0x64), rd(g_g3d, 0x408));
		return false;
	}
	g_shader = rd(g_gpu, SHADER_PRESENT);
	g_tiler = rd(g_gpu, TILER_PRESENT);
	g_l2 = rd(g_gpu, L2_PRESENT);
	g_l0 = table_alloc(&g_l0_pa);
	if (g_l0 == NULL) {
		return false;
	}
	bool ok = gpu_reset();
	IOLog("SWEET MALI: Mali GPU_ID 0x%08x shader 0x%x tiler 0x%x l2 0x%x, reset+power %d, AS0 table 0x%llx\n",
	    rd(g_gpu, GPU_ID), g_shader, g_tiler, g_l2, ok, g_l0_pa);
	return ok;
}

void
sweet_mali_publish(IOService *provider)
{
	uint32_t on = 1;
	PE_parse_boot_argn("sweetmali", &on, sizeof(on));
	if (!on) {
		IOLog("SWEET MALI: off (sweetmali=0)\n");
		return;
	}
	if (!mali_init()) {
		IOLog("SWEET MALI: init failed, no GPU service\n");
		return;
	}
	/* round 116: the page sweetgl reads the queue's progress from (clientMemoryForType 0) */
	g_shared_md = IOBufferMemoryDescriptor::withOptions(kIODirectionInOut | kIOMemoryKernelUserShared, 16384, 16384);
	if (g_shared_md != NULL) {
		MaliShared *sh = (MaliShared *)g_shared_md->getBytesNoCopy();
		bzero(sh, 16384);
		sh->magic = MALI_SHARED_MAGIC;
		sh->version = 2;                        /* round 123: job_us */
		g_shared = sh;
	}
	IOLog("SWEET MALI: traps + shared queue page %s\n", g_shared != NULL ? "on" : "FAILED (selectors only)");
	g_ready = true;
	mali_selftest();
	mali_draw_test();
	mali_queue_start();
	spare_start();                  /* round 114 */
	SweetMali *m = OSTypeAlloc(SweetMali);
	if (m != NULL && m->init() && m->attach(provider)) {
		m->registerService();
		IOLog("SWEET MALI: SweetMali published\n");
	}
	OSSafeReleaseNULL(m);
}

/*
 * A510F Wi-Fi (bsd/dev/a510f_wifi.c): what iOS's configd looks for in
 * IOKit to adopt a network interface (SCNetworkInterface: an
 * IONetworkInterface with BSD Name, IOInterfaceType/Unit/NamePrefix,
 * IOBuiltin, under an IOEthernetController with IOMACAddress and link
 * status). IONetworkingFamily is not built here: these are named stand-ins
 * with the same properties; the data path is the BSD ifnet en0.
 */
class IONetworkController : public IOService {
	OSDeclareDefaultStructors(IONetworkController);
};
OSDefineMetaClassAndStructors(IONetworkController, IOService);

class IOEthernetController : public IONetworkController {
	OSDeclareDefaultStructors(IOEthernetController);
};
OSDefineMetaClassAndStructors(IOEthernetController, IONetworkController);

class IONetworkInterface : public IOService {
	OSDeclareDefaultStructors(IONetworkInterface);
};
OSDefineMetaClassAndStructors(IONetworkInterface, IOService);

class IOEthernetInterface : public IONetworkInterface {
	OSDeclareDefaultStructors(IOEthernetInterface);
};
OSDefineMetaClassAndStructors(IOEthernetInterface, IONetworkInterface);

/*
 * IONetworkStack: configd's InterfaceNamer waits for it (round 83:
 * IOServiceFirstMatch IONetworkStack -> never) before it handles network
 * interfaces, and registers/names them through its user client
 * (IOConnectSetCFProperties). en0 is named already: accept and log.
 */
class IONetworkStackUserClient : public IOUserClient {
	OSDeclareDefaultStructors(IONetworkStackUserClient);
public:
	IOReturn setProperties(OSObject *properties) APPLE_KEXT_OVERRIDE;
	IOReturn clientClose(void) APPLE_KEXT_OVERRIDE;
};
OSDefineMetaClassAndStructors(IONetworkStackUserClient, IOUserClient);

IOReturn
IONetworkStackUserClient::setProperties(OSObject *properties)
{
	OSSerialize *ser = OSSerialize::withCapacity(256);
	if (ser != NULL && properties != NULL && properties->serialize(ser)) {
		IOLog("A510F WIFI: IONetworkStack command %.300s\n", ser->text());
	}
	OSSafeReleaseNULL(ser);
	return kIOReturnSuccess;
}

IOReturn
IONetworkStackUserClient::clientClose(void)
{
	terminate();
	return kIOReturnSuccess;
}

class IONetworkStack : public IOService {
	OSDeclareDefaultStructors(IONetworkStack);
public:
	IOReturn newUserClient(task_t owningTask, void *securityID, UInt32 type, IOUserClient **handler) APPLE_KEXT_OVERRIDE;
};
OSDefineMetaClassAndStructors(IONetworkStack, IOService);

IOReturn
IONetworkStack::newUserClient(task_t owningTask, void *securityID, UInt32 type, IOUserClient **handler)
{
	IONetworkStackUserClient *c = OSTypeAlloc(IONetworkStackUserClient);
	if (c == NULL || !c->initWithTask(owningTask, securityID, type) || !c->attach(this) || !c->start(this)) {
		if (c != NULL) {
			c->detach(this);
		}
		OSSafeReleaseNULL(c);
		return kIOReturnNoMemory;
	}
	char name[32];
	proc_selfname(name, sizeof(name));
	IOLog("A510F WIFI: IONetworkStack opened by %s (type %u)\n", name, (unsigned)type);
	*handler = c;
	return kIOReturnSuccess;
}

extern "C" void a510f_net_publish(const uint8_t *mac, const char *bsd_name, uint32_t unit);

void
a510f_net_publish(const uint8_t *mac, const char *bsd_name, uint32_t unit)
{
	IOService *res = IOService::getResourceService();
	{
		IONetworkStack *st = OSTypeAlloc(IONetworkStack);
		if (st != NULL && res != NULL && st->init() && st->attach(res)) {
			st->registerService();
			IOLog("A510F WIFI: IONetworkStack published\n");
		}
		OSSafeReleaseNULL(st);
	}
	IOEthernetController *c = OSTypeAlloc(IOEthernetController);
	IOEthernetInterface *i = OSTypeAlloc(IOEthernetInterface);
	OSData *macd = OSData::withBytes(mac, 6);
	if (res == NULL || c == NULL || i == NULL || macd == NULL || !c->init() || !i->init()) {
		IOLog("A510F WIFI: IOKit network objects failed\n");
		OSSafeReleaseNULL(c);
		OSSafeReleaseNULL(i);
		OSSafeReleaseNULL(macd);
		return;
	}
	c->setProperty("IOMACAddress", macd);
	c->setProperty("IOLinkStatus", 3ULL, 32);              /* valid | active */
	c->setProperty("IOLinkSpeed", 72000000ULL, 64);
	c->setProperty("IOMaxPacketSize", 1514ULL, 32);
	c->setProperty("IOMinPacketSize", 64ULL, 32);
	c->setProperty("IOVendor", "Broadcom");
	c->setProperty("IOModel", "BCM43454 (A510F Wi-Fi)");
	c->setProperty("IOBuiltin", kOSBooleanTrue);
	i->setProperty("BSD Name", bsd_name);
	i->setProperty("IOInterfaceName", bsd_name);
	i->setProperty("IOInterfaceNamePrefix", "en");
	i->setProperty("IOInterfaceType", 6ULL, 32);            /* IFT_ETHER */
	i->setProperty("IOInterfaceUnit", (unsigned long long)unit, 32);
	i->setProperty("IOMaxTransferUnit", 1500ULL, 32);
	i->setProperty("IOMediaAddressLength", 6ULL, 32);
	i->setProperty("IOMediaHeaderLength", 14ULL, 32);
	i->setProperty("IOMACAddress", macd);
	i->setProperty("IOBuiltin", kOSBooleanTrue);
	i->setProperty("IOPrimaryInterface", kOSBooleanTrue);
	i->setProperty("IOInterfaceState", 3ULL, 32);
	bool ok = c->attach(res);
	c->registerService();
	ok = ok && i->attach(c);
	i->registerService();
	IOLog("A510F WIFI: IOKit IOEthernetController + IOEthernetInterface (%s) published (%d)\n", bsd_name, ok);
	OSSafeReleaseNULL(macd);
	OSSafeReleaseNULL(i);
	OSSafeReleaseNULL(c);
}
#else
void
sweet_mali_publish(IOService *)
{
}
extern "C" void a510f_net_publish(const uint8_t *mac, const char *bsd_name, uint32_t unit);
void
a510f_net_publish(const uint8_t *, const char *, uint32_t)
{
}
extern "C" uint64_t sweet_mali_seq(void);
extern "C" void sweet_mali_wait_seq(uint64_t seq);
extern "C" uint64_t
sweet_mali_seq(void)
{
	return 0;
}
extern "C" void
sweet_mali_wait_seq(uint64_t)
{
}
extern "C" uint64_t sweet_mali_swap_ticket(uint64_t *seq);
extern "C" bool sweet_mali_ticket_seq(uint64_t ticket, uint64_t *seq);
extern "C" uint64_t sweet_mali_ticket_wait(uint64_t ticket);
extern "C" uint64_t
sweet_mali_swap_ticket(uint64_t *seq)
{
	*seq = 0;
	return 0;
}
extern "C" bool
sweet_mali_ticket_seq(uint64_t, uint64_t *seq)
{
	*seq = 0;
	return true;
}
extern "C" uint64_t
sweet_mali_ticket_wait(uint64_t)
{
	return 0;
}
extern "C" void sweet_mali_guard_wake(void);
extern "C" void
sweet_mali_guard_wake(void)
{
}
#endif /* SWEET_GIC_V2 */
#endif /* ARM64_BOARD_CONFIG_SWEET */
