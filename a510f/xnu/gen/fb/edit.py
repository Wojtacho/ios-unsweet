import os, sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
NL = chr(92) + 'n'


def rep(a, b, n=1):
    global s
    a = a.replace('@NL@', NL)
    b = b.replace('@NL@', NL)
    c = s.count(a)
    assert c == n, (c, a[:70])
    s = s.replace(a, b)


# --- members
rep("""	uint32_t      fFadeStep;      /* fade-out steps done while off */
""", """	uint32_t      fFadeStep;      /* fade-out steps done while off */
	/*
	 * A510F (boot-arg sweetfb_flip, default 1): double-buffered panel. Each
	 * frame is drawn into the buffer DECON is not showing, then window 0's
	 * start address is switched to it (shadow-protected VIDW_ADD0 + standalone
	 * update, as the shim's fb_move), so a refresh never shows a half-drawn
	 * frame. Buffer 0 is the boot framebuffer (0x40800000, console/panics),
	 * buffer 1 the free 8 MiB below S-Boot's ramdisk at 0x41000000.
	 */
	bool          fFlip;
	uint64_t      fBufPA[2];
	uintptr_t     fBufVA[2];
	uint32_t      fShown;         /* buffer DECON scans out */
	uintptr_t     fDraw;          /* buffer being drawn by present() */
	vm_offset_t   fDecon;
	IOMemoryDescriptor *fBackMD;  /* buffer 1 (not ml_io_map: 8 MiB exhausts the io_map range) */
	IOMemoryMap   *fBackMap;
	IOLock       *fPresentLock;   /* one present at a time (swap thread, vsync) */
	uint64_t      fMinGap;        /* abs time between presents (sweetfb_hz) */
	uint64_t      fLastPresent;
	uint64_t      fPresents, fPresentAbs, fPresentMaxAbs, fFlipWaits;

	uintptr_t frontVA() const { return fFlip ? fBufVA[fShown] : fPixels; }
	void flipTo(uint32_t idx);
	bool waitFlipped(void);
""")

# --- start(): rate and buffers
rep("""	uint32_t hz = 10;
	PE_parse_boot_argn("sweetfb_hz", &hz, sizeof(hz));
	fFlushTicks = (hz == 0 || hz >= 60) ? 1 : 60 / hz;
""", """	uint32_t hz = 10;
	PE_parse_boot_argn("sweetfb_hz", &hz, sizeof(hz));
	fFlushTicks = (hz == 0 || hz >= 60) ? 1 : 60 / hz;
	nanoseconds_to_absolutetime((hz == 0 || hz >= 60) ? 0 : 1000000000ull / hz, &fMinGap);
	fPresentLock = IOLockAlloc();
	fBufPA[0] = fPhys;
	fBufVA[0] = fPixels;
	fDraw = fPixels;
	uint32_t flip = 1;
	PE_parse_boot_argn("sweetfb_flip", &flip, sizeof(flip));
	if (fPresentLock == NULL) {
		IOLog("SWEET FB: no present lock@NL@");
		return false;
	}
	if (flip && fPhys == A510F_FB_A && (uint64_t)fRowBytes * fHeight <= A510F_FB_SIZE) {
		fDecon = ml_io_map(A510F_DECON_PA, 0x1000);
		fBufPA[1] = A510F_FB_B;
		fBackMD = IOMemoryDescriptor::withPhysicalAddress(A510F_FB_B, A510F_FB_SIZE, kIODirectionInOut);
		fBackMap = fBackMD != NULL ? fBackMD->map(kIOMapWriteCombineCache) : NULL;
		fBufVA[1] = fBackMap != NULL ? (uintptr_t)fBackMap->getVirtualAddress() : 0;
		if (fDecon != 0 && fBufVA[1] != 0 &&
		    *(volatile uint32_t *)(fDecon + A510F_DECON_ADD0) == (uint32_t)fPhys) {
			memcpy((void *)fBufVA[1], (const void *)fPixels, (size_t)fRowBytes * fHeight);
			fFlip = true;
		}
		IOLog("SWEET FB: double buffer %s (DECON ADD0 0x%x, back 0x%llx), present at most %u Hz@NL@",
		    fFlip ? "on" : "OFF", fDecon ? *(volatile uint32_t *)(fDecon + A510F_DECON_ADD0) : 0,
		    (unsigned long long)A510F_FB_B, hz);
	}
""")

# --- vsync: fade on the shown buffer, time-based deferred present
rep("""				volatile uint32_t *row = (volatile uint32_t *)(fb->fPixels + (uint64_t)y * fb->fRowBytes);""",
    """				volatile uint32_t *row = (volatile uint32_t *)(fb->frontVA() + (uint64_t)y * fb->fRowBytes);""")
rep("""	bool flush = fb->fDirty && (count % fb->fFlushTicks) == 0;
	uint8_t *rec = NULL;
	if (flush) {""", """	/* frames a swap left pending (too soon after the last present) */
	bool flush = fb->fDirty && now - fb->fLastPresent >= fb->fMinGap;
	uint8_t *rec = NULL;
	if (flush) {
		fb->fLastPresent = now;""")

# --- swap(): present at once when due
rep("""	IOLockLock(fLock);
	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	fDirty = true;
	IOLockUnlock(fLock);
	if ((++sweet_fb_swap_count % 1000) == 0) {
		IOLog("SWEET FB: %llu swaps@NL@", sweet_fb_swap_count);
	}
}""", """	/*
	 * A510F: present in the swapping thread when due, so CoreAnimation does
	 * not render into the surface while it is being read (mixed frames);
	 * otherwise leave it for the vsync timer.
	 */
	uint64_t now = mach_absolute_time();
	IOLockLock(fLock);
	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	bool due = !fPowerOff && now - fLastPresent >= fMinGap;
	fDirty = !due;
	if (due) {
		fLastPresent = now;
	}
	IOLockUnlock(fLock);
	if (due) {
		present(rec);
	}
	if ((++sweet_fb_swap_count % 1000) == 0) {
		IOLog("SWEET FB: %llu swaps@NL@", sweet_fb_swap_count);
	}
}

static void
sweet_fb_dc_civac(uintptr_t p, uint64_t len)
{
	for (uintptr_t a = p & ~(uintptr_t)63, end = p + len; a < end; a += 64) {
		__asm__ volatile ("dc civac, %0" : : "r"(a) : "memory");
	}
	__asm__ volatile ("dsb sy" : : : "memory");
}

void
AppleCLCD::flipTo(uint32_t idx)
{
	volatile uint32_t *shadow = (volatile uint32_t *)(fDecon + A510F_DECON_SHADOWCON);
	volatile uint32_t *add0 = (volatile uint32_t *)(fDecon + A510F_DECON_ADD0);
	volatile uint32_t *update = (volatile uint32_t *)(fDecon + A510F_DECON_UPDATE);
	__asm__ volatile ("dsb sy" : : : "memory");
	*shadow = *shadow | A510F_SHADOWCON_WIN0_PROTECT;
	*add0 = (uint32_t)fBufPA[idx];
	*shadow = *shadow & ~A510F_SHADOWCON_WIN0_PROTECT;
	*update = *update | A510F_UPDATE_STANDALONE;
	fShown = idx;
}

/* The last flip has reached the panel (the shim's CPU1 kicks DECON every 16 ms). */
bool
AppleCLCD::waitFlipped(void)
{
	volatile uint32_t *update = (volatile uint32_t *)(fDecon + A510F_DECON_UPDATE);
	for (int i = 0; i < 50; i++) {
		if (!(*update & A510F_UPDATE_STANDALONE)) {
			return true;
		}
		if (i == 0) {
			fFlipWaits++;
		}
		IOSleep(1);
	}
	return false;
}""")

# --- present(): serialize, choose buffer, invalidate sources, flip, stats
rep("""void
AppleCLCD::present(const uint8_t *rec)
{
	uint32_t mask = get32(rec, 0x104);
""", """void
AppleCLCD::present(const uint8_t *rec)
{
	uint32_t mask = get32(rec, 0x104);
	uint64_t t0 = mach_absolute_time();

	IOLockLock(fPresentLock);
	if (fFlip && !waitFlipped()) {
		/* DECON did not take the last address: draw over the shown buffer */
		fDraw = fBufVA[fShown];
	} else {
		fDraw = fFlip ? fBufVA[fShown ^ 1] : fPixels;
	}
""")
rep("""		if (fFit) {
			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);""", """		/* GPU-rendered (Mali, not coherent): drop stale cached lines first */
		if (src != 0 && s->memory != NULL && s->offset < s->memory->getLength()) {
			sweet_fb_dc_civac(src + s->offset, s->memory->getLength() - s->offset);
		}
		if (fFit) {
			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);""")
rep("""			memcpy((void *)(fPixels + (uint64_t)(dy + y) * fRowBytes + (uint64_t)dx * 4),""",
    """			memcpy((void *)(fDraw + (uint64_t)(dy + y) * fRowBytes + (uint64_t)dx * 4),""")
rep("""		s->release();
	}
}

/*
 * A510F sweetfb_fit""", """		s->release();
	}
	if (fFlip && fDraw != fBufVA[fShown]) {
		flipTo(fShown ^ 1);
	}
	uint64_t dt = mach_absolute_time() - t0;
	fPresents++;
	fPresentAbs += dt;
	if (dt > fPresentMaxAbs) {
		fPresentMaxAbs = dt;
	}
	if (fPresents == 1 || fPresents % 300 == 0) {
		uint64_t avg = 0, max = 0;
		absolutetime_to_nanoseconds(fPresentAbs / fPresents, &avg);
		absolutetime_to_nanoseconds(fPresentMaxAbs, &max);
		IOLog("SWEET FB: %llu presents, avg %llu us max %llu us, flip waits %llu@NL@",
		    fPresents, avg / 1000, max / 1000, fFlipWaits);
		fPresentMaxAbs = 0;
	}
	IOLockUnlock(fPresentLock);
}

/*
 * A510F sweetfb_fit""")
rep("""			bzero((void *)(fPixels + (uint64_t)y * fRowBytes), (size_t)fWidth * 4);""",
    """			bzero((void *)(fDraw + (uint64_t)y * fRowBytes), (size_t)fWidth * 4);""")
rep("""		uint32_t *out = (uint32_t *)(fPixels + (uint64_t)py * fRowBytes);""",
    """		uint32_t *out = (uint32_t *)(fDraw + (uint64_t)py * fRowBytes);""")

# --- constants and externs
rep("""#define SWEET_FB_FORMAT_BGRA            0x42475241
""", """#define SWEET_FB_FORMAT_BGRA            0x42475241
/* A510F panel buffers and DECON (a510f/shim/shim.c, decon_7580 regs) */
#define A510F_FB_A                      0x40800000ull
#define A510F_FB_B                      0x41000000ull
#define A510F_FB_SIZE                   0x800000ull
#define A510F_DECON_PA                  0x14830000ull
#define A510F_DECON_SHADOWCON           0x0030
#define A510F_DECON_UPDATE              0x0710
#define A510F_DECON_ADD0                0x0880
#define A510F_SHADOWCON_WIN0_PROTECT    (1u << 8)
#define A510F_UPDATE_STANDALONE         (1u << 0)
extern "C" vm_offset_t ml_io_map(vm_offset_t phys_addr, vm_size_t size);
""")
assert '\x00' not in s
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok')

# --- read the source through a cached mapping (kernelAddress() is write-combined: uncached reads, 324 ms per frame)
s = open(p, encoding='utf-8').read()
rep("""		uintptr_t src = s->kernelAddress();
""", """		/*
		 * A510F: kernelAddress() is a write-combined mapping, so every CPU
		 * read of it goes to RAM uncached (324 ms per 1242x2208 frame). Read
		 * through a cached mapping instead; the dc civac below drops stale
		 * lines first.
		 */
		IOMemoryMap *rmap = s->memory != NULL ? s->memory->map(kIOMapCopybackCache) : NULL;
		uintptr_t src = rmap != NULL ? (uintptr_t)rmap->getVirtualAddress() : s->kernelAddress();
""")
rep("""			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);
			s->release();
			continue;""", """			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);
			OSSafeReleaseNULL(rmap);
			s->release();
			continue;""")
rep("""		s->release();
	}
	if (fFlip && fDraw != fBufVA[fShown]) {""", """		OSSafeReleaseNULL(rmap);
		s->release();
	}
	if (fFlip && fDraw != fBufVA[fShown]) {""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok cached read')

# --- async again (CA must not wait for the copy) + per-step timing
s = open(p, encoding='utf-8').read()
rep("""	bool due = !fPowerOff && now - fLastPresent >= fMinGap;
	fDirty = !due;
	if (due) {
		fLastPresent = now;
	}
	IOLockUnlock(fLock);
	if (due) {
		present(rec);
	}""", """	(void)now;
	/*
	 * Build 44: presenting here made CoreAnimation wait ~340 ms per frame
	 * (worse than the old background copy): the vsync timer presents it.
	 */
	fDirty = true;
	IOLockUnlock(fLock);""")
rep("""	uint64_t      fPresents, fPresentAbs, fPresentMaxAbs, fFlipWaits;
""", """	uint64_t      fPresents, fPresentAbs, fPresentMaxAbs, fFlipWaits;
	uint64_t      fTMap, fTInval, fTScale, fTWait, fTSteps;  /* abs time per step */
""")
rep("""	IOLockLock(fPresentLock);
	if (fFlip && !waitFlipped()) {""", """	IOLockLock(fPresentLock);
	uint64_t tw = mach_absolute_time();
	if (fFlip && !waitFlipped()) {""")
rep("""		fDraw = fFlip ? fBufVA[fShown ^ 1] : fPixels;
	}
""", """		fDraw = fFlip ? fBufVA[fShown ^ 1] : fPixels;
	}
	fTWait += mach_absolute_time() - tw;
""")
rep("""		IOMemoryMap *rmap = s->memory != NULL ? s->memory->map(kIOMapCopybackCache) : NULL;
""", """		uint64_t t1 = mach_absolute_time();
		IOMemoryMap *rmap = s->memory != NULL ? s->memory->map(kIOMapCopybackCache) : NULL;
		fTMap += mach_absolute_time() - t1;
""")
rep("""		if (src != 0 && s->memory != NULL && s->offset < s->memory->getLength()) {
			sweet_fb_dc_civac(src + s->offset, s->memory->getLength() - s->offset);
		}
		if (fFit) {
			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);""", """		uint64_t t2 = mach_absolute_time();
		if (src != 0 && s->memory != NULL && s->offset < s->memory->getLength()) {
			sweet_fb_dc_civac(src + s->offset, s->memory->getLength() - s->offset);
		}
		uint64_t t3 = mach_absolute_time();
		fTInval += t3 - t2;
		if (fFit) {
			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);
			fTScale += mach_absolute_time() - t3;""")
rep("""	if (fPresents == 1 || fPresents % 300 == 0) {
		uint64_t avg = 0, max = 0;""", """	if (++fTSteps == 20 || fTSteps % 100 == 0) {
		uint64_t m = 0, i = 0, c = 0, wt = 0;
		absolutetime_to_nanoseconds(fTMap / fTSteps, &m);
		absolutetime_to_nanoseconds(fTInval / fTSteps, &i);
		absolutetime_to_nanoseconds(fTScale / fTSteps, &c);
		absolutetime_to_nanoseconds(fTWait / fTSteps, &wt);
		IOLog("SWEET FB: per present: map %llu us, cache inval %llu us, scale %llu us, flip wait %llu us@NL@",
		    m / 1000, i / 1000, c / 1000, wt / 1000);
	}
	if (fPresents == 1 || fPresents % 300 == 0) {
		uint64_t avg = 0, max = 0;""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok async+timing')

# --- the copy on its own workloop: the vsync timer (CA's frame pacing) keeps firing
s = open(p, encoding='utf-8').read()
rep("""	/* frames a swap left pending (too soon after the last present) */
	bool flush = fb->fDirty && now - fb->fLastPresent >= fb->fMinGap;
	uint8_t *rec = NULL;
	if (flush) {
		fb->fLastPresent = now;
		rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
		if (rec != NULL) {
			memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
			fb->fDirty = false;
		}
	}
	IOLockUnlock(fb->fLock);
	if (rec != NULL) {
		fb->present(rec);
		IOFreeData(rec, SWEET_FB_SWAP_REC_SIZE);
	}
	sender->setTimeoutUS(SWEET_FB_VSYNC_US);
}
""", """	/*
	 * A510F: the panel copy runs on its own workloop (presentFired). Run
	 * here it stopped these vsync notifications, which pace CoreAnimation,
	 * for the whole copy.
	 */
	bool flush = fb->fDirty && !fb->fPresentBusy && fb->fPresentTimer != NULL &&
	    now - fb->fLastPresent >= fb->fMinGap;
	if (flush) {
		fb->fLastPresent = now;
		fb->fPresentBusy = true;
	}
	IOLockUnlock(fb->fLock);
	if (flush) {
		fb->fPresentTimer->setTimeoutUS(1);
	}
	sender->setTimeoutUS(SWEET_FB_VSYNC_US);
}

void
AppleCLCD::presentFired(OSObject *owner, IOTimerEventSource *sender)
{
	(void)sender;
	AppleCLCD *fb = (AppleCLCD *)owner;
	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
	IOLockLock(fb->fLock);
	if (rec != NULL) {
		memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
		fb->fDirty = false;
	}
	IOLockUnlock(fb->fLock);
	if (rec != NULL) {
		fb->present(rec);
		IOFreeData(rec, SWEET_FB_SWAP_REC_SIZE);
	}
	IOLockLock(fb->fLock);
	fb->fPresentBusy = false;
	IOLockUnlock(fb->fLock);
}
""")
rep("""	uint64_t      fTMap, fTInval, fTScale, fTWait, fTSteps;  /* abs time per step */
""", """	uint64_t      fTMap, fTInval, fTScale, fTWait, fTSteps;  /* abs time per step */
	IOWorkLoop         *fPresentLoop;
	IOTimerEventSource *fPresentTimer;
	bool                fPresentBusy;
	static void presentFired(OSObject *owner, IOTimerEventSource *sender);
""")
rep("""	fVsync->setTimeoutUS(SWEET_FB_VSYNC_US);
""", """	fPresentLoop = IOWorkLoop::workLoop();
	fPresentTimer = IOTimerEventSource::timerEventSource(this, &AppleCLCD::presentFired);
	if (fPresentLoop == NULL || fPresentTimer == NULL ||
	    fPresentLoop->addEventSource(fPresentTimer) != kIOReturnSuccess) {
		IOLog("SWEET FB: no present workloop@NL@");
		OSSafeReleaseNULL(fPresentTimer);
	}
	fVsync->setTimeoutUS(SWEET_FB_VSYNC_US);
""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok present loop')

# --- build each output row in a cached buffer, store it to the panel memory in one block
s = open(p, encoding='utf-8').read()
rep("""		uint32_t *out = (uint32_t *)(fDraw + (uint64_t)py * fRowBytes);
		for (int32_t px = px0; px < px1; px++) {
			int32_t lx = fFitCol[px] - dx;
			if (lx >= 0 && lx < w) {
				out[px] = convert ? sweet_fb_pixel(fmt, row[lx]) : row[lx];
			}
		}
	}
}""", """		uint32_t *out = (uint32_t *)(fDraw + (uint64_t)py * fRowBytes);
		if (fRowBuf == NULL) {
			for (int32_t px = px0; px < px1; px++) {
				int32_t lx = fFitCol[px] - dx;
				if (lx >= 0 && lx < w) {
					out[px] = convert ? sweet_fb_pixel(fmt, row[lx]) : row[lx];
				}
			}
			continue;
		}
		/* cached row, then one block store into the (write-combined) panel memory */
		int32_t first = -1, last = -1;
		for (int32_t px = px0; px < px1; px++) {
			int32_t lx = fFitCol[px] - dx;
			if (lx >= 0 && lx < w) {
				fRowBuf[px] = convert ? sweet_fb_pixel(fmt, row[lx]) : row[lx];
				if (first < 0) {
					first = px;
				}
				last = px;
			}
		}
		if (first >= 0) {
			memcpy(out + first, fRowBuf + first, (size_t)(last - first + 1) * 4);
		}
	}
}""")
rep("""	IOWorkLoop         *fPresentLoop;
""", """	IOWorkLoop         *fPresentLoop;
	uint32_t           *fRowBuf;        /* one panel row, cached (presentFit) */
""")
rep("""	fPresentLoop = IOWorkLoop::workLoop();
""", """	fRowBuf = (uint32_t *)IOMallocData((vm_size_t)fWidth * 4);
	fPresentLoop = IOWorkLoop::workLoop();
""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok rowbuf')

# --- present synchronously at SwapEnd again: CA cannot redraw a surface being read (incomplete frames in build 46)
s = open(p, encoding='utf-8').read()
rep("""	(void)now;
	/*
	 * Build 44: presenting here made CoreAnimation wait ~340 ms per frame
	 * (worse than the old background copy): the vsync timer presents it.
	 */
	fDirty = true;
	IOLockUnlock(fLock);""", """	/*
	 * Present here, in the swapping thread: CoreAnimation reuses a surface
	 * once it is swapped, so a copy in the background read half-redrawn
	 * frames (build 46). With display surfaces cached (SweetSurface
	 * display) the copy is short. Frames left by the rate limit go through
	 * the present workloop.
	 */
	bool due = !fPowerOff && now - fLastPresent >= fMinGap;
	fDirty = !due;
	if (due) {
		fLastPresent = now;
	}
	IOLockUnlock(fLock);
	if (due) {
		present(rec);
	}""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok sync again')

# --- screen-off fade: whole dimmed frames into the back buffer, not in-place halving of the shown one
s = open(p, encoding='utf-8').read()
rep("""		/* Fade out: halve every channel each vsync, then black, then idle. */
		uint32_t step = fb->fFadeStep;
		if (step <= 6) {
			fb->fFadeStep = step + 1;
		}
		IOLockUnlock(fb->fLock);
		if (step <= 6) {""", """		/*
		 * A510F with the double buffer: the present workloop redraws the
		 * last frame at 1/2, 1/4, 1/8 brightness, then black, each into
		 * the hidden buffer and flipped (the in-place halving below read
		 * the write-combined panel memory uncached and showed it drawn
		 * top to bottom).
		 */
		if (fb->fFlip && fb->fPresentTimer != NULL) {
			uint32_t fstep = fb->fFadeStep;
			bool go = fstep <= 3 && !fb->fPresentBusy;
			if (go) {
				fb->fFadeStep = fstep + 1;
				fb->fPresentBusy = true;
			}
			IOLockUnlock(fb->fLock);
			if (go) {
				fb->fPresentTimer->setTimeoutUS(1);
			}
			sender->setTimeoutUS(SWEET_FB_VSYNC_US);
			return;
		}
		/* Fade out: halve every channel each vsync, then black, then idle. */
		uint32_t step = fb->fFadeStep;
		if (step <= 6) {
			fb->fFadeStep = step + 1;
		}
		IOLockUnlock(fb->fLock);
		if (step <= 6) {""")
rep("""	AppleCLCD *fb = (AppleCLCD *)owner;
	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
	IOLockLock(fb->fLock);
	if (rec != NULL) {""", """	AppleCLCD *fb = (AppleCLCD *)owner;
	IOLockLock(fb->fLock);
	bool off = fb->fPowerOff;
	uint32_t fstep = fb->fFadeStep;
	IOLockUnlock(fb->fLock);
	if (off) {
		if (fstep >= 1 && fstep <= 3 && fb->fHaveLast) {
			fb->fDim = fstep;               /* 1/2, 1/4, 1/8 */
			fb->present(fb->fLastRec);
			fb->fDim = 0;
		} else {
			IOLockLock(fb->fPresentLock);
			fb->waitFlipped();
			uintptr_t back = fb->fBufVA[fb->fShown ^ 1];
			bzero((void *)back, (size_t)fb->fRowBytes * fb->fHeight);
			fb->flipTo(fb->fShown ^ 1);
			IOLockUnlock(fb->fPresentLock);
		}
		IOLockLock(fb->fLock);
		fb->fPresentBusy = false;
		IOLockUnlock(fb->fLock);
		return;
	}
	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
	IOLockLock(fb->fLock);
	if (rec != NULL) {""")
rep("""	IOWorkLoop         *fPresentLoop;
""", """	IOWorkLoop         *fPresentLoop;
	uint8_t             fLastRec[SWEET_FB_SWAP_REC_SIZE];   /* last presented swap (fade) */
	bool                fHaveLast;
	uint32_t            fDim;           /* fade: shift right by fDim (presentFit) */
""")
rep("""	IOLockLock(fPresentLock);
	uint64_t tw = mach_absolute_time();""", """	IOLockLock(fPresentLock);
	if (rec != fLastRec) {
		memcpy(fLastRec, rec, SWEET_FB_SWAP_REC_SIZE);
		fHaveLast = true;
	}
	uint64_t tw = mach_absolute_time();""")
rep("""				fRowBuf[px] = convert ? sweet_fb_pixel(fmt, row[lx]) : row[lx];""",
    """				uint32_t v = convert ? sweet_fb_pixel(fmt, row[lx]) : row[lx];
				fRowBuf[px] = fDim ? (v >> fDim) & (0x01010101u * (0xffu >> fDim)) : v;""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok fade')

# --- wake without the stale frame, slower fade, memory line every 10 s
s = open(p, encoding='utf-8').read()
rep("""			if (off != fFB->fPowerOff) {
				fFB->fPowerOff = off;
				fFB->fFadeStep = 0;
				fFB->fDirty = true;     /* on: redraw the latest frame */
			}""", """			if (off != fFB->fPowerOff) {
				fFB->fPowerOff = off;
				fFB->fFadeStep = 0;
				a510f_bootscreen_display(off);  /* round 92: the boot screen stops and clears */
				/*
				 * A510F: on wake, wait for CoreAnimation's new frame (the
				 * lock screen) instead of showing the one from before
				 * the screen went off; the vsync timer shows the old one
				 * only if nothing comes within 0.5 s.
				 */
				fFB->fDirty = false;
				fFB->fWakeSkip = !off;
				fFB->fWakeAt = mach_absolute_time();
			}""")
rep("""	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	/*
	 * Present here, in the swapping thread:""", """	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	fWakeSkip = false;
	/*
	 * Present here, in the swapping thread:""")
rep("""			uint32_t fstep = fb->fFadeStep;
			bool go = fstep <= 3 && !fb->fPresentBusy;""", """			uint32_t fstep = fb->fFadeStep;
			/* one step every 6 vsyncs (~0.1 s plus the redraw): ~0.5 s in all */
			bool go = fstep <= 3 && !fb->fPresentBusy && (count % 6) == 0;""")
rep("""	/*
	 * A510F: the panel copy runs on its own workloop (presentFired). Run""", """	if (fb->fWakeSkip && now - fb->fWakeAt > fb->fWakeWait) {
		fb->fWakeSkip = false;
		fb->fDirty = true;              /* nothing new since the wake: show the last frame */
	}
	if ((count % 600) == 0) {
		/* A510F: memory every 10 s (thrashing in the wallpaper editor) */
		uint64_t sb = 0, bb = 0;
		uint32_t sn = 0, bn = 0;
		sweet_surface_stats(&sb, &sn);
		sweet_mali_bo_stats(&bb, &bn);
		IOLog("SWEET MEM: free %llu MB, wired %llu MB | surfaces %u = %llu MB | GPU buffers %u = %llu MB@NL@",
		    (uint64_t)vm_page_free_count * page_size >> 20, (uint64_t)vm_page_wire_count * page_size >> 20,
		    sn, sb >> 20, bn, bb >> 20);
	}
	/*
	 * A510F: the panel copy runs on its own workloop (presentFired). Run""")
rep("""	bool                fHaveLast;
""", """	bool                fHaveLast;
	bool                fWakeSkip;      /* display just on: wait for a new frame */
	uint64_t            fWakeAt, fWakeWait;
""")
rep("""	fPresentLock = IOLockAlloc();
""", """	fPresentLock = IOLockAlloc();
	nanoseconds_to_absolutetime(500000000ull, &fWakeWait);
""")
rep("""extern "C" vm_offset_t ml_io_map(vm_offset_t phys_addr, vm_size_t size);
""", """extern "C" vm_offset_t ml_io_map(vm_offset_t phys_addr, vm_size_t size);
extern "C" void sweet_surface_stats(uint64_t *bytes, uint32_t *count);     /* SweetSurface.cpp */
extern "C" void sweet_mali_bo_stats(uint64_t *bytes, uint32_t *count);     /* SweetMali.cpp */
extern "C" unsigned int vm_page_free_count, vm_page_wire_count;
""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok wake/fade/mem')

# --- autopilot screenshots (sweet_mmc.c sweet_auto): a downscaled copy of the shown buffer
rep("""	setProperty(kIOUserClientClassKey, "IOMobileFramebufferUserClient");
	setProperty("external", false);""", """	sweet_fb_instance = this;
	setProperty(kIOUserClientClassKey, "IOMobileFramebufferUserClient");
	setProperty("external", false);""")
rep("""extern "C" void sweet_surface_stats(uint64_t *bytes, uint32_t *count);     /* SweetSurface.cpp */
""", """extern "C" void sweet_surface_stats(uint64_t *bytes, uint32_t *count);     /* SweetSurface.cpp */
class AppleCLCD;
static AppleCLCD *sweet_fb_instance;
extern "C" int sweet_fb_shot(uint16_t *out, uint32_t maxpix, uint32_t div, uint32_t *w, uint32_t *h, uint32_t *flags);
""")
rep("""bool
AppleCLCD::start(IOService *provider)
{""", """/*
 * A510F autopilot (sweet_mmc.c): the buffer the panel shows, every div-th
 * pixel of every div-th row, as RGB565. flags: bit 0 display off, bit 1
 * double buffer, bits 8.. the shown buffer. Reads only, no lock: a flip in
 * the middle tears the picture at worst.
 */
extern "C" int
sweet_fb_shot(uint16_t *out, uint32_t maxpix, uint32_t div, uint32_t *w, uint32_t *h, uint32_t *flags)
{
	AppleCLCD *fb = sweet_fb_instance;
	if (fb == NULL || div == 0) {
		return 6;       /* ENXIO */
	}
	uint32_t ow = fb->fWidth / div, oh = fb->fHeight / div;
	if ((uint64_t)ow * oh > maxpix) {
		return 22;      /* EINVAL */
	}
	uintptr_t base = fb->frontVA();
	for (uint32_t y = 0; y < oh; y++) {
		const volatile uint32_t *row = (const volatile uint32_t *)(base + (uint64_t)y * div * fb->fRowBytes);
		uint16_t *o = out + (uint64_t)y * ow;
		for (uint32_t x = 0; x < ow; x++) {
			uint32_t px = row[x * div];
			o[x] = (uint16_t)(((px >> 8) & 0xf800) | ((px >> 5) & 0x07e0) | ((px >> 3) & 0x001f));
		}
	}
	*w = ow;
	*h = oh;
	*flags = (fb->fPowerOff ? 1u : 0u) | (fb->fFlip ? 2u : 0u) | (fb->fShown << 8);
	return 0;
}

bool
AppleCLCD::start(IOService *provider)
{""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok shot')

# --- log every new layer geometry, not just the first 16 swaps (the top-left copy)
rep("""		if (sweet_fb_swaps_logged < 16) {
			sweet_fb_swaps_logged++;""", """		uint64_t sig = ((uint64_t)layer << 60) ^ ((uint64_t)(s ? s->width : 0) << 44) ^
		    ((uint64_t)(s ? s->height : 0) << 30) ^ ((uint64_t)get32(a, 8) << 17) ^ get32(a, 12) ^
		    ((uint64_t)(uint32_t)dx << 50) ^ ((uint64_t)(uint32_t)dy << 36) ^ ((uint64_t)(uint32_t)w << 22) ^
		    ((uint64_t)(uint32_t)h << 8) ^ ((uint64_t)(uint32_t)sx << 40) ^ ((uint64_t)(uint32_t)sy << 26);
		bool newsig = true;
		for (uint32_t k = 0; k < sweet_fb_sig_n && newsig; k++) {
			newsig = sweet_fb_sig[k] != sig;
		}
		if (newsig && sweet_fb_sig_n < 64) {
			sweet_fb_sig[sweet_fb_sig_n++] = sig;
		}
		if (sweet_fb_swaps_logged < 16 || (newsig && sweet_fb_sig_n < 64)) {
			sweet_fb_swaps_logged++;""")
rep("""static uint32_t sweet_fb_swaps_logged;
""", """static uint32_t sweet_fb_swaps_logged;
static uint64_t sweet_fb_sig[64];       /* layer geometries seen (A510F) */
static uint32_t sweet_fb_sig_n;
""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok sig')

# --- wake: hold CA's frames for fWakeWait (it first sends the old home screen), then show the newest
rep("""	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	fWakeSkip = false;
	/*""", """	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	if (fWakeSkip || now - fWakeAt < fWakeWait * 4) {
		static uint32_t wake_logged;
		if (wake_logged < 200) {
			uint64_t ns = 0;
			absolutetime_to_nanoseconds(now - fWakeAt, &ns);
			wake_logged++;
			IOLog("SWEET FB: swap %u at wake +%llu ms%s@NL@", get32(rec, 0x50), ns / 1000000,
			    fWakeSkip ? " (held)" : "");
		}
	}
	if (fWakeSkip) {
		/* the vsync timer shows the newest one when fWakeWait is over */
		IOLockUnlock(fLock);
		return;
	}
	/*""")
rep("""	nanoseconds_to_absolutetime(500000000ull, &fWakeWait);""",
    """	uint32_t wake_ms = 800;
	PE_parse_boot_argn("sweetfb_wake_ms", &wake_ms, sizeof(wake_ms));
	nanoseconds_to_absolutetime((uint64_t)wake_ms * 1000000ull, &fWakeWait);""")
rep("""		fb->fDirty = true;              /* nothing new since the wake: show the last frame */""",
    """		fb->fDirty = true;              /* the newest frame (held since the wake), or the last one */""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok wake hold')

# --- fit scale: tight loop on 4 CPUs (fit_fast.inc), per-band cache invalidation
FIT = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fit_fast.inc'), encoding='utf-8').read()
rep("""extern "C" int
sweet_fb_shot(""", FIT.replace(chr(92) + 'n', '@NL@') + """extern "C" int
sweet_fb_shot(""")
rep("""	fRowBuf = (uint32_t *)IOMallocData((vm_size_t)fWidth * 4);
""", """	fRowBuf = (uint32_t *)IOMallocData((vm_size_t)fWidth * 4);
	sweet_fit_setup(fWidth);
""")
rep("""		if (src != 0 && s->memory != NULL && s->offset < s->memory->getLength()) {
			sweet_fb_dc_civac(""", """		if (!fFit && src != 0 && s->memory != NULL && s->offset < s->memory->getLength()) {
			/* (fit: presentFit drops the lines it reads, band by band) */
			sweet_fb_dc_civac(""")
rep("""	const bool convert = fmt == SWEET_FMT_L10R || fmt == SWEET_FMT_W30R;
""", """	const bool convert = fmt == SWEET_FMT_L10R || fmt == SWEET_FMT_W30R;
	if (!convert) {
		/* the fade too: dimmed in the same fast copy (the slow path did not dim without fRowBuf) */
		struct sweet_fit_job j = {
			base, s->bytesPerRow, fDraw, fRowBytes, fFitCol, sx, sy, dx, dy, w, h,
			px0, px1, py0, py1, fFitNum, fFitDen, fDim,
		};
		sweet_fit_run(&j);
		return;
	}
	sweet_fb_dc_civac((uintptr_t)base, s->memory->getLength() - s->offset);
""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok fit fast')

# --- pipelined present: the swap hands the frame to the present thread; the next swap waits for it
rep("""	bool due = !fPowerOff && now - fLastPresent >= fMinGap;
	fDirty = !due;
	if (due) {
		fLastPresent = now;
	}
	IOLockUnlock(fLock);
	if (due) {
		present(rec);
	}""", """	bool due = !fPowerOff && now - fLastPresent >= fMinGap;
	if (due && sweet_fb_async && fPresentTimer != NULL) {
		/*
		 * A510F (sweetfb_async, default 1): CoreAnimation alternates two
		 * surfaces, so the copy of this one can run while it draws the
		 * next into the other; only the next swap waits for this copy
		 * (before CA can draw into this surface again).
		 */
		uint64_t w0 = mach_absolute_time();
		while (fPresentBusy) {
			IOLockSleep(fLock, &fPresentBusy, THREAD_UNINT);
		}
		fTSwapWait += mach_absolute_time() - w0;
		memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);  /* the newest swap */
		fPresentBusy = true;
		fDirty = true;
		fLastPresent = mach_absolute_time();
		IOLockUnlock(fLock);
		fPresentTimer->setTimeoutUS(1);
		due = false;
	} else {
		fDirty = !due;
		if (due) {
			fLastPresent = now;
		}
		IOLockUnlock(fLock);
	}
	if (due) {
		present(rec);
	}""")
# wake the waiting swap when a present ends
rep("""		IOLockLock(fb->fLock);
		fb->fPresentBusy = false;
		IOLockUnlock(fb->fLock);
		return;
	}""", """		IOLockLock(fb->fLock);
		fb->fPresentBusy = false;
		IOLockWakeup(fb->fLock, &fb->fPresentBusy, false);
		IOLockUnlock(fb->fLock);
		return;
	}""")
rep("""	IOLockLock(fb->fLock);
	fb->fPresentBusy = false;
	IOLockUnlock(fb->fLock);
}""", """	IOLockLock(fb->fLock);
	fb->fPresentBusy = false;
	IOLockWakeup(fb->fLock, &fb->fPresentBusy, false);
	IOLockUnlock(fb->fLock);
}""")
rep("""	bool                fHaveLast;
""", """	bool                fHaveLast;
	uint64_t            fTSwapWait;     /* swaps waiting for the previous present (async) */
	uint64_t            fPresentsAt10s;
""")
rep("""	fRowBuf = (uint32_t *)IOMallocData((vm_size_t)fWidth * 4);
""", """	PE_parse_boot_argn("sweetfb_async", &sweet_fb_async, sizeof(sweet_fb_async));
	fRowBuf = (uint32_t *)IOMallocData((vm_size_t)fWidth * 4);
""")
rep("""static IOLock              *sweet_fit_lock;""", """#ifndef THREAD_UNINT
#define THREAD_UNINT 0
#endif
static uint32_t             sweet_fb_async = 1;
static IOLock              *sweet_fit_lock;""")
# frames per second in the 10 s memory line
rep("""		IOLog("SWEET MEM: free %llu MB, wired %llu MB | surfaces %u = %llu MB | GPU buffers %u = %llu MB@NL@",
		    (uint64_t)vm_page_free_count * page_size >> 20, (uint64_t)vm_page_wire_count * page_size >> 20,
		    sn, sb >> 20, bn, bb >> 20);""", """		uint64_t sw = 0;
		absolutetime_to_nanoseconds(fb->fTSwapWait, &sw);
		fb->fTSwapWait = 0;
		IOLog("SWEET MEM: free %llu MB, wired %llu MB | surfaces %u = %llu MB | GPU buffers %u = %llu MB | "
		    "%llu frames/10 s, swaps waited %llu ms@NL@",
		    (uint64_t)vm_page_free_count * page_size >> 20, (uint64_t)vm_page_wire_count * page_size >> 20,
		    sn, sb >> 20, bn, bb >> 20, fb->fPresents - fb->fPresentsAt10s, sw / 1000000);
		fb->fPresentsAt10s = fb->fPresents;""")
# GPU job queue (SweetMali): the frame's render jobs may still be running; copy after them
rep("""extern "C" void sweet_mali_bo_stats(uint64_t *bytes, uint32_t *count);     /* SweetMali.cpp */
""", """extern "C" void sweet_mali_bo_stats(uint64_t *bytes, uint32_t *count);     /* SweetMali.cpp */
extern "C" uint64_t sweet_mali_seq(void);                                   /* SweetMali.cpp */
extern "C" void sweet_mali_wait_seq(uint64_t seq);
""")
rep("""AppleCLCD::present(const uint8_t *rec)
{
	uint32_t mask = get32(rec, 0x104);
	uint64_t t0 = mach_absolute_time();
""", """AppleCLCD::present(const uint8_t *rec)
{
	uint32_t mask = get32(rec, 0x104);
	sweet_mali_wait_seq(sweet_mali_seq());          /* every GPU job queued so far is done */
	uint64_t t0 = mach_absolute_time();
""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok async')

# Screen-off fade: begin at the first vsync after "display off" and step every
# 2 vsyncs (~0.15 s in all, about an iPhone's); log each step's time since off.
rep("""			/* one step every 6 vsyncs (~0.1 s plus the redraw): ~0.5 s in all */
			bool go = fstep <= 3 && !fb->fPresentBusy && (count % 6) == 0;""", """			/* first step at once, then every 2 vsyncs: ~0.15 s in all */
			bool go = fstep <= 3 && !fb->fPresentBusy && (fstep == 0 || (count % 2) == 0);""")
rep("""	if (off) {
		if (fstep >= 1 && fstep <= 3 && fb->fHaveLast) {""", """	if (off) {
		{
			uint64_t ns = 0;
			absolutetime_to_nanoseconds(mach_absolute_time() - fb->fOffAt, &ns);
			IOLog("SWEET FB: fade step %u at off +%llu ms%s@NL@", fstep, ns / 1000000,
			    fb->fHaveLast ? "" : " (no last frame)");
		}
		if (fstep >= 1 && fstep <= 3 && fb->fHaveLast) {""")
rep("""				fFB->fPowerOff = off;
				fFB->fFadeStep = 0;""", """				fFB->fPowerOff = off;
				fFB->fFadeStep = 0;
				if (off) {
					fFB->fOffAt = mach_absolute_time();
				}""")
rep("""	bool          fPowerOff;      /* RequestPowerChange(0) */""", """	bool          fPowerOff;      /* RequestPowerChange(0) */
	uint64_t      fOffAt;         /* when it went off (fade log) */""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok fade timing')

# Boot hold: at startup backboardd turns the display on and draws an early
# lock screen (half-drawn wallpaper), SpringBoard turns it off while it sets
# up, then on again (round 18: on -> 2 swaps -> off -> on, no key). Hold the
# frames of the first "on" of the boot for up to sweetfb_boot_hold_ms
# (default 8000): the console stays until the real lock screen.
rep("""	uint64_t            fWakeAt, fWakeWait;""", """	uint64_t            fWakeAt, fWakeWait;
	uint64_t            fHoldWait;      /* this hold: fWakeWait, or the boot hold */
	bool                fBootSeen;      /* the first "display on" of the boot came */""")
rep("""	if (fb->fWakeSkip && now - fb->fWakeAt > fb->fWakeWait) {""", """	if (fb->fWakeSkip && now - fb->fWakeAt > (fb->fHoldWait ? fb->fHoldWait : fb->fWakeWait)) {""")
rep("""				fFB->fDirty = false;
				fFB->fWakeSkip = !off;
				fFB->fWakeAt = mach_absolute_time();
			}""", """				fFB->fDirty = false;
				fFB->fWakeSkip = !off;
				fFB->fWakeAt = mach_absolute_time();
				fFB->fHoldWait = fFB->fWakeWait;
				if (!off) {
					fFB->fBootSeen = true;
				}
			} else if (!off && !fFB->fBootSeen) {
				/* the first "on" of the boot (no change: it starts on): boot hold */
				uint32_t ms = 8000;
				PE_parse_boot_argn("sweetfb_boot_hold_ms", &ms, sizeof(ms));
				fFB->fBootSeen = true;
				if (ms > 0) {
					fFB->fDirty = false;
					fFB->fWakeSkip = true;
					fFB->fWakeAt = mach_absolute_time();
					nanoseconds_to_absolutetime((uint64_t)ms * 1000000ull, &fFB->fHoldWait);
					IOLog("SWEET FB: boot hold: frames held up to %u ms@NL@", ms);
				}
			}""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok boot hold')

# Fade frames found no surface (round 19 bursts: full-brightness frames, then
# black): CA drops its display surfaces at "display off", so the lookup by id
# failed and the dim redraw drew nothing over an older frame. Keep a
# reference to each layer's last surface; the fade redraws from it.
rep("""	uint32_t            fDim;           /* fade: shift right by fDim (presentFit) */""",
    """	uint32_t            fDim;           /* fade: shift right by fDim (presentFit) */
	SweetSurface       *fFadeSurf[SWEET_FB_LAYERS];     /* last surface of each layer, kept for the fade */""")
rep("""		SweetSurface *s = sweet_surface_copy(id);""", """		SweetSurface *s = NULL;
		if (fDim != 0 && fFadeSurf[layer] != NULL) {
			s = fFadeSurf[layer];   /* CA may have dropped it at display off */
			s->retain();
		} else {
			s = sweet_surface_copy(id);
			if (s != NULL && fFadeSurf[layer] != s) {
				OSSafeReleaseNULL(fFadeSurf[layer]);
				s->retain();
				fFadeSurf[layer] = s;
			}
		}""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok fade surfaces')

# Fade debug (round 22: dim steps ran and flipped but frames stayed bright):
# what each dim redraw finds per layer, and whether the fast copy ran.
rep("""		if (fDim != 0 && fFadeSurf[layer] != NULL) {
			s = fFadeSurf[layer];   /* CA may have dropped it at display off */
			s->retain();
		} else {""", """		if (fDim != 0 && fFadeSurf[layer] != NULL) {
			s = fFadeSurf[layer];   /* CA may have dropped it at display off */
			s->retain();
			IOLog("SWEET FB: fade dim %u layer %u id %u: kept surface %ux%u fmt 0x%x mem %p@NL@", fDim, layer, id,
			    s->width, s->height, s->pixelFormat, s->memory);
		} else {
			if (fDim != 0) {
				IOLog("SWEET FB: fade dim %u layer %u id %u: no kept surface@NL@", fDim, layer, id);
			}""")
rep("""	if (!convert) {
		/* the fade too: dimmed in the same fast copy (the slow path did not dim without fRowBuf) */""", """	if (fDim != 0) {
		IOLog("SWEET FB: fade copy dim %u: fit rows %d..%d cols %d..%d into %p@NL@", fDim, py0, py1, px0, px1,
		    (void *)fDraw);
	}
	if (!convert) {
		/* the fade too: dimmed in the same fast copy (the slow path did not dim without fRowBuf) */""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok fade debug')

# Fade: the dim redraws found no layers (round 23: no per-layer lines), so
# fLastRec was an empty swap (CA's last frame before display off). Remember
# only swaps that show at least one surface.
rep("""	IOLockLock(fPresentLock);
	if (rec != fLastRec) {
		memcpy(fLastRec, rec, SWEET_FB_SWAP_REC_SIZE);
		fHaveLast = true;
	}""", """	IOLockLock(fPresentLock);
	if (rec != fLastRec) {
		bool shows = false;
		for (uint32_t l = 0; l < SWEET_FB_LAYERS; l++) {
			shows |= (mask & (1u << l)) && get32(rec, 0x54 + 4 * l) != 0;
		}
		if (shows) {
			memcpy(fLastRec, rec, SWEET_FB_SWAP_REC_SIZE);
			fHaveLast = true;
		} else {
			static unsigned told;
			if (told++ < 5) {
				IOLog("SWEET FB: swap %u shows no surface (mask 0x%x): not kept for the fade@NL@", get32(rec, 0x50), mask);
			}
		}
	}""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok fade last frame')

# Full-resolution rows for the autopilot's "shotrow" (div = (Y + 1) << 16): thin
# lines are lost at the usual 1/4 size (user: "really thin" line in App Library).
rep("""	uint32_t ow = fb->fWidth / div, oh = fb->fHeight / div;
	if ((uint64_t)ow * oh > maxpix) {
		return 22;      /* EINVAL */
	}
	uintptr_t base = fb->frontVA();
	for (uint32_t y = 0; y < oh; y++) {
		const volatile uint32_t *row = (const volatile uint32_t *)(base + (uint64_t)y * div * fb->fRowBytes);""", """	uint32_t y0 = 0;
	if (div >= 0x10000) {
		y0 = (div >> 16) - 1;
		div = 1;
	}
	uint32_t ow = fb->fWidth / div, oh = fb->fHeight / div;
	if (y0 != 0 || (uint64_t)ow * oh > maxpix) {
		if (y0 == 0 && div != 1) {
			return 22;      /* EINVAL */
		}
		if (y0 >= fb->fHeight) {
			return 22;
		}
		oh = (uint32_t)(maxpix / ow);
		if (oh > fb->fHeight - y0) {
			oh = fb->fHeight - y0;
		}
	}
	uintptr_t base = fb->frontVA() + (uint64_t)y0 * fb->fRowBytes;
	for (uint32_t y = 0; y < oh; y++) {
		const volatile uint32_t *row = (const volatile uint32_t *)(base + (uint64_t)y * div * fb->fRowBytes);""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok shotrow')

# Round 38: a slower, smooth screen-off fade (user: "the iPhone's dont have it
# so fast"). fDim is now 256 - brightness (a multiply, not a shift), 7 eased
# steps every 3 vsyncs then black: ~0.35-0.4 s instead of 3 halvings in ~0.15 s.
s = open(p, encoding='utf-8').read()
rep("""	uint32_t            fDim;           /* fade: shift right by fDim (presentFit) */""",
    """	uint32_t            fDim;           /* fade: 256 - brightness/256 (presentFit) */""")
rep("""			/* first step at once, then every 2 vsyncs: ~0.15 s in all */
			bool go = fstep <= 3 && !fb->fPresentBusy && (fstep == 0 || (count % 2) == 0);""",
    """			/* first step at once, then every 3 vsyncs: 7 dim steps + black, ~0.4 s */
			bool go = fstep <= 7 && !fb->fPresentBusy && (fstep == 0 || (count % 3) == 0);""")
rep("""		if (fstep >= 1 && fstep <= 3 && fb->fHaveLast) {
			fb->fDim = fstep;               /* 1/2, 1/4, 1/8 */""",
    """		if (fstep >= 1 && fstep <= 7 && fb->fHaveLast) {
			/* eased brightness out of 256: 80%, 62%, 46%, 32%, 20%, 11%, 5% */
			static const uint16_t bright[8] = { 256, 205, 159, 118, 82, 51, 28, 13 };
			fb->fDim = 256 - bright[fstep];""")
rep("""				fRowBuf[px] = fDim ? (v >> fDim) & (0x01010101u * (0xffu >> fDim)) : v;""",
    """				fRowBuf[px] = fDim ? (((((v & 0x00ff00ffu) * (256 - fDim)) >> 8) & 0x00ff00ffu) |
				    ((((v >> 8) & 0x00ff00ffu) * (256 - fDim)) & 0xff00ff00u)) : v;""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok smooth fade')

# Round 50: the boot screen (bsd/dev/a510f_touch.c, sweetboot=1) draws into
# the boot framebuffer until the GUI's first frame: stop it here.
s = open(p, encoding='utf-8').read()
rep("""	if (!fConsolePaused) {
		int quiet = 0;
		fConsolePaused = true;""", """	if (!fConsolePaused) {
		int quiet = 0;
		fConsolePaused = true;
		a510f_bootscreen_done();""")
rep("""extern "C" void sweet_surface_stats(uint64_t *bytes, uint32_t *count);     /* SweetSurface.cpp */""",
    """extern "C" void sweet_surface_stats(uint64_t *bytes, uint32_t *count);     /* SweetSurface.cpp */
extern "C" void a510f_bootscreen_done(void);                               /* bsd/dev/a510f_touch.c */
extern "C" void a510f_bootscreen_display(int off);                         /* bsd/dev/a510f_touch.c */""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok bootscreen done')

# Round 51b: the boot screen mapped the framebuffer itself (ml_io_map) and
# kmem_alloc panicked (no space in the io map, user photo). It now draws
# through this driver's own mapping of the shown buffer.
s = open(p, encoding='utf-8').read()
rep("""extern "C" int sweet_fb_shot(uint16_t *out, uint32_t maxpix, uint32_t div, uint32_t *w, uint32_t *h, uint32_t *flags);""",
    """extern "C" int sweet_fb_shot(uint16_t *out, uint32_t maxpix, uint32_t div, uint32_t *w, uint32_t *h, uint32_t *flags);
extern "C" uintptr_t sweet_fb_boot_canvas(uint32_t *w, uint32_t *h, uint32_t *rowbytes);""")
rep("""extern "C" int
sweet_fb_shot(uint16_t *out, uint32_t maxpix, uint32_t div, uint32_t *w, uint32_t *h, uint32_t *flags)
{
	AppleCLCD *fb = sweet_fb_instance;""", """extern "C" uintptr_t
sweet_fb_boot_canvas(uint32_t *w, uint32_t *h, uint32_t *rowbytes)
{
	AppleCLCD *fb = sweet_fb_instance;
	if (fb == NULL) {
		return 0;
	}
	*w = fb->fWidth;
	*h = fb->fHeight;
	*rowbytes = fb->fRowBytes;
	return fb->frontVA();
}

extern "C" int
sweet_fb_shot(uint16_t *out, uint32_t maxpix, uint32_t div, uint32_t *w, uint32_t *h, uint32_t *flags)
{
	AppleCLCD *fb = sweet_fb_instance;""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok boot canvas')

# Round 55: 8 cores. The shim no longer parks CPU1 as the display refresher
# (DECON trigger every 16 ms for the command-mode panel); this driver triggers
# DECON itself: every vsync tick (60 Hz), right after each flip and while
# waiting for a flip. sweet_decon_trigcon lets the panic path trigger too.
s = open(p, encoding='utf-8').read()
rep("""#define A510F_DECON_ADD0                0x0880""", """#define A510F_DECON_ADD0                0x0880
#define A510F_DECON_TRIGCON             0x06B0
extern "C" { volatile uint32_t *sweet_decon_trigcon; }          /* gicv2 panic wait (0103) */

static inline void
a510f_decon_kick(uintptr_t decon)
{
	if (decon != 0) {
		volatile uint32_t *t = (volatile uint32_t *)(decon + A510F_DECON_TRIGCON);
		uint32_t v = *t;
		if (v & 1u) {
			*t = v | 2u;            /* SWTRIGEN set: SWTRIGCMD (shim/shim.c decon_kick) */
		}
	}
}""")
rep("""		fDecon = ml_io_map(A510F_DECON_PA, 0x1000);""", """		fDecon = ml_io_map(A510F_DECON_PA, 0x1000);
		if (fDecon != 0) {
			sweet_decon_trigcon = (volatile uint32_t *)(fDecon + A510F_DECON_TRIGCON);
		}""")
rep("""	AppleCLCD *fb = (AppleCLCD *)owner;
	uint64_t now = mach_absolute_time();
	uint64_t count = ++fb->fVsyncCount;""", """	AppleCLCD *fb = (AppleCLCD *)owner;
	uint64_t now = mach_absolute_time();
	uint64_t count = ++fb->fVsyncCount;
	a510f_decon_kick(fb->fDecon);""")
rep("""	*update = *update | A510F_UPDATE_STANDALONE;
	fShown = idx;""", """	*update = *update | A510F_UPDATE_STANDALONE;
	fShown = idx;
	a510f_decon_kick(fDecon);""")
rep("""		if (!(*update & A510F_UPDATE_STANDALONE)) {
			return true;
		}
		if (i == 0) {
			fFlipWaits++;
		}
		IOSleep(1);""", """		if (!(*update & A510F_UPDATE_STANDALONE)) {
			return true;
		}
		if (i == 0) {
			fFlipWaits++;
		}
		if ((i % 4) == 3) {
			a510f_decon_kick(fDecon);
		}
		IOSleep(1);""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok 8 cores: decon kicks')

# --- round 64: native 1080p. sweetgl draws CoreAnimation's display surfaces at
# panel size into their top-left 1080x1920 (SweetMali selector 19 marks them
# nativeFit): copy those 1:1 instead of scaling 1242x2208 on the CPU. The wake
# fade (fDim) scales each channel as presentFit does.
rep("""		uint64_t t3 = mach_absolute_time();
		fTInval += t3 - t2;
		if (fFit) {
			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);""", """		uint64_t t3 = mach_absolute_time();
		fTInval += t3 - t2;
		if (fFit && s->nativeFit && src != 0 && bpe == 4 && fWidth == 1080 && fHeight == 1920 &&
		    s->width == 1242 && s->height == 2208 && s->bytesPerRow >= 1080 * 4 && sx == 0 && sy == 0 &&
		    s->memory != NULL && s->offset + (uint64_t)1920 * s->bytesPerRow <= s->memory->getLength()) {
			const uint8_t *sp = (const uint8_t *)(src + s->offset);
			sweet_fb_dc_civac((uintptr_t)sp, (uint64_t)1920 * s->bytesPerRow);
			uint32_t keep = fDim != 0 && fDim < 256 ? 256 - fDim : 256;
			for (uint32_t y = 0; y < 1920; y++) {
				const uint8_t *row = sp + (uint64_t)y * s->bytesPerRow;
				uint8_t *out = (uint8_t *)(fDraw + (uint64_t)y * fRowBytes);
				if (keep == 256) {
					memcpy(out, row, 1080 * 4);
				} else {
					for (uint32_t k = 0; k < 1080 * 4; k++) {
						out[k] = (uint8_t)((row[k] * keep) >> 8);
					}
				}
			}
			static bool told;
			if (!told) {
				told = true;
				IOLog("SWEET FB: surface %u drawn at panel size by the GPU: shown 1:1, no CPU scaling\\n", id);
			}
			fTScale += mach_absolute_time() - t3;
			OSSafeReleaseNULL(rmap);
			s->release();
			continue;
		}
		if (fFit) {
			presentFit(s, src, bpe, sx, sy, dx, dy, w, h);""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok native 1080p present')

# --- speed (round 101): a present waits only for its own frame's GPU jobs.
# present() waited for every job queued so far, i.e. also the next frame's
# jobs CoreAnimation queued after the swap, so the panel copy of frame N
# finished only after frame N+1's rendering and the next swap waited for it
# (round 98: GPU busy ~60% during swipes, frames ~14/s, swaps waited
# ~500 ms/10 s). The swap now records the newest job number (the frame's
# jobs were all submitted before it: CA flushes, then swaps); the present of
# that frame waits for that number only. Redraws of the last frame (fade)
# still wait for everything. Boot-arg sweetfb_allwait=1: the old wait.
rep("""	void present(const uint8_t *rec);""", """	void present(const uint8_t *rec, uint64_t seq = 0);
	uint64_t      fPendingSeq;    /* GPU job number at the pending swap */""")
rep("""AppleCLCD::present(const uint8_t *rec)
{
	uint32_t mask = get32(rec, 0x104);
	sweet_mali_wait_seq(sweet_mali_seq());          /* every GPU job queued so far is done */""", """AppleCLCD::present(const uint8_t *rec, uint64_t seq)
{
	uint32_t mask = get32(rec, 0x104);
	/* the jobs of this frame (queued before its swap), or every job so far */
	sweet_mali_wait_seq(seq != 0 && !sweet_fb_allwait ? seq : sweet_mali_seq());""")
rep("""	uint64_t now = mach_absolute_time();
	IOLockLock(fLock);
	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	if (fWakeSkip""", """	uint64_t now = mach_absolute_time();
	uint64_t seq = sweet_mali_seq();                /* this frame's GPU jobs are all queued */
	IOLockLock(fLock);
	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	fPendingSeq = seq;
	if (fWakeSkip""")
rep("""		memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);  /* the newest swap */""",
    """		memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);  /* the newest swap */
		fPendingSeq = seq;""")
rep("""	if (due) {
		present(rec);
	}
	if ((++sweet_fb_swap_count % 1000) == 0) {""", """	if (due) {
		present(rec, seq);
	}
	if ((++sweet_fb_swap_count % 1000) == 0) {""")
rep("""	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
	IOLockLock(fb->fLock);
	if (rec != NULL) {
		memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
		fb->fDirty = false;
	}
	IOLockUnlock(fb->fLock);
	if (rec != NULL) {
		fb->present(rec);""", """	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
	uint64_t seq = 0;
	IOLockLock(fb->fLock);
	if (rec != NULL) {
		memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
		seq = fb->fPendingSeq;
		fb->fDirty = false;
	}
	IOLockUnlock(fb->fLock);
	if (rec != NULL) {
		fb->present(rec, seq);""")
rep("""static uint32_t             sweet_fb_async = 1;""", """static uint32_t             sweet_fb_async = 1;
static uint32_t             sweet_fb_allwait;       /* 1: a present waits for every queued GPU job */""")
rep("""	PE_parse_boot_argn("sweetfb_async", &sweet_fb_async, sizeof(sweet_fb_async));""",
    """	PE_parse_boot_argn("sweetfb_async", &sweet_fb_async, sizeof(sweet_fb_async));
	PE_parse_boot_argn("sweetfb_allwait", &sweet_fb_allwait, sizeof(sweet_fb_allwait));""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok present waits for its own frame')

# --- round 119: the native 1:1 copy on the fit workers (4 CPUs, was one: ~13 ms a frame)
s = open(p, encoding='utf-8').read()
rep("""			const uint8_t *sp = (const uint8_t *)(src + s->offset);
			sweet_fb_dc_civac((uintptr_t)sp, (uint64_t)1920 * s->bytesPerRow);
			uint32_t keep = fDim != 0 && fDim < 256 ? 256 - fDim : 256;
			for (uint32_t y = 0; y < 1920; y++) {
				const uint8_t *row = sp + (uint64_t)y * s->bytesPerRow;
				uint8_t *out = (uint8_t *)(fDraw + (uint64_t)y * fRowBytes);
				if (keep == 256) {
					memcpy(out, row, 1080 * 4);
				} else {
					for (uint32_t k = 0; k < 1080 * 4; k++) {
						out[k] = (uint8_t)((row[k] * keep) >> 8);
					}
				}
			}""", """			const uint8_t *sp = (const uint8_t *)(src + s->offset);
			/* round 119: bands of rows on the fit workers (sweet_fit_band, col NULL) */
			struct sweet_fit_job nj = {
				sp, s->bytesPerRow, fDraw, fRowBytes, NULL, 0, 0, 0, 0, 1080, 1920,
				0, 1080, 0, 1920, 1, 1, fDim,
			};
			sweet_fit_run(&nj);""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok native copy on 4 CPUs')

# --- round 120: the swap does not wait for the previous present (display guard)
# Round 119: swaps still waited 2.3 s per 10 s while swiping although the
# copy took 5.8 ms: the present of frame N waits for frame N's GPU jobs,
# and CoreAnimation's display thread (~50% busy) sat in the swap of N+1
# until then, so frames landed on the 3rd vsync (~50 ms). Now at most one
# frame waits behind the running present and the swap returns; the GPU
# queue (SweetMali mali_guard_wait) holds a later frame's fragment jobs on
# a display surface until that surface's pending copy is done.
s = open(p, encoding='utf-8').read()
rep("""	uint64_t now = mach_absolute_time();
	uint64_t seq = sweet_mali_seq();                /* this frame's GPU jobs are all queued */
	IOLockLock(fLock);
	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	fPendingSeq = seq;""", """	uint64_t now = mach_absolute_time();
	uint64_t seq = sweet_mali_seq();                /* this frame's GPU jobs are all queued */
	IOLockLock(fLock);
	if (!fWakeSkip && !fPowerOff && sweet_fb_async && fPresentTimer != NULL && now - fLastPresent >= fMinGap) {
		/* round 120: wait only while a present runs AND another frame already waits behind it */
		uint64_t w0 = mach_absolute_time();
		while (fPresentBusy && fQueued) {
			IOLockSleep(fLock, &fPresentBusy, THREAD_UNINT);
		}
		fTSwapWait += mach_absolute_time() - w0;
	}
	memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);
	fPendingSeq = seq;""")
rep("""		uint64_t w0 = mach_absolute_time();
		while (fPresentBusy) {
			IOLockSleep(fLock, &fPresentBusy, THREAD_UNINT);
		}
		fTSwapWait += mach_absolute_time() - w0;
		memcpy(fPending, rec, SWEET_FB_SWAP_REC_SIZE);  /* the newest swap */
		fPendingSeq = seq;
		fPresentBusy = true;
		fDirty = true;
		fLastPresent = mach_absolute_time();
		IOLockUnlock(fLock);
		fPresentTimer->setTimeoutUS(1);
		due = false;""", """		sweet_fb_pend_mark(rec, seq);
		bool start = !fPresentBusy;
		if (start) {
			fPresentBusy = true;
		} else {
			fQueued = true;         /* presentFired takes it when the running present ends */
		}
		fDirty = true;
		fLastPresent = mach_absolute_time();
		IOLockUnlock(fLock);
		if (start) {
			fPresentTimer->setTimeoutUS(1);
		}
		due = false;""")
rep("""	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
	uint64_t seq = 0;
	IOLockLock(fb->fLock);
	if (rec != NULL) {
		memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
		seq = fb->fPendingSeq;
		fb->fDirty = false;
	}
	IOLockUnlock(fb->fLock);
	if (rec != NULL) {
		fb->present(rec, seq);
		IOFreeData(rec, SWEET_FB_SWAP_REC_SIZE);
	}
	IOLockLock(fb->fLock);
	fb->fPresentBusy = false;
	IOLockWakeup(fb->fLock, &fb->fPresentBusy, false);
	IOLockUnlock(fb->fLock);
}""", """	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);
	for (;;) {
		uint64_t seq = 0;
		IOLockLock(fb->fLock);
		if (rec != NULL) {
			memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
			seq = fb->fPendingSeq;
			fb->fDirty = false;
		}
		fb->fQueued = false;
		IOLockWakeup(fb->fLock, &fb->fPresentBusy, false);      /* a swap waiting for the queue slot */
		IOLockUnlock(fb->fLock);
		if (rec != NULL) {
			fb->present(rec, seq);
		} else {
			sweet_fb_pend_clear_all();
		}
		/* round 120: a frame queued behind this present: show it now */
		IOLockLock(fb->fLock);
		if (fb->fQueued && rec != NULL && !fb->fPowerOff) {
			IOLockUnlock(fb->fLock);
			continue;
		}
		fb->fQueued = false;
		sweet_fb_pend_clear_all();      /* nothing pending any more (also a frame dropped at power off) */
		fb->fPresentBusy = false;
		IOLockWakeup(fb->fLock, &fb->fPresentBusy, false);
		IOLockUnlock(fb->fLock);
		break;
	}
	if (rec != NULL) {
		IOFreeData(rec, SWEET_FB_SWAP_REC_SIZE);
	}
}""")
rep("""			IOLockUnlock(fb->fPresentLock);
		}
		IOLockLock(fb->fLock);
		fb->fPresentBusy = false;
		IOLockWakeup(fb->fLock, &fb->fPresentBusy, false);
		IOLockUnlock(fb->fLock);
		return;
	}
	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);""", """			IOLockUnlock(fb->fPresentLock);
		}
		IOLockLock(fb->fLock);
		fb->fQueued = false;            /* round 120: a frame queued at power off is dropped */
		sweet_fb_pend_clear_all();
		fb->fPresentBusy = false;
		IOLockWakeup(fb->fLock, &fb->fPresentBusy, false);
		IOLockUnlock(fb->fLock);
		return;
	}
	uint8_t *rec = (uint8_t *)IOMallocData(SWEET_FB_SWAP_REC_SIZE);""")
rep("""		OSSafeReleaseNULL(rmap);
		s->release();
	}
	if (fFlip && fDraw != fBufVA[fShown]) {
		flipTo(fShown ^ 1);
	}""", """		OSSafeReleaseNULL(rmap);
		s->release();
	}
	sweet_fb_pend_clear(rec, seq);  /* round 120: copied; the GPU may draw into these surfaces again */
	if (fFlip && fDraw != fBufVA[fShown]) {
		flipTo(fShown ^ 1);
	}""")
# round 121: fQueued beside fPresentBusy (after fTSwapWait it broke 0144's context: CI skipped 0144)
rep("""	bool                fPresentBusy;
	static void presentFired(""", """	bool                fPresentBusy;
	bool                fQueued;        /* round 120: a swapped frame waits behind the running present */
	static void presentFired(""")
rep("""static uint32_t             sweet_fb_async = 1;""", """static uint32_t             sweet_fb_async = 1;

/*
 * Round 120: display surfaces swapped but not yet copied to the panel, with
 * the GPU job number of their swap. SweetMali's worker asks before a
 * fragment job that uses one: a job queued after that swap draws the NEXT
 * frame into the surface and waits until the copy is done.
 */
#define SWEET_FB_PEND 4
static struct { uint32_t id; uint64_t seq; } sweet_fb_pend[SWEET_FB_PEND];
static IOSimpleLock *sweet_fb_pend_lock;
extern "C" void sweet_mali_guard_wake(void);                                /* SweetMali.cpp */
static uint32_t get32(const uint8_t *p, uint32_t off);

static void
sweet_fb_pend_mark(const uint8_t *rec, uint64_t seq)
{
	if (sweet_fb_pend_lock == NULL || seq == 0) {
		return;
	}
	uint32_t mask = get32(rec, 0x104);
	IOSimpleLockLock(sweet_fb_pend_lock);
	for (uint32_t l = 0; l < SWEET_FB_LAYERS; l++) {
		uint32_t id = get32(rec, 0x54 + 4 * l);
		if (!(mask & (1u << l)) || id == 0) {
			continue;
		}
		int slot = -1;
		for (int k = 0; k < SWEET_FB_PEND && slot < 0; k++) {
			slot = sweet_fb_pend[k].id == id ? k : -1;
		}
		for (int k = 0; k < SWEET_FB_PEND && slot < 0; k++) {
			slot = sweet_fb_pend[k].id == 0 ? k : -1;
		}
		if (slot >= 0) {
			sweet_fb_pend[slot].id = id;
			sweet_fb_pend[slot].seq = seq > sweet_fb_pend[slot].seq ? seq : sweet_fb_pend[slot].seq;
		}
	}
	IOSimpleLockUnlock(sweet_fb_pend_lock);
}

static void
sweet_fb_pend_clear(const uint8_t *rec, uint64_t seq)
{
	if (sweet_fb_pend_lock == NULL || seq == 0) {
		return;
	}
	uint32_t mask = get32(rec, 0x104);
	bool any = false;
	IOSimpleLockLock(sweet_fb_pend_lock);
	for (uint32_t l = 0; l < SWEET_FB_LAYERS; l++) {
		uint32_t id = get32(rec, 0x54 + 4 * l);
		for (int k = 0; k < SWEET_FB_PEND && (mask & (1u << l)) && id != 0; k++) {
			if (sweet_fb_pend[k].id == id && sweet_fb_pend[k].seq <= seq) {
				sweet_fb_pend[k].id = 0;
				sweet_fb_pend[k].seq = 0;
				any = true;
			}
		}
	}
	IOSimpleLockUnlock(sweet_fb_pend_lock);
	if (any) {
		sweet_mali_guard_wake();
	}
}

static void
sweet_fb_pend_clear_all(void)
{
	if (sweet_fb_pend_lock == NULL) {
		return;
	}
	bool any = false;
	IOSimpleLockLock(sweet_fb_pend_lock);
	for (int k = 0; k < SWEET_FB_PEND; k++) {
		any |= sweet_fb_pend[k].id != 0;
		sweet_fb_pend[k].id = 0;
		sweet_fb_pend[k].seq = 0;
	}
	IOSimpleLockUnlock(sweet_fb_pend_lock);
	if (any) {
		sweet_mali_guard_wake();
	}
}

/* SweetMali's worker: may a fragment job queued as `seq` draw into surface `id`? */
extern "C" bool
sweet_fb_surface_busy(uint32_t id, uint64_t seq)
{
	bool busy = false;
	if (sweet_fb_pend_lock == NULL) {
		return false;
	}
	IOSimpleLockLock(sweet_fb_pend_lock);
	for (int k = 0; k < SWEET_FB_PEND; k++) {
		busy |= sweet_fb_pend[k].id == id && sweet_fb_pend[k].seq != 0 && sweet_fb_pend[k].seq < seq;
	}
	IOSimpleLockUnlock(sweet_fb_pend_lock);
	return busy;
}""")
rep("""	PE_parse_boot_argn("sweetfb_async", &sweet_fb_async, sizeof(sweet_fb_async));""",
    """	PE_parse_boot_argn("sweetfb_async", &sweet_fb_async, sizeof(sweet_fb_async));
	sweet_fb_pend_lock = IOSimpleLockAlloc();""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok round 120 display guard')

# --- round 159: a swap may come before its frame's GPU jobs are queued (frame tickets, SweetMali.cpp)
# CoreAnimation's display thread spent ~13 of its ~32 ms per home screen
# frame waiting for sweetgl's worker, only so that the swap finds the
# frame's jobs in the queue. It goes on now; a swap that comes first keeps
# the frame's ticket: its present waits for the ticket, then for the jobs,
# and the display guard learns the job number when the ticket is submitted
# (until then no job of a later frame can be queued: the worker goes in order).
s = open(p, encoding='utf-8').read()
rep("""extern "C" void sweet_mali_wait_seq(uint64_t seq);
""", """extern "C" void sweet_mali_wait_seq(uint64_t seq);
/* round 159: 0 and the newest job, or the ticket of a frame whose jobs are still to come */
extern "C" uint64_t sweet_mali_swap_ticket(uint64_t *seq);
extern "C" bool sweet_mali_ticket_seq(uint64_t ticket, uint64_t *seq);
extern "C" uint64_t sweet_mali_ticket_wait(uint64_t ticket);
""")
rep("""	void present(const uint8_t *rec, uint64_t seq = 0);
	uint64_t      fPendingSeq;    /* GPU job number at the pending swap */""", """	void present(const uint8_t *rec, uint64_t seq = 0, uint64_t ticket = 0);
	uint64_t      fPendingSeq;    /* GPU job number at the pending swap */
	uint64_t      fPendingTicket; /* round 159: or, not 0: its frame ticket */""")
rep("""AppleCLCD::present(const uint8_t *rec, uint64_t seq)
{
	uint32_t mask = get32(rec, 0x104);
""", """AppleCLCD::present(const uint8_t *rec, uint64_t seq, uint64_t ticket)
{
	uint32_t mask = get32(rec, 0x104);
	if (ticket != 0) {
		seq = sweet_mali_ticket_wait(ticket);   /* round 159: until this frame's jobs are queued */
	}
""")
rep("""	uint64_t seq = sweet_mali_seq();                /* this frame's GPU jobs are all queued */
	IOLockLock(fLock);""", """	uint64_t seq = 0;
	uint64_t ticket = sweet_mali_swap_ticket(&seq); /* round 159: 0: this frame's GPU jobs are all queued */
	IOLockLock(fLock);""")
rep("""	fPendingSeq = seq;
""", """	fPendingSeq = seq;
	fPendingTicket = ticket;
""")
rep("""		sweet_fb_pend_mark(rec, seq);
		bool start = !fPresentBusy;""", """		sweet_fb_pend_mark(rec, seq, ticket);
		if (ticket != 0 && sweet_mali_ticket_seq(ticket, &seq)) {
			sweet_fb_pend_ready(ticket, seq);       /* submitted before the mark was there */
		}
		bool start = !fPresentBusy;""")
rep("""	if (due) {
		present(rec, seq);
	}""", """	if (due) {
		present(rec, seq, ticket);
	}""")
rep("""		uint64_t seq = 0;
		IOLockLock(fb->fLock);
		if (rec != NULL) {
			memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
			seq = fb->fPendingSeq;
""", """		uint64_t seq = 0, ticket = 0;
		IOLockLock(fb->fLock);
		if (rec != NULL) {
			memcpy(rec, fb->fPending, SWEET_FB_SWAP_REC_SIZE);
			seq = fb->fPendingSeq;
			ticket = fb->fPendingTicket;
""")
rep("""			fb->present(rec, seq);
""", """			fb->present(rec, seq, ticket);
""")
rep("""	sweet_fb_pend_clear(rec, seq);  /* round 120""", """	sweet_fb_pend_clear(rec, seq, ticket);  /* round 120""")
rep(""" * frame into the surface and waits until the copy is done.
 */
#define SWEET_FB_PEND 4
static struct { uint32_t id; uint64_t seq; } sweet_fb_pend[SWEET_FB_PEND];""", """ * frame into the surface and waits until the copy is done.
 * Round 159: a swap that came before its frame's jobs has a ticket and seq 0;
 * the seq follows when the ticket is submitted (sweet_fb_pend_ready).
 */
#define SWEET_FB_PEND 4
static struct { uint32_t id; uint64_t seq, ticket; } sweet_fb_pend[SWEET_FB_PEND];""")
rep("""static void
sweet_fb_pend_mark(const uint8_t *rec, uint64_t seq)
{
	if (sweet_fb_pend_lock == NULL || seq == 0) {""", """/* the jobs of ticket (and of older ones) are queued, the last one is seq */
extern "C" void sweet_fb_pend_ready(uint64_t ticket, uint64_t seq);
extern "C" void
sweet_fb_pend_ready(uint64_t ticket, uint64_t seq)
{
	if (sweet_fb_pend_lock == NULL) {
		return;
	}
	IOSimpleLockLock(sweet_fb_pend_lock);
	for (int k = 0; k < SWEET_FB_PEND; k++) {
		if (sweet_fb_pend[k].id != 0 && sweet_fb_pend[k].seq == 0 && sweet_fb_pend[k].ticket <= ticket) {
			sweet_fb_pend[k].seq = seq;
		}
	}
	IOSimpleLockUnlock(sweet_fb_pend_lock);
}

static void
sweet_fb_pend_mark(const uint8_t *rec, uint64_t seq, uint64_t ticket)
{
	if (sweet_fb_pend_lock == NULL || (seq == 0 && ticket == 0)) {""")
rep("""			sweet_fb_pend[slot].id = id;
			sweet_fb_pend[slot].seq = seq > sweet_fb_pend[slot].seq ? seq : sweet_fb_pend[slot].seq;
""", """			sweet_fb_pend[slot].id = id;
			sweet_fb_pend[slot].seq = ticket != 0 || seq > sweet_fb_pend[slot].seq ? seq : sweet_fb_pend[slot].seq;
			sweet_fb_pend[slot].ticket = ticket;
""")
rep("""sweet_fb_pend_clear(const uint8_t *rec, uint64_t seq)
{
	if (sweet_fb_pend_lock == NULL || seq == 0) {""", """sweet_fb_pend_clear(const uint8_t *rec, uint64_t seq, uint64_t ticket)
{
	if (sweet_fb_pend_lock == NULL || (seq == 0 && ticket == 0)) {""")
rep("""			if (sweet_fb_pend[k].id == id && sweet_fb_pend[k].seq <= seq) {
				sweet_fb_pend[k].id = 0;
				sweet_fb_pend[k].seq = 0;
""", """			if (sweet_fb_pend[k].id == id && (ticket != 0 && sweet_fb_pend[k].ticket != 0 ?
			    sweet_fb_pend[k].ticket <= ticket : sweet_fb_pend[k].seq != 0 && sweet_fb_pend[k].seq <= seq)) {
				sweet_fb_pend[k].id = 0;
				sweet_fb_pend[k].seq = 0;
				sweet_fb_pend[k].ticket = 0;
""")
rep("""		any |= sweet_fb_pend[k].id != 0;
		sweet_fb_pend[k].id = 0;
		sweet_fb_pend[k].seq = 0;
""", """		any |= sweet_fb_pend[k].id != 0;
		sweet_fb_pend[k].id = 0;
		sweet_fb_pend[k].seq = 0;
		sweet_fb_pend[k].ticket = 0;
""")
# a second swap before presentFired had taken the first frame wrote over it: that frame was lost, and
# its surface stayed marked, so the next frame's jobs on it waited for the guard's timeout (found on the PC)
rep("""		bool start = !fPresentBusy;
		if (start) {
			fPresentBusy = true;
		} else {
			fQueued = true;         /* presentFired takes it when the running present ends */
		}
""", """		bool start = !fPresentBusy;
		fPresentBusy = true;
		fQueued = true;         /* until presentFired takes it: at once, or when the running present ends */
""")
rep("""		if (slot >= 0) {
			sweet_fb_pend[slot].id = id;
""", """		if (slot >= 0) {
			again |= sweet_fb_pend[slot].id == id;
			sweet_fb_pend[slot].id = id;
""")
rep("""	uint32_t mask = get32(rec, 0x104);
	IOSimpleLockLock(sweet_fb_pend_lock);
	for (uint32_t l = 0; l < SWEET_FB_LAYERS; l++) {
		uint32_t id = get32(rec, 0x54 + 4 * l);
		if (!(mask & (1u << l)) || id == 0) {
			continue;
		}
		int slot = -1;""", """	uint32_t mask = get32(rec, 0x104);
	bool again = false;
	IOSimpleLockLock(sweet_fb_pend_lock);
	for (uint32_t l = 0; l < SWEET_FB_LAYERS; l++) {
		uint32_t id = get32(rec, 0x54 + 4 * l);
		if (!(mask & (1u << l)) || id == 0) {
			continue;
		}
		int slot = -1;""")
rep("""			sweet_fb_pend[slot].ticket = ticket;
		}
	}
	IOSimpleLockUnlock(sweet_fb_pend_lock);
}""", """			sweet_fb_pend[slot].ticket = ticket;
		}
	}
	IOSimpleLockUnlock(sweet_fb_pend_lock);
	if (again) {
		sweet_mali_guard_wake();        /* its frame was dropped: whoever waits for it looks again */
	}
}""")
open(p, 'w', encoding='utf-8', newline='\n').write(s)
print('ok round 159 frame tickets')
