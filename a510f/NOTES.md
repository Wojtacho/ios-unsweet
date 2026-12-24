# SM-A510F port: engineering log

## 2026-11-10: probe run 1 (commit 9217ddc, Actions run 42782171816)

Device: SM-A510F, firmware A510FXXS8CSF3 (Android 7.0), hw_rev 4
(running DT reports `model_info-hw_rev` 3, matched by the 3-7 dt.img entry).

Flashed `a510f-probe-recovery.tar` to RECOVERY with Odin 3.13.3 (Auto Reboot
off). First attempt was lost: Android booted before recovery and the stock
`install-recovery` restored Samsung recovery. Second attempt, going straight
from download mode to recovery (Vol Down+Home+Power, then swap Vol Down for
Vol Up), ran the probe and drew all 13 rows.

Decoded from a photo of the screen:

| Row | Value | Meaning |
|---|---|---|
| 0 alive | `0xFFFFFFFF` | S-Boot runs our arm64 Image; display works |
| 1 EL | `0x00000001` | entered at **EL1** (no EL2 access) |
| 2 PSCI_VERSION | `0xFFFFFFFF` | NOT_SUPPORTED, no fault: PSCI 0.1-style firmware (IDs from DT) |
| 3 CPU_ON | `0x00000000` | SUCCESS with 0xC4000003 |
| 4 2nd core | `0xC0DE0001` | second A53 came up at EL1 and ran our code |
| 5 ID_AA64ISAR0 | `0x00011120` | AES+PMULL, SHA1, SHA2, CRC32; **Atomic = 0 (no LSE)** |
| 6 ID_AA64MMFR0 | `0x00001122` | 40-bit PA, 16-bit ASID; **TGran16 = 0 (no 16 KB pages)**; 4K and 64K OK |
| 7 MIDR | `0x410FD033` | Cortex-A53 r0p3 |
| 8 exceptions | `0x00000000` | none taken |
| 9 load address | `0x40205000` (photo read, low confidence on bits 15:12) | where S-Boot placed the Image |
| 10 DTB | `0x48000000` | x0 at entry |
| 11 framebuffer | `0x67000000` | DECON window 0 buffer left by S-Boot |
| 12 display | win 0, fmt 0 (ARGB8888), TRIGCON `0x0088` | HW (TE) trigger mode; unmasking HWTRIGMASK refreshes the panel |

Observations vs. guesses:
- Observed: 64-bit boot, EL1, SMP bring-up via PSCI CPU_ON, framebuffer
  console via S-Boot's DECON setup. These are enough for an XNU bring-up shim.
- Observed: no LSE atomics, no 16 KB granule. Hardware facts, not fixable.
- Guess: PSCI SYSTEM_OFF is likely unsupported too (PSCI_VERSION is).
  Power-off timing not yet reported.

Power-off: the phone switched itself off ~60 s after the rows appeared, so
the probe ran to the end (PSCI SYSTEM_OFF or the PS_HOLD fallback; not
distinguished).

## 2026-11-10: iOS 16 instruction scan (run 42790485292, commit 776368e)

`a510f-isa-scan` workflow, `a510f/tools/dsc_isa_scan.py`: iPhone X iOS
16.7.16 (20H392) main dyld shared cache from the SystemOS cryptex
(`087-86593-047.dmg`), code sections only, exact encodings.

| | count |
|---|---|
| images scanned | 2647 |
| instructions | 387,147,500 |
| LL/SC exclusives (ARMv8.0 atomics) | 823,085 |
| **LSE atomics** | **990** in 21 images (CAS 346, CASP 15, LD*/SWP 629) |
| FP16 arithmetic | 1530 (1417 in libBNNS, 74 in ActionKit) |
| RDMA (SQRDMLAH/SH) | 50 (33 in ActionKit) |
| LDAPR | 1 |
| DC CVAP | 0 |

LSE by image: libdispatch 697, libsystem_pthread 86, libsystem_platform 81,
ActionKit 73, libsystem_malloc 20, the rest 1-6 each (libsystem_m,
libSparse, MediaToolbox, AudioCodecs, corecrypto, MobileGestalt, dyld, ...).

Reading:
- The compiler baseline for this userland is ARMv8.0: libobjc, libswiftCore,
  Foundation, CoreFoundation, UIKitCore, libc++ and JavaScriptCore have
  **zero** LSE and use LL/SC throughout.
- LSE sits only in the hand-tuned atomics of libdispatch / pthread /
  platform / malloc, which also carry LL/SC paths. Guess (to verify in xnu
  `cpu_capabilities.h` and libplatform): these pick LSE at run time from a
  commpage capability bit the kernel sets from ID_AA64ISAR0. On the A53 that
  bit stays clear and the LL/SC paths run, at no cost.
- Whatever still executes LSE/FP16/RDMA can be trapped (undefined
  instruction) and emulated in the kernel. Only niche code (Shortcuts'
  ActionKit, BNNS neural-net kernels) has more than a handful of sites.
- Conclusion: **atomics are not a blocker.** The 16 KB page granule is now
  the main open problem.

## 2026-11-10: 4 KB pages in xnu-8796 (source study, xnu-8796.141.3)

Finding: **xnu-8796 still carries a 4 KB-page arm64 configuration**, and it
is for a Cortex-A53: `MACHINE_CONFIG=BCM2837` (Raspberry Pi 3).

- `makedefs/MakeInc.def`: `SUPPORTED_ARM64_MACHINE_CONFIGS = BCM2837 T6000
  T8101 T8103 VMAPPLE`; `MACHINE_FLAGS_ARM64_BCM2837 = -DARM64_BOARD_CONFIG_BCM2837`
  (no `-mcpu`, i.e. plain ARMv8.0).
- `pexpert/pexpert/arm64/BCM2837.h` defines `__ARM_ARCH__ 8`,
  `__ARM_VMSA__ 8`, `__ARM64_PMAP_SUBPAGE_L1__ 1`, `NO_MONITOR`, and **no
  `__ARM_16K_PG__`** (H13.h and VMAPPLE.h define it). sweet's patch 0004
  defines it for SWEET.
- Without `__ARM_16K_PG__`: `ARM_PGSHIFT 12` (proc_reg.h) and
  `PAGE_SHIFT_CONST 12` (mach/arm/vm_param.h), so the VM, pmap and user
  `vm_page_size` are all 4 KB. The pmap, TLB and proc_reg code keep full
  `#else` 4 KB branches (4K L0-L3 table geometry).
- Shared cache sliding is page-size independent: `PAGE_SIZE_FOR_SR_SLIDE`
  is 4096 everywhere (vm_shared_region.h), so the iOS 16 cache's slide info
  is usable.

Atomics, confirmed in the kernel source:
- `osfmk/arm/commpage/commpage.c` sets `kHasFeatLSE` (= `kHasARMv81Atomics`)
  only when `ID_AA64ISAR0_EL1.Atomic >= 8.1`; RDM and FP16 bits likewise come
  from the ID registers. On the A53 they stay clear, so libdispatch,
  pthread, platform and malloc take their LL/SC paths.
- The only explicit LSE in the kernel (`casa` in
  `hw_lck_ticket_reserve_orig_allow_invalid`, machine_routines_asm.s) is
  under `#if defined(__ARM_ARCH_8_2__)`. sweet builds with
  `-march=armv8.2-a+crypto`; an A510F config must use `-march=armv8-a+crc+crypto`
  so neither this nor compiler-generated atomics use LSE.

sweet patches that assume 16 KB (from grepping `xnu/patches`):
- 0004 (machine config: defines `__ARM_16K_PG__`): new A510F config instead.
- 0010 (early framebuffer block mapping assumes the 16K bootstrap table
  layout, `+ 2*PGBYTES`, 32 MB L2 block): rewrite for 4K (2 MB L2 blocks).
- 0011 (physmap padding) is written in `ARM_TT_*` terms: should follow.
- Other hits (0028 `DMA_BOUNCE 0x4000`, 0046, 0058, 0060, 0073) are buffer
  or MMIO sizes, not page-size assumptions.

Risks still open (cannot be settled from source):
- iOS 16 userland never shipped on 4 KB-page hardware (the last 4 KB arm64
  iOS was iOS 12 on A7/A8). Code that reads `vm_page_size` adapts; anything
  hard-coding 16 KB will show up only at run time.
- Whether the BCM2837 config still builds cleanly with this toolchain.
  Apple's open-source releases do list it; nothing here shows it booting.

Verdict: 16 KB pages are **not a blocker in principle**. The kernel side is a
supported configuration; the work is a new A510F machine config modelled on
BCM2837 plus porting sweet's SWEET-specific patches to it.

## 2026-11-10: first 4 KB / Cortex-A53 kernel build (a510f-xnu run 42803068442, commit 7a9c842)

Result: `kernel.development.sweet`, 17,203,280 bytes, Mach-O arm64,
sha256 d355129c9203d687...; the Linux `isa-check` job found **no
A53-incompatible instructions** in 2,290,622 instructions (2,271 LL/SC
exclusives; the one LSE-shaped word is the SHA-256 `K256` table in
`__hib_text`, data).

How it is built (`.github/workflows/a510f-xnu.yml`):
- sweet's 77 patches + `a510f/xnu/make-a510f-variant.sh` on the copied 0004:
  no `__ARM_16K_PG__`, `__ARM64_PMAP_SUBPAGE_L1__` instead of
  `__ARM_PAN_AVAILABLE__`, `-mcpu=cortex-a53`. Machine config name stays
  SWEET, so the board code is still sweet's (GICv3, UFS, Goodix...).
- `a510f/xnu/patches/0100`: 4K commpage nesting static_assert skipped on
  macOS-platform builds (the 1GB nesting region is reserved by the VM, as
  the 16K branch documents). The only compile error of the 4 KB build.
- `a510f/xnu/patches/0101`: commpage PFZ FIFO trylocks (user-visible
  OSAtomicFifoEnqueue/Dequeue) use LDAXR/STXR when `__ARM_FEATURE_ATOMICS`
  is off; they were unconditional `casa`.
- `a510f/xnu/patch-dxb-build.sh`: libfirehose_kernel is built by xcodebuild
  outside xnu's makefiles; build only its arm64 slice with
  `-mcpu=cortex-a53`.
- Runner: `macos-15-intel`. macos-14 is retired; arm64 macOS runners
  repeatedly never picked the job up. Xcode 16.0 builds xnu-8796 here
  (sweet chose macos-14 for Xcode 15's iig; not needed so far).

Lessons (observed, with run ids in git log):
- `-march=armv8-a` alone left Apple clang's default CPU (apple-m1) in
  charge: 875 LSE + 209 LDAPR in the kernel. Use `-mcpu`.
- Run logs need a GitHub login; workflows publish errors as annotations,
  readable via the check-runs API or the run page.

## 2026-11-10: first xnu boot on the A510F (a510f-xnu run 42807157271, commit ab07160)

Image: `a510f-xnu-recovery.tar` (shim 77,824 B + SWEETXNU payload
16,493,360 B), flashed to RECOVERY with Odin, booted straight from download
mode into recovery. Kernel cmdline `debug=0xc serial=3 cpus=1 keepsyms=1
-enable_kprintf_spam`.

Observed (photo):
- Shim red screen: payload found, `VIRT FFFFFFF006000000`, `ENTRY
  FFFFFFF007428488`, `SEGS n=0A end=724AC000`, `BOOTARG pa=724B0000
  top=724B4000`, `JUMP 71428488`. The DECON/CPU1 lines had scrolled away.
- Stage-0 white band, then green stage bands: xnu's first instruction ran.
- `SWEET EARLY 1` .. `7`: arm_init with the 4K MMU on, PE_init_platform
  (ADT), ml_parse_cpu_topology (8 A53 MPIDRs), cpu_bootstrap,
  kernel_startup_bootstrap, cpu_init, entering arm_vm_init.
- The display kept updating after the jump: the CPU1 DECON refresher works.
- `SWEET EARLY PANIC: arm_vm_init.c:1843 Assertion failed: (l1 &
  (ARM_TTE_VALID | ARM_TTE_TYPE_MASK)) == (ARM_TTE_VALID |
  ARM_TTE_TYPE_TABLE)` in sweet_early_map_final: without ARM_LARGE_MEMORY
  no L2 table exists at VM_MIN_KERNEL_ADDRESS for the early-console alias.

Fix (commit 270f478, patch 0102): allocate that L2 table with alloc_ptpage
when the L1 entry is empty; clear the alias blocks when the early console is
disabled after kprintf startup.

## 2026-11-10: second boot (a510f-xnu run 42809529936, commit 270f478)

Observed (photo): the early console ran through arm_vm_init and was
replaced by the normal framebuffer console, i.e. stages 8-20 passed:
`kprintf initialized`, `Serial mode specified: 00000003`,
`initialize_screen: b=67000000, w=00000438, h=00000780, r=000010E0, d=0`,
`pe_arm_init_interrupts`, `pe_arm_map_interrupt_controller: failed to find
the interrupt-controller` (message only), `pe_arm_init_debug: failed to find
cpu-debug-interface`, `SWEET GIC: virtual timer INTID 27`, then
`panic(cpu 0 caller 0xfffffff007b19748): find_gicr_pe_base: cannot find GICR
base for core 0 @pe_fiq.c:73` and nested panics ending in "Nested panic
stall. Stage 2 bailout" (spins; screen stays on).

Also observed: after this image ran, Vol Down + Power and the download-mode
"cancel" restart both came back into recovery (our image), not Android. Way
out used: download mode (Vol Down + Home + Power, then Vol Up), charging.

Fix (commit bc2409f, patch 0103): GIC-400 (GICv2) through GICD/GICC MMIO
(per-CPU init, IRQ ack/EOI, SGIs via GICD_SGIR) and power-off 60 s after a
panic (PSCI SYSTEM_OFF, then PS_HOLD).

## 2026-11-10: third boot (a510f-xnu run 42814550274, commit bc2409f)

Observed (photo), new after the GIC: `SWEET GIC: GICv2 cpu 0 ctlr 0x1 en0
0x800feff` (GICC Grp1 enabled; SGIs 0-15 and INTID 27 enabled), `Darwin
Kernel Version 22.6.0 ... xnu-8796.141.3`, `pmap_startup() init/release time:
42065 microsec`, `vm_page_bootstrap: 243454 free pages, 13314 wired pages`
(4K pages: ~950MB managed), `VM bootstrap: 73 maps, 153 entries and 128 holes
available`, `Maximum number of VM swap files: 100`, then `panic: kmem_range_init:
vm_map_locate_space failing for claim kmem_data_range @vm_kern.c:3645`.
Also printed: "iBoot didn't extract panic log from previous session crash".
**The 60 s auto power-off worked** (user report).

Cause: zalloc.c sizes the zone map for XNU_PLATFORM_MacOSX (128GB VA,
32GB max); without ARM_LARGE_MEMORY the kernel VA is the iOS layout
(~112GB), so the claims cannot fit.

Fix (patch 0104): iOS zone sizes (24GB VA, 8GB max) for arm64 builds without
ARM_LARGE_MEMORY; kmem_range_init prints every claim's size before such a
panic.

## 2026-11-10: fourth boot (a510f-xnu run 42820603306, commit d13ae1c)

Observed (photo): the iOS zone sizes fixed kmem_range_init. Full panic
report on screen: zone map 0xfffffff07a000000-0xfffffff67a000000 (24GB) with
PGZ/VM/RO/GEN0-3/DATA ranges, metadata and bitmaps; panicked task pid 0,
thread tid 101 with a 16-frame backtrace; stackshot succeeded; "Kernel text
base: 0xfffffff007004000". Panic: `recount.c:964 Assertion failed:
(snap->rsn_time_mach & RCT_PR_IDLING) == 0`. `mach_absolute_time:
0xbd9316b97414c5be`: S-Boot leaves CNTVCT_EL0 near 2^63, and recount keeps
its idle flag in bit 63 of mach time.

Fix (patch 0105): right after cpu_data_init in arm_init, set
rtclock_base_abstime = -CNTVCT (copied to cpu_base_timebase by
cpu_timebase_init and published in the commpage), so mach time starts near 0.
The decrementer uses CNTV_TVAL (relative), so the offset does not affect
timer programming.

## 2026-11-10: fifth boot (a510f-xnu run 42828923119, commit ccc5716): no panic, IOKit up

Observed (two photos): zone_init with all submaps (VM/RO/GEN0-3 3686M each,
DATA 4914M, metadata 96M), `VM bootstrap done: 61 maps, 112 entries and 117
holes left`, `IOKit IOMD setownership ENABLED`, ATM, log queues, Firehose,
OSLog, `Telemetry: Sampling all tasks once per 1 second`, `Scheduler: Default
of clutch`, timeslicing quantum 10000 us, mig/BANK/IPC_PTHREAD_PRIORITY,
panic_trace, kdp_core, `Initializing serial KDP`, `iBoot version: sweet-shim`,
`ulock_initialize: thread_max=2560`, SWEET PRNG (HMAC-SHA256), SWEET pthread
(libpthread-514.100.2), SWEET AMFI (built-in, XML entitlements), vnguard
policy, `SWEET: trust caches unavailable`, keepsyms, `SWEET: starting
device-tree platform expert` / `platform expert registered`, `SWEET FB:
AppleCLCD 1080x1920 stride 4320 at 0x67000000, default surface 1, presented
as 1125x2436`, SWEET AKS, WDT, SURF (IOCoreSurfaceRoot), HID buttons, HID
touch, `SWEET BATTERY: static fallback, 100% 4200mV`. A boot progress bar is
drawn mid-screen. No panic seen (so no auto power-off).

Reading: the GICv2 timer interrupt and the rebased timebase work (the
scheduler and 1 s telemetry run). Expected next: waiting for the root
device (no storage driver for the eMMC, no iOS root on the phone yet).

## 2026-11-10: sixth/seventh boot: kernel waits for the root device

Sixth boot (repack run 42834299958, boot-args `... sweetkeys=0 sweettouch=0
sweetusb=0`): same silent stop after `SWEET FB`, and the keys/touch
"disabled" lines never printed: boot stopped before those drivers. Cause:
SweetCPU is matched with IONameMatch 'qcom,kryo470'; the A510F ADT CPU
nodes only said arm,cortex-a53, so CPU 0 never registered with IOKit.

Seventh boot (repack run 42836001379, commit 1e8a69d: CPU nodes compatible
'arm,cortex-a53', 'qcom,kryo470', 'ARM,v8'; kernel from a510f-xnu run
42828923119). Observed (two photos):
- `SWEET CPU: requested=1 selected=1 (limit=8)`, `cpu_start() cpu: 0`,
  `SWEET CPU: cpu=0 entered initCPU mpidr=0x0 EL1 IRQs=1`, `... came alive;
  SGI1 OK`, `SWEET CPU: 1/1 CPUs initialized, SGI1 verified` (GICv2 SGI
  delivery works), `ml_processor_register ... cpu_number 0 is type 0`.
- BSD: copyright banner, `MAC Framework successfully initialized`, buffer
  headers, ktriage, SWEET AMFI policy, SWEET permissive Sandbox, `SWEET HFS:
  hfs-627.100.6 registered`, mcache/mbinit (64 MB pool), DLIL SUM16 self-test
  PASSED, Skywalk self-tests all PASSED, lo0/gif0/stf0 attached.
- Last: `Waiting on <dict ID="0"><key>IOProviderClass</key><string
  ID="1">IOMedia</string><key>Content</key><string
  ID="2">Apple_HFS</string></dict>`: IOFindBSDRoot waiting for an HFS root.

**Milestone: the A510F completes XNU kernel startup up to the root mount.**

Next: a block device for the root (eMMC host driver, or a RAM-disk root for a
first userland test) and an iOS root filesystem image.

## 2026-11-10: eighth boot: user space PID 1 on the A510F

Image: a510f-repack run 42837467623 (commit 0641695): kernel from a510f-xnu
run 42828923119, boot-args `debug=0xc serial=3 cpus=1 keepsyms=1
-enable_kprintf_spam sweetkeys=0 sweettouch=0 sweetusb=0 rd=md0`, RAM disk =
sweet's static init (`tools/sweet-init.S` built with Ubuntu clang
`-target arm64-apple-ios16.0`, wrapped by `tools/mkinit.py`), passed via
`a510f/build.sh xnu KERNEL CMDLINE ROOTFS` -> `mkpayload.py --ramdisk`.

Observed (two photos): `"RAMDisk" not a kext`, `Added memory device
md0/rmd0 (01000000/12000000) at FFFFFFF0084AC000 0 for 0000000000008000`,
`BSD root: md0, major 1, minor 0`, `Serial keyboard started`,
`vm_free_delayed_pages: initialized 0 free pages`, `VM Swap Subsystem is ON`,
`load_init_program: attempting to load
/usr/appleinternal/sbin/launchd.development`, then `/sbin/launchd`,
**`*** SWEET userspace: init running as PID 1 ***`** and `SWEET init: still
alive` repeating (5 s heartbeat). No panic.

**Milestone: EL0 user space runs on the Cortex-A53 with 4K pages**: Mach-O
load, ad-hoc code signature, syscalls, devfs /dev/console, select timeouts.
Not yet tested: dyld and the iOS dyld shared cache (need the real root).

## 2026-11-10: ninth boot: first eMMC probe (a510f-xnu run 42839347239, commit ca69966)

Patch 0106 (bsd/dev/sweet_mmc.c, read-only polled-PIO DesignWare MMC
driver for dwmmc0 0x13540000; mmcprobe=1 prints host state + GPT in
IOFindBSDRoot; rd=mmcroot0 roots on GPT partition mmcroot=, default
USERDATA). boot-args `... rd=md0 mmcprobe=1`.

Observed: `SWEET MMC: verid 0x270a hcon 0x8e42541 ctrl 0x10 bmod 0x282
clkena 0x1 clkdiv 0x1`, `ctype 0x10000 uhs 0x10000 status 0x8906 fifoth
0x20100010 tmout 0xffffffff intmask 0x0`, `CMD13 ok, R1 0x900 (state 4, 4 =
transfer)`, `read lba 1 x1 failed, rintsts 0x424`, `probe FAILED (5)`; then
md0 root and PID 1 heartbeat as before.

Reading: DesignWare 2.70a, 64-bit FIFO (HCON H_DATA_WIDTH 2), S-Boot used
the IDMAC (BMOD 0x282) in 8-bit DDR (CTYPE/UHS bit 16). The card answers
(transfer state). 0x424 = CMD_DONE | RXDR | HTO: read data reached the FIFO
but was never popped. The LineageOS a5xelte config sets
CONFIG_MMC_DW_FORCE_32BIT_SFR_RW: Samsung reads a 64-bit FIFO entry as two
32-bit reads (DATA, DATA + 4); the driver used one 64-bit load.

Fix (commit cc1142b): two 32-bit FIFO reads per entry, drain before error
checks, HTO non-fatal while data flows, failure trace, LBA 1 bytes printed.
Fallback if PIO keeps failing: the IDMAC (64-bit descriptors of 32 words on
this SoC, FMP fields; DBADDRL 0x88/DBADDRU 0x8c/IDSTS 0x90/IDINTEN 0x94).

## 2026-11-10: tenth boot: eMMC reads work (a510f-xnu run 42843267443, commit cc1142b)

Observed (photo): same host registers as the ninth boot, `CMD13 ok`, then
`SWEET MMC: LBA 1: 45 46 49 20 50 41 52 54` ("EFI PART"), `GPT: 128 entries at
LBA 2, disk 15028 MiB`, partitions (name start-LBA+MiB): BOTA0 8192+4,
BOTA1 16384+4, EFS 24576+20, CPEFS 65536+8, m9kefs1 81920+4, m9kefs2
90112+4, m9kefs3 98304+4, CARRIER 106496+1, PARAM 108544+8, BOOT 124928+32,
RECOVERY 190464+38, OTA 268288+8, CDMA-RADIO 284672+4, RADIO 292864+88,
TOMBSTONES 473088+1, DNT 475136+1, PERSISTENT 477184+0, PERSDATA 478208+12,
RESERVED2 502784+2, SYSTEM 507904+3000, CACHE 6651904+200, HIDDEN
7061504+60, USERDATA 7184384+11516. `probe done (0)`, then md0 root and the
PID 1 heartbeat as before.

**Milestone: polled-PIO eMMC reads work** (two 32-bit FIFO reads per 64-bit
entry). Never touch BOTA*, EFS, CPEFS, m9kefs*, CARRIER, PARAM, RADIO,
PERSISTENT/PERSDATA (IMEI, modem, bootloader state).

Next: iOS root candidate is USERDATA (11.5 GB, erases Android data; SYSTEM
is only 3 GB). Needed: eMMC writes (rootrw), a root image that fits, a way
to write it to the phone, and more RAM for iOS.

## 2026-11-10: eMMC write support (patch 0106, renamed 0106-a510f-emmc.patch)

User approved USERDATA for the iOS root (Android user data is erased).
sweet's iOS root image has ~12 GB used, USERDATA is 11.5 GB: either trim the
image or use the contiguous SYSTEM..USERDATA span (~14.4 GiB, also erases
Android SYSTEM; not approved yet).

Driver changes:
- CMD24/CMD25 polled-PIO writes (two 32-bit FIFO writes per 64-bit entry,
  pre-filled before the command, refilled while the card takes data), wait
  for DATA_OVER, ACD (multi-block) and !DATA_BUSY; CMD6 FLUSH_CACHE on
  DKIOCSYNCHRONIZE. Only with boot-arg `mmcrw=1`; otherwise EROFS as before.
- `mmcroot=` takes a name or a range `A..B`; any range covering a partition
  other than SYSTEM/CACHE/HIDDEN/USERDATA is refused (EPERM).
- `mmcwtest=1` (with mmcprobe=1 mmcrw=1): read the last sector of the
  mmcroot range, write a pattern, read back, write the original back, read
  back, flush; prints `write test LBA ...: read 0 write 0 verify OK restore
  OK flush 0`.

Boot-args for the eleventh boot add `mmcrw=1 mmcwtest=1` (still rd=md0).

Decision (user: "Do what is the best"): the iOS root goes on the contiguous
span `mmcroot=SYSTEM..USERDATA` (LBA 507904 to the end of USERDATA, ~14.4
GiB), so the untrimmed ~12 GB image fits with room to spare. Android no
longer boots afterwards; going back means flashing the stock firmware
(A510FXXS8CSF3) with Odin. The eleventh boot's image is repacked with
`mmcroot=SYSTEM..USERDATA`, so its write test also checks the range parsing
(it still touches only the last sector of USERDATA and restores it).

## 2026-11-10: eleventh boot: first eMMC write test (repack run 42852522133)

Observed (photo): `range "SYSTEM..USERDATA": first LBA 507904, 14776 MiB`
(correct), `write test LBA 30769151: read 0 write 0 verify FAILED restore OK
flush 0`, `probe FAILED (5)`, then md0 root and PID 1 as before. LBA 30769151
is the last sector of USERDATA (7184384 + 11516 MiB - 1): range code is right.

The card took the write without a CRC/timeout error (DATA_OVER), but the data
read back differed. "restore OK" proves little: the sector is probably all
zeros, and zeros survive any FIFO mangling. Suspect: two 32-bit writes to the
64-bit FIFO each push a whole entry (upper half zero), unlike reads.

Next boot (same boot-args): the test prints the original sector, the pattern,
then tries FIFO write mode 0 (2x32-bit) and mode 1 (one 64-bit store), each
followed by CMD13 (R1 error bits) and a read-back with mismatch count, first
bad offset, how many bytes still equal the old data, and the first 12 bytes.
The working mode is kept for later writes.

## 2026-11-10: twelfth boot: writes are silently dropped (a510f-xnu run 42853742044)

Observed (photo): `wtest LBA 30769151 read 0, 0 non-zero bytes` (sector all
zeros), pattern `5a db 72 a7 ...`; mode 0 and mode 1 both: `write 0 R1
0x900(0) read 0: 512 bad from 0, 512 = old`, back all zeros. `FIFO write
mode -1 FAILED, restore OK, flush 0`.

So the transfer completes (DATA_OVER, card back in tran/ready, no error
bits in CMD13) but nothing reaches the media: not FIFO mangling (mode 1
would differ) but most likely write protection the card reports only in the
CMD24 R1 (error bits are clear-on-read, so CMD13 afterwards is clean) or a
protection S-Boot set (USER_WP power-on / temporary WP groups).

Next boot prints: CMD24's own R1 and RINTSTS bits, EXT_CSD (rev, SEC_COUNT,
PARTITION_CONFIG[179], USER_WP[171], BOOT_WP[173/174], ERASE_GROUP_DEF[175],
HC_WP_GRP_SIZE[221], HC_ERASE_GRP_SIZE[224], SECURE_WP_INFO[231], cache) and
CMD30/CMD31 write-protect status of the test sector's group.

## 2026-11-10: thirteenth boot: not write protection (a510f-xnu run 42857637985)

(The user first re-flashed the previous image by mistake; that boot repeated
the twelfth.) Observed: `EXT_CSD 0 R1 0x900 rev 7 sec_count 30777344 (15028
MiB) part_cfg 0x48 user_wp 0x11 boot_wp 0x11 boot_wp_st 0x5`, `erase_grp_def
0 hc_wp_grp 1 hc_erase_grp 8 [231]=0x55 cache_ctrl 0 cache_size 4096`,
`CMD30 0 R1 0x900: 00 00 00 00`, `CMD31 ... 00 x8` (test group not
protected; only the boot partitions are power-on protected). Writes: `CMD24
R1 0x900, rintsts 0x1c` (CMD_DONE|DATA_OVER|TXDR, no errors), read back
`511 bad, 424 = old`, first 12 bytes zero, both FIFO modes; `restore FAILED`.
The last USERDATA sector now holds 88 non-zero bytes (harmless: USERDATA is
to be overwritten anyway).

Theory: the CPU's FIFO writes never reach the FIFO RAM; the card gets
whatever the last read left there (all-zero test sector before, EXT_CSD this
time: ~88 non-zero bytes beyond offset 12 fits). Suspect the Exynos SMU
(dw_mmc-exynos "eMMC protector", MPSBEGIN0/MPSEND0/MPSCTRL0 at 0x1200..,
MPSECURITY 0x1010): Linux sets MPSCTRL0 = 0x71 (secure write, non-secure
read/write, valid) before writes work.

Next boot: print the SMU registers; try 0 as left by S-Boot, then set
BEGIN0=0 END0=~0 CTRL0=0x71 and try FIFO modes 0 and 1. Before each write
the FIFO RAM is refilled with EXT_CSD (CMD8) and the read-back is compared
with the pattern, the old sector and EXT_CSD (non-zero span, 8 bytes).

## 2026-11-10: fourteenth boot: SMU open, stale FIFO data confirmed (run 42862687942)

Observed: the test sector now reads `88 non-zero bytes` and equals EXT_CSD
byte for byte (`512 =EXT_CSD`) on the first read of a fresh boot: the
thirteenth boot's write really stored the FIFO RAM contents (EXT_CSD), not
the CPU's pattern. SMU as left by S-Boot: `security 0xdfe2e492 begin0 0x0
end0 0xffffffff ctrl0 0xf1` (all access allowed), so the SMU is not it;
setting ctrl0 0x71 changed nothing. All three tries: `write 0 R1 0x900 int
0x1c`, read back = EXT_CSD.

So: the controller sends 512 bytes from FIFO RAM without HTO, but CPU
writes to DATA (0x200, 2x32 or 1x64) never land there. Our writes pre-fill
the FIFO before CMD24; Linux sends the command first and pushes data on
TXDR.

Next boot: FIFO loopback (reset, write 16 bytes, STATUS/FCNT before/after,
four raw 32-bit reads) for both write modes; then writes in Linux order
(command, then data as the FIFO drains) 2x32 and 64-bit, and prefill as the
control. The GPT header (LBA 1) is left in FIFO RAM before each write as the
stale marker; read-back is compared with pattern, EXT_CSD (old) and GPT.
The sector is then written back to zeros (its original content).

## 2026-11-10: fifteenth boot: eMMC writes work (a510f-xnu run 42866358361)

Observed: `FIFO mode 0: put 16, status 0x8906 fcnt 0 -> 0x48902 fcnt 2,
read 00000000 00000000 00010000 00000200 -> fcnt 2` (mode 1 the same, first
word 6098d746): CPU writes do count (2 entries for 16 bytes); idle reads
from DATA do not pop. `try 0 (on TXDR, mode 0) write 0 R1 0x900 int 0x1c
read 0: 0 bad`, back `5a db 72 a7 5e df 76 a3` = pattern. `write test: try
0 OK, zeroed OK, flush 0`, `probe done (0)`.

**Milestone: eMMC writes work.** Fix: send CMD24/25 first and push data as
the FIFO drains (Linux order). Data put in the FIFO before the command is
lost while the count still says it is there, so the card got stale FIFO
RAM. 2x32-bit FIFO writes (mode 0) are right. wr_prefill stays 0.

Next: `.github/workflows/a510f-iosroot.yml` builds the iOS root on GitHub
(mkiosroot.sh at 14776 MiB + sweet-root-tweaks.py), splits it at the
SYSTEM/CACHE/HIDDEN/USERDATA boundaries into sparse system.img, cache.img,
hidden.img, userdata.img in one ustar Odin tar (members must stay < 8 GiB).

First a510f-iosroot run (42870936111): root built and tweaked fine, `11887
MiB used of 14776`; sparse pieces system.img 3035970408, cache.img
196694364, hidden.img 62824544, userdata.img 8849785560 bytes: over the
ustar 8 GiB member limit (tar refused). Fix: remove all localizations except
Base/en/English/en_*, then zero the free space (deleted data would otherwise
stay in the sparse image).

Third run (42874386788) succeeded after making the rm tolerant (Linux
hfsplus cannot remove a few non-ASCII WorkflowKit th.lproj entries): `used
11615 MiB (before trimming 11898)`, system.img 3013191816, cache.img
196694364, hidden.img 62824544, userdata.img 8572587812 bytes (17 MB under
the 8 GiB ustar limit), tar 11845304320 bytes, root.img sha256
847bdd50e51737a4..., artifact a510f-ios-root-odin (zip 6097950620 bytes).

First eMMC-root boot-args (repack of a510f-xnu run 42866358361): rd=mmcroot0
mmcroot=SYSTEM..USERDATA mmcrw=1 rootrw=1 plus sweet's iOS set
(unentitled_ios_sim_launch=1 ignition_level=1 wdt_test=no_user_checkin
launchd_unsecure_cache=1 wdt=-1); console left on (no sweetfb_noconsole).

## 2026-11-10: writing the iOS root to the phone (TWRP, not Odin)

Odin: "Get PIT for mapping" ok, then `system.img FAIL!` at once, no message
on the download screen (SYSTEM STATUS stayed Official, FRP OFF, Secure
Download Enabled). Tests on HIDDEN with the same 60 MiB content as sparse
(with FILL), sparse without FILL and raw: all three FAIL. S-Boot rejects
non-Samsung images for these partitions whatever the format (RECOVERY is
accepted).

TWRP for a5xelte: 3.7.0_9-0 (Android 9 base) hangs on the logo with this
Nougat bootloader; **3.2.3-0 works** (adb as root, /dev/block/mmcblk0p20..23
= SYSTEM/CACHE/HIDDEN/USERDATA, starts 507904/6651904/7061504/7184384, sizes
match). `adb exec-in "dd of=..."` from Windows lost the last ~26 KB; what
works: 256 MiB raw chunks generated from the sparse tar, `adb push` to
/tmp (tmpfs 914 MiB), sha256 check, dd seek, read-back sha256 (scripts in
E:\Claude	wrp-write, ~31 s/chunk for SYSTEM, ~70 s for USERDATA). All four
partitions verified on the phone against the raw images:
SYSTEM 91f2bc0e..., CACHE 3537d735..., HIDDEN 614939a2..., USERDATA
b8693563... Android is gone; RECOVERY holds TWRP 3.2.3 until the kernel tar
is flashed back.

## 2026-11-10: sixteenth boot: first boot of the iOS root (repack 42877251282)

Observed: `SWEET MMC: "SYSTEM..USERDATA": first LBA 507904, 14776 MiB,
read-write`, `BSD root: mmcroot0`, `hfs: Initializing the journal`, `hfs:
iOSRoot: hfs_recording_init: creating the hotfile btree`, SWEET AMFI /
Sandbox / HFS registered, networking up, then panic: `initproc failed to
start -- exit reason namespace 6 subcode 0x1 description: Library not
loaded: /usr/lib/libSystem.B.dylib Referenced from: <5C15DB07-...>
/sbin/launchd Reason: tried: '/usr/lib/libSystem.B.dylib' (no such file, no
dyld cache), '/usr/local/lib/libSystem.B.dylib' (no such file)`.

**Milestone: the real launchd runs as PID 1 from the eMMC root** (dyld
loaded it), but dyld has no shared cache. The image is right (checked from
the rebuilt root.img with E:\Claude	wrp-write\hfsls.py):
/System/Library/Caches/com.apple.dyld holds dyld_shared_cache_arm64 and
.01-.42 (+ .symbols) as hard links into the OS cryptex, as on sweet.
Prime suspect: 4K pages (sweet's kernel is 16K; the cache is laid out for
16K). The kernel's shared-region error lines scroll away before the panic.

0107: boot-arg initpanicdelay=SECONDS (print, then wait before the initproc
panic) and srtrace=N (shared_region_trace_level as a tunable; 2 = info).
Next boot: initpanicdelay=600 srtrace=2.

## 2026-11-10: seventeenth boot: 16K code signatures rejected (run 42903079644)

Observed (initpanicdelay kept it on screen): libignition 1 runs (`ignition
level insufficient` for preboot/cryptex/graft, expected at level 1), `dylib_cache:
opened shared cache directory: /System/Library/Caches/com.apple.dyld`,
`goodbye: ignition sequence complete`, then `shared_region: ... check_np
... vm_shared_region_start_address() failed` (no region yet, normal), `hfs:
set hardlink bit ... inoid=979983975` (the cache file), **`disallowing
unsupported code signature page shift: 14`**, `unable to create a validated
cs_blob object: 85`, `dyld cache '(null)' not loaded: code signature
registration for shared cache failed`, then the libSystem error and `SWEET:
initproc failed to start; panic in 600 s`.

Cause: cs_validate_codedirectory() only takes 4K or native (here 4K) hash
pages; iOS signs with 16K. 0108: accept pageSize 14 when PAGE_SHIFT < 14,
and in cs_validate_hash() accept 4K pages covered by a 16K hash page
unverified (they cannot be hashed alone; the stock code would panic "offset
not aligned to cshash boundary"). Logged once: `SWEET: accepting 16384-byte
code signature pages unverified (4096-byte VM pages)`. srtrace dropped.

## 2026-11-11: eighteenth boot: launchd starts iOS, Apple logo (run 42907039170)

User report (no photo yet): text scrolled fast, then many `exec xpcproxy`,
`exec wcd` ... lines (launchd spawning services through xpcproxy), and
later **the Apple logo appeared**, with the kernel console text drawn over
it. **Milestone: iOS userland runs and draws on the A510F screen** (through
the SWEET AppleCLCD/IOMobileFramebuffer stand-in).

Next: repack with sweetfb_noconsole=1 (console muted once the GUI presents
its first frame, as on sweet).

## 2026-11-11: nineteenth boot: clean Apple logo, then black (repack 42985075608)

Video IMG_4656.MOV (3.5 min, frames every 3 s): kernel boot to ~0:35; ~1:15
launchd execs UserEventAgent, keybagd, usermanagerd, logd, remoted,
mediaserverd, watchdogd, configd, DumpPanic, distnoted, amfid,
containermanagerd, bluetoothd, fairplayd.H2, backboardd, thermalmonitord,
sleepd, IOMFB_FDR_Loader, mtmergeprops, AppleCredentialManagerDaemon,
notifyd, mobiletimerd, ptpd, lockdownd, nfcd, rapportd, fseventsd,
identityservicesd, timed, imagent, sharingd, driverkitd, locationd, many
xpcproxy; ~2:00 cfprefsd, powerd, passd, runningboardd, PowerUIAgent,
contextstored, apfs_iosd, dasd, ACCHWComponentAuthService, mobileassetd,
biomed, ReportCrash, com.apple.datamigrator, lsd; `SWEET Sandbox: logd
privilege 1002 denied`; `CRASH driverkitd[67] sig 9`; ~2:45 `IOK
backboardd: matching IOProviderClass IOAcceleratorES -> 0 found` repeated
(no GPU, as on sweet before its CPU-rendering fixes), securityd AKS sel 7,
nanoprefsyncd, mobileactivationd; ~2:55 console muted, **clean Apple logo**
(GUI first frame); ~3:15 **black**. Matches sweet 0079: backboardd
RequestPowerChange(0) (auto-lock) fades the panel to black; no buttons to
wake it (sweetkeys=0, no A510F key driver yet).

0109: boot-arg sweetfb_alwayson=1 ignores display-off requests. Next boot:
noconsole + alwayson, to see what iOS draws after the logo.

## 2026-11-11: twentieth boot: SpringBoard crash loop found (TWRP in RECOVERY)

Video IMG_4657: clean Apple logo with a progress bar that crept forward,
then stalled for 30+ min (stray kernel lines at the screen edges). New
setup: iOS kernel in **BOOT** (normal power-on), **TWRP 3.2.3 in RECOVERY**
(tar E:\Claude510f-ios-boot+twrp-recovery.tar). From TWRP,
E:\Claude	wrp-write\hfsremote.py reads the iOS HFSX volume read-only over adb
(dd of mmcblk0 from 248 MiB, 1 MiB chunks, B-tree lookups, hard links).

/private/var/mobile/Library/Logs/CrashReporter: 23 SpringBoard-*.ips, one
every ~20 s, all the same (symbolicated by iOS): NSAssertion in
`-[_UIScreenComplexBoundingPathUtilities _loadBitmapForScreen:type:]` <-
initWithScreen: <- `-[UIScreen _boundingPathUtilities]` <- `-[UIWindow
_boundingPath]` <- UIScrollView scroll indicator insets. Cause: our ADT has
**no /product node** - tools/mkadt.py copies it from Apple's D22AP device
tree (research/ipsw-x/d22ap.adt, not in git) and only warned when missing.
/product carries artwork-device-subtype 2436, thin-bezel, oled-display,
button locations etc. Fix: workflows fetch Firmware/all_flash/
DeviceTree.d22ap.im4p from the IPSW and extract it (tools/im4p_extract.py,
LZFSE via pyliblzfse); 61 /product properties.

## 2026-11-11: **MILESTONE: iOS 16 LOCK SCREEN ON THE GALAXY A5 2016**

Boot from BOOT (kernel 0109 + repack 43001819608 with the D22AP /product
node, image E:\Claude510f-ios-boot-product.tar, TWRP 3.2.3 in RECOVERY).
SpringBoard no longer crash-loops: photos show the iOS 16 lock screen,
"Wednesday, December 31" and a clock "4:04" that advances (4:07 later).
Observations:
- Date is the epoch (Dec 31 1969 local, no RTC / time source yet).
- Clock and date drawn in red (iOS draws them white on the default
  wallpaper; wallpaper itself black): check the pixel format / channel
  order of the SWEET FB copy to the DECON (ARGB8888) and the wallpaper path.
- Kernel console text briefly drew over the GUI, then disappeared.
- No touch (sweettouch=0, no A510F touch driver), no buttons (sweetkeys=0).
- Screen stays on (sweetfb_alwayson=1).

Next: A510F touch driver (touch IC on the I2C bus, see the LineageOS DT),
buttons (gpio-keys: Home, Vol; power key via PMIC), RTC time, colours.

## 2026-11-11: touchscreen driver (0110, bsd/dev/a510f_touch.c)

Hardware (LineageOS a5xelte DT + TWRP 3.2.3 sysfs/debugfs, where touch
works): Zinitix ZT7538 (bt532_ts_device) at 10-0020 = 0x20 on the s3c2410
I2C at 0x13850000 (pins gpc3-0/1 function 2, pull-up 3; pclk gate
CMU_PERI 0x139F0904 bit 9), attention gpa1-1 (0x139B0020 bank, active low).
Supply tsp_avdd = S2MPU03 LDO33 (3.3 V, not boot-on), PMIC 3-a066 on HSI2C3
0x104C0000 with Samsung's batcher (opcode/payload sequence copied from
i2c-exynos5.c exynos5_i2c_xfer_batcher; reads use 10-bit mode). L33CTRL =
0x4E, on = 0xFC ([7:6]=11, vsel 0x3C = 3.3 V). TWRP has no /dev/mem.
Display: the 1080x1920 panel shows the centre of the 1125x2436 frame (y
offset 258), SweetHIDTouch adds 18, so the driver adds 240 to y.

Driver (one polled kernel thread, started from sweet_mmc_init): a510ftouch=1
probes and prints (chip before power, PMIC ID, LDO33), =2 also switches
LDO33 on (only if the PMIC reads are sane and the LDO reads 3.3 V-selected),
runs the BT532 power sequence (0xc000/0xc004/0xc002/0xc001) + mini init
(SWRESET, TOUCH_MODE 0, INT mask 0x3f, clear x10), then polls gpa1-1 and
reads 0x0080 (status, count, 6 bytes/finger) -> sweet_hid_touch.

First touch boot (run 43007348036, BOOT): `A510F TOUCH: mode 2, PERIC pclk
0x53fbfff, gpc3 con 0x22 pud 0x5f, gpa1 con 0x0 dat 0x2, iiccon 0xaf
iicstat 0x10, hsi2c ctl 0x0 conf 0x9803c1ff batcher con 0x0 state 0x8`;
`chip at 0x20 before power: 6` (ENXIO, no ACK: unpowered); `batcher write
failed: state 0x200 fifo 0x1000001 int 0x1` twice; PMIC id/LDO33 not read;
`PMIC reads not trusted, LDO33 left alone` (guard worked). Completion is
BATCHER_INT_STATUS bit 0 (Samsung's IRQ handler sets the state COMPLETE bit
itself): fixed in 0110.

Plan (user, 2026-11-11): after touch works, switch the userland from the
iPhone X (D22AP, 1125x2436, no Home button) to the **iPhone 8 Plus**
(iPhone10,2 D21AP: 1242x2208 rendered and scaled to a 1080x1920 16:9 panel,
Home button) - same A11 generation, matches the A510F panel and Home key.
Needs: root image from the 8 Plus IPSW, D21AP /product, identity patch
(sweet 0059 says iPhone10,3/D22AP), logical display 1242x2208, scale to fit
(0111 sweetfb_fit, written in ref/p0109, not pushed yet), touch mapping.

Second touch boot (run 43011405392): `PMIC id 0 0x77, LDO33 ctrl 0 0x77`:
the batcher messages now complete but the RX payload keeps the 0x77
placeholder (no byte received); guard held. S-Boot leaves HSI2C3 in plain
auto mode (conf 0x9803c1ff, batcher con 0). 0110 now tries plain polled
HSI2C first (exynos5_i2c_xfer_msg polling path: 7-bit 0x66, write reg
without stop, read 1 with stop), then the batcher, printing hs INT/TRANS/
FIFO status after every message; LDO33 is written through whichever path
returns a sane ID and a 3.3 V-selected L33CTRL.

**Touch boots 3 and 4 (2026-11-11), both froze the phone.**
- touch3 (plain mode): HSI2C3 TRANS_STATUS 0x2000c, TX FIFO kept the byte
  (fifo 0x1000001), `plain PMIC id 5 0xee`; the batcher step after it never
  printed and the whole phone froze.
- touch4 (HSI2C SW_RST keeping S-Boot timing, then plain, then batcher):
  saved conf 0x9803c1ff fs1 0xf0f0f00 fs2 0xf0ffffff fs3 0xff00ff sla 0xff;
  after reset ctl 0x9 but trans still 0x2000c, fifo 0x1000100; plain gave
  "bus not idle" (EBUSY); after "trying the batcher" + reset the phone froze.
- Samsung's kernel (ref/k7580): hsi2c@104c0000 has `samsung,hsi2c-batcher`,
  HS mode 2.5 MHz, a second reg at 0x104b0180 (mailbox), pins gpm0-0 SDA /
  gpm0-1 SCL (pinctrl 0x104E0000), pclk_hsi2c3 = CMU_MIF 0x10430900 bit 27.
  The bus is shared with the APM (Cortex-M3) behind a hardware semaphore
  (HSI2C_SMRelease 0x200) that the batcher takes. Conclusion (guess, fits
  both freezes): never touch the HSI2C registers directly.
- touch5 (commit de5330e): batcher only, read-only dump of pclk/gpm0/batcher
  state first, batcher state trace + payload per message. Its first CI run
  failed in the ISA check on an Ubuntu apt mirror error (exit 100), the
  rerun (6ad6487) hung on apt; the workflow now takes numpy from PyPI and
  puts timeouts/retries on apt.
- touch5 (local image: CI apt mirror down, boot image spliced on the PC with
  a510f/tools/splice_payload.py from the CI kernel artifact): pclk_hsi2c3 on
  (MIF 0x900 = 0x1f79f0ff), **gpm0 con 0x11 dat 0x3**: S-Boot leaves the PMIC
  bus pins as GPIO outputs, not HSI2C. Froze after `bat wr states 0x40 0x200`
  on an HSI2C status read while the batcher owned the block (same read as
  touch3/4: that, not the plain mode itself, is what froze them).
- touch6 (gpm0 -> func 2, pud 3, drv 2; no HSI2C reads during batcher):
  no freeze, boots to the lock screen. Write reg 0x00: states 0x40 -> 0x11,
  int 0x81, idle after. Read stopped early on a stale INT_STATUS 0x81 ->
  0x77, batcher left in 0x200.
- touch7 (done = state bit 0, reset stuck batcher + SMRelease): write OK as
  before; the 10-bit EXT_ADDR read goes 0x40 -> 0x200 and stays there 200 ms
  (no RX interrupt). Batcher reset works (0x200 -> 0x8).
- touch8 (commit c84c53c): enables TRANSFER_DONE + 0xf00 trans-state error
- touch8 result: PMIC read form **stop+7bit** works (id 0x02, L33CTRL 0x3c),
  LDO33 -> 0xfc, ZT7538 chip code 0xe538, vendor 0x5a49 ("ZI"), fw 0x0005.
  The 10-bit EXT_ADDR read gets UNEXP (int 0x400 = no-dev-ack).
- **🎉 TOUCH WORKS (touch9, commit d80cb34, 2026-11-11 ~19:00 local,
  video IMG_4691.MOV):** single and multi-finger touches reach iOS; holding
  the lock screen opens the wallpaper/customise UI. Fixes in touch9: the poll
  loop always sleeps 8 ms (it used to re-poll without sleeping while attn was
  low, busy-waiting I2C on the only CPU), skips status 0/1/0xffff/MUST_ZERO
  reports. That boot ran with sweetfb_noconsole=0 (console over the UI).
  Input is slow (cpus=1; sweet saw ~1 min latency on 1 core). Next: GPIO
  buttons (gpa2) -> sweet_hid_key, noconsole back to 1, then iPhone 8 Plus
  userland, then SMP (PSCI cpu_on 0xC4000003, MPIDR 0x000-0x003, 0x100-0x103).
- Buttons boot (commit 7f545e1, IMG_4697): Home closes the lock-screen
  editor, volume shows the iOS HUD, Power turns the display off/on. Crash
  reports pulled from the phone in TWRP (twrp-write/hfsremote.py, read-only,
  pulled/b4697): every SpringBoard crash is the iPhone X screen-shape
  assertion `-[_UIScreenComplexBoundingPathUtilities _loadBitmapForScreen:type:]`,
  triggered on display-on (`didGainControlOfDisplay`) and other layouts.
  Notched devices only -> the iPhone 8 Plus switch removes it.
- **iPhone 8 Plus switch (started 2026-11-11 evening):** IPSW
  iPhone_5.5_P3_16.7.16_20H392 (same build as the X one). a510f-iosroot.yml
  builds the 8 Plus root (artifact a510f-ios-root-8plus-odin);
  mkadt_a510f.py: iPhone10,2 / D21AP, canvas 1242x2208, /product and
  /buttons (button-names, home-button-type, opposed-power-vol-buttons only)
  from DeviceTree.d21ap.im4p (CI fetch into research/ipsw-8p, git-ignored);
  0111 scale-to-fit + 0112 (1242x2208 @401 ppi, SweetHID touch 1:1 on
  1080x1920 with sweetfb_fit, edge detection on the real panel);
  boot-arg sweetfb_fit=1; a510f_touch.c drops the +240 y offset with fit.
  The new boot image needs the new root (identity mismatch otherwise).
- 8 Plus builds green (2026-11-11): root run 43083944438 (11593 MiB used,
  artifact 6,088,291,869 B, unpacked to E:\Claude\root8p), kernel run
  43083944601 (recovery zip 6,339,497 B -> E:\Claude\a510f-ios-boot-8plus.tar;
  ADT checked: iPhone10,2 / D21AP, "iPhone 8 Plus", canvas 1242x2208,
  home-button-type 1). Root written through TWRP 20:49-21:5x with
  twrp-write/write_all_8p.sh (gzip chunks, ~160 s/GiB, 59/59 chunks
  read-back sha256 ok, log twrp-write/write8p.log); header on the phone HX,
  3782656 blocks, 815083 free. Boot image flashed; first boot sat on the
  Apple logo with the data-migration bar (expected on a fresh root, slow on
  1 CPU). Result not seen yet (user back 2026-11-12). If it never reaches
  the lock screen: TWRP + hfsremote.py (move hfscache aside first) to pull
  /private/var/mobile/Library/Logs/CrashReporter and logs.
  Next after that: SMP (8 x A53 via PSCI cpu_on 0xC4000003).
- **SMP bring-up (2026-11-12), patch 0113 + ADT + 0114:**
  - cpus=4 boots: cpu=1 (MPIDR 0x001) never ran the entry stub (breadcrumb
    stage 0x0), CPU_ON rc 0, PSCI 0.1 (VERSION/AFFINITY_INFO -1), entry word
    at entry_pa correct. Cause: **core 0x001 is the shim's display refresher**
    (shim/shim.c, started before xnu, loops forever); PSCI 0.1 CPU_ON on it
    "succeeds" and does nothing. ADT now lists 0x000, 0x002, 0x003,
    0x100-0x103 (cpus=7). Idea for later: kick DECON from xnu's 60 Hz vsync
    timer and give core 0x001 back to xnu (8 cores).
  - cpus=7: two secondaries run xnu, then "Non-monotonic time": the cores'
    CNTVCT differ wildly (boot core near 2^63; firmware CNTVOFF per core).
    A per-core offset handshake (first 0114) measured nothing (boot core
    busy in early boot). Samsung's exynos7580 timer node says
    **use-physical-timer**: 0114 now reads CNTPCT_EL0 (system-wide) in
    nonspeculative_timebase / ml_get_speculative_timebase; virtual timer
    interrupts stay (TVAL is relative). Commpage USER_TIMEBASE = NONE so
    libsystem's mach_absolute_time() takes the kernel trap.
  - Note: darwin-xnu-build SKIPS patches that do not apply (warning only):
    always grep the built kernel for a string from each new patch.
  - **🎉 7-CORE BOOT WORKS (commit f105cc5, image a510f-ios-boot-smp7c, run
    43201898121, 2026-11-12 ~12:00):** Apple logo at 2:20, text at 3:10
    ("nexus register"), lock screen responsive at ~4:35. Still laggy but
    better than 1 core (user report). Kernel check: mrs CNTPCT x7 (was 0),
    CNTVCT x9 (was 28; rest = panic delay, diagnostics, prebuilt libs).
    Open for speed: CPU clock (S-Boot's DVFS level unknown), the CPU copy +
    scale of every frame in SweetFramebuffer (no GPU, software rendering),
    polled eMMC, core 0x001 still the display refresher.
  - **CPU clock (commit 8c942a1 boot, photo):** both clusters CMU_CPU
    0x10900000 / CMU_APL 0x10800000 PLL_CON0 = 0xa00f0041, en 1 lock 1,
    mux sel 0 (cluster PLL), DIV_0 0x03717700, DIV_1 0x2. pll_2555x layout
    from Samsung composite.h: M bit 12 (0x3ff), P bit 4 (0x3f), S bit 0 (7)
    -> M 240 P 4 S 1 -> **780 MHz** (the report's own M/P/S decode was
    wrong). Samsung table_cpu/table_apl (clk-exynos7580.c): 1.6 GHz = P 4
    M 246 S 0; 1.2 GHz = P 4 M 368 S 1. Voltage (dtsi operating-points):
    1.6 GHz 1.2875 V ... 900 MHz 1.0 V. Rails (S2MPU03, a5xelte dts):
    BUCK2 "cpu-cluster.0" vsel reg 0x1D, BUCK1 "cpu-cluster.1" vsel reg 0x1B,
    V = 400 mV + sel * 6.25 mV (1.2875 V = 0x8E). Before raising: Samsung's
    DVFS sequence (mux to bus PLL, reprogram PLL, lock, back, per-rate
    DIV_CPU_0/1 values) from their exynos7580 cpufreq/CAL code.
  - **CPU clock raise plan (from Samsung a3xelte kernel: drivers/cpufreq/
    exynos-smp-cpufreq.c, drivers/clk/samsung/composite.c, mach
    asv-exynos7580.h):**
    - Cluster 0 = CMU_CPU 0x10900000 + BUCK2 (vsel 0x1D); cluster 1 =
      CMU_APL 0x10800000 + BUCK1 (vsel 0x1B). V = 400 mV + sel*6.25 mV.
    - Target 1: **1.2 GHz at 1.18125 V (sel 0x7D)** = highest ASV voltage of
      any group/table at 1.2 GHz; ABB bypass for all groups. (1.4 GHz max
      1.21875 V; 1.6 GHz max 1.325 V and needs ABB for slow groups.)
    - Going up (exynos_cpufreq_scale / exynos_set_rate up=true): voltage
      first (ramp 12 mV/us, wait >=1 ms), then dividers, then PLL:
      DIV_x_0 (+0x600) = 0x03727700, wait DIV_STAT_x_0 (+0x700) == 0;
      DIV_x_1 (+0x604) = 0x76 (1.2 GHz; 0x77 at 1.6), wait +0x704 == 0;
      MUX_SEL_x_2 (+0x208) bit0 = 1 (bus PLL), wait MUX_STAT_x_2 (+0x408) == 2;
      PLL: LOCK (+0x000) = P*200; CON0 (+0x100): new M/P/S (1.2 GHz
      368/4/1 = 0x170041 in the fields), enable bit 31 cleared, write, set,
      write, wait bit 29; mux back (sel 0, stat 1).
    - Gate with a boot-arg (a510fcpufreq=1200), abort if the read voltage
      is implausible or a read-back differs; print every step.
  - **1.2 GHz WORKS (commit 5a4cf36, image a510f-ios-boot-1200, IMG_4711):**
    both clusters were 1.0 V (vsel 0x60) at 780 MHz; vsel -> 0x7D read back
    0x7d; dividers stable, parked, locked, back on the PLL: 0xa0170041 =
    1196 MHz, ~27 s after power-on. Boot timeline barely changed (logo 2:30,
    responsive ~4:40): boot is not CPU-bound (polled eMMC PIO, console
    drawing with kprintf spam, fixed waits/respawn throttles). UI "maybe
    faster". Next speed candidates: eMMC (bus clock / DMA), less console,
    1.6 GHz (needs ABB for slow ASV groups), GPU (Mali-T720 via Panfrost,
    like joranv1/ios-sailfish did with freedreno; check CA GLES2).
  - **eMMC read statistics (commit 71a3ee9, IMG_4713):** 128 MiB / 23.3 s
    busy at 56 s since boot, 192 / 34.7 at 68 s, 256 / 46.2 at 80 s,
    384 MiB / 69.3 s at 103 s: **5.6-5.7 MB/s**, and 56-103 s is ~98% spent
    in the PIO read loop (avg request ~47 KB). ~1.4 us per 8-byte FIFO entry
    (two 32-bit SFR reads ~0.7 us each). Bus is 8-bit DDR: **IDMAC DMA**
    (S-Boot uses it, BMOD 0x282) is the fix. Also seen: from ~110 s
    backboardd polls IOServiceNotificationUser IOAcceleratorES ("0 found")
    continuously, each printed - see ios-topaz/ios-sailfish's
    IOAcceleratorES finding for the faster boot.
  - **eMMC DMA WORKS (commit 41d8a6a, image a510f-ios-boot-dmafix,
    IMG_4728): 61459 KiB/s** (1152 MiB in 19.2 s busy, 60 s since boot),
    36765 DMA reads, all completed by IDSTS.RI, 0 failures. **~11x the PIO
    speed; boot to a usable lock screen ~2 min (was ~4:40).** History:
    2c40a81 waited for IDSTS.RI with IDINTEN 0 - RI never set (ids 0x0)
    though DMA data matched PIO exactly (bd284d7 status line: "test pio 0
    dma 60 bad 0; rint 0x402c ids 0x0"). On this DW-MMC 2.70a (HCON
    0x8e42541, 64-bit IDMAC: IDSTS 0x90, IDINTEN 0x94) IDSTS bits only latch
    when enabled in IDINTEN: write RI|NI (CTRL.INT_ENABLE masked while
    polling). A DATA_OVER + empty-FIFO fallback exists but was never needed.
    Self-test: three 124 KiB reads (LBA 0, 8192, root start) vs PIO.
  - **Boot waits (0115, IMG_4729):** empty IOAcceleratorES (topaz 0138,
    QuartzCore polled 300 x 100 ms per backboardd start), no IOKit-daemon
    busy hold (topaz 0128), SWEET AKS lines capped: logo 0:50, lock screen
    1:23, responsive **1:38** (was ~2:00 with DMA, ~4:40 before).
  - **Battery (0116):** SM5705 fuel gauge at 0x71 on a bit-banged GPIO I2C
    bus (gpb0-2 SDA, gpb0-3 SCL; a510f_fg_read in a510f_touch.c, read only);
    SOC/990 like Samsung, polled every 5 s; charging = current > 20 mA.
    User confirmed the percentage matches.
  - **Wallpaper/widgets (2026-11-12):** PosterBoard crashed in
    _stateLock_setupSwitcherConfigurationForFirstTime (no wallpaper
    provider); widgets white; 32 stock apps stuck in staged_system_apps.
    Fix (all from joranv1/ios-sailfish), a510f/tools/a510f-root-tweaks.py:
    ExtensionKit enforce_xpc_cache_code_signing off; DataMigration on first
    boot (migrate sentinel, LastSystemVersion skip removed - it registers the
    app extensions); apps from a510f/apps.txt into /Applications (user chose
    28; Watch, iTunes Store, Wallet, Find My left out); HEIC wallpaper layers
    to PNG (heif-convert needs libheif-plugin-libde265 on Ubuntu 24.04: 48
    layers, 44 MiB); artwork-display-gamut sRGB in mkadt_a510f.py.
  - **First boot of that root hung in DataMigration 1.5 h:** stackshots
    (CrashReporter/stacks+com.apple.datamigrator-*.ips, "PRECAUTIONARY
    stackshot - migration might be hung") named CoreLocationMigrator;
    locationd waits on fairplayd.H2, which exits at launch (no FairPlay).
    Fixed on the phone in place (twrp-write/patch_block.py: 2 bytes in one
    4 KiB block of launchd.plist, fairplayd MachServices renamed to
    com.apple.fairplayX*, block verified before and after), and for future
    roots by removing the fairplayd.H2 job in a510f-root-tweaks.py.
  - Date is 1969-12-31 at every boot (no RTC driver yet).
  - **RAM 1004 -> 1708 MB (2026-11-13):** log showed 243422 free pages and
    10.5 GB read from eMMC in 9 min (thrashing). TWRP /proc/iomem: System
    RAM 0x40000000-0xbe7fffff; /reserved-memory starts at video_ext
    0xaec00000; S-Boot initrd at 0x42000000 (ours ends 0x42fcd6f0), DTB
    0x48000000. Shim moves DECON win0 from 0x67000000 to 0x40800000
    (VIDW_ADD0 +0x880, SHADOWCON +0x30 bit 8 protect/unprotect, DECON_UPDATE
    +0x710 bit 0 standalone; first try without the protect dance showed
    nothing because the shim drew only into the new buffer). The FB must be
    in the kernel's first 1 GB (0102 early V=P map). RAM 0x44000000..
    0xaec00000 (0118, mkadt_a510f.py).
    Then kmem_range_init panicked: compressor VA claim. This macOS-target
    build sizes the pool 16 x max_mem (27 GB) -> 0119 makes it 4 x. Trap:
    boot-arg vm_compression_limit is in VM pages, which are 16 KB here
    (page_shift 14), and when set it bypasses the formula: 1750000 =
    28.7 GB, exactly the same panic (proved by disassembling
    vm_compressor_set_size from the kernel's own symbol table). Removed.
  - **> 1 GB of RAM switches xnu to 16 KB VM pages** (arm_init: "arm64
    device with > 1GB of RAM: kernel uses 16KB pages", PAGE_SHIFT_CONST =
    PAGE_MAX_SHIFT; <= 1 GB: hardware 4 KB). PAGE_RATIO 4 on 4K hardware:
    write_pte_fast writes 4 leaf PTEs (0120: commpage text slot aligned),
    and the eMMC IDMAC descriptors split at PAGE_SIZE got 16 KB lengths that
    the 13-bit des2 size field turns into 0 (DMA self-test: rintsts 0x424
    HTO, idsts 0xe000 = FSM DMA_WR stuck): split at 4 KiB like Samsung.
    1708 MB boot (ram6) reached the lock screen on PIO; 87 extension check-in
    timeouts; AegirPoster (Astronomy wallpaper, needs Metal) crashed 93x.
  - **Software scaler (0121)**: AppleM2ScalerCSCDriver reversed from
    IOSurfaceAccelerator.framework in the phone's dyld cache (subcache .25,
    symbols from .42.dyldlinkedit via a510f/tools/dsc_*.py): Create =
    IOServiceOpen type 0, TransferSurface = selector 1 struct 0x170 (src id
    +0, dst id +4, options +0x20). Home screen still grey/white after
    wallpaper changes; not analysed yet (user moved on to the GPU).
  - **GPU milestone 1 (IMG_4748): Mali-T720 r1p0 answers.** S-Boot leaves
    the G3D domain on (st 0x3000f) and BUCK4 at 1.0 V (vsel 0x60); G3D PLL
    0xa010a0d1, mout_g3d was the PLL. Switched to aclk_g3d_400 (mux stat 2,
    pclk 400/3). GPU_ID 0x07201000, L2_FEAT 0x07110206, TILER_FEAT 0x809,
    MEM_FEAT 0x1, MMU_FEAT 0x2821 (33-bit VA, 40-bit PA), AS 0xf, JS 0x7,
    shader 0x3 (MP2), tiler 0x1, L2 0x1. Soft reset + L2/tiler/shader
    power-up: all ready, irq raw 0x600. Plan: kernel MMU + job submission
    (Panfrost kernel driver), then Mesa Panfrost for iOS in sailfish's
    sweetgl frame (EAGL shim + DRM emulation); risk: CA wants ES 3, Mesa
    lists T720 (Midgard v4) as ES 2.0 (MESA_GLES_VERSION_OVERRIDE=3.0 to try).
  - **GPU milestone 2a (IMG_4749): THE GPU RAN A JOB.** Tables L0 0x4aa6c000
    L1 ..d000 L2 ..e000 L3 ..f000, leaf 0x4aa842c1 (type 1, HAP rw, SH outer,
    attr 0). AS0 UPDATE ok; WRITE_VALUE (type 2 timestamp) on JS1 with
    START_MMU + flush clean/inv start/end: job irq 0x2 after 1 ms, mmu irq 0,
    JS1 status 0, header excp 0x1 (DONE), target 0xaaaa.. -> 0x0 (timestamp
    counter not started: GPU_COMMAND CYCLE_COUNT_START not issued). Next: 2b,
    a real driver (BOs, GPU VA allocator, submit/wait user client shaped
    after the panfrost DRM uAPI for the DRM emulation layer).
- First boot logs (pulled in TWRP, twrp-write/pulled/b8p): no crash, no
  panic; SpringBoard up at +1 min; datamigrator ran 7 passes (exit 0) and
  recorded LastSystemVersion 20H392; Setup marked done by the root tweaks.
  It was only slow (1 CPU) and was stopped right as migration ended.
- **🎉 iPHONE 8 PLUS USERLAND WORKS ON THE A510F (2026-11-11 ~22:30
  local, second boot):** full-screen lock screen (1242x2208 scaled exactly
  onto 1080x1920, nothing cut off or stretched), Home button opens it and
  goes to the home screen with apps, Power sleeps/wakes the display,
  volume buttons work, touch works. Laggy (cpus=1). Next: SMP.
  interrupts, tries 4 read forms (nostop+10bit, stop+7bit, nostop+7bit,
  stop+10bit), one console line per message. Not booted yet.
- Facts checked in Samsung's source: L33CTRL really is 0x4E (enum has explicit
  jumps), LDO33 "tsp_avdd" is the only touch supply (`zinitix,gpio_ldo_en`
  only means "no separate dvdd regulator"), ZT7538 int mask 0x3f (palm on),
  touch mode 0, x/y resolution 1080x1920.

## Open problems before XNU work

1. **16 KB pages.** XNU arm64 builds its kernel pmap on a 16 KB granule.
   xnu-8796 has 4 KB page-table attributes (`pmap_pt_attr_4k`, used for
   Rosetta processes on Apple silicon); the port needs the kernel's native
   attributes switched to 4 KB. iOS binaries are 16 KB aligned, which is also
   4 KB aligned.
2. **LSE atomics.** Check whether the iPhone X iOS 16.7 dyld_shared_cache
   uses CAS/LDADD/SWP etc. If it does, trap and emulate them in the kernel
   (undefined-instruction handler), at a speed cost.
3. eMMC driver (DW-MMC), GICv2, Exynos HS-I2C touch, S2MPU05 PMIC: new
   drivers compared to sweet.

GPU milestone 2b confirmed (boot of 82e687f, IMG_4759): SweetMali publishes, the
self-test WRITE_VALUE job through its own MMU tables ran in 55 us
(cycles 0x54f088 -> ok). GPU_ID 0x07201000, 3 shader cores, AS0 table 0x47400000.
Boot unchanged (Apple logo ~0:47). Next: 2c, a fragment job that draws.

GPU milestone 2c (this build): SweetMali runs a FRAGMENT job after the self-test
that clears a 64x64 RGBA8 target to 0xffc08040 (single framebuffer descriptor,
tiler disabled, T720 polygon-list magic 0xa0000000) and checks all 4096 pixels.
Boot line: "SWEET MALI: draw test: ... -> THE GPU DREW" or "FAILED".
Confirmed on the phone (build 38): "draw test: fragment job 0x0 in 29 us |
pixels 4096/4096 = 0xffc08040, 0 untouched -> THE GPU DREW". First try.

GPU step 3 started (2026-11-14): sweetgl for the Mali.
  - a510f/sweetgl: sweet_drm_pan.c answers Mesa panfrost's DRM calls over
    SweetMali (CREATE_BO sel 10, GEM_CLOSE 11, IOSurface import 12, SUBMIT 13
    synchronous, GET_PARAM 15, log 16); syncobjs always signalled; driver
    version 1.1. adapt.py takes sailfish's EAGL shim + gallium frontend
    (pinned 6f27e41) and switches it to panfrost (IOSurfaces as prime fds,
    MESA_GLES_VERSION_OVERRIDE=3.1 since Mesa lists T720 as ES 2.0).
    mesa-fixup.py: bo mmap -> kernel's mapping, no munmap, prime size,
    tiler heap 128 -> 32 MiB. Workflow a510f-sweetgl (macos-15): host
    mesa_clc/vtn_bindgen2/panfrost_compile with brew LLVM (cached), then
    mesa-26.2.4 for iOS and the 64 MiB-padded dylib.
  - kernel: SweetMali selector 16 = log line (SWEETGL proc: ...); 0123
    sweetenv=NAME:VAR=VAL boot-arg (A510F ENV), for
    backboardd:DYLD_INSERT_LIBRARIES=/usr/lib/sweetgl.dylib. Do NOT set it
    before the dylib is on the phone: dyld aborts on a missing insert lib.

sweetgl on the phone (2026-11-14): no space for a new file without a root
rewrite, so the 64 MiB padded sweetgl.dylib (a510f-sweetgl artifact, sha256
ed2b1c54...) was written in place over the first 64 MiB of
/usr/standalone/update/ramdisk/arm64SURamDisk.dmg (update ramdisk, unused;
108 MiB, one extent at volume block 2188582 = mmcblk0 4K block 2252070),
user-approved. Header checked before (IM4P), read-back sha256 equal.
boot-args: sweetenv=backboardd:DYLD_INSERT_LIBRARIES=<that path>,SWEETGL_TEST=1.
Restoring the ramdisk needs the next root rebuild. 0122 LOG selector fixed
(raw NUL/newline bytes in the source from the patch script, build of e4abe42).

First sweetgl boot (build 39, bd83121): phone fine, but no SWEETGL line at
all. Kernel log: "A510F ENV: backboardd += DYLD_INSERT_LIBRARIES=..." and
"+= SWEETGL_TEST=1", so the env was there; dyld ignored it. Phone's
/usr/lib/dyld: SyscallDelegate::amfiFlags -> amfi_check_dyld_policy_self =
__mac_syscall("AMFI", 0x5a, {u64 input, u64 *output}); on error the flags
are 0 = no DYLD_* variables. Our AMFI policy is named "SWEET AMFI" and has no
policy_syscall. 0124 registers a second policy "AMFI" answering call 90 with
0x7b (at paths, path vars, fallback, print, failed insertion allowed,
interposing). Log line: "A510F AMFI: dyld policy registered (0)".

Boot of build 40 (0124): dyld now loads sweetgl ("SWEETGL backboardd:
sweetgl: screen Mali-T720 MC2 (Panfrost) (Mesa)"), but backboardd crashes
~1 s later, 40+ restarts (very long boot, lag): CRASH pc 0x0, lr =
st_api_create_context+0x290 (sweetgl base 0x1074f0000, from
selftest_thread+0x34 / sweetgl_selftest+0x9c). Mesa 26.2 st_manager.c calls
fscreen->get_param(ST_MANAGER_BROKEN_INVALIDATE) unconditionally; sailfish's
frontend leaves it NULL. adapt.py now sets get_param (0) and
set_background_context (no-op).

Boot with get_param fix (sweetgl 555ffd05): no crash, lock screen, UI drawn by
Mesa on the Mali. "GL_VERSION OpenGL ES 3.1 Mesa 26.2.4 / Mali-T720 MC2
(Panfrost) / GLSL ES 3.10", selftest "MESA GLES ON THE MALI WORKS" (context
734 ms, draw+readback 103 ms, second frame 0.87 ms), EAGLContext API 3 on
Mesa, >10000 submits, 0 failed, CA flushes 5-12/s. User: works, but some
rounded corners wrong, late updates, artifacts, slideshow, visible top-down
update. Log: texImageIOSurface copy path (pitch % 64 != 0, A5xx rule from
sailfish) "copy error 0x502" for A008/BGRA/RGBA, and EGLImageTargetTexture2D
0x502 for 256x1 half-float and 90x58 pitch 384. copy_surface reads
glGetError only after its upload, so 0x502 may be stale. Next boot:
MESA_DEBUG=1 in backboardd (repack) for Mesa's own error messages.

MESA_DEBUG boot (repack 41): "Mesa: error: GL_INVALID_OPERATION in
glTextureBarrier(not supported)" x755 (eagl.c feedback/fbfetch barriers;
panfrost v4 has no texture barrier) -> the stale 0x502 the upload paths
reported as their own copy/EGLImage failures (missing corner masks, late
images). "MESA: error: export failed" x2764: pan_fence.c exports every
flush's fence as a sync file, our drmSyncobjExportSyncFile said ENOSYS.
Fixes: adapt.py turns the barrier into glFlush (end of batch), the
emulation exports a dup of /dev/null (all fences are signalled).

Boot with sweetgl 3d0843f4 (barrier -> glFlush, fences): Mesa reports no
errors any more (only the INVALID_ENUM glGetString(0x8a1e) query), no
crash. Video IMG_4766: Settings, home screen icons, widgets, App Library
all drawn right by the GPU. Left: tearing / double frames and top-down
sweep during motion (the kernel's 10 Hz CPU copy + scale to the panel),
CA flushes 1-10/s; lock screen without clock/date (only "Press home to
open"), dark band behind the status bar. Next: display path (present at
60 Hz, direct scanout/GPU scale), then the lock-screen clock.

Display path, 0125 (sweetfb_flip, default 1): double-buffered panel.
Buffer 1 at 0x41000000 (free 8 MiB below S-Boot's ramdisk, outside xnu
RAM), mapped write-combined; each present draws into the buffer DECON is
not showing, then flips window 0 (SHADOWCON win0 protect, VIDW_ADD0 0x880,
unprotect, UPDATE 0x710 bit 0 standalone; the shim's CPU1 kick applies it),
waiting up to 50 ms for the previous flip first. Swaps present at once in
the swapping thread when sweetfb_hz allows (now 30), so CA cannot render
into the surface being read; the vsync timer only shows frames left
pending. Source surfaces get dc civac before the CPU reads them (Mali
writes are not coherent). Log: "SWEET FB: double buffer on ...",
"N presents, avg X us max Y us, flip waits Z" every 300.
Build 42 (6258711) panicked at boot: "kmem_alloc(..., 8388608, 0x100021):
failed with 3 @vm_kern.c:178" from ml_io_map_wcomb(0x41000000, 8 MiB): the
io_map range is too small for 8 MiB (sailfish enlarged it in 0165). 0125
now maps buffer 1 like the boot framebuffer surface: IOMemoryDescriptor::
withPhysicalAddress + map(kIOMapWriteCombineCache).
Build 43 (a0068f9): double buffer works (no sweep, no mixed frames) but
"SWEET FB: 300 presents, avg 323865 us max 374078 us, flip waits 18": the
copy reads SweetSurface::kernelAddress(), a write-combined mapping, so every
source read is uncached; with present-on-swap CA blocked on it -> CA 3
flushes/s (GPU finish ~50 us). The old 10 Hz copy cost the same, but in the
background. 0125 now reads each layer through memory->map(kIOMapDefaultCache)
(cached; dc civac first), released after the copy.
Build 44 (8f25dff, cached source mapping): still ~340 ms per present (first
present 339608 us), user: even laggier. So uncached reads were not the main
cost. Also: the copy ran inside vsyncFired (CA's 60 Hz pacing) and, in 43/44,
inside CA's SwapEnd: both stall CA for the whole copy. 0125 now: swaps only
record the frame; the vsync timer hands it to a separate present workloop
(presentFired) when idle and due, so vsync keeps ticking; per-step timing
"SWEET FB: per present: map, cache inval, scale, flip wait" after 20 and
every 100 presents.
Build 45 (4fe9d2e): "per present: map 21 us, cache inval 2372 us, scale
353898 us, flip wait 4490 us". The scale loop is the whole cost: ~170 ns
per pixel = an uncached access each. map(kIOMapDefaultCache) took the
descriptor's own (write-combined) mode; now kIOMapCopybackCache. Also each
panel row is built in a cached IOMallocData row and stored with one memcpy
(in case the panel stores are the slow side).
Build 46 (158c96d): faster updates but incomplete frames (background copy
read surfaces CA was redrawing), and "scale 399499 us" even with a copyback
mapping. Cause of all the slow copies: SweetMali's IOSurface import maps
the surface into backboardd write-combined; on arm that sets the pages'
cache attribute, so every mapping of them (kernel getBytesNoCopy, any new
copyback map) becomes uncached. CA swaps between two surfaces (ids 2 and 4,
1242x2208 BGRA bpr 5120, created by backboardd). Fix: 0126 marks such
surfaces "display" at creation (backboardd, bpe 4, >= 1080x1920): never
mapped write-combined (kernel map, SweetMali import in 0122), dc civac after
the creation bzero. 0125 presents in SwapEnd again (complete frames), and
sweetfb_hz=60 so every swap is copied.
Build 47 (34882fd): display surfaces marked "(display, cached)" (ids 2, 4,
334), copy now "map 16-20 us, cache inval 2.2-2.6 ms, scale 31-37 ms, flip
wait 0.1-0.5 ms" (was 354-400 ms). User: seems better, not 30 fps. CA
delivers 3-6 flushes/s while interacting: the bottleneck is now producing
frames (synchronous GPU submits, barrier->glFlush batches, Mesa CPU time,
GPU at 400 MHz), not the copy. Next: measure GPU vs CPU time per second in
sweetgl before choosing GPU clock / CPU clock / async submits.

Timing boot (sweetgl 6856dca, kernel 47): per 2 s while interacting:
GPU 0.4-1.5 s, in submit ~GPU + 2-5 %, CPU user 0.2-0.6 s, sys 0.3-1.7 s,
100-750 jobs (half fragment) at 3-10 CA flushes/s, i.e. ~10 fragment
passes per frame, max job 18-38 ms. GPU-bound, multiplied by passes.
Panfrost has coherent framebuffer fetch on Midgard (pan_screen.c
caps->fbfetch, fbfetch_coherent): sailfish's emulation (barrier = glFlush
= end of render pass per fbfetch draw) is the pass multiplier.
Round 1 of the fix:
  - sweetgl 7033eaf: native gl_LastFragData (Mesa's own
    EXT_shader_framebuffer_fetch), emulation only if a shader fails to
    compile natively ("native framebuffer fetch failed, emulated").
  - kernel: G3D at 668 MHz (sweetmaliclk, default 668; <=400 off). Touch
    thread raises BUCK4 vsel to 0x70 (1.1 V, Samsung's table) and reads it
    back ("A510F G3D: buck4 ..."); SweetMali's gpu_run then parks on
    aclk_g3d_400, programs the G3D PLL (2551x: CON0 0x100, enable 31, lock
    29, M[21:12] P[9:4] S[2:0]; 668 = P13 M334 S0 = 0x8014e0d0; S-Boot's
    0xa010a0d1 = 266 MHz), waits for lock, muxes back (pclk /4)
    ("SWEET MALI: G3D clock 668 MHz ... -> on").

Boot of sweetgl d778718a + kernel 48 (bd67372): user "way smoother".
"A510F G3D: buck4 vsel 0x70 (1100000 uV) ... ok", "SWEET MALI: G3D clock
668 MHz: pll 0xa010a0d1 -> 0xa014e0d0 (parked 1 locked 1), mux stat 0x1,
div 0x30 -> on", "framebuffer fetch native (Mesa)", no shader compile
failures; max jobs 14-31 ms. New: >= 20 fragment jobs failed, js0 status
0x50 = INSTR_INVALID_PC (none in the three boots before). Likely cause:
gpu_run started jobs without a dsb after Mesa's write-combined writes of
descriptors and of shader variants compiled at draw time (native fbfetch
compiles per draw; 668 MHz starts faster). 0122: dsb sy before JS_HEAD_NEXT.
App Library: no blurred backdrop, no category plates; the same in the
emulated build (IMG_4766), so a separate, older issue: to trace next.
Kernel 49 (f2ec4be, dsb): still 20 (= log cap) js0 INSTR_INVALID_PC
failures, so not a missing barrier (the dsb stays). Failures came with
native fbfetch + 668 MHz; App Library materials missing before and after.
sweetgl: draw ring (last 64 draws: program, fbo, viewport, mode, count,
whether the fragment shader reads the framebuffer); a failed submit marks
it, the next draw logs it plus the fragment sources of fb-reading
programs ("sweetgl: failed job: draws ...", "sweetgl: prog N fragment
shader ..."), at most 6 dumps.

App Library background / category plates / vibrancy: sailfish's eagl.c
fixes CA's GL renderer by writing QuartzCore's tex_fragment_shaders table
(0x1d5b44a10, index 0x2d render_vibrant_color_matrix etc.) and switch
cases (0x18855a1e4), and hooks 12 functions, at hard-coded iPhone 8
(iPhone10,1) cache addresses, each checked first. Pulled the phone's
dyld_shared_cache_arm64.03 and .27.dylddata (ref/dsc): none matched; all
12 prologues, the cases byte and the table (found via the
"colorMatrix4x4Bias(s0)" pointer, 36-bit target in the low bits) are at
sailfish + 0x4000 in the iPhone 8 Plus cache. So the fixes never
installed here, and their "unexpected QuartzCore" log was dropped (logged
before SweetMali was opened). sweetgl: sgl_qc_delta() detects 0 / 0x4000
from emit_filter's prologue and adds it to both slides; sweet_drm_log opens
SweetMali itself when needed. The draw-ring boot had no GPU job failures.

QuartzCore-shift boot (sweetgl 02d42d88): "QuartzCore at sailfish's
addresses + 0x4000", texture functions 0x2d sgl_vcm, 0x14 sgl_cm4, 0x26
sgl_nop, 0x27 sgl_vblur installed. User: lock-screen clock back and white,
App Library background back; home-screen folders still without their
backdrop. "shader 22: native framebuffer fetch failed, emulated: ok".
Wallpaper changes: CREATE_BO failed (kIOReturnNoMemory) repeatedly, then
backboardd SIGSEGV; the restarted one: CREATE_BO 32 MiB failed, "panfrost
screen creation failed", "no Mesa context, Apple's EAGL instead" (CPU,
no materials). Cause: SweetMali's GPU VA was a bump pointer (never
reused), so the 512-table pool (1 GB of VA) ran out. 0122: 64 KB-granule
first-fit VA allocator with reuse, 2048 tables, a log line on failure.
Screen-off fade (user: laggy, drawn top to bottom): the vsync timer halved
the shown, write-combined buffer in place. 0125: with the double buffer the
present workloop redraws the last frame at 1/2, 1/4, 1/8 (fDim) into the
hidden buffer and flips, then black.

Kernel 50 (5cbb8b8): no backboardd crash, no CREATE_BO failure (VA reuse
works). User: power-off "instant" (fade steps back to back), wake shows the
home screen before the lock screen (old frame redrawn on display on),
wallpaper editor renders previews but then extreme lag. Log: backboardd sys
CPU up to 6.9 s per 8 s, eMMC reads 11.8 GB by 444 s (other boots ~2.5 GB
by 150-370 s): page thrashing. All IOSurfaces are wired
(IOBufferMemoryDescriptor), cap SWEET_SURFACE_WIRED_MAX 1.5 GB on 1.7 GB
RAM; GPU bos wired too and not counted. Kernel 51: "SWEET MEM: free, wired
| surfaces n = MB | GPU buffers n = MB" every 10 s to find leak vs need;
wake waits for CA's new frame (0.5 s fallback); fade one step per 6 vsyncs.

Kernel 51 (43ebaf8) memory boot: SWEET MEM free 1669 MB before the UI,
40 MB with the home screen, 18-60 MB in the wallpaper editor; wired ~410 MB,
surfaces 13-38 = 45-164 MB, GPU buffers 76-168 = 55-89 MB, freed normally
(no leak). RAM is used by ordinary process memory (SpringBoard, poster
extensions, backboardd, daemons). No memorystatus/jetsam messages; launchd
"Could not opt into 50 MB Jetsam high watermark: 22". Crash loops every
~10 s: KonaSynthesizer, MacinTalkAUSP, SiriTTSSynthesizer (sig 6);
AegirPoster / CollectionsPoster killed (sig 9) repeatedly in the editor.
User: wake still shows the home screen before the lock screen (so CA
itself sends that frame first); wallpaper set but glitches (widgets,
doubled time), then grey lock screen / black home screen.

Jetsam: our MASTER.arm64.sweet is MASTER.arm64.MacOSX-based, whose VM_BASE
has memorystatus but not jetsam (macOS relies on swap; iOS on jetsam). So
CONFIG_JETSAM was off: memorystatus_control(SET_JETSAM_HIGH_WATER_MARK)
falls through to EINVAL (launchd's "Could not opt into 50 MB Jetsam high
watermark: 22"), nothing kills on low memory, and with no swap files the
VM can only drop file pages: thrashing (11.8 GB read). 0127: "jetsam" in
VM_BASE (as MASTER.arm64), and memorystatus_highwater_enabled from
boot-arg sweet_memlimits (default 0: band-based low-memory kills only, no
per-process limits tuned for a 3 GB iPhone 8 Plus or for backboardd+Mesa).
Kills show as "CRASH name sig 9" (memorystatus logs via os_log only).
Speech AU extensions (KonaSynthesizer, MacinTalkAUSP, SiriTTSSynthesizerAU)
are .appex, not launchd jobs: separate fix.

Jetsam boot (kernel 52, e2bf3a1+fb77781): "A510F JETSAM: on, per-process
memory limits off". Normal use: eMMC reads ~1.3 GB in 4 min (was 500 MB per
15 s). Wallpaper editor: jetsam killed CollectionsPoster 18x, AegirPoster
10x, relaunched each time -> thrashing again from 352 s (12.4 GB by 596 s).
User photos: doubled lock-screen clock and date (different sizes), App
Library header black, half-finished transitions, "Press home to open" on
the home screen, garbage at the left edge of the widget page: consistent
with poster extensions being killed mid-render (iOS shows the poster
snapshot, with its clock, plus the live clock). Swaps are always one
full-screen layer (surfaces 2/4).
More RAM: live DT /proc/device-tree/reserved-memory: video_ext 0xaec00000
+20 MB reusable, mfc_fw 0xb8000000 +2 MB, mfc_nfw 0xb8200000 +1.1 MB, video
0xb8400000 +88 MB reusable, common 0xbdc00000 +6 MB, fimc_is_fd 0xbe200000
+1 MB, secdma dynamic; System RAM 0x40000000-0xbe7fffff. 0xb0000000-
0xb8000000 is not reserved. mkadt: PHYS_END 0xaec00000 -> 0xb8000000
(1708 -> 1856 MB).

RAM boot (1856 MB): free 1816 MB at boot, CollectionsPoster killed once.
The doubled clock and the small copy of the screen in the top-left corner
remain, so they are rendering bugs, not kills. The power-off menu hangs the
system (no crash or panic in the log).

Autopilot (0110 sweet_mmc.c sweet_auto, 0125 sweet_fb_shot): testing from
the PC with nobody at the phone. It uses the OTA partition (mmcblk0p12,
8 MiB, all zeros before; backup on the PC): sectors 0..63 hold a script
written from TWRP, sector 64 the state, then 31 screenshot slots of 256 KiB
(270x480 RGB565 of the buffer the panel shows; every 10 s if it changed and
0.7 s after input, or only the script's "shot" while a script runs). Script
commands: wait, waitlog MS TEXT, tap, hold, swipe, key NAME press|down|up|
long, shot TAG, log, recovery. A script runs once per id. "recovery" does
what Samsung's sec_reboot("recovery") does: PMU (0x10460000) INFORM2 =
0x12345678 (no LPM boot), INFORM3 = 0x12345674 (REBOOT_MODE_RECOVERY), then
SWRESET = 1, so S-Boot starts TWRP. PC side: twrp-write/auto.py (backup,
flash BOOT with read-back sha256, script, boot, wait, pull log + PNGs, run).
present() now also logs every new layer geometry (was the first 16 swaps).

Autopilot round 1 (kernel 78610c2): the whole loop works unattended (script,
17 shots, self-reboot into TWRP after 225 s). Power menu opens fine (black
behind the slider instead of a blur). Garbage at the screen's top left
("Wedr" = part of the lock-screen date, icon strips, cyan/red boxes with
dots); swaps are always one full-screen layer, so it is in the GPU-rendered
frame, not the panel copy. Wake: black, then the old home screen, then
the lock screen at ~3 s.
Round 2 (4b0d6ec, sweetgl b95b358f): folders and Control Center blur fine;
doubled (white, larger, shifted) lock-screen clock and date right after a
wake, with js0 INSTR_INVALID_PC (0x50) fragment faults on every frame then;
no incomplete framebuffers (that theory is out). CA sends its first frame
1.0-3.2 s after "display on". sweetnoexec works (bluetoothd, fairplayd.H2,
nanotimekitcompaniond, the three speech AUs refused).
Cause of the 0x50 faults: Midgard's shader PC is 24 bits; a fragment shader
and the blend shader it jumps to must share the upper address bits (Linux
panfrost keeps executable BOs inside 16 MiB; Mesa saw INSTR_INVALID_PC "when
blend shader BOs were allocated far apart"). SweetMali ignored Mesa's
PANFROST_BO_NOEXEC flag and the first-fit allocator spread shader BOs over
1 GB of VA. 0122: executable BOs in one window 0x0f000000-0x10000000
(16 KB granules), T720 SHADER_CONFIG errata (TEXGRD flags, LS attr check
off, as panfrost_gpu_init_quirks), CMU_MIF PLLs logged.
Speed (round 2 log): panel copy 39-44 ms/frame in backboardd's swap (sys
CPU ~1 s per 2 s), GPU ~54 ms/frame on blur-heavy screens (~12 fragment
jobs a frame), 7.8 CA flushes/s. 0125: the fit scale runs on 4 CPUs in a
tight loop (no per-pixel checks), each band invalidating its own source
rows; the swap hands the frame to the present thread and only the next
swap waits for it (CA alternates two surfaces); "N frames/10 s, swaps
waited" in the SWEET MEM line. Boot-arg sweetfb_wake_ms=2500.
Generators now in the repo: a510f/xnu/gen (gen.sh for 0125/0126,
mali_patch.py for 0122). PC: twrp-write/auto.py (+ gl command for the
in-place sweetgl write), dl_artifact.py (git's saved GitHub login).

## 2026-11-15: rounds 3-5, GPU job queue (handoff)

Round 3 (0839350) hung right after the G3D clock change on the first GPU
job: the new read of CMU_MIF (0x10430000) locks the bus. Read removed
(9ef44df). Round 3 again (9ef44df): no hang, zero GPU job errors (the
16 MiB shader window fixed the 0x50 faults), doubled clock and top-left
garbage gone. Speed 4-11 frames/s, GPU busy 1.1-1.4 s per 2 s on blur
screens. Wake took ~3 s because sweetfb_wake_ms=2500 held a frame that
was ready at ~1 s; now 1000 (lock screen at 1.3 s in round 5).

Watchdog (0110, f0812f5): SoC WDT 0x101B0000 (s3c2410 style, pclk_wdt =
CMU_PERI 0x139F0000 +0x900 bit 1, PMU 0x408/0x40C bits 23/24) armed while
a script runs, INFORM2/3 preset to recovery. Round 4: the boot running the
script died ~30 s in (log overwritten), the next boot came up normally
(INFORM preset did not survive / was ignored) and the 60 s fail-safe sent
it to TWRP. Guess: kicks do not reach the counter or the clock is far
faster than 66 MHz. e23e02d logs the count left at each kick; sweetwdt=2
counts without resetting. Boot-args now sweetwdt=0.

GPU job queue (932e742): SweetMali sel 17 SUBMIT_ASYNC / 18 WAIT_SEQ, a
worker runs jobs in order, BO frees and sel 13 drain the queue, completion
polled 20 ms before sleeping, "SWEET MALI: queue" stats every 2 s. Panel
copy (present) and IOSurface trapLock wait for queued jobs. sweetgl
(sha 8115dcdc..., in place): per-bo / per-syncobj / per-sync-file
sequence numbers, real WAIT_BO and syncobj waits. Off switches:
sweetmali_async=0, SWEETGL_SYNC=1. Round 5 (repack 43703923637 of 932e742
+ that sweetgl): no hang, all screens correct, queue up to 30 deep, but
pairs of DATA_INVALID_FAULT (0x58) vertex+fragment jobs at each activity
start (12-14 per 2 s). Cause (likely): the dsb before the job ran on the
worker's CPU, not on the CPU whose write-combined descriptor writes it
must drain. e23e02d adds dsb sy in sel 17 on the submitting CPU. Next:
flash e23e02d (with sweetwdt=2 for the watchdog numbers), round 6.

## 2026-11-15 (later): rounds 6-25, handoff

Fixed and verified on the phone (screenshots/bursts in twrp-write/pulled):
- App Library header black when scrolled: CA's variable blur clears S's
  framebuffer before each 0x26 mip pass (on Apple GPUs that targets the next
  mip level); with one level the clears wiped S. sweetgl (adapt.py) makes
  the 0x27 blur read the texture S was copied from (copy_src_of). Round 22.
  (Rounds 10-17 chased an early-boot variable blur by mistake; the trace
  windows (SWEETGL_TRACE=N, now on the 1194x1164 viewport) found the real one.)
- Startup blink (half-drawn lock screen, off, on): boot hold, the first
  display-on's frames wait up to sweetfb_boot_hold_ms (8000). Round 19.
- Screen-off fade: steps start at once, every 2 vsyncs; dimmed in the fast
  parallel copy (job.dim); fade keeps refs to the last surfaces (fFadeSurf)
  and ignores swaps that show no surface (CA sends one before display off).
  Round 25 burst: 114 -> 55 -> 11 -> 0 over ~120 ms.
- Crash after Settings (rounds 9-11): my fault recorder's ml_io_map left a
  kernel mapping on bo pages (pmap_assert_free). Reads use phystokv now.
- Crash at app exit (user photo): pmap_remove_options invalid range: the
  macOS-target arm64_pmap_max_offset_default (128 TB) exceeds 4K-page user
  VA (T0SZ_BOOT 26 -> 2^38). Patch 0127 sets it to 2^(64-T0SZ_BOOT).
- Kernel builds: ccache (Xcode clang wrapped) 99.9% hits, ~12 min per run.
- Keybag sel 8/32 now succeed (the passcode screen after the power menu
  still shows: iOS thinks a passcode is set; one home press dismisses it).
- Autopilot: 'burst TAG N MS' (N frames at 1/8 size, MS apart).

Measured (rounds 13-16): G3D 400 MHz is ~40% slower than 668 (GPU-bound,
not memory-bound here, unlike orhunnx/ios-a5xelte); the GPU job queue gives
~25% more frames than synchronous submits. Kept: 668 MHz + queue.

Watchdog: arming killed the boot when PMU bit 24 (APL_WDTRESET) was
unmasked; count-only mode works, the counter runs at ~2 kHz (66 MHz/256/128)
and kicks reach it. Full mode now unmasks bit 23 only: untested. sweetwdt=2.

Open: queued GPU jobs fail with DATA_INVALID (0x58) in bursts at gesture
starts (~10-20 per run; 0 with synchronous submits). Ruled out: Mesa BO
cache (nocache), overruns (64 KB guard gaps: no MMU faults), submitter dsb,
busy-bo swap path (WAITBO_BLOCK), GPU timing (2 ms pause), retry after the
reset (fails every time). The first 64 bytes of the pool bo (the FBD) are
unchanged between submit and failure; round 26 compares 1 KB.
Next: GPU fix, then cheaper blur (downsample first), CPU profiling.

## 2026-11-15 (night): rounds 26-39, handoff

Fixed and verified on the phone (twrp-write/out/rNN: screenshots + log.txt):
- App exit crash: 0127 user VA limit (see above). Round 26+.
- App Library header blur: held clears (pend_clear) + private mipmapped copy
  for the 0x27 variable blur; 0x26 mip draws skipped (sgl_skip_draw); blur
  direction flipped (SWEETGL_VBLUR_FLIP, default 1). Rounds 29-33.
- Thin full-width line under the App Library search field (scrolled, output
  row 281, ~20% darker): the backdrop's edge row was partly transparent;
  sgl_vblur now un-premultiplies samples with alpha > .02 and makes them
  opaque. Round 37 (sweetgl 6c5240a, region sha b1786b9f...).
- Passcode screen after the power menu's Cancel: SpringBoard sends keybag
  sel 32, then sel 8 (lock). Fixed by 0128 (ss = 0x6: keybag_state_no_pin)
  + 0130 (sls = 3 = kMobileKeyBagDisabled). Round 38: Cancel -> home screen.
  0129 logs SpringBoard's keybag calls (first 400) and all failed calls.
- Screen-off fade: 7 eased steps (80..5%) + black, every 3 vsyncs, ~0.38 s
  (dim is now a multiply: 256 - brightness). Round 38 log: steps at +23 ..
  +378 ms.
- GPU DATA_INVALID failures: 0 in rounds 36, 37, 38 (were ~12 per run; the
  1056x1068 variable-blur surface's jobs; gone since the 0x26 draws are not
  sent). 0122 logs failed jobs' tiler context in their own 12 entries.

Speed (round 39, 37f02ab, a510f-ios-boot-r39.tar): CPU 1.4 GHz
(a510fcpufreq=1400: table_cpu P4 M216 S0, 1.21875 V vsel 0x83, DIV_CPU_1
0x77). Frame time was ~90 ms of which ~18 ms GPU wait (finish), so CPU-bound
in backboardd. Round 38 baseline, home swipes: 134 fragment jobs / 2 s, GPU
busy 1298 ms. No thermal throttling exists: watch it. Revert: boot-arg 1200.

Next: compare round 39 speed; further speed (cheaper dock/folder/CC blurs,
CPU profile of backboardd, max GPU job 49 ms at 1242x2208).

Round 39 result: CPU 1404 MHz confirmed (vsel 0x83 read back), but home
swipes unchanged (127 vs 134 fragment jobs / 2 s), Spotlight +19%, and 14
DATA_INVALID failures back (FBD 042b041f, at the first swipe). Plan: back to
a510fcpufreq=1200; speed work on the GPU side (49 ms job at 1242x2208,
CPU/GPU overlap in backboardd's finish).

User's list for tomorrow (2026-11-16):
- App switcher (double home press): some app cards show no preview
  (snapshot), and the background behind the cards is black instead of the
  blurred home screen/wallpaper iOS shows.
- Speed (round 40, see above).
- Weather widget gradient shows ~9 color bands instead of a smooth
  gradient. Suspects: a low-precision path (gradient texture in a 4/5-bit
  format, lowp shader math, nearest filtering of a small gradient LUT, or no
  dithering where CA expects it). Capture full-res strips of the widget first.

## 2026-11-16: rounds 40-47 (switcher, gradient, speed profiling)

- Weather widget banding: CA's color-matching shader (colorP0, 32x1024
  RGBA16F LUT) looked up at mediump; shaders with colorP0 now highp (b571894).
  Not verifiable from 16-bit screenshots: user to check by eye.
- Shots/strips are RGB565 (sweet_mmc): cannot measure 8-bit banding.
- App switcher: double home press is lost while sweetgl traces (TRACE on every
  draw); SWEETGL_TRACE=N now leaves tracing off until N s (db9359e), boot-args
  SWEETGL_TRACE=140. Background: black fill, one opaque full-screen texture
  (black), 25% black dim. Cards of apps not opened since boot are blank: the
  snapshot JPEG path needs AppleJPEGDriver (missing). Stand-in published in
  0126 (logs calls): SpringBoard opens it but makes no call (round 45).
- Folder icon (page 2 Utilities) has no frosted square; the open folder has
  no panel either. Guess: the folder material, the switcher background and
  the missing panel all use the pre-blurred wallpaper image (PosterBoard /
  CollectionsPoster), the dock's live backdrop works.
- CPU profiler (0131, autopilot 'prof SECONDS'; twrp-write/dsc_sym.py names
  shared-cache PCs from the phone's cache over TWRP): CPUs ~95% busy during
  swipes; SpringBoard ~150% of a core, CalendarWidgetExtension ~70%,
  WeatherWidget ~70%, vmd ~35%, CollectionsPoster ~25%, backboardd ~25%.
  Leafs mostly objc_msgSend; ba0c5f8 adds user call stacks (frame pointers).
- backboardd's top kernel cost was SweetMali's per-job 8 KB fingerprint
  (mali_peek): now off unless sweetmali_fp=1 (f900742).
- Calendar was the epoch every boot (status bar 4:02 PM Dec 31 1969): kernel
  sets it to the patch time if earlier (88d85e2). Did not stop the CPU hogs.
- GitHub macOS runners (arm64 and Intel) were often unavailable (jobs
  cancelled after 15 min "not acquired"); re-run via the API.
- SD card idea (user): storage is not the bottleneck (RAM ~35 MB free, CPU);
  possible later as extra file storage (same dw_mmc controller family).

## 2026-11-16 (evening): rounds 48-52, pause

On the phone (TWRP, boot 66): boot a510f-ios-boot-r51b.tar (44deecc) +
sweetgl 3aec108 (glFlush) — boots fine, boot screen works (bar, no logo yet).
Pushed, NOT built/tested: edff59d (round 52).

- Round 48: my round 46 texture note read 4 bytes/pixel of A8 uploads:
  backboardd SIGSEGV at boot -> SpringBoard restart churn. Fixed d196b32.
- Round 49: vmd (visual voicemail; loops on CoreTelephony) not started;
  WeatherWidget/CalendarWidget/MusicWidgets/Collections+Weather+Photos
  posters at darwin background (kernel thread, a510f_prof.c, sweetbg=0 off).
  CPUs idle 4% -> 37%, SpringBoard 150% -> 59% of a core. Swipes still ~10 fps.
- Profiler symbols: twrp-write/dsc_sym.py (exported), dsc_localsyms.py
  (QuartzCore/IOKit local names from .symbols over TWRP). backboardd time:
  CA::OGL draws -> io_connect -> bo_new/bo_make (imports), CA updater.
- Round 50/51: IOSurface resource cache 32 -> 192 entries (48 MB cap).
  Boot screen (sweetboot=1, 0132 + a510f_touch.c + fb done hook): first
  version panicked (ml_io_map of the framebuffer, kmem_alloc no space; user
  photo); now draws via sweet_fb_boot_canvas. Logo: auto.py logo FONT
  (U+F8FF of the phone's Helvetica.ttc) -> OTA last 384 sectors; the kernel's
  single 384-sector read failed (EINVAL > MAX_XFER_BLOCKS? no: 256 max) ->
  edff59d reads 64 at a time.
- glFlush instead of glFinish: finish wait 20 ms -> 0.1 ms but still ~10 fps
  (the kernel present waits for all queued jobs) and failed jobs came back
  (~14/2 s): reverted in edff59d (SWEETGL_FINISH=0 to flush).
- Refusing 420f surfaces to *Poster processes did not bring folder/switcher
  backgrounds (CollectionsPoster got killed, no RGB fallback): off in edff59d.
- The GPU is the frame limit: busy ~70%, ~65 ms of GPU work per frame,
  ~7 fragment jobs (render passes) per frame. edff59d logs GPU time per
  render target every 10 s ("GPU time by target"). Suspect: full-screen
  render passes from fbfetch emulation flushes and blur passes.
- Folder icon / open folder panel / switcher background: still missing.

Next (morning): build+flash edff59d, read "GPU time by target", cut render
passes (fbfetch blend modes with real GL blending where possible), folder
background trace, check the logo appears.

## 2026-11-17 (evening): rounds 53-61

On the phone (TWRP): boot a510f-ios-boot-r60.tar (63f8efe kernel run
44136980067, boot-args with SWEETGL_CADBG=150) + sweetgl 843711e (run
44131958636). Pushed for round 61 (building): see below.

- Rounds 53-58 (details in git log): autoscissor (passes cover drawn tiles
  only), 8 CPUs with no shim refresher, boot screen + logo, boot text mute
  (0132-0134), profiler with kernel callers, weather gradient colorP0 highp.
- Round 60 results (out/r60): swipes 12.2 fps (r58 11.4). Frames now wait on
  the GPU (swaps waited ~500 ms/10 s), GPU busy 50-65%, ~7 fragment passes a
  frame (4.6 at 1242x2208, ~6 ms each). backboardd CPU ~52 ms a frame for ~88
  draws (0.6 ms a draw). CPU surface locks are rare (6-33 per 10 s) and almost
  never wait: not a bottleneck. Failed GPU jobs happen with glFlush and
  glFinish alike.
- CA_PRINT_BACKDROPS/OFFSCREENS through stderr gave nothing (iOS 16 CA logs to
  os_log): SWEETGL_CADBG dropped from boot-args in round 61.
- Folder icon square / folder panel / switcher background (observation):
  SpringBoard scales CA snapshots with the software scaler right after asking
  for them (1242x2208 -> 621x1104 switcher cards; 1242x2208 -> 311x552 ->
  104x184, the wallpaper material chain). Guess: the scaler copied the source
  before the GPU finished it (empty -> transparent/black). Round 61: the
  scaler waits for the queued GPU work and logs "source N: K of 64 sampled
  pixels not 0".
- GitHub Intel macOS runners: jobs often wait 15 min and get cancelled
  (scratchpad rerunwait.py re-runs them). The kernel run's own recovery
  artifact already has the boot-args of its commit (no repack needed then).

Next: flash round 61, check the scaler source samples, the folder/switcher
screenshots; speed: per-draw CPU cost in backboardd (0.6 ms/draw) and the
full-screen pass count.

## 2026-11-17 (night): rounds 61-64, end of the speed work

On the phone (TWRP): boot a510f-ios-boot-r64.tar (2c87f43, kernel run
44160084662) + sweetgl 2c87f43 (run 44160084679).

- Round 61: the software scaler waits for the GPU before copying CA snapshots;
  the sources were never empty (64 of 64 samples). Folder/switcher unchanged.
- Round 62: CA_BACKDROP_SCALE=0.25 had no effect (pixel-identical).
  Recipes (MaterialKit, read over TWRP): folderLight = dockLight with
  backdropScale 0.125 (dock 0.25); folderExpanded 0.05. SpringBoard's blur
  qualities come from product lists (sbf_*GraphicsQuality, _currentProduct):
  iPhone10,2 gets full quality (UIKit _graphicsQuality returns 100).
- Round 63: probe over the folder icon (page 2): CA renders the folder's
  backdrop capture (184x184 target sampling the screen surface, blur chain
  82x142 ...) but no screen draw uses the result. CA samples display surfaces
  directly as textures for backdrops (no CopyTexSubImage). Probe budget ran
  out at 157 s (CA scissors every draw to the full screen): the open folder
  was not covered. CalendarWidgetExtension off: <= ~10% more frames (noise),
  back on.
- Round 64, native 1080p (sweetgl + kernel selector 19, nativeFit): display
  surfaces 2/4 (and 438) drawn at 1080x1920 and shown 1:1. Full-screen pass
  6.3 -> 5.1 ms, GPU busy down; swipes 99-141 frames/10 s (r63 118-131): the
  CPU side (backboardd ~50 ms a frame, SpringBoard) now limits as much as the
  GPU. Screenshots match round 61 (~1% pixels differ: clock, antialiasing).
  Off: SWEETGL_NATIVE=0 or sweetfb_native=0.

Next: Wi-Fi (see ideas.md); folder materials need a probe of the open folder
(budget per target, from 163 s).

## 2026-11-17 (late): paused, resume here

On the phone (TWRP): boot r66 repack (8016390, round-64 kernel) + sweetgl
f488b4b (round 65 probe). Building when paused (check, then flash both):
- kernel 5377e2e, run 44173157958: Wi-Fi step 1 (0135, a510f_wifi.c).
- sweetgl 568cbe2, run 44173625224: os_log interposer (round 67) + the
  -not_for_dyld_shared_cache link fix (7cdca6d failed to link without it).
Boot-args now: SWEETGL_CADBG=160, CA_PRINT_BACKDROPS=1, a510fwifi=200;
keepsyms, sweetfb_wake_ms and SGLP removed for room (restore later).

Folder findings (rounds 65-66):
- Open folder (160-200 s): no small render targets at all; the panel's
  material never reaches the GPU. SBFolderBackgroundView: effect = blur unless
  UIAccessibilityIsReduceTransparencyEnabled (then tint); the open folder's
  full-screen blur shows, so RT is off. Blur view = MTMaterialView
  (materialViewWithRecipeNamesByTraitCollection:..., group name
  SBFolderBackgroundViewBlurGroupName).
- CA_PRINT_* output goes to os_log, not stderr (rounds 60 and 66: nothing).
  Round 67 interposes _os_log_impl in backboardd and forwards QuartzCore's
  lines as "SWEETGL backboardd: ca: ..." from 160 s.

Wi-Fi: BCM43454 on DW-MMC 1 (0x13550000, SPI 246), WL_REG_ON gpd1-0 (TOP
pinctrl 0x139C0000 +0xe0), SDIO pins gpr2-0/1, gpr3-0..3 (FSYS pinctrl
0x13750000), clocks CMU_TOP 0x224/0x624/0xa00 bit 1, CMU_FSYS 0x800 bit 8,
0xa00 bit 6. Firmware bcmdhd_sta.bin + nvram_net.txt (a5xelte LineageOS
vendor repo, lineage-15.1) in E:/Claude/ref/wifi-fw (not in git). Step 1
logs "A510F WIFI:" at ~205 s: CMD5/3/7, CCCR, F1, ALP, chip id (expect
0x4345). Next: firmware download (step 2).

Round script: twrp-write/scripts/round66.txt (copy as round67 with a new header).

## 2026-11-18: Wi-Fi rounds 68-75, vibration

Vibration (works, user heard it): ERM motor on S2MPU03 LDO34 (reg 0x4F,
Samsung sec_vib VDD_MOTOR_3P3, board revs 3-7). a510f_vibrate(ms) in
a510f_touch.c (0135 hunk, gen/wifi/vib_touch.inc), switched by the touch
thread (owns the PMIC bus): 400 ms buzz at boot, 80 ms on every Home press.
iOS haptics do not reach it (iPhone 8 Plus uses a Taptic Engine through the
audio/haptics stack; only "Button Haptics Asset Interface" is looked up).

Wi-Fi (0135-a510f-wifi-sdio.patch, generated by gen/wifi/mk0135.py from
gen/wifi/a510f_wifi.c; boot-arg a510fwifi=200 runs it 200 s after boot):
- BCM43454 rev 6 (chipid 0x15b6a9be, 5 cores), CIS manufacturer 0x02d0
  card 0x4345, on DW-MMC 1 (0x13550000): clocks (CMU_TOP 0x224/0x624/0xa00
  bit 1, CMU_FSYS 0x800 bit 8, 0xa00 bit 6), pins gpr2/gpr3 func 2,
  WL_REG_ON gpd1-0. CMD5/3/7, CCCR, 4-bit, F1, ALP (CHIPCLKCSR 0x28 then
  0x21 = FORCE_HW_CLKREQ_OFF|FORCE_ALP; 0x20 alone dropped the clock).
- CMD53 byte mode works (1- and 4-bit), FIFO 64-bit = two 32-bit accesses.
- Never read a core's registers while it is in reset: reading the 802.11
  core (wrapper reset 1) hung the backplane (round 73) and every later read
  was 0 (rounds 72/73 "all zeros" were that). The EROM pointer 0x1810a000
  reads like wrapper registers; cores are found by wrapper state instead:
  slot 0 CC (io 1), 1 D11 (reset), 2 CR4 (io 0x21: CLK|CPUHALT), 4 SDIO (io
  1). CR4 corecap 0xb44: 4+4 banks, RAM 0x198000, 800 KiB.
- Firmware bcmdhd_sta.bin (617277 B) + nvram_net.txt in the last MiB of the
  sweetgl region (block 2268198, auto.py wifi; gl keeps it), network
  (wifi.txt, never in git) in OTA sector 100 "SWNET001"; read back by
  a510f_mmc_read() (new in sweet_mmc.c). Download takes 13.6 s; round 74:
  the first 64 bytes at 0x198000 read back different, other spots matched.
  Round 75 checks/rewrites the first 4 KiB.
- Step 3 code (SDPCM/BCDC over F2, mailbox FWREADY, WLC_GET_VERSION, ver,
  cur_etheraddr, WLC_UP) is in, not reached yet.

Wi-Fi rounds 76-78 (2026-11-18, midday):
- Round 76: firmware boots. Needed: HT requested before the download
  (CHIPCLKCSR 0x10, as brcmfmac clkctl CLK_AVAIL), 100 ms after the CR4 halt
  (the first 4 KiB written right after it were lost), FORCE_HT (0x02) after
  releasing the CR4 (ioctl 0x1). Then HT in 25 ms (csr 0xe1), last RAM word
  = sdpcm_shared 0x200494, F2 ready in 50 ms. Whole image + NVRAM verified.
- Since the firmware runs, F1 4-byte reads of the SDIO core registers
  (intstatus 0xc020, mailbox 0xc04c) get data CRC errors in 1- and 4-bit
  mode (cause open). Worked around: frames are polled on F2 directly.
- Round 77: firmware "wl0: Aug 25 2017 10:37:50 version 7.120.8 (C0
  Station/P2P feature) FWID 01-8f356674", WLC_GET_VERSION 2, MAC
  02:a5:10:f0:0b:3c (our NVRAM), WLC_UP OK.
- Round 78: escan found 5 networks (the user's 5 GHz network at -61 dBm,
  channel 42); join with the firmware supplicant (INFRA 1, AUTH 0, WSEC 4,
  sup_wpa 1, WPA_AUTH 0x80, WSEC_PMK passphrase, SET_SSID): AUTH event 3
  status 0, PSK_SUP event 46 status 6 (keyed): connected.
- Round 79 (building): data path on SDPCM channel 2 (BCDC data header 0x20)
  with tx credit, tested by an in-kernel DHCP exchange.
Next: an ifnet for iOS (BSD interface KPI), IP from DHCP, default route,
DNS; then Safari.

Wi-Fi rounds 79-82 (2026-11-18, afternoon):
- Round 79: data path (SDPCM channel 2, BCDC data header 0x20, tx credit
  from the received SW header) tested by an in-kernel DHCP exchange: ACK
  192.168.0.70/24, gateway 192.168.0.1, DNS 79.135.160.6, lease 3600 s.
- Round 80/81: en0 (ifnet_allocate/ifnet_attach, Ethernet family, XNU's
  ether_demux/ether_frameout; tx queue from wif_output, rx to ifnet_input,
  both on the Wi-Fi thread which owns SDIO), IPv4 attach + address + default
  route set from the kernel (sock_ioctl SIOCPROTOATTACH/SIOCSIFFLAGS/
  SIOCAIFADDR, RTM_ADD on a routing socket). Needed IFF_RUNNING (else
  ENETDOWN). BPF attached + taps. DNS over Wi-Fi through a kernel UDP
  socket: apple.com = 17.253.144.10 (round 81).
- IOKit stand-ins IOEthernetController/IOEthernetInterface (in
  SweetMali.cpp, a510f_net_publish) with configd's properties. configd did
  not adopt en0 (only lo0 in SWEET NET logs); /private/var/preferences is
  empty (no SystemConfiguration preferences ever written). Round 82 starts
  Wi-Fi 10 s after boot (a510fwifi=10) so en0 exists before configd.
- Open: F1 register reads get data CRC errors since the firmware runs;
  SDIO clock is still ciu/510 (~45 KB/s): raise it for real use.

Wi-Fi rounds 83-87 (2026-11-18, evening):
- Round 84: configd adopted en0 once an IONetworkStack stand-in existed
  (IONetworkStack + IONetworkStackUserClient in SweetMali.cpp; the user
  client logs configd's commands). configd sets the address and routes
  itself from then on. Safari launches and shows "not connected" without a
  network.
- TX drops after configd took over: the SDIO clock was ciu/510. Round 85:
  card clock divider 4 (checked with 8 chip-id reads, steps down to 16 on
  failure), tx queue 128.
- Round 85/86: F1 (backplane) CMD53 chunks raised from 64 to 512 bytes.
  Every 512-byte F1 write failed with a CRC error at every divider down to
  255: byte-mode transfers must not be longer than the function's block
  size, and F1's is 64 (FBR1 0x110/0x111). F2's is 512, so 512-byte F2
  frames are fine. Round 87 goes back to 64-byte F1 chunks and keeps the
  fast clock.
- Round 86: tapping Safari restarted SpringBoard (the user saw the spinner)
  with no crash report; memory was low (free 112 MB, wired 571 MB, 49
  surfaces = 185 MB). Likely a jetsam kill: 0136 now prints "A510F JETSAM:
  killing <name>[pid] band cause footprint" on the console.

Round 88 (2026-11-18): SpringBoard is not killed: "A510F EXIT: SpringBoard
rv 0x100 (status 1)", no signal, right after "Failed to decode CAPackage
with error (null)" when leaving Settings (home press). Round 89 prints the
exit() caller's backtrace. Wi-Fi: rejected headers were good frames longer
than f2_buf (0xb40 bytes, checksum ok); round 89: 4 KiB buffer, rxglom 0.

Folder materials (static look, 2026-11-18): recipes off the phone
(ref/recipes): folderLight = dockLight except backdropScale 0.125 (dock
0.25) and brightness 0.12; open-folder panel folderExpandedLight (scale
0.05); full-screen open-folder blur folderExpandedBackgroundHome (scale
0.25, works). So scale < 0.25 (or the folder backdrop groups) fails.
QuartzCore local symbols: ref/qc_localsyms.json (dsc_localsyms.py
QuartzCore), disassembler scratchpad qcdis.py. CA::OGL render of a
BackdropLayer (0x1882f3798) asks GLESContext::get(0x1d) (GLContext::get
returns 0 for it: only 0x11/0x1e and 8-15 are 1), so on GL it draws only
from the group's BackdropBuffer (group+0x30, buffer context == this one,
buffer+0x20 surface) and skips the layer otherwise (0x1882f43e8).
capture_backdrop (0x188318a64) fills that buffer only when the group's
+0x1b0 equals the renderer's pass id and for the last item of the group.
GL texture functions still NULL in tex_fragment_shaders (0x1d5b48a10 on
this phone): 0x19, 0x1c, 0x28, 0x33+.

## 2026-11-18 (evening): rounds 89-92

- SpringBoard exit(1) = ProactiveSupport -[_PASSqliteDefaultErrorHandler
  _handle_SQLITE_CORRUPT:...] (placeCorruptionMarker unless in-memory, then
  _abortDueToSqliteError -> exit). Round 90: a restart loop from
  -[ATXInformationStore _configureDatabase] (AppPredictionClient):
  /private/var/mobile/Library/DuetExpertCenter/_ATXInfoSuggestionStore.db.
  Round 91 deleted it once (user approved; boot-arg a510fatxreset=1, kernel
  unlink1 in the Wi-Fi thread, all -> 0); iOS recreated it, SpringBoard still
  exit(1)s twice per run (down from 11). No corruption marker was ever
  opened (0138 logs opens with "orrupt"): maybe an in-memory database. Round
  92 prints 30 frames for exit() callers (0043) to find the caller.
  Offline reads of the data volume are stale (journal not replayed).
- The autopilot's reset into recovery had no sync: 0110 now calls sync()
  first (round 90).
- Wi-Fi: rx superframes (glom descriptor + superframe) handled (round 90:
  1844 superframes, 4376 subframes; they were dropped before). Round 91: 234
  KB/s peak, Safari loads Google over HTTPS (screenshot 02211). Round 92
  tries 50 MHz (CCCR EHS) / 25 / 12.5 MHz with Samsung's sdr timing <3 0 2
  1> (CLKSEL drive 2 sample 1), logs data CRC errors per 30 s.
- RAM/CPU (round 92): the kernel refuses Spotlight index extensions (name
  has "Spotlight" and Extension/Indexer/Importer); a510fspotlight=1 allows.
  Boot-args are at 582 of 607 bytes (tools/mkpayload.py BOOT_LINE_LENGTH).
- Folders (round 92, sweetgl): held transparent clears (round 29) ran after
  copies/blits into the cleared texture and wiped captured backdrops; now a
  held clear runs before any copy/blit into a non-variable-blur texture.
- Boot screen (round 92, user list): no boot buzz; logo only, no custom bar;
  each newly shown buffer cleared; stops and clears when the display goes
  off (a510f_bootscreen_display from SweetFramebuffer). Logo scale: to be
  matched to iOS's logo from round 92's boot shots (auto.py logo FONT SIZE).

## 2026-11-18 (late): paused, resume here

On the phone (TWRP): BOOT = round 92 (E:\Claude\a510f-ios-boot-r92.tar,
kernel run 44381947045), sweetgl = round 92 (folder held-clear fix, run
44369589485, region sha d46bee0f...), OTA logo = iOS's own ProgressUI
apple-logo@3x~iphone.png at 169x206 (auto.py logoimg; never in git).
Building when paused: round 93 (8d030bf): logo centred, HFS defrag-on-open
off (0139), duetexpertd refused (boot-arg experiment) + its opens logged.
Next: flash round 93, run scripts/round92.txt as round 93 (boot shots),
check: SpringBoard exits gone with duetexpertd off? (all round 92 exits are
ATXInformationStore: _configureDatabase, addEngagementRecordForWidget via
logWidgetDidAppear); then the folder screenshots (fix untested: SpringBoard
was restarting at the folder step); logo size/position at the hand-off.
Round 92: Wi-Fi 25 MHz (no CCCR high speed), 0 data CRC errors; crashing
processes 44 -> 17 with the Spotlight block.

## 2026-11-19: rounds 93-94

- Round 93: duetexpertd refused -> worse (18 SpringBoard exits: one SIGSEGV
  at start, then exit(1) on every ATX store open: the store is corrupt on
  disk). Reverted. Boot logo now iOS's own (169x206, centred at y 962).
  XNU's progress meter (macOS style: MASTER.arm64.sweet is a macOS target)
  drew the thin line under the logo and kept drawing after display-off.
- Every boot waited 30 s in IOKitInitializeTime for IORTC (calendar came up
  "30"): 0141 skips it (sweetrtcwait=1 restores).
- Round 94 (d077d4a): 0141; 0140 XNU meter off; boot screen logo + 300x6
  iOS-style bar from start to end, early display-off finishes the bar and
  fades out; sweetgl in SpringBoard only registers SQLITE_CONFIG_LOG
  (a510fsbsql=1, SWEETGL_SQLLOG=1; lines "SWEETSQL ..." in the log) to get
  SQLite's own corruption reports; ATX store deleted once more
  (a510fatxreset=1, user approved; remove next round). User wants the
  permanent fix for the corruption, not auto-deleting.

Round 94 results (2026-11-19): boot 30 s shorter (no IORTC wait); logo + bar
from the first shot, bar finishes and fades at the early display-off. 0
SpringBoard exits (fresh ATX store). The open folder panel is back (sweetgl
held-clear fix); the folder icon square is still missing. SQLite's reports
(SWEETSQL lines): "unixShmMap-write(...applicationState.db-shm) - No space
left on device" / "database or disk is full": the iOS volume header says
70557 of 3782656 4 KiB blocks free (1.9%), under HFS's reserve for uid 501.
/private/var/tmp 917 MB = ~66 com.apple.posterkit.provider.path.* copies of
13.8 MB (poster extensions killed by check-in timeouts never clean up);
coresymbolicationd cache 284 MB (ReportCrash symbolicating every crash);
diagnostics 599 MB. hfsremote's on-disk chunk cache (twrp-write/hfscache)
made offline reads stale: move it aside before reading.
Round 95 (93847d7): per-boot cleanup (a510fclean, cl_thread in
a510f_wifi.c), ReportCrash refused, XNU meter never drawn. User asked for
SD card storage next.
Round 95 results: cleanup at 3.1 s into the root mount: 199 posterkit copies
(kept 2) = 2293 files, 661 MB, + coresymbolicationd 284 MB; volume free
1.009 GiB (7%). No SWEETSQL disk-full lines, 0 SpringBoard exits,
ReportCrash refused. Boot screen: logo + our bar only (no XNU meter line),
black after the early display-off. Next: SD card (dwmmc2 0x13560000 SPI 247,
gpr4-0..6 func 2 at FSYS pinctrl +0x80, card detect gpa3-1, clocks 204/210/
215/216, sdr timing <3 0 2 0>); folder icon square; switcher background.

## 2026-11-19 (evening): paused (user reinstalls the PC with CachyOS)

On the phone (TWRP): BOOT round 96 (E:\Claude\a510f-ios-boot-r96.tar), sweetgl
round 94 (region sha 735fbbc8...), OTA logo = iOS's own 169x206.
Building when paused: round 97 (run 44555108423): SD probe with the FSYS1
path gates (round 96: every mmc2 register read 0; LDO26 vmmc was off and
was switched on; card detect gpa3-1 level 0 without a card). No SD card in
the phone yet. Helper scripts (gh.py, rerunwait.py, joblog.py, dispatch.py,
qcdis.py, psdis.py, bb.py, ...) copied to E:\Claude\twrp-write\ci-tools
(not in git). Tools assume Windows paths (adb at W:\AdbPlatform,
E:/ paths): adjust after the switch to Linux.
Open: folder icon square, switcher background, SD card (block device +
file system), Wi-Fi interrupts/DMA, remove a510fsbsql when no longer needed.

## 2026-11-20: back on Linux (CachyOS), rounds 97-98

- PC reinstalled (Windows -> CachyOS). E:\Claude is now /mnt/dane2/Claude.
  twrp-write tools use plain `adb` (ADB env var overrides); auto.py restarts
  the adb server when the phone seems gone. Needs python-pillow and
  python-capstone.
- Linux and TWRP: with MTP on, the phone offers USB config 1 (MTP only) and
  refuses config 2 (MTP+ACM+ADB) with EPIPE, so there is no ADB. RECOVERY now
  holds an ADB-only TWRP (user approved): init.recovery.usb.rc's mtp,adb
  block sets `functions adb`. The original is in
  twrp-write/recovery-backup-twrp.img (sha a27437f8...), the new one is
  twrp-write/twrp-adbonly.img (sha fb1935f6...).
- Round 97 (kernel run 44555108423, sweetgl round 94): SD probe, no card.
  Stable: 0 SpringBoard exits, cleanup found nothing new. Wi-Fi connects (DHCP
  192.168.0.70). Folder icon square missing; open folder panel missing (round
  94 had a flat blue panel: timing-dependent); switcher background black.
  RAM: free 19-49 MB, wired up to 531 MB. During swipes CalendarWidgetExtension
  is the top CPU user.
- Round 98 (sweetgl run 44782763652, region sha f619ea3a..., kernel still
  r97): QuartzCore hooks at the BackdropLayer draw (render_subclass visitor,
  0x1882f3798) and capture_backdrop (0x188318a64) log "sweetgl: BD draw|cap"
  lines (layer size, group, pass ids, buffer, context, surface). capture only
  runs when group+0x1b0 == the renderer's pass id ([R+8]+0xe0); guess: the
  folder icon backdrop sits in a masked offscreen pass. Script
  twrp-write/scripts/round98.txt (Safari types apple.com: no favourites).
  Round 98 was running when the PC restarted: pull with
  `python3 auto.py pull out/r98`.

## 2026-11-20 (evening): rounds 99-105 (folder square, switcher, speed)

- Round 102 (sweetgl): surfaces whose pitch is not a multiple of 64 bytes were
  copied from CPU memory into the bound texture on every bind, so GPU renders
  into them were lost. Each such surface now has one GPU shadow resource shared
  by every bind (SWEETGL_SHADOW=0 turns it off). Fixed the **app switcher
  background** (was black). The folder square is still missing.
- Folder square (rounds 99-105, BDGL/BDCP/BDSH logs): QuartzCore captures and
  draws the folder backdrop ("ok"). The colour is lost in the first capture
  step: the program is CA's luminanceCurve(s0, function_arg, color.a) (texture
  function 0x31, folderLight's luminance curve) and it has no sampler, so s0 =
  0 -> grey p.w (0x26) with alpha 0. CA's GLSL for it:
  `x = dot(s0.rgb, (.2125,.7154,.0721)); x = clamp(((p.x*x+p.y)*x+p.z)*x+p.w);
  vec4(mix(s0.rgb, vec3(x), a), s0.a)`. The tex_fragment_shaders table is read
  from local dsc pieces at 0x1d5b48a10 (phone); 0x14/0x19/0x1c/0x26-0x28/0x2d/
  0x33+ are NULL. Round 105 (sweetgl run 44808891411) dumps the program's full
  source to find why s0 is not sampled. The first 105 build failed on a newline
  escape; 44808891411 is the fixed one.
- Speed: round 101 (kernel: a present waits only for its own frame) made no
  difference (~150 frames/10 s). Round 102 kernel GPU idle split: idle =
  "queue empty" (0.7-1 s per 2 s), g_lock wait ~0, so backboardd starves the
  GPU. backboardd's samples are mostly in mach_msg2_trap (kernel, IOKit calls)
  plus K 0xfffffff00743ec64 (top). The kernel symbol lookup workflow
  (.github/workflows/a510f-ksym.yml) is committed on the local branch
  `ksym-wip` only: pushing workflow files needs `gh auth refresh -s workflow`.
- Screenshots of every round: /mnt/dane2/Claude/Screenshots/round N (auto.py
  pull copies them). Round runner: twrp-write/ci-tools/glround.sh SWEETGL_RUN
  ROUND [KERNEL_RUN] (kernel -> boot tar -> flash; sweetgl -> install; run).
  On the phone now: kernel round 102 (a510f-ios-boot-r102.tar), sweetgl round
  104.

## 2026-12-18/19: rounds 106-112 (speed, 30 fps goal)

Goal (user): steady 30 fps home-screen swipes. Round 110: ~11-15 fps.
- 0142/0145 VM and surface logs; 0146 surface zombies keep only the state
  page (free RAM after Safari 20-50 -> 241 MB). 0131 background throttle
  starts 20 s after boot (extension kill loops gone). CPU 1400 MHz (r109).
- Round 108 GPU bo pool (exact size). Round 110 tried Mesa's 2x range
  matching: more GPU faults, no gain -> reverted (daa1ac4, kernel run
  50389130387 = a510f-ios-boot-r112.tar).
- Round 111 (branch a510f-nofit, deleted): sweetfb_fit=0 gave NO fps gain.
  The CPU fit scale is not the bottleneck.
- Native 1080x1920 is ALREADY how the screen is drawn: round 64's path
  (sweetgl NAT_W, "surface N drawn at 1080x1920 (native 1080p)") is on.
  Rendering the whole ADT canvas at 1080x1920 would change iOS's layout
  (scale 3 -> 360x640 points), so it was not done.
- Round 110 per-target GPU time while swiping (10 s): 1080x1920 ~646 frag
  jobs, 3150 ms for ~150 frames = ~4 passes a frame at ~5 ms. That is
  roughly a full-screen load+store per pass. GPU busy 55-65%, the rest is
  backboardd CPU (~60 ms a frame).
- Round 112 (sweetgl run 50468950153, kernel r112 tar): MEASUREMENT. Mesa
  pan_job.c (mesa-fixup.py) counts each pass on targets >= 1M px by flush
  reason (+ the target that forced it), preload, clear, extent, draws.
  Log lines "sweetgl: PASS". Next: cut the cause (e.g. passes that end
  only because CA reads the screen for a backdrop could keep a small
  extent; "Texture barrier" ones are fbfetch).
- Round 113 kernel (c1b9f3f, run 50470535981): 0147 real date/time from the
  S2MPU03 RTC (I2C 0x06, Samsung rtc-sec.c map; read only). Check the
  "A510F RTC:" lines and the status-bar clock. Fields invalid or earlier
  than the build floor -> the build-time date stays. Round 113's GPU change
  waits for round 112's PASS lines.
- Round 112 RESULT (out/r112): 2990 frames, 5569 passes on the 1080x1920
  screen = 1.86 per frame (not 4: round 110's estimate counted vertex jobs).
  5567 of 5569 screen passes PRELOADED (CA never clears), 3071 full screen,
  average extent 60%. Reasons: "Gallium flush" (frame end) 3267; the rest
  are dependency flushes, mostly the 1194x1164 variable-blur target
  ping-ponging with the screen (screen read by it 330+66, screen flushed
  because it writes something the screen batch reads 323; its own passes
  428, mostly cleared). fps unchanged (~11-15 while swiping).
- Round 113 sweetgl (run 50474606145): no preload when a batch's first draw
  is an opaque quad over the whole target (eagl.c sgl_cover_note ->
  sweet_cover; Mesa pan_cmdstream.c sweet_cover_full checks the state;
  pan_job.c clears rts[0].preload). PASS header line counts "skipped the
  preload". SWEETGL_NOPRELOAD=0: off. Kernel = a510f-ios-boot-r113.tar.
  Next candidate: the 1194x1164 ping-pong (a copy-on-write rename of the
  texture the screen batch still reads would avoid those flushes).
- Round 113 RESULT (out/r113):
  - RTC (0147) works: I2C reads OK, valid fields, but the chip holds
    2015-01-02 08:30:36 UTC (Samsung's reset date 2015-01-01 + ~32 h). It
    lost its time at some point; build floor kept. Next: a time source
    (kernel NTP over Wi-Fi: a510f_wifi.c already does DNS over a kernel UDP
    socket), then WRITE the RTC (SEC..YEAR, UPDATE WUDR = bit 1 on S2MPU03)
    so later boots without Wi-Fi have the time. iOS's timed did not set the
    clock (status bar 10:01 Cupertino in both rounds = build floor).
  - No-preload: 914 of 5133 screen passes skipped it; GPU per screen
    fragment job 7.6 ms (r112 7.3), swipe frame gaps avg 65-77 ms (r112
    70-73): NO measurable gain. Screenshots: home/folders identical (<0.1%);
    Safari differs by page state (region banner), switcher background is
    the blurred home screen (r112: black) - not a regression. Kept on.
  - backboardd (r112 profile + SweetMali calls): BO_NEW (sel 10) costs
    0.4-1.5 s per 10 s while swiping, single calls up to 107 ms (bzero +
    dc_civac of the whole bo while backboardd waits; most are fresh, not
    pool hits). Kernel PCs: ml_set_interrupts_enabled (interrupts-off
    stretches), bzero, memcmp_zero, bo_new, FlushPoC, bo_make, gpu_unmap.
    Round 114: pre-zeroed bo pool filled by a background thread + per-call
    time split, to take allocation off backboardd's frame path.

## 2026-12-19: round 114 (kernel only, run 50480092906, boot tar a510f-ios-boot-r114.tar)

- Changes: SweetMali page tables/VA under their own lock (`g_mmu`) instead of
  the job lock `g_lock`; background thread with pre-zeroed spare memory for
  bo sizes that missed 2+ times in 3 s (<= 16 MB, `sweetmali_spare=0` off);
  BO_NEW time split every 10 s. Kernel SNTP to time.apple.com after the
  Wi-Fi DNS test (`a510fntp=0` off), then RTC write (WUDR) + read-back.
- Time: WORKS. "A510F NTP: 17.253.108.125 stratum 1, round trip 53 ms",
  "A510F RTC: write 2026-12-19 11:23:13 UTC: 0, read back = written". Status
  bar 03:24 Sat 19 = correct time in the Cupertino zone (user turned off
  Settings > Date & Time > Set Automatically; zone must be picked by hand).
  Next boots should read the right time from the RTC before Wi-Fi.
- BO_NEW over the whole round: r113 1447 calls 13.3 s, max 110 ms ->
  r114 1814 calls 4.6 s, max 49 ms. "mmu lock wait" was 0 every interval:
  the job lock was the big cost. Remaining split (busy 10 s): alloc ~137 ms,
  gpu map ~106, task map ~111, zero ~45, flush ~29; spares cover ~30-45%
  of fresh BO_NEWs; sizes vary a lot (16K-5.5M). BO_FREE max went to 87 ms
  (r113 28 ms): free() still drains the GPU queue when idleSeq unknown.
- Frames (SWEET FPS, whole round): r113 2597 frames avg gap 57.5 ms, 48%
  <= 34 ms; r114 3110 frames avg 52.2 ms, 56% <= 34 ms (r112 54.0 / 54%).
  Better but not 30 fps: ~1/3 of gaps still 67-250 ms.
- GPU job errors: same kinds as r113, fewer (82 vs 167). Screenshots OK;
  first switcher black background is old and intermittent (r100, 101, 108,
  109, 111, 112 too).
- Next candidates: user map (createMappingInTask) and gpu_map per BO_NEW
  -> keep spares GPU+task mapped (whole-bo reuse, not just memory); BO_FREE
  queue drain; the 1194x1164 blur target ping-pong flushes.

## 2026-12-19: round 115 (kernel only, run 50484088412, a510f-ios-boot-r115.tar)

- Changes: bo size steps (<=25% bigger) + pool hits one step up; pool 4 s /
  48 MB / 128 (1 s / 16 MB under 96 MB free); evicted/aged bos released on
  the spare thread; "pool/10 s" and "slow frame" logs (sweetmali_frame_mark
  from 0144 present). First build failed: the frame-stats edit dropped the
  `static uint64_t *g_l0;` line (restored).
- RTC: the next boot read 2026-12-19 12:06:23 UTC from the chip and set
  the calendar before Wi-Fi; NTP then corrected by ~2 s and rewrote it. The
  time survives reboots. User set the time zone to Warsaw by hand: status
  bar 13:08, correct.
- BO_FREE: 1070 ms -> 11 ms per round, max 87 ms -> 0.14 ms. Fixed.
- BO_NEW: 4.7 s (r114 4.6), pool hits up to 41 of 75-186 per 10 s. Free RAM
  while swiping is 14-41 MB, so the low-memory limit (16 MB, 1 s) is on
  almost always: drops by bytes/age, misses mostly "none". RAM, not the pool
  design, is the limit. Kept on (no harm).
- Frames: 2875, avg gap 53.3 ms (18.8 fps), 53% <= 34 ms (r114 19.2 fps,
  56%): same within noise.
- SLOW FRAMES (210 frames of 60-250 ms): backboardd's kernel calls are small
  (avg new 7.7 ms, wait 2.8, submit 1.2). Two kinds:
  * GPU-bound: 90-140 ms of GPU time in 25-50 jobs for one frame, jobs
    queued behind each other (sum of queue waits 1-3.7 s). THE GPU IS THE
    BOTTLENECK for swipe frames.
  * ~100 ms gaps with 4 jobs and ~0 GPU: a 10 Hz redraw while idle, not
    swipe frames.
- GPU clock 668 MHz, but the memory bus (MIF) stays low; the other A510F
  port (orhunnx/ios-a5xelte) got more fps at G3D 400 MHz than 668/800
  because MIF limits. Next: per-job GPU time by job type and target size,
  try G3D 400/533 MHz, look at MIF carefully (a CMU_MIF read once locked
  the bus, NOTES line ~1278).

## 2026-12-19: 30 fps analysis (home-screen swipe) and round 116

Goal: 30 fps (33.3 ms a frame) while swiping the home screen, keeping the
original look (blurs, transparency, native 1080x1920).

### The hardware, as it matters here

- Exynos 7580: 8x Cortex-A53 (in-order, dual-issue, small L2 per cluster
  of 4). Fine for parallel work, slow for one long serial thread: backboardd's
  render thread (CoreAnimation + Mesa + kernel calls) is the CPU critical path.
- Mali-T720 MP2 (Midgard, GPU_ID 0x0720): 2 shader cores, 1 tiler, ~1 pixel
  and ~1 bilinear texel per core per clock: ~1.34 Gpix/s at 668 MHz. One
  full 1080x1920 layer is 2.07 Mpx, so at most ~21 full-screen layer draws
  fit in 33 ms even with perfect efficiency. No AFBC, single-target FBD
  (SFBD), no hierarchical tiling. Job slots: JS0 fragment, JS1 vertex/tiler.
- G3D clock: PLL 534/668/734/800 MHz (BUCK4 1.1 V for >534) or the
  aclk_g3d_400 bus clock. DRAM (LPDDR3) is behind the MIF clock, which this
  port leaves where S-Boot set it; the other A510F port saw G3D 400 beat 668
  because of it (memory-starved), but our own November test had 400 ~40%
  slower (compute-bound then). MIF registers are dangerous (one CMU_MIF read
  locked the bus; a direct MIF write broke the PMIC I2C on the other port).
- Display: S6E3FA3 in MIPI command mode; DECON scans a physically contiguous
  buffer (ADD0 0x40800000, back buffer 0x41000000), the kernel triggers each
  vsync (60 Hz, ~500 MB/s of DRAM reads even when nothing changes).

### The frame pipeline

CA (backboardd) -> Mesa st/panfrost in sweetgl.dylib -> sweet_drm_pan.c
(DRM emulation over IOKit) -> SweetMali job queue (one worker, jobs strictly
one after another: VT(A), F(A), VT(B), F(B)...) -> present thread copies the
finished display surface into the DECON back buffer (avg 16 ms, pipelined:
swap N+1 waits for present N) -> flip.

### Measured budget (round 115, home swipes)

- Real swipe rate: 11-14 frames per second (~80 ms a frame). The round's
  18.8 fps average includes short idle frames.
- GPU: ~38 ms a frame on average, 65-91 ms on slow frames (25-33 jobs).
  1080x1920 screen: 1.86 passes a frame, ~13.3 ms per pass (VT+F);
  1194x1164 + 1056x1068 variable-blur chain ~6 ms; tiny Nx1 targets
  (backdrop statistics) 8-16 ms per 10 s window each. GPU busy 58-67%.
- backboardd CPU: ~42-55 ms a frame (user 400-460 ms + sys ~225 ms per s),
  ~100 draws a frame, ~75 SweetMali calls a frame (WAIT_SEQ 2900-4500 /
  10 s, SUBMIT_ASYNC 1700-2900). 32% of its samples in the kernel;
  _IOConnectCallScalarMethod 17% (~7 ms a frame), of which the SweetMali work
  itself is ~3 ms: ~4 ms a frame is Mach message overhead.
- swaps waited for the previous present 1.0-1.4 s per 10 s while swiping
  (~7 ms a frame).
- Failed GPU jobs (DATA_INVALID on the 1056x1068 tiler job, then its
  fragment job): 460 in r115 (82 in r114); each costs a hard stop, 1 ms
  sleep and a GPU reset, and a wrong blur that frame.
- Background: WeatherWidget, trustd, CalendarWidgetExtension, CacheDelete,
  mobileassetd take more CPU than backboardd during the first minutes;
  they also share the DRAM bandwidth.

So BOTH sides are ~2x too slow: GPU ~38 ms and CPU ~50 ms for a 33 ms
frame, and they only partly overlap.

### Levers, ranked (estimate a frame)

CPU (backboardd):
1. Kernel call overhead: IOConnectTrap + shared queue page (round 116):
   ~4-5 ms.
2. Present copy: let DECON scan CA's two display surfaces directly (flip,
   no 8 MB copy): ~7 ms of swap wait, 16 ms of present CPU and ~17 MB of
   DRAM traffic a frame. Needs contiguous memory for the display surfaces
   (carveout size?) or the DECON SYSMMU; DECON's line offset handles the
   1242-pixel surface stride. Research first.
3. Mesa CPU: glthread (Mesa work on a second core; the sailfish frontend
   stubs set_background_context, eagl.c entry points would need
   _mesa_glthread_finish) or trimming state validation: 10-20 ms.
4. Background daemons settle after a few minutes; measure late phases.

GPU:
1. Find what limits it: G3D 668/534/400 A/B in one boot (round 116). If
   time scales with the clock -> compute-bound (fewer/cheaper passes,
   overlap); if not -> DRAM-bound (cut bandwidth: present copy, DECON idle
   scanout, MIF later and carefully).
2. VT/F overlap: run VT(B) on JS1 while F(A) runs on JS0. Needs a tiler
   heap per batch in Mesa (the shared 32 MB heap is why it is serial now).
   Gain = the smaller of VT and F per pair; round 116 splits them.
3. Fix the failed jobs (round 116 logs the bo origin of FBD / polygon
   list / fault pointer; size steps and step-up pool hits are off again).
4. Fewer full-screen passes (1.86 a frame: backdrop reads force the
   ping-pong) and cheaper tiny statistics targets.
5. DECON trigger only on new frames: saves idle scanout bandwidth.

Honest expectation: 30 fps steady at native 1080x1920 with every blur is at
the edge of what this GPU does; it needs 1-3 on the CPU side and 1-3 on
the GPU side together. Each round measures before the next change.

### Round 116 (commit 23e0964; sweetgl run 50490856278, kernel run 50490856374)

- SweetMali: traps 0-3 (SUBMIT_ASYNC, WAIT_SEQ, BO_FREE, HELLO), counted as
  "sel" 20-23 in the calls line; queue page (done/submitted/failed seq)
  mapped read-only into each client; size steps + step-up hits off
  (`sweetmali_class=1` on); "GPU time by target" as "WxH f jobs/ms v
  jobs/ms"; "failed job ... FBD in bo ... (fresh/spare/pool/pool step
  up/import, handed out N ms before)"; runtime G3D clock from the autopilot's
  `g3d MHZ` with one "SWEET MALI phase N" line each (frames, avg gap,
  <= 34 ms, GPU fragment / vertex+tiler totals, failed, 1080x1920 job
  averages).
- sweetgl: traps + queue page when trap 3 answers; selectors otherwise;
  SWEETGL_TRAPS=0 off. Log line "sweetgl: kernel traps on, queue page
  mapped".
- Script twrp-write/scripts/round116.txt: round 115's steps, then after the
  switcher a clock block: 4 phases of 8 home swipes at 668, 534, 400, 668.

### Round 116 RESULT (out/r116; sweetgl run 50494181360 after two build fixes)

- Traps work ("kernel traps on (iokit_user_client_trap), queue page
  mapped"): SUBMIT trap 1300-1800 calls per 10 s in 9-12 ms (~7 us each,
  was ~55 us as a Mach message); WAIT polls are loads from the queue page
  (no calls); only 16-21 BLOCKING waits per 10 s remain, but they take
  0.7-1.8 s (45-90 ms each, max 150 ms).
- The iOS SDK marks IOConnectTrapN unavailable: sweetgl calls the Mach trap
  iokit_user_client_trap found with dlsym.
- G3D clock A/B (8 home swipes per phase, "SWEET MALI phase" lines):
  | MHz | fps (frames/11 s) | avg gap | 1080x1920 fragment pass | GPU/frame |
  | 668 | 16.6 / 18.5 | 51 / 46 ms | 13.2 ms | ~26 ms |
  | 534 | 14.8 | 57 ms | 15.9 ms | 32 ms |
  | 400 | 13.7 | 63 ms | 19.9 ms | 39 ms |
  Pass time scales ~90% with the clock: the GPU is COMPUTE-bound (shader /
  fill), not DRAM-bound. MIF is not the lever.
- Vertex/tiler jobs are only ~5% of GPU time (265 of 5100 ms per phase):
  VT/F overlap would gain almost nothing. Dropped.
- Frame ~ GPU time + ~22 ms at every clock: backboardd CPU ~38-45 ms a frame
  (user ~31, sys ~10-13) and the blocking waits are on the critical path.
  Present copy barely holds swaps now (swaps waited 163 ms / 10 s): the
  zero-copy present is lower priority than thought.
- Failed jobs per section like r115 (prof 212 vs 248, postkill 108 vs 120):
  not the traps, not the pool (FBD bos fresh, spare and pool alike). Nearly
  EVERY 1056x1068 batch fails (fragment 4-13 ms for 64-169 jobs per 10 s).
  Cause found in Mesa pan_tiler.c pan_choose_tile_size: tile = next_pow2(
  width / 63) rounds down, so 1056x1068 gets 16-pixel tiles = 66x67 tiles,
  over the "< 64 tiles each way" limit; every other target is within it.
- Round average 18.7 fps (r115 18.8) including the slow 534/400 phases.
- backboardd profile: mach_msg2_trap 1529 samples (r115 2031); the rest of
  its kernel time is other Mach messages (CA commits, IOSurface,
  IOMobileFramebuffer), not SweetMali. kernel_task (GPU worker polling)
  11k samples: busy-waits a core while the GPU runs.
- 10 Hz redraw while idle (100 ms frames with 4 jobs, ~0 GPU): not swipe
  frames; it inflates the round's average gap.

### Round 117 (sweetgl only; kernel stays r116)

- mesa-fixup.py: pan_choose_tile_size rounds width / 63 up (1056x1068 ->
  32-pixel tiles, 33x34; other sizes unchanged). Expect the failed-job
  counts to drop to ~0 and the 1056x1068 blur to be drawn (it costs some
  real GPU time now).
- sweetgl: "sweetgl: WAIT N ms bo|syncobj|other K KB, J jobs ahead | callers"
  for each blocking wait >= 5 ms (first 60), "blocking waits >= 5 ms/10 s"
  totals. Callers are image+offset; name sweetgl offsets with the unpadded
  dylib of the CI artifact.
- Script round117.txt: as 116 with two 668 MHz phases instead of the clock
  steps.

### Round 117 RESULT (out/r117, sweetgl run 50497595287)

- Mesa tile fix: 0 failed GPU jobs in the whole round (r116: 800+ in the
  clock block alone). Screenshots fine (home, folder blur).
- Round average 20.9 fps, 60% of gaps <= 34 ms (r116 18.7 / 52% with slow
  clock phases, r115 18.8 / 53%). 668 MHz phases: 190 and 203 frames in
  11.1 s (17.1 / 18.3 fps, gaps 49 / 46 ms): like r116's 668 phases; the
  1056x1068 blur now really draws (+~250 ms GPU per phase).
- Blocking waits named (sweetgl offsets via llvm-symbolizer on the unpadded
  dylib of the artifact):
  * syncobj, ALL 44 logged: CoreAnimation's own glFinish (st_glFinish ->
    panfrost_fence_finish) from one QuartzCore call site in its run loop,
    7-31 jobs ahead, 14-80 ms; 0.1-0.75 s per 10 s while swiping.
  * bo (11 MB = the 1242x2208 display surface): sweetgl's own round-99
    backdrop probe sgl_bd_tex -> glReadPixels (debug leftover), 4-10 / 10 s.
  * sgl_Flush's glFinish: avg 56-146 us (CA's glFinish drained it first).

### Round 118 (sweetgl only, kernel r116)

- glFinish (new dispatch wrapper sgl_Finish) and glFlush (sgl_Flush) hand
  the batch to the queue without waiting; SWEETGL_GLFINISH=1 /
  SWEETGL_FINISH=1 wait. Backdrop probes off (SWEETGL_BDPROBE=1 on).

### Round 118 RESULT (out/r118, sweetgl run 50501105733, kernel r116)

- No change: 668 MHz phases 195 / 197 frames per 11.1 s (r117 190 / 203),
  GPU fragment ~5.1-5.2 s per phase (GPU busy ~49%), 0 failed jobs.
- The new sgl_Finish never ran ("glFinish flushes" never logged): CA does
  not call glFinish. Disassembly of QuartzCore+0x1828e4 (bytes read from
  the phone's shared cache through TWRP): a loop of
  `blr [dispatch + 0xeb8]` = slot 470 glFinishObjectAPPLE(GL_TEXTURE 0x1702,
  name) over a texture's names (else IOSurfaceLock/Unlock of its surface).
  sailfish implements FinishObjectAPPLE (and TestObjectAPPLE) as a whole
  glFinish: syncobj waits 3-27 per 10 s, 0.14-0.82 s per 10 s.
- Bigger: "swaps waited" 2.0-2.1 s per 10 s while swiping (~10 ms a
  frame). The swap of frame N+1 waits for the present of N = GPU of N + the
  panel copy. The native 1080x1920 copy ("scale 13 ms" per present) ran on
  ONE CPU (dc civac of 9.8 MB, then 1920 row memcpys into write-combined
  DECON memory); only the fit (non-native) path used the 4 workers.
- Per swipe frame (48 ms): backboardd CPU ~39 ms over all threads
  (user ~1000 + sys ~400 ms per 2 s), swap waits ~10 ms, FinishObject
  waits ~4 ms.
- CalendarWidgetExtension uses a whole core in every profile since r112
  (~16k ticks, ~20% of all samples); throttled to darwin background, not
  yet explained.

### Round 119 (kernel + sweetgl)

- 0125: the native 1:1 copy on the 4 fit workers (`sweet_fit_band` with
  `col` NULL: each band drops its source lines and copies its rows).
- sweetgl: glFinishObjectAPPLE / glTestObjectAPPLE only submit
  (SWEETGL_OBJWAIT=1 waits); "sweetgl: OBJ /10 s" counts; "sweetgl:
  THREADS" per-thread CPU of backboardd every stats window.
- Next (round 120 plan): zero-copy present. DECON 7580 can scan any
  buffer (VIDW_ADD0 + VIDW_WHOLE_X/Y + VIDW_OFFSET_X/Y, shadow-protected);
  CA alternates two display surfaces (ids 2, 4; bpr 5120) and surface
  505 is only a texture. Plan: map the two render-target display surfaces'
  GPU bos onto DECON's two 8 MiB buffers with a tight pitch (Midgard
  linear needs only the component alignment, arch < 7; 1088 px = 4352 B
  keeps 64-byte rows and fits 8 MiB), present = flip, plus a GPU-queue
  guard so jobs writing a surface wait until DECON no longer scans it.

### Round 119 RESULT (sweetgl run 50505349089, xnu run 50505349129)

- 668 MHz phases: 187 / 199 frames in 11.1 s (17-18 fps, avg gap 47-50
  ms), 0 failed jobs; GPU fragment 5.6-5.7 s per phase (~50% busy),
  1080x1920 passes ~13 ms each.
- The 4-CPU native copy works: "scale" per present 13 ms -> 5.8 ms (flip
  wait ~3 ms). FinishObjectAPPLE now only submits (3-37 per 10 s, no
  blocking waits from it). But "swaps waited" stayed 1.5-2.4 s per 10 s
  while swiping: the present of frame N waits for frame N's GPU jobs
  (~29 ms of GPU a frame), and the swap of N+1 waits for that present.
- THREADS (per 2 s while swiping): coreanimation.display 900-1010 ms
  (sys 120-160), coreanimation.render 250-320 ms (sys 160-200), the rest
  < 100 ms each. With ~34 frames per 2 s: the GL (display) thread is
  ~28 ms CPU a frame, plus ~14 ms in the swap. GPU ~29 ms a frame. Both
  fit 30 fps IF they overlap; the swap wait serializes them.

### Round 120 (kernel + sweetgl)

- 0125: the swap no longer waits for the running present. At most one
  frame waits behind it (fQueued; presentFired shows it next), so the
  swap waits only when two frames are already in flight. Swapped,
  not yet copied display surfaces go in a small table (id + GPU job
  number of the swap); a present clears its surfaces once copied.
- 0122: display guard in the job worker. A fragment job naming a surface
  (trap 0 4th arg / sel 17 in[2]: up to two ids) waits while that
  surface has a pending copy from an EARLIER swap (pending seq < job
  seq), 100 ms at most; "display guard N = ms (timeouts)" in the queue
  log. No deadlock: a blocked job only waits for presents of frames
  swapped before it was queued, whose GPU jobs come earlier in order.
- sweetgl: imported IOSurfaces of 1080x1920x4 bytes and up remember their
  id; fragment submits name them.

### Round 120 RESULT (sweetgl run 50508713692, xnu run 50508713664)

- 0144 (frame pacing log) was SKIPPED by CI: the new fQueued member sat in
  its context (after fTSwapWait). No SWEET FPS lines, no phase frame
  counts, no slow-frame log. Everything else ran: 0 failed jobs, shots fine
  (no mixed frames seen), display guard 0-14 waits / 0-101 ms per 2 s, no
  timeouts. SWEET MEM: up to 188 frames/10 s (r119: 181), swaps still
  waited 1.2-2.0 s per 10 s while swiping (both frames in flight).
- GPU is the busy side while swiping: SWEET MALI queue windows show GPU
  busy 1.6-1.9 s per 2 s (80-95%) in r119 AND r120. The phase averages
  (~50%) include the pauses. In r119, many "slow frames" are ~100 ms
  frames with 4 GPU jobs and 0 ms GPU (a ~10 Hz animation between swipes),
  which pulled the phase "avg gap" to ~50 ms; SWEET FPS per second
  reached 20-25 in swipe seconds.

### Round 121 (kernel only; sweetgl stays r120)

- fQueued moved beside fPresentBusy; 0144 checked to apply on the
  generated 0125 (git apply --check).
- Phase report: "swipe frames" = presents with >= 10 GPU jobs since the
  last, 1-120 ms apart: count, fps, gap bins.
- 0131 profiler: 131072-slot table (r119 lost ~100k samples), 40 PCs and
  70 caller frames for backboardd; the profile now runs in a 3rd 668 MHz
  swipe phase (round121.txt), not 2 min after boot.

### Round 122 (sweetgl only, prepared during r121)

- GPU looks like the swipe limit (80-95% busy windows); a 1080x1920 pass
  costs ~13 ms though the panel is only ~1.5 ms of 1-cycle fill at
  668 MHz x 2 cores. Suspect: Midgard blend shaders (Mesa uses one when the
  format is not fixed-function blendable, e.g. half-float targets, or for
  several constants / alpha-to-one; "Midgard requires a blend shader even"
  for opaque output to such formats).
- Mesa pan_context.c panfrost_get_blend counts draws that take a blend
  shader by format / target size / equation: "sweetgl: BLENDSH" per stats
  window, first 24 combinations logged once ("BLENDSH new").

### Round 121 RESULT (xnu run 50512036752, sweetgl r120)

- 0144 applied again. Swipe frames (>= 10 GPU jobs): 16.6 / 16.9 / 17.9
  fps in the three 668 MHz phases; gaps mostly 51-67 ms (4 vsyncs), few
  <= 34 ms. The ~10 Hz frames are page 1's live Clock icon (second hand)
  + the Batteries widget page; they are cheap.
- GPU per 10 s while swiping: 1080x1920 ~300 fragment jobs ~4.0 s
  (13.5 ms each, 70%), 1194x1164 ~280 jobs ~1.25 s (4.4 ms, 22%),
  1056x1068 0.13-0.2 s; ~60 ms of GPU per swipe frame: GPU-bound.
- Screen passes per swipe frame ~2.5-3, nearly all preloaded; they end at
  frame end (Gallium flush) and when CA reads the screen for backdrops
  (161x282, 416x204, 184x184, 1056x1068 targets).
- Profile (3rd phase, 105 samples lost): Mesa's draw path (sgl_DrawElements
  inclusive) ~14% of backboardd CPU, u_vbuf_draw_vbo 8%, panfrost bo
  alloc 3%; most of the rest is QuartzCore (symbols redacted).

### Round 123 (kernel + sweetgl, prepared while r122 runs)

- 0122: shared queue page v2: each job's GPU us at job_us[seq % 1024].
- sweetgl: Mesa pan_job.c notes each pass (target, preload, clear,
  extent, draws, why it ended); the fragment submit keeps it with its seq;
  every stats window "sweetgl: PASSGPU" adds GPU time per pass kind.

### Round 122 RESULT (sweetgl run 50512478644, kernel r121)

- Swipe frames 16.6 / 17.4 / 17.0 fps (diagnostic only), 0 failed jobs.
- BLENDSH: blend shaders are used for two CA equations (pipe enums):
  rgb ADD src DST_ALPHA (4) dst INV_SRC_ALPHA (19) = premultiplied
  source-atop, on the 1194x1164 blur target (60-70 draws per 2 s while
  swiping) and on small targets (96x96, 64x96, 416x204, 352x471 ...);
  and src INV_DST_ALPHA (20) dst ONE (1) = destination-over on the
  1080x1920 screen (~20 per 2 s). Mesa (pan_blend.c) refuses DST_ALPHA as
  the source factor on arch < 6 and needs matching src/dst factors for
  fixed function, so both run a per-pixel blend shader on Midgard.

### Round 123 RESULT (sweetgl run 50514459655, xnu run 50514459687)

- Swipe frames 16.8 / 16.7 / 17.7 fps, 0 failed jobs.
- PASSGPU (per 2 s while swiping), the biggest cost by far:
  1080x1920 pre 0 clr 0 ext >=90% ~14 draws, ended "read by another
  target by 184x184": ~20 x 28 ms = 530-560 ms per 2 s, i.e. ~28 ms of
  a ~60 ms swipe frame for the FIRST screen pass (no preload: r113's
  opaque first quad works). Next: 1194x1164 clr ~4 draws 8.5 ms x 33 =
  ~275 ms; preloaded screen passes with 19-55 draws only 9-10 ms each;
  pre 0 passes with 64+ draws 36 ms. So a few early draws of each frame
  are very expensive (round 122: one full-screen destination-over blend
  shader draw per frame is a candidate).

### Round 124 (sweetgl only, kernel r123)

- Per-draw GPU profiler: 8 sessions (from 112 s, every 6 s, <= 70 screen
  draws or 400 ms): each 1080x1920 draw is followed by a flush; "DRAWPROF
  s#i" describes it (program, blend equation/factors, bbox, textures),
  "DRAWGPU s#i" gives its own fragment job's GPU time.

### Round 124 RESULT (sweetgl run 50517446587)

- Swipe frames 17.3 / 17.1 / 17.3 fps; 565 draws timed one per pass.
- A one-draw screen pass costs ~6 ms preloaded and ~3.5 ms without
  preload (storing 1080x1920 is ~3.3 ms, preloading ~2.5 ms), whatever the
  draw: each pass split is ~5 ms. The ~28 ms first pass of a swipe frame
  (14 draws) is store ~3.3 ms plus: four opaque full-screen fills (prog 3,
  overwritten by the wallpaper) ~2 ms, the gradient wallpaper with noise
  ~2.3 ms, three big IOSurface layers (1326x1160, 1271x1823, 1326x1326,
  ~1.7-2.8 ns/px) ~9 ms, the large widget's blur composite ~2.3 ms and
  the dock (1080x261 at the bottom: darkenSourceOver with noise, read by
  framebuffer fetch) ~4-6 ms = ~20 ns/px.
- Icon labels: a framebuffer-fetch program at 220x117 per label costs
  ~15 ns/px (~0.4 ms per label, ~5-6 ms per frame); icons themselves are
  cheap (~0.05 ms).
- Mesa's Midgard compiler puts a tile-buffer wait at the very start of
  every framebuffer-fetch shader (midgard_compile.c: TARGET_TILEBUF_WAIT
  before the whole body), so no texture fetch overlaps the wait.

### Round 125 (sweetgl only, kernel r123)

- Profiler sessions start at a screen draw and then take every target
  (blur passes too), 140 draws / 600 ms; each DRAWPROF line adds the
  compiled fragment shader's Midgard stats (instructions, bundles, work
  registers, threads, spills, fbread/discard/early-z/blend shader), and
  each program's fragment source is logged once ("FSRC").

### HANDOFF (2026-12-19, session ended mid-round 125)

- Round 125 (commit 1881005, sweetgl run 50521488020) was running on the
  phone via `glround.sh 50521488020 125`; results in
  twrp-write/out/r125/log.txt (rerun the same command if missing).
- Next: join "DRAWPROF s#i" (now with "| fs inst bund reg thr spill
  fbread blendsh") with "DRAWGPU s#i"; read "FSRC <prog>" sources; pick
  the fix. Leading candidate: Midgard framebuffer-fetch shaders (dock,
  labels): midgard_compile.c emits TARGET_TILEBUF_WAIT alone in block 0
  before the whole body; move it to just before the first load_output
  (wait branch ends the block, schedule_barrier, then ld_tilebuffer), and
  sink load_output / hoist independent texture fetches above it. Others:
  pass splits (~5 ms each), no CRC on imported screen surfaces, 4
  redundant opaque full-screen fills per frame (~2 ms).

### Round 125 RESULT (sweetgl run 50521488020, kernel r123; rerun 2026-12-20)

- The first run never happened: the PC's gh token had expired (artifact
  download 401). Rerun after `gh auth login`.
- Swipe frames 17.2 / 16.9 / 16.7 fps (diagnostic: profiler sessions on).
- A one-draw screen pass costs ~5.5 ms preloaded and ~3.5 ms without
  preload; a draw's own cost is DRAWGPU minus that (tools: drawjoin.py /
  sess.py in the session scratchpad, not kept).
- One swipe frame's first screen pass (~28 ms in r123) adds up as: four
  opaque full-screen fills (prog 3) ~2 ms, wallpaper (prog 15) ~2.1 ms,
  noise overlay ~0.3 ms, three big GPU-shadow layers drawn twice each
  (prog 5 + prog 30; 1326x1160 at 1080x867 is minified, 4.8 ns/px;
  1271x1823 and 1326x1326 ~1.7-2 ns/px) ~11 ms, the large widget from the
  1194x1164 target ~2 ms, the dock (prog 19: darkenSourceOver by
  framebuffer fetch + noise, 1080x261) ~7 ms = ~25 ns/px, store ~3.3 ms.
- Framebuffer-fetch programs (labels prog 53, dock prog 19, small 96x96 /
  33x36 ones) cost 16-25 ns/px; plain texture draws 2-5 ns/px. All CA
  fragment shaders are tiny (7-44 instructions, 2-4 work registers, full
  thread count, no spills), so shader length is not the problem.
- The 1194x1164 blur target's source-atop draw (prog 17, `vec4(t0.rgb, 1.)`
  so Sa = 1: result = S * Da) needs a blend shader on Midgard (Mesa refuses
  DST_ALPHA as a source factor on arch < 6): ~3.5 ms in a real pass, ~7 ms
  profiled. Blend-shader draws also forced >= 8 work registers.

### Round 126 (sweetgl only, kernel r123)

- Midgard compiler (mesa-fixup.py): in each block, work that does not
  depend on a framebuffer read (load_output) moves in front of the first
  read, and the tile buffer wait is emitted alone in a block just before
  that read instead of at the very start of the shader.
- Blend-shader draws: work register count = max(fragment shader, blend
  shader) instead of max(fragment shader, 8).
- Expect: prog 53 / prog 19 ns/px down, prog 17 cheaper; same image.

### Round 126 RESULT

- Swipe frames 17.2 / 17.6 / 17.2 fps (r125: 17.2 / 16.9 / 16.7): within
  noise. Profiled prog 53 3.6 -> 4.0 ms a draw, prog 19 10.7 -> 11.5 ms:
  the tile-buffer wait position is not what makes framebuffer-fetch
  programs slow. Kept (no harm); same image.

### Round 127 (sweetgl only, kernel r123)

- Mesa (mesa-fixup.py, pan_cmdstream.c v4/v5): a batch records the tiler
  jobs of its color-only draws (no depth/stencil writes, queries, streamout
  or global writes); an opaque full cover (sweet_cover_full) turns all of
  them into NULL jobs (job type 1: they still resolve dependencies) and
  then skips the preload as before. "N hidden draws dropped" in PASS.
- eagl.c (adapt.py): cached image of the static start of the screen frame
  ("PFX"). A run starts at an opaque full-screen draw and follows the draws
  on its framebuffer (across draws to other targets) while they can be
  fingerprinted: program + link count, every uniform, sampled textures
  (uploads by counter, GPU shadows by seed, IOSurface imports <= 16 KiB by
  their bytes; never render or copy targets), client vertex data and
  indices, blend/mask/viewport/scissor/cull. Where a run first differs from
  the last frame's (>= 3 equal draws) the framebuffer is copied (blit) into
  a 1080x1920 texture, at most twice a second. A later run whose first
  draws have exactly those fingerprints gets an opaque full-screen draw of
  the copy right after them, which the Mesa change above turns into the
  only draw left of them. SWEETGL_PFX=0: off.
- Expect: swipe frames lose the wallpaper prefix (fills, prog 15, 38, the
  shadow layers that do not move), ~10-15 ms of GPU a frame; same image.

### Round 127 RESULT

- Build fix first (ca84f33): the forward declaration near the top of eagl.c
  used GLint before the GL headers.
- Swipe frames 18.9 / 19.6 / 19.1 fps (r126 17.2 / 17.6 / 17.2): the NULL
  jobs work (70-90 hidden draws dropped per 10 s window); same image
  (screenshot differences are clock, battery, scroll position).
- PFX: 0 runs: no full-screen draw was ever taken as a run start, and the
  round did not say why.
- Swipe-frame passes (r126 PASSGPU): first screen pass = 14 draws (fills,
  wallpaper, noise, shadows) ~28 ms with the preload skipped, read by a
  128x128 target; second screen pass ~50 draws ~10 ms; 1194x1164 widget
  target ~7.6 ms. The first pass is exactly what PFX is meant to replace.

### Round 128 (sweetgl only, kernel r123)

- PFX says why: once per program and check, "PFX full-screen draw starts no
  run: prog P, eagl.c line L (a b c)" / "PFX cut run: ..." (line numbers
  of the generated eagl.c; values: viewport, cover box, caps, attribute
  location/buffer/type, texture id/render target/flags...).
- Depth/stencil tests count only with a depth/stencil attachment (enabled
  without one they change nothing).

### Round 128 RESULT

- Swipe frames 19.4 / 19.8 / 19.5 fps (r127 18.9 / 19.6 / 19.1). Same image.
- PFX reasons: every logged refusal is right (other viewports, draws not
  covering the screen, blending). The screen's own full-screen draws (fills
  prog 3, wallpaper prog 15) are never logged: they are not marked as covers
  at all (sweet_cover.valid 0), so PFX never looks at them. round 127's
  70-90 dropped draws per 10 s are not the 4 fills of every frame either.
  sgl_cover_note (round 113) refuses non-affine matrices, w != 1 and z
  outside [-1, 1] without dividing by w; dp_bbox (profiler) divides by w
  and sees those draws as 1080x1920.

### Round 129 (sweetgl only, kernel r123)

- sgl_cover_note divides by w (every w > 0: a flat quad is still a quad on
  screen; z/w outside [-1, 1] still refused) and records the line of the
  check that refused a draw; PFX logs "full-screen draw not marked as a
  cover: prog P, eagl.c line L (values)" for draws dp_bbox sees covering
  1080x1920.
- Expect: the 4 fills dropped every frame (round 127 path), PFX runs on
  the screen; if not, the log says which check.

### Round 130 (sweetgl only, kernel r123; pushed while r129 ran)

- Audit of everything after the cover mark, so one round shows every
  remaining reason:
  - vertices hashed through the indices in draw order (what each drawn
    vertex holds), not the index values / first / memory position: a
    vertex ring would change those every frame;
  - IOSurface textures (GPU shadows 'h', imports 's') by surface and
    content, not by GL texture name;
  - the cache follows another GL context (at most 4 times) when its own
    has been quiet 2 s and the other draws a full screen;
  - "PFX run differs from the last frame's at draw i: prog P (last Q):
    vertices / uniforms / state / program / longer run, uniform NAME",
    once per program and kind;
  - captures at most 4 a second (was 2), first capture not tied to the
    clock's start.
- Host simulation (fake GL, scratchpad pfxt/sim2.c, not kept): swipe
  frames with the vertex ring: capture of the 8 static draws in frame 1,
  one copy instead of them from frame 2 on; still frames reuse it; a
  changed wallpaper uniform is never replayed (drawn normally); a second
  swipe re-captures within 3 frames.

### Round 129 RESULT

- Swipe frames 20.0 / 19.7 / 18.6 fps. PFX: still 0 runs, and no "full-
  screen draw not marked as a cover" line although the profiler saw the
  fills (prog 3) as 1080x1920 boxes: with the cover mark set, the only
  silent way out of pfx_pre was the framebuffer-0 test.

### Round 131 (sweetgl only, kernel r123; replaces r130's build, includes it)

- PFX takes framebuffer 0 too; a run ends (and may be copied) at glFlush /
  glFinish, before the frame goes to the display.
- "PFX probe N: cover mark on 1080x1920: fbo F prog P box ... ctx (cache's)
  run/fbo/n" for the first 24 such draws: ground truth whatever happens.
- Host simulation also with the screen on framebuffer 0 and a flush per
  frame: same captures / copies, whole-run copies now inside their frame.

### Round 131 RESULT

- Swipe frames 20.4 / 19.2 / 19.6 fps (swipes ran before the low-battery
  alert; the alert at 20 % stopped the Safari part). PFX still 0 runs.
- The probes: full-screen covers do reach the cache (fbo 1 / 2, prog 3 / 7,
  ctx never taken). The one reason logged for the wallpaper: "(fingerprint)
  prog 15, line 3085 (1 0 5131)": attribute 1 is GL_HALF_FLOAT (0x140B),
  unknown to pfx_type_size. The 64 reason lines were used up during boot.
- Phone battery 17 % after it, charging ~190 mA from the PC port in TWRP;
  glround.sh now waits in TWRP until 40 % (MINBAT) before it boots iOS.

### Round 132 (sweetgl only, kernel r123)

- PFX: GL_HALF_FLOAT attributes, packed 2_10_10_10 ones; reasons and
  probes again every 30 s; the 10 s line counts full-screen covers and the
  ones that could not be fingerprinted, with the last reason.
- Host simulation with a half-float attribute: 3 captures, 27 copies.

### Round 133 kernel: steady battery level (patch 0148; sweetgl stays r132)

- The SM5705's own SOC jumps on this port (r131: 30 % -> 19 % in ~4 min of
  swipes, then back up at rest; TWRP's capacity, from the same gauge, went
  17 -> 24 % in 30 min at ~190 mA): iOS's 20 % alert came up with the
  battery far from empty and stopped the round's Safari taps.
- SweetBattery publishes a level that follows the charge that flows (gauge
  current, 2900 mAh), moves toward the gauge by at most 1 % / 10 min,
  never rises while discharging nor falls while charging; starts from the
  gauge at boot (median of 3 reads); follows the gauge at once below 3.45 V
  at small load. Log every minute: "SWEET BATTERY: SM5705 shown N% (level),
  gauge N% (raw) mV mA C external charging".
- Host test of the step function on r131's pattern: gauge 30 -> 19 % in 5 min
  at -800 mA shows 30 -> 27 %; a real drain is followed down to 1 %.

### Round 133 RESULT (kernel 0148 + sweetgl r132)

- Swipe frames 20.0 / 20.6 / 19.2 fps. Battery log works: shown 39 -> 37 %
  following the gauge smoothly at -300 to -1083 mA, gauge ~50 C.
- PFX now runs: a 4-draw cache (wallpaper prog 15, noise prog 38, prog 5/30
  at the bottom), ~86 replays per 10 s, runs cut at draw #13 (prog 7 samples
  the 1194x1164 render target). Gain ~1-2 ms of GPU a frame, no fps change:
  rounds 128-133 picked the wallpaper prefix from an estimate, not from
  measured per-draw costs.
- Where a frame goes (r133, ~35 ms GPU, ~31 ms CPU on the display thread,
  so frames take three 16.7 ms refreshes): DRAWGPU minus the ~5.8 ms of a
  one-draw full-screen pass gives the status bar gradient (prog 19,
  1080x261, darkenSourceOver by framebuffer fetch) ~6.4 ms and each icon
  label's shadow (prog 42, ~230x117, darken by framebuffer fetch) ~0.45 ms,
  ~11 a frame: ~11 ms of the GPU frame in framebuffer-fetch draws at
  ~20 ns/px (texture draws 2-5 ns/px). The swipe frame's box list (session
  4): the gradient is the first draw of its pass; 8 of 12 label shadows
  meet no earlier draw of their pass, the other 4 only the gradient (36 of
  their 121 rows).
- CPU (10 s profile): idle 24 % of 8 CPUs; amsengagementd 8796 CPU-ticks
  (~1 core), trustd 4797, accessoryupdater 3300, backboardd 6080,
  SpringBoard 5344, launchd 2114.

### Round 134 (sweetgl + boot-args; kernel r133 repacked)

- Framebuffer-fetch draws from memory (adapt.py, mesa-fixup.py,
  sweet_pass.h): a pixel that no earlier draw of the open batch touched
  still holds in memory what the pass preloads into the tile buffer (a tile
  is written back only after all its fragments ran; Mesa's preload reads
  the target the same way). Each native fetch program gets a variant whose
  gl_LastFragData[0] is texture2D(target, gl_FragCoord.xy / size) (NEAREST
  sampler on unit 15), same vertex shader and attribute locations,
  uniforms copied before each use. Mesa gives each batch a uid and a row
  (render target, draw count, color cleared) and says which batch is open
  on a texture's resource; eagl.c keeps the viewport-within-scissor boxes
  of its draws in it. A draw whose box meets earlier draws is split by
  scissor (the overlap keeps the tile-buffer read); unseen draws, a clear,
  another batch or too many boxes keep the whole draw on the tile buffer.
  "FBMEM" lines every 10 s. SWEETGL_FBMEM=0: off.
- Host test with a fake GL and Mesa batch model on session 4's swipe frame:
  gradient and 10 label shadows from memory, 2 split; no memory read meets
  an earlier draw of its batch; unseen draw and cleared batch stay on the
  tile buffer; uniforms, scissor and program restored.
- boot-args: amsengagementd and accessoryupdater refused (sweetnoexec);
  a510fsbsql=1 (round 94 SQLite diagnostic, sweetgl in SpringBoard) off:
  the line was at 607 of 608 bytes.
- Expect: ~8-10 ms less GPU a frame; same image.

## Round 134 RESULT

- Swipe 19.2 / 19.6 / 18.7 fps: no gain. FBMEM read memory for only ~4 % of the fetch pixels: "first" 1145 of 1869 fallbacks. The 4 target records were never reused; CA makes new offscreen textures (and the screen's) all the time, so after boot no live target had a record. The host test had the targets fixed, so it did not show it.
- GPU per frame in the swipe phase ~23 ms (4992 ms of fragment jobs over 213 frames, 11.1 s): 1080x1920 ~17 ms, 1194x1163 (widget image) ~4.5 ms.
- Spikes: swiping back to page 1 (Notes + Batteries widgets) gave a 174 ms frame: 153 ms GPU in 101 jobs plus 68 ms in BO_NEW (29 buffers). A swipe up gave four ~240 ms frames (~235 ms GPU, ~100 jobs each).
- The kernel's buffer pool hit 0 of 121 BO_NEW per 10 s: its low-memory mode (1 s, 16 MB) was picked by the free list < 96 MB, and iOS keeps it at ~46 MB with ~1.2 GB available. ~300 ms of allocation per 10 s.

## Round 135

- eagl.c (adapt.py): 16 records, least recently used replaced (fm_rec_new). Host test: 40 short-lived targets, then a new screen texture: r134 code 0 px from memory afterwards, r135 back in one frame, 0 errors.
- 0150: the pool's low mode by jetsam's available pages (< 448 MB) or the free list (< 16 MB); normal mode 6 s, 64 MB.
- sweet_drm_pan.c: "sweetgl: SPIKE" for every frame with over 60 ms of fragment jobs: GPU ms by target size and the 8 costliest passes (frames end at the 1080x1920 "Gallium flush" pass). Measures what the widget spike is made of before anything is built for it.
- 0149: "A510F PROFALL" lines, every backboardd PC per 256 bytes; twrp-write/prof_libs.py sums them per library.

## Round 135 RESULT

- Swipe 19.7 / 20.1 / 19.8 fps (r134 19.2 / 19.6 / 18.7). FBMEM works now: "first" 2-11 per 10 s; ~20 % of fetch pixels from memory; the rest overlap earlier draws of their batch ("overlap" ~1800 per 10 s), which memory cannot serve.
- Pool: 730 of 2132 new buffers from the pool (r134 351 of 2371); allocation 2071 ms in the run (r134 2364). Spike frames still ~1.6 s of BO_NEW in all: their buffers are new sizes.
- SPIKE (106 frames > 60 ms GPU): app open/close zooms render the whole home screen offscreen (1244x2210, 1206x1948 ...: 20 draws, 35-45 ms a pass); widget frames redo 1194x1163 in 4-14 passes (20-73 ms); page-1 return frame 164 ms with 82 ms BO_NEW.
- CPU profile (PROFALL, backboardd 6414 ticks / 10 s): QuartzCore 31 %, sweetgl (Mesa + eagl) 28 % spread over Mesa's per-draw state code (draw_vbo, shader/const updates; no hot spot), syscalls 22 %, malloc 5 %. accessoryupdaterd still ran (0.37 core): its name is accessoryupdaterd, cut to 16 characters in the profile.
- Key: swipe frames are ~50 ms while the display thread is busy ~31 ms (THREADS 45-60 %) and the GPU ~23 ms: neither is saturated. The frame waits somewhere: round 136 samples what the CoreAnimation threads block on.

## Round 136

- 0151: off-CPU sampler ("A510F OFFCPU"), named by twrp-write/off_sym.py LOG [llvm-nm -n of sweetgl-unpadded.dylib].
- boot-args: accessoryupdaterd (was accessoryupdater) refused.
- 0150: free-list backstop 4 MB.
- sweetgl unchanged (r135 build).

## Round 136 RESULT

- Swipe 20.0 / 20.0 / 19.4 fps (same build as r135). The off-CPU sampler found no lock or fence wait worth fixing: the display thread's only long wait inside a frame is the framebuffer swap call, ~7 ms.
- Correction to r134/r135: "GPU ~23 ms, display thread ~31 ms, neither saturated" divided by all frames of the phase, including the cheap ~10 Hz clock-hand frames (~0 GPU). Per swipe frame (~49 ms): GPU ~40-42 ms, display thread ~40 ms of CPU + ~7 ms swap wait. Both are nearly saturated; 30 fps needs both under 33 ms.
- ~28 ms of the GPU time is the wallpaper, the same in every frame (first screen pass ~20.5 ms, masked 1194x1163 layer ~7.4 ms). PFX made 0 replays in swipes: a reused texture name marked as render target for good, the masked layer being a real render target, and surface imports over 16 KiB.
- Clock reads are system calls here: ~183 of 6157 ticks, ~2 ms per swipe frame, partly our own per-draw ones.

## Round 137

- eagl.c (adapt.py): PFX covers the wallpaper with its masked layer. pf_rt[] (drawn into since the last upload) replaces the permanent mark; offscreen targets cleared inside a run are followed by fingerprint (pfx_rec) and copied with the screen (pfx_m); big surface imports go by seed + 64 samples unless the GPU ever drew into the surface; one clock read per 32 draws.
- Mesa (mesa-fixup.py): sweet_lazy_writer keeps the replaced target's batch open over frame flushes; a reader still submits it; a full clear or the texture's end drops it. Full clears drop pending color-only batches in general instead of drawing a quad.
- Host test (real GLES, NVIDIA and llvmpipe): synthetic swipe frames, cache on vs off, 0 differing bytes above 1/255; the replaced target is filled with magenta to prove nobody reads it; no stale replay after the layer moves or its surface is repainted.
- Expect: GPU ~40 -> ~20 ms per swipe frame. fps then stays limited by the display thread (~47 ms with the swap): round 138.

## Round 138

- worker.h, gen-worker.py (new), eagl.c (adapt.py): CA's GL calls run on one worker thread ("sweetgl.worker", priority 60). CA gets a second dispatch table: 108 slots queued, 29 queued with a copy of their array, 11 by hand (draws copy their client vertices and indices, glGenTextures/Framebuffers hand out names from a stock), 144 wait for their result. EAGL's texImageIOSurface, attachImage, create and dealloc run there too, so a context is only ever current on the worker. glFlush waits for the queue: the swap comes after the frame's jobs are submitted.
- Why: ~18 of the display thread's ~40 ms per swipe frame are in Mesa, eagl.c and their ioctls.
- Host test (real GLES, NVIDIA and llvmpipe): random frames through both tables, every client buffer overwritten right after its call, a second thread calling in: identical pixels, no GL errors, no ASan/UBSan/TSan reports.
- "sweetgl: WORKER" every 10 s: time flushes waited, calls, draws, and which calls still make CA wait. SWEETGL_WORKER=0: off.
- Expect: display thread ~40 -> ~25 ms per swipe frame.

## Round 138 RESULT (with round 137's changes; 137 did not run alone)

- Swipe 20.3 / 22.0 / 21.9 fps (r136 20.0 / 20.0 / 19.4). No crash, 0 failed jobs, screenshots as before.
- The worker works: busiest 2 s windows, display thread 1360 -> 650 ms of CPU, worker 810-890 ms. glFlush waits 0.35 ms on average. Calls that still wait: glGetError 2-3, glFenceSync 1, glFlush 1 per frame.
- GPU unchanged (5.3-5.5 s of fragment jobs per 11.1 s phase): it is the limit now. The wallpaper cache was stuck: a zoom had captured the 4 draws before the masked layer, every later frame matched those, was replayed and not compared any further ("cache 4 draws", 0 captures, 0 targets followed in all three phases).
- Widget frames (user report: "massive lag spike"): r138 24 spikes over 60 ms, median 79, max 118 ms of GPU. r136: a 1194x1163 pass of only 5 draws took 26 ms; the screen was split into 6-7 passes.

## Round 139

- eagl.c: a replayed run is compared on; a longer common start replaces the cache. Host test reproduces the stuck cache (zoom first: 4 draws) and grows to 7 of 7, same pixels.
- glGetError no longer waits: CA gets the last error the worker found.
- "SPIKE   its draws": program, box, blend and texture of the first 8 draws of offscreen passes over 8 ms.

## Round 139 RESULT

- **Swipe 26.6 / 26.8 / 26.7 fps** (r138 20.3 / 22.0 / 21.9, r136 20.0 / 20.0 / 19.4); average gap 37 ms (49). No crash, 0 failed jobs; home, folder and switcher screenshots as before.
- The cache holds 10 draws in all swipe phases (~107 replays per 10 s, the masked layer's copy used each time, "0 too late"). First screen pass 18.2 -> 7.1 ms.
- CPU: display thread 740 ms, worker 900 ms per 2 s: neither is the limit. The GPU is (swaps waited 1.0-1.3 s per 10 s).
- Correction: the "26 ms pass of 5 draws" of the r138 notes is not a widget. Its draws (prog 51, 3, 3, 53 on 561x996 from 1242x2208) blur a half-size copy of the whole screen: folder opening and app switcher. Widget-type spikes: 26, median 86, max 118 ms, unchanged.
- Left: half of the final passes (62-68 draws) take 18-20 ms, the others 8-9 ms: cause not known. DRAWPROF session 6 (a swipe on page 1): right after the wallpaper's 10 draws the Batteries widget's backdrop blur (120x121) reads the screen, which ends its pass (store + preload, ~5.8 ms).

## Round 140

- eagl.c: right after a replay the screen equals the cache, so draws into other targets that sample the screen get the cache's texture (pfx_clean, pfx_c_bind) and the screen's pass is not split there. Counted in the "PFX targets" line.
- eagl.c: a run cut by a draw without a fingerprint (the widget's blur) never let the cache grow in round 139; the host test with a widget blur found it. Now a longer start cut at the same draw twice replaces the cache.
- Test script: phase 4 is now page 2 <-> App Library (user report: big lag there), with a screenshot.

## Round 140 RESULT

- Swipe 28.1 / 29.0 / 26.1 fps (r139 26.6 / 26.8 / 26.7; phase 3 also runs the CPU sampler). No crash, 0 failed jobs; home, folder and App Library screenshots fine. The screen was read from the cache 435-487 times per 10 s; ~340 screen passes per phase instead of ~410.
- **App Library (phase 4, first measurement): 20.0 fps**, 25 of 172 gaps over 67 ms, spikes of 65-72 ms GPU. The ones looked at are frames that rebuild the cache ("ended: Blit").
- Cause: one cached start only. At rest it grew over the icons (12 draws on page 1, 27 on page 2; partly round 140's own cut-run rule), so the next swipe had no cache: full wallpaper (~20 ms), masked layer (~7.5 ms) and copies again. Phase 3: 104 replays for ~115 frames.

## Round 141

- eagl.c: three cached starts (at most +17 MB); a new one replaces the least used, never the one replayed in this run. Host test "rest, then swipe": round 140's code replayed 0 of 6 frames in 2 of 3 rounds, now 6 of 6, no pixel differences. Log: "PFX starts kept".

## Round 141 RESULT

- Swipe 27.5 / 28.6 / 26.8 fps (r140 28.1 / 29.0 / 26.1), App Library 20.1: no gain. No crash, 0 failed jobs, App Library and page 2 screenshots fine.
- The three starts work: 0 captures in phases 2 and 3 (r140: 4 and 4), 98-106 replays per 10 s, all from the 10-draw start.
- But the masked layer (1194x1164, 7.3 ms) was drawn in every swipe frame: its only copy had been replaced by a folder's layer (1244x2210) and was only ever taken together with a start ("0 times instead of the target" in phases 1-3). r140's recaptures had renewed it by accident.
- App Library is GPU-bound: 1909 of 2001 ms busy in its busiest window, 734 fragment jobs; worker 1176 ms, display thread 501 ms of CPU.

## Round 142

- eagl.c: a followed target sampled with the same content in a second run is copied when the copy has not been used for 0.25 s (pfx_m_miss). Host test "layer back": r141 used the copy in 0 of 6 frames, now 6 of 6, no pixel differences.
- DRAWPROF sessions 9-11 from 236 s: App Library, in an extra section of the test script after the measured phases.

## Round 142 RESULT

- **Swipe 28.7 / 29.5 / 27.0 fps** (r141 27.5 / 28.6 / 26.8), best so far; average gap 33-34 ms in phases 1 and 2. App Library 20.2. No crash, 0 failed jobs, home and App Library screenshots fine. (The phone fell and the USB cable was bent before this run; cable test passed: ci-tools/cabletest.sh.)
- The layer's copy is used in every replayed frame again (111 / 110 / 110 times per 10 s).
- Left in swipes: 5-10 screen passes per 2 s take ~32 ms (67 draws, preloaded, no hidden draws dropped), the others 8-12. Fits an uncached wallpaper (~24 ms). Suspected: partial repaints (a 60 ms spike had the masked layer 1068 high instead of 1164). Not proven: PFX tells each reason once per program.
- App Library (DRAWPROF 9-11), share of GPU time: screen up to the backdrop's read 23 %, screen after it 21 %, folder box masks (progs 93/104, 471x471 used of a 1194x1164 target that is cleared and stored in full, 253 x 1.86 ms) 8 %, backdrop downsampling from 1242x2208 (progs 54/3, 107 x 4.3 ms) 8 %.

## Round 143 (measuring)

- eagl.c: "PFX MISSED frame": every frame of 30+ screen draws without a replay tells its first 7 screen draws with box and scissor, runs, longest match with a kept start, other GL context (from 183 s, at most 60).

- Result: the phases do not compare with r142: one swipe at the start of phase 1 did not register, so every way back went to the Today View (13.9 / 13.9 / 14.8 fps there: 150 draws a frame, GPU ~60 ms) and "App Library" was page 1 <-> 2 (24.9 fps). From round144.txt on, the script goes to page 1 with Home before each phase and takes a screenshot after each.
- 35 of the 60 told frames are partial repaints: 0 runs, CA's scissor at the changed area (83,83 919x947 on page 2, 0,0 1057x1920 while swiping), the wallpaper's draws otherwise the same; "prog 16 starts no run" at the scissor test. The rest were Today View frames.

## Round 144

- Finding (r142 log): the masked layer came from its copy 111 times per 10 s, but only 30 of its own batches were dropped. CA next draws a 48x48 corner (widget blur) into the same pooled 1194x1164 texture without a clear, so Mesa had to render the hidden layer (~7.6 ms) under it: ~81 times per 10 s, ~600 ms of GPU. Also: targets cleared in full for one small draw (1.6-1.9 ms; ~90 per swipe phase, 253 in the App Library phase = ~2.6 ms a frame).
- eagl.c "LZ" (adapt.py), sweet_kill_writer (mesa-fixup.py): when the first draw after either is small, the batch is dropped / the clear not made, and only the area around the draw is put back (from the copy, or the clear colour). The rest follows when a draw samples outside that area (texture coordinates are computed from CA's texmatN / coord_arg / offset; other shaders: everything), at copies, read backs, uploads, and once draws cover half the target. "sweetgl: LZ" every 10 s. SWEETGL_LZ=0: off.
- Host test (NVIDIA, llvmpipe): 16 scenarios, dropped batches filled with magenta: no pixel differences.
- Expect: ~5 ms less GPU per swipe frame, ~3 ms per App Library frame.

## Round 145

- eagl.c "PC" (adapt.py): clipped frames use the wallpaper cache. Kept starts remember each draw without its scissor (program, uniforms, textures, state; vertices; a rectangle's corners). A run that starts with an opaque draw over all of CA's scissor box is compared with them: same draw, or the same rectangle cut to the box (attributes checked at its corners, 4e-6 relative); kept draws outside the box may be missing; the masked layer is compared without its scissors. The box is then filled from the cache.
- Mesa (sweet_cover.region): that draw drops the batch's earlier draws when eagl.c saw them all inside the box. The preload stays (needed around the box).
- "sweetgl: PC" every 10 s; a draw that does not match is told once per program and reason. SWEETGL_PC=0: off.
- Host test (NVIDIA, llvmpipe): 8 boxes, 4 kinds of frame (as is, moved layer, a draw outside the box): inside equal to a full frame without the cache, outside untouched.
- Expect: ~31 -> ~15 ms GPU on the ~17 % of swipe frames that are clipped.

## Round 146

- Finding (r142 log, DRAWPROF session 8): in about half of the swipe frames the screen's pass is split (first part 10.4 ms + second 8.6 ms, against 12.6 ms in one piece) because a widget's or folder icon's blur reads the screen after icons were drawn. What it reads is mostly still bare wallpaper; round 140 gave it the cache only up to the first draw after the replay.
- eagl.c "CR" (adapt.py): after a replay (whole or clipped) the boxes of all later draws on the screen are kept (up to 96). A draw that samples the screen only outside them gets the cache's texture; what it samples is computed as for LZ (texture coordinates, taps, clamp), 2 px margin; anything not understood reads the screen as before. Ends with the frame, a clear or blit of the screen, another GL context, or when that cached start is replaced.
- "sweetgl: CR" every 10 s: reads from the cache, over a drawn box, outside the clipped box, not followed; the first 60 overlaps from 183 s with their boxes. SWEETGL_CR=0: off.
- Host test (NVIDIA, llvmpipe): 8 kinds of reads in full frames, 5 clipped boxes: no pixel differences above 1/255, overlapping reads refused every time.
- Test script: phase 5 = page 1 <-> Today View.
- Expect: ~6 ms less GPU in the split frames (~3 ms per swipe frame on average), more in App Library (every frame is split there).
- PC tests now live in twrp-write/hosttest: S=<scratchpad> setup.sh once, then check.sh (~30 s, everything side by side).

## Round 144 RESULT

- **No gain, a little slower**: swipe 27.2 / 24.7 fps in phases 2 / 3 (r142 29.5 / 27.0), App Library 19.2 (20.2). 0 failed jobs. Phase 1 does not count: SpringBoard had restarted and the phone was on the lock screen.
- Held clears made it worse: a 1194x1164 target with one small draw went from "cleared, 1.7 ms" to "preloaded, full extent, 3.3 ms" (~230 per phase 4). Cause: Mesa draws a scissored clear as a quad without the rasterizer's scissor, panfrost then takes the whole target as touched. Round 147.
- Hidden layers dropped only 0-8 times per 10 s: nearly all layer passes that are left (76 in phases 2 + 3) belong to the clipped frames that miss the wallpaper cache (63). Round 145 is the fix for those.
- **SpringBoard exit(1) is back** (r141 1, r143 1, r144 3+; none in r100-r140): black screen with a spinner, then the lock screen. Stack (ref/ps_localsyms, apc_localsyms): -[ATXHomeScreenSuggestionClient logWidgetDidAppear:] -> -[ATXInformationStore addEngagementRecordForWidget:date:engagementType:] -> SQLite -> _handle_SQLITE_CORRUPT -> exit.
- **The store on the disk is NOT corrupt**: _ATXInfoSuggestionStore.db + -wal copied off the phone after r144 (fresh hfsremote cache): `pragma integrity_check` = ok, with and without the WAL (3208 widgetEngagements). So deleting it (rounds 91, 94) cannot be the fix; SQLite sees wrong bytes at run time only (page cache / mmap / memory?). Do not delete the store.
- To get SQLite's own report ("database corruption at line N"): twrp-write/bootarg_swap.py swaps one boot-arg inside a boot tar without a kernel build. BOOT = r136 with initpanicdelay=600 replaced by a510fsbsql=1 (a510f-ios-boot-r136sql.tar), from round 145 on; look for SWEETSQL lines.

## Round 147

- Mesa st_cb_clear.c: the quad of a scissored clear gets the scissor in its rasterizer state, so the pass covers only that box. Expect: those passes 3.3 -> well under 1 ms (r142: 1.7).

## Round 145 RESULT

- **No clear gain**: swipe 28.9 / 27.9 / 24.4 fps (r142 28.7 / 29.5 / 27.0), App Library 18.3 (20.2). 0 failed jobs. The cache does fill clipped frames (31 + 48 + 40 runs, 0 cut), but the build still has round 144's slow clears.
- GPU time per phase is the same as in r142 (4761 / 4824 ms). Careful: phases are 16.5 s since round144.txt (11.1 s before), so averages per frame contain more of the cheap ~10 Hz resting frames. "swipe frames" counts only presents with >= 10 GPU jobs, so making frames cheaper can also drop fast frames from that count.
- Not explained: swaps waited only 141-200 ms per 10 s (r142 ~900) at the same fps, ~57 gaps of 34-50 ms per phase. Round 148 measures it per frame.
- SpringBoard exit(1) 3 times again, same stack. SQLite's report was lost: ~400 "Overriding cache_size" notices per start used up the logger's 400 lines.
- One full round takes ~20 % of battery (no charging under iOS); TWRP charges with ~215 mA net on the PC port.

## Round 147: built (51274499304), not run alone; it is part of round 148.

## Round 148 (measuring)

- sweet_drm_pan.c, worker.h: "sweetgl: FRAMES T s: i.. r.. f.. g.. q.." per frame from 183 to 330 s: ms from the last glFlush to the first GL call, CA recording, glFlush waiting for the worker, GPU time of the frame's jobs, frames the GPU had not finished at its start / its submit.
- SQLite logger skips the cache_size and data protection notices.
- round148.txt ends after the Today View (no Safari part) to save battery.

## Round 148 RESULT

- **Swipe 29.7 / 31.5 / 26.9 fps, best so far** (r142 28.7 / 29.5 / 27.0), App Library 21.1 (20.2), page 1 <-> Today View 15.3. 0 failed jobs, 0 SpringBoard exits (shorter script: 344 s), screenshots fine. GPU per swipe phase 3.9-4.1 s (r142 4.6-4.8, in a shorter phase). Rounds 146 + 147 did it: 1194x1164 clears are cheap again.
- App Library: CR gives nothing there (reads "over a drawn box").
- FRAMES (hosttest/frames.py): frame times per phase; "r" also contains the wait for the next frame, so a long r at rest is no stutter. Put on a clock, the slow frames are two groups:
  1. **Start of a swipe after a rest (every 1.9 s = every second swipe): 3-4 frames of 60-130 ms with only 15-37 ms of GPU.** The off-CPU sampler has the display thread in its run loop: nothing to draw yet. SpringBoard's commit is late.
  2. ~6 frames of 38-48 ms GPU near the end of every second swipe: one 1080x1920 pass, preloaded, 64+ draws, 32-37 ms: the clipped frames of round 145. They are filled from the cache, but the wallpaper under the fill does not seem to be dropped.
- SQLite: no error in this run ("recovered 859 frames from WAL" only). The WAL is never checkpointed (699 -> 852 -> 859 frames, limit 1000).

## Round 149 (measuring)

- "sweetgl: PCDROP": per clipped fill, whether Mesa dropped the draws under it, else which condition refused (bits: sweet_region_note in mesa-fixup.py), with the batch's box and the scissor.
- "SBSTACK": a sampler in SpringBoard (4 ms, 183-254 s) tells the main thread's stacks of every busy stretch >= 40 ms. Needs BOOT with a510fsbsql=1.

## 2026-12-23: the SpringBoard restarts = full storage (user session, 3 restarts in ~2 min)

- SWEETSQL (user's own test, log in twrp-write/out/user1223): `seekAndWrite(.../_ATXInfoSuggestionStore.db-wal) - No space left on device`, then ProactiveSupport's default error handler exits SpringBoard. The handler's name in the backtrace (_handle_SQLITE_CORRUPT) misled us: it is the nearest frame, the error is SQLITE_FULL / IOERR_WRITE. **The database was never damaged.** Same cause as rounds 94/95.
- Volume: 156 MB of 14.43 GB free (1.1 %; HFS "VeryLowDisk" below 512 MB). Read-only scan of the catalog: /private/var/db/diagnostics 998 MB (Persist 501 = about logd's own cap, Special 489), **/private/var/tmp 798 MB = 219 posterkit copies the boot cleanup should have deleted**, uuidtext 280, PaperBoardUI cache 199, DuetExpertCenter/streams 174.
- Bug: cl_list() stops at 256 entries; /private/var/tmp has 1191 (591 files, 434 posterkit directories, 219 of them with files). From round 96 on the cleanup deleted next to nothing ("copies 0" since r113). Fixed: lists only names with the posterkit prefix, up to 2048. "A510F CLEAN: N MB free" is logged at every boot now.
- boot-args.txt: a510fsbsql=1 instead of initpanicdelay=600 (both do not fit) while the SpringBoard sampler is needed.
- System logs (user asked for it, 2026-12-23): the boot cleanup also deletes *.tracev3 under /private/var/db/diagnostics/{Persist,Special,Signpost,HighVolume} more than a day older than the newest one (the clock is still wrong at that point of the boot). "A510F CLEAN: system logs older than a day: ...".

## Round 149 (2026-12-23): why the first frames of a swipe are late
- Kernel of r136, sweetgl of r149, 0 failed jobs. SpringBoard restarted 6 times, each time after "No space left on device" (see the storage section), so only phases 1 and 2 count: 28.1 / 31.9 fps.
- **Clipped frames**: the cached wallpaper was refused 40 of 60 times (PCDROP 0x800). The box was 1030 or 1057 wide, the pass's 1080: the automatic scissor left out draws over 90 % of the target. Small boxes (20 of 60) were dropped as planned.
- **SBSTACK** (SpringBoard's main thread, stretches of 40 ms and more, phases 1-2, 6.1 s in all; tools: dsc_localsyms.py for UIKitCore, SpringBoardHome, SpringBoard...): 40 % is `-[SBFolderView updateVisibleColumnRangeWithTotalLists:iconVisibilityHandling:]`: at every page change the icon views of the page that leaves are removed (9 %) and those of the page that comes are made again (29 %, half of it the labels). CA commits are 14 %.
- iOS has a setting for it: `+countOfAdditionalPagesToKeepVisibleInOneDirection`, 1 for folders, 0 for the home screen.

## Round 151 (2026-12-23): fixes for both
- eagl.c: the automatic scissor also for draws over 90 % of the target (not for all of it).
- sweetgl.c in SpringBoard (needs a510fsbsql=1, which loads the library there): SBRootFolderView keeps 3 more pages on each side ("SBKEEP" in the log, SWEETGL_KEEP=0: off). To check: memory, SBSTACK's share, PCDROP refusals.

## Round 151 RESULT (2026-12-23): the late frames at the start of a swipe are gone
- Sweetgl run 51301085488, old kernel (r136), 0 failed jobs, screenshots fine. Compared with r148 (r149 had restarts in its phases):
  - frames of 58 ms and more in phases 1-3: **34 -> 1**; 42-58 ms: 32 -> 28.
  - average swipe fps is about the same: 31.1 / 30.4 / 26.8 (r148 29.7 / 31.5 / 26.9). App Library 20.6 / 21.6 (21.1 / 22.1), unchanged. Phase 6 (page 1 <-> Today View) not measured: SpringBoard had restarted.
- SBKEEP set. SpringBoard's busy stretches in phases 1-2: 2.4 s (r149 6.1 s); the icon views are gone from the list, CA commits lead (21 %).
- PCDROP: 60 of 60 dropped (r149 20 of 60).
- One SpringBoard restart, before phase 6: ENOSPC again.
- Left on the home screen: 28 frames of 42-58 ms in three phases, "record" ~43 ms (display thread or its waits), GPU 28-37 ms.

## Round 152 (2026-12-23): storage cleanup from SpringBoard
- The kernel with the cleanup gets no macos-15-intel runner (four attempts in 1.5 h). The posterkit copies (790 MB, uid 501) are now also deleted by sweetgl.c's thread in SpringBoard ("SBCLEAN"; keeps the 4 newest and those touched in the last 10 minutes; SWEETGL_CLEAN=0: off). The logs (997 MB, uid 272) stay the kernel's part.

## Round 150 RESULT (2026-12-23): storage cleaned, no more restarts
- Kernel run 51295453990 (23e0926, storage + log cleanup) with r151's sweetgl; run after r151. **SpringBoard kept its pid for the whole round, 0 ENOSPC** (r149 6 restarts, r151 1). Free space on the iOS volume, read from the HFS header in TWRP: 156 -> **1575 MB**. The "A510F CLEAN" lines had already left the log ring.
- Swipe 30.4 / 30.1 / 25.5 fps (phase 3 runs with the profiler), frames >= 58 ms 0 / 1 / 6 (r148 12 / 12 / 10). App Library 21.8 / 22.5, page 1 <-> Today View 12.5 (r148 15.3: slower, one run each). Screenshots fine.
- Phases 1-2, 304 frames: 109 under 28 ms, 133 of 28-36, 45 of 36-44, 9 over. In the 28-44 ms ones the GPU needs only 24-27 ms: the display thread's part ("record") is the longer one.
- Round 152 was built for nothing and not flashed: the kernel does the same at every boot. Its code can go with the next sweetgl change.

## Round 153 (2026-12-23): A/B, pages kept ready and the Today View
- Question: did r151's kept pages make page 1 <-> Today View slower (12.5 fps, r148 15.3; new pass "read by 1056x1068", 62 x 14.5 ms)? The runs differ also in content (r148's Calendar widget was blank).
- One boot, 4 x 8 swipes with 0, 3, 0, 3 pages (phases 3-6 of round153.txt). Round 152's cleanup code is out again.
- Runs 51315882066 / 51315880358 (2ad38ac) never got a runner; replaced by the next commit, which adds: DRAWPROF sessions 9 and 10 from 308 s in an extra Today View section at the end of round153.txt (260 draws, a whole frame) instead of 9-11 at 236 s, which would have fallen into the A/B phases; 40 more "CR ... over box" lines there.
- Seen in r150's log (SPIKE, phase 6): one Today View frame = ~65 ms in ~21 passes: masked layer 1194x1164 drawn again 7 ms, screen 26 draws 7.2 ms, 9 draws 5.2 ms (read by 204x204), 82 draws 14.4 ms (read by 1056x1068), 1056x1068 4.4 ms, screen 1 draw 5.7 ms (read by 204x204), 1242x2208 1 draw 5.5 ms, screen 7 draws 5.1 ms.
- Home screen, blur reads (r150 "CR"): 419x419 widget backdrop at 94..513, over a 198x121 label box at 480..601 drawn first: a 33 px overlap splits the pass.

## Round 153 RESULT (2026-12-23): 3 kept pages stay; what the Today View costs
- Run 51330442432, kernel 23e0926, no ENOSPC. In motion (frames.py): home 33.5 / 32.3 fps (r150 33.9 / 33.4). Today View with 0 / 3 / 0 / 3 kept pages: 15.5 / 14.2 / 14.9 / 15.0 = no difference. A/B off by default now (SWEETGL_KEEPAB=1).
- **A full-screen copy for nothing**: one opaque 1242x2208 draw (~5.2 ms) and the screen pass split around it (~4.7 ms), in 97 of 114 and 96 of 102 slow frames. No profiled draw samples it. The BD log has a backdrop group with 0x0 layers at the same place (inferred link: the BD line is logged once per case).
- **Wallpaper drawn in full** (first pass ~21 ms instead of ~7) in 26 of 68 slow frames. Moving frames differ from the last one at draw 17 (prog 72 texmat0), so they need the 17-draw start; it was thrown out for 20-draw ones and captured again, up to 10 times per 10 s (every capture halves all hits).
- Rest of a frame: home page under the blur 84 draws ~14 ms, blend of the blurred image ~9.4 ms, blur downsample ~4.2 ms, splits by 204x204 widget blurs ~5 ms.

## Round 154 (2026-12-23): both fixed
- "BDZ": the capture hook marks a capture whose group drew only empty layers in its last pass; the worker then holds the screen copy back as an LZ target (base 2). A later reader gets it from the screen first and is logged ("BDZ read", off after three). SWEETGL_BDZ=0: off.
- `pfx_place`: a start that another one began with stays while it was the longest of a frame in the last 20 s; if all stay, the longest goes.
- Log: "PFX MISSED" tells where the frame left each kept start; SPIKE from 42 ms after 261 s (App Library).
- Host tests: `bd` cases (8) and "after five rests" in twrp-write/hosttest/t.c; the latter fails with the old pfx_place.
- round154.txt: home x2, App Library x4, then App Library swipes for DRAWPROF 9-10. The Today View is dropped as a goal (the user does not use it); its fixes stay in.

## Round 155 (2026-12-23): the page behind the App Library comes from the cache
- Round 154's runs (51341203331 / 51341201722) never got a runner: cancelled, its changes are tested in this round.
- Found in r150's and r151's DRAWPROF session 11 (App Library in mid-swipe): the page behind stands still (same icon boxes in both recorded frames of r151), CA draws it in full (57 draws, "read by 1194x1164", 93 x 8.5 ms in 178 frames), blurs it to 313x554 and covers all of it with that opaque blur.
- The cache ended at draw 39: draw 40, a folder icon, samples a target drawn in an earlier frame. Now a plain drawn texture is told by its counters (uploads/copies `pf_tver`, draws/clears `pf_rver`) once nothing was written to it for two frames; a write to a target without a known texture makes all new. SWEETGL_RV=0: off.
- PFX_MAX 40 -> 96; a run that an opaque cover ends is kept whole, also when a shorter start was replayed in it.
- Expect ~8.5 ms less GPU in the frames with that pass (about half of them). Log: "PFX targets by version ... longest start replayed N draws" (57 or so wanted), "PFX captured ... whole run under a cover".
- Host tests: `lib` cases (4: target changed by a draw, a clear, a copy, a framebuffer without a slot); all fail when the counters are left out.
- round155.txt = round154.txt.
- Left in an App Library frame: header blur splits the pass (~5 ms), 8 folder box masks 472x471 (~1.4 ms each where seen), blur downsample ~4.2 ms.

## Round 155 RESULT (2026-12-23): no gain in the App Library
- App Library 23.0 / 23.7 / 23.2 / 23.6 fps (r150 23.7 / 23.8), 49 % of the frames >= 42 ms. Home 32.5 / 32.2 fps, 5.5 % >= 42 ms. No panic, no failed job, screenshots fine. The estimate (27) was wrong.
- The page behind does come from the cache now ("longest start replayed 57 draws"), but two things ate the gain:
  - The page's starts (39, 49, 57, 57, 63 draws, and the 10 the swipes need) do not fit in 3 places: 17-24 captures per ~8 s, each a frame drawn in full (screen pass 26 ms + masked layer 7.6 ms + copies). These are a large part of the frames >= 58 ms.
  - The masked wallpaper layer is drawn although its copy was used: CA puts the blur's downsample (3 draws, 313x554) into the same 1194x1164 texture, and LZ should drop the hidden layer then. It did 11 times in a phase and failed in ~56 (8.4 ms each); home swipes: 89 dropped, ~133 not. Not reproduced on the PC (dropped 6 of 6), cause not known.

## Round 156 (2026-12-23): six cached starts, the waiting layer remembered apart
- PFX_ENTS 3 -> 6 (8 MB each, only made when needed); of equally little used starts the oldest goes.
- lz_lay: the layer that waits in Mesa is remembered besides its LZ entry until its texture is drawn into, cleared, uploaded or copied. A lost entry is made again; Mesa only drops a batch that still waits, so a layer that was read in between is left alone.
- Log: "LZ layers: N entries back, kept N large / copy gone / refused by Mesa (why)", "LZ layer kept at ..." (first 40, with the line that ended the entry). If Mesa refuses, lz_lay does not help and these lines tell the reason.
- Host tests: `lib` 5 (blur into the layer's texture) and 6 (the same with the entry thrown away; without lz_lay 0 of 6 layers dropped, with it 6 of 6).
- round156.txt = round155.txt. Expect about 26 fps in the App Library (25-28), and ~1-2 ms less GPU in home swipes.
- Next in the App Library: the header's blur reads the screen after the cover was drawn and splits the pass (~5 ms in every frame); its area shows only the blurred page there.

### Round 156 RESULT (boot 196)
- App Library **25.3 / 25.4 / 25.3 / 25.2 fps** (r155 23.0-23.7), frames >= 42 ms 89/209, 86/209, 90/209, 88/208 (41-43 %, r155 49 %); profiled phase 23.9. Home **33.4 / 34.8 fps**, 7/143 and 13/165 frames >= 42 ms. No panic, no "No space left"; screenshots right.
- The new LZ lines are all 0: the layer's entry was not refused, it was pushed out. LZ had 8 places ("8 now" in exactly the phases with 0 layers dropped), the App Library clears more targets than that, and the next frame's layer overwrites lz_lay. The wasted pass is the layer's 4 draws + the 3 of the downsample.
- Still ~20 captures per 8 s: the 49/57/63-draw starts got a new fingerprint with every swipe, because the folder icon's backdrop (8x8 px of a 128x96 or 204x204 target) was told apart by how often it was drawn (r155). Nearly every frame over 42 ms of GPU is a capture: 5.7 ms copy, 1-2 waiting layers at 7.6 ms submitted by the blit's flush, a split pass.
- DRAWGPU: header and status bar draws (3x12 px and up) have an extent of 100 %: CA leaves a scissor of the whole screen on, sgl_auto_scissor only bounded draws without one. ~6 ms a pass, 85-105 passes per phase (3.6-4.2 ms per frame).

## Round 157 (2026-12-23): draws bounded inside CA's scissor, backdrops known by their pixels
- sc_shrink (eagl.c): with a CA scissor much larger than the draw, the draw's own box (+2 px) is the scissor while it is drawn; fingerprints, clipped runs and covers still see CA's. SWEETGL_SHRINK=0 turns it off.
- ct_hash: a small target (up to 204x204 px read) drawn at least 4 frames ago is known by the pixels the draw reads, read once per time it was drawn with sweet_peek (Mesa, unsynchronized map: no wait, no flush). Same picture = same start, whichever texture holds it. SWEETGL_CT=0 turns it off.
- LZ_N 8 -> 32, PFX_ENTS 6 -> 8.
- mesa-fixup.py: the "Blit" flush leaves waiting batches open, as the frame flush does.
- Log: "CT tex ..." (first 24), "CT N reads of small targets ...; SC N large scissors shrunk".
- Host tests: `lib` 7 (ten other targets cleared in between: with LZ_N 8 it fails) and 8 (backdrop drawn again with the same look, whole-screen scissor left on: with SWEETGL_CT=0 5 captures instead of 0).
- round157.txt = round156.txt. Expect about 29 fps in the App Library (27-31); home about the same.
- Next: full passes with preload in home swipes (17.8 ms, 74 of ~140 frames), the icon backdrops in the App Library that read the screen over a folder box (1-4 splits of ~1.7 ms), folder box masks.

### Round 157 RESULT (boot 197)
- App Library **26.6 / 24.1 / 24.0 / 24.4 fps** (r156 25.2-25.4), frames >= 42 ms 96/229, 99/205, 101/203, 94/206 (42-50 %); profiled phase 23.5. Home 32.5 / 32.4 fps, 7 % and 8 % >= 42 ms (GPU per frame 25 -> 23 ms, recording ~30 ms: the CPU side may limit now). No gain; the estimate (29) was wrong. No panic, screenshots right.
- Works: no "Blit" passes of the waiting layer, 7-8 thousand scissors shrunk per phase, folder icon backdrops "seen". Still 16-20 captures in most phases: prog 64 (the blur in front of the page) reads other pixels with every swipe, so longer starts are new each time and used 0-10 times.
- LZ: 0 layers dropped with 13-17 of 32 places used: the places were not the cause.
- **Found: "fbfetch flushes" 132-176 per 2 s in every App Library phase, 0 on the home screen** (3-4 a frame, there since the counter was made in round 52). They are the "Gallium flush" ends of the 4-15 draw passes that sc_shrink did not help. Most likely prog 86 (4 draws in a profiled frame, no blending, 18 instructions).

## Round 158 (2026-12-23): the vibrancy shader compiles natively
- vcm_func reads gl_LastFragData, but texfn_rewrite never added "#extension GL_EXT_shader_framebuffer_fetch". Mesa: "gl_LastFragData undeclared", so CompileShader fell back to the emulation, a glFlush per draw, also for draws the cache then skips. Compiled on the PC with Mesa: fails without the line, works with it. Pixels native against emulated: at most 1/255 apart.
- pfx_stays: a start that only gets longer is copied when its draws came in 4 frames (SWEETGL_GROW=n); the first copy of a run is as quick as before.
- "fbfetch flushes" now counts CA's own feedback draws (feedback_barrier) too: 0 is wanted.
- Log: "LAY 1194x1164 drawn ..." (first 60 after 222 s): did the layer wait in Mesa, and the last 8 events of its entry (eagl.c line : texture / program - frames ago). "PG longer starts: N copied, N not yet seen".
- Host tests: four short looks of 2 frames copy nothing; the rests are 7 frames long now.
- round158.txt = round157.txt. Expect about 27-28 fps in the App Library (25-30); home the same.

### Round 158 RESULT (boot 198, 2026-12-23)
- App Library **23.4 / 23.9 / 23.5 / 23.4 fps** (r157 26.6 / 24.1 / 24.0 / 24.4), frames >= 42 ms 49-53 %, profiled phase 22.7. Home 32.5 / 32.3 fps, 4-6 % >= 42 ms. No gain, the App Library about 1 fps slower; the estimate (27-28) was wrong. No panic, screenshots right.
- "fbfetch flushes" are 0 in the App Library: the vibrancy shader compiles natively. But GPU time per App Library swipe frame went 38.1 -> 41.6 ms.
- The same build measured again (r158p, below): App Library 23.3 / 23.1 / 23.2 / 22.6, GPU 41.7 ms. So the slowdown is real, and **two runs of one build differ by about 0.5 fps**: smaller differences prove nothing.
- The 4-frame rule (pfx_stays) is NOT the cause. SWEETGL_GROW=1 = the old rule, set by swapping SWEETGL_FINISH=0 (the default) in the boot-args with twrp-write/bootarg_swap.py, same script, out/r158g, boot 200: App Library 23.3 / 23.4 / 23.3 / 22.5, GPU 41.1 ms, home 33.5 / 32.1. BOOT is back to the r150 image (kernel 23e0926) since.
- Size of the slowdown: ~+3 ms GPU per App Library frame against r156 and r157 (the kernel's GPU total of phases 3-6: 32.6 and 32.6 s, then 33.5 / 33.5 / 34.1 s). The remaining suspect is the native vibrancy shader, the only other drawing change. Not tested: SWEETGL_FBFETCH_EMUL=1 would also emulate CoreAnimation's own fetch shaders; the clean test is r158 without its #extension line.

## 2026-12-24: research, what limits each screen now
Measured with the r158 build, no new code: scripts/round158p.txt (home phase 1 = 20 swipes with `prof 15`), log out/r158p, boot 199.

### Rounds 148-158 with one method (FRAMES lines, the same swipes in every round)
| round | home fps | >= 42 ms | App Library fps | >= 42 ms | App Library GPU ms (frames of 5 ms or more) |
|---|---|---|---|---|---|
| r148 | 31.8 | 13 % | 21.8 | 51 % | 40.6 |
| r150 | 33.7 | 4 % | 23.7 | 44 % | 37.8 |
| r151 | 34.6 | 4 % | 22.1 | 55 % | 38.1 |
| r155 | 32.4 | 5 % | 23.4 | 49 % | 39.1 |
| r156 | 34.1 | 6 % | **25.3** | 42 % | 36.3 |
| r157 | 32.4 | 8 % | 24.8 | 46 % | 36.1 |
| r158 | 32.4 | 5 % | 23.5 | 51 % | 39.5 |
| r158 again (r158p, r158g) | 32.8 / 32.8 | 10 / 6 % | 23.0 / 23.2 | 52 / 52 % | 39.8 / 39.9 |
- **No lasting gain on either screen since r150.** r156 was the best App Library build, r158 gave its gain back. Less GPU time no longer shows on the home screen, which fits the serial chain below.
- Do not compare the kernel's "swipe frames ... fps" line with frames.py: the kernel counts only frames with 10 or more GPU jobs. It reads 1-4 fps lower in r148-r151 and 2-5 lower since r155, because more frames stay under 10 jobs now. Before r148 only that line exists: home 16.7 (r121), 20.0 (r136), 26.7 (r139), 29.1 (r142), 30.6 (r148); App Library 20.0 (r140).

### Home screen: a serial CPU chain, not the GPU and not the 60 Hz tick
- How to read "A510F OFFCPU": the kernel counts every thread whose name contains "coreanimation.disp". There are FOUR, three of them sleep all the time. Take 3 x (PROF ticks) off "blocked in the run loop". Earlier readings of these lines (r136-r151: "the display thread is in its run loop") counted the three idle ones. Ticks are also sparser while the phone rests: use shares, not ms.
- LCD display thread during home swipes (11,765 ticks in 15 s): running 5,026, **waiting for sweetgl.worker 3,928** (glFenceSync, called from IOMFBDisplay::finish_update +0x17d8), swap 1,026, other waits for the worker ~470, run loop 1,262 (nearly all of it between the swipes).
- Per swipe frame (~32 ms), by these shares: ~16 ms own CPU + ~13 ms waiting for the worker + ~3 ms swap. CPU per swipe frame fitted over the THREADS windows: display 18.4, worker 20.1, render thread 7.2 ms. GPU 22.9 ms, so it is idle for part of each frame.
- Cause: every GL call that returns a value waits until the worker has run everything queued (gen-worker.py). glFenceSync is one, once per frame, just before the swap. The worker begins when the first 4 KB of calls are there and needs ~20 ms, so the display thread stands still until it is done. CoreAnimation never waits on that fence (no glClientWaitSync / glGetSynciv in the WORKER lines), it only deletes it.
- Worker + Mesa CPU (sweetgl.dylib user code = 30 % of backboardd's samples): 22 % of that is our own bookkeeping (dp_bbox, lz_of, pfx_sig, pfx_pre, sgl_auto_scissor ...) and 9 % glGet* state queries (find_value, GetIntegerv ...), together ~3-4 ms per home frame. The rest is spread over Mesa, no hot spot.
- CalendarWidgetExtension used 0.37 of a CPU during these swipes, SpringBoard 0.79, backboardd 1.23, the kernel 1.14; 34 % of all CPU time was idle.
- mach_absolute_time is a system call (0114, the cores' virtual counters disagree and we enter at EL1): ~2 % of backboardd. Not a cheap fix.

### App Library: the GPU
- GPU 41.7 ms per swipe frame against a frame time of 43.5 ms: busy nearly all the time. p90 64 ms. 30 fps needs a mean of about 28 ms or less.
- **Hidden wallpaper layer, cause found** (r158 "LAY" lines): the masked 1194x1164 layer (7.6-8.2 ms a pass) is drawn although its cached copy is used, because CA then sends a scissored clear on the same pooled texture and lz_clear() calls lz_whole() for a clear that is not full. ~30 % of App Library swipe frames, ~45 % of home swipe frames. Fix: treat a small scissored clear like a small draw (lz_draw's path: sweet_kill_writer, st = 2, lz_grow of the tile-rounded box), and handle lz_lay before it is reset. Needs a host test with a partial clear on the waiting layer's texture (hosttest/t.c has none).
- The full-screen blur reads the finished screen: it ends the screen pass (~5.8 ms for store and load) and samples it down to 313x554 (~4.3 ms). Idea: keep the cached page start also at a small size and blur from that.

### Other ports
- danstronics/ios-s9plus-exynos (S9; the S7 port, wardevsa/ios-a5xelte branch herolte, took it over), measured there on the home screen: CoreAnimation told 120 Hz instead of 60 lost 3-9 refreshes in ~115 frames instead of 16-25 in 99; SpringBoard caps the page dots' and search pill's fade after a slide at 20-30 fps; panel threads at priority 92. Their frames take less than one refresh; ours take two, so the tick does not hold us up before the serial chain is gone.
- QuartzCore's AppleCLCDDisplay::heartbeat_rate (0x1882dc324) reads the environment variable **CA_HEARTBEAT_RATE** (Hz; getenv + atof, checked in the phone's cache), so 120 Hz can be tried with the boot-args alone (sweetenv=backboardd:...).
- G3D 800 MHz needs 1.20625 V on this chip (sel 0x81), not the 1.1 V set for 668; expected -12.5 % GPU time, needs a temperature limit. Not tried.
- No fork found shows a proven stable 30 fps on a Mali-T720.

### Plan (estimates from a simple pipeline model fed with r158p's frames, not measurements)
1. **The display thread stops waiting for the worker** (kernel + sweetgl). glFenceSync returns a placeholder at once (glDeleteSync frees it on the worker); glFlush is queued with a frame number; after the real flush the worker tells SweetMali "frame N submitted" (new trap) and the kernel notes its last job number; the swap records the frame number instead of sweet_mali_seq(), the present waits for "submitted" (with a timeout), then for the jobs as now; the display guard's marks get the job number when it is known. The other calls that wait for the worker during swipes must stop waiting too, or they wait for a whole frame of backlog: glLabelObjectEXT (a debug name: drop it) and texImageIOSurface (27-48 per 10 s: queue it with the surface retained, answer YES). At most one frame ahead, so touch lags at most one frame more. Model: home 32 -> ~24 ms a frame, frames of three refreshes or more 10 % -> ~1 % (all stages 15 % slower: ~27 ms, ~5 %). App Library: no gain alone.
2. App Library GPU: the hidden layer (~8 ms in ~30 % of the frames), r158 without the native vibrancy shader (~3 ms if that is the cause), the small blur source (not measured). Model: -8 ms gives ~28 fps, -13 ms ~30 fps on average but still ~30 % slow frames, so the worker's CPU (~28-30 ms per App Library frame) must go down too: fewer glGet* calls and less bookkeeping.
3. Then even pacing at 30 Hz, and G3D 800 MHz with a temperature limit if the App Library still needs it.

Tools added in twrp-write/hosttest: displaysplit.py (the display thread's time in a `prof` window, idle threads taken off) and profsym.py (backboardd's CPU by function, needs the unpadded dylib of the same build), pipemodel.py (the rough model behind the plan's estimates). `prof N` works once per boot.

## 2026-12-24 (evening): round 159, library builds on Linux
Commits 617b6d6, 4112b35 (round 159), 3c870a5 (Linux build, ticket check), 358be52 on branch a510f-arm64ci (kernel workflow on arm64 runners). Kernel: CI run 51622157662 (macos-15, arm64); the Intel run 51611414264 never got a runner and was cancelled. Phone: BOOT = r159 kernel, `/mnt/dane2/Claude/a510f-ios-boot-r159.tar`; the way back is `a510f-ios-boot-r150.tar`.

- **sweetgl builds on the PC**: `a510f/sweetgl/build-linux.sh` (clang + lld against the iOS 16 SDK, `adhoc-sign.py` signs like `codesign -s -`), 58 s for everything, ~10 s after a change. twrp-write/ci-tools/localround.sh flashes and runs such a build, kernelonly.sh waits for a kernel from CI. Only the kernel needs GitHub now. `A53=1` builds for Cortex-A53.
- **Round 159** (frame tickets: the display thread does not wait for the GL worker at a frame's end; partial clears of a waiting layer; no native vibrancy shader):

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|
| r158 | 32.4 | 5 % | 23.5 | 51 % | 39.5 / - |
| r159b: new library, old kernel (no tickets) | 34.7 | 3 % | 26.1 | 40 % | 32.6 / 28.1 |
| **r159: new library and kernel** | **42.3** | **1 %** | **28.2** | **32 %** | 33.0 / 32.1 |

  On the panel (kernel "phase N motion" lines): home 40.8 / 40.5 fps, App Library 25.7-27.0. No panic, no ticket timeout, guard and job-fault lines as in r159b.
- **A trap an old kernel does not know returns success** (iokit_user_client_trap). The first r159 build therefore took the r150 kernel for one with tickets (run r159lib, its numbers do not count). sweet_drm_tickets() now also needs a refusal of stage 3.
- App Library frames over 42 ms of GPU time also keep the worker busy for ~50 ms (r159: 258 frames, GPU 42-58 ms, worker 50.4): the GPU and the worker's CPU both have to come down.
- App switcher: black background in all runs from r148 to r159b, only r159lib showed the wallpaper. Old and intermittent (see round 99-105), still open.
- PC tests: check.sh passes. New part `mm` for round 160 (14 cases). It showed that the page cache missed a copy into the screen and draws through a second framebuffer; both fixed in round 160, neither seen on the phone.

## 2026-12-24 (night): round 160 and the processor-tuned build
Commits c6a527c, 2218b42 (round 160), f56975e (round 161). Library only, built on the PC; BOOT stays the r159 kernel. Script `round160.txt`. All numbers below from the corrected hosttest/cmp.py: frames that began 80 ms or more after the last one with 8 ms of GPU or less are the clock's 10 Hz tick at rest, not swipe frames (r160 had 23 of them before its first swipe).

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r158 | 32.4 | 5 % | 23.6 | 51 % | 20 % | 39.5 / - |
| r159 | 42.3 | 1 % | 28.4 | 32 % | 12 % | 33.1 / 32.1 |
| **r160** | **42.5** | 1 % | **31.9** | 26 % | 6 % | 27.1 / 29.5 |
| r160a (same code, `A53=1`) | 41.9 | 2 % | 31.8 | 25 % | 6 % | 26.8 / 29.2 |

- Round 160: the page's shrunk picture for the App Library's blur is kept (`SWEETGL_MM=0` off), CA's draws without a program are left out (`SWEETGL_PROG0=1` keeps them). Screenshots equal to r159's apart from clock, battery and suggestions; no panic.
- `A53=1` is no faster (within the +-0.5 fps between two runs of one build): not used.
- The slow frames sit in the App Library's slide in and out: GPU ~41 ms and worker 47-57 ms at once. The settled App Library runs at GPU 15-18 / worker ~20 ms.
- Round 161 (being tested): state questions of eagl.c (~70 per draw in the test frames) answered from Mesa's context (every 1021st compared with Mesa's own answer, log "QCHECK"), fingerprint hash 8 bytes at a time, a draw's box worked out once per draw, SPIKE frame ends taken from the worker's flushes (they were missing since tickets). PC tests all pass.

## 2026-12-24 (night): round 161 on the phone, round 162
Commits f56975e (round 161), e1cf94c (round 162). Library only, BOOT stays the r159 kernel. Script `round161.txt` (same course as `round160.txt`), boot 207.

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r160 | 42.5 | 1 % | 31.9 | 26 % | 6 % | 27.1 / 29.5 |
| **r161** | **44.7** | 1 % | **33.0** | 23 % | 3 % | 27.6 / 28.0 |

- On the panel: home 42.2 / 41.8 fps, App Library 30.8 / 30.4 / 30.2 / 30.5. QCHECK: 20000 state answers compared with Mesa's, 0 wrong. No panic, no ticket timeout.
- Worker CPU per draw 0.273 -> 0.250 ms (App Library). Frames with 38-46 ms of GPU time are as many as before (218) and their worker time hardly moved (42.5 -> 41.8 ms): the slow frames did not get cheaper.
- SPIKE lines are back but unusable in r161: the list of frame ends held 32, job times arrive in bulk later, so several frames were told as one (e.g. "651 ms in 305 passes"). Fixed in round 162 (512 ends).
- PASSGPU, phases 3-6: 1194x1164 targets 1.2 ms, 313x554 0.8 ms, the screen 9.0 ms, each per FRAMES entry (1526 entries, idle ones included). Averaged like this the boxes' masks are small; whether they sit in the slow frames is not known yet (DRAWPROF of one settled frame had suggested ~11 ms).
- **Round 162** (being tested): a small target's clear plus up to 4 draws without textures is held back, its picture kept by content (4 places), readers get the kept copy (`SWEETGL_MK=0`: off; log "MK 10 s"). Anything else that touches such a target plays the held draws first. PC tests: new part `mk`, 15 cases, pixel-equal on both renderers; check.sh passes as a whole.

## 2026-12-24 (night): round 162 brought nothing, round 163
Commits e1cf94c (round 162), and round 163 (same commit as this section). Library only, BOOT stays the r159 kernel. Round 162: script `round162.txt`, boot 208.

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r161 | 44.7 | 1 % | 33.0 | 23 % | 3 % | 27.6 / 28.0 |
| r162 | 43.9 | 1 % | 32.9 | 24 % | 6 % | 26.6 / 28.5 |

- **Kept masks do not help:** "MK 10 s" of the busiest window: 404 reads, 26 from a copy, 277 without a free place. The masks differ from box to box while the App Library slides. Off since round 163 (`SWEETGL_MK=1`: on).
- **SPIKE lines tell single frames again.** 18 slow App Library frames, mean 59 ms, 29-45 passes each: the screen 42.5 ms in 12-16 passes, 1194x1164 targets 11.3 ms. In 12 of the 18 the page behind is drawn in a first part of 13 draws and ~14.5 ms, then 54 draws and ~6.6 ms.
- 2803 screen passes of phases 3-6 end by "Gallium flush" (10.6 s of GPU time), 307 because a 161x282 target reads the screen, 191 for 210x471, 144 for 1194x1164.
- Cause of most of those flushes (DRAWPROF session 10): each glass box (sgl_vcm, 8 per frame) reads the screen by a flush and a texture read; "fbfetch flushes" up to 212 per 2 s.
- **Round 163** (being tested): sgl_vcm is a native framebuffer-fetch shader again, drawn by round 134's fm_draw: from memory where the open batch did not touch the box, the label's strip from the tile buffer, and one flush if more than a quarter was touched or the batch is not known in full. Draw boxes in fm_draw are now the draw's own, not only the scissor. `SWEETGL_BX=0`: off; log "BX". Round 158's native shader was slow because the cover sits in the same batch, so all of it came from the tile buffer.
- PC test hosttest/bx.sh (part of check.sh): "memory" is a copy taken at flushes only, so a wrong rule shows stale pixels; 480 frames on two renderers equal, a deliberately broken rule fails. App Library layout: 1 of 8 boxes ends the pass (was 8 of 8).

## 2026-12-24 (night): round 163 on the phone, round 164
Commit 5526874 (round 163), and round 164 (same commit as this section). Library only, BOOT stays the r159 kernel. Round 163: script `round163.txt`, boot 209.

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r162 | 43.9 | 1 % | 32.9 | 24 % | 6 % | 26.6 / 28.5 |
| **r163** | **44.0** | 1 % | **35.6** | 18 % | 2 % | 25.0 / 25.7 |

- On the panel: home 41.8 / 41.3 fps, App Library 33.1 / 32.8 / 33.5 / 32.8. QCHECK 0 wrong, no panic, no ticket timeout; screenshots equal apart from the old, intermittent black background of the app switcher.
- "BX": 13-15 % of the glass boxes end the pass. fbfetch flushes per 2 s 212 -> 39 at most; screen passes that end by "Gallium flush" 2803 -> 1574.
- What is left in the slow frames: 36-40 ms of GPU time in the slide. The page behind 6.6-9 ms, its shrunk copy 4.3 ms, the cover 6.3 ms, four screen passes for the boxes ~15 ms. The passes are split by the small four-icon tiles: "read by another target 161x282" 116 passes / 539 ms, "a resource it uses is written by 161x282" 308 passes / 1112 ms (phases 3-6).
- **Round 164** (being tested): CA draws each of those tiles as three draws: the screen's four corners copied into a pool texture, the tile, the corners put back through a mask (`mix(saved, screen, mask)`). As the tile is premultiplied "over", that equals the tile times the mask, drawn once. The first two draws are held until the third is seen; anything else in between and they are drawn as CA made them. It goes live after 8 copies that nobody else read, and turns itself off (one log line) if one is read later. `SWEETGL_CN=0`: off; log "CN 10 s".
- PC tests: new part `cn` in hosttest/t.c, 19 cases, on both renderers.
- hosttest/check.sh started all test programs at once and filled the PC's 16 GB; systemd-oomd then killed the terminal. It now runs in a memory-limited scope (7 GB) with 5 test programs at a time.

## 2026-12-24 (night): round 164 did not merge a tile, round 165
Commits 805b24a (round 164), and round 165 (same commit as this section). Library only, BOOT stays the r159 kernel. Round 164: script `round164.txt`, boot 210.

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r163 | 44.0 | 1 % | 35.6 | 18 % | 2 % | 25.0 / 25.7 |
| r164 | 43.5 | 1 % | 34.3 | 20 % | 2 % | 26.1 / 26.8 |

- Round 164 merged no tile: "CN 10 s: ~300 corner copies, 0 tiles in one draw ... checks that failed 9:~290" (the third draw's rectangles were refused), so every tile was drawn as before. r164 therefore is r163 plus a few state questions per draw; 1.3 fps between them is mostly the spread between two runs, which is wider than the +-0.5 fps noted for r160.
- Guess, not yet seen in a log: CA turns one corner of the mask for all four corners. On the PC a turned mask makes round 164's code fail in the same way (check 9 every time). Round 165 takes any turned or mirrored texture and logs the first refused draws in full ("CN odd draw", "CN check N failed").
- **Round 165** (being tested), second part: in r163's log 39 of 60 "MM page unlike it" lines name draw 0, the same program, and only its settings. The fingerprint held settings that do nothing (blend mode without blending, unused blend colour, side to cull without culling, a scissor around the whole viewport), which a frame's first draw inherits from the last frame. They are left out now (`SWEETGL_DS=0`: as before); the log line "DS first draw of the page, settings that differ" names what still differs.
- PC tests: `mm` 15 and 16 (leftover settings that do nothing: 6 of 6 kept copies used, 0 of 6 with SWEETGL_DS=0; settings that matter: none used, pixels equal), `cn` 20 (turned mask). check.sh passes.

## 2026-12-24 (night): round 165 on the phone, round 166
Commits 2a9e5f3 (round 165), and round 166 (same commit as this section). Library only, BOOT stays the r159 kernel. Round 165: script `round165.txt`, boot 211; short runs with `libshort.txt` (App Library only, ~3 min, the whole log fits into the ring): boots 212 and 213.

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r163 | 44.0 | 1 % | 35.6 | 18 % | 2 % | 25.0 / 25.7 |
| r165 | 44.1 | 0 % | 35.4 | 17 % | 3 % | 25.2 / 26.9 |

- The leftover settings were real: "MM page unlike it from draw 0: prog 16 state" 39 -> 0. No measurable gain in frame rate from it.
- No tile was merged in r165 either. The guess about turned masks was wrong. Seen in the log now: CA puts back only the outer triangle of each corner (24 indices, every second triangle without area; the mask is one corner, mirrored), and it saves the corners at 1.15 times the panel's scale.
- **Round 166** (being tested): the merged draw takes such triangles: the cells of the tile's mesh are cut along the long edge, only the outer part is multiplied by the mask. The saved corners may be off by up to 0.3 px (they were resampled twice before, now the screen itself stays).
- The >= 58 ms frames come once per swipe (37 in ~40 swipes): the whole page drawn anew ("PFX MISSED"), a first pass of 13 draws ~14.5 ms, then 50 draws. They were not there in the short run. Round 166 logs their first 16 draws and where they differ from the last such frame.
- PC tests: `cn` 23 cases, with the triangles in the order seen on the phone; a version that takes them for squares fails. check.sh passes.

## 2026-12-24 (evening): round 166 on the phone, round 167
Commits af2301b (round 166), and round 167 (same commit as this section). Library only, BOOT stays the r159 kernel. Round 166: script `round166.txt`, boot 214.

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r165 | 44.1 | 0 % | 35.4 | 17 % | 3 % | 25.2 / 26.9 |
| **r166** | 42.3 | 2 % | **36.5** | 14 % | 1 % | 24.1 / 25.4 |

- "CN 10 s: 321 corner copies, 318 tiles in one draw". On the panel the App Library shows 35.0 / 34.0 / 34.3 / 33.5 fps (r165 33.3 / 32.7 / 33.0 / 32.8). No panic, no ticket timeout, QCHECK 0 wrong, screenshots equal.
- The glass boxes of a slide frame are now one screen pass (55 draws, 13.7 ms) instead of four. DRAWPROF: a box (prog 23, sgl_vcm, 410x410) takes 1.6 ms, 42 instructions in 20 bundles; an icon's program has 4 bundles, the full-screen cover (prog 72) 10 bundles and 5.6 ms.
- Home lost 1.7 fps. Part may be the spread between runs. Seen: ~80 corner copies per 10 s on the home screen that no tile follows; round 166 held each of them, ended the page's cached run and drew it afterwards.
- **Round 167** (being tested): copies are remembered by their sizes; one that was held for nothing is only watched until the tile followed it 4, 8, ... 64 times in a row. The frame at each swipe's start that draws the page anew is logged in full (24 draws and what cut its run).
- PC tests: `cn` 24 cases (new: tiles, then copies that no tile follows: 1 held for nothing, before 36).

### Round 167's short run (`r167a`, library only, 3 minutes) and round 168
Round 167 as built had a first version of the shorter glass box program that needed a matrix which leaves alpha alone. The run logged
the real ones: the App Library uses two, both make alpha from the colours as well, so it was never used (0 of 756 boxes) and nothing
looked different. The two matrices (columns r, g, b, a, bias):

| | r | g | b | a | bias |
|---|---|---|---|---|---|
| A | .939 -.011 -.011 .213 | -.036 .914 -.036 .715 | -.004 -.004 .946 .072 | 0 | 0 |
| B | .8331 -.1169 -.1169 .0002 | -.3934 .5566 -.3934 .0393 | -.0397 -.0397 .9103 -.0925 | 0 0 0 1 | .8 .8 .8 -.0985 |

- **Offline shader compiler:** Mesa with drm-shim (`PAN_GPU_ID=0x720`, `MIDGARD_MESA_DEBUG=shaderdb`) reports the same sizes as the
  phone's DRAWPROF (box 42 instructions / 20 bundles, cover 21 / 10, wallpaper 20 / 10). In the workspace: `sh/sc.sh FILE.fs`.
- **GB** (`SWEETGL_GB=0` off): box program with 14 bundles for every matrix and alpha (one division for all, the place in the
  target's texture as a varying). 10 bundles would do if the screen behind were known to be opaque.
- **Uniform layout** (mesa-fixup.py, no switch): Midgard reads a uniform from a register only at multiples of 16 bytes; Mesa packs
  them without gaps, so a vec2 in front (sgl_fb_scale, sgl_rect_scale) made a load of every later one. Variables now start on vec4
  boundaries. `uni.sh`: 578 programs with all kinds of uniforms on a patched llvmpipe; moving structure members as well fails 182.
- **SV** (`SWEETGL_SV=0` off): surfaces the GPU draws into have a counter of their draws. Seen: 91 of 1105 covers in 10 s of the App
  Library had no fingerprint because they show such a surface (1242x2208, prog 18), so all 54 draws of the page were made anew.
  The old list of these surfaces held 64; from the code: after the 64th no surface at all was trusted (long use, never measured).
- PC tests: `bx.sh` (one box over every alpha and colour against the exact result: with the real matrices never more than 1 of 255
  from CA's program), `sv.sh`, `uni.sh`, all part of `check.sh`.

### Round 168 on the phone (`r168`, script `round168.txt`, boot 216, library only)

| run | home fps | >= 42 ms | App Library fps | >= 42 ms | >= 58 ms | App Library GPU / worker ms |
|---|---|---|---|---|---|---|
| r166 | 42.3 | 2 % | 36.5 | 14 % | 1 % | 24.1 / 25.4 |
| **r168** | 43.9 | 1 % | **37.2** | 14 % | 1 % | 23.8 / 25.5 |

- All 988-1148 boxes per 10 s use the shorter program: 1.60 -> 1.33 ms a box (one-draw passes of DRAWPROF), 17 % and not the 30 %
  of the bundles.
- App Library frames with GPU >= 34 ms: 28 % -> 14 %. The share of slow frames did not follow: 92 of 170 slow frames have the
  worker thread at >= 34 ms, 31 the GPU. THREADS: sweetgl.worker 1770-1820 ms of CPU time in 2000 ms of swiping, the display thread
  ~800. **The worker's CPU time is the limit now** (~115 draws and ~590 calls a frame).
- SV was used 1-5 times per 10 s. The covers without a fingerprint (93-138 per 10 s) nearly all show a texture drawn in the same
  frame (the blurred picture), not a drawn surface: the reading of round 167's single log line above was wrong. The fix of the
  64-surface limit stays.
- No panic, no ticket timeout, QCHECK 0 wrong.


## 2026-12-24 (night): where the worker's time goes (test builds r169a-r169f), round 169 not written yet

Test instrumentation: `memlat.h`, and blocks in `worker.h`, `adapt.py`, `mesa-fixup.py`, active only with `SGL_DEFS=-DSGL_MEMLAT`
for the library build (`=2` also runs the memory test thread). The normal build has none of it (0 of its log strings).

- Memory (r169a): L1 2 ns, L2 13 ns (up to 192 KB), DRAM 165-190 ns at rest, 240-320 ns while drawing. 1400 MHz. A clock read 1.23 us.
- A draw (r169d, 18563 draws): ~144 us, of which Mesa's draw 78-90 us and ours ~56 us: pf_draw_note 12.6, pfx_pre 12.1,
  draw_prep 11.8, dp_pre 3.2, sgl_cover_note 3.1, sgl_auto_scissor 2.2, pfx_post 2.2. 97 questions to Mesa per draw, 26.6 of them
  in pfx_sig, 14.1 in dp_bbox_calc.
- Mesa's draw (r169e, last windows, us): validate 27-31, fs textures 14-15, cso+vbuf 11-20, main 9-11, batch 5-6, vs constants 4-5,
  vertex 4-5, fs rsd 3-4, varying 2, jobs 2-3, index 1-2. Flat: no single stage to fix.
- The same kind of draw on the PC (Mesa's drm-shim, `perf/drawcost.c` in the workspace): 6300-13600 instructions, ~13200 with
  texture, matrix and program changes. Reading: the phone mostly waits for memory (guess from instruction count and latency,
  not measured with counters).
- GPU memory (r169f): writes are cheap (1024 stores 2-4 us, jumping 4-9, memset of 4 KB 1-3), reads are not (256 loads 37-81 us).
  The suspicion that descriptor writes cost the time was wrong. Reading GPU memory back must be avoided.
- CoreAnimation's thread on the worker's four cores or on the other four: 189 against 183 us a draw (7911 and 9919 draws, 64+ draws
  after a change), 155 against 152 in the last window. No gain worth a kernel: dropped. The first draws after a change of cores cost
  180-270 us, but there are few of them.

The phone is back on the r168 library (run r168back), kernel r159.

Unfinished, round 169 (library only): work out the facts of a draw once (program, target, viewport, scissor, blend, attributes,
matrix, screen box) and share them between sgl_auto_scissor, sgl_cover_note, dp_bbox, pfx_sig, pf_draw_note and ring_note; look the
layer list up once per draw and not per texture unit; take the old debug ring, the feedback queries, pn_draw, pd_note and dp_pre's
clock reads out of the draw path. Estimate: ours 56 -> ~22 us a draw, 3-4.5 ms a frame. Then check.sh, a short run, the full run.
