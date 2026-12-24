#!/usr/bin/env python3
"""A510F sweetgl: take joranv1/ios-sailfish's tools/sweetgl (freedreno, Adreno)
and turn its gallium frontend and EAGL shim into the panfrost (Mali) build.

usage: adapt.py SAILFISH_SWEETGL_DIR OUT_DIR

eagl.c (CoreAnimation's EAGL/GLI layer), layerdump.c, gen-dispatch.py and
ios-dispatch.txt are GPU-independent and used as they are, except the
IOSurface import, which panfrost takes as a prime fd. sweetgl.c gets the
panfrost screen; its DRM emulation (sweet_drm.c, msm) is replaced by our
sweet_drm_pan.c.
"""
import os
import re
import shutil
import sys

src, out = sys.argv[1:3]
os.makedirs(out, exist_ok=True)
for f in ('eagl.c', 'eagl.h', 'gen-dispatch.py', 'ios-dispatch.txt', 'layerdump.c', 'sweetgl.c', 'sweetgl.h'):
    shutil.copy(os.path.join(src, f), os.path.join(out, f))


def edit(name, pairs, regex=()):
    p = os.path.join(out, name)
    s = open(p, encoding='utf-8').read()
    for a, b in pairs:
        n = s.count(a)
        assert n == 1, '%s: %d matches for %r' % (name, n, a[:80])
        s = s.replace(a, b)
    for a, b in regex:
        s, n = re.subn(a, b, s, count=1, flags=re.S)
        assert n == 1, '%s: no match for /%s/' % (name, a[:80])
    open(p, 'w', encoding='utf-8', newline='\n').write(s)
    print('adapt:', name)


edit('sweetgl.c', [
    ('#include "freedreno/drm/freedreno_drm_public.h"', '#include "panfrost/drm/panfrost_drm_public.h"'),
    ('#include "freedreno/driinfo_freedreno.h"', '#include "panfrost/driinfo_panfrost.h"'),
    ('fd_drm_screen_create_renderonly(fd, NULL, &cfg)', 'panfrost_drm_screen_create(fd, &cfg)'),
    ('"sweetgl: freedreno screen creation failed"', '"sweetgl: panfrost screen creation failed"'),
    ('"MESA GLES ON THE ADRENO WORKS"', '"MESA GLES ON THE MALI WORKS"'),
], regex=[
    # the log goes through SweetMali (sweet_drm_pan.c), not /dev/null
    (r'\nvoid\nsweet_drm_log\(const char \*fmt, \.\.\.\)\n\{.*?\n\}\n', '\n'),
    # freedreno settings -> Mali-T720 ones: Mesa lists Midgard v4 as GLES 2.0,
    # CoreAnimation's GL renderer and eagl.c ask for 3.x
    (r'/\*\n\t+ \* Render straight to memory.*?setenv\("IR3_SHADER_DEBUG", "nofp16", 0\);',
     'setenv("MESA_GLES_VERSION_OVERRIDE", "3.1", 0);'),
])

# Mesa 26.2's st_api_create_context calls fscreen->get_param without a NULL
# check (st_manager.c: invalidate_on_gl_viewport); sailfish's frontend leaves
# it unset -> jump to 0 in the first context creation (backboardd crash
# loop, boot of build 40). glthread would call set_background_context.
edit('sweetgl.c', [
    ("""struct sweetgl_ctx {""",
     """static int
sweetgl_fscreen_get_param(struct pipe_frontend_screen *fs, enum st_manager_param param)
{
	(void)fs;
	(void)param;
	return 0;       /* ST_MANAGER_BROKEN_INVALIDATE: no */
}

static void
sweetgl_fscreen_set_background_context(struct st_context *st, struct util_queue_monitoring *q)
{
	(void)st;
	(void)q;
}

struct sweetgl_ctx {"""),
    ("""				sweetgl_image_hooks(fscreen);""",
     """				fscreen->get_param = sweetgl_fscreen_get_param;
				fscreen->set_background_context = sweetgl_fscreen_set_background_context;
				sweetgl_image_hooks(fscreen);"""),
])

edit('eagl.c', [
    # Panfrost on Midgard has no texture barrier: glTextureBarrier set
    # GL_INVALID_OPERATION (MESA_DEBUG boot), which the IOSurface upload
    # paths then read as their own failure and dropped the image. Ending the
    # batch makes the next draws sample what was rendered (tiler GPU).
    ('''extern void _mesa_TextureBarrierNV(void);''',
     '''/* A510F: Midgard has no texture barrier; end the batch instead (adapt.py) */
static inline void
sgl_texture_barrier(void)
{
	glFlush();
}'''),
    ('''			_mesa_TextureBarrierNV();
			return;''',
     '''			sgl_texture_barrier();
			return;'''),
    ('''	_mesa_TextureBarrierNV();
	/* SWEETGL_TRACE: the first draws of each fbfetch program''',
     '''	sgl_texture_barrier();
	/* SWEETGL_TRACE: the first draws of each fbfetch program'''),
    # Panfrost has coherent framebuffer fetch on Midgard (pan_screen.c
    # caps->fbfetch, fbfetch_coherent): CA's blend-mode shaders keep
    # gl_LastFragData and read the tile buffer. sailfish's emulation sampled
    # the framebuffer as a texture behind a barrier, which on Midgard ended
    # the render pass: ~10 full-screen passes per frame (timing boot).
    ('''	if (strstr(src, "GL_EXT_shader_framebuffer_fetch") != NULL || strstr(src, "gl_LastFragData") != NULL) {
		src = fbfetch_rewrite(src);''',
     '''	if (!sgl_native_fbfetch() &&
	    (strstr(src, "GL_EXT_shader_framebuffer_fetch") != NULL || strstr(src, "gl_LastFragData") != NULL)) {
		src = fbfetch_rewrite(src);'''),
    ('''#define FBFETCH_UNIT 15''',
     '''#define FBFETCH_UNIT 15

/* A510F: the driver's own GL_EXT_shader_framebuffer_fetch (adapt.py), checked once */
static int
sgl_native_fbfetch(void)
{
	static int native = -1;
	if (native < 0) {
		const char *e = (const char *)glGetString(GL_EXTENSIONS);
		const char *emul = getenv("SWEETGL_FBFETCH_EMUL");      /* =1: the emulation (test) */
		native = e != NULL && strstr(e, "GL_EXT_shader_framebuffer_fetch") != NULL &&
		    !(emul != NULL && emul[0] == '1');
		sweet_drm_log("sweetgl: framebuffer fetch %s", native ? "native (Mesa)" : "emulated");
	}
	return native;
}'''),
    # safety net: a shader the native path cannot compile gets the emulation
    ('''	SGL_CUR(rctx);
	glCompileShader(H(shader));
	GLint ok = 0;
	glGetShaderiv(H(shader), GL_COMPILE_STATUS, &ok);
	if (!ok) {''',
     '''	SGL_CUR(rctx);
	glCompileShader(H(shader));
	GLint ok = 0;
	glGetShaderiv(H(shader), GL_COMPILE_STATUS, &ok);
	if (!ok && sgl_native_fbfetch()) {
		GLint len = 0;
		glGetShaderiv(H(shader), GL_SHADER_SOURCE_LENGTH, &len);
		char *fsrc = len > 0 ? malloc((size_t)len + 1) : NULL;
		if (fsrc != NULL) {
			glGetShaderSource(H(shader), len + 1, NULL, fsrc);
			if (strstr(fsrc, "gl_LastFragData") != NULL) {
				fsrc = fbfetch_rewrite(fsrc);
				if (n_fbfetch_shaders < FBFETCH_MAX) {
					fbfetch_shaders[n_fbfetch_shaders++] = H(shader);
				}
				const GLchar *one = fsrc;
				glShaderSource(H(shader), 1, &one, NULL);
				glCompileShader(H(shader));
				glGetShaderiv(H(shader), GL_COMPILE_STATUS, &ok);
				sweet_drm_log("sweetgl: shader %u: native framebuffer fetch failed, emulated: %s",
				    H(shader), ok ? "ok" : "failed too");
			}
			free(fsrc);
		}
	}
	if (!ok) {'''),
    # draw recorder: the last 64 draws, logged (with the fragment shaders'
    # sources) when a GPU job fails (sweet_drm_pan.c submit -> sweetgl_draw_ring_dump)
    ('''/* before a draw: each unit holds what the program samples there, rect scale set */
static bool
draw_prep(GLenum mode, GLsizei count)
{
	GLint prog = 0, unit = -1, w = 0, h = 0, scale = -1;
	bool fresh = false;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);''',
     '''/* A510F: ring of recent draws (adapt.py) */
#define RING_N 64
static struct ring_draw {
	GLint prog, fbo, vw, vh, tex0;
	GLenum mode;
	GLsizei count;
	uint32_t seq;
} ring[RING_N];
static uint32_t ring_seq;

static void
ring_note(GLint prog, GLenum mode, GLsizei count)
{
	struct ring_draw *r = &ring[ring_seq % RING_N];
	GLint vp[4] = {0};
	r->prog = prog;
	glGetIntegerv(GL_FRAMEBUFFER_BINDING, &r->fbo);
	glGetIntegerv(GL_VIEWPORT, vp);
	r->vw = vp[2];
	r->vh = vp[3];
	{
		GLint a = 0;
		glGetIntegerv(GL_ACTIVE_TEXTURE, &a);
		if (a != GL_TEXTURE0) {
			glActiveTexture(GL_TEXTURE0);
		}
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &r->tex0);
		if (a != GL_TEXTURE0) {
			glActiveTexture((GLenum)a);
		}
	}
	r->mode = mode;
	r->count = count;
	r->seq = ++ring_seq;
	/*
	 * A510F: an incomplete framebuffer makes Mesa drop the draw, or CA's
	 * offscreen passes land elsewhere (garbage at the screen's top left,
	 * black backdrops): check at the first draw into each binding.
	 */
	static GLint last_fbo = -1;
	static int fb_logged;
	if ((r->fbo != last_fbo || (ring_seq & 63) == 0) && fb_logged < 40) {
		last_fbo = r->fbo;
		GLenum st = glCheckFramebufferStatus(GL_DRAW_FRAMEBUFFER);
		if (st != GL_FRAMEBUFFER_COMPLETE) {
			GLint type = 0, name = 0, comp = 0, rs = 0, gs = 0, bs = 0, as = 0;
			if (r->fbo != 0) {
				glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
				    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &type);
				if (type != GL_NONE) {
					glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
					    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &name);
					glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
					    GL_FRAMEBUFFER_ATTACHMENT_COMPONENT_TYPE, &comp);
					glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
					    GL_FRAMEBUFFER_ATTACHMENT_RED_SIZE, &rs);
					glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
					    GL_FRAMEBUFFER_ATTACHMENT_GREEN_SIZE, &gs);
					glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
					    GL_FRAMEBUFFER_ATTACHMENT_BLUE_SIZE, &bs);
					glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
					    GL_FRAMEBUFFER_ATTACHMENT_ALPHA_SIZE, &as);
				}
			}
			while (glGetError() != GL_NO_ERROR) {
			}
			fb_logged++;
			sweet_drm_log("sweetgl: draw %u into INCOMPLETE fbo %d (status %#x): color0 type %#x name %d "
			    "comp %#x bits %d/%d/%d/%d, viewport %dx%d prog %d",
			    r->seq, r->fbo, st, type, name, comp, rs, gs, bs, as, r->vw, r->vh, prog);
		}
	}
	/* draws straight into the default framebuffer (CA always renders into FBOs) */
	static int fb0_logged;
	if (r->fbo == 0 && fb0_logged < 10) {
		fb0_logged++;
		sweet_drm_log("sweetgl: draw %u into fbo 0, viewport %dx%d prog %d", r->seq, r->vw, r->vh, prog);
	}
}

static int
shader_reads_fb(GLuint sh)
{
	GLint len = 0;
	glGetShaderiv(sh, GL_SHADER_SOURCE_LENGTH, &len);
	char *src = len > 0 ? malloc((size_t)len + 1) : NULL;
	int r = 0;
	if (src != NULL) {
		glGetShaderSource(sh, len + 1, NULL, src);
		r = strstr(src, "gl_LastFragData") != NULL ? 1 : strstr(src, "sgl_fb") != NULL ? 2 : 0;
		free(src);
	}
	return r;
}

/*
 * Called by sweet_drm_pan.c when a GPU job failed, i.e. inside Mesa's flush:
 * only note it; ring_dump() runs at the start of the next draw.
 */
static volatile uint32_t ring_dump_at;
void sweetgl_draw_ring_dump(void);
void
sweetgl_draw_ring_dump(void)
{
	if (ring_dump_at == 0) {
		ring_dump_at = ring_seq;
	}
}

static void
ring_dump(void)
{
	static int dumps;
	static GLint shown[16];
	static int n_shown;
	uint32_t upto = ring_dump_at;
	ring_dump_at = 0;
	if (dumps >= 6) {
		return;
	}
	dumps++;
	uint32_t first = upto > RING_N ? upto - RING_N : 0;
	sweet_drm_log("sweetgl: failed job: draws %u..%u (prog fbo vpw x vph mode count fbread):", first + 1, upto);
	for (uint32_t i = first; i < upto; i++) {
		struct ring_draw *r = &ring[i % RING_N];
		GLuint sh[4] = {0};
		GLsizei n = 0;
		int fbr = 0;
		if (r->prog > 0) {
			glGetAttachedShaders((GLuint)r->prog, 4, &n, sh);
			for (GLsizei k = 0; k < n; k++) {
				GLint type = 0;
				glGetShaderiv(sh[k], GL_SHADER_TYPE, &type);
				if (type == GL_FRAGMENT_SHADER) {
					fbr = shader_reads_fb(sh[k]);
				}
			}
		}
		sweet_drm_log("sweetgl:   %u: prog %d fbo %d %dx%d mode %u count %d fbread %d",
		    r->seq, r->prog, r->fbo, r->vw, r->vh, r->mode, r->count, fbr);
	}
	/* fragment shader sources of the programs that read the framebuffer, once each */
	for (uint32_t i = first; i < upto; i++) {
		struct ring_draw *r = &ring[i % RING_N];
		bool seen = false;
		for (int k = 0; k < n_shown; k++) {
			seen |= shown[k] == r->prog;
		}
		if (seen || r->prog <= 0 || n_shown >= 16) {
			continue;
		}
		GLuint sh[4] = {0};
		GLsizei n = 0;
		glGetAttachedShaders((GLuint)r->prog, 4, &n, sh);
		for (GLsizei k = 0; k < n; k++) {
			GLint type = 0, len = 0;
			glGetShaderiv(sh[k], GL_SHADER_TYPE, &type);
			if (type != GL_FRAGMENT_SHADER || shader_reads_fb(sh[k]) == 0) {
				continue;
			}
			shown[n_shown++] = r->prog;
			glGetShaderiv(sh[k], GL_SHADER_SOURCE_LENGTH, &len);
			char *src = len > 0 ? malloc((size_t)len + 1) : NULL;
			if (src != NULL) {
				glGetShaderSource(sh[k], len + 1, NULL, src);
				sweet_drm_log("sweetgl: prog %d fragment shader %u (%d bytes):", r->prog, sh[k], len);
				for (GLint o = 0; o < len; o += 200) {
					sweet_drm_log("sweetgl:   | %.200s", src + o);
				}
				free(src);
			}
		}
	}
}

/* before a draw: each unit holds what the program samples there, rect scale set */
static bool
draw_prep(GLenum mode, GLsizei count)
{
	GLint prog = 0, unit = -1, w = 0, h = 0, scale = -1;
	bool fresh = false;
	if (ring_dump_at != 0) {
		ring_dump();
	}
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	ring_note(prog, mode, count);'''),
    # QuartzCore addresses: sailfish's are for the iPhone 8 (iPhone10,1)
    # shared cache. In the iPhone 8 Plus cache of the same build (20H392)
    # QuartzCore's code and data sit 0x4000 higher (all 12 hook prologues,
    # the switch cases and tex_fragment_shaders verified against the phone's
    # cache). Detect the shift from emit_filter's prologue and add it to the
    # slide, so the texture-function fixes (App Library plates, vibrancy)
    # install instead of being skipped as "unexpected QuartzCore".
    ('''extern const void *_dyld_get_shared_cache_range(size_t *length);''',
     '''extern const void *_dyld_get_shared_cache_range(size_t *length);

/* A510F: QuartzCore's offset from sailfish's iPhone 8 cache (adapt.py) */
static uint64_t
sgl_qc_delta(const void *cache)
{
	static const uint32_t want[4] = {0xd103c3ff, 0x6d072beb, 0x6d0823e9, 0xa9096ffc};      /* emit_filter */
	static const uint64_t deltas[] = {0, 0x4000};
	static int64_t found = -1;
	if (found >= 0) {
		return (uint64_t)found;
	}
	uint64_t slide = (uint64_t)(uintptr_t)cache - 0x180000000ull;
	for (size_t i = 0; i < sizeof(deltas) / sizeof(deltas[0]); i++) {
		const uint32_t *t = (const uint32_t *)(uintptr_t)(0x188424e54ull + slide + deltas[i]);
		if (memcmp(t, want, sizeof(want)) == 0) {
			found = (int64_t)deltas[i];
			sweet_drm_log("sweetgl: QuartzCore at sailfish's addresses + %#llx", (unsigned long long)found);
			return (uint64_t)found;
		}
	}
	sweet_drm_log("sweetgl: QuartzCore not at a known offset: sailfish's own checks decide");
	found = 0;              /* their prologue/table checks then refuse to patch */
	return 0;
}'''),
    ('''	sgl_cache_slide = (uint64_t)(uintptr_t)cache - 0x180000000ull;''',
     '''	sgl_cache_slide = (uint64_t)(uintptr_t)cache - 0x180000000ull + sgl_qc_delta(cache);'''),
    ('''	uint64_t slide = (uint64_t)(uintptr_t)cache - 0x180000000ull;
	const char **table = (const char **)(uintptr_t)(0x1d5b44a10ull + slide);''',
     '''	uint64_t slide = (uint64_t)(uintptr_t)cache - 0x180000000ull + sgl_qc_delta(cache);
	const char **table = (const char **)(uintptr_t)(0x1d5b44a10ull + slide);'''),
    ("""			.type = WINSYS_HANDLE_TYPE_KMS,
			.handle = handle,""",
     """			/* panfrost imports by prime fd only (sweet_drm_pan.c) */
			.type = WINSYS_HANDLE_TYPE_FD,
			.handle = (unsigned)sweet_drm_handle_to_fd(handle),"""),
    ("""		img.res = screen->resource_from_handle(screen, &templ, &wh, PIPE_HANDLE_USAGE_FRAMEBUFFER_WRITE);""",
     """		img.res = screen->resource_from_handle(screen, &templ, &wh, PIPE_HANDLE_USAGE_FRAMEBUFFER_WRITE);
		sweet_drm_close_fd((int)wh.handle);"""),
])

# Variable blur (CAFilter variableBlur: the App Library header, bars over
# scrolled content). eagl.c draws nothing for the 0x26 mip passes (sgl_nop)
# and blurs surface S in one 0x27 pass; the App Library header comes out
# black. Log where each 0x26/0x27 pass draws and what it samples, and with
# SWEETGL_VBLUR_COPY=1 let the 0x26 passes copy texture0 instead (test).
edit('eagl.c', [
    ('''static char *
texfn_rewrite(char *src)
{''', '''static const char nop_copy_func[] =
    "lowp vec4 sgl_nop() {\\n"
    "  return texture2D(texture0, texcoord0_0);\\n"
    "}\\n";

static const char *
sgl_nop_src(void)
{
	static int copy = -1;
	if (copy < 0) {
		const char *e = getenv("SWEETGL_VBLUR_COPY");
		copy = e != NULL && e[0] == '1';
	}
	return copy ? nop_copy_func : nop_func;
}

static char *
texfn_rewrite(char *src)
{'''),
    ('''strstr(src, "sgl_nop(") ? nop_func : ""''', '''strstr(src, "sgl_nop(") ? sgl_nop_src() : ""'''),
    ('''static void
ring_note(GLint prog, GLenum mode, GLsizei count)
{''', '''/* the last draw that rendered into each texture name, and through which fbo */
static uint32_t tex_last_draw[8192];
static GLint tex_last_fbo[8192];
static GLint copy_src_of[8192];

/* 1: the program's fragment shader uses sgl_nop (0x26), 2: sgl_vblur (0x27), 0: neither */
static int
prog_texfn_kind(GLint prog)
{
	static int8_t kind[8192];
	if (prog <= 0 || prog >= 8192) {
		return 0;
	}
	if (kind[prog] == 0) {
		int k = 3;
		GLuint sh[4];
		GLsizei n = 0;
		glGetAttachedShaders((GLuint)prog, 4, &n, sh);
		for (GLsizei i = 0; i < n; i++) {
			GLint type = 0, len = 0;
			glGetShaderiv(sh[i], GL_SHADER_TYPE, &type);
			if (type != GL_FRAGMENT_SHADER) {
				continue;
			}
			glGetShaderiv(sh[i], GL_SHADER_SOURCE_LENGTH, &len);
			char *s = len > 0 ? malloc((size_t)len + 1) : NULL;
			if (s != NULL) {
				glGetShaderSource(sh[i], len + 1, NULL, s);
				k = strstr(s, "sgl_nop(") ? 1 : strstr(s, "sgl_vblur(") ? 2 : 3;
				free(s);
			}
		}
		kind[prog] = (int8_t)k;
	}
	return kind[prog] == 3 ? 0 : kind[prog];
}

static void
ring_note(GLint prog, GLenum mode, GLsizei count)
{'''),
    ('''	r->seq = ++ring_seq;
''', '''	r->seq = ++ring_seq;
	/* which texture each draw renders into (re-read when the fbo binding changes) */
	{
		static GLint att_fbo = -1, att_tex;
		if (r->fbo != att_fbo) {
			GLint t = 0, nm = 0;
			att_fbo = r->fbo;
			if (r->fbo != 0) {
				glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
				    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &t);
				if (t == GL_TEXTURE) {
					glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
					    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &nm);
				}
			}
			att_tex = nm;
		}
		if (att_tex > 0 && att_tex < 8192) {
			tex_last_draw[att_tex] = r->seq;
			tex_last_fbo[att_tex] = r->fbo;
			/* an ordinary draw into a texture: what it copied (variable blur source, below) */
			if (r->tex0 > 0 && prog_texfn_kind(prog) == 0) {
				copy_src_of[att_tex] = r->tex0;
			}
		}
	}
	/*
	 * Variable blur passes (0x26 mip passes, 0x27 blur): CA samples surface
	 * S with a mipmap filter, but GLES surfaces here have level 0 only, so S
	 * is mipmap-incomplete and every texel reads black (App Library header
	 * black when scrolled). Make the sampled textures complete with one level.
	 */
	int vb = prog_texfn_kind(prog);
	GLint vb_min[2] = {0, 0};
	/*
	 * Variable blur (App Library header and bars over scrolled content): CA
	 * copies the backdrop into S, then before each 0x26 mip pass clears the
	 * framebuffer of S, which on Apple's GPUs targets the next mip level.
	 * Here S has level 0 only, so the clears wiped it and the 0x27 blur read
	 * nothing (black header, round 21 trace). The blur reads the texture the
	 * copy came from instead: the same pixels S held before the clears.
	 */
	if (vb == 2) {
		GLint act0 = 0, t = 0;
		glGetIntegerv(GL_ACTIVE_TEXTURE, &act0);
		glActiveTexture(GL_TEXTURE0);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &t);
		if (0 && t > 0 && t < 8192 && copy_src_of[t] > 0) {      /* not needed since the held clears keep S */
			glBindTexture(GL_TEXTURE_2D, (GLuint)copy_src_of[t]);
			static int told;
			if (told++ < 3) {
				sweet_drm_log("sweetgl: variable blur reads %d (the copy source of %d, cleared by the mip passes)",
				    copy_src_of[t], t);
			}
		}
		glActiveTexture((GLenum)act0);
	}
	if (vb) {
		GLint act0 = 0;
		glGetIntegerv(GL_ACTIVE_TEXTURE, &act0);
		for (int u = 0; u < 2; u++) {
			GLint t = 0;
			glActiveTexture(GL_TEXTURE0 + u);
			glGetIntegerv(GL_TEXTURE_BINDING_2D, &t);
			if (t != 0) {
				glGetTexParameteriv(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, &vb_min[u]);
				if (vb_min[u] != GL_NEAREST && vb_min[u] != GL_LINEAR) {
					glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAX_LEVEL, 0);
				}
			}
		}
		glActiveTexture((GLenum)act0);
	}
	/* where they draw, what they sample */
	static int vb_logged;
	if (vb && vb_logged < 120) {
		GLint at = 0, name = 0, t0 = 0, t1 = 0, act = 0;
		if (r->fbo != 0) {
			glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
			    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &at);
			if (at == GL_TEXTURE) {
				glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
				    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &name);
			}
		}
		glGetIntegerv(GL_ACTIVE_TEXTURE, &act);
		glActiveTexture(GL_TEXTURE0);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &t0);
		glActiveTexture(GL_TEXTURE1);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &t1);
		glActiveTexture((GLenum)act);
		while (glGetError() != GL_NO_ERROR) {
		}
		vb_logged++;
		/* the first few blur passes: what S (tex0) and the mask (tex1) hold, and the draws before */
		static int vb_read;
		if (vb == 2 && vb_read < 6) {
			vb_read++;
			for (int k = 6; k >= 1; k--) {
				struct ring_draw *q = &ring[(ring_seq - (uint32_t)k) % RING_N];
				sweet_drm_log("sweetgl:   before: draw %u prog %d kind %d fbo %d viewport %dx%d mode %#x count %d tex0 %d",
				    q->seq, q->prog, prog_texfn_kind(q->prog), q->fbo, q->vw, q->vh, q->mode, q->count, q->tex0);
			}
			GLint keep_draw = 0, keep_read = 0;
			glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &keep_draw);
			glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &keep_read);
			GLuint tmp = 0;
			glGenFramebuffers(1, &tmp);
			glBindFramebuffer(GL_READ_FRAMEBUFFER, tmp);
			/* the copy into S: the last ordinary draw before the mip passes */
			GLint copy_src = 0;
			for (uint32_t k = 1; k <= 8; k++) {
				struct ring_draw *q = &ring[(ring_seq - k) % RING_N];
				if (prog_texfn_kind(q->prog) == 0) {
					copy_src = q->tex0;
					break;
				}
			}
			GLint tex[3] = {t0, t1, copy_src};
			for (int u = 0; u < 3; u++) {
				if (tex[u] == 0) {
					continue;
				}
				glFramebufferTexture2D(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, (GLuint)tex[u], 0);
				GLenum st = glCheckFramebufferStatus(GL_READ_FRAMEBUFFER);
				uint8_t px[5][4];
				memset(px, 0, sizeof(px));
				if (st == GL_FRAMEBUFFER_COMPLETE) {
					GLint w = r->vw, h = r->vh;
					GLint pts[5][2] = {{w / 2, h / 2}, {w / 4, h / 4}, {3 * w / 4, h / 4}, {w / 2, h - 8}, {w / 2, 8}};
					for (int i = 0; i < 5; i++) {
						glReadPixels(pts[i][0], pts[i][1], 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, px[i]);
					}
				}
				sweet_drm_log("sweetgl:   %s %d (status %#x) rgba: %02x%02x%02x%02x %02x%02x%02x%02x %02x%02x%02x%02x "
				    "%02x%02x%02x%02x %02x%02x%02x%02x", u == 0 ? "S (tex0)" : u == 1 ? "mask (tex1)" : "copy source", tex[u], st,
				    px[0][0], px[0][1], px[0][2], px[0][3], px[1][0], px[1][1], px[1][2], px[1][3],
				    px[2][0], px[2][1], px[2][2], px[2][3], px[3][0], px[3][1], px[3][2], px[3][3],
				    px[4][0], px[4][1], px[4][2], px[4][3]);
			}
			if (copy_src > 0 && copy_src < 8192) {
				if (tex_last_draw[copy_src]) {
					sweet_drm_log("sweetgl:   copy source %d last rendered by draw %u (%u draws ago) into fbo %d",
					    copy_src, tex_last_draw[copy_src], ring_seq - tex_last_draw[copy_src], tex_last_fbo[copy_src]);
				} else {
					sweet_drm_log("sweetgl:   copy source %d never rendered by GL (uploaded or imported surface)",
					    copy_src);
				}
			}
			glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)keep_read);
			glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)keep_draw);
			glDeleteFramebuffers(1, &tmp);
			while (glGetError() != GL_NO_ERROR) {
			}
		}
		sweet_drm_log("sweetgl: draw %u %s: fbo %d color0 %s %d, viewport %dx%d, tex0 %d tex1 %d, min filters %#x/%#x%s",
		    r->seq, vb == 1 ? "0x26 mip pass" : "0x27 vblur", r->fbo,
		    at == GL_TEXTURE ? "tex" : at == GL_RENDERBUFFER ? "rb" : "none", name, r->vw, r->vh, t0, t1,
		    vb_min[0], vb_min[1],
		    name != 0 && (name == t0 || name == t1) ? " (samples its own target)" : "");
	}
'''),
])

# App Library header (variable blur reads an empty copy): trace windows open on
# the variable blur's 1194x1164 viewport only, every 15 s.
edit('eagl.c', [
    ('''#define WIN_SECS 30''', '''#define WIN_SECS 15'''),
    ('''#define WIN_TRIGGER(w, h) (((w) == 138 && (h) == 306) || ((w) == 296 && (h) == 296) || ((w) == 297 && (h) == 296))''',
     '''#define WIN_TRIGGER(w, h) ((w) == 1194 && (h) == 1164)'''),
])

# Round 21 trace: windows only from SWEETGL_TRACE=N s after backboardd's
# start (the App Library scroll), every 3 s, 300 draws; thumbnails also for the
# 1194x1164 App Library surfaces (up to 1.5 Mpx, was 250 kpx).
edit('eagl.c', [
    ('''#define WIN_SECS 15''', '''#define WIN_SECS 3'''),
    ('''#define WIN_DRAWS 500''', '''#define WIN_DRAWS 300'''),
    ('''(size_t)r[2] * (size_t)r[3] > 250000) {''', '''(size_t)r[2] * (size_t)r[3] > 1500000) {'''),
    ('''	trace_left = t && t[0] == '1' ? 20000 : 0;''', '''	/* SWEETGL_TRACE=1: trace; =N (N > 1): trace, windows from N s after start */
	trace_left = t && atoi(t) > 0 ? 20000 : 0;
	if (t && atoi(t) > 1) {
		struct timespec ts;
		clock_gettime(CLOCK_MONOTONIC, &ts);
		win_next = ts.tv_sec + atoi(t);
	}'''),
])


# Variable blur, round 29 (user: "the App Library search field blur looks weird";
# search pull-down: black blocks in the status bar).
# 1. Clears of a variable blur's source S are held until the next draw and
#    dropped when that draw is a 0x26 mip pass on S (they wiped S's only
#    level; covers sources filled by copies sweetgl does not see as draws).
# 2. Before the 0x27 pass the sampled texture gets a real mip chain, and
#    sgl_vblur reads the level that matches the radius (5 bilinear taps,
#    trilinear) instead of 24 full-resolution taps (grainy, doubled edges).
edit('eagl.c', [
    ('''static const char vblur_func[] =''', '''static const char vblur_func_old[] ='''),
    ('''static const char nop_copy_func[] =''', '''static const char vblur_func[] =
    "uniform highp vec4 minmax_dir;\\n"
    "lowp vec4 sgl_vblur(lowp vec4 m) {\\n"
    "  highp vec2 tc = texcoord0_0;\\n"
    "  highp vec2 px = vec2(length(vec2(dFdx(tc.x), dFdy(tc.x))), length(vec2(dFdx(tc.y), dFdy(tc.y))));\\n"
    "  mediump float r = (minmax_dir.y > .5 ? 1. - m.a : m.a) * minmax_dir.x * .5;\\n"
    "  if (r < .75) {\\n"
    "    return texture2D(texture0, tc);\\n"
    "  }\\n"
    "  mediump float b = max(log2(r) - 1., 0.);\\n"
    "  highp vec2 d = .55 * r * px;\\n"
    "  mediump vec4 acc = 2. * texture2D(texture0, tc, b);\\n"
    "  acc += texture2D(texture0, tc + vec2(d.x, d.y), b);\\n"
    "  acc += texture2D(texture0, tc + vec2(-d.x, d.y), b);\\n"
    "  acc += texture2D(texture0, tc + vec2(d.x, -d.y), b);\\n"
    "  acc += texture2D(texture0, tc + vec2(-d.x, -d.y), b);\\n"
    "  return acc / 6.;\\n"
    "}\\n";

static const char nop_copy_func[] ='''),
    ('''static GLint copy_src_of[8192];''', '''static GLint copy_src_of[8192];
static GLint vb_restore_tex, vb_restore_min;
static uint8_t is_blur_s[8192];         /* textures a 0x26 mip pass drew into */
static struct {
	int on;
	GLint fb;
	GLbitfield mask;
	GLfloat cc[4];
	GLboolean sc_on;
	GLint sc[4];
} pend_clear;

/* run a held clear now, with the clear colour and scissor it was issued with */
static void
pend_clear_apply(void)
{
	if (!pend_clear.on) {
		return;
	}
	pend_clear.on = 0;
	GLint cur = 0, sc[4] = {0};
	GLfloat cc[4] = {0};
	GLboolean on = glIsEnabled(GL_SCISSOR_TEST);
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &cur);
	glGetFloatv(GL_COLOR_CLEAR_VALUE, cc);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	if (cur != pend_clear.fb) {
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)pend_clear.fb);
	}
	glClearColor(pend_clear.cc[0], pend_clear.cc[1], pend_clear.cc[2], pend_clear.cc[3]);
	if (pend_clear.sc_on) {
		glEnable(GL_SCISSOR_TEST);
		glScissor(pend_clear.sc[0], pend_clear.sc[1], pend_clear.sc[2], pend_clear.sc[3]);
	} else {
		glDisable(GL_SCISSOR_TEST);
	}
	glClear(pend_clear.mask);
	glClearColor(cc[0], cc[1], cc[2], cc[3]);
	glScissor(sc[0], sc[1], sc[2], sc[3]);
	if (on) {
		glEnable(GL_SCISSOR_TEST);
	} else {
		glDisable(GL_SCISSOR_TEST);
	}
	if (cur != pend_clear.fb) {
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)cur);
	}
}'''),
    ('''	r->seq = ++ring_seq;
	/* which texture each draw renders into''', '''	r->seq = ++ring_seq;
	/* a held clear: dropped before a 0x26 pass on the same fbo, otherwise run first */
	if (pend_clear.on) {
		if (prog_texfn_kind(prog) == 1 && r->fbo == pend_clear.fb) {
			pend_clear.on = 0;
		} else {
			pend_clear_apply();
		}
	}
	/* which texture each draw renders into'''),
    ('''			if (r->tex0 > 0 && prog_texfn_kind(prog) == 0) {
				copy_src_of[att_tex] = r->tex0;
			}''', '''			if (r->tex0 > 0 && prog_texfn_kind(prog) == 0) {
				copy_src_of[att_tex] = r->tex0;
			}
			if (prog_texfn_kind(prog) == 1) {
				is_blur_s[att_tex] = 1;
			}'''),
    ('''	int vb = prog_texfn_kind(prog);
	GLint vb_min[2] = {0, 0};''', '''	/* the previous draw was a variable blur: its source's filter back to what CA set */
	if (vb_restore_tex > 0) {
		GLint act1 = 0, keep = 0;
		glGetIntegerv(GL_ACTIVE_TEXTURE, &act1);
		glActiveTexture(GL_TEXTURE0);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &keep);
		glBindTexture(GL_TEXTURE_2D, (GLuint)vb_restore_tex);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, vb_restore_min);
		glBindTexture(GL_TEXTURE_2D, (GLuint)keep);
		glActiveTexture((GLenum)act1);
		vb_restore_tex = 0;
	}
	int vb = prog_texfn_kind(prog);
	GLint vb_min[2] = {0, 0};'''),
    ('''				sweet_drm_log("sweetgl: variable blur reads %d (the copy source of %d, cleared by the mip passes)",
				    copy_src_of[t], t);
			}
		}''', '''				sweet_drm_log("sweetgl: variable blur reads %d (the copy source of %d, cleared by the mip passes)",
				    copy_src_of[t], t);
			}
		}
		/*
		 * The level-based blur needs a mip chain. Not on CA's own texture:
		 * mips on an imported IOSurface texture made Mesa reallocate it
		 * (round 29: black screen and a white rounded shape mid-animation).
		 * Copy the source into a private mipmapped texture and blur that.
		 */
		GLint st = 0;
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &st);
		GLint vw = r->vw, vh = r->vh;
		static GLuint priv, rfb;
		static GLint pw, ph;
		if (st > 0 && vw > 0 && vh > 0) {
			if (priv == 0 || pw != vw || ph != vh) {
				if (priv != 0) {
					glDeleteTextures(1, &priv);
				}
				GLint levels = 1;
				for (GLint m = vw > vh ? vw : vh; m > 1; m >>= 1) {
					levels++;
				}
				glGenTextures(1, &priv);
				glBindTexture(GL_TEXTURE_2D, priv);
				glTexStorage2D(GL_TEXTURE_2D, levels, GL_RGBA8, vw, vh);
				glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
				glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR_MIPMAP_LINEAR);
				glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
				glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
				pw = vw;
				ph = vh;
			}
			if (rfb == 0) {
				glGenFramebuffers(1, &rfb);
			}
			GLint keep_read = 0;
			glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &keep_read);
			glBindFramebuffer(GL_READ_FRAMEBUFFER, rfb);
			glFramebufferTexture2D(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, (GLuint)st, 0);
			if (glCheckFramebufferStatus(GL_READ_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE) {
				glBindTexture(GL_TEXTURE_2D, priv);
				glCopyTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, 0, 0, vw, vh);
				glGenerateMipmap(GL_TEXTURE_2D);
			} else {
				glBindTexture(GL_TEXTURE_2D, (GLuint)st);
			}
			glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)keep_read);
			while (glGetError() != GL_NO_ERROR) {
			}
		}'''),
    ('''	glClear(mask);
	SGL_POST(10);''', '''	/* a variable blur source: hold the clear (see pend_clear) */
	if (fb != 0 && mask == GL_COLOR_BUFFER_BIT) {
		GLint at = 0, nm = 0;
		glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
		    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &at);
		if (at == GL_TEXTURE) {
			glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
			    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &nm);
		}
		if (nm > 0 && nm < 8192 && (is_blur_s[nm] || (cc[0] == 0 && cc[1] == 0 && cc[2] == 0 && cc[3] == 0))) {
			pend_clear_apply();
			pend_clear.on = 1;
			pend_clear.fb = fb;
			pend_clear.mask = mask;
			memcpy(pend_clear.cc, cc, sizeof(cc));
			pend_clear.sc_on = glIsEnabled(GL_SCISSOR_TEST);
			memcpy(pend_clear.sc, sc, sizeof(sc));
			SGL_POST(10);
			return;
		}
	}
	glClear(mask);
	SGL_POST(10);'''),
])


# held clears (variable blur): run before a framebuffer switch, a flush, a finish
edit('eagl.c', [
    ('''	WTRACE("BindFramebuffer %u", framebuffer);
	glBindFramebuffer(target, framebuffer);''', '''	WTRACE("BindFramebuffer %u", framebuffer);
	if (pend_clear.on && (GLint)framebuffer != pend_clear.fb) {
		pend_clear_apply();
	}
	glBindFramebuffer(target, framebuffer);'''),
    ('''sgl_Flush(void *rctx)
{
	SGL_CUR(rctx);''', '''sgl_Flush(void *rctx)
{
	SGL_CUR(rctx);
	pend_clear_apply();'''),
    ('''sgl_FinishObjectAPPLE(void *rctx, GLenum object, GLint name)
{
	(void)object;
	(void)name;
	SGL_CUR(rctx);
	glFinish();''', '''sgl_FinishObjectAPPLE(void *rctx, GLenum object, GLint name)
{
	(void)object;
	(void)name;
	SGL_CUR(rctx);
	pend_clear_apply();
	glFinish();'''),
])


# The 0x26 mip passes draw nothing (sgl_nop discards): do not send them. The
# queued GPU jobs that fail with DATA_INVALID all render into the 1056x1068
# variable-blur surface (their FBD; round 32), i.e. batches of only these
# discard-everything draws (+ the held clears, dropped before them).
edit('eagl.c', [
    ('''static GLint copy_src_of[8192];''', '''static GLint copy_src_of[8192];
static bool sgl_skip_draw;              /* ring_note: this draw is a 0x26 pass, skip it */'''),
    ('''	int vb = prog_texfn_kind(prog);
	GLint vb_min[2] = {0, 0};''', '''	int vb = prog_texfn_kind(prog);
	GLint vb_min[2] = {0, 0};
	sgl_skip_draw = vb == 1;'''),
    ('''	glDrawArrays(mode, first, count);''', '''	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(65);
		return;
	}
	glDrawArrays(mode, first, count);'''),
    ('''	glDrawElements(mode, count, type, indices);''', '''	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(67);
		return;
	}
	glDrawElements(mode, count, type, indices);'''),
])


# Variable blur direction: round 32 full-resolution strips show the App Library
# header's blur weak at the top (icons behind the status bar almost sharp) and
# strong at its bottom edge (a dark line where the taps leave the copied area):
# the reverse of iOS. SWEETGL_VBLUR_FLIP (default 1) flips the mask direction.
edit('eagl.c', [
    ('''static const char nop_copy_func[] =''', '''static const char *
sgl_vblur_src(void)
{
	static char *flipped;
	static int flip = -1;
	if (flip < 0) {
		const char *e = getenv("SWEETGL_VBLUR_FLIP");
		flip = !(e != NULL && e[0] == '0');
	}
	if (!flip) {
		return vblur_func;
	}
	if (flipped == NULL) {
		const char *a = "(minmax_dir.y > .5 ? 1. - m.a : m.a)";
		const char *at = strstr(vblur_func, a);
		size_t n = strlen(vblur_func);
		flipped = malloc(n + 8);
		if (flipped == NULL || at == NULL) {
			return vblur_func;
		}
		size_t pre = (size_t)(at - vblur_func);
		memcpy(flipped, vblur_func, pre);
		strcpy(flipped + pre, "(minmax_dir.y > .5 ? m.a : 1. - m.a)");
		strcat(flipped, at + strlen(a));
	}
	return flipped;
}

static const char nop_copy_func[] ='''),
    ('''strstr(src, "sgl_vblur(") ? vblur_func : ""''', '''strstr(src, "sgl_vblur(") ? sgl_vblur_src() : ""'''),
])


# Round 36: the scrolled App Library header showed one full-width row about
# 20% darker (output row 281) at the variable blur's bottom edge: the backdrop
# copy's last row is partly transparent, and the blurred (or plain) sample
# carried that alpha into an opaque backdrop. Backdrops are opaque: a sample
# with some alpha is un-premultiplied and made opaque (fully transparent
# samples stay as they are).
edit('eagl.c', [
    ('''    "  if (r < .75) {\\n"
    "    return texture2D(texture0, tc);\\n"
    "  }\\n"''', '''    "  if (r < .75) {\\n"
    "    mediump vec4 c = texture2D(texture0, tc);\\n"
    "    return c.a > .02 ? vec4(c.rgb / c.a, 1.) : c;\\n"
    "  }\\n"'''),
    ('''    "  return acc / 6.;\\n"''', '''    "  acc /= 6.;\\n"
    "  return acc.a > .02 ? vec4(acc.rgb / acc.a, 1.) : acc;\\n"'''),
])


# Round 41: YUV (multi-plane) IOSurfaces as textures. The app switcher's
# background (wallpaper poster snapshots, 420f) is black and app card previews
# (snapshots, 420f) are blank: bind_surface refused every multi-plane surface.
# A plane is now a texture of its own: the GL format CA asks for (LUMINANCE /
# LUMINANCE_ALPHA / RED / RG), else R8 for 1-byte and RG8 for 2-byte elements,
# at the plane's offset inside the surface's buffer. Logged: the GL extension
# string once, and the first 40 multi-plane binds. SWEETGL_DUMPSH=1: shader
# sources (the weather widget's gradient banding: find its shader).
edit('eagl.c', [
    ('''		if (ext == NULL && asprintf(&ext, "%s GL_EXT_shader_framebuffer_fetch", s) < 0) {''',
     '''		if (ext == NULL) {
			sweet_drm_log("sweetgl: GL_EXTENSIONS (%zu bytes): %.380s", strlen((const char *)s), (const char *)s);
			if (strlen((const char *)s) > 380) {
				sweet_drm_log("sweetgl: GL_EXTENSIONS ...%.400s", (const char *)s + 380);
			}
		}
		if (ext == NULL && asprintf(&ext, "%s GL_EXT_shader_framebuffer_fetch%s", s,
		    strstr((const char *)s, "GL_EXT_texture_rg") ? "" : " GL_EXT_texture_rg") < 0) {'''),
    ('''	bool multi = IOSurfaceGetPlaneCount(s) > 1 || plane != 0;   /* ponytail: YUV surfaces not yet */
	img.format = format && !multi ? gl_format(format, type, &img.internalformat) : PIPE_FORMAT_NONE;
	if (img.format == PIPE_FORMAT_NONE && !multi) {
		img.format = surface_format(fourcc, IOSurfaceGetBytesPerElementOfPlane(s, plane), &img.internalformat);
	}''', '''	bool multi = IOSurfaceGetPlaneCount(s) > 1 || plane != 0;   /* YUV: one plane per texture */
	img.format = format ? gl_format(format, type, &img.internalformat) : PIPE_FORMAT_NONE;
	if (img.format == PIPE_FORMAT_NONE && !multi) {
		img.format = surface_format(fourcc, IOSurfaceGetBytesPerElementOfPlane(s, plane), &img.internalformat);
	} else if (img.format == PIPE_FORMAT_NONE) {
		size_t pbpe = IOSurfaceGetBytesPerElementOfPlane(s, plane);
		img.format = pbpe == 1 ? gl_format(GL_RED, GL_UNSIGNED_BYTE, &img.internalformat) :
		    pbpe == 2 ? gl_format(GL_RG, GL_UNSIGNED_BYTE, &img.internalformat) : PIPE_FORMAT_NONE;
	}
	if (multi) {
		static int ylog;
		if (ylog++ < 40) {
			sweet_drm_log("sweetgl: %s: YUV surface %u %c%c%c%c plane %u/%zu %zux%zu pitch %zu bpe %zu at +%#lx, GL fmt %#x type %#x -> pipe %d",
			    why, IOSurfaceGetID(s), FCC(fourcc), plane, IOSurfaceGetPlaneCount(s), w, h, pitch,
			    IOSurfaceGetBytesPerElementOfPlane(s, plane),
			    (unsigned long)((uintptr_t)IOSurfaceGetBaseAddressOfPlane(s, plane) - (uintptr_t)IOSurfaceGetBaseAddress(s)),
			    format, type, img.format);
		}
	}'''),
    ('''			.offset = (unsigned)((uintptr_t)IOSurfaceGetBaseAddressOfPlane(s, plane) & vm_page_mask),''',
     '''			.offset = (unsigned)(((uintptr_t)IOSurfaceGetBaseAddressOfPlane(s, plane) -
			    (uintptr_t)IOSurfaceGetBaseAddress(s)) + ((uintptr_t)IOSurfaceGetBaseAddress(s) & vm_page_mask)),'''),
    ('''	dump_shaders = trace_left > 0;''', '''	dump_shaders = trace_left > 0 || getenv("SWEETGL_DUMPSH") != NULL;'''),
])


# Round 42 trace: windows also on full-screen draws (1242x2208), for the
# weather widget gradient (CA dithers with a 32x32 noise texture and
# noise_scale: values?) and the app switcher's black background.
edit('eagl.c', [
    ('''#define WIN_TRIGGER(w, h) ((w) == 1194 && (h) == 1164)''',
     '''#define WIN_TRIGGER(w, h) (((w) == 1194 && (h) == 1164) || ((w) == 1242 && (h) == 2208))'''),
])


# Round 43: the weather widget's gradient goes through CA's color-matching
# shader (uniform colorP0): a 32x32x32 LUT flattened into a 32x1024 RGBA16F
# texture, looked up with mediump (fp16 on Mali) coordinates. In a 1024-row
# texture fp16 resolves only about half a row near 1.0, so neighbouring
# shades collapse onto the same LUT position: ~9 visible bands. Shaders with
# colorP0 now run at highp (fp32) throughout.
edit('eagl.c', [
    ('''	const GLchar *one = src;
	glShaderSource(H(shader), 1, &one, NULL);
	free(src);
}''', '''	if (strstr(src, "colorP0") != NULL) {
		src = sgl_all_highp(src);
	}
	const GLchar *one = src;
	glShaderSource(H(shader), 1, &one, NULL);
	free(src);
}'''),
    ('''static char *
texfn_rewrite(char *src)''', '''/* every lowp / mediump qualifier of src becomes highp (frees src) */
static char *
sgl_all_highp(char *src)
{
	size_t n = strlen(src), extra = 0;
	for (const char *p = src; (p = strstr(p, "lowp")) != NULL; p += 4) {
		extra += 1;
	}
	char *out = malloc(n + extra + 1), *o = out;
	if (out == NULL) {
		return src;
	}
	for (const char *p = src; *p;) {
		if (strncmp(p, "mediump", 7) == 0) {
			memcpy(o, "highp", 5);
			o += 5;
			p += 7;
		} else if (strncmp(p, "lowp", 4) == 0) {
			memcpy(o, "highp", 5);
			o += 5;
			p += 4;
		} else {
			*o++ = *p++;
		}
	}
	*o = 0;
	free(src);
	return out;
}

static char *
texfn_rewrite(char *src)'''),
])


# Round 44: with tracing on from the start, SpringBoard missed every home
# double press (rounds 42-43c: no app switcher). SWEETGL_TRACE=N (N > 1) now
# leaves tracing off entirely until N s after the start, then traces windows.
edit('eagl.c', [
    ('''	if (t && atoi(t) > 1) {
		struct timespec ts;
		clock_gettime(CLOCK_MONOTONIC, &ts);
		win_next = ts.tv_sec + atoi(t);
	}''', '''	if (t && atoi(t) > 1) {
		struct timespec ts;
		clock_gettime(CLOCK_MONOTONIC, &ts);
		win_next = ts.tv_sec + atoi(t);
		trace_left = 0;                 /* switched on at win_next (window_draw) */
		trace_late = true;
	}'''),
    ('''	if (trace_left <= 0) {
		return false;
	}
	if (win_left > 0 && --win_left > 0) {''', '''	if (trace_late && trace_left <= 0) {
		clock_gettime(CLOCK_MONOTONIC, &t);
		if (t.tv_sec >= win_next) {
			trace_late = false;
			trace_left = 20000;
		}
	}
	if (trace_left <= 0) {
		return false;
	}
	if (win_left > 0 && --win_left > 0) {'''),
    ('''static time_t win_next;''', '''static time_t win_next;
static bool trace_late;         /* SWEETGL_TRACE=N: tracing waits for win_next */'''),
])


# Round 45: the app switcher draws its background from one texture, opaque
# over the whole screen (round 44c trace: prog 17, then a 25% black dim), and
# that texture is black. It is made before any trace can run (tracing earlier
# loses the home double press). Every large texture upload (>= 600k pixels:
# a few per boot) is now logged always: source (IOSurface id/format, copy or
# TexImage2D), size, GL texture, and the mean of an 8x8 grid of its pixels.
edit('eagl.c', [
    ('''static char *
sgl_all_highp(char *src)''', '''/* mean of an 8x8 grid of 4-byte pixels, as "b0 b1 b2 b3" (memory order) */
static void
sgl_grid_mean(const uint8_t *base, size_t w, size_t h, size_t pitch, char *out, size_t outlen)
{
	unsigned sum[4] = {0, 0, 0, 0};
	if (base == NULL || w < 8 || h < 8) {
		snprintf(out, outlen, "no data");
		return;
	}
	for (int gy = 0; gy < 8; gy++) {
		for (int gx = 0; gx < 8; gx++) {
			const uint8_t *p = base + (h * (2 * (size_t)gy + 1) / 16) * pitch + (w * (2 * (size_t)gx + 1) / 16) * 4;
			for (int c = 0; c < 4; c++) {
				sum[c] += p[c];
			}
		}
	}
	snprintf(out, outlen, "%02x %02x %02x %02x", sum[0] / 64, sum[1] / 64, sum[2] / 64, sum[3] / 64);
}

static char *
sgl_all_highp(char *src)'''),
    ('''	glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
	SGL_POST(301);''', '''	if ((size_t)width * (size_t)height >= 600000) {
		static int biglog;
		if (biglog++ < 60) {
			char mean[32];
			GLint row = unpack_row();
			sgl_grid_mean(pixels != NULL && type == GL_UNSIGNED_BYTE && (format == GL_RGBA || format == GL_BGRA_EXT) ?
			    pixels : NULL, (size_t)width, (size_t)height,
			    (size_t)(row > 0 ? row : width) * 4, mean, sizeof(mean));
			sweet_drm_log("sweetgl: BIG TexImage2D tex %u level %d ifmt %#x %dx%d fmt %#x type %#x data %s mean %s",
			    unit_held[active_unit()], level, internalformat, width, height, format, type,
			    pixels ? "yes" : "none", mean);
		}
	}
	glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
	SGL_POST(301);'''),
    ('''	if (trace_left > 0) {
		const uint8_t *base = IOSurfaceGetBaseAddress(s);
		const uint8_t *c = base ? base + (h / 2) * pitch + (w / 2) * IOSurfaceGetBytesPerElement(s) : NULL;''', '''	if (w * h >= 600000) {
		static int biglog;
		if (biglog++ < 60) {
			char mean[32];
			GLint btex = 0;
			glGetIntegerv(GL_TEXTURE_BINDING_2D, &btex);
			sgl_grid_mean(IOSurfaceGetBytesPerElement(s) == 4 ? IOSurfaceGetBaseAddress(s) : NULL, w, h, pitch, mean, sizeof(mean));
			sweet_drm_log("sweetgl: BIG %s surf %u %c%c%c%c %zux%zu pitch %zu fmt %#x/%#x -> tex %d mean %s",
			    why, IOSurfaceGetID(s), FCC(fourcc), w, h, pitch, format, type, btex, mean);
		}
	}
	if (trace_left > 0) {
		const uint8_t *base = IOSurfaceGetBaseAddress(s);
		const uint8_t *c = base ? base + (h / 2) * pitch + (w / 2) * IOSurfaceGetBytesPerElement(s) : NULL;'''),
    ('''	size_t bpe = IOSurfaceGetBytesPerElement(s);
	const void *base = IOSurfaceGetBaseAddress(s);
	if (base == NULL || bpe == 0 || pitch % bpe != 0) {''', '''	size_t bpe = IOSurfaceGetBytesPerElement(s);
	const void *base = IOSurfaceGetBaseAddress(s);
	if (w * h >= 600000) {
		static int biglog;
		if (biglog++ < 60) {
			char mean[32];
			GLint btex = 0;
			glGetIntegerv(GL_TEXTURE_BINDING_2D, &btex);
			sgl_grid_mean(bpe == 4 ? base : NULL, w, h, pitch, mean, sizeof(mean));
			sweet_drm_log("sweetgl: BIG %s (copy) surf %u %zux%zu pitch %zu fmt %#x/%#x tex %d mean %s",
			    why, IOSurfaceGetID(s), w, h, pitch, format, type, btex, mean);
		}
	}
	if (base == NULL || bpe == 0 || pitch % bpe != 0) {'''),
])


# Round 46: where each texture came from (IOSurface id/format/size, copy or
# CPU upload, pixel mean at the time), and the first draw of a texture over
# at least half the screen logs it: the app switcher's background (texture
# 194 in round 45, smaller than the BIG threshold) and the home screen folder
# icon's missing frosted background.
edit('eagl.c', [
    ('''void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)''', '''#define FCC_C(c) ((c) >= 0x20 && (c) < 0x7f ? (c) : '.')
#define FCC(f) FCC_C((f) >> 24), FCC_C(((f) >> 16) & 0xff), FCC_C(((f) >> 8) & 0xff), FCC_C((f) & 0xff)

static struct {
	uint32_t surf, fourcc;
	uint16_t w, h;
	char mean[16];
	char kind;              /* s: IOSurface import, c: IOSurface copy, t: TexImage2D */
	uint8_t checks, logged;
} tex_src[8192];

static void
sgl_tex_note(GLint tex, char kind, uint32_t surf, uint32_t fourcc, size_t w, size_t h, const void *base, size_t pitch,
    size_t bpe)
{
	if (tex <= 0 || tex >= 8192) {
		return;
	}
	tex_src[tex].surf = surf;
	tex_src[tex].fourcc = fourcc;
	tex_src[tex].w = (uint16_t)w;
	tex_src[tex].h = (uint16_t)h;
	tex_src[tex].kind = kind;
	tex_src[tex].checks = 0;
	tex_src[tex].logged = 0;
	sgl_grid_mean(bpe == 4 ? base : NULL, w, h, pitch, tex_src[tex].mean, sizeof(tex_src[tex].mean));
}

/* before a draw: unit 0's texture drawn over half the screen or more, first time */
static void
sgl_big_draw_check(void)
{
	GLint tex = (GLint)unit_held[0];
	if (tex <= 0 || tex >= 8192 || tex_src[tex].logged || tex_src[tex].checks >= 16) {
		return;
	}
	tex_src[tex].checks++;
	GLint vp[4] = {0}, sc[4] = {0}, fb = 0;
	glGetIntegerv(GL_VIEWPORT, vp);
	GLboolean scon = glIsEnabled(GL_SCISSOR_TEST);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	glGetIntegerv(GL_FRAMEBUFFER_BINDING, &fb);
	long area = scon ? (long)sc[2] * sc[3] : 0;   /* unscissored: quads of any size, not counted */
	if (area * 2 < 1242L * 2208L) {
		return;
	}
	tex_src[tex].logged = 1;
	static int n;
	if (n++ < 80) {
		GLint prog = 0;
		glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
		sweet_drm_log("sweetgl: LARGE DRAW tex %d (%c surf %u %c%c%c%c %ux%u mean %s) prog %d fb %d vp %dx%d scissor %d %d,%d %dx%d blend %d",
		    tex, tex_src[tex].kind ? tex_src[tex].kind : '?', tex_src[tex].surf, FCC(tex_src[tex].fourcc),
		    tex_src[tex].w, tex_src[tex].h, tex_src[tex].mean, prog, fb, vp[2], vp[3], scon, sc[0], sc[1], sc[2], sc[3],
		    glIsEnabled(GL_BLEND));
	}
}

void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)'''),
    ('''	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(65);''', '''	sgl_big_draw_check();
	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(65);'''),
    ('''	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(67);''', '''	sgl_big_draw_check();
	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(67);'''),
    ('''	glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
	SGL_POST(301);''', '''	glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
	if (level == 0) {
		GLint row2 = unpack_row();
		/* 4-byte pixels only: A8/L8 uploads are 1 byte a pixel (round 46-48: backboardd read past them) */
		bool four = type == GL_UNSIGNED_BYTE && (format == GL_RGBA || format == GL_BGRA_EXT);
		sgl_tex_note((GLint)unit_held[active_unit()], 't', 0, 0, (size_t)width, (size_t)height,
		    four ? pixels : NULL, (size_t)(row2 > 0 ? row2 : width) * 4, 4);
	}
	SGL_POST(301);'''),
    ('''	if (w * h >= 600000) {
		static int biglog;
		if (biglog++ < 60) {
			char mean[32];
			GLint btex = 0;
			glGetIntegerv(GL_TEXTURE_BINDING_2D, &btex);
			sgl_grid_mean(IOSurfaceGetBytesPerElement(s) == 4''', '''	{
		GLint ntex = 0;
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &ntex);
		sgl_tex_note(ntex, 's', IOSurfaceGetID(s), fourcc, w, h, IOSurfaceGetBaseAddressOfPlane(s, plane), pitch,
		    IOSurfaceGetBytesPerElementOfPlane(s, plane));
	}
	if (w * h >= 600000) {
		static int biglog;
		if (biglog++ < 60) {
			char mean[32];
			GLint btex = 0;
			glGetIntegerv(GL_TEXTURE_BINDING_2D, &btex);
			sgl_grid_mean(IOSurfaceGetBytesPerElement(s) == 4'''),
    ('''	size_t bpe = IOSurfaceGetBytesPerElement(s);
	const void *base = IOSurfaceGetBaseAddress(s);
	if (w * h >= 600000) {''', '''	size_t bpe = IOSurfaceGetBytesPerElement(s);
	const void *base = IOSurfaceGetBaseAddress(s);
	{
		GLint ntex = 0;
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &ntex);
		sgl_tex_note(ntex, 'c', IOSurfaceGetID(s), IOSurfaceGetPixelFormat(s), w, h, base, pitch, bpe);
	}
	if (w * h >= 600000) {'''),
])


# Round 50 (speed): the round 49 CPU profile shows backboardd's draws
# (CA::OGL::GLContext::draw_elements) going into the kernel for new GPU
# buffers (bo_new/bo_make, zeroing, cache flushes): IOSurface imports. The home
# screen alone binds more than 32 surfaces a frame (icons, widgets, dock,
# wallpaper, layers), so the 32-entry cache dropped and re-imported surfaces
# every frame. Now 192 entries, at most 48 MB of surfaces kept imported by the
# cache (memory is tight), least recently used dropped first.
edit('eagl.c', [
    ('''struct surf_res {
	uint32_t id, w, h, pitch;
	enum pipe_format format;
	uintptr_t base;
	struct pipe_resource *res;
	uint64_t used;
};
#define SURF_RES_MAX 32''', '''struct surf_res {
	uint32_t id, w, h, pitch;
	enum pipe_format format;
	uintptr_t base;
	struct pipe_resource *res;
	uint64_t used;
};
#define SURF_RES_MAX 192
#define SURF_RES_BYTES (48u << 20)
static uint64_t surf_res_bytes;'''),
    ('''	int victim = 0;
	for (int i = 1; i < SURF_RES_MAX; i++) {
		if (surf_res[i].used < surf_res[victim].used) {
			victim = i;
		}
	}
	pipe_resource_reference(&surf_res[victim].res, NULL);
	surf_res[victim] = *key;
	surf_res[victim].used = ++surf_res_clock;
	pipe_resource_reference(&surf_res[victim].res, res);''', '''	uint64_t need = (uint64_t)key->pitch * key->h;
	int victim;
	for (;;) {
		/* a free slot, else the least recently used; drop more while over budget */
		victim = 0;
		int empty = -1;
		for (int i = 0; i < SURF_RES_MAX; i++) {
			if (surf_res[i].res == NULL) {
				empty = empty < 0 ? i : empty;
			} else if (surf_res[victim].res == NULL || surf_res[i].used < surf_res[victim].used) {
				victim = i;
			}
		}
		if (empty >= 0 && surf_res_bytes + need <= SURF_RES_BYTES) {
			victim = empty;
			break;
		}
		if (surf_res[victim].res == NULL) {
			break;          /* nothing cached at all */
		}
		surf_res_bytes -= (uint64_t)surf_res[victim].pitch * surf_res[victim].h;
		pipe_resource_reference(&surf_res[victim].res, NULL);
		if (empty < 0 && surf_res_bytes + need <= SURF_RES_BYTES) {
			break;          /* reuse the slot just dropped */
		}
	}
	pipe_resource_reference(&surf_res[victim].res, NULL);
	surf_res[victim] = *key;
	surf_res[victim].used = ++surf_res_clock;
	surf_res_bytes += need;
	pipe_resource_reference(&surf_res[victim].res, res);'''),
])


# Round 51 (speed): sgl_Flush was glFinish: backboardd waited ~20 ms a frame
# for the GPU before building the next one. The kernel already waits for the
# queued GPU jobs where it matters: the panel copy of a presented surface and
# IOSurface CPU locks (SweetMali queue + trapLock). glFlush hands the batch to
# the GPU queue and returns, so the CPU builds frame N+1 while the GPU draws
# frame N. SWEETGL_FINISH=1: the old wait.
edit('eagl.c', [
    ('''	pend_clear_apply();
	uint64_t t0 = mach_absolute_time();
	glFinish();
	flush_stats(t0, mach_absolute_time());''', '''	pend_clear_apply();
	uint64_t t0 = mach_absolute_time();
	static int finish = -1;
	if (finish < 0) {
		const char *e = getenv("SWEETGL_FINISH");
		finish = !(e != NULL && e[0] == '0');      /* round 51: glFlush did not raise the frame rate (the kernel present waits) and brought back failed jobs: wait again; SWEETGL_FINISH=0 flushes */
	}
	if (finish) {
		glFinish();
	} else {
		glFlush();
	}
	flush_stats(t0, mach_absolute_time());'''),
])


# Round 52: how many draws and fbfetch flushes (each a new render pass: a
# full load/store of the 1242x2208 target on Midgard) per stats window.
edit('eagl.c', [
    ('''	sgl_texture_barrier();
	/* SWEETGL_TRACE: the first draws of each fbfetch program, wherever they happen */''', '''	{
		extern uint32_t sweet_drm_win_fbfetch;
		sweet_drm_win_fbfetch++;
	}
	sgl_texture_barrier();
	/* SWEETGL_TRACE: the first draws of each fbfetch program, wherever they happen */'''),
    ('''	sgl_big_draw_check();
	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(65);''', '''	sgl_big_draw_check();
	{
		extern uint32_t sweet_drm_win_draws;
		sweet_drm_win_draws++;
	}
	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(65);'''),
    ('''	sgl_big_draw_check();
	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(67);''', '''	sgl_big_draw_check();
	{
		extern uint32_t sweet_drm_win_draws;
		sweet_drm_win_draws++;
	}
	if (sgl_skip_draw) {
		sgl_skip_draw = false;
		SGL_POST(67);'''),
])


# Round 53 (speed): ~90% of GPU time is the 1242x2208 target, about 4
# passes a frame (each blur backdrop or fbfetch draw ends a pass) at ~10 ms
# each: every pass loads and stores the whole target, because CA draws without
# a scissor, so Panfrost's batch bounds (the tiles it processes) cover the
# screen. An unscissored draw now gets a scissor at its vertices' bounds
# (2 px margin), so a pass covers only the tiles actually drawn. Only when
# the position comes from client memory (float), the program's vertex_matrix
# is affine and the draw has at most 4096 vertices; the scissor box and test
# are restored after the draw. SWEETGL_AUTOSCISSOR=0: off.
edit('eagl.c', [
    ("""void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)""", """static GLint as_posloc[PROG_MAX], as_matloc[PROG_MAX];   /* location + 1; -1 none; 0 not looked up */
static struct { bool on; GLint box[4]; } as_saved;
static GLint as_bbox[4];        /* the last auto scissor's box (probe) */
static bool as_bbox_ok;

/* before a draw: scissor at the draw's bounds when it has none (true: set, restore after) */
static bool
sgl_auto_scissor(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	static int enabled = -1;
	if (enabled < 0) {
		const char *e = getenv("SWEETGL_AUTOSCISSOR");
		enabled = !(e != NULL && e[0] == '0');
	}
	as_bbox_ok = false;
	if (!enabled || count <= 0 || count > 4096 || glIsEnabled(GL_SCISSOR_TEST)) {
		return false;
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	if (prog <= 0 || prog >= PROG_MAX) {
		return false;
	}
	if (as_posloc[prog] == 0) {
		GLint pl = glGetAttribLocation(prog, "vertex_position"), ml = glGetUniformLocation(prog, "vertex_matrix");
		as_posloc[prog] = pl >= 0 && ml >= 0 ? pl + 1 : -1;
		as_matloc[prog] = ml >= 0 ? ml + 1 : -1;
	}
	if (as_posloc[prog] < 0) {
		return false;
	}
	GLint loc = as_posloc[prog] - 1, on = 0, size = 0, type = 0, stride = 0, buf = 0, ebuf = 0;
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
	if (!on) {
		return false;
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
	if (indices != NULL) {
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	}
	if (buf != 0 || ebuf != 0 || type != GL_FLOAT || size < 2 || size > 4) {
		return false;
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
	void *ptr = NULL;
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
	if (ptr == NULL) {
		return false;
	}
	GLfloat m[16];
	glGetUniformfv(prog, as_matloc[prog] - 1, m);
	/* affine only: no perspective row */
	if (m[3] != 0.0f || m[7] != 0.0f || m[11] != 0.0f || m[15] != 1.0f) {
		return false;
	}
	size_t st = (size_t)(stride ? stride : size * 4);
	float minx = 1e30f, miny = 1e30f, maxx = -1e30f, maxy = -1e30f;
	for (GLsizei v = 0; v < count; v++) {
		GLint idx = first + v;
		if (indices != NULL) {
			idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			      itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : (GLint)((const GLuint *)indices)[v];
		}
		const float *e = (const float *)(const void *)((const uint8_t *)ptr + (size_t)idx * st);
		float x = e[0], y = e[1], z = size > 2 ? e[2] : 0.0f, w = size > 3 ? e[3] : 1.0f;
		if (w != 1.0f) {
			return false;
		}
		float cx = m[0] * x + m[4] * y + m[8] * z + m[12];
		float cy = m[1] * x + m[5] * y + m[9] * z + m[13];
		minx = cx < minx ? cx : minx;
		maxx = cx > maxx ? cx : maxx;
		miny = cy < miny ? cy : miny;
		maxy = cy > maxy ? cy : maxy;
	}
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[2] <= 0 || vp[3] <= 0) {
		return false;
	}
	float fx0 = vp[0] + (minx + 1.0f) * 0.5f * vp[2] - 2.0f, fx1 = vp[0] + (maxx + 1.0f) * 0.5f * vp[2] + 2.0f;
	float fy0 = vp[1] + (miny + 1.0f) * 0.5f * vp[3] - 2.0f, fy1 = vp[1] + (maxy + 1.0f) * 0.5f * vp[3] + 2.0f;
	GLint x0 = fx0 < vp[0] ? vp[0] : (GLint)fx0, y0 = fy0 < vp[1] ? vp[1] : (GLint)fy0;
	GLint x1 = fx1 > vp[0] + vp[2] ? vp[0] + vp[2] : (GLint)fx1 + 1, y1 = fy1 > vp[1] + vp[3] ? vp[1] + vp[3] : (GLint)fy1 + 1;
	if (x1 <= x0 || y1 <= y0) {
		x1 = x0 + 1;            /* nothing visible: an empty-ish scissor still bounds the pass */
		y1 = y0 + 1;
	}
	if ((long)(x1 - x0) * (y1 - y0) * 10 > (long)vp[2] * vp[3] * 9) {
		return false;           /* (nearly) the whole target anyway */
	}
	as_bbox[0] = x0;
	as_bbox[1] = y0;
	as_bbox[2] = x1 - x0;
	as_bbox[3] = y1 - y0;
	as_bbox_ok = true;
	glGetIntegerv(GL_SCISSOR_BOX, as_saved.box);
	glEnable(GL_SCISSOR_TEST);
	glScissor(x0, y0, x1 - x0, y1 - y0);
	return true;
}

static void
sgl_auto_scissor_end(bool set)
{
	if (set) {
		glScissor(as_saved.box[0], as_saved.box[1], as_saved.box[2], as_saved.box[3]);
		glDisable(GL_SCISSOR_TEST);
	}
}

void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)"""),
    ("""	glDrawArrays(mode, first, count);""", """	bool as_set = sgl_auto_scissor(0, NULL, first, count);
	glDrawArrays(mode, first, count);
	sgl_auto_scissor_end(as_set);"""),
    ("""	glDrawElements(mode, count, type, indices);""", """	bool as_set = sgl_auto_scissor(type, indices, 0, count);
	glDrawElements(mode, count, type, indices);
	sgl_auto_scissor_end(as_set);"""),
])


# Round 53: the folder icon's frosted square (page 2) is missing. A light
# probe instead of the full trace (which lost the home double press): with
# SWEETGL_PROBE=XxYxWxH (render-target pixels, top-left origin; 1242x2208)
# every draw into the screen-sized target whose bounds meet the rectangle is
# logged (program, blend, scissor, bounds, unit 0/1 textures and their
# sources), at most 400 lines, from 100 s after start.
edit('eagl.c', [
    ("""static void
sgl_auto_scissor_end(bool set)""", """static unsigned char tex_rt[TEXSZ_MAX];         /* attached to a framebuffer (round 65 probe) */
static struct { int on; GLint x, y, w, h; int left; time_t from; } probe = {-1};

static void
sgl_probe(GLenum mode, GLsizei count, GLenum itype, const void *indices, GLint first)
{
	if (probe.on < 0) {
		/* SGLP=XxYxWxHxT (SWEETGL_PROBE, short: boot-args are full; x: sweetenv splits at commas): T = start second */
		const char *e = getenv("SGLP");
		int from = 154;
		int n = e != NULL ? sscanf(e, "%dx%dx%dx%dx%d", &probe.x, &probe.y, &probe.w, &probe.h, &from) : 0;
		probe.on = n >= 4;
		probe.left = 400;
		probe.from = from;      /* CLOCK_MONOTONIC = time since boot */
	}
	if (!probe.on) {
		return;
	}
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	if (ts.tv_sec < probe.from || ts.tv_sec > probe.from + 40) {
		return;
	}
	GLint vp[4] = {0}, sc[4] = {0}, fb = 0, prog = 0;
	glGetIntegerv(GL_VIEWPORT, vp);
	/*
	 * Round 65: the folder material. Small targets (<= 400x400: backdrop
	 * captures and blur chains) are logged (budget 300); on the screen
	 * (1242x2208, or a native 1080x1920 one) only draws that sample a small
	 * render target (<= 700x700: a blur or material result), budget 400.
	 * CA scissors every draw to the full screen, so positions do not filter.
	 */
	static int small_left = 300;
	GLuint t0 = unit_held[0], t1 = unit_held[1];
	bool screen = (vp[2] == 1242 && vp[3] == 2208) || nat_fb(GL_DRAW_FRAMEBUFFER);
	if (!screen) {
		if (vp[2] > 400 || vp[3] > 400 || small_left <= 0) {
			return;
		}
		small_left--;
	} else {
		bool m0 = t0 > 0 && t0 < TEXSZ_MAX && tex_rt[t0] && !nat_tex[t0] && tex_w[t0] <= 700 && tex_h[t0] <= 700;
		bool m1 = t1 > 0 && t1 < TEXSZ_MAX && tex_rt[t1] && !nat_tex[t1] && tex_w[t1] <= 700 && tex_h[t1] <= 700;
		if (!(m0 || m1) || probe.left <= 0) {
			return;
		}
		probe.left--;
	}
	GLboolean scon = glIsEnabled(GL_SCISSOR_TEST);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	if (as_bbox_ok) {
		memcpy(sc, as_bbox, sizeof(sc));
	} else if (!scon) {
		memcpy(sc, vp, sizeof(sc));
	}
	glGetIntegerv(GL_FRAMEBUFFER_BINDING, &fb);
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	GLint bs = 0, bd = 0;
	glGetIntegerv(GL_BLEND_SRC_RGB, &bs);
	glGetIntegerv(GL_BLEND_DST_RGB, &bd);
	sweet_drm_log("sweetgl: PROBE %lds vp %dx%d prog %d fb %d mode %#x n %d blend %d %#x/%#x sc %d %d,%d %dx%d "
	    "u0 %u (%c surf %u %c%c%c%c %ux%u mean %s) u1 %u (%c surf %u %ux%u)",
	    (long)ts.tv_sec, vp[2], vp[3], prog, fb, mode, count, glIsEnabled(GL_BLEND), bs, bd, scon, sc[0], sc[1], sc[2], sc[3],
	    t0, t0 < 8192 && tex_src[t0].kind ? tex_src[t0].kind : '-', t0 < 8192 ? tex_src[t0].surf : 0,
	    FCC(t0 < 8192 ? tex_src[t0].fourcc : 0), t0 < 8192 ? tex_src[t0].w : 0, t0 < 8192 ? tex_src[t0].h : 0,
	    t0 < 8192 ? tex_src[t0].mean : "",
	    t1, t1 < 8192 && tex_src[t1].kind ? tex_src[t1].kind : '-', t1 < 8192 ? tex_src[t1].surf : 0,
	    t1 < 8192 ? tex_src[t1].w : 0, t1 < 8192 ? tex_src[t1].h : 0);
	(void)itype;
	(void)indices;
	(void)first;
}

static void
sgl_auto_scissor_end(bool set)"""),
    ("""	bool as_set = sgl_auto_scissor(0, NULL, first, count);""", """	bool as_set = sgl_auto_scissor(0, NULL, first, count);
	sgl_probe(mode, count, 0, NULL, first);"""),
    ("""	bool as_set = sgl_auto_scissor(type, indices, 0, count);""", """	bool as_set = sgl_auto_scissor(type, indices, 0, count);
	sgl_probe(mode, count, type, indices, 0);"""),
])


# Round 64 (speed): native 1080p. iOS keeps its 1242x2208 layout, but
# CoreAnimation's display surfaces (the kernel's "display" ones, SweetMali
# selector 19) are drawn at the panel's 1080x1920 into their top-left: the GL
# texture over the surface is 1080x1920 (same memory and pitch), so sampling
# it (backdrop captures draw from it) needs no change, and viewport, scissor,
# copy, read and blit rectangles on it are scaled by 1920/2208. The kernel
# then shows the surface 1:1 instead of scaling it on the CPU. Rectangle
# sampling keeps the logical size (tex_w/tex_h stay 1242x2208); fbfetch reads
# at gl_FragCoord and uses the real size. SWEETGL_NATIVE=0 or boot-arg
# sweetfb_native=0: off.
edit('gen-dispatch.py', [
    ("""'glClear', 'glBindFramebufferEXT')}""",
     """'glClear', 'glBindFramebufferEXT', 'glViewport', 'glScissor', 'glCopyTexSubImage2D', 'glReadPixels', 'glBlitFramebufferEXT')}"""),
])
edit('eagl.h', [
    ("""void sgl_BindFramebufferEXT(void *rctx, GLenum target, GLuint framebuffer);""",
     """void sgl_BindFramebufferEXT(void *rctx, GLenum target, GLuint framebuffer);
void sgl_Viewport(void *rctx, GLint x, GLint y, GLsizei width, GLsizei height);
void sgl_Scissor(void *rctx, GLint x, GLint y, GLsizei width, GLsizei height);
void sgl_CopyTexSubImage2D(void *rctx, GLenum target, GLint level, GLint xoffset, GLint yoffset, GLint x, GLint y,
    GLsizei width, GLsizei height);
void sgl_ReadPixels(void *rctx, GLint x, GLint y, GLsizei width, GLsizei height, GLenum format, GLenum type,
    void *pixels);
void sgl_BlitFramebufferEXT(void *rctx, GLint srcX0, GLint srcY0, GLint srcX1, GLint srcY1, GLint dstX0,
    GLint dstY0, GLint dstX1, GLint dstY1, GLbitfield mask, GLenum filter);"""),
])
edit('eagl.c', [
    ("""static uint16_t tex_w[TEXSZ_MAX], tex_h[TEXSZ_MAX];
""", """static uint16_t tex_w[TEXSZ_MAX], tex_h[TEXSZ_MAX];

/* round 64: native 1080p (see adapt.py) */
#define NAT_W 1080
#define NAT_H 1920
int sweet_drm_surface_native(uint32_t surface_id);
static unsigned char nat_tex[TEXSZ_MAX];        /* texture over a display surface drawn at 1080x1920 */
void nat_apply(void *rctx);

static bool
nat_on(void)
{
	static int on = -1;
	if (on < 0) {
		const char *e = getenv("SWEETGL_NATIVE");
		on = !(e != NULL && e[0] == '0');
	}
	return on;
}

/* the framebuffer bound to `which` (GL_DRAW_FRAMEBUFFER / GL_READ_FRAMEBUFFER) draws at 1080x1920 */
static bool
nat_fb(GLenum which)
{
	GLint fb = 0, type = 0, name = 0;
	if (!nat_on()) {
		return false;
	}
	glGetIntegerv(which == GL_READ_FRAMEBUFFER ? GL_READ_FRAMEBUFFER_BINDING : GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	if (fb == 0) {
		return false;
	}
	glGetFramebufferAttachmentParameteriv(which, GL_COLOR_ATTACHMENT0, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &type);
	if (type != GL_TEXTURE) {
		return false;
	}
	glGetFramebufferAttachmentParameteriv(which, GL_COLOR_ATTACHMENT0, GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &name);
	return name > 0 && name < TEXSZ_MAX && nat_tex[name];
}

/* logical (1242x2208) -> panel (1080x1920) coordinate, rounded; an edge maps the same way in every rectangle */
static inline GLint
nat_s(GLint v)
{
	int64_t t = (int64_t)v * NAT_H;
	return (GLint)(t >= 0 ? (t + 1104) / 2208 : -((-t + 1104) / 2208));
}

static void
nat_rect(GLint *x, GLint *y, GLsizei *w, GLsizei *h)
{
	GLint x0 = nat_s(*x), y0 = nat_s(*y), x1 = nat_s(*x + *w), y1 = nat_s(*y + *h);
	*x = x0;
	*y = y0;
	*w = x1 - x0;
	*h = y1 - y0;
}
"""),
    # a texture given new storage is no longer a native one (bind_surface marks it again after)
    ("""	glGetIntegerv(GL_TEXTURE_BINDING_2D, &tex);
	if (tex > 0 && tex < TEXSZ_MAX) {
		tex_w[tex] = (uint16_t)w;
		tex_h[tex] = (uint16_t)h;
	}""", """	glGetIntegerv(GL_TEXTURE_BINDING_2D, &tex);
	if (tex > 0 && tex < TEXSZ_MAX) {
		tex_w[tex] = (uint16_t)w;
		tex_h[tex] = (uint16_t)h;
		nat_tex[tex] = 0;
	}"""),
    # fbfetch reads at gl_FragCoord: the real size
    ("""	if (att < TEXSZ_MAX && tex_w[att] > 0) {
		w = tex_w[att];
		h = tex_h[att];
	} else {""", """	if (att < TEXSZ_MAX && tex_w[att] > 0) {
		w = tex_w[att];
		h = tex_h[att];
		if (nat_tex[att]) {
			w = NAT_W;
			h = NAT_H;
		}
	} else {"""),
    ("""	size_t pitch = IOSurfaceGetBytesPerRowOfPlane(s, plane);
	struct sgl_image img = {0};""", """	size_t pitch = IOSurfaceGetBytesPerRowOfPlane(s, plane);
	struct sgl_image img = {0};
	/* round 64: CoreAnimation's display surfaces are drawn at the panel size */
	size_t rw = w, rh = h;
	if (plane == 0 && w == 1242 && h == 2208 && IOSurfaceGetPlaneCount(s) <= 1 && pitch >= NAT_W * 4 && nat_on() &&
	    sweet_drm_surface_native(IOSurfaceGetID(s))) {
		rw = NAT_W;
		rh = NAT_H;
		static int told;
		if (told++ < 8) {
			sweet_drm_log("sweetgl: %s: surface %u drawn at %dx%d (native 1080p)", why, IOSurfaceGetID(s), NAT_W, NAT_H);
		}
	}"""),
    ("""		.w = (uint32_t)w,
		.h = (uint32_t)h,""", """		.w = (uint32_t)rw,
		.h = (uint32_t)rh,"""),
    ("""			.width0 = (uint32_t)w,
			.height0 = (uint16_t)h,""", """			.width0 = (uint32_t)rw,
			.height0 = (uint16_t)rh,"""),
    ("""	tex_size_bound(target, 0, (GLsizei)w, (GLsizei)h);
	pipe_resource_reference(&img.res, NULL);""", """	tex_size_bound(target, 0, (GLsizei)w, (GLsizei)h);
	{
		GLint bt = 0;
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &bt);
		if (bt > 0 && bt < TEXSZ_MAX) {
			nat_tex[bt] = rw != w;
		}
	}
	pipe_resource_reference(&img.res, NULL);"""),
    ("""		if (textures[i] < TEXSZ_MAX) {
			tex_argb[textures[i]] = 0;      /* a reused name starts unswizzled */""", """		if (textures[i] < TEXSZ_MAX) {
			tex_argb[textures[i]] = 0;      /* a reused name starts unswizzled */
			nat_tex[textures[i]] = 0;"""),
    ("""	glFramebufferTexture2D(target, attachment, textarget == 0x84F5 ? GL_TEXTURE_2D : textarget, texture, level);
	SGL_POST(677);""", """	glFramebufferTexture2D(target, attachment, textarget == 0x84F5 ? GL_TEXTURE_2D : textarget, texture, level);
	SGL_POST(677);
	nat_apply(rctx);        /* the bound framebuffer may have become (or stopped being) native */"""),
    ("""	glBindFramebuffer(target, framebuffer);
	SGL_POST(672);
}""", """	glBindFramebuffer(target, framebuffer);
	SGL_POST(672);
	nat_apply(rctx);
}

/* ---- round 64: native 1080p rectangles ---- */

/* CoreAnimation's own (logical) viewport and scissor, per context */
static struct nat_ctx { void *rctx; GLint vp[4], sc[4]; bool vp_set, sc_set; } nat_ctxs[8];
static unsigned nat_next;

static struct nat_ctx *
nat_ctx_of(void *rctx)
{
	for (int i = 0; i < 8; i++) {
		if (nat_ctxs[i].rctx == rctx) {
			return &nat_ctxs[i];
		}
	}
	struct nat_ctx *c = &nat_ctxs[nat_next++ % 8];
	memset(c, 0, sizeof(*c));
	c->rctx = rctx;
	return c;
}

/* (re)apply the logical viewport and scissor to the framebuffer bound now */
void
nat_apply(void *rctx)
{
	if (!nat_on()) {
		return;
	}
	struct nat_ctx *c = nat_ctx_of(rctx);
	bool n = nat_fb(GL_DRAW_FRAMEBUFFER);
	if (c->vp_set) {
		GLint x = c->vp[0], y = c->vp[1];
		GLsizei w = c->vp[2], h = c->vp[3];
		if (n) {
			nat_rect(&x, &y, &w, &h);
		}
		glViewport(x, y, w, h);
	}
	if (c->sc_set) {
		GLint x = c->sc[0], y = c->sc[1];
		GLsizei w = c->sc[2], h = c->sc[3];
		if (n) {
			nat_rect(&x, &y, &w, &h);
		}
		glScissor(x, y, w, h);
	}
}

void
sgl_Viewport(void *rctx, GLint x, GLint y, GLsizei width, GLsizei height)
{
	SGL_CUR(rctx);
	if (nat_on()) {
		struct nat_ctx *c = nat_ctx_of(rctx);
		c->vp[0] = x;
		c->vp[1] = y;
		c->vp[2] = width;
		c->vp[3] = height;
		c->vp_set = true;
		if (nat_fb(GL_DRAW_FRAMEBUFFER)) {
			nat_rect(&x, &y, &width, &height);
		}
	}
	glViewport(x, y, width, height);
	SGL_POST(335);
}

void
sgl_Scissor(void *rctx, GLint x, GLint y, GLsizei width, GLsizei height)
{
	SGL_CUR(rctx);
	if (nat_on()) {
		struct nat_ctx *c = nat_ctx_of(rctx);
		c->sc[0] = x;
		c->sc[1] = y;
		c->sc[2] = width;
		c->sc[3] = height;
		c->sc_set = true;
		if (nat_fb(GL_DRAW_FRAMEBUFFER)) {
			nat_rect(&x, &y, &width, &height);
		}
	}
	glScissor(x, y, width, height);
	SGL_POST(251);
}

/* the logical rectangle of the (native) read framebuffer into the bound draw target, at the target's size */
static void
nat_blit_from_read(GLint x, GLint y, GLsizei w, GLsizei h, GLint dx, GLint dy, GLsizei dw, GLsizei dh)
{
	GLboolean sc = glIsEnabled(GL_SCISSOR_TEST);
	if (sc) {
		glDisable(GL_SCISSOR_TEST);
	}
	nat_rect(&x, &y, &w, &h);
	glBlitFramebuffer(x, y, x + w, y + h, dx, dy, dx + dw, dy + dh, GL_COLOR_BUFFER_BIT, GL_LINEAR);
	if (sc) {
		glEnable(GL_SCISSOR_TEST);
	}
}

void
sgl_CopyTexSubImage2D(void *rctx, GLenum target, GLint level, GLint xoffset, GLint yoffset, GLint x, GLint y,
    GLsizei width, GLsizei height)
{
	SGL_CUR(rctx);
	target = SGL_TGT(target);
	GLint tex = 0;
	if (target == GL_TEXTURE_2D && nat_fb(GL_READ_FRAMEBUFFER)) {
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &tex);
	}
	if (tex <= 0) {
		glCopyTexSubImage2D(target, level, xoffset, yoffset, x, y, width, height);
		SGL_POST(56);
		return;
	}
	static GLuint dfb;
	GLint keep = 0;
	if (dfb == 0) {
		glGenFramebuffers(1, &dfb);
	}
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &keep);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, dfb);
	glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, (GLuint)tex, level);
	nat_blit_from_read(x, y, width, height, xoffset, yoffset, width, height);
	glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, 0, 0);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)keep);
	SGL_POST(56);
}

void
sgl_ReadPixels(void *rctx, GLint x, GLint y, GLsizei width, GLsizei height, GLenum format, GLenum type, void *pixels)
{
	SGL_CUR(rctx);
	if (width <= 0 || height <= 0 || !nat_fb(GL_READ_FRAMEBUFFER)) {
		glReadPixels(x, y, width, height, format, type, pixels);
		SGL_POST(237);
		return;
	}
	static GLuint rfb, rrb;
	static GLsizei rw, rh;
	GLint keep_draw = 0, keep_read = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &keep_draw);
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &keep_read);
	if (rfb == 0) {
		glGenFramebuffers(1, &rfb);
		glGenRenderbuffers(1, &rrb);
	}
	if (rw != width || rh != height) {
		glBindRenderbuffer(GL_RENDERBUFFER, rrb);
		glRenderbufferStorage(GL_RENDERBUFFER, GL_RGBA8, width, height);
		rw = width;
		rh = height;
	}
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, rfb);
	glFramebufferRenderbuffer(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_RENDERBUFFER, rrb);
	nat_blit_from_read(x, y, width, height, 0, 0, width, height);
	glBindFramebuffer(GL_READ_FRAMEBUFFER, rfb);
	glReadPixels(0, 0, width, height, format, type, pixels);
	glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)keep_read);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)keep_draw);
	SGL_POST(237);
}

void
sgl_BlitFramebufferEXT(void *rctx, GLint srcX0, GLint srcY0, GLint srcX1, GLint srcY1, GLint dstX0, GLint dstY0,
    GLint dstX1, GLint dstY1, GLbitfield mask, GLenum filter)
{
	SGL_CUR(rctx);
	if (nat_fb(GL_READ_FRAMEBUFFER)) {
		srcX0 = nat_s(srcX0);
		srcY0 = nat_s(srcY0);
		srcX1 = nat_s(srcX1);
		srcY1 = nat_s(srcY1);
	}
	if (nat_fb(GL_DRAW_FRAMEBUFFER)) {
		dstX0 = nat_s(dstX0);
		dstY0 = nat_s(dstY0);
		dstX1 = nat_s(dstX1);
		dstY1 = nat_s(dstY1);
	}
	glBlitFramebuffer(srcX0, srcY0, srcX1, srcY1, dstX0, dstY0, dstX1, dstY1, mask, filter);
	SGL_POST(755);
}"""),
])

# Round 65: render-target textures for the probe (tex_rt, next to sgl_probe).
edit('eagl.c', [
    ("""	SGL_POST(677);
	nat_apply(rctx);""", """	SGL_POST(677);
	if (texture < TEXSZ_MAX) {
		tex_rt[texture] = 1;
	}
	nat_apply(rctx);"""),
])

# Round 92 (folders): held transparent clears (variable blur, round 29) also
# held clears of other offscreen targets until their next draw. CA fills some
# backdrop buffers by copy or blit, not by a draw: the held clear then ran
# after the copy and wiped the captured backdrop (folder icon square and open
# folder panel empty since ~round 40; they were fine before round 29). Run a
# held clear before any copy or blit into a texture that is not a variable
# blur source (those keep the round 29 behaviour).
edit('eagl.c', [
    ("""/* round 64: native 1080p (see adapt.py) */""", """/* round 64: native 1080p (see adapt.py) */
static void pend_clear_before_copy(GLint dest, const char *what);       /* round 92, defined with pend_clear */"""),
    ("""/* run a held clear now, with the clear colour and scissor it was issued with */""",
     """static void pend_clear_apply(void);

/* round 92: a copy or blit is about to write texture dest */
static void
pend_clear_before_copy(GLint dest, const char *what)
{
	if (!pend_clear.on || (dest > 0 && dest < 8192 && is_blur_s[dest])) {
		return;
	}
	static unsigned told;
	if (told++ < 8) {
		sweet_drm_log("sweetgl: held clear of fbo %d run before a %s into tex %d", pend_clear.fb, what, dest);
	}
	pend_clear_apply();
}

/* run a held clear now, with the clear colour and scissor it was issued with */"""),
    ("""	SGL_CUR(rctx);
	target = SGL_TGT(target);
	GLint tex = 0;
	if (target == GL_TEXTURE_2D && nat_fb(GL_READ_FRAMEBUFFER)) {""",
     """	SGL_CUR(rctx);
	target = SGL_TGT(target);
	{
		GLint dt = 0;
		glGetIntegerv(target == GL_TEXTURE_2D ? GL_TEXTURE_BINDING_2D : GL_TEXTURE_BINDING_CUBE_MAP, &dt);
		pend_clear_before_copy(dt, "copy");
	}
	GLint tex = 0;
	if (target == GL_TEXTURE_2D && nat_fb(GL_READ_FRAMEBUFFER)) {"""),
    ("""    GLint dstX1, GLint dstY1, GLbitfield mask, GLenum filter)
{
	SGL_CUR(rctx);
	if (nat_fb(GL_READ_FRAMEBUFFER)) {""",
     """    GLint dstX1, GLint dstY1, GLbitfield mask, GLenum filter)
{
	SGL_CUR(rctx);
	{
		GLint df = 0, at = 0, nm = 0;
		glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &df);
		if (df != 0) {
			glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
			    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &at);
			if (at == GL_TEXTURE) {
				glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
				    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &nm);
			}
		}
		pend_clear_before_copy(nm, "blit");
	}
	if (nat_fb(GL_READ_FRAMEBUFFER)) {"""),
])

# Round 94 (SpringBoard exit(1) on SQLITE_CORRUPT, ProactiveSupport): SQLite's
# own reports ("database corruption at line N of [...]", extended codes, WAL
# recovery notices with paths). In SpringBoard with SWEETGL_SQLLOG=1 (kernel
# boot-arg a510fsbsql=1 inserts this library there) only this is installed.
edit('sweetgl.c', [
    ("""__attribute__((constructor)) static void
sweetgl_load(void)
{
	if (strcmp(getprogname(), "SpringBoard") == 0) {""", """#include <dlfcn.h>

static void
sgl_sql_log(void *arg, int code, const char *msg)
{
	static int n;
	(void)arg;
	if (msg && (strstr(msg, "Overriding cache_size") || strstr(msg, "does not support data protection"))) {
		return;         /* round 145: hundreds of these hid the corruption report behind the limit */
	}
	if (n++ < 400) {
		fprintf(stderr, "SWEETSQL %d (%d): %s\\n", code, code & 0xff, msg ? msg : "(null)");
	}
}

/* 1: SQLite logging installed (SpringBoard, SWEETGL_SQLLOG=1): nothing else runs here */
static int
sgl_sqllog_install(void)
{
	const char *e = getenv("SWEETGL_SQLLOG");
	if (e == NULL || e[0] != '1') {
		return 0;
	}
	void *h = dlopen("/usr/lib/libsqlite3.dylib", RTLD_NOLOAD | RTLD_LAZY);
	if (h == NULL) {
		h = dlopen("/usr/lib/libsqlite3.dylib", RTLD_LAZY);
	}
	int (*cfg)(int, ...) = h ? (int (*)(int, ...))dlsym(h, "sqlite3_config") : NULL;
	int r = cfg ? cfg(16 /* SQLITE_CONFIG_LOG */, sgl_sql_log, NULL) : -1;
	fprintf(stderr, "SWEETSQL: SQLite log callback in %s: %d (0 = installed, 21 = SQLite was already initialised)\\n",
	    getprogname(), r);
	return 1;
}

__attribute__((constructor)) static void
sweetgl_load(void)
{
	if (strcmp(getprogname(), "SpringBoard") == 0) {
		if (sgl_sqllog_install()) {
			return;
		}"""),
])


# Round 98: why the folder icon's frosted square (and the open folder's panel)
# draw nothing while the dock's material works. QuartzCore's GL renderer draws
# a BackdropLayer only from its group's BackdropBuffer (render_subclass
# visitor, 0x1882f3798 on the phone); capture_backdrop (0x188318a64) fills that
# buffer only if the group was set up for the current render pass (group
# +0x1b0 == pass id). Guess: the folder icon's backdrop sits in a masked
# (offscreen) pass, so the ids never match. Two entry hooks log, once per
# distinct case (max 400 lines), the layer size, group, pass ids, buffer,
# context and surface: "sweetgl: BD draw|cap ...". Addresses below are
# sailfish's (phone - 0x4000, added back by sgl_qc_delta).
edit('eagl.c', [
    ('#define SGL_HOOKS 12', '#define SGL_HOOKS 14'),
    ('''"create_shader"},''', '''"create_shader"},
	{0x1882ef798, {0x6db733ed, 0x6d012beb, 0x6d0223e9, 0xa9036ffc}, "backdrop_visit"},
	{0x188314a64, {0x6db63bef, 0x6d0133ed, 0x6d022beb, 0x6d0323e9}, "capture_backdrop"},'''),
    ('''void sgl_hook_log(uint64_t id, uint64_t x0, uint64_t x1, uint64_t x2, uint64_t x3, uint64_t lr);''',
     '''void sgl_hook_log(uint64_t id, uint64_t x0, uint64_t x1, uint64_t x2, uint64_t x3, uint64_t lr);

/* A510F round 98 (adapt.py): backdrop draw (12) and capture (13) state */
static void
sgl_bd_log(uint64_t id, uint64_t x0, uint64_t x1)
{
	static unsigned lines, calls[2];
	static uint64_t seen[512];
	static int nseen;
	unsigned c = ++calls[id - 12];
	uint64_t L = id == 12 ? *(const uint64_t *)(uintptr_t)(x0 + 0x10) : x1;       /* OGL::Layer */
	uint64_t R = id == 12 ? *(const uint64_t *)(uintptr_t)(x0 + 8) : x0;          /* Renderer */
	if (L == 0 || R == 0 || lines >= 400) {
		return;
	}
	uint64_t C = *(const uint64_t *)(uintptr_t)R;                                  /* Context */
	uint64_t P = *(const uint64_t *)(uintptr_t)(R + 8);
	uint32_t pass = P ? *(const uint32_t *)(uintptr_t)(P + 0xe0) : 0;
	uint32_t frame = P ? *(const uint32_t *)(uintptr_t)(P + 0xf0) : 0;
	uint64_t RL = *(const uint64_t *)(uintptr_t)(L + 0x18);                        /* Render::Layer */
	const double *b = RL ? (const double *)(uintptr_t)(RL + 0x40) : NULL;
	uint64_t N = *(const uint64_t *)(uintptr_t)(L + 0x10);
	uint64_t bd = N ? *(const uint64_t *)(uintptr_t)(N + 0xe8) : 0;
	uint64_t g = bd ? *(const uint64_t *)(uintptr_t)(bd + 0x28) : 0;
	uint64_t key = bd ? *(const uint64_t *)(uintptr_t)(bd + 0x18) : 0;
	uint64_t buf = g ? *(const uint64_t *)(uintptr_t)(g + 0x30) : 0;
	uint64_t bctx = buf ? *(const uint64_t *)(uintptr_t)(buf + 8) : 0;
	uint64_t surf = buf ? *(const uint64_t *)(uintptr_t)(buf + 0x20) : 0;
	uint32_t g1b0 = g ? *(const uint32_t *)(uintptr_t)(g + 0x1b0) : 0;
	uint32_t g1b4 = g ? *(const uint32_t *)(uintptr_t)(g + 0x1b4) : 0;
	uint64_t ib = g ? *(const uint64_t *)(uintptr_t)(g + 0x40) : 0;
	uint64_t ie = g ? *(const uint64_t *)(uintptr_t)(g + 0x48) : 0;
	int n = ib && ie > ib ? (int)((ie - ib) / 0xa8) : 0;
	int mine = -1, last = -1;
	char items[160] = "";
	for (int i = 0; i < n; i++) {
		const uint8_t *it = (const uint8_t *)(uintptr_t)(ib + 0xa8 * (uint64_t)i);
		bool m = *(const uint64_t *)(const void *)it == key;
		if (m) {
			last = i;
			if (mine < 0) {
				mine = i;
			}
		}
		if (i < 8) {
			size_t l = strlen(items);
			snprintf(items + l, sizeof(items) - l, " %s%u/%u", m ? "*" : "", it[0xa0],
			    *(const uint32_t *)(const void *)(it + 0xa4));
		}
	}
	const char *why = bd == 0 ? "no-bd" : g == 0 ? "no-group" : mine < 0 ? "not-in-group" : buf == 0 ? "no-buffer" :
	    bctx != C ? "other-context" : surf == 0 ? "no-surface" : "ok";
	if (id == 13) {
		why = bd == 0 ? "no-bd" : g == 0 ? "no-group" : g1b0 != pass ? "group-pass-differs" :
		    last < 0 ? "not-in-group" : last != n - 1 ? "not-last-item" : "capture";
	}
	int w = b ? (int)b[2] : -1, h = b ? (int)b[3] : -1;
	uint64_t sig = (uint64_t)id << 60 ^ (uint64_t)(w & 0xfff) << 48 ^ (uint64_t)(h & 0xfff) << 36 ^
	    (uint64_t)(n & 0xff) << 28 ^ (uint64_t)(why[0] ^ why[3] << 7) << 12 ^ (uint64_t)(g1b0 == pass) << 8 ^
	    (uint64_t)(mine & 0xff);
	for (int i = 0; i < nseen; i++) {
		if (seen[i] == sig) {
			return;
		}
	}
	if (nseen < 512) {
		seen[nseen++] = sig;
	}
	lines++;
	sweet_drm_log("sweetgl: BD %s #%u %s: layer %dx%d at %g,%g pass %u frame %u | group %#llx set-up pass %u last %u/%u, "
	    "%d items (mine %d, last %d):%s | buffer %#llx ctx %s surface %#llx last %u/%u | ctx+0x1a8 %#llx",
	    id == 12 ? "draw" : "cap", c, why, w, h, b ? b[0] : 0.0, b ? b[1] : 0.0, pass, frame,
	    (unsigned long long)g, g1b0, g1b4, g ? *(const uint32_t *)(uintptr_t)(g + 0x1b8) : 0, n, mine, last, items,
	    (unsigned long long)buf, buf == 0 ? "-" : bctx == C ? "same" : "OTHER", (unsigned long long)surf,
	    buf ? *(const uint32_t *)(uintptr_t)(buf + 0x34) : 0, buf ? *(const uint32_t *)(uintptr_t)(buf + 0x38) : 0,
	    C ? (unsigned long long)*(const uint64_t *)(uintptr_t)(C + 0x1a8) : 0ull);
}'''),
    ('''	unsigned c = ++calls[id];''', '''	if (id >= 12) {
		sgl_bd_log(id, x0, x1);
		return;
	}
	unsigned c = ++calls[id];'''),
    ('''SGL_HOOK_STUB(11, 0xa9ba6ffc, 0xa90167fa, 0xa9025ff8, 0xa90357f6)''',
     '''SGL_HOOK_STUB(11, 0xa9ba6ffc, 0xa90167fa, 0xa9025ff8, 0xa90357f6)
SGL_HOOK_STUB(12, 0x6db733ed, 0x6d012beb, 0x6d0223e9, 0xa9036ffc)
SGL_HOOK_STUB(13, 0x6db63bef, 0x6d0133ed, 0x6d022beb, 0x6d0323e9)'''),
    ('''    sgl_hook_stub11};''', '''    sgl_hook_stub11, sgl_hook_stub12, sgl_hook_stub13};'''),
    ('''
static void
sgl_install_fmt_hook(void)
''', '''
/* round 98: only the two backdrop hooks, always on (SWEETGL_BD=0 off) */
static void
sgl_install_bd_hooks(void)
{
	const char *e = getenv("SWEETGL_BD");
	size_t len = 0;
	const void *cache = _dyld_get_shared_cache_range(&len);
	if ((e != NULL && e[0] == '0') || cache == NULL) {
		return;
	}
	if (sgl_cache_slide == 0) {
		sgl_cache_slide = (uint64_t)(uintptr_t)cache - 0x180000000ull + sgl_qc_delta(cache);
	}
	for (int i = 12; i < SGL_HOOKS; i++) {
		uint32_t *t = (uint32_t *)(uintptr_t)(sgl_hook_def[i].addr + sgl_cache_slide);
		sgl_hook_cont[i] = (uint64_t)(uintptr_t)t + 16;
		bool ok = sgl_patch(t, sgl_hook_def[i].code, sgl_hook_stub[i]);
		sweet_drm_log("sweetgl: hook %s at %p: %s", sgl_hook_def[i].name, (void *)t, ok ? "installed" : "FAILED");
	}
}

static void
sgl_install_fmt_hook(void)
'''),
    ('''	sgl_install_texfns();
	if (trace_left > 0) {''', '''	sgl_install_texfns();
	sgl_install_bd_hooks();
	if (trace_left > 0) {'''),
])

# Round 99/100: round 98 showed CA captures and draws every backdrop (folder icon
# 60x60, open folder panel 318x340: "capture", "ok"), yet nothing shows. So
# look at the GL level: a small backdrop draw or capture (<= 400x400 pt) arms
# a log of the next GL draws (draw: 4, capture: 10; each size and kind at most
# 3 times, 5 s apart; 160 lines): target, program, blend, colour mask, and
# pixels read back from the textures on units 0 and 1 ("sweetgl: BDGL ...").
# Round 100: round 99's final folder draw sampled a 23x23 texture holding
# ff000000 that no logged draw had written. Now: the whole capture chain (40
# draws), draws sweetgl skips (0x26) included (logged from ring_note); copies
# and blits into small textures ("BDCP", pixels before/after); and ring_note's
# FBO attachment cache, which only re-reads when the FBO number changes while
# CA re-attaches textures to the same FBO ("STALE att cache").
# Round 101: round 100's capture wrote the folder's blurred backdrop into a
# 24x25 texture, but the material draw's unit 0 holds a 23x23 texture nothing
# drew into (ff000000). For each material draw program (once): every
# sampler's unit, its texture and contents, and the fragment shader source
# ("BDSH").
# Round 103: the folder's capture result is grey with alpha 0 (26262600):
# the colour is lost in the downscale steps. Each logged draw into a texture
# is followed by a readback of what it wrote ("BDGL   -> tex ... now"), at
# the centre and quarter points of its scissor box.
# Round 104: round 103 found the step: the folder capture's first downscale
# (program 61, screen -> 21x22) writes grey with alpha 0 (26262600) from a
# screen holding the wallpaper: it samples nothing, then adds the material's
# brightness. BDSH now also dumps the capture programs' samplers and shaders.
# Round 105: round 104 named it: the program is CA's luminanceCurve(s0,
# function_arg, color.a) (texture function 0x31, folderLight's luminance
# curve) and it has no sampler, so s0 is zero: x = p.w (0x26 grey), alpha
# s0.a = 0. Full fragment source (newlines as '|': the log cut each chunk at
# its first newline).
edit('eagl.c', [
    ('''static unsigned char tex_rt[TEXSZ_MAX];         /* attached to a framebuffer (round 65 probe) */''',
     '''static unsigned char tex_rt[TEXSZ_MAX];         /* attached to a framebuffer (round 65 probe) */

/* round 99 (adapt.py): GL draws right after a small backdrop draw/capture */
static int bd_arm, bd_budget = 400, bd_w, bd_h, bd_copies = 150;
static char bd_what;

static void
sgl_bd_arm_for(char what, int w, int h)
{
	static struct { char what; int w, h, n; time_t last; } seen[64];
	static int nseen;
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	int i;
	for (i = 0; i < nseen; i++) {
		if (seen[i].what == what && seen[i].w == w && seen[i].h == h) {
			break;
		}
	}
	if (i == nseen) {
		if (nseen == 64) {
			return;
		}
		seen[nseen++] = (typeof(seen[0])){what, w, h, 0, 0};
	}
	if (seen[i].n >= 3 || (seen[i].n > 0 && ts.tv_sec - seen[i].last < 5) || bd_budget <= 0) {
		return;
	}
	seen[i].n++;
	seen[i].last = ts.tv_sec;
	bd_arm = what == 'c' ? 40 : 6;
	bd_what = what;
	bd_w = w;
	bd_h = h;
}

static void
sgl_bd_tex(GLuint t, char out[64])
{
	uint8_t px[3][4];
	memset(px, 0, sizeof(px));
	out[0] = 0;
	if (t == 0 || t >= TEXSZ_MAX || tex_w[t] == 0) {
		snprintf(out, 64, "-");
		return;
	}
	GLint keep = 0;
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &keep);
	static GLuint rfb;
	if (rfb == 0) {
		glGenFramebuffers(1, &rfb);
	}
	glBindFramebuffer(GL_READ_FRAMEBUFFER, rfb);
	glFramebufferTexture2D(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, t, 0);
	GLenum st = glCheckFramebufferStatus(GL_READ_FRAMEBUFFER);
	GLint w = tex_w[t], h = tex_h[t];
	if (st == GL_FRAMEBUFFER_COMPLETE) {
		GLint pts[3][2] = {{w / 2, h / 2}, {w / 4, h / 4}, {3 * w / 4, 3 * h / 4}};
		for (int i = 0; i < 3; i++) {
			glReadPixels(pts[i][0], pts[i][1], 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, px[i]);
		}
	}
	glFramebufferTexture2D(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, 0, 0);
	glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)keep);
	snprintf(out, 64, "%dx%d st %#x %02x%02x%02x%02x %02x%02x%02x%02x %02x%02x%02x%02x", w, h, st, px[0][0], px[0][1],
	    px[0][2], px[0][3], px[1][0], px[1][1], px[1][2], px[1][3], px[2][0], px[2][1], px[2][2], px[2][3]);
}

/* round 103: what the previous logged draw wrote (its target at its scissor box's centre) */
static GLint bd_prev_att = -1, bd_prev_sc[4];
static void
sgl_bd_after(void)
{
	if (bd_prev_att <= 0) {
		bd_prev_att = -1;
		return;
	}
	GLuint t = (GLuint)bd_prev_att;
	bd_prev_att = -1;
	if (t >= TEXSZ_MAX || tex_w[t] == 0) {
		return;
	}
	GLint keep = 0;
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &keep);
	static GLuint afb;
	if (afb == 0) {
		glGenFramebuffers(1, &afb);
	}
	glBindFramebuffer(GL_READ_FRAMEBUFFER, afb);
	glFramebufferTexture2D(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, t, 0);
	uint8_t px[3][4];
	memset(px, 0, sizeof(px));
	GLenum st = glCheckFramebufferStatus(GL_READ_FRAMEBUFFER);
	GLint x = bd_prev_sc[0], y = bd_prev_sc[1], w = bd_prev_sc[2], h = bd_prev_sc[3];
	if (st == GL_FRAMEBUFFER_COMPLETE) {
		GLint pts[3][2] = {{x + w / 2, y + h / 2}, {x + w / 4, y + h / 4}, {x + 3 * w / 4, y + 3 * h / 4}};
		for (int i = 0; i < 3; i++) {
			glReadPixels(pts[i][0], pts[i][1], 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, px[i]);
		}
	}
	glFramebufferTexture2D(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, 0, 0);
	glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)keep);
	sweet_drm_log("sweetgl: BDGL   -> tex %u at %d,%d %dx%d now %02x%02x%02x%02x %02x%02x%02x%02x %02x%02x%02x%02x (st %#x)", t,
	    x, y, w, h, px[0][0], px[0][1], px[0][2], px[0][3], px[1][0], px[1][1], px[1][2], px[1][3], px[2][0], px[2][1],
	    px[2][2], px[2][3], st);
}

static void
sgl_bd_gl(GLenum mode, GLsizei count)
{
	if (bd_prev_att >= 0) {
		sgl_bd_after();         /* the previous logged draw has been issued by now */
	}
	if (bd_arm <= 0 || bd_budget <= 0) {
		return;
	}
	bd_arm--;
	bd_budget--;
	GLint vp[4] = {0}, sc[4] = {0}, fb = 0, prog = 0, bs = 0, bdst = 0, eq = 0, att = 0;
	GLboolean cm[4] = {1, 1, 1, 1};
	glGetIntegerv(GL_VIEWPORT, vp);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetIntegerv(GL_BLEND_SRC_RGB, &bs);
	glGetIntegerv(GL_BLEND_DST_RGB, &bdst);
	glGetIntegerv(GL_BLEND_EQUATION_RGB, &eq);
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	if (fb != 0) {
		glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
		    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &att);
	}
	GLuint t0 = unit_held[0], t1 = unit_held[1];
	char s0[64], s1[64];
	if (fb != 0 && att > 0 && !nat_fb(GL_DRAW_FRAMEBUFFER) && !sgl_skip_draw) {
		bool scon = glIsEnabled(GL_SCISSOR_TEST);
		bd_prev_att = att;
		bd_prev_sc[0] = scon ? sc[0] : vp[0];
		bd_prev_sc[1] = scon ? sc[1] : vp[1];
		bd_prev_sc[2] = scon ? sc[2] : vp[2];
		bd_prev_sc[3] = scon ? sc[3] : vp[3];
	}
	sgl_bd_tex(t0, s0);
	sgl_bd_tex(t1, s1);
	sweet_drm_log("sweetgl: BDGL %s %dx%d%s: vp %d,%d %dx%d sc %d %d,%d %dx%d fb %d att %d (%dx%d%s) prog %d mode %#x n %d "
	    "blend %d %#x/%#x eq %#x mask %d%d%d%d | u0 %u %s last-draw %u | u1 %u %s",
	    bd_what == 'c' ? "cap" : "draw", bd_w, bd_h, sgl_skip_draw ? " SKIPPED(0x26)" : "", vp[0], vp[1], vp[2], vp[3], glIsEnabled(GL_SCISSOR_TEST), sc[0], sc[1],
	    sc[2], sc[3], fb, att, att > 0 && att < TEXSZ_MAX ? tex_w[att] : 0, att > 0 && att < TEXSZ_MAX ? tex_h[att] : 0,
	    nat_fb(GL_DRAW_FRAMEBUFFER) ? " native" : "", prog, mode, count, glIsEnabled(GL_BLEND), bs, bdst, eq, cm[0], cm[1],
	    cm[2], cm[3], t0, s0, t0 < 8192 ? tex_last_draw[t0] : 0, t1, s1);
	/* round 101: for a material draw, each sampler's unit and texture, and the fragment shader (once per program) */
	static GLint shown_prog[16];
	static int nshown;
	bool seen_prog = false;
	for (int i = 0; i < nshown; i++) {
		seen_prog |= shown_prog[i] == prog;
	}
	if (seen_prog || nshown >= 16 || prog <= 0) {      /* round 104: capture programs too */
		return;
	}
	shown_prog[nshown++] = prog;
	GLint nu = 0;
	glGetProgramiv((GLuint)prog, GL_ACTIVE_UNIFORMS, &nu);
	for (GLint i = 0; i < nu && i < 32; i++) {
		char name[64];
		GLint size = 0, unit = -1;
		GLenum type = 0;
		glGetActiveUniform((GLuint)prog, (GLuint)i, sizeof(name), NULL, &size, &type, name);
		if (type != GL_SAMPLER_2D && type != GL_SAMPLER_CUBE && type != GL_SAMPLER_2D_ARRAY && type != GL_SAMPLER_3D) {
			continue;
		}
		glGetUniformiv((GLuint)prog, glGetUniformLocation((GLuint)prog, name), &unit);
		GLuint t = unit >= 0 && unit < 16 ? unit_held[unit] : 0;
		char st[64];
		sgl_bd_tex(t, st);
		sweet_drm_log("sweetgl: BDSH prog %d sampler %s type %#x unit %d tex %u %s kind %c surf %u", prog, name, type,
		    unit, t, st, t > 0 && t < 8192 && tex_src[t].kind ? tex_src[t].kind : '-', t > 0 && t < 8192 ? tex_src[t].surf : 0);
	}
	GLuint sh[4];
	GLsizei nsh = 0;
	glGetAttachedShaders((GLuint)prog, 4, &nsh, sh);
	for (GLsizei k = 0; k < nsh; k++) {
		GLint type = 0, len = 0;
		glGetShaderiv(sh[k], GL_SHADER_TYPE, &type);
		glGetShaderiv(sh[k], GL_SHADER_SOURCE_LENGTH, &len);
		if (type != GL_FRAGMENT_SHADER || len <= 0) {
			continue;
		}
		char *src = malloc((size_t)len + 1);
		if (src == NULL) {
			continue;
		}
		glGetShaderSource(sh[k], len + 1, NULL, src);
		for (char *q = src; *q; q++) {
			if (*q == '\\n') {
				*q = '|';       /* round 105: the log keeps one line per call */
			}
		}
		for (GLint o = 0; o < len && o < 8000; o += 180) {
			sweet_drm_log("sweetgl: BDSH prog %d fs %d: %.180s", prog, o, src + o);
		}
		free(src);
	}
}

/* round 100: a copy/blit into a small texture while a backdrop is captured or drawn */
static void
sgl_bd_copy(const char *what, GLint dest, GLint x, GLint y, GLsizei w, GLsizei h, int after)
{
	if (bd_arm <= 0 || bd_copies <= 0 || dest <= 0 || dest >= TEXSZ_MAX || tex_w[dest] > 400 || tex_h[dest] > 400) {
		return;
	}
	bd_copies--;
	char d[64];
	sgl_bd_tex((GLuint)dest, d);
	if (after) {
		sweet_drm_log("sweetgl: BDCP %s %dx%d after: dest tex %d %s", what, bd_w, bd_h, dest, d);
		return;
	}
	GLint rf = 0, ra = 0;
	uint8_t px[4] = {0, 0, 0, 0};
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &rf);
	if (rf != 0) {
		glGetFramebufferAttachmentParameteriv(GL_READ_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
		    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &ra);
		glReadPixels(x + w / 2, y + h / 2, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, px);
	}
	sweet_drm_log("sweetgl: BDCP %s %dx%d: read fbo %d tex %d (%dx%d%s) rect %d,%d %dx%d centre %02x%02x%02x%02x -> dest tex %d "
	    "before %s held-clear %d blur-s %d", what, bd_w, bd_h, rf, ra, ra > 0 && ra < TEXSZ_MAX ? tex_w[ra] : 0,
	    ra > 0 && ra < TEXSZ_MAX ? tex_h[ra] : 0, nat_fb(GL_READ_FRAMEBUFFER) ? " native" : "", x, y, w, h, px[0], px[1],
	    px[2], px[3], dest, d, pend_clear.on, dest < 8192 ? is_blur_s[dest] : 0);
}'''),
    ('''	int w = b ? (int)b[2] : -1, h = b ? (int)b[3] : -1;''',
     '''	int w = b ? (int)b[2] : -1, h = b ? (int)b[3] : -1;
	if (((id == 12 && why[0] == 'o') || (id == 13 && why[1] == 'a')) && w > 0 && w <= 400 && h > 0 && h <= 400) {
		sgl_bd_arm_for(id == 12 ? 'd' : 'c', w, h);
	}'''),
    ('''static bool sgl_skip_draw;              /* ring_note: this draw is a 0x26 pass, skip it */''',
     '''static bool sgl_skip_draw;              /* ring_note: this draw is a 0x26 pass, skip it */
static void sgl_bd_gl(GLenum mode, GLsizei count);      /* round 99/100 (adapt.py) */
static void sgl_bd_copy(const char *what, GLint dest, GLint x, GLint y, GLsizei w, GLsizei h, int after);'''),
    ('''	sgl_skip_draw = vb == 1;''', '''	sgl_skip_draw = vb == 1;
	sgl_bd_gl(r->mode, r->count);'''),
    # FBO attachment cache: CA re-attaches other textures to the same FBO
    ('''		static GLint att_fbo = -1, att_tex;
		if (r->fbo != att_fbo) {''', '''		static GLint att_fbo = -1, att_tex;
		static unsigned stale_told;
		if (r->fbo == att_fbo && r->fbo != 0 && stale_told < 40) {
			GLint t = 0, nm = 0;
			glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
			    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &t);
			if (t == GL_TEXTURE) {
				glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
				    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &nm);
			}
			if (nm != att_tex) {
				stale_told++;
				sweet_drm_log("sweetgl: STALE att cache: draw %u fbo %d now tex %d, cache says tex %d (prog %d kind %d)",
				    r->seq, r->fbo, nm, att_tex, prog, prog_texfn_kind(prog));
			}
		}
		if (r->fbo != att_fbo) {'''),
    # copies and blits while a backdrop is being captured/drawn
    ('''	target = SGL_TGT(target);
	{
		GLint dt = 0;
		glGetIntegerv(target == GL_TEXTURE_2D ? GL_TEXTURE_BINDING_2D : GL_TEXTURE_BINDING_CUBE_MAP, &dt);
		pend_clear_before_copy(dt, "copy");
	}''', '''	target = SGL_TGT(target);
	GLint bd_dt = 0;
	{
		GLint dt = 0;
		glGetIntegerv(target == GL_TEXTURE_2D ? GL_TEXTURE_BINDING_2D : GL_TEXTURE_BINDING_CUBE_MAP, &dt);
		bd_dt = dt;
		sgl_bd_copy("copy", dt, x, y, width, height, 0);
		pend_clear_before_copy(dt, "copy");
	}'''),
    ('''		glCopyTexSubImage2D(target, level, xoffset, yoffset, x, y, width, height);
		SGL_POST(56);
		return;''', '''		glCopyTexSubImage2D(target, level, xoffset, yoffset, x, y, width, height);
		sgl_bd_copy("copy", bd_dt, xoffset, yoffset, width, height, 1);
		SGL_POST(56);
		return;'''),
    ('''		pend_clear_before_copy(nm, "blit");
	}''', '''		sgl_bd_copy("blit", nm, srcX0, srcY0, srcX1 - srcX0, srcY1 - srcY0, 0);
		pend_clear_before_copy(nm, "blit");
	}'''),
])

# Round 102: the folder icon's frosted square. Round 101: its material draw
# samples a 23x23 IOSurface (60 pt x 3 x backdrop scale 0.125) through a CPU
# copy (kind 'c') holding ff000000. Surfaces whose row pitch is not a
# multiple of 64 bytes cannot be imported, so bind_surface copied the CPU
# memory into the bound texture on every bind, for rendering (attachImage)
# and sampling alike: what the GPU rendered into such a surface was lost at
# the next bind. Now each such surface gets one GPU resource (a shadow,
# cached by id/size/format/base) that every bind shares; its CPU memory is
# uploaded when the shadow is made and when the surface's seed moves (a CPU
# writer). Also saves the re-copy on every bind. SWEETGL_SHADOW=0: old copy.
edit('eagl.c', [
    ('''/* The surface's pages as the storage of the texture bound to target. */
static bool
bind_surface(IOSurfaceRef s, GLenum target, GLenum format, GLenum type, uint32_t plane, const char *why)
{''', '''/* round 102 (adapt.py): GPU shadows of surfaces that cannot be imported (pitch % 64) */
struct shadow {
	uint32_t id, seed, w, h;
	enum pipe_format format;
	uintptr_t base;
	struct pipe_resource *res;
	uint64_t used;
};
#define SHADOW_MAX 160
static struct shadow shadows[SHADOW_MAX];
static uint64_t shadow_clock;
static int shadow_on = -1;

static bool
shadow_bind(IOSurfaceRef s, GLenum target, struct sgl_image *img, GLenum format, GLenum type, size_t w, size_t h,
    size_t pitch, const char *why)
{
	if (shadow_on < 0) {
		const char *e = getenv("SWEETGL_SHADOW");
		shadow_on = !(e != NULL && e[0] == '0');
	}
	size_t bpe = IOSurfaceGetBytesPerElement(s);
	const void *base = IOSurfaceGetBaseAddress(s);
	if (!shadow_on || target != GL_TEXTURE_2D || img->format == PIPE_FORMAT_NONE || base == NULL || bpe == 0 ||
	    pitch % bpe != 0 || w == 0 || h == 0 || w > 4096 || h > 4096) {
		return false;
	}
	uint32_t id = IOSurfaceGetID(s), seed = IOSurfaceGetSeed(s);
	int slot = -1, empty = -1, lru = -1;
	for (int i = 0; i < SHADOW_MAX; i++) {
		struct shadow *e = &shadows[i];
		if (e->res == NULL) {
			empty = empty < 0 ? i : empty;
		} else if (e->id == id && e->w == w && e->h == h && e->format == img->format && e->base == (uintptr_t)base) {
			slot = i;
			break;
		} else if (lru < 0 || e->used < shadows[lru].used) {
			lru = i;
		}
	}
	bool fresh = false;
	if (slot < 0) {
		struct pipe_screen *screen = sweetgl_screen();
		struct pipe_resource templ = {
			.target = PIPE_TEXTURE_2D,
			.format = img->format,
			.width0 = (uint32_t)w,
			.height0 = (uint16_t)h,
			.depth0 = 1,
			.array_size = 1,
			.bind = PIPE_BIND_SAMPLER_VIEW | PIPE_BIND_RENDER_TARGET,
		};
		struct pipe_resource *res = screen != NULL ? screen->resource_create(screen, &templ) : NULL;
		if (res == NULL) {
			return false;
		}
		slot = empty >= 0 ? empty : lru;
		pipe_resource_reference(&shadows[slot].res, NULL);
		shadows[slot] = (struct shadow){id, seed, (uint32_t)w, (uint32_t)h, img->format, (uintptr_t)base, res, 0};
		fresh = true;
	}
	struct shadow *sh = &shadows[slot];
	bool upload = fresh || sh->seed != seed;
	sh->seed = seed;
	sh->used = ++shadow_clock;
	img->res = NULL;
	pipe_resource_reference(&img->res, sh->res);
	copy_forget(unit_held[active_unit()]);
	while (glGetError() != GL_NO_ERROR) {
	}
	_mesa_EGLImageTargetTexture2DOES(target, (GLeglImageOES)img);
	pipe_resource_reference(&img->res, NULL);
	GLenum e = glGetError();
	if (e == GL_NO_ERROR && upload) {
		GLint row = 0, align = 4, skip_rows = 0, skip_pixels = 0;
		glGetIntegerv(GL_UNPACK_ROW_LENGTH, &row);
		glGetIntegerv(GL_UNPACK_ALIGNMENT, &align);
		glGetIntegerv(GL_UNPACK_SKIP_ROWS, &skip_rows);
		glGetIntegerv(GL_UNPACK_SKIP_PIXELS, &skip_pixels);
		glPixelStorei(GL_UNPACK_ROW_LENGTH, (GLint)(pitch / bpe));
		glPixelStorei(GL_UNPACK_ALIGNMENT, 1);
		glPixelStorei(GL_UNPACK_SKIP_ROWS, 0);
		glPixelStorei(GL_UNPACK_SKIP_PIXELS, 0);
		glTexSubImage2D(target, 0, 0, 0, (GLsizei)w, (GLsizei)h, format, type, base);
		e = glGetError();
		glPixelStorei(GL_UNPACK_ROW_LENGTH, row);
		glPixelStorei(GL_UNPACK_ALIGNMENT, align);
		glPixelStorei(GL_UNPACK_SKIP_ROWS, skip_rows);
		glPixelStorei(GL_UNPACK_SKIP_PIXELS, skip_pixels);
	}
	tex_size_bound(target, 0, (GLsizei)w, (GLsizei)h);
	GLint bt = 0;
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bt);
	if (bt > 0 && bt < TEXSZ_MAX) {
		nat_tex[bt] = 0;
	}
	sgl_tex_note(bt, 'h', id, IOSurfaceGetPixelFormat(s), w, h, base, pitch, bpe);
	static unsigned told;
	bool small = w <= 64 && h <= 64;
	if (e != GL_NO_ERROR || told < 30 || (small && told < 90)) {
		told++;
		sweet_drm_log("sweetgl: %s: surface %u %zux%zu pitch %zu fmt %#x/%#x -> GPU shadow %d (tex %d, %s)%s%s", why, id,
		    w, h, pitch, format, type, slot, bt, fresh ? "new" : upload ? "re-uploaded" : "kept",
		    e != GL_NO_ERROR ? ": GL error, copying instead" : "", strcmp(why, "attachImage") == 0 ? " RENDER TARGET" : "");
	}
	return e == GL_NO_ERROR;
}

/* The surface's pages as the storage of the texture bound to target. */
static bool
bind_surface(IOSurfaceRef s, GLenum target, GLenum format, GLenum type, uint32_t plane, const char *why)
{'''),
    ('''		if (format != 0) {
			return copy_surface(s, target, format, type, w, h, pitch, why);
		}''', '''		if (format != 0 && shadow_bind(s, target, &img, format, type, w, h, pitch, why)) {
			return true;
		}
		if (format != 0) {
			return copy_surface(s, target, format, type, w, h, pitch, why);
		}'''),
])


# Round 113 (speed): no reload of the old screen when a pass starts with an
# opaque rectangle over the whole target. Round 112: 5567 of 5569 screen
# passes preloaded (CA never clears the screen) and 3071 covered the whole
# screen; during swipes each frame starts with the wallpaper, which overwrites
# every pixel, so loading the old frame into the tile buffer is wasted.
# Here: the draw's geometry (a single quad, all vertices on its 4 corners,
# triangles covering it without a hole, affine matrix, z inside the clip
# range) in window coordinates goes to Mesa (sweet_cover, read during the
# draw); Mesa's first draw of a batch then checks the state (no blend, full
# color mask, no discard or output read, no depth/stencil kill, no culling
# or scissor smaller than the target, one sample) and the rectangle against
# the target size (pan_cmdstream.c / pan_job.c in mesa-fixup.py).
# SWEETGL_NOPRELOAD=0: off.
edit('eagl.c', [
    ("""void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)""", """#include "sweet_pass.h"

/* round 113: the draw's window rectangle when it is one quad with no hole (else valid = 0) */
static void
sgl_cover_note(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	static int enabled = -1;
	if (enabled < 0) {
		const char *e = getenv("SWEETGL_NOPRELOAD");
		enabled = !(e != NULL && e[0] == '0');
	}
	sweet_cover.valid = 0;
	if (!enabled || !((count == 4 && (mode == GL_TRIANGLE_STRIP || mode == GL_TRIANGLE_FAN)) ||
	    (count == 6 && mode == GL_TRIANGLES))) {
		return;
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	if (prog <= 0 || prog >= PROG_MAX) {
		return;
	}
	if (as_posloc[prog] == 0) {
		GLint pl = glGetAttribLocation(prog, "vertex_position"), ml = glGetUniformLocation(prog, "vertex_matrix");
		as_posloc[prog] = pl >= 0 && ml >= 0 ? pl + 1 : -1;
		as_matloc[prog] = ml >= 0 ? ml + 1 : -1;
	}
	if (as_posloc[prog] < 0) {
		return;
	}
	GLint loc = as_posloc[prog] - 1, on = 0, size = 0, type = 0, stride = 0, buf = 0, ebuf = 0;
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
	if (!on) {
		return;
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
	if (indices != NULL) {
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	}
	if (buf != 0 || ebuf != 0 || type != GL_FLOAT || size < 2 || size > 4) {
		return;
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
	void *ptr = NULL;
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
	if (ptr == NULL) {
		return;
	}
	GLfloat m[16];
	glGetUniformfv(prog, as_matloc[prog] - 1, m);
	if (m[3] != 0.0f || m[7] != 0.0f || m[11] != 0.0f || m[15] != 1.0f) {
		return;
	}
	size_t st = (size_t)(stride ? stride : size * 4);
	float cx[6], cy[6];
	float minx = 1e30f, miny = 1e30f, maxx = -1e30f, maxy = -1e30f;
	for (GLsizei v = 0; v < count; v++) {
		GLint idx = first + v;
		if (indices != NULL) {
			idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			      itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : (GLint)((const GLuint *)indices)[v];
		}
		const float *e = (const float *)(const void *)((const uint8_t *)ptr + (size_t)idx * st);
		float x = e[0], y = e[1], z = size > 2 ? e[2] : 0.0f, w = size > 3 ? e[3] : 1.0f;
		if (w != 1.0f) {
			return;
		}
		float cz = m[2] * x + m[6] * y + m[10] * z + m[14];
		if (cz < -1.0f || cz > 1.0f) {
			return;         /* clipped by the near/far planes */
		}
		cx[v] = m[0] * x + m[4] * y + m[8] * z + m[12];
		cy[v] = m[1] * x + m[5] * y + m[9] * z + m[13];
		minx = cx[v] < minx ? cx[v] : minx;
		maxx = cx[v] > maxx ? cx[v] : maxx;
		miny = cy[v] < miny ? cy[v] : miny;
		maxy = cy[v] > maxy ? cy[v] : maxy;
	}
	/* every vertex on a corner: corner id bit 0 = right, bit 1 = top */
	const float eps = 1e-4f;
	int id[6], seen = 0;
	for (GLsizei v = 0; v < count; v++) {
		bool l = __builtin_fabsf(cx[v] - minx) < eps, r = __builtin_fabsf(cx[v] - maxx) < eps;
		bool b = __builtin_fabsf(cy[v] - miny) < eps, t = __builtin_fabsf(cy[v] - maxy) < eps;
		if ((!l && !r) || (!b && !t)) {
			return;
		}
		id[v] = (r ? 1 : 0) | (t ? 2 : 0);
		seen |= 1 << id[v];
	}
	if (seen != 0xf) {
		return;
	}
	/* two triangles, each on 3 distinct corners, missing opposite corners (id ^ 3) */
	int miss[2];
	if (count == 4) {
		int all = (1 << id[0]) | (1 << id[1]) | (1 << id[2]) | (1 << id[3]);
		if (all != 0xf) {
			return;
		}
		miss[0] = id[3];
		miss[1] = mode == GL_TRIANGLE_STRIP ? id[0] : id[1];
	} else {
		for (int k = 0; k < 2; k++) {
			int s3 = (1 << id[3 * k]) | (1 << id[3 * k + 1]) | (1 << id[3 * k + 2]);
			if (__builtin_popcount(s3) != 3) {
				return;
			}
			miss[k] = __builtin_ctz(~s3 & 0xf);
		}
	}
	if ((miss[0] ^ miss[1]) != 3) {
		return;
	}
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[2] <= 0 || vp[3] <= 0) {
		return;
	}
	/* clipped to the viewport (and the clip volume) */
	if (minx < -1.0f) minx = -1.0f;
	if (maxx > 1.0f) maxx = 1.0f;
	if (miny < -1.0f) miny = -1.0f;
	if (maxy > 1.0f) maxy = 1.0f;
	sweet_cover.x0 = vp[0] + (minx + 1.0f) * 0.5f * vp[2];
	sweet_cover.x1 = vp[0] + (maxx + 1.0f) * 0.5f * vp[2];
	sweet_cover.y0 = vp[1] + (miny + 1.0f) * 0.5f * vp[3];
	sweet_cover.y1 = vp[1] + (maxy + 1.0f) * 0.5f * vp[3];
	sweet_cover.valid = 1;
}

void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)"""),
    ("""	bool as_set = sgl_auto_scissor(0, NULL, first, count);
	sgl_probe(mode, count, 0, NULL, first);
	glDrawArrays(mode, first, count);""", """	bool as_set = sgl_auto_scissor(0, NULL, first, count);
	sgl_probe(mode, count, 0, NULL, first);
	sgl_cover_note(mode, 0, NULL, first, count);
	glDrawArrays(mode, first, count);
	sweet_cover.valid = 0;"""),
    ("""	bool as_set = sgl_auto_scissor(type, indices, 0, count);
	sgl_probe(mode, count, type, indices, 0);
	glDrawElements(mode, count, type, indices);""", """	bool as_set = sgl_auto_scissor(type, indices, 0, count);
	sgl_probe(mode, count, type, indices, 0);
	sgl_cover_note(mode, type, indices, 0, count);
	glDrawElements(mode, count, type, indices);
	sweet_cover.valid = 0;"""),
])


# Round 118: no CPU waits for the GPU in GL. Round 117's wait log: every
# long block of backboardd's render thread (44 of 44 syncobj waits, 0.1-0.75 s
# per 10 s, 7-31 queued jobs each) is CoreAnimation's own glFinish
# (st_glFinish from one QuartzCore call site in its run loop); sgl_Flush
# (glFlush) then found the queue empty. The kernel already waits for the GPU
# wherever a frame leaves the GPU: the panel copy of a presented surface
# (sweet_mali_wait_seq) and IOSurface CPU locks of imported surfaces; GPU
# readers share the one in-order job queue. So glFinish and glFlush only
# hand the batch to the queue and return. Round 51 went back to waiting
# because failed jobs returned: those were the 1056x1068 tile-count bug
# (mesa-fixup.py, round 117). SWEETGL_GLFINISH=1 / SWEETGL_FINISH=1: wait.
edit('gen-dispatch.py', [
    ("""'glReadPixels', 'glBlitFramebufferEXT')}""",
     """'glReadPixels', 'glBlitFramebufferEXT', 'glFinish')}"""),
])
edit('eagl.h', [
    ("""void sgl_Flush(void *rctx);""",
     """void sgl_Flush(void *rctx);
void sgl_Finish(void *rctx);"""),
])
edit('eagl.c', [
    ("""		finish = !(e != NULL && e[0] == '0');      /* round 51: glFlush did not raise the frame rate (the kernel present waits) and brought back failed jobs: wait again; SWEETGL_FINISH=0 flushes */""",
     """		finish = e != NULL && e[0] == '1';         /* round 118: flush (see adapt.py); SWEETGL_FINISH=1 waits */"""),
    ("""void
sgl_FinishObjectAPPLE(void *rctx, GLenum object, GLint name)""",
     """/* round 118: CoreAnimation's glFinish hands the batch to the GPU queue (see adapt.py) */
void
sgl_Finish(void *rctx)
{
	SGL_CUR(rctx);
	pend_clear_apply();
	static int wait = -1;
	if (wait < 0) {
		const char *e = getenv("SWEETGL_GLFINISH");
		wait = e != NULL && e[0] == '1';
		sweet_drm_log("sweetgl: glFinish %s", wait ? "waits for the GPU (SWEETGL_GLFINISH=1)" : "flushes (round 118)");
	}
	if (wait) {
		glFinish();
	} else {
		glFlush();
	}
}

void
sgl_FinishObjectAPPLE(void *rctx, GLenum object, GLint name)"""),
    # round 99-103 backdrop probes (glReadPixels of render targets: GPU syncs
    # on the render thread, 4-10 per 10 s in round 117): SWEETGL_BDPROBE=1 on
    ("""	if (seen[i].n >= 3 || (seen[i].n > 0 && ts.tv_sec - seen[i].last < 5) || bd_budget <= 0) {""",
     """	static int probe = -1;
	if (probe < 0) {
		const char *e = getenv("SWEETGL_BDPROBE");
		probe = e != NULL && e[0] == '1';
	}
	if (!probe || seen[i].n >= 3 || (seen[i].n > 0 && ts.tv_sec - seen[i].last < 5) || bd_budget <= 0) {"""),
])


# Round 119: CoreAnimation's per-frame GPU waits were not glFinish (slot 89,
# round 118's wrapper never ran) but glFinishObjectAPPLE(GL_TEXTURE, name)
# (slot 470; QuartzCore loops over a texture's names, else locks the
# IOSurface), which sailfish implements as a whole glFinish: 14-27 waits of
# up to 80 ms per 10 s, 7-31 queued jobs each. Here they only submit: Mesa
# orders GL use of the texture itself (uploads wait or shadow, deletes keep
# the bo until the GPU is done), CPU access to an IOSurface waits for the
# GPU in the kernel lock (gpuImported, round 60), and the job queue runs in
# order. TestObjectAPPLE likewise. SWEETGL_OBJWAIT=1: wait as before.
edit('eagl.c', [
    ("""sgl_FinishObjectAPPLE(void *rctx, GLenum object, GLint name)
{
	(void)object;
	(void)name;
	SGL_CUR(rctx);
	pend_clear_apply();
	glFinish();""", """sgl_FinishObjectAPPLE(void *rctx, GLenum object, GLint name)
{
	SGL_CUR(rctx);
	pend_clear_apply();
	if (sgl_objwait()) {
		glFinish();
	} else {
		glFlush();
	}
	sgl_obj_note(0, object, (GLuint)name);"""),
    ("""sgl_TestObjectAPPLE(void *rctx, GLenum object, GLuint name)
{
	(void)object;
	(void)name;
	SGL_CUR(rctx);
	glFinish();
	return GL_TRUE;""", """sgl_TestObjectAPPLE(void *rctx, GLenum object, GLuint name)
{
	SGL_CUR(rctx);
	if (sgl_objwait()) {
		glFinish();
	} else {
		glFlush();
	}
	sgl_obj_note(1, object, name);
	return GL_TRUE;"""),
    ("""/* round 118: CoreAnimation's glFinish hands the batch to the GPU queue (see adapt.py) */""",
     """/* round 119: glFinishObjectAPPLE / glTestObjectAPPLE submit only (see adapt.py) */
static int
sgl_objwait(void)
{
	static int wait = -1;
	if (wait < 0) {
		const char *e = getenv("SWEETGL_OBJWAIT");
		wait = e != NULL && e[0] == '1';
		sweet_drm_log("sweetgl: glFinishObjectAPPLE/glTestObjectAPPLE %s", wait ? "wait for the GPU (SWEETGL_OBJWAIT=1)" :
		    "submit only (round 119)");
	}
	return wait;
}

/* calls per 10 s: "sweetgl: OBJ finish n (texture n, other n, names n..n), test n" */
static void
sgl_obj_note(int test, GLenum object, GLuint name)
{
	static uint64_t t0;
	static uint32_t fin, fin_tex, test_n, lo = ~0u, hi;
	static mach_timebase_info_data_t tb;
	if (tb.denom == 0) {
		mach_timebase_info(&tb);
	}
	uint64_t now = mach_absolute_time();
	if (t0 == 0) {
		t0 = now;
	}
	if (test) {
		test_n++;
	} else {
		fin++;
		fin_tex += object == GL_TEXTURE;
	}
	lo = name < lo ? name : lo;
	hi = name > hi ? name : hi;
	if ((now - t0) * tb.numer / tb.denom >= 10000000000ull) {
		sweet_drm_log("sweetgl: OBJ /10 s: finish %u (texture %u, other %u), test %u, names %u..%u", fin, fin_tex,
		    fin - fin_tex, test_n, lo, hi);
		t0 = now;
		fin = fin_tex = test_n = hi = 0;
		lo = ~0u;
	}
}

/* round 118: CoreAnimation's glFinish hands the batch to the GPU queue (see adapt.py) */"""),
])


# Round 124 (speed): GPU time of single draws on the screen. Round 123:
# the first screen pass of a swipe frame (no preload, ~14 draws, ended by a
# 184x184 backdrop capture) costs ~28 ms of GPU, about half a swipe frame,
# while a preloaded pass with ~55 draws costs ~9.5 ms. A few times per run
# (from 112 s after boot, every 6 s, 8 sessions of up to 70 screen draws or
# 400 ms) each draw into the 1080x1920 target is followed by a flush, so
# it gets its own fragment job; sweet_draw_tag marks that job's pass and
# sweet_drm_pan.c logs its GPU time ("sweetgl: DRAWGPU"). The image is the
# same; those frames are slower. "sweetgl: DRAWPROF" describes each draw.
# SWEETGL_DRAWPROF=0: off. Round 125: a session starts at a screen draw
# and then profiles every target (140 draws or 600 ms); each draw also gets
# its compiled fragment shader's Midgard stats, and each program's fragment
# source is logged once ("sweetgl: FSRC").
edit('eagl.c', [
    ("""/* round 113: the draw's window rectangle when it is one quad with no hole (else valid = 0) */
static void
sgl_cover_note(""", """/* round 124: per-draw GPU time on the screen target */
static struct { int on; int session, left; double next, until; int idx, prog, ndumped; char desc[320]; uint8_t dumped[PROG_MAX]; } dp = {-1};

static double
dp_now(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (double)ts.tv_sec + ts.tv_nsec * 1e-9;
}

/* the draw's window bounding box from client-memory positions (false: unknown) */
static bool
dp_bbox(GLenum itype, const void *indices, GLint first, GLsizei count, GLint box[4])
{
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	if (prog <= 0 || prog >= PROG_MAX || count <= 0 || count > 4096) {
		return false;
	}
	if (as_posloc[prog] == 0) {
		GLint pl = glGetAttribLocation(prog, "vertex_position"), ml = glGetUniformLocation(prog, "vertex_matrix");
		as_posloc[prog] = pl >= 0 && ml >= 0 ? pl + 1 : -1;
		as_matloc[prog] = ml >= 0 ? ml + 1 : -1;
	}
	if (as_posloc[prog] < 0) {
		return false;
	}
	GLint loc = as_posloc[prog] - 1, on = 0, size = 0, type = 0, stride = 0, buf = 0, ebuf = 0;
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
	if (indices != NULL) {
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	}
	if (!on || buf != 0 || ebuf != 0 || type != GL_FLOAT || size < 2 || size > 4) {
		return false;
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
	void *ptr = NULL;
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
	if (ptr == NULL) {
		return false;
	}
	GLfloat m[16];
	glGetUniformfv(prog, as_matloc[prog] - 1, m);
	size_t st = (size_t)(stride ? stride : size * 4);
	float minx = 1e30f, miny = 1e30f, maxx = -1e30f, maxy = -1e30f;
	for (GLsizei v = 0; v < count; v++) {
		GLint idx = first + v;
		if (indices != NULL) {
			idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			      itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : (GLint)((const GLuint *)indices)[v];
		}
		const float *e = (const float *)(const void *)((const uint8_t *)ptr + (size_t)idx * st);
		float x = e[0], y = e[1], z = size > 2 ? e[2] : 0.0f, w = size > 3 ? e[3] : 1.0f;
		float cw = m[3] * x + m[7] * y + m[11] * z + m[15] * w;
		if (cw <= 0.0f) {
			return false;
		}
		float cx = (m[0] * x + m[4] * y + m[8] * z + m[12] * w) / cw;
		float cy = (m[1] * x + m[5] * y + m[9] * z + m[13] * w) / cw;
		minx = cx < minx ? cx : minx;
		maxx = cx > maxx ? cx : maxx;
		miny = cy < miny ? cy : miny;
		maxy = cy > maxy ? cy : maxy;
	}
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	minx = minx < -1.0f ? -1.0f : minx > 1.0f ? 1.0f : minx;
	maxx = maxx < -1.0f ? -1.0f : maxx > 1.0f ? 1.0f : maxx;
	miny = miny < -1.0f ? -1.0f : miny > 1.0f ? 1.0f : miny;
	maxy = maxy < -1.0f ? -1.0f : maxy > 1.0f ? 1.0f : maxy;
	box[0] = vp[0] + (GLint)((minx + 1.0f) * 0.5f * vp[2]);
	box[1] = vp[1] + (GLint)((miny + 1.0f) * 0.5f * vp[3]);
	box[2] = (GLint)((maxx - minx) * 0.5f * vp[2] + 0.5f);
	box[3] = (GLint)((maxy - miny) * 0.5f * vp[3] + 0.5f);
	return true;
}

/* before a draw: is it profiled? (describes it in dp.desc) */
static bool
dp_pre(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if (dp.on < 0) {
		const char *e = getenv("SWEETGL_DRAWPROF");
		dp.on = !(e != NULL && e[0] == '0');
		dp.next = 112.0;
	}
	if (!dp.on) {
		return false;
	}
	double t = dp_now();
	if (dp.left <= 0) {
		/* round 125: a session starts at a screen draw, then takes every target */
		GLint vp[4] = {0};
		glGetIntegerv(GL_VIEWPORT, vp);
		if (vp[2] != 1080 || vp[3] != 1920 || dp.session >= 8 || t < dp.next) {
			return false;
		}
		dp.session++;
		dp.left = 140;
		dp.idx = 0;
		dp.until = t + 0.6;
		dp.next = t + 6.0;
		sweet_drm_log("sweetgl: DRAWPROF session %d at %.1f s", dp.session, t);
	}
	if (t > dp.until) {
		dp.left = 0;
		return false;
	}
	dp.left--;
	dp.idx++;
	GLint prog = 0, sr = 0, dr = 0, sa = 0, da = 0, eq = 0, box[4] = {0, 0, 0, 0};
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	GLboolean bl = glIsEnabled(GL_BLEND);
	glGetIntegerv(GL_BLEND_SRC_RGB, &sr);
	glGetIntegerv(GL_BLEND_DST_RGB, &dr);
	glGetIntegerv(GL_BLEND_SRC_ALPHA, &sa);
	glGetIntegerv(GL_BLEND_DST_ALPHA, &da);
	glGetIntegerv(GL_BLEND_EQUATION_RGB, &eq);
	bool bb = dp_bbox(itype, indices, first, count, box);
	GLuint t0 = unit_held[0], t1 = unit_held[1];
	GLint dvp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, dvp);
	dp.prog = prog;
	snprintf(dp.desc, sizeof(dp.desc),
	    "vp %dx%d prog %d mode %u n %d blend %u eq 0x%x rgb 0x%x/0x%x a 0x%x/0x%x box %s%d,%d %dx%d tex0 %u %c %ux%u s%u tex1 %u %c %ux%u",
	    dvp[2], dvp[3], prog, mode, count, bl, eq, sr, dr, sa, da, bb ? "" : "? ", box[0], box[1], box[2], box[3],
	    t0, t0 < 8192 && tex_src[t0].kind ? tex_src[t0].kind : '-', t0 < 8192 ? tex_src[t0].w : 0,
	    t0 < 8192 ? tex_src[t0].h : 0, t0 < 8192 ? tex_src[t0].surf : 0,
	    t1, t1 < 8192 && tex_src[t1].kind ? tex_src[t1].kind : '-', t1 < 8192 ? tex_src[t1].w : 0,
	    t1 < 8192 ? tex_src[t1].h : 0);
	memset(&sweet_draw_fs, 0, sizeof(sweet_draw_fs));
	sweet_draw_fs.want = 1;
	return true;
}

/* round 125: a profiled program's fragment shader source, once, a line per log line */
static void
dp_dump_source(GLint prog)
{
	if (prog <= 0 || prog >= PROG_MAX || dp.dumped[prog] || dp.ndumped >= 64) {
		return;
	}
	dp.dumped[prog] = 1;
	dp.ndumped++;
	GLuint sh[4] = {0};
	GLsizei n = 0;
	glGetAttachedShaders((GLuint)prog, 4, &n, sh);
	for (GLsizei k = 0; k < n; k++) {
		GLint type = 0, len = 0;
		glGetShaderiv(sh[k], GL_SHADER_TYPE, &type);
		if (type != GL_FRAGMENT_SHADER) {
			continue;
		}
		glGetShaderiv(sh[k], GL_SHADER_SOURCE_LENGTH, &len);
		char *src = len > 0 ? malloc((size_t)len + 1) : NULL;
		if (src == NULL) {
			continue;
		}
		glGetShaderSource(sh[k], len + 1, NULL, src);
		sweet_drm_log("sweetgl: FSRC %d begin (%d bytes)", prog, len);
		for (char *l = src; *l != 0;) {
			char *e = strchr(l, '\\n');
			size_t ln = e != NULL ? (size_t)(e - l) : strlen(l);
			if (ln > 0) {
				sweet_drm_log("sweetgl: FSRC %d | %.*s", prog, (int)(ln > 220 ? 220 : ln), l);
			}
			l += ln + (e != NULL ? 1 : 0);
		}
		sweet_drm_log("sweetgl: FSRC %d end", prog);
		free(src);
	}
}

/* after a profiled draw: its own fragment job */
static void
dp_post(bool on)
{
	if (!on) {
		return;
	}
	sweet_draw_fs.want = 0;
	char fsd[120] = "";
	if (sweet_draw_fs.valid) {
		snprintf(fsd, sizeof(fsd), " | fs inst %u bund %u qw %u reg %u thr %u loop %u spill %u/%u tls %u%s%s%s%s",
		    sweet_draw_fs.inst, sweet_draw_fs.bundles, sweet_draw_fs.quadwords, sweet_draw_fs.regs,
		    sweet_draw_fs.threads, sweet_draw_fs.loops, sweet_draw_fs.spills, sweet_draw_fs.fills,
		    sweet_draw_fs.tls, sweet_draw_fs.fbread ? " fbread" : "", sweet_draw_fs.discard ? " discard" : "",
		    sweet_draw_fs.early_z ? " earlyz" : "", sweet_draw_fs.blendsh ? " blendsh" : "");
	}
	sweet_draw_tag = ((uint32_t)dp.session << 12) | (uint32_t)dp.idx;
	glFlush();
	sweet_draw_tag = 0;
	sweet_drm_log("sweetgl: DRAWPROF %d#%d: %s%s", dp.session, dp.idx, dp.desc, fsd);
	dp_dump_source(dp.prog);
}

/* round 113: the draw's window rectangle when it is one quad with no hole (else valid = 0) */
static void
sgl_cover_note("""),
    ("""	sgl_cover_note(mode, 0, NULL, first, count);
	glDrawArrays(mode, first, count);
	sweet_cover.valid = 0;""", """	sgl_cover_note(mode, 0, NULL, first, count);
	bool dp_on = dp_pre(mode, 0, NULL, first, count);
	glDrawArrays(mode, first, count);
	sweet_cover.valid = 0;
	dp_post(dp_on);"""),
    ("""	sgl_cover_note(mode, type, indices, 0, count);
	glDrawElements(mode, count, type, indices);
	sweet_cover.valid = 0;""", """	sgl_cover_note(mode, type, indices, 0, count);
	bool dp_on = dp_pre(mode, type, indices, 0, count);
	glDrawElements(mode, count, type, indices);
	sweet_cover.valid = 0;
	dp_post(dp_on);"""),
])


# Round 128 (speed): a cached image of the static start of the screen frame.
# Round 125: every home-screen swipe frame redraws the wallpaper: four
# opaque fills, the gradient (prog 15), the noise over it (38) and big
# GPU-shadow layers (5, 30), ~13-15 ms of the ~28 ms first screen pass,
# the same in every frame. A "run" starts at an opaque draw over the whole
# 1080x1920 viewport (no blend, discard or framebuffer read) and goes on,
# across draws to other framebuffers, while the draws on its framebuffer can
# be fingerprinted: program (and its link count), every uniform value,
# sampled textures (id, kind and content: uploads by an upload counter, GPU
# shadows by surface seed, small IOSurface imports by their bytes; never a
# render target or a copy target) with their filters, client vertex data and
# indices, blend/mask/viewport/scissor/cull state. When a run keeps the
# fingerprints of the last frame's run for 3 draws or more, the framebuffer
# is copied into a texture where the two first differ (at most twice a
# second). A later run whose first draws have exactly the cached
# fingerprints gets one opaque full-screen draw of the copy right after
# them; round 127 then turns the run's draws into NULL jobs, so the GPU
# draws the copy instead of them. The draws are still issued (same CPU
# path), so anything that differs is simply drawn. One GL context only.
# SWEETGL_PFX=0: off. "sweetgl: PFX" every 10 s: runs, captures, replays.
edit('eagl.c', [
    ("""#include <IOSurface/IOSurfaceRef.h>""",
     """#include <IOSurface/IOSurfaceRef.h>
static void pfx_fb_change(int fb, int how);     /* round 127 (adapt.py) */"""),
    ("""#define UNITS 16
static GLuint unit_2d[UNITS], unit_rect[UNITS], unit_held[UNITS];""",
     """#define UNITS 16
static GLuint unit_2d[UNITS], unit_rect[UNITS], unit_held[UNITS];
/* round 128: texture content versions, textures filled by copies or never filled, small IOSurface imports, links */
static uint32_t pf_tver[8192];
static uint8_t pf_tbad[8192];
static IOSurfaceRef pf_surf[8192];
static uint32_t pf_pver[4096];"""),
    ("""		copy_forget(textures[i]);""",
     """		copy_forget(textures[i]);
		if (textures[i] < 8192) {
			pf_tver[textures[i]]++;
			pf_tbad[textures[i]] = 0;
			if (pf_surf[textures[i]] != NULL) {
				CFRelease(pf_surf[textures[i]]);
				pf_surf[textures[i]] = NULL;
			}
		}"""),
    ("""	if (tex <= 0 || tex >= 8192) {
		return;
	}
	tex_src[tex].surf = surf;""", """	if (tex <= 0 || tex >= 8192) {
		return;
	}
	if (pf_surf[tex] != NULL) {
		CFRelease(pf_surf[tex]);
		pf_surf[tex] = NULL;
	}
	pf_tver[tex]++;
	if (kind != 't') {
		pf_tbad[tex] = 0;       /* an upload sets it itself */
	}
	tex_src[tex].surf = surf;"""),
    ("""		sgl_tex_note(ntex, 's', IOSurfaceGetID(s), fourcc, w, h, IOSurfaceGetBaseAddressOfPlane(s, plane), pitch,
		    IOSurfaceGetBytesPerElementOfPlane(s, plane));""",
     """		sgl_tex_note(ntex, 's', IOSurfaceGetID(s), fourcc, w, h, IOSurfaceGetBaseAddressOfPlane(s, plane), pitch,
		    IOSurfaceGetBytesPerElementOfPlane(s, plane));
		if (ntex > 0 && ntex < 8192 && plane == 0 && IOSurfaceGetPlaneCount(s) <= 1) {
			CFRetain(s);
			pf_surf[ntex] = s;
		}"""),
    ("""	sgl_tex_note(bt, 'h', id, IOSurfaceGetPixelFormat(s), w, h, base, pitch, bpe);""",
     """	sgl_tex_note(bt, 'h', id, IOSurfaceGetPixelFormat(s), w, h, base, pitch, bpe);
	if (bt > 0 && bt < 8192) {
		pf_tver[bt] = sh->seed * 2654435761u ^ id;      /* round 128: the shadow's content */
	}"""),
    ("""	glTexSubImage2D(target, level, x, y, width, height, format, type, pixels);
	SGL_POST(307);""", """	glTexSubImage2D(target, level, x, y, width, height, format, type, pixels);
	{
		GLint bt = 0;
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &bt);
		if (bt > 0 && bt < 8192) {
			pf_tver[bt]++;
			pf_tbad[bt] = 0;
		}
	}
	SGL_POST(307);"""),
    ("""	glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
	if (level == 0) {""", """	glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
	{
		GLint bt = 0;
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &bt);
		if (bt > 0 && bt < 8192) {
			pf_tver[bt]++;
			pf_tbad[bt] = pixels == NULL;   /* storage only: filled by copies or rendering */
		}
	}
	if (level == 0) {"""),
    ("""		sgl_bd_copy("copy", dt, x, y, width, height, 0);""",
     """		sgl_bd_copy("copy", dt, x, y, width, height, 0);
		if (dt > 0 && dt < 8192) {
			pf_tver[dt]++;
			pf_tbad[dt] = 1;
		}"""),
    ("""	glLinkProgram(H(program));""",
     """	glLinkProgram(H(program));
	if (H(program) < 4096) {
		pf_pver[H(program)]++;
	}"""),
    ("""void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{""", """/* round 128: cached image of the static start of the screen frame */
#define PFX_MAX 40
#define PFX_MIN 3
#define PFX_HIST 4
#define PFX_NA 16
#define PFX_NU 48
struct pfx_pinfo {
	uint32_t ver;
	int why, why_a;         /* round 128: eagl.c line (and a value) of the check that refused it */
	int8_t ok;              /* 1: a run may start with it (no discard, no framebuffer read) */
	int8_t bad;             /* cannot be fingerprinted */
	uint8_t na, nu;
	struct { GLint loc; GLenum ty; GLint sz; } a[PFX_NA], u[PFX_NU];
};
static struct pfx_pinfo *pfx_pi[PROG_MAX];
static struct {
	int on, active, track, match, slot, replayed, n, hnext, qn, qvalid;
	void *ctx;
	GLint fbo;
	GLuint tex, cfb, prog;
	uint64_t cur[PFX_MAX], q[PFX_MAX], hist[PFX_HIST][PFX_MAX];
	int hn[PFX_HIST];
	double last_capture, next_log;
	unsigned runs, captures, replays, hidden, broken, told, nwhy;
	uint32_t whyseen[64];
} pfx = {.on = -1};

/* round 128: why a draw could not start or continue a run: eagl.c line of the check, three values */
static int pfx_why[4];

static int
pfx_no(int line, int a, int b, int c)
{
	pfx_why[0] = line;
	pfx_why[1] = a;
	pfx_why[2] = b;
	pfx_why[3] = c;
	return 0;
}
#define PFX_NO() pfx_no(__LINE__, 0, 0, 0)

/* depth or stencil testing that can change what is drawn (enabled with such a buffer attached) */
static bool
pfx_zs_on(void)
{
	GLint t = GL_NONE;
	if (glIsEnabled(GL_DEPTH_TEST)) {
		glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_DEPTH_ATTACHMENT,
		    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &t);
		if (t != GL_NONE) {
			return true;
		}
	}
	t = GL_NONE;
	if (glIsEnabled(GL_STENCIL_TEST)) {
		glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_STENCIL_ATTACHMENT,
		    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &t);
		if (t != GL_NONE) {
			return true;
		}
	}
	return false;
}

static uint64_t
pfx_hash(uint64_t h, const void *p, size_t n)
{
	const uint8_t *b = p;
	for (size_t i = 0; i < n; i++) {
		h ^= b[i];
		h *= 1099511628211ull;
	}
	return h;
}
#define PFX_H(h, v) ((h) = pfx_hash((h), &(v), sizeof(v)))

/* the program's attributes and uniforms, and whether a run may start with it (kept per link) */
static struct pfx_pinfo *
pfx_info(GLint prog)
{
	if (prog <= 0 || prog >= PROG_MAX) {
		return NULL;
	}
	uint32_t ver = prog < 4096 ? pf_pver[prog] : 0;
	struct pfx_pinfo *pi = pfx_pi[prog];
	if (pi != NULL && pi->ver == ver) {
		return pi;
	}
	if (pi == NULL) {
		pi = calloc(1, sizeof(*pi));
		if (pi == NULL) {
			return NULL;
		}
		pfx_pi[prog] = pi;
	}
	memset(pi, 0, sizeof(*pi));
	pi->ver = ver;
	pi->ok = 2;
	GLint na = 0, nu = 0;
	glGetProgramiv((GLuint)prog, GL_ACTIVE_ATTRIBUTES, &na);
	glGetProgramiv((GLuint)prog, GL_ACTIVE_UNIFORMS, &nu);
	if (na > PFX_NA || nu > PFX_NU) {
		pi->why = __LINE__;
		pi->why_a = na * 1000 + nu;
		pi->bad = 1;
		return pi;
	}
	for (GLint i = 0; i < na; i++) {
		char name[96];
		GLsizei len = 0;
		GLint sz = 0;
		GLenum ty = 0;
		glGetActiveAttrib((GLuint)prog, (GLuint)i, sizeof(name), &len, &sz, &ty, name);
		if (len > 3 && strncmp(name, "gl_", 3) == 0) {
			continue;
		}
		if (len <= 0 || len >= (GLsizei)sizeof(name) - 1 || sz != 1 ||
		    (ty != GL_FLOAT && ty != GL_FLOAT_VEC2 && ty != GL_FLOAT_VEC3 && ty != GL_FLOAT_VEC4)) {
			pi->why = __LINE__;
			pi->why_a = (int)ty;
			pi->bad = 1;
			return pi;
		}
		GLint loc = glGetAttribLocation((GLuint)prog, name);
		if (loc >= 0) {
			pi->a[pi->na].loc = loc;
			pi->a[pi->na].ty = ty;
			pi->a[pi->na].sz = sz;
			pi->na++;
		}
	}
	for (GLint i = 0; i < nu; i++) {
		char name[96];
		GLsizei len = 0;
		GLint sz = 0;
		GLenum ty = 0;
		glGetActiveUniform((GLuint)prog, (GLuint)i, sizeof(name), &len, &sz, &ty, name);
		if (len > 3 && strncmp(name, "gl_", 3) == 0) {
			continue;
		}
		bool known = ty == GL_FLOAT || ty == GL_FLOAT_VEC2 || ty == GL_FLOAT_VEC3 || ty == GL_FLOAT_VEC4 ||
		    ty == GL_INT || ty == GL_INT_VEC2 || ty == GL_INT_VEC3 || ty == GL_INT_VEC4 || ty == GL_BOOL ||
		    ty == GL_BOOL_VEC2 || ty == GL_BOOL_VEC3 || ty == GL_BOOL_VEC4 || ty == GL_FLOAT_MAT2 ||
		    ty == GL_FLOAT_MAT3 || ty == GL_FLOAT_MAT4 || ty == GL_SAMPLER_2D;
		if (len <= 0 || len >= (GLsizei)sizeof(name) - 1 || sz < 1 || sz > 32 || !known) {
			pi->why = __LINE__;
			pi->why_a = (int)ty * 100 + (sz > 99 ? 99 : sz);
			pi->bad = 1;
			return pi;
		}
		GLint loc = glGetUniformLocation((GLuint)prog, name);
		if (loc >= 0) {
			pi->u[pi->nu].loc = loc;
			pi->u[pi->nu].ty = ty;
			pi->u[pi->nu].sz = sz;
			pi->nu++;
		}
	}
	GLuint sh[4] = {0};
	GLsizei n = 0;
	int8_t ok = 1;
	glGetAttachedShaders((GLuint)prog, 4, &n, sh);
	for (GLsizei k = 0; k < n && ok == 1; k++) {
		GLint type = 0, len = 0;
		glGetShaderiv(sh[k], GL_SHADER_TYPE, &type);
		if (type != GL_FRAGMENT_SHADER) {
			continue;
		}
		glGetShaderiv(sh[k], GL_SHADER_SOURCE_LENGTH, &len);
		char *src = len > 0 ? malloc((size_t)len + 1) : NULL;
		if (src == NULL) {
			pi->why = __LINE__;
			ok = 2;
			break;
		}
		src[0] = 0;
		glGetShaderSource(sh[k], len + 1, NULL, src);
		if (strstr(src, "discard") != NULL || strstr(src, "gl_LastFragData") != NULL ||
		    strstr(src, "sgl_fb") != NULL || strstr(src, "framebuffer_fetch") != NULL) {
			pi->why = __LINE__;
			ok = 2;
		}
		free(src);
	}
	pi->ok = n > 0 ? ok : 2;
	if (n <= 0) {
		pi->why = __LINE__;
	}
	return pi;
}

/* an opaque draw over the whole 1080x1920 viewport: what was drawn before it no longer shows */
static bool
pfx_cover(GLenum mode, GLint prog)
{
	if (!sweet_cover.valid || (mode != GL_TRIANGLES && mode != GL_TRIANGLE_STRIP && mode != GL_TRIANGLE_FAN)) {
		return pfx_no(__LINE__, (int)mode, 0, 0);
	}
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[0] != 0 || vp[1] != 0 || vp[2] != 1080 || vp[3] != 1920) {
		return pfx_no(__LINE__, vp[0] * 10000 + vp[1], vp[2], vp[3]);
	}
	if (sweet_cover.x0 > 0.25f || sweet_cover.y0 > 0.25f || sweet_cover.x1 < 1079.75f || sweet_cover.y1 < 1919.75f) {
		return pfx_no(__LINE__, (int)sweet_cover.x0 * 10000 + (int)sweet_cover.y0, (int)sweet_cover.x1,
		    (int)sweet_cover.y1);
	}
	if (glIsEnabled(GL_BLEND)) {
		return PFX_NO();
	}
	if (pfx_zs_on()) {
		return PFX_NO();
	}
	if (glIsEnabled(GL_CULL_FACE) || glIsEnabled(GL_SAMPLE_ALPHA_TO_COVERAGE) || glIsEnabled(GL_SAMPLE_COVERAGE)) {
		return pfx_no(__LINE__, glIsEnabled(GL_CULL_FACE), glIsEnabled(GL_SAMPLE_ALPHA_TO_COVERAGE),
		    glIsEnabled(GL_SAMPLE_COVERAGE));
	}
	if (glIsEnabled(GL_SCISSOR_TEST)) {
		GLint sc[4] = {0};
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		if (sc[0] > 0 || sc[1] > 0 || sc[0] + sc[2] < 1080 || sc[1] + sc[3] < 1920) {
			return pfx_no(__LINE__, sc[0] * 10000 + sc[1], sc[2], sc[3]);
		}
	}
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	if (!(cm[0] && cm[1] && cm[2] && cm[3])) {
		return pfx_no(__LINE__, cm[0] * 1000 + cm[1] * 100 + cm[2] * 10 + cm[3], 0, 0);
	}
	struct pfx_pinfo *pi = pfx_info(prog);
	if (pi == NULL || pi->bad || pi->ok != 1) {
		return pfx_no(pi != NULL ? pi->why : __LINE__, pi != NULL ? pi->why_a : 0, pi != NULL ? pi->bad : -1,
		    pi != NULL ? pi->ok : -1);
	}
	return true;
}

/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */
static bool
pfx_tex(uint64_t *h, GLint unit)
{
	if (unit < 0 || unit >= UNITS) {
		return pfx_no(__LINE__, unit, 0, 0);
	}
	GLuint t = unit_held[unit];
	if (t == 0) {
		PFX_H(*h, t);
		return true;
	}
	if (t >= 8192 || t >= TEXSZ_MAX || tex_rt[t] || pf_tbad[t]) {
		return pfx_no(__LINE__, (int)t, t < TEXSZ_MAX ? tex_rt[t] : -1, t < 8192 ? pf_tbad[t] : -1);
	}
	char kind = tex_src[t].kind;
	uint64_t ver = 0;
	if (kind == 't' || kind == 'h') {
		ver = pf_tver[t];
	} else if (kind == 's') {
		IOSurfaceRef s = pf_surf[t];
		const void *base = s != NULL ? IOSurfaceGetBaseAddress(s) : NULL;
		size_t bytes = s != NULL ? IOSurfaceGetBytesPerRow(s) * IOSurfaceGetHeight(s) : 0;
		if (base == NULL || bytes == 0 || bytes > 16384) {
			return pfx_no(__LINE__, (int)t, s != NULL, (int)bytes);
		}
		ver = pfx_hash(IOSurfaceGetSeed(s), base, bytes);
	} else {
		return pfx_no(__LINE__, (int)t, kind, 0);
	}
	GLint active = GL_TEXTURE0, bound = 0, par[8] = {0, 0, 0, 0, 0, 0, 0, 0};
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	if (active != (GLint)(GL_TEXTURE0 + (GLenum)unit)) {
		glActiveTexture(GL_TEXTURE0 + (GLenum)unit);
	}
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
	if ((GLuint)bound == t) {
		static const GLenum pn[8] = {GL_TEXTURE_MIN_FILTER, GL_TEXTURE_MAG_FILTER, GL_TEXTURE_WRAP_S,
		    GL_TEXTURE_WRAP_T, 0x8E42, 0x8E43, 0x8E44, 0x8E45};      /* GL_TEXTURE_SWIZZLE_R..A */
		for (int i = 0; i < 8; i++) {
			glGetTexParameteriv(GL_TEXTURE_2D, pn[i], &par[i]);
		}
	}
	if (active != (GLint)(GL_TEXTURE0 + (GLenum)unit)) {
		glActiveTexture((GLenum)active);
	}
	if ((GLuint)bound != t) {
		return pfx_no(__LINE__, (int)t, bound, unit);
	}
	uint32_t surf = tex_src[t].surf;
	uint16_t w = tex_src[t].w, hh = tex_src[t].h;
	PFX_H(*h, t);
	PFX_H(*h, kind);
	PFX_H(*h, ver);
	PFX_H(*h, surf);
	PFX_H(*h, w);
	PFX_H(*h, hh);
	*h = pfx_hash(*h, par, sizeof(par));
	return true;
}

static size_t
pfx_type_size(GLint type)
{
	switch (type) {
	case GL_FLOAT: case GL_FIXED: case GL_INT: case GL_UNSIGNED_INT:
		return 4;
	case GL_SHORT: case GL_UNSIGNED_SHORT: case 0x8D61:     /* GL_HALF_FLOAT_OES */
		return 2;
	case GL_BYTE: case GL_UNSIGNED_BYTE:
		return 1;
	default:
		return 0;
	}
}

/* the draw's fingerprint (0: it cannot be fingerprinted) */
static uint64_t
pfx_sig(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count, GLint prog)
{
	struct pfx_pinfo *pi = pfx_info(prog);
	if (pi == NULL || pi->bad) {
		return pfx_no(pi != NULL ? pi->why : __LINE__, pi != NULL ? pi->why_a : 0, 0, 0);
	}
	if (count <= 0 || count > 4096 || (mode != GL_TRIANGLES && mode != GL_TRIANGLE_STRIP && mode != GL_TRIANGLE_FAN)) {
		return pfx_no(__LINE__, (int)mode, count, 0);
	}
	uint64_t h = 1469598103934665603ull;
	uint32_t ver = pi->ver;
	PFX_H(h, mode);
	PFX_H(h, itype);
	PFX_H(h, first);
	PFX_H(h, count);
	PFX_H(h, prog);
	PFX_H(h, ver);
	GLint lo = first, hi = first + count - 1;
	if (itype != 0) {
		GLint ebuf = 0;
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
		size_t isz = pfx_type_size((GLint)itype);
		if (ebuf != 0 || indices == NULL || isz == 0 || itype == GL_BYTE || itype == GL_SHORT) {
			return pfx_no(__LINE__, ebuf, indices != NULL, (int)itype);
		}
		h = pfx_hash(h, indices, isz * (size_t)count);
		lo = INT32_MAX;
		hi = -1;
		for (GLsizei v = 0; v < count; v++) {
			GLint idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			    itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : (GLint)((const GLuint *)indices)[v];
			lo = idx < lo ? idx : lo;
			hi = idx > hi ? idx : hi;
		}
	}
	if (lo < 0 || hi < lo || hi - lo > 4096) {
		return pfx_no(__LINE__, lo, hi, 0);
	}
	if (pfx_zs_on() || glIsEnabled(GL_SAMPLE_ALPHA_TO_COVERAGE) || glIsEnabled(GL_SAMPLE_COVERAGE) ||
	    glIsEnabled(GL_POLYGON_OFFSET_FILL)) {
		return PFX_NO();
	}
	for (int i = 0; i < pi->na; i++) {
		GLuint loc = (GLuint)pi->a[i].loc;
		PFX_H(h, loc);
		GLint on = 0;
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
		if (!on) {
			GLfloat cv[4] = {0};
			glGetVertexAttribfv(loc, GL_CURRENT_VERTEX_ATTRIB, cv);
			h = pfx_hash(h, cv, sizeof(cv));
			continue;
		}
		GLint buf = 0, size = 0, type = 0, norm = 0, stride = 0;
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_NORMALIZED, &norm);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
		void *ptr = NULL;
		glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
		size_t esz = pfx_type_size(type) * (size_t)size;
		if (buf != 0 || ptr == NULL || esz == 0) {
			return pfx_no(__LINE__, (int)loc, buf, type);
		}
		size_t st = stride ? (size_t)stride : esz;
		PFX_H(h, size);
		PFX_H(h, type);
		PFX_H(h, norm);
		PFX_H(h, stride);
		for (GLint v = lo; v <= hi; v++) {
			h = pfx_hash(h, (const uint8_t *)ptr + (size_t)v * st, esz);
		}
	}
	for (int i = 0; i < pi->nu; i++) {
		GLint loc = pi->u[i].loc;
		GLenum ty = pi->u[i].ty;
		PFX_H(h, loc);
		for (GLint k = 0; k < pi->u[i].sz; k++) {
			if (ty == GL_SAMPLER_2D) {
				GLint unit = -1;
				glGetUniformiv((GLuint)prog, loc + k, &unit);
				PFX_H(h, unit);
				if (!pfx_tex(&h, unit)) {
					return 0;               /* pfx_tex said why */
				}
			} else if (ty == GL_INT || ty == GL_INT_VEC2 || ty == GL_INT_VEC3 || ty == GL_INT_VEC4 ||
			    ty == GL_BOOL || ty == GL_BOOL_VEC2 || ty == GL_BOOL_VEC3 || ty == GL_BOOL_VEC4) {
				GLint iv[4] = {0, 0, 0, 0};
				glGetUniformiv((GLuint)prog, loc + k, iv);
				h = pfx_hash(h, iv, sizeof(iv));
			} else {
				GLfloat fv[16];
				memset(fv, 0, sizeof(fv));
				glGetUniformfv((GLuint)prog, loc + k, fv);
				h = pfx_hash(h, fv, sizeof(fv));
			}
		}
	}
	GLint st[16];
	memset(st, 0, sizeof(st));
	st[0] = glIsEnabled(GL_BLEND);
	glGetIntegerv(GL_BLEND_SRC_RGB, &st[1]);
	glGetIntegerv(GL_BLEND_DST_RGB, &st[2]);
	glGetIntegerv(GL_BLEND_SRC_ALPHA, &st[3]);
	glGetIntegerv(GL_BLEND_DST_ALPHA, &st[4]);
	glGetIntegerv(GL_BLEND_EQUATION_RGB, &st[5]);
	glGetIntegerv(GL_BLEND_EQUATION_ALPHA, &st[6]);
	glGetIntegerv(GL_VIEWPORT, &st[7]);
	st[11] = glIsEnabled(GL_SCISSOR_TEST);
	st[12] = glIsEnabled(GL_CULL_FACE);
	glGetIntegerv(GL_CULL_FACE_MODE, &st[13]);
	glGetIntegerv(GL_FRONT_FACE, &st[14]);
	st[15] = glIsEnabled(GL_DITHER);
	h = pfx_hash(h, st, sizeof(st));
	if (st[11]) {
		GLint sc[4] = {0};
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		h = pfx_hash(h, sc, sizeof(sc));
	}
	GLfloat bc[4] = {0};
	glGetFloatv(GL_BLEND_COLOR, bc);
	h = pfx_hash(h, bc, sizeof(bc));
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	h = pfx_hash(h, cm, sizeof(cm));
	return h != 0 ? h : 1;
}

/* copy the run's framebuffer, as its first k draws left it (now), into the cache */
static void
pfx_capture(int k, const char *why)
{
	if (pfx.qvalid && pfx.qn == k && memcmp(pfx.q, pfx.cur, sizeof(uint64_t) * (size_t)k) == 0) {
		return;
	}
	double t = dp_now();
	if (t - pfx.last_capture < 0.25) {
		return;
	}
	pfx.last_capture = t;
	GLint rfb = 0, dfb = 0, active = GL_TEXTURE0, bound = 0;
	GLboolean cm[4] = {1, 1, 1, 1};
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &rfb);
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &dfb);
	GLenum prior = glGetError();
	(void)prior;
	if (pfx.tex == 0) {
		glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
		glActiveTexture(GL_TEXTURE0);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
		glGenTextures(1, &pfx.tex);
		glBindTexture(GL_TEXTURE_2D, pfx.tex);
		glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 1080, 1920, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
		glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
		glActiveTexture((GLenum)active);
		glGenFramebuffers(1, &pfx.cfb);
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, pfx.cfb);
		glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, pfx.tex, 0);
		GLenum fs = glCheckFramebufferStatus(GL_DRAW_FRAMEBUFFER);
		if (fs != GL_FRAMEBUFFER_COMPLETE) {
			sweet_drm_log("sweetgl: PFX cache framebuffer incomplete (%#x), cache off", fs);
			pfx.on = 0;
		}
	}
	if (pfx.on > 0) {
		bool sc_on = glIsEnabled(GL_SCISSOR_TEST);
		glGetBooleanv(GL_COLOR_WRITEMASK, cm);
		if (sc_on) {
			glDisable(GL_SCISSOR_TEST);
		}
		glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
		glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)pfx.fbo);
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, pfx.cfb);
		glBlitFramebuffer(0, 0, 1080, 1920, 0, 0, 1080, 1920, GL_COLOR_BUFFER_BIT, GL_NEAREST);
		GLenum e = glGetError();
		glColorMask(cm[0], cm[1], cm[2], cm[3]);
		if (sc_on) {
			glEnable(GL_SCISSOR_TEST);
		}
		if (e != GL_NO_ERROR) {
			sweet_drm_log("sweetgl: PFX capture of fb %d failed (%#x), cache off", pfx.fbo, e);
			pfx.on = 0;
		}
	}
	glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)rfb);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)dfb);
	if (pfx.on <= 0) {
		pfx.qvalid = 0;
		return;
	}
	memcpy(pfx.q, pfx.cur, sizeof(uint64_t) * (size_t)k);
	pfx.qn = k;
	pfx.qvalid = 1;
	pfx.captures++;
	if (pfx.told < 40) {
		pfx.told++;
		sweet_drm_log("sweetgl: PFX captured fb %d after %d draws of its run (%s)", pfx.fbo, k, why);
	}
}

static GLuint
pfx_shader(GLenum type, const char *src)
{
	GLuint s = glCreateShader(type);
	GLint ok = 0;
	glShaderSource(s, 1, &src, NULL);
	glCompileShader(s);
	glGetShaderiv(s, GL_COMPILE_STATUS, &ok);
	if (!ok) {
		glDeleteShader(s);
		return 0;
	}
	return s;
}

/* one opaque full-screen draw of the cache (every state it touches is put back) */
static void
pfx_blit(void)
{
	if (pfx.prog == 0) {
		GLuint vs = pfx_shader(GL_VERTEX_SHADER, "attribute vec2 p;\\nvarying vec2 uv;\\n"
		    "void main() { uv = p * 0.5 + 0.5; gl_Position = vec4(p, 0.0, 1.0); }\\n");
		GLuint fs = pfx_shader(GL_FRAGMENT_SHADER, "#ifdef GL_ES\\nprecision highp float;\\n#endif\\n"
		    "uniform sampler2D t;\\nvarying vec2 uv;\\nvoid main() { gl_FragColor = texture2D(t, uv); }\\n");
		GLint ok = 0;
		if (vs != 0 && fs != 0) {
			GLuint p = glCreateProgram();
			glAttachShader(p, vs);
			glAttachShader(p, fs);
			glBindAttribLocation(p, 0, "p");
			glLinkProgram(p);
			glGetProgramiv(p, GL_LINK_STATUS, &ok);
			if (ok) {
				pfx.prog = p;
			} else {
				glDeleteProgram(p);
			}
		}
		if (vs != 0) {
			glDeleteShader(vs);
		}
		if (fs != 0) {
			glDeleteShader(fs);
		}
		if (!ok) {
			sweet_drm_log("sweetgl: PFX blit program failed, cache off");
			pfx.on = 0;
			pfx.qvalid = 0;
			return;
		}
	}
	static const GLfloat quad[8] = {-1, -1, 1, -1, -1, 1, 1, 1};
	static const GLenum caps[] = {GL_BLEND, GL_SCISSOR_TEST, GL_DEPTH_TEST, GL_STENCIL_TEST, GL_CULL_FACE,
	    GL_SAMPLE_ALPHA_TO_COVERAGE, GL_SAMPLE_COVERAGE, GL_POLYGON_OFFSET_FILL};
	GLboolean cap_on[sizeof(caps) / sizeof(caps[0])];
	GLint prog = 0, active = GL_TEXTURE0, bound = 0, abuf = 0, a_on = 0, a_size = 4, a_type = GL_FLOAT, a_norm = 0,
	    a_stride = 0, a_buf = 0, vp[4] = {0};
	void *a_ptr = NULL;
	GLboolean cm[4] = {1, 1, 1, 1};
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glActiveTexture(GL_TEXTURE0);
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
	glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &abuf);
	glGetVertexAttribiv(0, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &a_on);
	glGetVertexAttribiv(0, GL_VERTEX_ATTRIB_ARRAY_SIZE, &a_size);
	glGetVertexAttribiv(0, GL_VERTEX_ATTRIB_ARRAY_TYPE, &a_type);
	glGetVertexAttribiv(0, GL_VERTEX_ATTRIB_ARRAY_NORMALIZED, &a_norm);
	glGetVertexAttribiv(0, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &a_stride);
	glGetVertexAttribiv(0, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &a_buf);
	glGetVertexAttribPointerv(0, GL_VERTEX_ATTRIB_ARRAY_POINTER, &a_ptr);
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	glGetIntegerv(GL_VIEWPORT, vp);
	for (size_t i = 0; i < sizeof(caps) / sizeof(caps[0]); i++) {
		cap_on[i] = glIsEnabled(caps[i]);
		if (cap_on[i]) {
			glDisable(caps[i]);
		}
	}
	glUseProgram(pfx.prog);
	glBindTexture(GL_TEXTURE_2D, pfx.tex);
	glBindBuffer(GL_ARRAY_BUFFER, 0);
	glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, quad);
	glEnableVertexAttribArray(0);
	glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
	glViewport(0, 0, 1080, 1920);
	sweet_cover.x0 = 0.0f;
	sweet_cover.y0 = 0.0f;
	sweet_cover.x1 = 1080.0f;
	sweet_cover.y1 = 1920.0f;
	sweet_cover.valid = 1;
	glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
	sweet_cover.valid = 0;
	glViewport(vp[0], vp[1], vp[2], vp[3]);
	glColorMask(cm[0], cm[1], cm[2], cm[3]);
	for (size_t i = 0; i < sizeof(caps) / sizeof(caps[0]); i++) {
		if (cap_on[i]) {
			glEnable(caps[i]);
		}
	}
	glBindBuffer(GL_ARRAY_BUFFER, (GLuint)a_buf);
	glVertexAttribPointer(0, a_size, (GLenum)a_type, (GLboolean)a_norm, a_stride, a_ptr);
	glBindBuffer(GL_ARRAY_BUFFER, (GLuint)abuf);
	if (!a_on) {
		glDisableVertexAttribArray(0);
	}
	glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
	glActiveTexture((GLenum)active);
	glUseProgram((GLuint)prog);
}

static void
pfx_log(void)
{
	double t = dp_now();
	if (t < pfx.next_log) {
		return;
	}
	if (pfx.next_log != 0.0) {
		sweet_drm_log("sweetgl: PFX %u runs (%u cut by a draw it cannot fingerprint), %u captures, %u replays "
		    "hiding %u draws, cache %d draws", pfx.runs, pfx.broken, pfx.captures, pfx.replays, pfx.hidden,
		    pfx.qvalid ? pfx.qn : 0);
		pfx.runs = pfx.broken = pfx.captures = pfx.replays = pfx.hidden = 0;
	}
	pfx.next_log = t + 10.0;
}

/* the run ends: nothing has touched its framebuffer since its last draw (capture: it may be copied now) */
static void
pfx_end(bool capture)
{
	if (!pfx.active) {
		return;
	}
	pfx.active = 0;
	if (pfx.replayed || pfx.n < PFX_MIN) {
		return;
	}
	if (capture && pfx.match && pfx.track && pfx.n == pfx.hn[pfx.slot]) {
		pfx_capture(pfx.n, "whole run");
	}
	int slot = pfx.slot;
	if (slot < 0) {
		slot = pfx.hnext;
		pfx.hnext = (pfx.hnext + 1) % PFX_HIST;
	}
	memcpy(pfx.hist[slot], pfx.cur, sizeof(uint64_t) * (size_t)pfx.n);
	pfx.hn[slot] = pfx.n;
}

/* the content of framebuffer fb (how 1) or of any (how 2) is about to change otherwise than by a draw */
static void
pfx_fb_change(int fb, int how)
{
	if (pfx.on > 0 && pfx.active && (how == 2 || fb == pfx.fbo)) {
		pfx_end(sgl_current == pfx.ctx);
	}
}

/* once per program and check: why a full-screen draw did not start a run, or why a run was cut */
static void
pfx_tell(const char *what, GLint prog)
{
	uint32_t key = (uint32_t)prog << 16 ^ (uint32_t)pfx_why[0] ^ (what[0] == 'c' ? 0x80000000u : 0);
	for (unsigned i = 0; i < pfx.nwhy; i++) {
		if (pfx.whyseen[i] == key) {
			return;
		}
	}
	if (pfx.nwhy >= 64) {
		return;
	}
	pfx.whyseen[pfx.nwhy++] = key;
	sweet_drm_log("sweetgl: PFX %s: prog %d, eagl.c line %d (%d %d %d)", what, prog, pfx_why[0], pfx_why[1],
	    pfx_why[2], pfx_why[3]);
}

/* before a draw: true when it ends the cached start of the frame (pfx_post then draws the copy) */
static bool
pfx_pre(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if (pfx.on < 0) {
		const char *e = getenv("SWEETGL_PFX");
		pfx.on = !(e != NULL && e[0] == '0');
	}
	if (pfx.on <= 0 || (pfx.ctx != NULL && pfx.ctx != sgl_current)) {
		return false;
	}
	pfx_log();
	GLint fbo = 0, prog = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fbo);
	bool on_run = pfx.active && pfx.track && fbo == pfx.fbo;
	if (!on_run && !sweet_cover.valid) {
		return false;
	}
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	pfx_why[0] = 0;
	bool cover = fbo != 0 && pfx_cover(mode, prog);
	if (!cover && !on_run) {
		if (fbo != 0 && pfx_why[0] != 0) {
			pfx_tell("full-screen draw starts no run", prog);
		}
		return false;
	}
	uint64_t s = pfx_sig(mode, itype, indices, first, count, prog);
	if (cover) {
		pfx_end(true);
		if (s == 0) {
			pfx_tell("full-screen draw starts no run (fingerprint)", prog);
			return false;
		}
		pfx.ctx = sgl_current;
		pfx.active = 1;
		pfx.track = 1;
		pfx.replayed = 0;
		pfx.fbo = fbo;
		pfx.n = 0;
		pfx.runs++;
		pfx.slot = -1;
		for (int i = 0; i < PFX_HIST && pfx.slot < 0; i++) {
			if (pfx.hn[i] > 0 && pfx.hist[i][0] == s) {
				pfx.slot = i;
			}
		}
		pfx.match = pfx.slot >= 0;
	} else if (s == 0) {
		pfx_tell("cut run", prog);
		pfx.broken++;
		pfx_end(true);
		return false;
	}
	int i = pfx.n;
	if (i >= PFX_MAX) {
		if (pfx.match) {
			pfx_capture(i, "longest run kept");
		}
		pfx.track = 0;
		pfx.match = 0;
		return false;
	}
	if (pfx.match && (i >= pfx.hn[pfx.slot] || pfx.hist[pfx.slot][i] != s)) {
		pfx.match = 0;
		if (i >= PFX_MIN) {
			pfx_capture(i, "start of the run seen twice");
		}
	}
	pfx.cur[pfx.n++] = s;
	if (pfx.qvalid && pfx.n == pfx.qn && memcmp(pfx.cur, pfx.q, sizeof(uint64_t) * (size_t)pfx.n) == 0) {
		pfx.replayed = 1;
		pfx.track = 0;
		return true;
	}
	return false;
}

static void
pfx_post(bool replay)
{
	if (!replay || pfx.on <= 0 || !pfx.qvalid) {
		return;
	}
	pfx_blit();
	pfx.replays++;
	pfx.hidden += (unsigned)pfx.n;
}

/* the context the cache lives in goes away */
static void
pfx_ctx_gone(void *c)
{
	if (pfx.ctx == c && c != NULL) {
		pfx.ctx = NULL;
		pfx.tex = pfx.cfb = pfx.prog = 0;
		pfx.active = pfx.qvalid = 0;
		memset(pfx.hn, 0, sizeof(pfx.hn));
	}
}

void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{"""),
    ("""	sgl_cover_note(mode, 0, NULL, first, count);
	bool dp_on = dp_pre(mode, 0, NULL, first, count);
	glDrawArrays(mode, first, count);
	sweet_cover.valid = 0;
	dp_post(dp_on);""", """	sgl_cover_note(mode, 0, NULL, first, count);
	bool pf_on = pfx_pre(mode, 0, NULL, first, count);
	bool dp_on = dp_pre(mode, 0, NULL, first, count);
	glDrawArrays(mode, first, count);
	sweet_cover.valid = 0;
	dp_post(dp_on);
	pfx_post(pf_on);"""),
    ("""	sgl_cover_note(mode, type, indices, 0, count);
	bool dp_on = dp_pre(mode, type, indices, 0, count);
	glDrawElements(mode, count, type, indices);
	sweet_cover.valid = 0;
	dp_post(dp_on);""", """	sgl_cover_note(mode, type, indices, 0, count);
	bool pf_on = pfx_pre(mode, type, indices, 0, count);
	bool dp_on = dp_pre(mode, type, indices, 0, count);
	glDrawElements(mode, count, type, indices);
	sweet_cover.valid = 0;
	dp_post(dp_on);
	pfx_post(pf_on);"""),
    # anything else that changes the run's framebuffer ends the run first
    ("""sgl_Clear(void *rctx, GLbitfield mask)
{
	SGL_CUR(rctx);
	GLint fb = 0;
	glGetIntegerv(GL_FRAMEBUFFER_BINDING, &fb);""", """sgl_Clear(void *rctx, GLbitfield mask)
{
	SGL_CUR(rctx);
	GLint fb = 0;
	glGetIntegerv(GL_FRAMEBUFFER_BINDING, &fb);
	pfx_fb_change(fb, 1);"""),
    ("""	WTRACE("DiscardFramebuffer fb %d n %d first %#x", fb, n, n > 0 ? attachments[0] : 0);""",
     """	WTRACE("DiscardFramebuffer fb %d n %d first %#x", fb, n, n > 0 ? attachments[0] : 0);
	pfx_fb_change(fb, 1);"""),
    ("""	glFramebufferTexture2D(target, attachment, textarget == 0x84F5 ? GL_TEXTURE_2D : textarget, texture, level);""",
     """	pfx_fb_change(fb, 1);
	glFramebufferTexture2D(target, attachment, textarget == 0x84F5 ? GL_TEXTURE_2D : textarget, texture, level);"""),
    ("""		sgl_bd_copy("blit", nm, srcX0, srcY0, srcX1 - srcX0, srcY1 - srcY0, 0);""",
     """		sgl_bd_copy("blit", nm, srcX0, srcY0, srcX1 - srcX0, srcY1 - srcY0, 0);
		pfx_fb_change(df, 1);"""),
    ("""	SGL_CUR(c);
	return bind_surface(s, SGL_TGT((GLenum)target), 0, 0, 0, "attachImage");""",
     """	SGL_CUR(c);
	pfx_fb_change(0, 2);
	return bind_surface(s, SGL_TGT((GLenum)target), 0, 0, 0, "attachImage");"""),
    ("""	pthread_mutex_unlock(&ctx_lock);
	if (sgl_current == c) {
		sgl_bind(NULL);
	}
	sweetgl_destroy(c->ctx);""", """	pthread_mutex_unlock(&ctx_lock);
	pfx_ctx_gone(c);
	if (sgl_current == c) {
		sgl_bind(NULL);
	}
	sweetgl_destroy(c->ctx);"""),
])


# Round 129: full-screen covers through projective matrices, and why not.
# Round 128 (PFX reasons): the screen's full-screen draws (fills prog 3,
# wallpaper prog 15) never reached PFX: sgl_cover_note (round 113) did not
# mark them (round 127 dropped only 70-90 hidden draws per 10 s, not the 4
# fills of every frame), while the profiler's bounding box (dp_bbox, which
# divides by w) saw them as 1080x1920. sgl_cover_note now divides by w like
# dp_bbox (a flat quad with every w > 0 is still a quad on screen; z/w
# outside [-1, 1] is still refused) instead of refusing every matrix that
# is not affine and every w != 1, and records which check refused a draw.
# PFX logs that for draws dp_bbox sees covering the 1080x1920 viewport:
# "PFX full-screen draw not marked as a cover: prog P, eagl.c line L".
edit('eagl.c', [
    ("""static void
sgl_cover_note(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	static int enabled = -1;
	if (enabled < 0) {
		const char *e = getenv("SWEETGL_NOPRELOAD");
		enabled = !(e != NULL && e[0] == '0');
	}
	sweet_cover.valid = 0;
	if (!enabled || !((count == 4 && (mode == GL_TRIANGLE_STRIP || mode == GL_TRIANGLE_FAN)) ||
	    (count == 6 && mode == GL_TRIANGLES))) {
		return;
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	if (prog <= 0 || prog >= PROG_MAX) {
		return;
	}
	if (as_posloc[prog] == 0) {
		GLint pl = glGetAttribLocation(prog, "vertex_position"), ml = glGetUniformLocation(prog, "vertex_matrix");
		as_posloc[prog] = pl >= 0 && ml >= 0 ? pl + 1 : -1;
		as_matloc[prog] = ml >= 0 ? ml + 1 : -1;
	}
	if (as_posloc[prog] < 0) {
		return;
	}
	GLint loc = as_posloc[prog] - 1, on = 0, size = 0, type = 0, stride = 0, buf = 0, ebuf = 0;
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
	if (!on) {
		return;
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
	if (indices != NULL) {
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	}
	if (buf != 0 || ebuf != 0 || type != GL_FLOAT || size < 2 || size > 4) {
		return;
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
	void *ptr = NULL;
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
	if (ptr == NULL) {
		return;
	}
	GLfloat m[16];
	glGetUniformfv(prog, as_matloc[prog] - 1, m);
	if (m[3] != 0.0f || m[7] != 0.0f || m[11] != 0.0f || m[15] != 1.0f) {
		return;
	}
	size_t st = (size_t)(stride ? stride : size * 4);
	float cx[6], cy[6];
	float minx = 1e30f, miny = 1e30f, maxx = -1e30f, maxy = -1e30f;
	for (GLsizei v = 0; v < count; v++) {
		GLint idx = first + v;
		if (indices != NULL) {
			idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			      itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : (GLint)((const GLuint *)indices)[v];
		}
		const float *e = (const float *)(const void *)((const uint8_t *)ptr + (size_t)idx * st);
		float x = e[0], y = e[1], z = size > 2 ? e[2] : 0.0f, w = size > 3 ? e[3] : 1.0f;
		if (w != 1.0f) {
			return;
		}
		float cz = m[2] * x + m[6] * y + m[10] * z + m[14];
		if (cz < -1.0f || cz > 1.0f) {
			return;         /* clipped by the near/far planes */
		}
		cx[v] = m[0] * x + m[4] * y + m[8] * z + m[12];
		cy[v] = m[1] * x + m[5] * y + m[9] * z + m[13];
		minx = cx[v] < minx ? cx[v] : minx;
		maxx = cx[v] > maxx ? cx[v] : maxx;
		miny = cy[v] < miny ? cy[v] : miny;
		maxy = cy[v] > maxy ? cy[v] : maxy;
	}
	/* every vertex on a corner: corner id bit 0 = right, bit 1 = top */
	const float eps = 1e-4f;
	int id[6], seen = 0;
	for (GLsizei v = 0; v < count; v++) {
		bool l = __builtin_fabsf(cx[v] - minx) < eps, r = __builtin_fabsf(cx[v] - maxx) < eps;
		bool b = __builtin_fabsf(cy[v] - miny) < eps, t = __builtin_fabsf(cy[v] - maxy) < eps;
		if ((!l && !r) || (!b && !t)) {
			return;
		}
		id[v] = (r ? 1 : 0) | (t ? 2 : 0);
		seen |= 1 << id[v];
	}
	if (seen != 0xf) {
		return;
	}
	/* two triangles, each on 3 distinct corners, missing opposite corners (id ^ 3) */
	int miss[2];
	if (count == 4) {
		int all = (1 << id[0]) | (1 << id[1]) | (1 << id[2]) | (1 << id[3]);
		if (all != 0xf) {
			return;
		}
		miss[0] = id[3];
		miss[1] = mode == GL_TRIANGLE_STRIP ? id[0] : id[1];
	} else {
		for (int k = 0; k < 2; k++) {
			int s3 = (1 << id[3 * k]) | (1 << id[3 * k + 1]) | (1 << id[3 * k + 2]);
			if (__builtin_popcount(s3) != 3) {
				return;
			}
			miss[k] = __builtin_ctz(~s3 & 0xf);
		}
	}
	if ((miss[0] ^ miss[1]) != 3) {
		return;
	}
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[2] <= 0 || vp[3] <= 0) {
		return;
	}
	/* clipped to the viewport (and the clip volume) */
	if (minx < -1.0f) minx = -1.0f;
	if (maxx > 1.0f) maxx = 1.0f;
	if (miny < -1.0f) miny = -1.0f;
	if (maxy > 1.0f) maxy = 1.0f;
	sweet_cover.x0 = vp[0] + (minx + 1.0f) * 0.5f * vp[2];
	sweet_cover.x1 = vp[0] + (maxx + 1.0f) * 0.5f * vp[2];
	sweet_cover.y0 = vp[1] + (miny + 1.0f) * 0.5f * vp[3];
	sweet_cover.y1 = vp[1] + (maxy + 1.0f) * 0.5f * vp[3];
	sweet_cover.valid = 1;
}
""", """/* round 129: eagl.c line (and values) of the check that kept the last draw from being a cover */
static int sgl_cover_why[4];
#define SGL_COVER_NO(a, b, c) do { sgl_cover_why[0] = __LINE__; sgl_cover_why[1] = (a); sgl_cover_why[2] = (b); sgl_cover_why[3] = (c); return; } while (0)

static void
sgl_cover_note(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	static int enabled = -1;
	if (enabled < 0) {
		const char *e = getenv("SWEETGL_NOPRELOAD");
		enabled = !(e != NULL && e[0] == '0');
	}
	sweet_cover.valid = 0;
	sgl_cover_why[0] = 0;
	if (!enabled || !((count == 4 && (mode == GL_TRIANGLE_STRIP || mode == GL_TRIANGLE_FAN)) ||
	    (count == 6 && mode == GL_TRIANGLES))) {
		SGL_COVER_NO(0, 0, 0);
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	if (prog <= 0 || prog >= PROG_MAX) {
		SGL_COVER_NO(0, 0, 0);
	}
	if (as_posloc[prog] == 0) {
		GLint pl = glGetAttribLocation(prog, "vertex_position"), ml = glGetUniformLocation(prog, "vertex_matrix");
		as_posloc[prog] = pl >= 0 && ml >= 0 ? pl + 1 : -1;
		as_matloc[prog] = ml >= 0 ? ml + 1 : -1;
	}
	if (as_posloc[prog] < 0) {
		SGL_COVER_NO(0, 0, 0);
	}
	GLint loc = as_posloc[prog] - 1, on = 0, size = 0, type = 0, stride = 0, buf = 0, ebuf = 0;
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
	if (!on) {
		SGL_COVER_NO(0, 0, 0);
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
	if (indices != NULL) {
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	}
	if (buf != 0 || ebuf != 0 || type != GL_FLOAT || size < 2 || size > 4) {
		SGL_COVER_NO(0, 0, 0);
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
	void *ptr = NULL;
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
	if (ptr == NULL) {
		SGL_COVER_NO(0, 0, 0);
	}
	GLfloat m[16];
	glGetUniformfv(prog, as_matloc[prog] - 1, m);
	/* round 129: projective matrices and w too (a flat quad stays a quad on screen while every w > 0) */
	size_t st = (size_t)(stride ? stride : size * 4);
	float cx[6], cy[6];
	float minx = 1e30f, miny = 1e30f, maxx = -1e30f, maxy = -1e30f;
	for (GLsizei v = 0; v < count; v++) {
		GLint idx = first + v;
		if (indices != NULL) {
			idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			      itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : (GLint)((const GLuint *)indices)[v];
		}
		const float *e = (const float *)(const void *)((const uint8_t *)ptr + (size_t)idx * st);
		float x = e[0], y = e[1], z = size > 2 ? e[2] : 0.0f, w = size > 3 ? e[3] : 1.0f;
		float cw = m[3] * x + m[7] * y + m[11] * z + m[15] * w;
		if (!(cw > 1e-6f)) {
			SGL_COVER_NO((int)(cw * 1000.0f), (int)(w * 1000.0f), (int)(m[15] * 1000.0f));
		}
		float cz = (m[2] * x + m[6] * y + m[10] * z + m[14] * w) / cw;
		if (cz < -1.0f || cz > 1.0f) {
			SGL_COVER_NO((int)(cz * 1000.0f), (int)(z * 1000.0f), (int)(m[14] * 1000.0f));   /* near/far clipped */
		}
		cx[v] = (m[0] * x + m[4] * y + m[8] * z + m[12] * w) / cw;
		cy[v] = (m[1] * x + m[5] * y + m[9] * z + m[13] * w) / cw;
		minx = cx[v] < minx ? cx[v] : minx;
		maxx = cx[v] > maxx ? cx[v] : maxx;
		miny = cy[v] < miny ? cy[v] : miny;
		maxy = cy[v] > maxy ? cy[v] : maxy;
	}
	/* every vertex on a corner: corner id bit 0 = right, bit 1 = top */
	const float eps = 1e-4f;
	int id[6], seen = 0;
	for (GLsizei v = 0; v < count; v++) {
		bool l = __builtin_fabsf(cx[v] - minx) < eps, r = __builtin_fabsf(cx[v] - maxx) < eps;
		bool b = __builtin_fabsf(cy[v] - miny) < eps, t = __builtin_fabsf(cy[v] - maxy) < eps;
		if ((!l && !r) || (!b && !t)) {
			SGL_COVER_NO((int)(cx[v] * 1000.0f), (int)(cy[v] * 1000.0f), v);
		}
		id[v] = (r ? 1 : 0) | (t ? 2 : 0);
		seen |= 1 << id[v];
	}
	if (seen != 0xf) {
		SGL_COVER_NO(seen, count, (int)mode);
	}
	/* two triangles, each on 3 distinct corners, missing opposite corners (id ^ 3) */
	int miss[2];
	if (count == 4) {
		int all = (1 << id[0]) | (1 << id[1]) | (1 << id[2]) | (1 << id[3]);
		if (all != 0xf) {
			SGL_COVER_NO(0, 0, 0);
		}
		miss[0] = id[3];
		miss[1] = mode == GL_TRIANGLE_STRIP ? id[0] : id[1];
	} else {
		for (int k = 0; k < 2; k++) {
			int s3 = (1 << id[3 * k]) | (1 << id[3 * k + 1]) | (1 << id[3 * k + 2]);
			if (__builtin_popcount(s3) != 3) {
				SGL_COVER_NO(0, 0, 0);
			}
			miss[k] = __builtin_ctz(~s3 & 0xf);
		}
	}
	if ((miss[0] ^ miss[1]) != 3) {
		SGL_COVER_NO(0, 0, 0);
	}
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[2] <= 0 || vp[3] <= 0) {
		SGL_COVER_NO(0, 0, 0);
	}
	/* clipped to the viewport (and the clip volume) */
	if (minx < -1.0f) minx = -1.0f;
	if (maxx > 1.0f) maxx = 1.0f;
	if (miny < -1.0f) miny = -1.0f;
	if (maxy > 1.0f) maxy = 1.0f;
	sweet_cover.x0 = vp[0] + (minx + 1.0f) * 0.5f * vp[2];
	sweet_cover.x1 = vp[0] + (maxx + 1.0f) * 0.5f * vp[2];
	sweet_cover.y0 = vp[1] + (miny + 1.0f) * 0.5f * vp[3];
	sweet_cover.y1 = vp[1] + (maxy + 1.0f) * 0.5f * vp[3];
	sweet_cover.valid = 1;
}
"""),
    ("""	bool on_run = pfx.active && pfx.track && fbo == pfx.fbo;
	if (!on_run && !sweet_cover.valid) {
		return false;
	}""", """	bool on_run = pfx.active && pfx.track && fbo == pfx.fbo;
	if (!on_run && !sweet_cover.valid) {
		if (pfx.nwhy < 64 && count <= 6 &&
		    (mode == GL_TRIANGLES || mode == GL_TRIANGLE_STRIP || mode == GL_TRIANGLE_FAN)) {
			GLint vp[4] = {0}, box[4] = {0, 0, 0, 0};
			glGetIntegerv(GL_VIEWPORT, vp);
			if (vp[2] == 1080 && vp[3] == 1920 && dp_bbox(itype, indices, first, count, box) && box[0] <= 0 &&
			    box[1] <= 0 && box[0] + box[2] >= 1080 && box[1] + box[3] >= 1920) {
				pfx_no(sgl_cover_why[0], sgl_cover_why[1], sgl_cover_why[2], sgl_cover_why[3]);
				glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
				pfx_tell("full-screen draw not marked as a cover", prog);
			}
		}
		return false;
	}"""),
])


# Round 130 (r129 audit, before its results): what can still keep PFX from
# matching frames. (1) Vertices: hashed through the indices in draw order
# (what each drawn vertex holds), not the raw index values / first / where
# CA put them: a vertex ring would change those every frame. (2) IOSurface
# textures (GPU shadows, imports) by surface and content, not by GL texture
# name (CA may bind a surface to another name). (3) The cache moves to
# another GL context (at most 4 times) when its own has drawn nothing for
# 2 s and the other draws a full screen. (4) "PFX run differs from the last
# frame's at draw i: prog P: vertices/uniforms/state/program/longer run,
# uniform NAME" once per program and kind, so one round shows every reason.
edit('eagl.c', [
    ("""	struct { GLint loc; GLenum ty; GLint sz; } a[PFX_NA], u[PFX_NU];""",
     """	struct { GLint loc; GLenum ty; GLint sz; int idx; } a[PFX_NA], u[PFX_NU];"""),
    ("""			pi->u[pi->nu].sz = sz;""",
     """			pi->u[pi->nu].sz = sz;
			pi->u[pi->nu].idx = (int)i;"""),
    ("""	unsigned runs, captures, replays, hidden, broken, told, nwhy;
	uint32_t whyseen[64];
} pfx = {.on = -1};""",
     """	unsigned runs, captures, replays, hidden, broken, told, nwhy, ndiff, adopt;
	uint32_t whyseen[64], diffseen[64];
	int lastslot;
	double ctx_last;
	uint64_t cpart[PFX_MAX][3], hpart[PFX_HIST][PFX_MAX][3];
	uint32_t cuh[PFX_MAX][16], huh[PFX_HIST][PFX_MAX][16];
	GLint cprog[PFX_MAX], hprog[PFX_HIST][PFX_MAX];
} pfx = {.on = -1, .lastslot = -1, .last_capture = -1e9};"""),
    ("""/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */
static bool
pfx_tex(uint64_t *h, GLint unit)
{
	if (unit < 0 || unit >= UNITS) {
		return pfx_no(__LINE__, unit, 0, 0);
	}
	GLuint t = unit_held[unit];
	if (t == 0) {
		PFX_H(*h, t);
		return true;
	}
	if (t >= 8192 || t >= TEXSZ_MAX || tex_rt[t] || pf_tbad[t]) {
		return pfx_no(__LINE__, (int)t, t < TEXSZ_MAX ? tex_rt[t] : -1, t < 8192 ? pf_tbad[t] : -1);
	}
	char kind = tex_src[t].kind;
	uint64_t ver = 0;
	if (kind == 't' || kind == 'h') {
		ver = pf_tver[t];
	} else if (kind == 's') {
		IOSurfaceRef s = pf_surf[t];
		const void *base = s != NULL ? IOSurfaceGetBaseAddress(s) : NULL;
		size_t bytes = s != NULL ? IOSurfaceGetBytesPerRow(s) * IOSurfaceGetHeight(s) : 0;
		if (base == NULL || bytes == 0 || bytes > 16384) {
			return pfx_no(__LINE__, (int)t, s != NULL, (int)bytes);
		}
		ver = pfx_hash(IOSurfaceGetSeed(s), base, bytes);
	} else {
		return pfx_no(__LINE__, (int)t, kind, 0);
	}
	GLint active = GL_TEXTURE0, bound = 0, par[8] = {0, 0, 0, 0, 0, 0, 0, 0};
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	if (active != (GLint)(GL_TEXTURE0 + (GLenum)unit)) {
		glActiveTexture(GL_TEXTURE0 + (GLenum)unit);
	}
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
	if ((GLuint)bound == t) {
		static const GLenum pn[8] = {GL_TEXTURE_MIN_FILTER, GL_TEXTURE_MAG_FILTER, GL_TEXTURE_WRAP_S,
		    GL_TEXTURE_WRAP_T, 0x8E42, 0x8E43, 0x8E44, 0x8E45};      /* GL_TEXTURE_SWIZZLE_R..A */
		for (int i = 0; i < 8; i++) {
			glGetTexParameteriv(GL_TEXTURE_2D, pn[i], &par[i]);
		}
	}
	if (active != (GLint)(GL_TEXTURE0 + (GLenum)unit)) {
		glActiveTexture((GLenum)active);
	}
	if ((GLuint)bound != t) {
		return pfx_no(__LINE__, (int)t, bound, unit);
	}
	uint32_t surf = tex_src[t].surf;
	uint16_t w = tex_src[t].w, hh = tex_src[t].h;
	PFX_H(*h, t);
	PFX_H(*h, kind);
	PFX_H(*h, ver);
	PFX_H(*h, surf);
	PFX_H(*h, w);
	PFX_H(*h, hh);
	*h = pfx_hash(*h, par, sizeof(par));
	return true;
}

""",
     """/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */
static bool
pfx_tex(uint64_t *h, GLint unit)
{
	if (unit < 0 || unit >= UNITS) {
		return pfx_no(__LINE__, unit, 0, 0);
	}
	GLuint t = unit_held[unit];
	if (t == 0) {
		PFX_H(*h, t);
		return true;
	}
	if (t >= 8192 || t >= TEXSZ_MAX || tex_rt[t] || pf_tbad[t]) {
		return pfx_no(__LINE__, (int)t, t < TEXSZ_MAX ? tex_rt[t] : -1, t < 8192 ? pf_tbad[t] : -1);
	}
	char kind = tex_src[t].kind;
	uint64_t ver = 0;
	if (kind == 't' || kind == 'h') {
		ver = pf_tver[t];
	} else if (kind == 's') {
		IOSurfaceRef s = pf_surf[t];
		const void *base = s != NULL ? IOSurfaceGetBaseAddress(s) : NULL;
		size_t bytes = s != NULL ? IOSurfaceGetBytesPerRow(s) * IOSurfaceGetHeight(s) : 0;
		if (base == NULL || bytes == 0 || bytes > 16384) {
			return pfx_no(__LINE__, (int)t, s != NULL, (int)bytes);
		}
		ver = pfx_hash(IOSurfaceGetSeed(s), base, bytes);
	} else {
		return pfx_no(__LINE__, (int)t, kind, 0);
	}
	GLint active = GL_TEXTURE0, bound = 0, par[8] = {0, 0, 0, 0, 0, 0, 0, 0};
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	if (active != (GLint)(GL_TEXTURE0 + (GLenum)unit)) {
		glActiveTexture(GL_TEXTURE0 + (GLenum)unit);
	}
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
	if ((GLuint)bound == t) {
		static const GLenum pn[8] = {GL_TEXTURE_MIN_FILTER, GL_TEXTURE_MAG_FILTER, GL_TEXTURE_WRAP_S,
		    GL_TEXTURE_WRAP_T, 0x8E42, 0x8E43, 0x8E44, 0x8E45};      /* GL_TEXTURE_SWIZZLE_R..A */
		for (int i = 0; i < 8; i++) {
			glGetTexParameteriv(GL_TEXTURE_2D, pn[i], &par[i]);
		}
	}
	if (active != (GLint)(GL_TEXTURE0 + (GLenum)unit)) {
		glActiveTexture((GLenum)active);
	}
	if ((GLuint)bound != t) {
		return pfx_no(__LINE__, (int)t, bound, unit);
	}
	uint32_t surf = tex_src[t].surf;
	uint16_t w = tex_src[t].w, hh = tex_src[t].h;
	if (kind == 't') {
		PFX_H(*h, t);           /* an upload's content is per texture; an IOSurface's is per surface */
	}
	PFX_H(*h, kind);
	PFX_H(*h, ver);
	PFX_H(*h, surf);
	PFX_H(*h, w);
	PFX_H(*h, hh);
	*h = pfx_hash(*h, par, sizeof(par));
	return true;
}

"""),
    ("""/* the draw's fingerprint (0: it cannot be fingerprinted) */
static uint64_t
pfx_sig(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count, GLint prog)
{
	struct pfx_pinfo *pi = pfx_info(prog);
	if (pi == NULL || pi->bad) {
		return pfx_no(pi != NULL ? pi->why : __LINE__, pi != NULL ? pi->why_a : 0, 0, 0);
	}
	if (count <= 0 || count > 4096 || (mode != GL_TRIANGLES && mode != GL_TRIANGLE_STRIP && mode != GL_TRIANGLE_FAN)) {
		return pfx_no(__LINE__, (int)mode, count, 0);
	}
	uint64_t h = 1469598103934665603ull;
	uint32_t ver = pi->ver;
	PFX_H(h, mode);
	PFX_H(h, itype);
	PFX_H(h, first);
	PFX_H(h, count);
	PFX_H(h, prog);
	PFX_H(h, ver);
	GLint lo = first, hi = first + count - 1;
	if (itype != 0) {
		GLint ebuf = 0;
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
		size_t isz = pfx_type_size((GLint)itype);
		if (ebuf != 0 || indices == NULL || isz == 0 || itype == GL_BYTE || itype == GL_SHORT) {
			return pfx_no(__LINE__, ebuf, indices != NULL, (int)itype);
		}
		h = pfx_hash(h, indices, isz * (size_t)count);
		lo = INT32_MAX;
		hi = -1;
		for (GLsizei v = 0; v < count; v++) {
			GLint idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			    itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : (GLint)((const GLuint *)indices)[v];
			lo = idx < lo ? idx : lo;
			hi = idx > hi ? idx : hi;
		}
	}
	if (lo < 0 || hi < lo || hi - lo > 4096) {
		return pfx_no(__LINE__, lo, hi, 0);
	}
	if (pfx_zs_on() || glIsEnabled(GL_SAMPLE_ALPHA_TO_COVERAGE) || glIsEnabled(GL_SAMPLE_COVERAGE) ||
	    glIsEnabled(GL_POLYGON_OFFSET_FILL)) {
		return PFX_NO();
	}
	for (int i = 0; i < pi->na; i++) {
		GLuint loc = (GLuint)pi->a[i].loc;
		PFX_H(h, loc);
		GLint on = 0;
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
		if (!on) {
			GLfloat cv[4] = {0};
			glGetVertexAttribfv(loc, GL_CURRENT_VERTEX_ATTRIB, cv);
			h = pfx_hash(h, cv, sizeof(cv));
			continue;
		}
		GLint buf = 0, size = 0, type = 0, norm = 0, stride = 0;
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_NORMALIZED, &norm);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
		void *ptr = NULL;
		glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
		size_t esz = pfx_type_size(type) * (size_t)size;
		if (buf != 0 || ptr == NULL || esz == 0) {
			return pfx_no(__LINE__, (int)loc, buf, type);
		}
		size_t st = stride ? (size_t)stride : esz;
		PFX_H(h, size);
		PFX_H(h, type);
		PFX_H(h, norm);
		PFX_H(h, stride);
		for (GLint v = lo; v <= hi; v++) {
			h = pfx_hash(h, (const uint8_t *)ptr + (size_t)v * st, esz);
		}
	}
	for (int i = 0; i < pi->nu; i++) {
		GLint loc = pi->u[i].loc;
		GLenum ty = pi->u[i].ty;
		PFX_H(h, loc);
		for (GLint k = 0; k < pi->u[i].sz; k++) {
			if (ty == GL_SAMPLER_2D) {
				GLint unit = -1;
				glGetUniformiv((GLuint)prog, loc + k, &unit);
				PFX_H(h, unit);
				if (!pfx_tex(&h, unit)) {
					return 0;               /* pfx_tex said why */
				}
			} else if (ty == GL_INT || ty == GL_INT_VEC2 || ty == GL_INT_VEC3 || ty == GL_INT_VEC4 ||
			    ty == GL_BOOL || ty == GL_BOOL_VEC2 || ty == GL_BOOL_VEC3 || ty == GL_BOOL_VEC4) {
				GLint iv[4] = {0, 0, 0, 0};
				glGetUniformiv((GLuint)prog, loc + k, iv);
				h = pfx_hash(h, iv, sizeof(iv));
			} else {
				GLfloat fv[16];
				memset(fv, 0, sizeof(fv));
				glGetUniformfv((GLuint)prog, loc + k, fv);
				h = pfx_hash(h, fv, sizeof(fv));
			}
		}
	}
	GLint st[16];
	memset(st, 0, sizeof(st));
	st[0] = glIsEnabled(GL_BLEND);
	glGetIntegerv(GL_BLEND_SRC_RGB, &st[1]);
	glGetIntegerv(GL_BLEND_DST_RGB, &st[2]);
	glGetIntegerv(GL_BLEND_SRC_ALPHA, &st[3]);
	glGetIntegerv(GL_BLEND_DST_ALPHA, &st[4]);
	glGetIntegerv(GL_BLEND_EQUATION_RGB, &st[5]);
	glGetIntegerv(GL_BLEND_EQUATION_ALPHA, &st[6]);
	glGetIntegerv(GL_VIEWPORT, &st[7]);
	st[11] = glIsEnabled(GL_SCISSOR_TEST);
	st[12] = glIsEnabled(GL_CULL_FACE);
	glGetIntegerv(GL_CULL_FACE_MODE, &st[13]);
	glGetIntegerv(GL_FRONT_FACE, &st[14]);
	st[15] = glIsEnabled(GL_DITHER);
	h = pfx_hash(h, st, sizeof(st));
	if (st[11]) {
		GLint sc[4] = {0};
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		h = pfx_hash(h, sc, sizeof(sc));
	}
	GLfloat bc[4] = {0};
	glGetFloatv(GL_BLEND_COLOR, bc);
	h = pfx_hash(h, bc, sizeof(bc));
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	h = pfx_hash(h, cm, sizeof(cm));
	return h != 0 ? h : 1;
}

""",
     """/* the draw's fingerprint (0: it cannot be fingerprinted); round 130: its parts in pfx_part / pfx_uh */
static uint64_t pfx_part[3];            /* vertices (read through the indices), uniforms, fixed-function state */
static uint32_t pfx_uh[16];             /* the first 16 uniforms one by one */
static int pfx_unu;

static uint64_t
pfx_sig(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count, GLint prog)
{
	struct pfx_pinfo *pi = pfx_info(prog);
	if (pi == NULL || pi->bad) {
		return pfx_no(pi != NULL ? pi->why : __LINE__, pi != NULL ? pi->why_a : 0, 0, 0);
	}
	if (count <= 0 || count > 4096 || (mode != GL_TRIANGLES && mode != GL_TRIANGLE_STRIP && mode != GL_TRIANGLE_FAN)) {
		return pfx_no(__LINE__, (int)mode, count, 0);
	}
	if (itype != 0) {
		GLint ebuf = 0;
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
		if (ebuf != 0 || indices == NULL ||
		    (itype != GL_UNSIGNED_BYTE && itype != GL_UNSIGNED_SHORT && itype != GL_UNSIGNED_INT)) {
			return pfx_no(__LINE__, ebuf, indices != NULL, (int)itype);
		}
	} else if (first < 0) {
		return pfx_no(__LINE__, first, 0, 0);
	}
	if (pfx_zs_on() || glIsEnabled(GL_SAMPLE_ALPHA_TO_COVERAGE) || glIsEnabled(GL_SAMPLE_COVERAGE) ||
	    glIsEnabled(GL_POLYGON_OFFSET_FILL)) {
		return PFX_NO();
	}
	/* vertices: what each drawn vertex holds, in draw order (not where in memory or at which index CA put it) */
	struct { const uint8_t *p; size_t st, esz; } at[PFX_NA];
	int nat = 0;
	uint64_t hv = 1469598103934665603ull;
	PFX_H(hv, mode);
	PFX_H(hv, count);
	for (int i = 0; i < pi->na; i++) {
		GLuint loc = (GLuint)pi->a[i].loc;
		PFX_H(hv, loc);
		GLint on = 0;
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
		if (!on) {
			GLfloat cv[4] = {0};
			glGetVertexAttribfv(loc, GL_CURRENT_VERTEX_ATTRIB, cv);
			hv = pfx_hash(hv, cv, sizeof(cv));
			continue;
		}
		GLint buf = 0, size = 0, type = 0, norm = 0, stride = 0;
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_NORMALIZED, &norm);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
		void *ptr = NULL;
		glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
		size_t esz = pfx_type_size(type) * (size_t)size;
		if (buf != 0 || ptr == NULL || esz == 0) {
			return pfx_no(__LINE__, (int)loc, buf, type);
		}
		PFX_H(hv, size);
		PFX_H(hv, type);
		PFX_H(hv, norm);
		at[nat].p = ptr;
		at[nat].st = stride ? (size_t)stride : esz;
		at[nat].esz = esz;
		nat++;
	}
	for (GLsizei v = 0; v < count; v++) {
		size_t idx = itype == 0 ? (size_t)first + (size_t)v : itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
		    itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : ((const GLuint *)indices)[v];
		for (int a = 0; a < nat; a++) {
			hv = pfx_hash(hv, at[a].p + idx * at[a].st, at[a].esz);
		}
	}
	/* uniforms, and the textures the samplers read */
	uint64_t hu = 1469598103934665603ull;
	memset(pfx_uh, 0, sizeof(pfx_uh));
	pfx_unu = pi->nu < 16 ? pi->nu : 16;
	for (int i = 0; i < pi->nu; i++) {
		GLint loc = pi->u[i].loc;
		GLenum ty = pi->u[i].ty;
		uint64_t one = 1469598103934665603ull;
		PFX_H(one, loc);
		for (GLint k = 0; k < pi->u[i].sz; k++) {
			if (ty == GL_SAMPLER_2D) {
				GLint unit = -1;
				glGetUniformiv((GLuint)prog, loc + k, &unit);
				PFX_H(one, unit);
				if (!pfx_tex(&one, unit)) {
					return 0;               /* pfx_tex said why */
				}
			} else if (ty == GL_INT || ty == GL_INT_VEC2 || ty == GL_INT_VEC3 || ty == GL_INT_VEC4 ||
			    ty == GL_BOOL || ty == GL_BOOL_VEC2 || ty == GL_BOOL_VEC3 || ty == GL_BOOL_VEC4) {
				GLint iv[4] = {0, 0, 0, 0};
				glGetUniformiv((GLuint)prog, loc + k, iv);
				one = pfx_hash(one, iv, sizeof(iv));
			} else {
				GLfloat fv[16];
				memset(fv, 0, sizeof(fv));
				glGetUniformfv((GLuint)prog, loc + k, fv);
				one = pfx_hash(one, fv, sizeof(fv));
			}
		}
		hu = pfx_hash(hu, &one, sizeof(one));
		if (i < 16) {
			pfx_uh[i] = (uint32_t)(one ^ (one >> 32));
		}
	}
	/* fixed-function state */
	uint64_t hs = 1469598103934665603ull;
	GLint st[16];
	memset(st, 0, sizeof(st));
	st[0] = glIsEnabled(GL_BLEND);
	glGetIntegerv(GL_BLEND_SRC_RGB, &st[1]);
	glGetIntegerv(GL_BLEND_DST_RGB, &st[2]);
	glGetIntegerv(GL_BLEND_SRC_ALPHA, &st[3]);
	glGetIntegerv(GL_BLEND_DST_ALPHA, &st[4]);
	glGetIntegerv(GL_BLEND_EQUATION_RGB, &st[5]);
	glGetIntegerv(GL_BLEND_EQUATION_ALPHA, &st[6]);
	glGetIntegerv(GL_VIEWPORT, &st[7]);
	st[11] = glIsEnabled(GL_SCISSOR_TEST);
	st[12] = glIsEnabled(GL_CULL_FACE);
	glGetIntegerv(GL_CULL_FACE_MODE, &st[13]);
	glGetIntegerv(GL_FRONT_FACE, &st[14]);
	st[15] = glIsEnabled(GL_DITHER);
	hs = pfx_hash(hs, st, sizeof(st));
	if (st[11]) {
		GLint sc[4] = {0};
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		hs = pfx_hash(hs, sc, sizeof(sc));
	}
	GLfloat bc[4] = {0};
	glGetFloatv(GL_BLEND_COLOR, bc);
	hs = pfx_hash(hs, bc, sizeof(bc));
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	hs = pfx_hash(hs, cm, sizeof(cm));
	pfx_part[0] = hv;
	pfx_part[1] = hu;
	pfx_part[2] = hs;
	uint64_t h = 1469598103934665603ull;
	uint32_t ver = pi->ver;
	PFX_H(h, prog);
	PFX_H(h, ver);
	h = pfx_hash(h, pfx_part, sizeof(pfx_part));
	return h != 0 ? h : 1;
}

"""),
    ("""	memcpy(pfx.hist[slot], pfx.cur, sizeof(uint64_t) * (size_t)pfx.n);
	pfx.hn[slot] = pfx.n;
}""",
     """	memcpy(pfx.hist[slot], pfx.cur, sizeof(uint64_t) * (size_t)pfx.n);
	memcpy(pfx.hpart[slot], pfx.cpart, sizeof(pfx.cpart[0]) * (size_t)pfx.n);
	memcpy(pfx.huh[slot], pfx.cuh, sizeof(pfx.cuh[0]) * (size_t)pfx.n);
	memcpy(pfx.hprog[slot], pfx.cprog, sizeof(pfx.cprog[0]) * (size_t)pfx.n);
	pfx.hn[slot] = pfx.n;
	pfx.lastslot = slot;
}"""),
    ("""/* before a draw: true when it ends the cached start of the frame""",
     """/* round 130: once per program and kind: what differs at draw i from the last frame's run (slot) */
static void
pfx_diff(int slot, int i)
{
	if (slot < 0 || pfx.ndiff >= 64) {
		return;
	}
	GLint prog = pfx.cprog[i];
	int mask = 0, uk = -1;
	if (i >= pfx.hn[slot]) {
		mask = 16;
	} else if (pfx.hprog[slot][i] != prog) {
		mask = 8;
	} else {
		for (int c = 0; c < 3; c++) {
			if (pfx.cpart[i][c] != pfx.hpart[slot][i][c]) {
				mask |= 1 << c;
			}
		}
		for (int k = 0; (mask & 2) && k < 16 && uk < 0; k++) {
			if (pfx.cuh[i][k] != pfx.huh[slot][i][k]) {
				uk = k;
			}
		}
	}
	uint32_t key = (uint32_t)prog << 12 ^ (uint32_t)mask << 6 ^ (uint32_t)(uk + 1);
	for (unsigned k = 0; k < pfx.ndiff; k++) {
		if (pfx.diffseen[k] == key) {
			return;
		}
	}
	pfx.diffseen[pfx.ndiff++] = key;
	char name[64] = "-";
	if (uk >= 0) {
		struct pfx_pinfo *pi = pfx_info(prog);
		if (pi != NULL && uk < pi->nu) {
			GLsizei len = 0;
			GLint sz = 0;
			GLenum ty = 0;
			glGetActiveUniform((GLuint)prog, (GLuint)pi->u[uk].idx, sizeof(name), &len, &sz, &ty, name);
		}
	}
	sweet_drm_log("sweetgl: PFX run differs from the last frame's at draw %d: prog %d (last %d):%s%s%s%s%s%s uniform %s",
	    i, prog, i < pfx.hn[slot] ? pfx.hprog[slot][i] : -1, mask & 1 ? " vertices" : "", mask & 2 ? " uniforms" : "",
	    mask & 4 ? " state" : "", mask & 8 ? " program" : "", mask & 16 ? " longer run" : "",
	    mask == 0 ? " relinked" : "", name);
}

/* before a draw: true when it ends the cached start of the frame"""),
    ("""	if (pfx.on <= 0 || (pfx.ctx != NULL && pfx.ctx != sgl_current)) {
		return false;
	}
	pfx_log();""",
     """	if (pfx.on <= 0) {
		return false;
	}
	if (pfx.ctx != NULL && pfx.ctx != sgl_current) {
		/* round 130: the cache follows the context that draws full screens once its own has gone quiet */
		if (!sweet_cover.valid || pfx.active || pfx.adopt >= 4 || dp_now() - pfx.ctx_last < 2.0) {
			return false;
		}
		pfx.adopt++;
		sweet_drm_log("sweetgl: PFX moves to another GL context (%u)", pfx.adopt);
		pfx.ctx = NULL;
		pfx.tex = pfx.cfb = pfx.prog = 0;       /* the other context's names, left there */
		pfx.qvalid = 0;
		pfx.lastslot = -1;
		memset(pfx.hn, 0, sizeof(pfx.hn));
	}
	if (pfx.ctx != NULL) {
		pfx.ctx_last = dp_now();
	}
	pfx_log();"""),
    ("""	if (pfx.match && (i >= pfx.hn[pfx.slot] || pfx.hist[pfx.slot][i] != s)) {
		pfx.match = 0;""",
     """	pfx.cprog[i] = prog;
	memcpy(pfx.cpart[i], pfx_part, sizeof(pfx_part));
	memcpy(pfx.cuh[i], pfx_uh, sizeof(pfx_uh));
	if (i == 0 && pfx.slot < 0) {
		pfx_diff(pfx.lastslot, 0);
	}
	if (pfx.match && (i >= pfx.hn[pfx.slot] || pfx.hist[pfx.slot][i] != s)) {
		pfx_diff(pfx.slot, i);
		pfx.match = 0;"""),
])


# Round 131: r129 still had no PFX run and no "not marked as a cover" line,
# while the profiler saw the 4 opaque fills (prog 3) as 1080x1920 boxes:
# with the cover mark set, the only silent way out was framebuffer 0
# ("fbo != 0" required by round 127). (1) Framebuffer 0 is allowed. (2) A
# run ends (and may be copied) at glFlush / glFinish, before CA hands the
# frame to the display, so a framebuffer that is swapped after the flush
# is never copied late. (3) "PFX probe" for the first 24 draws with the
# cover mark on a 1080x1920 viewport: framebuffer, program, context, and
# what the cache made of it.
edit('eagl.c', [
    ("""	if (pfx.on <= 0) {
		return false;
	}
	if (pfx.ctx != NULL && pfx.ctx != sgl_current) {""", """	if (pfx.on <= 0) {
		return false;
	}
	if (pfx.nprobe < 24 && sweet_cover.valid) {
		GLint pvp[4] = {0}, pfb = 0, pprog = 0;
		glGetIntegerv(GL_VIEWPORT, pvp);
		if (pvp[2] == 1080 && pvp[3] == 1920) {
			pfx.nprobe++;
			glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &pfb);
			glGetIntegerv(GL_CURRENT_PROGRAM, &pprog);
			sweet_drm_log("sweetgl: PFX probe %u: cover mark on 1080x1920: fbo %d prog %d box %.1f,%.1f-%.1f,%.1f "
			    "ctx %p (cache's %p), run %d fbo %d n %d", pfx.nprobe, pfb, pprog, sweet_cover.x0, sweet_cover.y0,
			    sweet_cover.x1, sweet_cover.y1, sgl_current, pfx.ctx, pfx.active, pfx.fbo, pfx.n);
		}
	}
	if (pfx.ctx != NULL && pfx.ctx != sgl_current) {"""),
    ("""	bool cover = fbo != 0 && pfx_cover(mode, prog);
	if (!cover && !on_run) {
		if (fbo != 0 && pfx_why[0] != 0) {""", """	bool cover = pfx_cover(mode, prog);
	if (!cover && !on_run) {
		if (pfx_why[0] != 0) {"""),
    ("""	unsigned runs, captures, replays, hidden, broken, told, nwhy, ndiff, adopt;""",
     """	unsigned runs, captures, replays, hidden, broken, told, nwhy, ndiff, adopt, nprobe;"""),
    ("""sgl_Flush(void *rctx)
{
	SGL_CUR(rctx);
	pend_clear_apply();""", """sgl_Flush(void *rctx)
{
	SGL_CUR(rctx);
	pfx_fb_change(0, 2);    /* round 131: the frame goes to the display: the run ends here */
	pend_clear_apply();"""),
    ("""sgl_Finish(void *rctx)
{
	SGL_CUR(rctx);
	pend_clear_apply();""", """sgl_Finish(void *rctx)
{
	SGL_CUR(rctx);
	pfx_fb_change(0, 2);
	pend_clear_apply();"""),
])


# Round 132: r131's log: the wallpaper (and prog 17) could not be
# fingerprinted, attribute 1 is GL_HALF_FLOAT (0x140B, ES 3), which
# pfx_type_size did not know (only GL_HALF_FLOAT_OES); a wallpaper that is
# a cover also ends the fills' run, so nothing ran. Packed 2_10_10_10 types
# are 4 bytes whatever their size. The reasons were capped at 64 lines for
# the whole boot and the boot's lock screen used them up (and the log ring
# lost the first ones): reasons and probes are now told again every 30 s,
# and the 10 s line counts full-screen covers and fingerprint failures
# with the last one's reason.
edit('eagl.c', [
    ("""	case GL_SHORT: case GL_UNSIGNED_SHORT: case 0x8D61:     /* GL_HALF_FLOAT_OES */
		return 2;""", """	case GL_SHORT: case GL_UNSIGNED_SHORT: case 0x8D61: case 0x140B:     /* GL_HALF_FLOAT_OES, GL_HALF_FLOAT */
		return 2;"""),
    ("""		size_t esz = pfx_type_size(type) * (size_t)size;
		if (buf != 0 || ptr == NULL || esz == 0) {""", """		size_t esz = (type == 0x8D9F || type == 0x8368) ? 4 : pfx_type_size(type) * (size_t)size;   /* packed 2_10_10_10 */
		if (buf != 0 || ptr == NULL || esz == 0) {"""),
    ("""	unsigned runs, captures, replays, hidden, broken, told, nwhy, ndiff, adopt, nprobe;""",
     """	unsigned runs, captures, replays, hidden, broken, told, nwhy, ndiff, adopt, nprobe;
	unsigned ncov, nsigf, nlog;
	int sigwhy[4], sigprog;"""),
    ("""		if (s == 0) {
			pfx_tell("full-screen draw starts no run (fingerprint)", prog);""", """		pfx.ncov++;
		if (s == 0) {
			pfx.nsigf++;
			memcpy(pfx.sigwhy, pfx_why, sizeof(pfx.sigwhy));
			pfx.sigprog = prog;
			pfx_tell("full-screen draw starts no run (fingerprint)", prog);"""),
    ("""		sweet_drm_log("sweetgl: PFX %u runs (%u cut by a draw it cannot fingerprint), %u captures, %u replays "
		    "hiding %u draws, cache %d draws", pfx.runs, pfx.broken, pfx.captures, pfx.replays, pfx.hidden,
		    pfx.qvalid ? pfx.qn : 0);
		pfx.runs = pfx.broken = pfx.captures = pfx.replays = pfx.hidden = 0;""", """		sweet_drm_log("sweetgl: PFX %u runs (%u cut by a draw it cannot fingerprint), %u captures, %u replays "
		    "hiding %u draws, cache %d draws; %u full-screen covers, %u not fingerprinted (last prog %d line %d: %d %d %d)",
		    pfx.runs, pfx.broken, pfx.captures, pfx.replays, pfx.hidden, pfx.qvalid ? pfx.qn : 0, pfx.ncov, pfx.nsigf,
		    pfx.sigprog, pfx.sigwhy[0], pfx.sigwhy[1], pfx.sigwhy[2], pfx.sigwhy[3]);
		pfx.runs = pfx.broken = pfx.captures = pfx.replays = pfx.hidden = pfx.ncov = pfx.nsigf = 0;
		if (++pfx.nlog % 3 == 0) {
			pfx.nwhy = pfx.ndiff = 0;       /* round 132: reasons again every 30 s */
			pfx.nprobe = pfx.nprobe > 16 ? 16 : pfx.nprobe;
		}"""),
])

# Round 134 (speed): framebuffer-fetch draws that read memory. Round 133
# (DRAWPROF/DRAWGPU, a one-draw pass costs ~5.8 ms): the status bar gradient
# (prog 19, 1080x261) costs ~6.4 ms and each icon label's shadow (prog 42,
# ~230x117) ~0.45 ms, ~11 a frame: CA's darken blends read the destination
# with gl_LastFragData, and a Midgard tile-buffer read costs ~20 ns/px
# against 2-5 for a texture read (round 126 moved the wait: no change).
# A pixel that no earlier draw of the open batch touched still holds in
# memory what the pass preloads into the tile buffer (a tile is written back
# only after all of its fragments ran; Mesa's own preload reads the target
# the same way). So: each fetch program gets a variant whose
# gl_LastFragData[0] is texture2D(target, gl_FragCoord.xy / size) (the old
# emulation's rewrite, NEAREST sampler on unit 15), linked with the same
# vertex shader and attribute locations, uniforms copied before each use.
# eagl.c keeps the boxes (viewport within the scissor: the hardware scissor)
# of its draws per open batch on each target; Mesa (mesa-fixup.py) says
# which batch is open on the target and how many draws it has, so draws
# eagl.c did not see send the draw to the tile buffer. A draw whose box
# meets earlier draws is split by scissor: the overlap keeps the tile-buffer
# read, the rest reads memory. Same image. SWEETGL_FBMEM=0: off.
edit('eagl.c', [
    ("""/*
 * Texture functions CA's GL renderer has no tex_fragment_shaders entry for""",
     """/* round 134 (adapt.py): sources of the framebuffer-fetch fragment shaders, for their memory-read variants */
#define FM_SRC 256
static struct { GLuint shader; char *src; } fm_src[FM_SRC];
static int fm_nsrc;

static void
fm_keep_src(GLuint shader, const char *src)
{
	int i;
	bool fetch = strstr(src, "gl_LastFragData") != NULL;
	for (i = 0; i < fm_nsrc; i++) {
		if (fm_src[i].shader == shader) {
			break;
		}
	}
	if (i == fm_nsrc) {
		if (!fetch || fm_nsrc == FM_SRC) {
			return;
		}
		fm_nsrc++;
		fm_src[i].shader = shader;
		fm_src[i].src = NULL;
	}
	free(fm_src[i].src);
	fm_src[i].src = fetch ? strdup(src) : NULL;
}

static const char *
fm_src_of(GLuint shader)
{
	for (int i = 0; i < fm_nsrc; i++) {
		if (fm_src[i].shader == shader) {
			return fm_src[i].src;
		}
	}
	return NULL;
}

/*
 * Texture functions CA's GL renderer has no tex_fragment_shaders entry for"""),
    ("""	const GLchar *one = src;
	glShaderSource(H(shader), 1, &one, NULL);
	free(src);
}""", """	fm_keep_src(H(shader), src);
	const GLchar *one = src;
	glShaderSource(H(shader), 1, &one, NULL);
	free(src);
}"""),
    ("""/* before a draw of an fbfetch program: the framebuffer's texture on FBFETCH_UNIT, flushed */""",
     """/*
 * Round 134 (adapt.py): the memory-read variant of a native framebuffer-fetch
 * program: its fragment shader with gl_LastFragData[0] read from sgl_fb (the
 * target's texture on FBFETCH_UNIT), the same vertex shader and attribute
 * locations; uni: CA's uniforms (and eagl.c's) to copy before a draw.
 */
#define FM_UNI 32
struct fm_prog {
	GLuint var;
	GLint fb_loc, scale_loc;
	int nuni;
	struct { GLenum type; GLint from, to; } uni[FM_UNI];
};
static struct fm_prog *fm_progs[PROG_MAX];
static int fm_nvar;

static int
fm_enabled(void)
{
	static int on = -1;
	if (on < 0) {
		const char *e = getenv("SWEETGL_FBMEM");
		on = !(e != NULL && e[0] == '0');
		sweet_drm_log("sweetgl: FBMEM framebuffer-fetch draws from memory where the batch did not touch them: %s",
		    on ? "on" : "off");
	}
	return on;
}

static bool
fm_type_ok(GLenum t)
{
	switch (t) {
	case GL_FLOAT: case GL_FLOAT_VEC2: case GL_FLOAT_VEC3: case GL_FLOAT_VEC4:
	case GL_FLOAT_MAT2: case GL_FLOAT_MAT3: case GL_FLOAT_MAT4:
	case GL_INT: case GL_INT_VEC2: case GL_INT_VEC3: case GL_INT_VEC4:
	case GL_BOOL: case GL_BOOL_VEC2: case GL_BOOL_VEC3: case GL_BOOL_VEC4:
	case GL_SAMPLER_2D: case GL_SAMPLER_CUBE:
		return true;
	default:
		return false;
	}
}

static void
fm_link(GLuint prog)
{
	static unsigned told;
	if (prog == 0 || prog >= PROG_MAX) {
		return;
	}
	struct fm_prog *f = fm_progs[prog];
	if (f != NULL && f->var != 0) {
		glDeleteProgram(f->var);
		f->var = 0;
		fm_nvar--;
	}
	if (!sgl_native_fbfetch() || fbfetch_sampler[prog] != 0) {
		return;
	}
	GLuint sh[8] = {0}, vs = 0;
	GLsizei n = 0;
	const char *fsrc = NULL;
	int nfs = 0, nvs = 0;
	glGetAttachedShaders(prog, 8, &n, sh);
	for (GLsizei i = 0; i < n; i++) {
		GLint t = 0;
		glGetShaderiv(sh[i], GL_SHADER_TYPE, &t);
		if (t == GL_FRAGMENT_SHADER) {
			fsrc = fm_src_of(sh[i]);
			nfs++;
		} else if (t == GL_VERTEX_SHADER) {
			vs = sh[i];
			nvs++;
		}
	}
	if (fsrc == NULL || nfs != 1 || nvs != 1 || !fm_enabled()) {
		return;
	}
	char *s = fbfetch_rewrite(strdup(fsrc));
	GLuint fs = glCreateShader(GL_FRAGMENT_SHADER);
	const GLchar *one = s;
	glShaderSource(fs, 1, &one, NULL);
	free(s);
	glCompileShader(fs);
	GLint ok = 0;
	glGetShaderiv(fs, GL_COMPILE_STATUS, &ok);
	if (!ok) {
		if (told++ < 16) {
			sweet_drm_log("sweetgl: FBMEM prog %u: no variant (fragment shader does not compile)", prog);
		}
		glDeleteShader(fs);
		return;
	}
	GLuint v = glCreateProgram();
	glAttachShader(v, vs);
	glAttachShader(v, fs);
	GLint na = 0;
	glGetProgramiv(prog, GL_ACTIVE_ATTRIBUTES, &na);
	for (GLint a = 0; a < na; a++) {
		char name[96];
		GLint size = 0;
		GLenum type = 0;
		name[0] = 0;
		glGetActiveAttrib(prog, (GLuint)a, sizeof(name), NULL, &size, &type, name);
		GLint loc = glGetAttribLocation(prog, name);
		if (loc >= 0) {
			glBindAttribLocation(v, (GLuint)loc, name);
		}
	}
	glLinkProgram(v);
	glDetachShader(v, vs);
	glDetachShader(v, fs);
	glDeleteShader(fs);
	glGetProgramiv(v, GL_LINK_STATUS, &ok);
	if (f == NULL) {
		f = fm_progs[prog] = calloc(1, sizeof(*f));
	}
	f->nuni = 0;
	const char *why = ok ? NULL : "link";
	GLint nu = 0;
	glGetProgramiv(prog, GL_ACTIVE_UNIFORMS, &nu);
	for (GLint u = 0; u < nu && why == NULL; u++) {
		char name[96];
		GLint size = 0;
		GLenum type = 0;
		name[0] = 0;
		glGetActiveUniform(prog, (GLuint)u, sizeof(name) - 16, NULL, &size, &type, name);
		if (!fm_type_ok(type)) {
			why = "uniform type";
			break;
		}
		char *br = strstr(name, "[0]");
		if (br != NULL) {
			*br = 0;
		}
		for (GLint k = 0; k < size && why == NULL; k++) {
			char nm[112];
			if (br != NULL || size > 1) {
				snprintf(nm, sizeof(nm), "%s[%d]", name, (int)k);
			} else {
				snprintf(nm, sizeof(nm), "%s", name);
			}
			GLint from = glGetUniformLocation(prog, nm), to = glGetUniformLocation(v, nm);
			if (from < 0 || to < 0) {
				continue;
			}
			if (f->nuni == FM_UNI) {
				why = "too many uniforms";
				break;
			}
			f->uni[f->nuni].type = type;
			f->uni[f->nuni].from = from;
			f->uni[f->nuni].to = to;
			f->nuni++;
		}
	}
	f->fb_loc = ok ? glGetUniformLocation(v, "sgl_fb") : -1;
	f->scale_loc = ok ? glGetUniformLocation(v, "sgl_fb_scale") : -1;
	if (why == NULL && (f->fb_loc < 0 || f->scale_loc < 0)) {
		why = "no sgl_fb";
	}
	if (why != NULL) {
		if (told++ < 16) {
			sweet_drm_log("sweetgl: FBMEM prog %u: no variant (%s)", prog, why);
		}
		glDeleteProgram(v);
		return;
	}
	f->var = v;
	fm_nvar++;
	if (told++ < 32) {
		sweet_drm_log("sweetgl: FBMEM prog %u: memory-read variant %u, %d uniforms copied", prog, v, f->nuni);
	}
}

/* before a draw of an fbfetch program: the framebuffer's texture on FBFETCH_UNIT, flushed */"""),
    ("""		rect_link(H(program));
		fbfetch_link(H(program));""", """		rect_link(H(program));
		fbfetch_link(H(program));
		fm_link(H(program));"""),
    ("""void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{""", """/*
 * Round 134 (adapt.py): per render target (Mesa's resource), the boxes of
 * eagl.c's draws in its open batch (uid, Mesa's draw count after the last
 * one); many: the batch has draws eagl.c did not see, or too many boxes.
 */
#define FM_RECS 16             /* round 135: was 4, never reused: 1145 of 1869 draws fell back as "first" */
#define FM_BOX 96
static struct fm_rec {
	const void *rt;
	uint64_t used;          /* round 135: least recently used goes first */
	uint64_t uid;
	uint32_t n;
	int many, nbox;
	GLint box[FM_BOX][4];   /* x0, y0, x1, y1 */
} fm_recs[FM_RECS];
static unsigned fm_nrec;
static uint64_t fm_clock;
static bool fm_off;             /* a memory-read draw went to another resource than probed: off for good */
static GLuint fm_sampler;
static struct {
	unsigned whole, split, tile, why[12], logged;
	uint64_t px_mem, px_tile;
} fm_st;
static const char *const fm_why[12] = {"", "not a texture", "swizzled", "first", "untracked", "other batch",
    "unseen draws", "cleared", "many", "overlap", "empty", "?"};

static struct fm_rec *
fm_rec_of(const void *rt)
{
	for (unsigned i = 0; rt != NULL && i < fm_nrec; i++) {
		if (fm_recs[i].rt == rt) {
			fm_recs[i].used = ++fm_clock;
			return &fm_recs[i];
		}
	}
	return NULL;
}

/*
 * Round 135: a record for a render target that a framebuffer-fetch draw
 * found none for: a free one, else the least recently used (CA makes new
 * offscreen textures all the time; a dead target's record would stay).
 * Its first batch counts as "many" unless the draw was the batch's first.
 */
static void
fm_rec_new(const void *rt)
{
	unsigned k = 0;
	if (fm_nrec < FM_RECS) {
		k = fm_nrec++;
	} else {
		for (unsigned i = 1; i < FM_RECS; i++) {
			if (fm_recs[i].used < fm_recs[k].used) {
				k = i;
			}
		}
	}
	memset(&fm_recs[k], 0, sizeof(fm_recs[0]));
	fm_recs[k].rt = rt;
	fm_recs[k].used = ++fm_clock;
}

/* the pixels the current draw can touch: the viewport within the scissor (the hardware scissor) */
static void
fm_draw_box(GLint b[4])
{
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	b[0] = vp[0];
	b[1] = vp[1];
	b[2] = vp[0] + vp[2];
	b[3] = vp[1] + vp[3];
	if (glIsEnabled(GL_SCISSOR_TEST)) {
		GLint sc[4] = {0};
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		b[0] = sc[0] > b[0] ? sc[0] : b[0];
		b[1] = sc[1] > b[1] ? sc[1] : b[1];
		b[2] = sc[0] + sc[2] < b[2] ? sc[0] + sc[2] : b[2];
		b[3] = sc[1] + sc[3] < b[3] ? sc[1] + sc[3] : b[3];
	}
	b[2] = b[2] < b[0] ? b[0] : b[2];
	b[3] = b[3] < b[1] ? b[1] : b[3];
}

/* after a draw (seq0: Mesa's draw sequence before it): its box into its target's record */
static void
fm_note(uint32_t seq0, const GLint *box)
{
	uint32_t delta = sweet_draw_seq - seq0;
	if (delta == 0) {
		return;
	}
	struct fm_rec *r = fm_rec_of(sweet_draw_rt);
	if (r == NULL) {
		return;
	}
	if (r->uid != sweet_draw_uid) {
		r->uid = sweet_draw_uid;
		r->n = 0;
		r->nbox = 0;
		r->many = 0;
	}
	if (sweet_draw_n != r->n + delta) {
		r->many = 1;
	}
	r->n = sweet_draw_n;
	if (r->many) {
		return;
	}
	if (r->nbox == FM_BOX) {
		r->many = 1;
		return;
	}
	GLint b[4];
	if (box != NULL) {
		memcpy(b, box, sizeof(b));
	} else {
		fm_draw_box(b);
	}
	memcpy(r->box[r->nbox++], b, sizeof(b));
}

static void
fm_tell(void)
{
	static time_t next;
	if ((fm_st.whole + fm_st.split + fm_st.tile) % 32 != 0) {
		return;
	}
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	if (ts.tv_sec < next) {
		return;
	}
	next = ts.tv_sec + 10;
	char why[256];
	int k = 0;
	for (int i = 1; i < 12; i++) {
		if (fm_st.why[i] != 0 && k < (int)sizeof(why) - 32) {
			k += snprintf(why + k, sizeof(why) - (size_t)k, " %s %u", fm_why[i], fm_st.why[i]);
		}
	}
	why[k] = 0;
	sweet_drm_log("sweetgl: FBMEM %u draws from memory + %u split, %u tile buffer (%s); kpx memory %llu, tile buffer %llu",
	    fm_st.whole, fm_st.split, fm_st.tile, k ? why + 1 : "-", (unsigned long long)(fm_st.px_mem / 1000),
	    (unsigned long long)(fm_st.px_tile / 1000));
	unsigned logged = fm_st.logged;
	memset(&fm_st, 0, sizeof(fm_st));
	fm_st.logged = logged;
}

/* a CA draw: framebuffer-fetch programs read memory where the open batch did not touch the box */
static void
fm_draw(GLenum mode, GLint first, GLsizei count, GLenum itype, const void *indices, bool elems)
{
#define FM_DRAW() (elems ? glDrawElements(mode, count, itype, indices) : glDrawArrays(mode, first, count))
	uint32_t seq0 = sweet_draw_seq;
	GLint prog = 0;
	struct fm_prog *f = NULL;
	if (fm_nvar > 0 && !fm_off) {
		glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
		f = prog > 0 && prog < PROG_MAX ? fm_progs[prog] : NULL;
	}
	if (f == NULL || f->var == 0) {
		FM_DRAW();
		if (fm_nrec > 0) {
			fm_note(seq0, NULL);
		}
		return;
	}
	int why = 0;
	GLint fb = 0, at = 0, att = 0, lvl = 0;
	glGetIntegerv(GL_FRAMEBUFFER_BINDING, &fb);
	if (fb != 0) {
		glGetFramebufferAttachmentParameteriv(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
		    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &at);
		if (at == GL_TEXTURE) {
			glGetFramebufferAttachmentParameteriv(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
			    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &att);
			glGetFramebufferAttachmentParameteriv(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
			    GL_FRAMEBUFFER_ATTACHMENT_TEXTURE_LEVEL, &lvl);
		}
	}
	const void *rt = NULL;
	if (att <= 0 || lvl != 0) {
		why = 1;
	} else if (att < TEXSZ_MAX && tex_argb[att]) {
		why = 2;
	} else if ((rt = sweet_tex_resource((unsigned)att)) == NULL) {
		why = 1;
	}
	struct fm_rec *r = why == 0 ? fm_rec_of(rt) : NULL;
	if (why == 0 && r == NULL) {
		why = 3;
	}
	GLint B[4], R[4] = {0}, P[4][4];
	int np = 0;
	bool any = false;
	fm_draw_box(B);
	long area = (long)(B[2] - B[0]) * (B[3] - B[1]), mem = area;
	if (why == 0 && area <= 0) {
		why = 10;
	}
	if (why == 0) {
		int pr = sweet_live_probe(rt, r->uid, r->n);
		if (pr < 0) {
			why = pr == -1 ? 4 : pr == -2 ? 5 : pr == -3 ? 6 : pr == -4 ? 7 : 11;
		} else if (pr == 1 && r->many) {
			why = 8;
		} else if (pr == 1) {
			for (int i = 0; i < r->nbox; i++) {
				const GLint *e = r->box[i];
				GLint x0 = B[0] > e[0] ? B[0] : e[0], y0 = B[1] > e[1] ? B[1] : e[1];
				GLint x1 = B[2] < e[2] ? B[2] : e[2], y1 = B[3] < e[3] ? B[3] : e[3];
				if (x1 <= x0 || y1 <= y0) {
					continue;
				}
				if (!any) {
					R[0] = x0;
					R[1] = y0;
					R[2] = x1;
					R[3] = y1;
					any = true;
				} else {
					R[0] = x0 < R[0] ? x0 : R[0];
					R[1] = y0 < R[1] ? y0 : R[1];
					R[2] = x1 > R[2] ? x1 : R[2];
					R[3] = y1 > R[3] ? y1 : R[3];
				}
			}
		}
	}
	if (why == 0 && any) {
		/* below and above the overlap, then left and right of it */
		if (R[1] > B[1]) {
			GLint p[4] = {B[0], B[1], B[2], R[1]};
			memcpy(P[np++], p, sizeof(p));
		}
		if (R[3] < B[3]) {
			GLint p[4] = {B[0], R[3], B[2], B[3]};
			memcpy(P[np++], p, sizeof(p));
		}
		if (R[0] > B[0]) {
			GLint p[4] = {B[0], R[1], R[0], R[3]};
			memcpy(P[np++], p, sizeof(p));
		}
		if (R[2] < B[2]) {
			GLint p[4] = {R[2], R[1], B[2], R[3]};
			memcpy(P[np++], p, sizeof(p));
		}
		mem = 0;
		for (int i = 0; i < np; i++) {
			mem += (long)(P[i][2] - P[i][0]) * (P[i][3] - P[i][1]);
		}
		if (np == 0 || mem * 4 < area) {
			why = 9;
		}
	}
	if (why != 0) {
		FM_DRAW();
		fm_st.tile++;
		fm_st.why[why]++;
		fm_st.px_tile += (uint64_t)(area > 0 ? area : 0);
		if (why == 3 && sweet_draw_seq != seq0 && sweet_draw_rt == rt) {
			/* draws on this texture land in its resource: follow its batches from now on */
			fm_rec_new(rt);
		}
		fm_note(seq0, B);
		fm_tell();
		return;
	}
	GLint active = GL_TEXTURE0, w = 0, h = 0;
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glActiveTexture(GL_TEXTURE0 + FBFETCH_UNIT);
	glBindTexture(GL_TEXTURE_2D, (GLuint)att);
	unit_held[FBFETCH_UNIT] = (GLuint)att;
	if (fm_sampler == 0) {
		glGenSamplers(1, &fm_sampler);
		glSamplerParameteri(fm_sampler, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
		glSamplerParameteri(fm_sampler, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
		glSamplerParameteri(fm_sampler, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
		glSamplerParameteri(fm_sampler, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
	}
	glBindSampler(FBFETCH_UNIT, fm_sampler);
	if (att < TEXSZ_MAX && tex_w[att] > 0) {
		w = nat_tex[att] ? NAT_W : tex_w[att];
		h = nat_tex[att] ? NAT_H : tex_h[att];
	} else {
		glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_WIDTH, &w);
		glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_HEIGHT, &h);
	}
	glActiveTexture((GLenum)active);
	glUseProgram(f->var);
	for (int i = 0; i < f->nuni; i++) {
		GLfloat v[16];
		GLint iv[4];
		GLint from = f->uni[i].from, to = f->uni[i].to;
		switch (f->uni[i].type) {
		case GL_FLOAT: glGetUniformfv(prog, from, v); glUniform1fv(to, 1, v); break;
		case GL_FLOAT_VEC2: glGetUniformfv(prog, from, v); glUniform2fv(to, 1, v); break;
		case GL_FLOAT_VEC3: glGetUniformfv(prog, from, v); glUniform3fv(to, 1, v); break;
		case GL_FLOAT_VEC4: glGetUniformfv(prog, from, v); glUniform4fv(to, 1, v); break;
		case GL_FLOAT_MAT2: glGetUniformfv(prog, from, v); glUniformMatrix2fv(to, 1, GL_FALSE, v); break;
		case GL_FLOAT_MAT3: glGetUniformfv(prog, from, v); glUniformMatrix3fv(to, 1, GL_FALSE, v); break;
		case GL_FLOAT_MAT4: glGetUniformfv(prog, from, v); glUniformMatrix4fv(to, 1, GL_FALSE, v); break;
		case GL_INT_VEC2: case GL_BOOL_VEC2: glGetUniformiv(prog, from, iv); glUniform2iv(to, 1, iv); break;
		case GL_INT_VEC3: case GL_BOOL_VEC3: glGetUniformiv(prog, from, iv); glUniform3iv(to, 1, iv); break;
		case GL_INT_VEC4: case GL_BOOL_VEC4: glGetUniformiv(prog, from, iv); glUniform4iv(to, 1, iv); break;
		default: glGetUniformiv(prog, from, iv); glUniform1iv(to, 1, iv); break;
		}
	}
	glUniform1i(f->fb_loc, FBFETCH_UNIT);
	glUniform2f(f->scale_loc, w > 0 ? 1.0f / (GLfloat)w : 1.0f, h > 0 ? 1.0f / (GLfloat)h : 1.0f);
	if (np == 0) {
		FM_DRAW();
		fm_st.whole++;
	} else {
		GLboolean sc_on = glIsEnabled(GL_SCISSOR_TEST);
		GLint sc[4] = {0};
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		sweet_cover.valid = 0;          /* scissored pieces are no full covers */
		glEnable(GL_SCISSOR_TEST);
		for (int i = 0; i < np; i++) {
			glScissor(P[i][0], P[i][1], P[i][2] - P[i][0], P[i][3] - P[i][1]);
			FM_DRAW();
		}
		glUseProgram((GLuint)prog);
		glScissor(R[0], R[1], R[2] - R[0], R[3] - R[1]);
		FM_DRAW();
		glScissor(sc[0], sc[1], sc[2], sc[3]);
		if (!sc_on) {
			glDisable(GL_SCISSOR_TEST);
		}
		fm_st.split++;
	}
	glUseProgram((GLuint)prog);
	glBindSampler(FBFETCH_UNIT, 0);
	fm_st.px_mem += (uint64_t)mem;
	fm_st.px_tile += (uint64_t)(area - mem);
	if (fm_st.logged < 40) {
		fm_st.logged++;
		sweet_drm_log("sweetgl: FBMEM prog %d fb %d tex %d %dx%d box %d,%d %dx%d: %s (batch %d boxes)%s", prog, fb, att, w, h,
		    B[0], B[1], B[2] - B[0], B[3] - B[1], np == 0 ? "memory" : "split", r->nbox, np == 0 ? "" : " overlap kept");
	}
	if (sweet_draw_seq != seq0 && sweet_draw_rt != rt) {
		fm_off = true;
		sweet_drm_log("sweetgl: FBMEM off: a draw on texture %d went to another resource than its texture's", att);
	}
	fm_note(seq0, B);
	fm_tell();
#undef FM_DRAW
}

void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{"""),
    ("""	glDrawArrays(mode, first, count);
	sweet_cover.valid = 0;""", """	fm_draw(mode, first, count, 0, NULL, false);
	sweet_cover.valid = 0;"""),
    ("""	glDrawElements(mode, count, type, indices);
	sweet_cover.valid = 0;""", """	fm_draw(mode, 0, count, type, indices, true);
	sweet_cover.valid = 0;"""),
])


# Round 137 (speed): the whole wallpaper from the cache (PFX). Round 136's
# numbers: swipe frames (~49 ms) cost ~40 ms of GPU, and ~28 ms of it is the
# wallpaper, the same in every frame: the first screen pass (gradient, noise,
# four big shape layers, status bar gradient: ~20.5 ms) and a masked shape
# layer drawn into a 1194x1163 target first (~7.4 ms). PFX had 0 replays:
#  - tex_rt[] (round 65) marks a texture NAME as a render target for good;
#    GL reuses names, so a shape layer on such a name cut every run at its
#    third draw. pf_rt[] says "drawn into since its last upload / binding".
#  - the masked layer is a render target. An offscreen target cleared inside
#    a run is now followed (pfx_rec): its content's fingerprint is that of
#    the clear and of every draw into it, so the screen draw that samples it
#    can be fingerprinted. With the screen's copy the target is copied too
#    (pfx_m); a later run whose target has the same fingerprint samples that
#    copy, and Mesa keeps the target's own batch pending (sweet_lazy_writer,
#    mesa-fixup.py): it renders if anything else reads the texture, and the
#    next full clear drops it.
#  - IOSurface imports over 16 KiB: surface seed (what the GPU shadows go by)
#    plus 64 samples; never a surface the GPU draws into.
# Clock reads are system calls on this phone (~3 a draw): one in 32 draws.
edit('eagl.c', [
    ("""static void pfx_fb_change(int fb, int how);     /* round 127 (adapt.py) */""",
     """static void pfx_fb_change(int fb, int how);     /* round 127 (adapt.py) */
static void pfx_recs_off(unsigned tex);         /* round 137 (adapt.py): 0: all */"""),
    ("""static uint32_t pf_pver[4096];""",
     """static uint32_t pf_pver[4096];
static uint8_t pf_rt[8192];     /* round 137: drawn into since its last upload or binding */"""),
    ("""			pf_tver[textures[i]]++;
			pf_tbad[textures[i]] = 0;""", """			pf_tver[textures[i]]++;
			pf_tbad[textures[i]] = 0;
			pf_rt[textures[i]] = 0;
			pfx_recs_off(textures[i]);"""),
    ("""	pf_tver[tex]++;
	if (kind != 't') {""", """	pf_tver[tex]++;
	pf_rt[tex] = 0;
	pfx_recs_off((GLuint)tex);
	if (kind != 't') {"""),
    ("""		if (prog_texfn_kind(prog) == 1 && r->fbo == pend_clear.fb) {
			pend_clear.on = 0;""", """		if (prog_texfn_kind(prog) == 1 && r->fbo == pend_clear.fb) {
			pend_clear.on = 0;
			pfx_recs_off(0);        /* round 137: the target keeps what it held */"""),
    # clock reads
    ("""	double t = dp_now();
	if (dp.left <= 0) {""", """	if (dp.left <= 0 && dp.session >= 8) {
		return false;           /* round 137: no clock read (a system call) */
	}
	double t = dp_now();
	if (dp.left <= 0) {"""),
    ("""/* round 128: why a draw could not start or continue a run: eagl.c line of the check, three values */""",
     """/* round 137: the time, read once in 32 draws and after each flush */
static unsigned pfx_tick;
static double
pfx_now(void)
{
	static double t;
	if (pfx_tick++ % 32 == 0) {
		t = dp_now();
	}
	return t;
}

/* round 137: which texture a framebuffer draws into (color 0), from the attach calls */
static struct { void *ctx; GLuint tex[512]; } pf_fbs[4];

static GLuint *
pf_fb_slot(GLint fb)
{
	if (fb <= 0 || fb >= 512) {
		return NULL;
	}
	for (int i = 0; i < 4; i++) {
		if (pf_fbs[i].ctx == sgl_current || pf_fbs[i].ctx == NULL) {
			pf_fbs[i].ctx = sgl_current;
			return &pf_fbs[i].tex[fb];
		}
	}
	return NULL;
}

/* fb is the bound draw framebuffer */
static GLuint
pf_fb_tex(GLint fb)
{
	GLuint *s = pf_fb_slot(fb);
	if (s != NULL && *s != 0) {
		return *s;
	}
	GLint at = 0, nm = 0;
	if (fb <= 0) {
		return 0;
	}
	glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
	    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_TYPE, &at);
	if (at == GL_TEXTURE) {
		glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
		    GL_FRAMEBUFFER_ATTACHMENT_OBJECT_NAME, &nm);
	}
	if (s != NULL && nm > 0) {
		*s = (GLuint)nm;
	}
	return nm > 0 ? (GLuint)nm : 0;
}

/* surfaces the GPU draws into: their seed says nothing about their pixels */
static uint32_t pf_srt[64];
static unsigned pf_nsrt;

static bool
pf_surf_drawn(uint32_t id)
{
	for (unsigned i = 0; i < pf_nsrt && i < 64; i++) {
		if (pf_srt[i] == id) {
			return true;
		}
	}
	return pf_nsrt > 64;
}

/* something is about to be drawn into the bound draw framebuffer fb */
static GLuint
pf_drawn(GLint fb)
{
	GLuint t = pf_fb_tex(fb);
	if (t == 0 || t >= 8192 || pf_rt[t]) {
		return t;
	}
	pf_rt[t] = 1;
	if (tex_src[t].kind != 't' && tex_src[t].surf != 0 && !pf_surf_drawn(tex_src[t].surf)) {
		if (pf_nsrt < 64) {
			pf_srt[pf_nsrt] = tex_src[t].surf;
		}
		pf_nsrt++;              /* over 64: no surface is trusted any more */
	}
	return t;
}

/* round 137: offscreen targets cleared inside the run, with the fingerprint of what they hold */
#define PFX_RECS 4
static struct pfx_rec {
	int on, w, h, n;
	GLint fb;
	GLuint tex;
	uint32_t tver;
	uint64_t h64;
	int used;               /* the run's draw that sampled it, -1: none */
} pfx_rec[PFX_RECS];
/* our copy of one of them */
static struct { GLuint tex, fb; int w, h, valid, off; uint64_t h64; GLint par[8]; } pfx_m;
/* the current draw's one such texture */
static struct { int n, rec, unit; GLint par[8]; } pfx_sm;
static bool pfx_onrun, pfx_redir;
static struct { unsigned recs, lazy, late, copies; } pfx_ms;

static void
pfx_recs_off(GLuint tex)
{
	for (int i = 0; i < PFX_RECS; i++) {
		if (tex == 0 || pfx_rec[i].tex == tex) {
			pfx_rec[i].on = 0;
		}
	}
}

static struct pfx_rec *
pfx_rec_of(GLuint tex)
{
	for (int i = 0; i < PFX_RECS; i++) {
		if (pfx_rec[i].on && pfx_rec[i].tex == tex && tex < 8192 && pfx_rec[i].tver == pf_tver[tex]) {
			return &pfx_rec[i];
		}
	}
	return NULL;
}

/* round 128: why a draw could not start or continue a run: eagl.c line of the check, three values */"""),
    ("""	if (t >= 8192 || t >= TEXSZ_MAX || tex_rt[t] || pf_tbad[t]) {
		return pfx_no(__LINE__, (int)t, t < TEXSZ_MAX ? tex_rt[t] : -1, t < 8192 ? pf_tbad[t] : -1);
	}
	char kind = tex_src[t].kind;
	uint64_t ver = 0;
	if (kind == 't' || kind == 'h') {""", """	struct pfx_rec *rec = t < 8192 && pf_rt[t] ? pfx_rec_of(t) : NULL;
	if (t >= 8192 || t >= TEXSZ_MAX || (rec == NULL && (pf_rt[t] || pf_tbad[t]))) {
		return pfx_no(__LINE__, (int)t, t < 8192 ? pf_rt[t] : -1, t < 8192 ? pf_tbad[t] : -1);
	}
	char kind = rec != NULL ? 'r' : tex_src[t].kind;
	uint64_t ver = 0;
	if (kind == 'r') {
		ver = rec->h64;
	} else if (kind == 't' || kind == 'h') {"""),
    ("""		if (base == NULL || bytes == 0 || bytes > 16384) {
			return pfx_no(__LINE__, (int)t, s != NULL, (int)bytes);
		}
		ver = pfx_hash(IOSurfaceGetSeed(s), base, bytes);""",
     """		if (base == NULL || bytes == 0 || (bytes > 16384 && pf_surf_drawn(IOSurfaceGetID(s)))) {
			return pfx_no(__LINE__, (int)t, s != NULL, (int)bytes);
		}
		if (bytes <= 16384) {
			ver = pfx_hash(IOSurfaceGetSeed(s), base, bytes);
		} else {
			ver = pfx_hash(1469598103934665603ull, &(uint32_t){IOSurfaceGetSeed(s)}, 4);
			for (size_t i = 0; i < 64; i++) {
				ver = pfx_hash(ver, (const uint8_t *)base + (((bytes - 16) / 63 * i) & ~(size_t)15), 16);
			}
		}"""),
    ("""	uint32_t surf = tex_src[t].surf;
	uint16_t w = tex_src[t].w, hh = tex_src[t].h;
	if (kind == 't') {""", """	uint32_t surf = tex_src[t].surf;
	uint16_t w = tex_src[t].w, hh = tex_src[t].h;
	if (kind == 'r') {
		if (par[0] != GL_NEAREST && par[0] != GL_LINEAR) {
			return pfx_no(__LINE__, (int)t, par[0], 0);     /* mipmaps: not followed */
		}
		surf = 0;
		w = (uint16_t)rec->w;
		hh = (uint16_t)rec->h;
		if (pfx_onrun) {
			rec->used = pfx.n;
			pfx_sm.n++;
			pfx_sm.rec = (int)(rec - pfx_rec);
			pfx_sm.unit = unit;
			memcpy(pfx_sm.par, par, sizeof(par));
		}
	}
	if (kind == 't') {"""),
    # the target's copy, taken with the screen's
    ("""/* copy the run's framebuffer, as its first k draws left it (now), into the cache */
static void
pfx_capture(int k, const char *why)
{""", """/* round 137: the bound draw framebuffer fb gets a clear: a target of the run starts over */
static void
pfx_clear_note(GLint fb, GLbitfield mask, const GLfloat cc[4])
{
	GLuint t = (mask & GL_COLOR_BUFFER_BIT) ? pf_drawn(fb) : 0;
	if (t == 0) {
		return;
	}
	pfx_recs_off(t);
	if (pfx.on <= 0 || !pfx.active || !pfx.track || pfx.ctx != sgl_current || fb == pfx.fbo || t >= 8192 ||
	    t >= TEXSZ_MAX || nat_tex[t] || tex_w[t] <= 0 || tex_h[t] <= 0) {
		return;
	}
	GLint sc[4] = {0};
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	if (glIsEnabled(GL_SCISSOR_TEST)) {
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		if (sc[0] > 0 || sc[1] > 0 || sc[0] + sc[2] < (GLint)tex_w[t] || sc[1] + sc[3] < (GLint)tex_h[t]) {
			return;
		}
	}
	if (!(cm[0] && cm[1] && cm[2] && cm[3])) {
		return;
	}
	for (int i = 0; i < PFX_RECS; i++) {
		struct pfx_rec *r = &pfx_rec[i];
		if (r->on) {
			continue;
		}
		*r = (struct pfx_rec){.on = 1, .w = (int)tex_w[t], .h = (int)tex_h[t], .fb = fb, .tex = t,
		    .tver = pf_tver[t], .h64 = 1469598103934665603ull, .used = -1};
		PFX_H(r->h64, r->w);
		PFX_H(r->h64, r->h);
		r->h64 = pfx_hash(r->h64, cc, sizeof(GLfloat) * 4);
		return;
	}
}

/* a draw into another framebuffer inside the run: true when it goes into a followed target */
static bool
pfx_rec_draw(GLint fb, GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLuint t = pf_fb_tex(fb);
	struct pfx_rec *r = t != 0 ? pfx_rec_of(t) : NULL;
	if (r == NULL) {
		return false;
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	uint64_t s = r->n < 64 && r->fb == fb ? pfx_sig(mode, itype, indices, first, count, prog) : 0;
	if (s == 0) {
		r->on = 0;
		return true;
	}
	PFX_H(r->h64, s);
	r->n++;
	pfx_ms.recs++;
	return true;
}

/* keep a copy of the target the first k draws of the run sampled */
static void
pfx_m_capture(int k)
{
	struct pfx_rec *r = NULL;
	for (int i = 0; i < PFX_RECS; i++) {
		struct pfx_rec *c = &pfx_rec[i];
		if (c->on && c->used >= 0 && c->used < k && pfx_rec_of(c->tex) == c && (r == NULL || c->w * c->h > r->w * r->h)) {
			r = c;
		}
	}
	if (r == NULL || pfx_m.off || (pfx_m.valid && pfx_m.h64 == r->h64)) {
		return;
	}
	GLint rfb = 0, dfb = 0, active = GL_TEXTURE0, bound = 0, bits[4] = {0};
	GLboolean cm[4] = {1, 1, 1, 1};
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &rfb);
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &dfb);
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glActiveTexture(GL_TEXTURE0);
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
	(void)glGetError();
	glBindTexture(GL_TEXTURE_2D, r->tex);
	glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_RED_SIZE, &bits[0]);
	glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_ALPHA_SIZE, &bits[1]);
	pfx_m.valid = 0;
	if (bits[0] == 8 && bits[1] == 8) {
		if (pfx_m.tex == 0) {
			glGenTextures(1, &pfx_m.tex);
			glGenFramebuffers(1, &pfx_m.fb);
		}
		glBindTexture(GL_TEXTURE_2D, pfx_m.tex);
		if (pfx_m.w != r->w || pfx_m.h != r->h) {
			glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, r->w, r->h, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
			pfx_m.w = r->w;
			pfx_m.h = r->h;
		}
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
		memset(pfx_m.par, 0, sizeof(pfx_m.par));
		bool sc_on = glIsEnabled(GL_SCISSOR_TEST);
		glGetBooleanv(GL_COLOR_WRITEMASK, cm);
		if (sc_on) {
			glDisable(GL_SCISSOR_TEST);
		}
		glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, pfx_m.fb);
		glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, pfx_m.tex, 0);
		glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)r->fb);
		glBlitFramebuffer(0, 0, r->w, r->h, 0, 0, r->w, r->h, GL_COLOR_BUFFER_BIT, GL_NEAREST);
		glColorMask(cm[0], cm[1], cm[2], cm[3]);
		if (sc_on) {
			glEnable(GL_SCISSOR_TEST);
		}
	}
	GLenum e = glGetError();
	glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)rfb);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)dfb);
	glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
	glActiveTexture((GLenum)active);
	if (bits[0] != 8 || bits[1] != 8 || e != GL_NO_ERROR) {
		pfx_m.off = e != GL_NO_ERROR;
		sweet_drm_log("sweetgl: PFX no copy of target tex %u %dx%d (%d/%d bits, error %#x)", r->tex, r->w, r->h, bits[0],
		    bits[1], e);
		return;
	}
	pfx_m.h64 = r->h64;
	pfx_m.valid = 1;
	pfx_ms.copies++;
	static unsigned told;
	if (told++ < 12) {
		sweet_drm_log("sweetgl: PFX copied target tex %u %dx%d (%d draws), sampled by draw %d of the run", r->tex, r->w,
		    r->h, r->n, r->used);
	}
}

/* sample our copy for this draw; the target's own batch stays pending in Mesa */
static bool
pfx_m_bind(void)
{
	if (!pfx_redir) {
		return false;
	}
	pfx_redir = false;
	struct pfx_rec *r = &pfx_rec[pfx_sm.rec];
	/* only a plain texture: nobody but GL sees that its pixels are late */
	if (tex_src[r->tex].kind == 's' || tex_src[r->tex].kind == 'h' || !sweet_lazy_writer(r->tex)) {
		pfx_ms.late++;          /* already rendered: nothing to save */
		return false;
	}
	static const GLenum pn[8] = {GL_TEXTURE_MIN_FILTER, GL_TEXTURE_MAG_FILTER, GL_TEXTURE_WRAP_S,
	    GL_TEXTURE_WRAP_T, 0x8E42, 0x8E43, 0x8E44, 0x8E45};
	GLint active = GL_TEXTURE0;
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glActiveTexture(GL_TEXTURE0 + (GLenum)pfx_sm.unit);
	glBindTexture(GL_TEXTURE_2D, pfx_m.tex);
	if (memcmp(pfx_m.par, pfx_sm.par, sizeof(pfx_m.par)) != 0) {
		for (int i = 0; i < 8; i++) {
			glTexParameteri(GL_TEXTURE_2D, pn[i], pfx_sm.par[i]);
		}
		memcpy(pfx_m.par, pfx_sm.par, sizeof(pfx_m.par));
	}
	glActiveTexture((GLenum)active);
	pfx_ms.lazy++;
	return true;
}

static void
pfx_m_unbind(bool on)
{
	if (!on) {
		return;
	}
	GLint active = GL_TEXTURE0;
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glActiveTexture(GL_TEXTURE0 + (GLenum)pfx_sm.unit);
	glBindTexture(GL_TEXTURE_2D, unit_held[pfx_sm.unit]);
	glActiveTexture((GLenum)active);
}

/* copy the run's framebuffer, as its first k draws left it (now), into the cache */
static void
pfx_capture(int k, const char *why)
{"""),
    ("""	pfx.last_capture = t;
	GLint rfb = 0,""", """	pfx.last_capture = t;
	pfx_m_capture(k);
	GLint rfb = 0,"""),
    ("""	double t = dp_now();
	if (t < pfx.next_log) {""", """	double t = pfx_now();
	if (t < pfx.next_log) {"""),
    ("""		pfx.runs = pfx.broken = pfx.captures = pfx.replays = pfx.hidden = pfx.ncov = pfx.nsigf = 0;""",
     """		sweet_drm_log("sweetgl: PFX targets: %u draws followed, copy %s %dx%d (%u taken), %u times instead of the target, "
		    "%u too late; %u surfaces drawn into; %u batches dropped by clears (%u waiting)", pfx_ms.recs,
		    pfx_m.valid ? "valid" : "none", pfx_m.w, pfx_m.h, pfx_ms.copies, pfx_ms.lazy, pfx_ms.late, pf_nsrt,
		    sweet_clear_dropped, sweet_lazy_dropped);
		sweet_clear_dropped = sweet_lazy_dropped = 0;
		memset(&pfx_ms, 0, sizeof(pfx_ms));
		pfx.runs = pfx.broken = pfx.captures = pfx.replays = pfx.hidden = pfx.ncov = pfx.nsigf = 0;"""),
    ("""	pfx.active = 0;
	if (pfx.replayed || pfx.n < PFX_MIN) {
		return;
	}
	if (capture && pfx.match && pfx.track && pfx.n == pfx.hn[pfx.slot]) {
		pfx_capture(pfx.n, "whole run");
	}""", """	pfx.active = 0;
	if (pfx.replayed || pfx.n < PFX_MIN) {
		pfx_recs_off(0);
		return;
	}
	if (capture && pfx.match && pfx.track && pfx.n == pfx.hn[pfx.slot]) {
		pfx_capture(pfx.n, "whole run");
	}
	pfx_recs_off(0);"""),
    ("""	if (pfx.on <= 0) {
		return false;
	}
	if (pfx.nprobe < 24""", """	pfx_redir = false;
	pfx_onrun = false;
	pfx_sm.n = 0;
	if (pfx.on <= 0) {
		return false;
	}
	if (pfx.nprobe < 24"""),
    ("""pfx.adopt >= 4 || dp_now() - pfx.ctx_last < 2.0) {""", """pfx.adopt >= 4 || pfx_now() - pfx.ctx_last < 2.0) {"""),
    ("""		pfx.tex = pfx.cfb = pfx.prog = 0;       /* the other context's names, left there */""",
     """		pfx.tex = pfx.cfb = pfx.prog = 0;       /* the other context's names, left there */
		pfx_m.tex = pfx_m.fb = 0;
		pfx_m.w = pfx_m.h = pfx_m.valid = 0;
		pfx_recs_off(0);"""),
    ("""		pfx.ctx_last = dp_now();""", """		pfx.ctx_last = pfx_now();"""),
    ("""	bool on_run = pfx.active && pfx.track && fbo == pfx.fbo;
	if (!on_run && !sweet_cover.valid) {""", """	bool on_run = pfx.active && pfx.track && fbo == pfx.fbo;
	if (!on_run && pfx.active && pfx.track && pfx_rec_draw(fbo, mode, itype, indices, first, count)) {
		return false;
	}
	if (!on_run && !sweet_cover.valid) {"""),
    ("""	uint64_t s = pfx_sig(mode, itype, indices, first, count, prog);
	if (cover) {""", """	pfx_onrun = on_run && !cover;
	uint64_t s = pfx_sig(mode, itype, indices, first, count, prog);
	pfx_onrun = false;
	if (s != 0 && pfx_sm.n == 1 && pfx_m.valid) {
		struct pfx_rec *r = &pfx_rec[pfx_sm.rec];
		pfx_redir = r->on && r->h64 == pfx_m.h64 && r->w == pfx_m.w && r->h == pfx_m.h;
	}
	if (cover) {"""),
    ("""		pfx.tex = pfx.cfb = pfx.prog = 0;
		pfx.active = pfx.qvalid = 0;""", """		pfx.tex = pfx.cfb = pfx.prog = 0;
		pfx_m.tex = pfx_m.fb = 0;
		pfx_m.w = pfx_m.h = pfx_m.valid = 0;
		pfx_recs_off(0);
		pfx.active = pfx.qvalid = 0;"""),
    # what is drawn into, and the draw itself
    ("""	bool as_set = sgl_auto_scissor(0, NULL, first, count);""",
     """	pf_draw_note();
	bool as_set = sgl_auto_scissor(0, NULL, first, count);"""),
    ("""	bool as_set = sgl_auto_scissor(type, indices, 0, count);""",
     """	pf_draw_note();
	bool as_set = sgl_auto_scissor(type, indices, 0, count);"""),
    ("""	fm_draw(mode, first, count, 0, NULL, false);
	sweet_cover.valid = 0;""", """	bool pm_on = pfx_m_bind();
	fm_draw(mode, first, count, 0, NULL, false);
	pfx_m_unbind(pm_on);
	sweet_cover.valid = 0;"""),
    ("""	fm_draw(mode, 0, count, type, indices, true);
	sweet_cover.valid = 0;""", """	bool pm_on = pfx_m_bind();
	fm_draw(mode, 0, count, type, indices, true);
	pfx_m_unbind(pm_on);
	sweet_cover.valid = 0;"""),
    ("""		sgl_skip_draw = false;
		SGL_POST(65);""", """		sgl_skip_draw = false;
		pfx_recs_off(0);
		SGL_POST(65);"""),
    ("""		sgl_skip_draw = false;
		SGL_POST(67);""", """		sgl_skip_draw = false;
		pfx_recs_off(0);
		SGL_POST(67);"""),
    ("""void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{""", """/* round 137: the draw's target is no longer an upload */
static void
pf_draw_note(void)
{
	GLint fb = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	pf_drawn(fb);
}

void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{"""),
    ("""	if (texture < TEXSZ_MAX) {
		tex_rt[texture] = 1;
	}
	nat_apply(rctx);        /* the bound""", """	if (texture < TEXSZ_MAX) {
		tex_rt[texture] = 1;
	}
	if (attachment == GL_COLOR_ATTACHMENT0) {
		GLint afb = fb;
		if (target == GL_READ_FRAMEBUFFER) {
			glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &afb);
		}
		GLuint *s = pf_fb_slot(afb);
		if (s != NULL) {
			*s = texture;
		}
		for (int i = 0; i < PFX_RECS; i++) {
			if (pfx_rec[i].fb == afb) {
				pfx_rec[i].on = 0;
			}
		}
	}
	nat_apply(rctx);        /* the bound"""),
    ("""	WTRACE("Clear fb %d mask %#x color""", """	pfx_clear_note(fb, mask, cc);
	WTRACE("Clear fb %d mask %#x color"""),
    ("""		pfx_fb_change(df, 1);
		pend_clear_before_copy(nm, "blit");""", """		pfx_fb_change(df, 1);
		pfx_recs_off(pf_drawn(df));
		pend_clear_before_copy(nm, "blit");"""),
    ("""	pfx_fb_change(0, 2);    /* round 131: the frame goes to the display: the run ends here */""",
     """	pfx_fb_change(0, 2);    /* round 131: the frame goes to the display: the run ends here */
	pfx_tick = 0;"""),
])


# Round 138 (speed): CA's GL calls run on a worker thread (worker.h,
# gen-worker.py). The display thread spent ~40 ms of CPU per swipe frame,
# ~18 ms of it in here. CA gets sgw_fill's table; the EAGL methods that
# touch GL go to the worker too, so contexts are only ever current there.
edit('eagl.c', [
    ("""#include "sweetgl.h"
""", """#include "sweetgl.h"
#include "sgw.h"
"""),
    ("""static id
m_init(id self, SEL cmd, NSUInteger api, id props)
{
	struct sweetgl_ctx *ctx = api >= 2 && sweetgl_init() ? sweetgl_create((int)api, NULL) : NULL;""",
     """/* round 138: these run on the worker */
static void
gw_create(void *p)
{
	struct { int api; struct sweetgl_ctx *ctx; } *a = p;
	a->ctx = sweetgl_init() ? sweetgl_create(a->api, NULL) : NULL;
}

static void
gw_destroy(void *p)
{
	struct sgl_context *c = p;
	pfx_ctx_gone(c);
	if (sgl_current == c) {
		sgl_bind(NULL);
	}
	sweetgl_destroy(c->ctx);
}

static void
gw_unbind(void *p)
{
	(void)p;
	if (sgl_current) {
		sgl_bind(NULL);
	}
}

struct gw_surf {
	struct sgl_context *c;
	IOSurfaceRef s;
	GLenum target, format, type;
	uint32_t plane;
	const char *why;
	bool attach, ok;
};

static void
gw_surface(void *p)
{
	struct gw_surf *a = p;
	SGL_CUR(a->c);
	if (a->attach) {
		pfx_fb_change(0, 2);
	}
	a->ok = bind_surface(a->s, SGL_TGT(a->target), a->format, a->type, a->plane, a->why);
}

static id
m_init(id self, SEL cmd, NSUInteger api, id props)
{
	struct { int api; struct sweetgl_ctx *ctx; } mk = {(int)api, NULL};
	if (api >= 2) {
		sgw_call(gw_create, &mk);
	}
	struct sweetgl_ctx *ctx = mk.ctx;"""),
    ("""		memcpy(c->disp, sgl_dispatch, sizeof(c->disp));""", """		sgw_fill(c->disp);"""),
    ("""	pfx_ctx_gone(c);
	if (sgl_current == c) {
		sgl_bind(NULL);
	}
	sweetgl_destroy(c->ctx);
	free(c);
	/* EAGLContext's""", """	sgw_call(gw_destroy, c);
	sgw_ctx_gone(c);
	free(c);
	/* EAGLContext's"""),
    ("""	SGL_CUR(c);
	return bind_surface(s, SGL_TGT((GLenum)target), (GLenum)format, (GLenum)type, plane, "texImageIOSurface");""",
     """	struct gw_surf a = {c, s, (GLenum)target, (GLenum)format, (GLenum)type, plane, "texImageIOSurface", false, false};
	sgw_call(gw_surface, &a);
	return a.ok;"""),
    ("""	SGL_CUR(c);
	pfx_fb_change(0, 2);
	return bind_surface(s, SGL_TGT((GLenum)target), 0, 0, 0, "attachImage");""",
     """	struct gw_surf a = {c, s, (GLenum)target, 0, 0, 0, "attachImage", true, false};
	sgw_call(gw_surface, &a);
	return a.ok;"""),
    ("""	if (c) {
		sgl_bind(c);
		current_eagl = eagl;
		return YES;
	}
	if (sgl_current) {
		sgl_bind(NULL);
	}
	current_eagl = nil;""", """	if (c) {
		current_eagl = eagl;    /* its calls make it current on the worker */
		return YES;
	}
	if (current_eagl) {
		sgw_call(gw_unbind, NULL);
	}
	current_eagl = nil;"""),
])


# Round 139 (speed): the cached start of a frame may grow. Round 138: after
# one zoom the cache held the 4 draws before the masked layer; every later
# frame matched them, was replayed and not looked at any further, so the
# rest of the wallpaper was drawn in every frame. A replayed run is compared
# on now and a longer common start replaces the cache. When a run differs
# right where the cache ends, 7 of 8 such runs stop there (fingerprints cost
# CPU); the 8th, and the first 6 after a capture, refresh the history.
edit('eagl.c', [
    ("""	int lastslot;
	double ctx_last;""", """	int lastslot;
	int nosave;             /* round 139: the rest of this run is not looked at */
	unsigned ends, grown;
	double ctx_last;"""),
    ("""	if (pfx.replayed || pfx.n < PFX_MIN) {
		pfx_recs_off(0);
		return;
	}
	if (capture && pfx.match &&""", """	if (pfx.nosave || pfx.n < PFX_MIN) {
		pfx_recs_off(0);
		return;
	}
	if (capture && !pfx.replayed && pfx.match &&"""),
    ("""		pfx.replayed = 0;
		pfx.fbo = fbo;""", """		pfx.replayed = 0;
		pfx.nosave = 0;
		pfx.fbo = fbo;"""),
    ("""		if (pfx.match) {
			pfx_capture(i, "longest run kept");""", """		if (pfx.match && !pfx.replayed) {
			pfx_capture(i, "longest run kept");"""),
    ("""		if (i >= PFX_MIN) {
			pfx_capture(i, "start of the run seen twice");
		}
	}""", """		if (i >= PFX_MIN && (!pfx.replayed || i > pfx.qn)) {
			pfx.grown += pfx.replayed != 0;
			pfx_capture(i, pfx.replayed ? "longer start of the run seen twice" : "start of the run seen twice");
		}
		if (pfx.replayed && i == pfx.qn && ++pfx.ends > 6 && pfx.ends % 8 != 0) {
			pfx.track = 0;
			pfx.nosave = 1;
			return false;
		}
	}"""),
    ("""		pfx.replayed = 1;
		pfx.track = 0;
		return true;""", """		pfx.replayed = 1;
		return true;"""),
    ("""	pfx.qn = k;
	pfx.qvalid = 1;""", """	pfx.qn = k;
	pfx.ends = 0;
	pfx.qvalid = 1;"""),
    # what the slow passes on big offscreen targets are made of (SPIKE lines)
    ("""/* round 137: the draw's target is no longer an upload */""", """/* round 139: the draw just made, for the SPIKE line of its pass; screen passes are known already */
static void
pd_note(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[2] * vp[3] < 1000000 || (vp[2] == 1080 && vp[3] == 1920)) {
		return;
	}
	struct sweet_passdraw *t = &sweet_passdraw[sweet_draw_uid % SWEET_PASSDRAWS];
	if (t->uid != sweet_draw_uid) {
		t->uid = sweet_draw_uid;
		t->n = 0;
	}
	if (t->n < SWEET_PASSDRAW_N) {
		struct sweet_pd *d = &t->d[t->n];
		GLint prog = 0, box[4] = {0};
		glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
		(void)dp_bbox(itype, indices, first, count, box);
		GLuint x = unit_held[0];
		*d = (struct sweet_pd){.prog = (uint16_t)prog, .x = (int16_t)box[0], .y = (int16_t)box[1], .w = (uint16_t)box[2],
		    .h = (uint16_t)box[3], .blend = glIsEnabled(GL_BLEND), .fn = (uint8_t)(prog > 0 ? prog_texfn_kind(prog) : 0),
		    .tw = x < TEXSZ_MAX ? tex_w[x] : 0, .th = x < TEXSZ_MAX ? tex_h[x] : 0};
	}
	t->n++;
}

/* round 137: the draw's target is no longer an upload */"""),
    ("""	fm_draw(mode, first, count, 0, NULL, false);
	pfx_m_unbind(pm_on);""", """	fm_draw(mode, first, count, 0, NULL, false);
	pfx_m_unbind(pm_on);
	pd_note(0, NULL, first, count);"""),
    ("""	fm_draw(mode, 0, count, type, indices, true);
	pfx_m_unbind(pm_on);""", """	fm_draw(mode, 0, count, type, indices, true);
	pfx_m_unbind(pm_on);
	pd_note(type, indices, 0, count);"""),
])


# Round 140 (speed, widgets): a widget's backdrop blur (Batteries) reads the
# screen right after the wallpaper is drawn. That read ended the screen's
# pass: store, and preload for the icons (~5.8 ms of the ~36 ms frame). Just
# after a replay the screen holds what the cache holds (pfx_clean: its
# texture, until anything else is drawn there), so draws into other targets
# that sample it get the cache's texture and the screen's pass goes on.
edit('eagl.c', [
    ("""static bool pfx_onrun, pfx_redir;""", """static bool pfx_onrun, pfx_redir;
static GLuint pfx_clean;        /* round 140: the screen's texture while it equals the cache */
static unsigned pfx_cleans;"""),
    ("""	GLuint t = pf_fb_tex(fb);
	if (t == 0 || t >= 8192 || pf_rt[t]) {
		return t;
	}""", """	GLuint t = pf_fb_tex(fb);
	if (t == pfx_clean) {
		pfx_clean = 0;
	}
	if (t == 0 || t >= 8192 || pf_rt[t]) {
		return t;
	}"""),
    # pf_drawn comes before the declarations of round 137's cache state
    ("""/* something is about to be drawn into the bound draw framebuffer fb */""", """static GLuint pfx_clean;
/* something is about to be drawn into the bound draw framebuffer fb */"""),
    ("""static void
pfx_recs_off(GLuint tex)
{""", """static void
pfx_recs_off(GLuint tex)
{
	if (tex == 0 || tex == pfx_clean) {
		pfx_clean = 0;
	}"""),
    ("""	pfx_blit();
	pfx.replays++;""", """	pfx_blit();
	{
		GLuint t = pf_fb_tex(pfx.fbo);
		pfx_clean = pfx.qvalid && t > 0 && t < TEXSZ_MAX && !tex_argb[t] ? t : 0;
	}
	pfx.replays++;"""),
    ("""static void
pfx_m_unbind(bool on)
{""", """static const GLenum pfx_pn[8] = {GL_TEXTURE_MIN_FILTER, GL_TEXTURE_MAG_FILTER, GL_TEXTURE_WRAP_S, GL_TEXTURE_WRAP_T,
    0x8E42, 0x8E43, 0x8E44, 0x8E45};

/* round 140: this draw's units that hold the screen's texture get the cache's: a bit per unit */
static unsigned
pfx_c_bind(void)
{
	if (pfx_clean == 0 || pfx.on <= 0 || pfx.ctx != sgl_current) {
		return 0;
	}
	unsigned units = 0;
	for (int u = 0; u < 8; u++) {
		units |= unit_held[u] == pfx_clean ? 1u << u : 0;
	}
	GLint fb = 0, active = GL_TEXTURE0, par[8];
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	if (units == 0 || fb == pfx.fbo) {
		return 0;
	}
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	for (int u = 0; u < 8; u++) {
		if (!(units >> u & 1)) {
			continue;
		}
		glActiveTexture(GL_TEXTURE0 + (GLenum)u);
		for (int i = 0; i < 8; i++) {
			glGetTexParameteriv(GL_TEXTURE_2D, pfx_pn[i], &par[i]);
		}
		if (par[0] != GL_NEAREST && par[0] != GL_LINEAR) {
			units &= ~(1u << u);    /* mipmaps: the cache has none */
			continue;
		}
		glBindTexture(GL_TEXTURE_2D, pfx.tex);
		for (int i = 0; i < 8; i++) {
			glTexParameteri(GL_TEXTURE_2D, pfx_pn[i], par[i]);
		}
	}
	glActiveTexture((GLenum)active);
	pfx_cleans += units != 0;
	return units;
}

static void
pfx_c_unbind(unsigned units)
{
	if (units == 0) {
		return;
	}
	static const GLint own[8] = {GL_NEAREST, GL_NEAREST, GL_CLAMP_TO_EDGE, GL_CLAMP_TO_EDGE, GL_RED, GL_GREEN, GL_BLUE,
	    GL_ALPHA};
	GLint active = GL_TEXTURE0;
	bool reset = false;
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	for (int u = 0; u < 8; u++) {
		if (!(units >> u & 1)) {
			continue;
		}
		glActiveTexture(GL_TEXTURE0 + (GLenum)u);
		for (int i = 0; !reset && i < 8; i++) {
			glTexParameteri(GL_TEXTURE_2D, pfx_pn[i], own[i]);
		}
		reset = true;
		glBindTexture(GL_TEXTURE_2D, unit_held[u]);
	}
	glActiveTexture((GLenum)active);
}

static void
pfx_m_unbind(bool on)
{"""),
    ("""	fm_draw(mode, first, count, 0, NULL, false);
	pfx_m_unbind(pm_on);""", """	unsigned pc_on = pfx_c_bind();
	fm_draw(mode, first, count, 0, NULL, false);
	pfx_c_unbind(pc_on);
	pfx_m_unbind(pm_on);"""),
    ("""	fm_draw(mode, 0, count, type, indices, true);
	pfx_m_unbind(pm_on);""", """	unsigned pc_on = pfx_c_bind();
	fm_draw(mode, 0, count, type, indices, true);
	pfx_c_unbind(pc_on);
	pfx_m_unbind(pm_on);"""),
    # a run cut at the same draw as the last one (the widget's blur is a
    # texture without a fingerprint): its longer start replaces the cache too.
    # Not at the end of a frame: a resting screen would be kept with its icons.
    ("""		pfx.broken++;
		pfx_end(true);""", """		pfx.broken++;
		if (pfx.active && pfx.track && pfx.match && pfx.replayed && pfx.n > pfx.qn && pfx.n == pfx.hn[pfx.slot]) {
			pfx.grown++;
			pfx_capture(pfx.n, "longer start of a cut run seen twice");
		}
		pfx_end(true);"""),
    ("""	pfx.last_capture = t;
	pfx_m_capture(k);""", """	pfx.last_capture = t;
	pfx_clean = 0;          /* the cache changes */
	pfx_m_capture(k);"""),
    ("""		    "%u too late; %u surfaces drawn into; %u batches dropped by clears (%u waiting)", pfx_ms.recs,""",
     """		    "%u too late; %u surfaces drawn into; %u batches dropped by clears (%u waiting); screen read from the cache %u "
		    "times", pfx_ms.recs,"""),
    ("""		    sweet_clear_dropped, sweet_lazy_dropped);""", """		    sweet_clear_dropped, sweet_lazy_dropped, pfx_cleans);
		pfx_cleans = 0;"""),
])


# Round 141 (speed): three cached starts instead of one. When a page came to
# rest, the cache grew over its icons (12 and 27 draws) and the 10 draws every
# swipe needs were gone: the next swipe and each way to App Library drew the
# wallpaper in full again and copied it (65-72 ms frames). A new start now
# replaces the one that is used least, never the one this frame was drawn from.
edit('eagl.c', [
    ("""/* round 137: the time, read once in 32 draws and after each flush */""", """/* round 141: the cached starts; the current one's texture, framebuffer and draws are in pfx, hits always here */
#define PFX_ENTS 3
static GLuint pfx_clean;
static struct pfx_ent {
	GLuint tex, cfb;
	int qn, qvalid;
	unsigned hits;
	uint64_t q[PFX_MAX];
} pfx_e[PFX_ENTS];
static int pfx_ei;

static void
pfx_to(int k)
{
	if (k == pfx_ei) {
		return;
	}
	struct pfx_ent *a = &pfx_e[pfx_ei], *b = &pfx_e[k];
	a->tex = pfx.tex;
	a->cfb = pfx.cfb;
	a->qn = pfx.qn;
	a->qvalid = pfx.qvalid;
	memcpy(a->q, pfx.q, sizeof(a->q));
	pfx.tex = b->tex;
	pfx.cfb = b->cfb;
	pfx.qn = b->qn;
	pfx.qvalid = b->qvalid;
	memcpy(pfx.q, b->q, sizeof(b->q));
	pfx_ei = k;
	pfx_clean = 0;
}

/* the cached start that is exactly the run's first n draws, -1: none */
static int
pfx_find(int n)
{
	size_t l = sizeof(uint64_t) * (size_t)n;
	if (pfx.qvalid && pfx.qn == n && memcmp(pfx.q, pfx.cur, l) == 0) {
		return pfx_ei;
	}
	for (int i = 0; i < PFX_ENTS; i++) {
		if (i != pfx_ei && pfx_e[i].qvalid && pfx_e[i].qn == n && memcmp(pfx_e[i].q, pfx.cur, l) == 0) {
			return i;
		}
	}
	return -1;
}

/* where a new start goes: a free place, else the least used one (not the one replayed in this run) */
static void
pfx_place(void)
{
	int v = -1;
	for (int i = 0; i < PFX_ENTS; i++) {
		if (i == pfx_ei && pfx.replayed) {
			continue;
		}
		if (!(i == pfx_ei ? pfx.qvalid : pfx_e[i].qvalid)) {
			v = i;
			break;
		}
		if (v < 0 || pfx_e[i].hits < pfx_e[v].hits) {
			v = i;
		}
	}
	for (int i = 0; i < PFX_ENTS; i++) {
		pfx_e[i].hits /= 2;     /* an old wallpaper's start does not stay for good */
	}
	pfx_e[v].hits = 0;
	pfx_to(v);
}

/* round 137: the time, read once in 32 draws and after each flush */"""),
    ("""	if (pfx.qvalid && pfx.qn == k && memcmp(pfx.q, pfx.cur, sizeof(uint64_t) * (size_t)k) == 0) {
		return;
	}""", """	if (pfx_find(k) >= 0) {
		return;
	}"""),
    ("""	pfx_clean = 0;          /* the cache changes */
	pfx_m_capture(k);""", """	pfx_m_capture(k);
	pfx_place();
	pfx_clean = 0;          /* the cache changes */"""),
    ("""	if (pfx.qvalid && pfx.n == pfx.qn && memcmp(pfx.cur, pfx.q, sizeof(uint64_t) * (size_t)pfx.n) == 0) {
		pfx.replayed = 1;""", """	int e = pfx_find(pfx.n);
	if (e >= 0) {
		if (pfx.replayed && pfx_e[pfx_ei].hits > 0) {
			pfx_e[pfx_ei].hits--;   /* a longer start hides the one replayed before it */
		}
		pfx_to(e);
		pfx_e[e].hits++;
		pfx.replayed = 1;"""),
    ("""		pfx.tex = pfx.cfb = pfx.prog = 0;       /* the other context's names, left there */""",
     """		pfx.tex = pfx.cfb = pfx.prog = 0;       /* the other context's names, left there */
		memset(pfx_e, 0, sizeof(pfx_e));
		pfx_ei = 0;"""),
    ("""		pfx.ctx = NULL;
		pfx.tex = pfx.cfb = pfx.prog = 0;
""", """		pfx.ctx = NULL;
		pfx.tex = pfx.cfb = pfx.prog = 0;
		memset(pfx_e, 0, sizeof(pfx_e));
		pfx_ei = 0;
"""),
    ("""		pfx_cleans = 0;
		sweet_clear_dropped""", """		pfx_cleans = 0;
		{
			int qn[PFX_ENTS];
			for (int i = 0; i < PFX_ENTS; i++) {
				qn[i] = i == pfx_ei ? (pfx.qvalid ? pfx.qn : 0) : pfx_e[i].qvalid ? pfx_e[i].qn : 0;
			}
			sweet_drm_log("sweetgl: PFX starts kept: %d %d %d draws, used %u %u %u times", qn[0], qn[1], qn[2],
			    pfx_e[0].hits, pfx_e[1].hits, pfx_e[2].hits);
		}
		sweet_clear_dropped"""),
])


# Round 142 (speed): the copy of the masked wallpaper layer was only taken
# together with a cached start. A folder's layer replaced it, and with three
# starts kept (round 141) nothing took it again: every swipe frame drew the
# layer (~7 ms). Now a followed target that is sampled with the same content
# in a second run is copied, when the copy has not been used for a while.
edit('eagl.c', [
    ("""static void
pfx_m_capture(int k)
{
	struct pfx_rec *r = NULL;""", """static void pfx_m_copy(struct pfx_rec *r);
static unsigned pfx_run;        /* round 142: runs, never reset */
static double pfx_m_hit = -1e9; /* when the copy was last right for a draw */

/* round 142: target r is sampled by the run's draw and is not what the copy holds */
static void
pfx_m_miss(struct pfx_rec *r)
{
	static struct { uint64_t h64; unsigned run; } miss[4];
	static unsigned next;
	static double last = -1e9;
	for (int i = 0; i < 4; i++) {
		if (miss[i].h64 != r->h64 || miss[i].run == 0) {
			continue;
		}
		if (miss[i].run == pfx_run) {
			return;
		}
		bool again = pfx_run - miss[i].run <= 8;
		miss[i].run = pfx_run;
		double t = dp_now();
		if (again && t - pfx_m_hit > 0.25 && t - last > 0.25) {
			last = t;
			pfx_m_copy(r);
		}
		return;
	}
	miss[next].h64 = r->h64;
	miss[next].run = pfx_run;
	next = (next + 1) % 4;
}

static void
pfx_m_capture(int k)
{
	struct pfx_rec *r = NULL;"""),
    ("""	if (r == NULL || pfx_m.off || (pfx_m.valid && pfx_m.h64 == r->h64)) {
		return;
	}""", """	if (r != NULL) {
		pfx_m_copy(r);
	}
}

static void
pfx_m_copy(struct pfx_rec *r)
{
	if (pfx_m.off || (pfx_m.valid && pfx_m.h64 == r->h64)) {
		return;
	}"""),
    ("""	if (s != 0 && pfx_sm.n == 1 && pfx_m.valid) {
		struct pfx_rec *r = &pfx_rec[pfx_sm.rec];
		pfx_redir = r->on && r->h64 == pfx_m.h64 && r->w == pfx_m.w && r->h == pfx_m.h;
	}""", """	if (s != 0 && pfx_sm.n == 1) {
		struct pfx_rec *r = &pfx_rec[pfx_sm.rec];
		pfx_redir = pfx_m.valid && r->on && r->h64 == pfx_m.h64 && r->w == pfx_m.w && r->h == pfx_m.h;
		if (pfx_redir) {
			pfx_m_hit = pfx_now();
		} else if (r->on && on_run && !cover) {
			pfx_m_miss(r);
		}
	}"""),
    ("""		pfx.runs++;""", """		pfx.runs++;
		pfx_run++;"""),
])

# Round 142: three more DRAWPROF sessions from 236 s on, when the test script
# swipes to App Library a second time (after the measured phases).
edit('eagl.c', [
    ("""	if (dp.left <= 0 && dp.session >= 8) {
		return false;           /* round 137: no clock read (a system call) */
	}""", """	if (dp.left <= 0 && dp.session >= 8) {
		static unsigned k;
		if (dp.session >= 11 || ++k % 64 != 0) {
			return false;           /* round 137: no clock read (a system call) */
		}
		dp.next = dp.next < 236.0 ? 236.0 : dp.next;
	}"""),
    ("""vp[3] != 1920 || dp.session >= 8 || t < dp.next) {""", """vp[3] != 1920 || dp.session >= 11 || t < dp.next) {"""),
    ("""		dp.next = t + 6.0;""", """		dp.next = t + (dp.session > 8 ? 2.3 : 6.0);"""),
])


# Round 143 (measuring): 5-10 screen passes per 2 s of swiping take ~32 ms
# (67 draws, preloaded) where the others take 8-12: frames whose wallpaper is
# not taken from the cache. PFX says each reason only once per program, so
# every such frame now tells its first screen draws, their boxes and scissor.
edit('eagl.c', [
    ("""/* the content of framebuffer fb (how 1) or of any (how 2) is about to change otherwise than by a draw */""",
     """/* round 143: the frame's first draws on the screen, told when nothing of it came from the cache */
#define PN_N 7
static struct {
	int n, draws, runs, replays, best, other, df[8];        /* df: round 154, 1 + the last run's first draw unlike a kept start */
	struct { GLint prog, count, blend, sc[5], box[4], cover; } d[PN_N];
	unsigned told;
	double last;
} pn;

static void
pn_draw(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLint vp[4] = {0};
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[2] != 1080 || vp[3] != 1920) {
		return;
	}
	pn.draws++;
	pn.other += pfx.ctx != NULL && pfx.ctx != sgl_current;
	if (pn.n >= PN_N || pn.told >= 60) {
		return;
	}
	int k = pn.n++;
	memset(&pn.d[k], 0, sizeof(pn.d[k]));
	glGetIntegerv(GL_CURRENT_PROGRAM, &pn.d[k].prog);
	pn.d[k].count = count;
	pn.d[k].blend = glIsEnabled(GL_BLEND);
	pn.d[k].sc[4] = glIsEnabled(GL_SCISSOR_TEST);
	glGetIntegerv(GL_SCISSOR_BOX, pn.d[k].sc);
	pn.d[k].cover = sweet_cover.valid;
	(void)dp_bbox(itype, indices, first, count, pn.d[k].box);
}

static void
pn_end(void)
{
	if (pn.draws >= 30 && pn.replays == 0 && pn.told < 60) {
		double t = dp_now();
		if (t > 183.0 && t - pn.last > 0.12) {        /* the measured phases start at ~184 s */
			char l[700] = "";
			pn.last = t;
			pn.told++;
			for (int i = 0; i < pn.n; i++) {
				size_t o = strlen(l);
				snprintf(l + o, sizeof(l) - o, " | p%d n%d b%d c%d %d,%d %dx%d", pn.d[i].prog, pn.d[i].count, pn.d[i].blend,
				    pn.d[i].cover, pn.d[i].box[0], pn.d[i].box[1], pn.d[i].box[2], pn.d[i].box[3]);
				if (pn.d[i].sc[4]) {
					o = strlen(l);
					snprintf(l + o, sizeof(l) - o, " sc %d,%d %dx%d", pn.d[i].sc[0], pn.d[i].sc[1], pn.d[i].sc[2],
					    pn.d[i].sc[3]);
				}
			}
			sweet_drm_log("sweetgl: PFX MISSED frame at %.1f s: %d screen draws, %d runs, %d draws of a kept start, %d in "
			    "another context%s", t, pn.draws, pn.runs, pn.best, pn.other, l);
		}
	}
	pn.n = pn.draws = pn.runs = pn.replays = pn.best = pn.other = 0;
}

/* the content of framebuffer fb (how 1) or of any (how 2) is about to change otherwise than by a draw */"""),
    ("""	if (pfx.on > 0 && pfx.active && (how == 2 || fb == pfx.fbo)) {""", """	if (how == 2) {
		pn_end();
	}
	if (pfx.on > 0 && pfx.active && (how == 2 || fb == pfx.fbo)) {"""),
    ("""	pfx_sm.n = 0;
	if (pfx.on <= 0) {
		return false;
	}""", """	pfx_sm.n = 0;
	if (pfx.on <= 0) {
		return false;
	}
	pn_draw(itype, indices, first, count);"""),
    ("""		pfx_run++;""", """		pfx_run++;
		pn.runs++;"""),
    ("""	pfx.cur[pfx.n++] = s;""", """	pfx.cur[pfx.n++] = s;
	for (int x = 0; x < PFX_ENTS; x++) {
		const uint64_t *q = x == pfx_ei ? pfx.q : pfx_e[x].q;
		if ((x == pfx_ei ? pfx.qvalid : pfx_e[x].qvalid) && pfx.n > pn.best && pfx.n <= (x == pfx_ei ? pfx.qn : pfx_e[x].qn) &&
		    q[pfx.n - 1] == s) {
			pn.best = pfx.n;
		}
	}"""),
    ("""	pfx.replays++;
	pfx.hidden""", """	pfx.replays++;
	pn.replays++;
	pfx.hidden"""),
])


# Round 144 (speed): targets whose old content nobody needs (LZ). r142: the
# masked wallpaper layer came from its copy in 111 frames per 10 s, but Mesa
# dropped its own batch only 30 times. CA draws a 48x48 corner (a widget's
# blur) into the same pooled 1194x1164 texture next, without a clear, so the
# layer (~7.6 ms) had to be rendered under it. And a target that CA clears in
# full and then draws one small thing into was cleared, and stored, in full
# (1.6-1.9 ms: ~90 times per swipe phase, 253 in the App Library one).
# Now, when the first draw after either is small, the batch is dropped (the
# clear is not made) and only the area around the draw is put back, from the
# copy or as the clear colour. The rest follows when something may read it:
# a draw that samples outside that area (its texture coordinates are looked
# at), a copy, a read back, an upload, or once draws cover half the target.
edit('eagl.c', [
    ("""static void pfx_recs_off(unsigned tex);         /* round 137 (adapt.py): 0: all */""",
     """static void pfx_recs_off(unsigned tex);         /* round 137 (adapt.py): 0: all */
static bool lz_clear(unsigned mask, const float cc[4], bool sc_on, const int sc[4]);    /* round 144 (above the GL headers: plain types) */
static void lz_touch(unsigned tex);       /* its whole content is about to be read or changed (0: any texture's) */
static void lz_touch_read_fb(void);"""),
    # held clears and direct ones
    ("""	glClear(pend_clear.mask);
	glClearColor(cc[0], cc[1], cc[2], cc[3]);""", """	if (!lz_clear(pend_clear.mask, pend_clear.cc, pend_clear.sc_on, pend_clear.sc)) {
		glClear(pend_clear.mask);
	}
	glClearColor(cc[0], cc[1], cc[2], cc[3]);"""),
    ("""	glClear(mask);
	SGL_POST(10);
}""", """	if (!lz_clear(mask, cc, glIsEnabled(GL_SCISSOR_TEST), sc)) {
		glClear(mask);
	}
	SGL_POST(10);
}"""),
    # the copy changes: what still depends on it is completed first
    ("""	if (pfx_m.off || (pfx_m.valid && pfx_m.h64 == r->h64)) {
		return;
	}""", """	if (pfx_m.off || (pfx_m.valid && pfx_m.h64 == r->h64)) {
		return;
	}
	lz_touch(0);"""),
    ("""	pfx_ms.lazy++;
	return true;
}""", """	pfx_ms.lazy++;
	lz_waits(r->tex, r->w, r->h);
	return true;
}"""),
    ("""/* sample our copy for this draw; the target's own batch stays pending in Mesa */""",
     """static void lz_waits(GLuint tex, int w, int h);

/* sample our copy for this draw; the target's own batch stays pending in Mesa */"""),
    # the cache's full-screen draw, for any texture and a part of the target
    ("""/* one opaque full-screen draw of the cache (every state it touches is put back) */
static void
pfx_blit(void)
{""", """/* one opaque draw of tex over a w x h target, inside the scissor box sc if any (every state it touches is put back) */
static void
pfx_quad(GLuint tex, int w, int h, const GLint *sc)
{"""),
    ("""	    a_stride = 0, a_buf = 0, vp[4] = {0};
	void *a_ptr = NULL;""", """	    a_stride = 0, a_buf = 0, vp[4] = {0}, osc[4] = {0};
	void *a_ptr = NULL;"""),
    ("""	glUseProgram(pfx.prog);
	glBindTexture(GL_TEXTURE_2D, pfx.tex);""", """	if (sc != NULL) {
		glGetIntegerv(GL_SCISSOR_BOX, osc);
		glEnable(GL_SCISSOR_TEST);
		glScissor(sc[0], sc[1], sc[2], sc[3]);
	}
	glUseProgram(pfx.prog);
	glBindTexture(GL_TEXTURE_2D, tex);"""),
    ("""	glViewport(0, 0, 1080, 1920);
	sweet_cover.x0 = 0.0f;
	sweet_cover.y0 = 0.0f;
	sweet_cover.x1 = 1080.0f;
	sweet_cover.y1 = 1920.0f;
	sweet_cover.valid = 1;
	glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
	sweet_cover.valid = 0;""", """	glViewport(0, 0, w, h);
	sweet_cover.x0 = 0.0f;
	sweet_cover.y0 = 0.0f;
	sweet_cover.x1 = (float)w;
	sweet_cover.y1 = (float)h;
	sweet_cover.valid = sc == NULL;
	glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
	sweet_cover.valid = 0;
	if (sc != NULL) {
		glScissor(osc[0], osc[1], osc[2], osc[3]);
		glDisable(GL_SCISSOR_TEST);
	}"""),
    ("""	glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
	glActiveTexture((GLenum)active);
	glUseProgram((GLuint)prog);
}

static void
pfx_log(void)
{""", """	glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
	glActiveTexture((GLenum)active);
	glUseProgram((GLuint)prog);
}

static void
pfx_blit(void)
{
	pfx_quad(pfx.tex, 1080, 1920, NULL);
}

/* ---- round 144: targets whose old content nobody needs ---- */
#define LZ_N 8
#define LZ_MINPX 400000
static struct lz {
	GLuint tex;
	uint32_t tver;
	int st;                 /* 0 free, 1 nothing done yet (its batch waits in Mesa, or its clear is held here), 2 only the box is right */
	int base;               /* what the rest holds: 0 the masked layer's copy, 1 the clear colour */
	int w, h, x0, y0, x1, y1;
	uint64_t h64;
	GLfloat cc[4];
	unsigned key, stamp;
} lz[LZ_N];
static int lz_used, lz_on = -1;
static unsigned lz_stamp;
/* first draws after which a target was then drawn in full: not split up again for a while */
static struct { unsigned key; int bad; } lz_hist[32];
static struct { unsigned layers, clears, big, grew, fills, inside, outside, touched, asked; double mpx, saved; } lz_ms;
static GLuint lz_fb;
static void *lz_fb_ctx;

static void
lz_free(struct lz *e)
{
	e->st = 0;
	lz_used--;
}

static struct lz *
lz_of(GLuint tex)
{
	for (int i = 0; lz_used > 0 && i < LZ_N; i++) {
		if (lz[i].st != 0 && lz[i].tex == tex) {
			if (lz[i].tver == pf_tver[tex]) {
				return &lz[i];
			}
			lz_free(&lz[i]);        /* deleted or given new storage */
		}
	}
	return NULL;
}

/* the box of e's target as if its old content had been there all along (the target is the bound draw framebuffer) */
static void
lz_fill(struct lz *e, int x0, int y0, int x1, int y1)
{
	if (x1 <= x0 || y1 <= y0) {
		return;
	}
	const GLint box[4] = {x0, y0, x1 - x0, y1 - y0};
	lz_ms.fills++;
	lz_ms.mpx += (double)box[2] * box[3] * 1e-6;
	if (e->base == 0) {
		if (!pfx_m.valid || pfx_m.h64 != e->h64) {
			static unsigned told;
			if (told++ < 8) {
				sweet_drm_log("sweetgl: LZ tex %u: its layer's copy is gone", e->tex);
			}
			return;
		}
		static const GLint own[8] = {GL_NEAREST, GL_NEAREST, GL_CLAMP_TO_EDGE, GL_CLAMP_TO_EDGE, GL_RED, GL_GREEN, GL_BLUE,
		    GL_ALPHA};
		GLint active = GL_TEXTURE0, bound = 0;
		glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
		glActiveTexture(GL_TEXTURE0);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
		glBindTexture(GL_TEXTURE_2D, pfx_m.tex);
		for (int i = 0; i < 8; i++) {
			glTexParameteri(GL_TEXTURE_2D, pfx_pn[i], own[i]);
		}
		memset(pfx_m.par, 0, sizeof(pfx_m.par));        /* pfx_m_bind sets its own again */
		glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
		glActiveTexture((GLenum)active);
		pfx_quad(pfx_m.tex, e->w, e->h, box);
		return;
	}
	GLfloat cc[4] = {0};
	GLint sc[4] = {0};
	GLboolean cm[4] = {1, 1, 1, 1}, on = glIsEnabled(GL_SCISSOR_TEST);
	glGetFloatv(GL_COLOR_CLEAR_VALUE, cc);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	glClearColor(e->cc[0], e->cc[1], e->cc[2], e->cc[3]);
	glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
	if (box[0] <= 0 && box[1] <= 0 && x1 >= e->w && y1 >= e->h) {
		glDisable(GL_SCISSOR_TEST);     /* all of it: a real clear */
	} else {
		glEnable(GL_SCISSOR_TEST);
		glScissor(box[0], box[1], box[2], box[3]);
	}
	glClear(GL_COLOR_BUFFER_BIT);
	glClearColor(cc[0], cc[1], cc[2], cc[3]);
	glColorMask(cm[0], cm[1], cm[2], cm[3]);
	glScissor(sc[0], sc[1], sc[2], sc[3]);
	if (on) {
		glEnable(GL_SCISSOR_TEST);
	} else {
		glDisable(GL_SCISSOR_TEST);
	}
}

/* the box becomes right too: what it adds to e's, as up to four strips */
static void
lz_grow(struct lz *e, int x0, int y0, int x1, int y1)
{
	if (e->x1 <= e->x0) {
		lz_fill(e, x0, y0, x1, y1);
	} else {
		x0 = x0 < e->x0 ? x0 : e->x0;
		y0 = y0 < e->y0 ? y0 : e->y0;
		x1 = x1 > e->x1 ? x1 : e->x1;
		y1 = y1 > e->y1 ? y1 : e->y1;
		lz_fill(e, x0, y0, x1, e->y0);
		lz_fill(e, x0, e->y1, x1, y1);
		lz_fill(e, x0, e->y0, e->x0, e->y1);
		lz_fill(e, e->x1, e->y0, x1, e->y1);
	}
	e->x0 = x0;
	e->y0 = y0;
	e->x1 = x1;
	e->y1 = y1;
}

/* all of e's target becomes right, whatever framebuffer is bound now */
static void
lz_whole(struct lz *e)
{
	if (e->st == 1 && e->base == 0) {
		lz_free(e);             /* its batch still has everything */
		return;
	}
	GLint dfb = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &dfb);
	if (lz_fb == 0 || lz_fb_ctx != sgl_current) {
		glGenFramebuffers(1, &lz_fb);
		lz_fb_ctx = sgl_current;
	}
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, lz_fb);
	glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, e->tex, 0);
	lz_grow(e, 0, 0, e->w, e->h);
	glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, 0, 0);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)dfb);
	lz_free(e);
}

static void
lz_touch(GLuint tex)
{
	if (lz_used == 0 || sgl_current != pfx.ctx) {
		return;
	}
	if (tex != 0) {
		struct lz *e = tex < 8192 ? lz_of(tex) : NULL;
		if (e != NULL) {
			lz_ms.touched++;
			lz_whole(e);
		}
		return;
	}
	for (int i = 0; i < LZ_N; i++) {
		if (lz[i].st != 0 && lz_of(lz[i].tex) == &lz[i]) {
			lz_ms.touched++;
			lz_whole(&lz[i]);
		}
	}
}

/* a copy or read back from the bound read framebuffer comes */
static void
lz_touch_read_fb(void)
{
	if (lz_used == 0 || sgl_current != pfx.ctx) {
		return;
	}
	GLint fb = 0;
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &fb);
	GLuint *s = pf_fb_slot(fb);
	lz_touch(s != NULL ? *s : 0);   /* not known: all */
}

static struct lz *
lz_new(GLuint tex, int w, int h, int base)
{
	struct lz *e = lz_of(tex), *old = NULL;
	for (int i = 0; i < LZ_N && e == NULL; i++) {
		if (lz[i].st == 0) {
			e = &lz[i];
			lz_used++;
		} else if (old == NULL || lz[i].stamp < old->stamp) {
			old = &lz[i];
		}
	}
	if (e == NULL) {
		e = old;
		if (lz_of(e->tex) == e) {
			lz_whole(e);
		}
		lz_used++;
	}
	*e = (struct lz){.tex = tex, .tver = pf_tver[tex], .st = 1, .base = base, .w = w, .h = h, .stamp = ++lz_stamp};
	return e;
}

static bool
lz_enabled(void)
{
	if (lz_on < 0) {
		const char *e = getenv("SWEETGL_LZ");
		lz_on = !(e != NULL && e[0] == '0');
	}
	return lz_on > 0 && pfx.on > 0 && pfx.ctx != NULL && pfx.ctx == sgl_current;
}

/* the layer in tex came from its copy, its own batch waits in Mesa */
static void
lz_waits(GLuint tex, int w, int h)
{
	if (lz_enabled() && tex < 8192 && w * h >= LZ_MINPX) {
		lz_new(tex, w, h, 0)->h64 = pfx_m.h64;
	}
}

/* the bound draw framebuffer gets a clear (sc_on: inside sc): true when it is held here */
static bool
lz_clear(GLbitfield mask, const GLfloat cc[4], bool sc_on, const GLint sc[4])
{
	if (!lz_enabled() || !(mask & GL_COLOR_BUFFER_BIT)) {
		return false;
	}
	GLint fb = 0;
	GLboolean cm[4] = {0};
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	GLuint t = pf_fb_tex(fb);
	if (t == 0 || t >= 8192 || t >= TEXSZ_MAX) {
		return false;
	}
	int w = tex_w[t], h = tex_h[t];
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	bool full = cm[0] && cm[1] && cm[2] && cm[3] &&
	    (!sc_on || (sc[0] <= 0 && sc[1] <= 0 && sc[0] + sc[2] >= w && sc[1] + sc[3] >= h));
	struct lz *e = lz_of(t);
	if (!full) {
		if (e != NULL) {
			lz_whole(e);
		}
		return false;
	}
	if (e != NULL) {
		lz_free(e);             /* all of it is overwritten */
	}
	if (mask != GL_COLOR_BUFFER_BIT || w * h < LZ_MINPX || tex_src[t].kind != 't' || nat_tex[t] || is_blur_s[t]) {
		return false;
	}
	memcpy(lz_new(t, w, h, 1)->cc, cc, sizeof(GLfloat) * 4);
	return true;
}

/* how a program's textures 0-3 get their coordinates (kept per link) */
struct lz_prog {
	uint32_t ver;
	int8_t ok[4];           /* vertex_texcoordN * texmatN.xy + texmatN.zw, nothing else (texture 0: plus a blur's offsets) */
	GLint samp[4], attr[4], mat[4], arg, off, noff;
};
static struct lz_prog *lz_pi[PROG_MAX];

/* every texture2D*(textureK, X) of the fragment shader has X = texcoordK_0, or tcK_0 clamped from it */
static bool
lz_src_ok(const char *s, int k, bool *offs)
{
	char tex[16], c1[32], c2[32], as[32], cl[96];
	bool any = false;
	snprintf(tex, sizeof(tex), "texture%d", k);
	snprintf(c1, sizeof(c1), "texcoord%d_0", k);
	snprintf(c2, sizeof(c2), "tc%d_0", k);
	snprintf(as, sizeof(as), "tc%d_0 =", k);
	snprintf(cl, sizeof(cl), " clamp(texcoord%d_0, coord_arg.xy, coord_arg.zw);", k);
	for (const char *p = s; (p = strstr(p, as)) != NULL; p += strlen(as)) {
		if (strncmp(p + strlen(as), cl, strlen(cl)) != 0) {
			return false;
		}
	}
	for (const char *p = s; (p = strstr(p, tex)) != NULL; p += strlen(tex)) {
		const char *q = p + strlen(tex);
		if ((*q >= '0' && *q <= '9') || (*q >= 'A' && *q <= 'Z') || (*q >= 'a' && *q <= 'z') || *q == '_') {
			continue;               /* texture2D, texture10 */
		}
		if (p == s || p[-1] != '(') {
			if (p != s && p[-1] == ' ' && (*q == ';' || *q == ',')) {
				continue;       /* its declaration */
			}
			return false;
		}
		if (*q != ',') {
			return false;
		}
		q += strspn(q, ", ");
		size_t n = strcspn(q, " ,)*+-/.([");
		if (q[n] != ')') {
			return false;
		}
		any = true;
		if ((n == strlen(c1) && strncmp(q, c1, n) == 0) || (n == strlen(c2) && strncmp(q, c2, n) == 0)) {
			continue;
		}
		if (k == 0 && n > 8 && strncmp(q, "texcoord", 8) == 0 && strspn(q + 8, "0123456789") == n - 8) {
			*offs = true;   /* a blur's taps */
			continue;
		}
		return false;
	}
	return any;
}

static char *
lz_source(GLint prog, GLenum want)
{
	GLuint sh[4] = {0};
	GLsizei n = 0;
	glGetAttachedShaders((GLuint)prog, 4, &n, sh);
	for (GLsizei i = 0; i < n; i++) {
		GLint type = 0, len = 0;
		glGetShaderiv(sh[i], GL_SHADER_TYPE, &type);
		glGetShaderiv(sh[i], GL_SHADER_SOURCE_LENGTH, &len);
		char *s = (GLenum)type == want && len > 0 ? malloc((size_t)len + 1) : NULL;
		if (s != NULL) {
			s[0] = 0;
			glGetShaderSource(sh[i], len + 1, NULL, s);
			return s;
		}
	}
	return NULL;
}

static struct lz_prog *
lz_info(GLint prog)
{
	if (prog <= 0 || prog >= PROG_MAX || prog >= 4096) {
		return NULL;
	}
	struct lz_prog *pi = lz_pi[prog];
	if (pi != NULL && pi->ver == pf_pver[prog]) {
		return pi;
	}
	if (pi == NULL && (pi = lz_pi[prog] = malloc(sizeof(*pi))) == NULL) {
		return NULL;
	}
	memset(pi, 0, sizeof(*pi));
	pi->ver = pf_pver[prog];
	char *vs = lz_source(prog, GL_VERTEX_SHADER), *fs = lz_source(prog, GL_FRAGMENT_SHADER);
	pi->arg = glGetUniformLocation((GLuint)prog, "coord_arg");
	pi->off = glGetUniformLocation((GLuint)prog, "offset");
	if (pi->off < 0) {
		pi->off = glGetUniformLocation((GLuint)prog, "offset[0]");
	}
	for (int k = 0; k < 4; k++) {
		char nm[32], ex[96];
		bool offs = false;
		snprintf(nm, sizeof(nm), "texture%d", k);
		pi->samp[k] = glGetUniformLocation((GLuint)prog, nm);
		snprintf(nm, sizeof(nm), "vertex_texcoord%d", k);
		pi->attr[k] = glGetAttribLocation((GLuint)prog, nm);
		snprintf(nm, sizeof(nm), "texmat%d", k);
		pi->mat[k] = glGetUniformLocation((GLuint)prog, nm);
		if (pi->samp[k] < 0 || pi->attr[k] < 0 || pi->mat[k] < 0 || vs == NULL || fs == NULL ||
		    !lz_src_ok(fs, k, &offs)) {
			continue;
		}
		snprintf(ex, sizeof(ex), "vertex_texcoord%d * texmat%d.xy + texmat%d.zw;", k, k, k);
		if (strstr(vs, ex) == NULL || (offs && (pi->off < 0 || strstr(vs, "offset[") == NULL))) {
			continue;
		}
		if (offs) {
			GLint nu = 0;
			glGetProgramiv((GLuint)prog, GL_ACTIVE_UNIFORMS, &nu);
			for (GLint i = 0; i < nu; i++) {
				char un[64];
				GLsizei len = 0;
				GLint sz = 0;
				GLenum ty = 0;
				glGetActiveUniform((GLuint)prog, (GLuint)i, sizeof(un), &len, &sz, &ty, un);
				if (strncmp(un, "offset", 6) == 0 && (un[6] == 0 || un[6] == '[') && ty == GL_FLOAT_VEC2) {
					pi->noff = sz;
				}
			}
			if (pi->noff <= 0) {
				continue;
			}
		}
		pi->ok[k] = 1;
	}
	free(vs);
	free(fs);
	return pi;
}

/* the pixels of e's target that this draw's texture k reads: false when that cannot be told */
static bool
lz_reads(const struct lz *e, GLint prog, const struct lz_prog *pi, int k, GLenum itype, const void *indices, GLint first,
    GLsizei count, float b[4])
{
	GLuint loc = (GLuint)pi->attr[k];
	GLint on = 0, buf = 0, size = 0, type = 0, stride = 0, ebuf = 0;
	void *ptr = NULL;
	GLfloat m[4] = {0}, a[4] = {0};
	if (indices != NULL) {
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	}
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &size);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
	if (!on || buf != 0 || ebuf != 0 || type != GL_FLOAT || size < 2 || ptr == NULL || count <= 0 || count > 4096) {
		return false;
	}
	glGetUniformfv((GLuint)prog, pi->mat[k], m);
	size_t st = (size_t)(stride ? stride : size * 4);
	float u0 = 1e30f, v0 = 1e30f, u1 = -1e30f, v1 = -1e30f;
	for (GLsizei i = 0; i < count; i++) {
		size_t idx = (size_t)(first + i);
		if (indices != NULL) {
			idx = itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[i] :
			      itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[i] : ((const GLuint *)indices)[i];
		}
		const float *p = (const float *)(const void *)((const uint8_t *)ptr + idx * st);
		float u = p[0] * m[0] + m[2], v = p[1] * m[1] + m[3];
		if (!(u > -1e6f && u < 1e6f && v > -1e6f && v < 1e6f)) {
			return false;
		}
		u0 = u < u0 ? u : u0;
		u1 = u > u1 ? u : u1;
		v0 = v < v0 ? v : v0;
		v1 = v > v1 ? v : v1;
	}
	if (pi->arg >= 0) {
		glGetUniformfv((GLuint)prog, pi->arg, a);
#define LZ_CLAMP(v, lo, hi) ((v) < (lo) ? (lo) : (v) > (hi) ? (hi) : (v))
		float cu0 = LZ_CLAMP(u0, a[0], a[2]), cu1 = LZ_CLAMP(u1, a[0], a[2]);
		float cv0 = LZ_CLAMP(v0, a[1], a[3]), cv1 = LZ_CLAMP(v1, a[1], a[3]);
		if (k == 0 && a[2] > a[0] && a[3] > a[1]) {
			u0 = cu0;
			u1 = cu1;
			v0 = cv0;
			v1 = cv1;
		}
	}
	float ou = 0.0f, ov = 0.0f;
	for (GLint i = 0; i < pi->noff; i++) {
		GLfloat o[4] = {0};
		glGetUniformfv((GLuint)prog, pi->off + i, o);
		ou = __builtin_fabsf(o[0]) > ou ? __builtin_fabsf(o[0]) : ou;
		ov = __builtin_fabsf(o[1]) > ov ? __builtin_fabsf(o[1]) : ov;
	}
	u0 -= ou;
	u1 += ou;
	v0 -= ov;
	v1 += ov;
	/* a rectangle texture's coordinates are texels already */
	bool texels = u1 > 2.5f || v1 > 2.5f || u0 < -1.5f || v0 < -1.5f;
	float sx = texels ? 1.0f : (float)e->w, sy = texels ? 1.0f : (float)e->h;
	b[0] = LZ_CLAMP(u0 * sx - 1.5f, 0.0f, (float)e->w - 1.0f);
	b[1] = LZ_CLAMP(v0 * sy - 1.5f, 0.0f, (float)e->h - 1.0f);
	b[2] = LZ_CLAMP(u1 * sx + 1.5f, 1.0f, (float)e->w);
	b[3] = LZ_CLAMP(v1 * sy + 1.5f, 1.0f, (float)e->h);
	return true;
}

/* before a draw: e's target is bound to texture unit u */
static void
lz_read(struct lz *e, int u, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	struct pfx_pinfo *pp = pfx_info(prog);
	struct lz_prog *pi = lz_info(prog);
	bool sampled = pp == NULL || pi == NULL || pp->bad, known = !sampled;
	bool inside = true;
	for (int i = 0; known && i < pp->nu; i++) {
		if (pp->u[i].ty != GL_SAMPLER_2D) {
			continue;
		}
		for (GLint j = 0; known && j < pp->u[i].sz; j++) {
			GLint un = -1;
			glGetUniformiv((GLuint)prog, pp->u[i].loc + j, &un);
			if (un != u) {
				continue;
			}
			sampled = true;
			if (e->st == 1) {
				break;
			}
			int k = 0;
			while (k < 4 && !(pi->ok[k] && pi->samp[k] == pp->u[i].loc && j == 0)) {
				k++;
			}
			float b[4];
			known = k < 4 && prog_texfn_kind(prog) == 0 && lz_reads(e, prog, pi, k, itype, indices, first, count, b);
			inside = known && inside && b[0] >= (float)e->x0 && b[1] >= (float)e->y0 && b[2] <= (float)e->x1 &&
			    b[3] <= (float)e->y1;
		}
	}
	if (!sampled) {
		return;                 /* left bound from an earlier draw */
	}
	if (e->st == 2 && known && inside) {
		lz_ms.inside++;
		return;
	}
	if (e->st == 2) {
		lz_ms.outside++;
		if (!known) {
			static unsigned nq;
			static GLint q[24];
			bool seen = false;
			lz_ms.asked++;
			for (unsigned i = 0; i < nq && i < 24; i++) {
				seen |= q[i] == prog;
			}
			if (!seen && nq < 24) {
				q[nq++] = prog;
				sweet_drm_log("sweetgl: LZ prog %d reads tex %u (%dx%d) in a way that is not followed", prog, e->tex, e->w,
				    e->h);
			}
		}
	}
	lz_whole(e);
}

/* before a draw into texture t (0: none): put back what the draw may read or leave showing */
static void
lz_draw(GLuint t, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if (lz_used == 0 || sgl_current != pfx.ctx) {
		return;
	}
	for (int u = 0; u < UNITS && lz_used > 0; u++) {
		struct lz *e = unit_held[u] != 0 && unit_held[u] != t && unit_held[u] < 8192 ? lz_of(unit_held[u]) : NULL;
		if (e != NULL) {
			lz_read(e, u, itype, indices, first, count);
		}
	}
	struct lz *e = t != 0 && t < 8192 ? lz_of(t) : NULL;
	if (e == NULL) {
		return;
	}
	GLint b[4] = {0, 0, e->w, e->h}, sc[4] = {0}, prog = 0;
	if (!dp_bbox(itype, indices, first, count, b)) {
		b[0] = b[1] = 0;
		b[2] = e->w;
		b[3] = e->h;
	}
	int x0 = b[0] - 4, y0 = b[1] - 4, x1 = b[0] + b[2] + 4, y1 = b[1] + b[3] + 4;
	if (glIsEnabled(GL_SCISSOR_TEST)) {
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		x0 = sc[0] > x0 ? sc[0] : x0;
		y0 = sc[1] > y0 ? sc[1] : y0;
		x1 = sc[0] + sc[2] < x1 ? sc[0] + sc[2] : x1;
		y1 = sc[1] + sc[3] < y1 ? sc[1] + sc[3] : y1;
	}
	/* whole 16x16 tiles */
	x0 = x0 < 0 ? 0 : x0 & ~15;
	y0 = y0 < 0 ? 0 : y0 & ~15;
	x1 = (x1 + 15) & ~15;
	y1 = (y1 + 15) & ~15;
	x1 = x1 > e->w ? e->w : x1;
	y1 = y1 > e->h ? e->h : y1;
	if (x1 <= x0 || y1 <= y0) {
		return;                 /* nothing of it shows */
	}
	if (e->st == 1) {
		glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
		e->key = ((unsigned)e->w * 2654435761u) ^ ((unsigned)e->h << 16) ^ ((unsigned)prog << 1) ^ (unsigned)e->base;
		int *bad = lz_hist[e->key % 32].key == e->key ? &lz_hist[e->key % 32].bad : NULL;
		bool big = (long)(x1 - x0) * (y1 - y0) * 3 > (long)e->w * e->h;
		if (!big && bad != NULL && *bad > 0) {
			(*bad)--;
			big = true;
		}
		bool drop = !big && (e->base == 1 || (pfx_m.valid && pfx_m.h64 == e->h64));
		bool dropped = drop && sweet_kill_writer(e->tex, e->base == 0) != 0;
		if (e->base == 0 && !dropped) {
			lz_free(e);     /* its batch has everything, or it is in memory */
			return;
		}
		if (!drop) {
			lz_ms.big++;
			lz_fill(e, 0, 0, e->w, e->h);   /* the clear, as CA made it */
			lz_free(e);
			return;
		}
		lz_ms.layers += e->base == 0;
		lz_ms.clears += e->base == 1;
		e->st = 2;
		e->x0 = e->y0 = e->x1 = e->y1 = 0;
	}
	int ux0 = x0, uy0 = y0, ux1 = x1, uy1 = y1;
	if (e->x1 > e->x0) {
		if (x0 >= e->x0 && y0 >= e->y0 && x1 <= e->x1 && y1 <= e->y1) {
			return;
		}
		ux0 = e->x0 < x0 ? e->x0 : x0;
		uy0 = e->y0 < y0 ? e->y0 : y0;
		ux1 = e->x1 > x1 ? e->x1 : x1;
		uy1 = e->y1 > y1 ? e->y1 : y1;
	}
	if ((long)(ux1 - ux0) * (uy1 - uy0) * 2 > (long)e->w * e->h) {
		lz_ms.grew++;
		lz_hist[e->key % 32].key = e->key;
		lz_hist[e->key % 32].bad = 8;
		lz_grow(e, 0, 0, e->w, e->h);
		lz_free(e);
		return;
	}
	lz_grow(e, x0, y0, x1, y1);
}

static void
pfx_log(void)
{"""),
    ("""		sweet_clear_dropped = sweet_lazy_dropped = 0;
		memset(&pfx_ms, 0, sizeof(pfx_ms));""", """		sweet_drm_log("sweetgl: LZ %u layers and %u clears not drawn (%u drawn: big, %u grew big), %u small fills %.2f Mpx, "
		    "reads %u inside %u outside (%u not followed), %u touched, %d now", lz_ms.layers, lz_ms.clears, lz_ms.big,
		    lz_ms.grew, lz_ms.fills, lz_ms.mpx, lz_ms.inside, lz_ms.outside, lz_ms.asked, lz_ms.touched, lz_used);
		memset(&lz_ms, 0, sizeof(lz_ms));
		sweet_clear_dropped = sweet_lazy_dropped = 0;
		memset(&pfx_ms, 0, sizeof(pfx_ms));"""),
    # the context goes, or the cache moves to another one: nothing can be put back any more
    ("""		pfx_m.w = pfx_m.h = pfx_m.valid = 0;
		pfx_recs_off(0);
		pfx.qvalid = 0;
		pfx.lastslot = -1;""", """		pfx_m.w = pfx_m.h = pfx_m.valid = 0;
		memset(lz, 0, sizeof(lz));
		lz_used = 0;
		pfx_recs_off(0);
		pfx.qvalid = 0;
		pfx.lastslot = -1;"""),
    ("""		pfx_m.w = pfx_m.h = pfx_m.valid = 0;
		pfx_recs_off(0);
		pfx.active = pfx.qvalid = 0;""", """		pfx_m.w = pfx_m.h = pfx_m.valid = 0;
		memset(lz, 0, sizeof(lz));
		lz_used = 0;
		lz_fb = 0;
		pfx_recs_off(0);
		pfx.active = pfx.qvalid = 0;"""),
    # draws
    ("""/* round 137: the draw's target is no longer an upload */
static void
pf_draw_note(void)
{
	GLint fb = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	pf_drawn(fb);
}""", """/* round 137: the draw's target is no longer an upload; round 144: and gets back what it lacks */
static void
pf_draw_note(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLint fb = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	GLuint t = pf_drawn(fb);
	lz_draw(t, itype, indices, first, count);
}"""),
    ("""	pf_draw_note();
	bool as_set = sgl_auto_scissor(0, NULL, first, count);""", """	pf_draw_note(0, NULL, first, count);
	bool as_set = sgl_auto_scissor(0, NULL, first, count);"""),
    ("""	pf_draw_note();
	bool as_set = sgl_auto_scissor(type, indices, 0, count);""", """	pf_draw_note(type, indices, 0, count);
	bool as_set = sgl_auto_scissor(type, indices, 0, count);"""),
    # copies, read backs, uploads
    ("""		sgl_bd_copy("copy", dt, x, y, width, height, 0);
""", """		sgl_bd_copy("copy", dt, x, y, width, height, 0);
		lz_touch_read_fb();
		if (dt > 0) {
			lz_touch((GLuint)dt);   /* before its version changes */
		}
"""),
    ("""	SGL_CUR(rctx);
	if (width <= 0 || height <= 0 || !nat_fb(GL_READ_FRAMEBUFFER)) {""", """	SGL_CUR(rctx);
	lz_touch_read_fb();
	if (width <= 0 || height <= 0 || !nat_fb(GL_READ_FRAMEBUFFER)) {"""),
    ("""		pend_clear_before_copy(nm, "blit");
	}""", """		pend_clear_before_copy(nm, "blit");
		if (nm > 0) {
			lz_touch((GLuint)nm);
		}
		lz_touch_read_fb();
	}"""),
    ("""	    level, x, y, width, height, format, type, unpack_row());
	glTexSubImage2D(target, level, x, y, width, height, format, type, pixels);""", """	    level, x, y, width, height, format, type, unpack_row());
	if (lz_used > 0) {
		GLint lt = 0;
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &lt);
		if (lt > 0) {
			lz_touch((GLuint)lt);
		}
	}
	glTexSubImage2D(target, level, x, y, width, height, format, type, pixels);"""),
])


# Round 145 (speed): the wallpaper cache for clipped frames (PC). r143: the
# swipe frames that missed the cache (~17 %, ~31 ms instead of ~12) are
# partial repaints: CA draws the same wallpaper with its scissor at the
# changed area (83,83 919x947: "starts no run", scissor), leaves out what is
# outside it, and cuts some rectangles to it itself (scissor off). The kept
# starts now also remember each draw without its scissor (pc_nd: program,
# uniforms, textures, state; vertices; for a rectangle its corners). A run
# that starts with an opaque draw over the whole scissor box is compared with
# them: the same draw, or the same rectangle cut to the box with the same
# attributes at every point; kept draws outside the box may be missing. At
# the end of a start the box is filled from the cache, and Mesa drops the
# draws under it (sweet_cover.region: eagl.c checks that all draws of the
# frame so far are inside the box). "sweetgl: PC" every 10 s.
# SWEETGL_PC=0: off.
edit('eagl.c', [
    ("""	minx = minx < -1.0f ? -1.0f : minx > 1.0f ? 1.0f : minx;
	maxx = maxx < -1.0f ? -1.0f : maxx > 1.0f ? 1.0f : maxx;""", """	dp_f[0] = vp[0] + (minx + 1.0f) * 0.5f * vp[2];
	dp_f[1] = vp[1] + (miny + 1.0f) * 0.5f * vp[3];
	dp_f[2] = vp[0] + (maxx + 1.0f) * 0.5f * vp[2];
	dp_f[3] = vp[1] + (maxy + 1.0f) * 0.5f * vp[3];
	minx = minx < -1.0f ? -1.0f : minx > 1.0f ? 1.0f : minx;
	maxx = maxx < -1.0f ? -1.0f : maxx > 1.0f ? 1.0f : maxx;"""),
    ("""/* the draw's window bounding box from client-memory positions (false: unknown) */""",
     """static float dp_f[4];           /* round 145: the same as x0 y0 x1 y1, not rounded or clipped */
/* the draw's window bounding box from client-memory positions (false: unknown) */"""),
    # the kept starts' draws without their scissor
    ("""/* round 137: the time, read once in 32 draws and after each flush */""", """/* round 145: a draw without its scissor */
#define PC_NF 14
struct pc_nd {
	uint64_t hb, hv;        /* all but vertices and scissor (0: do not compare), vertices */
	uint32_t hu, hs;        /* parts of hb, told when it differs */
	GLint prog;
	float box[4];           /* on the screen, x0 y0 x1 y1 */
	int quad, nf;           /* an upright rectangle: its corners' position x, y and nf other values */
	float q[4][2 + PC_NF];
};
static struct pc_nd pc_cur, pc_run[PFX_MAX], pc_e[PFX_ENTS][PFX_MAX];
static uint64_t pc_tx;          /* a sampled texture as pfx_tex saw it, a followed target by its draws without scissor */
static bool pc_bad;             /* the draw samples a target whose draws had a scissor of CA's */
static struct {
	int on, clip, n, alive[PFX_ENTS], pos[PFX_ENTS];
	GLint sc[4];
	bool seen, out;         /* the frame's draws on the screen so far: some; one of unknown or full extent */
	float u[4];
	bool region;
} pc = {.on = -1};
static struct { unsigned runs, nostart, replays, cut, outside; double mpx; } pc_ms;

/* round 137: the time, read once in 32 draws and after each flush */"""),
    ("""	uint64_t h64;
	int used;               /* the run's draw that sampled it, -1: none */""", """	uint64_t h64, h64n;     /* h64n (round 145): scissors left out */
	bool nbad;
	int used;               /* the run's draw that sampled it, -1: none */"""),
    ("""static struct { GLuint tex, fb; int w, h, valid, off; uint64_t h64; GLint par[8]; } pfx_m;""",
     """static struct { GLuint tex, fb; int w, h, valid, off; uint64_t h64, h64n; GLint par[8]; } pfx_m;"""),
    ("""	pfx_m.h64 = r->h64;
	pfx_m.valid = 1;""", """	pfx_m.h64 = r->h64;
	pfx_m.h64n = r->nbad ? 0 : r->h64n;
	pfx_m.valid = 1;"""),
    # textures
    ("""	GLuint t = unit_held[unit];
	if (t == 0) {
		PFX_H(*h, t);
		return true;
	}""", """	GLuint t = unit_held[unit];
	pc_tx = 1469598103934665603ull;
	if (t == 0) {
		PFX_H(*h, t);
		return true;
	}"""),
    ("""	if (kind == 't') {
		PFX_H(*h, t);           /* an upload's content is per texture; an IOSurface's is per surface */
	}""", """	if (kind == 't') {
		PFX_H(*h, t);           /* an upload's content is per texture; an IOSurface's is per surface */
		PFX_H(pc_tx, t);
	}
	PFX_H(pc_tx, kind);
	if (kind == 'r') {
		PFX_H(pc_tx, rec->h64n);
		pc_bad |= rec->nbad;
	} else {
		PFX_H(pc_tx, ver);
	}
	PFX_H(pc_tx, surf);
	PFX_H(pc_tx, w);
	PFX_H(pc_tx, hh);
	pc_tx = pfx_hash(pc_tx, par, sizeof(par));"""),
    # the fingerprint's parts
    ("""	struct { const uint8_t *p; size_t st, esz; } at[PFX_NA];
	int nat = 0;
	uint64_t hv = 1469598103934665603ull;""", """	struct { const uint8_t *p; size_t st, esz; GLint loc, size, type; } at[PFX_NA];
	int nat = 0;
	uint64_t hv = 1469598103934665603ull, hf = hv, hn = hv;
	pc_cur.hb = 0;
	pc_bad = false;"""),
    ("""		if (!on) {
			GLfloat cv[4] = {0};
			glGetVertexAttribfv(loc, GL_CURRENT_VERTEX_ATTRIB, cv);
			hv = pfx_hash(hv, cv, sizeof(cv));
			continue;
		}""", """		if (!on) {
			GLfloat cv[4] = {0};
			glGetVertexAttribfv(loc, GL_CURRENT_VERTEX_ATTRIB, cv);
			hv = pfx_hash(hv, cv, sizeof(cv));
			hf = pfx_hash(hf, cv, sizeof(cv));
			continue;
		}"""),
    ("""		at[nat].p = ptr;
		at[nat].st = stride ? (size_t)stride : esz;
		at[nat].esz = esz;
		nat++;""", """		at[nat].p = ptr;
		at[nat].st = stride ? (size_t)stride : esz;
		at[nat].esz = esz;
		at[nat].loc = (GLint)loc;
		at[nat].size = size;
		at[nat].type = type;
		PFX_H(hf, loc);
		PFX_H(hf, size);
		PFX_H(hf, type);
		PFX_H(hf, norm);
		nat++;"""),
    ("""	/* uniforms, and the textures the samplers read */
	uint64_t hu = 1469598103934665603ull;""", """	/* round 145: an upright rectangle's corners */
	pc_cur.quad = 0;
	pc_cur.nf = 0;
	if (sweet_cover.valid && (count == 4 || count == 6) && prog < PROG_MAX && as_posloc[prog] > 0) {
		int pa = -1, id[6];
		float px[6], py[6], x0 = 1e30f, y0 = 1e30f, x1 = -1e30f, y1 = -1e30f;
		size_t ix[6];
		for (int a = 0; a < nat; a++) {
			pa = at[a].loc == as_posloc[prog] - 1 && at[a].type == GL_FLOAT && at[a].size >= 2 ? a : pa;
		}
		for (GLsizei v = 0; pa >= 0 && v < count; v++) {
			ix[v] = itype == 0 ? (size_t)first + (size_t)v : itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[v] :
			    itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[v] : ((const GLuint *)indices)[v];
			const float *e = (const float *)(const void *)(at[pa].p + ix[v] * at[pa].st);
			px[v] = e[0];
			py[v] = e[1];
			x0 = px[v] < x0 ? px[v] : x0;
			x1 = px[v] > x1 ? px[v] : x1;
			y0 = py[v] < y0 ? py[v] : y0;
			y1 = py[v] > y1 ? py[v] : y1;
		}
		bool ok = pa >= 0 && x1 > x0 && y1 > y0;
		int have = 0;
		for (GLsizei v = 0; ok && v < count; v++) {
			ok = (px[v] == x0 || px[v] == x1) && (py[v] == y0 || py[v] == y1);
			id[v] = (px[v] == x1 ? 1 : 0) | (py[v] == y1 ? 2 : 0);
			float *q = pc_cur.q[id[v]];
			float f[2 + PC_NF] = {px[v], py[v]};
			int n = 2;
			for (int a = 0; ok && a < nat; a++) {
				const uint8_t *p = at[a].p + ix[v] * at[a].st;
				if (at[a].type != GL_FLOAT) {
					ok = memcmp(p, at[a].p + ix[0] * at[a].st, at[a].esz) == 0;     /* one colour */
					if (v == 0) {
						hf = pfx_hash(hf, p, at[a].esz);
					}
					continue;
				}
				for (int c = a == pa ? 2 : 0; ok && c < at[a].size; c++) {
					ok = n < 2 + PC_NF;
					if (ok) {
						memcpy(&f[n++], p + c * 4, 4);
					}
				}
			}
			ok = ok && (!(have >> id[v] & 1) || memcmp(q, f, sizeof(float) * (size_t)n) == 0);
			memcpy(q, f, sizeof(float) * (size_t)n);
			have |= 1 << id[v];
			pc_cur.nf = n - 2;
		}
		pc_cur.quad = ok && have == 0xf;
	}
	/* uniforms, and the textures the samplers read */
	uint64_t hu = 1469598103934665603ull;"""),
    ("""				if (!pfx_tex(&one, unit)) {
					return 0;               /* pfx_tex said why */
				}""", """				if (!pfx_tex(&one, unit)) {
					return 0;               /* pfx_tex said why */
				}
				PFX_H(hn, loc);
				PFX_H(hn, unit);
				PFX_H(hn, pc_tx);"""),
    ("""		hu = pfx_hash(hu, &one, sizeof(one));
		if (i < 16) {""", """		hu = pfx_hash(hu, &one, sizeof(one));
		if (ty != GL_SAMPLER_2D) {
			PFX_H(hn, one);
		}
		if (i < 16) {"""),
    ("""	hs = pfx_hash(hs, st, sizeof(st));
	if (st[11]) {""", """	hs = pfx_hash(hs, st, sizeof(st));
	GLint sn[16];
	memcpy(sn, st, sizeof(sn));
	sn[11] = 0;
	uint64_t h2 = pfx_hash(1469598103934665603ull, sn, sizeof(sn));
	if (st[11]) {"""),
    ("""	hs = pfx_hash(hs, cm, sizeof(cm));
	pfx_part[0] = hv;""", """	hs = pfx_hash(hs, cm, sizeof(cm));
	h2 = pfx_hash(h2, bc, sizeof(bc));
	h2 = pfx_hash(h2, cm, sizeof(cm));
	pc_cur.prog = prog;
	pc_cur.hv = hv;
	pc_cur.hu = (uint32_t)(hn ^ hn >> 32);
	pc_cur.hs = (uint32_t)(h2 ^ h2 >> 32);
	if (!pc_bad) {
		uint64_t b = 1469598103934665603ull;
		uint32_t pv = pi->ver;
		PFX_H(b, prog);
		PFX_H(b, pv);
		PFX_H(b, mode);
		PFX_H(b, count);
		PFX_H(b, hf);
		PFX_H(b, hn);
		PFX_H(b, h2);
		pc_cur.hb = b != 0 ? b : 1;
	}
	pfx_part[0] = hv;"""),
    # followed targets
    ("""		if (sc[0] > 0 || sc[1] > 0 || sc[0] + sc[2] < (GLint)tex_w[t] || sc[1] + sc[3] < (GLint)tex_h[t]) {
			return;
		}
	}
	if (!(cm[0]""", """		if (!pc.clip && (sc[0] > 0 || sc[1] > 0 || sc[0] + sc[2] < (GLint)tex_w[t] || sc[1] + sc[3] < (GLint)tex_h[t])) {
			return;
		}
	}
	if (!(cm[0]"""),
    ("""		r->h64 = pfx_hash(r->h64, cc, sizeof(GLfloat) * 4);
		return;""", """		r->h64 = pfx_hash(r->h64, cc, sizeof(GLfloat) * 4);
		r->h64n = r->h64;
		return;"""),
    ("""	PFX_H(r->h64, s);
	r->n++;""", """	PFX_H(r->h64, s);
	PFX_H(r->h64n, pc_cur.hb);
	PFX_H(r->h64n, pc_cur.hv);
	r->nbad |= pc_cur.hb == 0 || (!pc.clip && pc_scissored(NULL, r->w, r->h));
	r->n++;"""),
    ("""/* a draw into another framebuffer inside the run: true when it goes into a followed target */""",
     """/* CA has set a scissor (not eagl.c for this draw) that cuts a w x h target: into sc */
static bool
pc_scissored(GLint *sc, int w, int h)
{
	GLint b[4] = {0};
	if (as_bbox_ok || !glIsEnabled(GL_SCISSOR_TEST)) {
		return false;
	}
	glGetIntegerv(GL_SCISSOR_BOX, b);
	if (sc != NULL) {
		memcpy(sc, b, sizeof(b));
	}
	return b[0] > 0 || b[1] > 0 || b[0] + b[2] < w || b[1] + b[3] < h;
}

/* a draw into another framebuffer inside the run: true when it goes into a followed target */"""),
    # the cached start keeps its draws
    ("""	memcpy(pfx.q, pfx.cur, sizeof(uint64_t) * (size_t)k);
	pfx.qn = k;""", """	memcpy(pfx.q, pfx.cur, sizeof(uint64_t) * (size_t)k);
	memcpy(pc_e[pfx_ei], pc_run, sizeof(pc_run[0]) * (size_t)k);
	pfx.qn = k;"""),
    ("""	pfx.cur[pfx.n++] = s;""", """	pc_box(itype, indices, first, count);
	pc_run[pfx.n] = pc_cur;
	if (pc_scissored(NULL, 1080, 1920)) {
		pc_run[pfx.n].hb = 0;
	}
	pfx.cur[pfx.n++] = s;"""),
    # replay into the box
    ("""	sweet_cover.valid = sc == NULL;
	glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
	sweet_cover.valid = 0;""", """	sweet_cover.valid = sc == NULL || pc.region;
	sweet_cover.region = sc != NULL && pc.region;
	glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
	sweet_cover.valid = 0;
	sweet_cover.region = 0;"""),
    ("""	if (!replay || pfx.on <= 0 || !pfx.qvalid) {
		return;
	}
	pfx_blit();""", """	if (!replay || pfx.on <= 0 || !pfx.qvalid) {
		return;
	}
	if (pc.clip) {
		pc.region = true;
		pfx_quad(pfx.tex, 1080, 1920, pc.sc);
		pc.region = false;
		pc_ms.replays++;
		pc_ms.mpx += (double)pc.sc[2] * pc.sc[3] * 1e-6;
		pn.replays++;
		return;
	}
	pfx_blit();"""),
    ("""/* before a draw: true when it ends the cached start of the frame (pfx_post then draws the copy) */""",
     """/* pc_cur's box on the screen (all of it when it cannot be told) */
static void
pc_box(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLint b[4];
	pc_cur.box[0] = pc_cur.box[1] = -1e6f;
	pc_cur.box[2] = pc_cur.box[3] = 1e6f;
	if (dp_bbox(itype, indices, first, count, b)) {
		memcpy(pc_cur.box, dp_f, sizeof(dp_f));
	}
}

/* what the frame has drawn on the screen so far, until that is all of it */
static void
pc_see(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLint vp[4] = {0}, b[4], sc[4];
	if (pc.out) {
		return;
	}
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[2] != 1080 || vp[3] != 1920) {
		return;
	}
	if (!dp_bbox(itype, indices, first, count, b)) {
		dp_f[0] = dp_f[1] = 0.0f;
		dp_f[2] = 1080.0f;
		dp_f[3] = 1920.0f;
	}
	if (pc_scissored(sc, 1080, 1920)) {
		dp_f[0] = dp_f[0] > sc[0] ? dp_f[0] : (float)sc[0];
		dp_f[1] = dp_f[1] > sc[1] ? dp_f[1] : (float)sc[1];
		dp_f[2] = dp_f[2] < sc[0] + sc[2] ? dp_f[2] : (float)(sc[0] + sc[2]);
		dp_f[3] = dp_f[3] < sc[1] + sc[3] ? dp_f[3] : (float)(sc[1] + sc[3]);
	}
	if (dp_f[2] <= dp_f[0] || dp_f[3] <= dp_f[1]) {
		return;
	}
	for (int i = 0; i < 4; i++) {
		pc.u[i] = !pc.seen || (i < 2 ? dp_f[i] < pc.u[i] : dp_f[i] > pc.u[i]) ? dp_f[i] : pc.u[i];
	}
	pc.seen = true;
	pc.out = pc.u[0] < 0.5f && pc.u[1] < 0.5f && pc.u[2] > 1079.5f && pc.u[3] > 1919.5f;
}

/* an opaque draw over all of CA's scissor box, which cuts the screen: box in sc */
static bool
pc_cover(GLenum mode, GLint prog, GLint *sc)
{
	if (pc.on < 0) {
		const char *e = getenv("SWEETGL_PC");
		pc.on = !(e != NULL && e[0] == '0');
	}
	GLint vp[4] = {0};
	GLboolean cm[4] = {0};
	if (pc.on <= 0 || !sweet_cover.valid || (mode != GL_TRIANGLES && mode != GL_TRIANGLE_STRIP && mode != GL_TRIANGLE_FAN) ||
	    !pc_scissored(sc, 1080, 1920)) {
		return false;
	}
	glGetIntegerv(GL_VIEWPORT, vp);
	if (vp[0] != 0 || vp[1] != 0 || vp[2] != 1080 || vp[3] != 1920 || sc[0] < 0 || sc[1] < 0 || sc[0] + sc[2] > 1080 ||
	    sc[1] + sc[3] > 1920 || (long)sc[2] * sc[3] < 200000 || sweet_cover.x0 > sc[0] + 0.25f ||
	    sweet_cover.y0 > sc[1] + 0.25f || sweet_cover.x1 < sc[0] + sc[2] - 0.25f || sweet_cover.y1 < sc[1] + sc[3] - 0.25f) {
		return false;
	}
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	struct pfx_pinfo *pi = pfx_info(prog);
	return !glIsEnabled(GL_BLEND) && !pfx_zs_on() && !glIsEnabled(GL_CULL_FACE) && !glIsEnabled(GL_SAMPLE_ALPHA_TO_COVERAGE) &&
	    !glIsEnabled(GL_SAMPLE_COVERAGE) && cm[0] && cm[1] && cm[2] && cm[3] && pi != NULL && !pi->bad && pi->ok == 1;
}

static int
pc_qn(int e)
{
	return e == pfx_ei ? (pfx.qvalid ? pfx.qn : 0) : pfx_e[e].qvalid ? pfx_e[e].qn : 0;
}

/* start e's next draw from j on that shows in the box, its length: none */
static int
pc_next(int e, int j)
{
	while (j < pc_qn(e) && (pc_e[e][j].box[2] <= pc.sc[0] + 0.01f || pc_e[e][j].box[3] <= pc.sc[1] + 0.01f ||
	    pc_e[e][j].box[0] >= pc.sc[0] + pc.sc[2] - 0.01f || pc_e[e][j].box[1] >= pc.sc[1] + pc.sc[3] - 0.01f)) {
		j++;
	}
	return j;
}

/* is pc_cur the kept draw f inside the box? 0: yes, else what differs */
static int
pc_differs(const struct pc_nd *f, bool scissored)
{
	const struct pc_nd *p = &pc_cur;
	if (f->hb == 0 || p->hb == 0 || f->hb != p->hb) {
		return f->prog != p->prog ? 1 : f->hu != p->hu ? 2 : f->hs != p->hs ? 3 : 4;
	}
	const float s[4] = {(float)pc.sc[0], (float)pc.sc[1], (float)(pc.sc[0] + pc.sc[2]), (float)(pc.sc[1] + pc.sc[3])};
	bool in = p->box[0] >= s[0] - 0.49f && p->box[1] >= s[1] - 0.49f && p->box[2] <= s[2] + 0.49f && p->box[3] <= s[3] + 0.49f;
	if (!scissored && !in) {
		return 5;               /* it draws outside the box as well */
	}
	if (f->hv == p->hv) {
		return 0;
	}
	if (!f->quad || !p->quad || f->nf != p->nf) {
		return 6;
	}
	/* each side is the kept draw's own, or at the box's edge (CA's own edge lies up to a pixel inside its scissor) */
	for (int i = 0; i < 4; i++) {
		float d = i < 2 ? p->box[i] - s[i] : s[i] - p->box[i];
		bool cut = i < 2 ? f->box[i] < p->box[i] : f->box[i] > p->box[i];
		if (__builtin_fabsf(p->box[i] - f->box[i]) > 0.02f && !(cut && d > -0.49f && d < 1.01f)) {
			return 7;
		}
	}
	const float x0 = f->q[0][0], y0 = f->q[0][1], x1 = f->q[3][0], y1 = f->q[3][1];
	for (int c = 0; c < 4; c++) {
		float u = (p->q[c][0] - x0) / (x1 - x0), v = (p->q[c][1] - y0) / (y1 - y0);
		if (!(u > -0.001f && u < 1.001f && v > -0.001f && v < 1.001f)) {
			return 8;
		}
		for (int i = 2; i < 2 + f->nf; i++) {
			float lo = f->q[0][i] + (f->q[1][i] - f->q[0][i]) * u, hi = f->q[2][i] + (f->q[3][i] - f->q[2][i]) * u;
			float want = lo + (hi - lo) * v, m = 0.0f;
			for (int k = 0; k < 4; k++) {
				m = __builtin_fabsf(f->q[k][i]) > m ? __builtin_fabsf(f->q[k][i]) : m;
			}
			if (!(__builtin_fabsf(want - p->q[c][i]) <= 4e-6f * m + 1e-7f)) {
				return 9;
			}
		}
	}
	return 0;
}

static void
pc_tell(int why, int i, int e, int j)
{
	static uint32_t seen[48];
	static unsigned n;
	uint32_t key = (uint32_t)pc_cur.prog << 8 | (uint32_t)why;
	for (unsigned k = 0; k < n; k++) {
		if (seen[k] == key) {
			return;
		}
	}
	if (n == 48) {
		return;
	}
	seen[n++] = key;
	static const char *const w[10] = {"", "program", "uniforms or textures", "state", "layout or count", "outside the box",
	    "vertices", "rectangle's sides", "rectangle's place", "rectangle's values"};
	const struct pc_nd *f = &pc_e[e][j < PFX_MAX ? j : 0];
	sweet_drm_log("sweetgl: PC box %d,%d %dx%d: draw %d prog %d (%.1f,%.1f-%.1f,%.1f) is not start %d's draw %d of %d prog %d "
	    "(%.1f,%.1f-%.1f,%.1f): %s", pc.sc[0], pc.sc[1], pc.sc[2], pc.sc[3], i, pc_cur.prog, pc_cur.box[0], pc_cur.box[1],
	    pc_cur.box[2], pc_cur.box[3], e, j, pc_qn(e), f->prog, f->box[0], f->box[1], f->box[2], f->box[3], w[why]);
}

/* the clipped run's draw is in pc_cur: true when a kept start ends with it */
static bool
pc_step(bool scissored)
{
	int best = -1, left = 0, i = pc.n++;
	for (int e = 0; e < PFX_ENTS; e++) {
		if (!pc.alive[e]) {
			continue;
		}
		int j = pc_next(e, pc.pos[e]), why = j < pc_qn(e) ? pc_differs(&pc_e[e][j], scissored) : 4;
		if (why != 0) {
			pc.alive[e] = 0;
			if (i > 0) {
				pc_tell(why, i, e, j);
			}
			continue;
		}
		pc.pos[e] = pc_next(e, j + 1);
		if (pc.pos[e] < pc_qn(e)) {
			left++;
			continue;
		}
		pc.alive[e] = 0;
		if (best < 0 || pc_qn(e) > pc_qn(best)) {
			best = e;
		}
	}
	if (left == 0) {
		pfx.track = 0;          /* nothing more to find in this run */
	}
	if (best < 0) {
		return false;
	}
	if (pc.u[0] < pc.sc[0] - 0.49f || pc.u[1] < pc.sc[1] - 0.49f || pc.u[2] > pc.sc[0] + pc.sc[2] + 0.49f ||
	    pc.u[3] > pc.sc[1] + pc.sc[3] + 0.49f) {
		pc_ms.outside++;        /* earlier draws show outside the box: Mesa could not drop them */
		return false;
	}
	pfx_to(best);
	pfx_e[best].hits++;
	return true;
}

/* before a draw: true when it ends the cached start of the frame (pfx_post then draws the copy) */"""),
    ("""	pfx_log();
	GLint fbo = 0, prog = 0;""", """	pfx_log();
	pc_see(itype, indices, first, count);
	GLint fbo = 0, prog = 0, psc[4] = {0};"""),
    ("""	bool cover = pfx_cover(mode, prog);
	if (!cover && !on_run) {""", """	bool cover = pfx_cover(mode, prog);
	if (!cover && !(on_run && pc.clip) && pc_cover(mode, prog, psc)) {
		/* round 145: a clipped frame's run */
		pfx_end(true);
		if (pfx_sig(mode, itype, indices, first, count, prog) == 0) {
			return false;
		}
		pc_ms.runs++;
		memcpy(pc.sc, psc, sizeof(pc.sc));
		pc.n = 0;
		bool any = false;
		for (int e = 0; e < PFX_ENTS; e++) {
			pc.pos[e] = 0;
			pc.alive[e] = pc_qn(e) > 0;
			any |= pc.alive[e] && pc_e[e][0].hb == pc_cur.hb && pc_cur.hb != 0;
		}
		if (!any) {
			pc_ms.nostart++;
			return false;
		}
		pfx.active = 1;
		pfx.track = 1;
		pfx.nosave = 1;
		pfx.replayed = pfx.match = 0;
		pfx.fbo = fbo;
		pfx.n = 0;
		pfx.slot = -1;
		pc.clip = 1;
		pc_box(itype, indices, first, count);
		return pc_step(true);
	}
	if (!cover && !on_run) {"""),
    ("""		pfx_redir = pfx_m.valid && r->on && r->h64 == pfx_m.h64 && r->w == pfx_m.w && r->h == pfx_m.h;""",
     """		pfx_redir = pfx_m.valid && r->on && r->w == pfx_m.w && r->h == pfx_m.h &&
		    (r->h64 == pfx_m.h64 || (on_run && pc.clip && !r->nbad && r->h64n == pfx_m.h64n));"""),
    ("""		} else if (r->on && on_run && !cover) {""", """		} else if (r->on && on_run && !cover && !pc.clip) {"""),
    ("""	if (cover) {
		pfx_end(true);
		pfx.ncov++;""", """	if (on_run && pc.clip && !cover) {
		GLint sc[4] = {0};
		bool cut = pc_scissored(sc, 1080, 1920);
		if (s == 0 || (cut && memcmp(sc, pc.sc, sizeof(sc)) != 0)) {
			pc_ms.cut++;
			pfx_tell(s == 0 ? "cut clipped run" : "clipped run: another box", prog);
			pfx_end(false);
			return false;
		}
		pfx.n++;
		pc_box(itype, indices, first, count);
		return pc_step(cut);
	}
	if (cover) {
		pfx_end(true);
		pc.clip = 0;
		pfx.ncov++;"""),
    ("""	pfx.active = 0;
	if (pfx.nosave || pfx.n < PFX_MIN) {""", """	pfx.active = 0;
	pc.clip = 0;
	if (pfx.nosave || pfx.n < PFX_MIN) {"""),
    ("""	if (how == 2) {
		pn_end();
	}""", """	if (how == 2) {
		pn_end();
		pc.seen = pc.out = false;
	}"""),
    ("""		memset(&lz_ms, 0, sizeof(lz_ms));
		sweet_clear_dropped""", """		sweet_drm_log("sweetgl: PC %u clipped runs (%u start otherwise), %u filled from the cache %.2f Mpx, %u cut, %u with draws "
		    "outside", pc_ms.runs, pc_ms.nostart, pc_ms.replays, pc_ms.mpx, pc_ms.cut, pc_ms.outside);
		memset(&pc_ms, 0, sizeof(pc_ms));
		memset(&lz_ms, 0, sizeof(lz_ms));
		sweet_clear_dropped"""),
])


# Round 146 (speed) "CR": a widget's or folder's blur that reads the screen
# after some icons were drawn split the screen's pass (~6 ms: store, preload)
# although what it reads is still bare wallpaper. After a replay the boxes of
# all later draws on the screen are kept; a draw that samples the screen only
# outside them gets the cache's texture instead (round 140 did that only up to
# the first draw). What it samples is computed as for LZ; a shader that is not
# understood reads the screen as before. SWEETGL_CR=0: off.
edit('eagl.c', [
    ("""/* round 137: offscreen targets cleared inside the run, with the fingerprint of what they hold */
#define PFX_RECS 4
""", """/* round 146: where the screen (tex) still equals the cached start: inside v, outside the boxes drawn since */
#define CR_BOX 96
static struct {
	GLuint tex, cache;
	uint32_t tver;
	void *ctx;
	GLint v[4];             /* x0 y0 x1 y1, as the boxes */
	int n;
	GLint box[CR_BOX][4];
} cr;
static int cr_on = -1;
static struct { unsigned reads, over, out, asked, none, told; } cr_ms;
static void cr_note(GLenum itype, const void *indices, GLint first, GLsizei count);
static bool cr_clean(int u, GLenum itype, const void *indices, GLint first, GLsizei count);

/* round 137: offscreen targets cleared inside the run, with the fingerprint of what they hold */
#define PFX_RECS 4
"""),
    ("""	if (tex == 0 || tex == pfx_clean) {
		pfx_clean = 0;
	}
""", """	if (tex == 0 || tex == pfx_clean) {
		pfx_clean = 0;
	}
	if (tex != 0 && (tex == cr.tex || sgl_current != cr.ctx)) {
		cr.tex = 0;             /* cleared, copied into, uploaded or deleted */
	}
"""),
    ("""	if (pfx.on > 0 && pfx.active && (how == 2 || fb == pfx.fbo)) {
""", """	if (fb == pfx.fbo) {
		cr.tex = 0;
	}
	if (pfx.on > 0 && pfx.active && (how == 2 || fb == pfx.fbo)) {
"""),
    # the units that get the cache's texture
    ("""static unsigned
pfx_c_bind(void)
{
	if (pfx_clean == 0 || pfx.on <= 0 || pfx.ctx != sgl_current) {
		return 0;
	}
	unsigned units = 0;
	for (int u = 0; u < 8; u++) {
		units |= unit_held[u] == pfx_clean ? 1u << u : 0;
	}
	GLint fb = 0, active = GL_TEXTURE0, par[8];
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	if (units == 0 || fb == pfx.fbo) {
		return 0;
	}
""", """static unsigned
pfx_c_bind(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if ((pfx_clean == 0 && cr.tex == 0) || pfx.on <= 0 || pfx.ctx != sgl_current) {
		return 0;
	}
	unsigned units = 0;
	GLuint from = pfx.tex, scr = pfx_clean != 0 ? pfx_clean : cr.tex;
	for (int u = 0; u < 8; u++) {
		units |= unit_held[u] == scr ? 1u << u : 0;
	}
	GLint fb = 0, active = GL_TEXTURE0, par[8];
	if (units == 0) {
		return 0;
	}
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	if (fb == pfx.fbo || pf_fb_tex(fb) == scr) {
		return 0;
	}
	bool part = pfx_clean == 0;
	if (part) {
		from = cr.cache;
		for (int u = 0; u < 8; u++) {
			if ((units >> u & 1) && !cr_clean(u, itype, indices, first, count)) {
				units &= ~(1u << u);
			}
		}
		if (units == 0) {
			return 0;
		}
	}
"""),
    ("""			units &= ~(1u << u);    /* mipmaps: the cache has none */
			continue;
		}
		glBindTexture(GL_TEXTURE_2D, pfx.tex);
""", """			units &= ~(1u << u);    /* mipmaps: the cache has none */
			continue;
		}
		if (part && (par[2] != GL_CLAMP_TO_EDGE || par[3] != GL_CLAMP_TO_EDGE)) {
			units &= ~(1u << u);    /* it may read elsewhere than computed */
			continue;
		}
		glBindTexture(GL_TEXTURE_2D, from);
"""),
    ("""	pfx_cleans += units != 0;
	return units;
""", """	pfx_cleans += units != 0 && !part;
	cr_ms.reads += units != 0 && part;
	return units;
"""),
    ("""	pfx_place();
	pfx_clean = 0;          /* the cache changes */
""", """	pfx_place();
	pfx_clean = 0;          /* the cache changes */
	if (pfx.tex == cr.cache || pfx.tex == 0) {
		cr.tex = 0;
	}
"""),
    # drawn into the screen
    ("""	GLuint t = pf_drawn(fb);
	lz_draw(t, itype, indices, first, count);
}
""", """	GLuint t = pf_drawn(fb);
	if (cr.tex != 0 && (sgl_current != cr.ctx || t == 0)) {
		cr.tex = 0;             /* another context, or a target we cannot name */
	} else if (cr.tex != 0 && t == cr.tex) {
		cr_note(itype, indices, first, count);
	}
	lz_draw(t, itype, indices, first, count);
}

static void
cr_set(GLint x0, GLint y0, GLint x1, GLint y1)
{
	if (cr_on < 0) {
		const char *e = getenv("SWEETGL_CR");
		cr_on = !(e != NULL && e[0] == '0');
	}
	GLuint t = pf_fb_tex(pfx.fbo);
	cr.tex = 0;
	if (cr_on > 0 && pfx.qvalid && t > 0 && t < TEXSZ_MAX && t < 8192 && !tex_argb[t] && tex_w[t] > 0 && tex_h[t] > 0) {
		cr.tex = t;
		cr.cache = pfx.tex;
		cr.tver = pf_tver[t];
		cr.ctx = sgl_current;
		cr.v[0] = x0;
		cr.v[1] = y0;
		cr.v[2] = x1;
		cr.v[3] = y1;
		cr.n = 0;
	}
}

/* before a draw on the screen: its box no longer equals the cache */
static void
cr_note(GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLint b[4] = {0}, sc[4] = {0};
	if (!dp_bbox(itype, indices, first, count, b)) {
		cr.tex = 0;
		return;
	}
	GLint x0 = b[0] - 2, y0 = b[1] - 2, x1 = b[0] + b[2] + 2, y1 = b[1] + b[3] + 2;
	if (glIsEnabled(GL_SCISSOR_TEST)) {
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		x0 = sc[0] > x0 ? sc[0] : x0;
		y0 = sc[1] > y0 ? sc[1] : y0;
		x1 = sc[0] + sc[2] < x1 ? sc[0] + sc[2] : x1;
		y1 = sc[1] + sc[3] < y1 ? sc[1] + sc[3] : y1;
	}
	if (x1 <= x0 || y1 <= y0) {
		return;
	}
	for (int i = 0; i < cr.n; i++) {
		GLint *o = cr.box[i];
		if (x0 >= o[0] && y0 >= o[1] && x1 <= o[2] && y1 <= o[3]) {
			return;
		}
	}
	GLint *o = cr.box[cr.n < CR_BOX ? cr.n : CR_BOX - 1];
	if (cr.n < CR_BOX) {
		cr.n++;
		o[0] = x0;
		o[1] = y0;
		o[2] = x1;
		o[3] = y1;
	} else {
		o[0] = x0 < o[0] ? x0 : o[0];
		o[1] = y0 < o[1] ? y0 : o[1];
		o[2] = x1 > o[2] ? x1 : o[2];
		o[3] = y1 > o[3] ? y1 : o[3];
	}
}

/* before a draw with the screen's texture on unit u: does it sample only what still equals the cache? */
static bool
cr_clean(int u, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	GLuint t = cr.tex;
	if (t == 0 || sgl_current != cr.ctx || pf_tver[t] != cr.tver) {
		cr.tex = 0;
		return false;
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	struct pfx_pinfo *pp = pfx_info(prog);
	struct lz_prog *pi = lz_info(prog);
	if (pp == NULL || pi == NULL || pp->bad || prog_texfn_kind(prog) != 0) {
		cr_ms.asked++;
		return false;
	}
	struct lz e = {.tex = t, .w = tex_w[t], .h = tex_h[t]};         /* as CA counts them: 1242x2208 */
	bool sampled = false;
	for (int i = 0; i < pp->nu; i++) {
		if (pp->u[i].ty != GL_SAMPLER_2D) {
			continue;
		}
		for (GLint j = 0; j < pp->u[i].sz; j++) {
			GLint un = -1;
			glGetUniformiv((GLuint)prog, pp->u[i].loc + j, &un);
			if (un != u) {
				continue;
			}
			sampled = true;
			int k = 0;
			while (k < 4 && !(pi->ok[k] && pi->samp[k] == pp->u[i].loc && j == 0)) {
				k++;
			}
			float b[4];
			if (k == 4 || !lz_reads(&e, prog, pi, k, itype, indices, first, count, b)) {
				cr_ms.asked++;
				static unsigned nq;
				static GLint q[24];
				bool seen = false;
				for (unsigned y = 0; y < nq; y++) {
					seen |= q[y] == prog;
				}
				if (!seen && nq < 24) {
					q[nq++] = prog;
					sweet_drm_log("sweetgl: CR prog %d reads the screen in a way that is not followed (%d)", prog, k);
				}
				return false;
			}
			/* to the panel's pixels, two more on every side */
			float sx = 1080.0f / (float)e.w, sy = 1920.0f / (float)e.h;
			GLint x0 = (GLint)(b[0] * sx) - 2, y0 = (GLint)(b[1] * sy) - 2;
			GLint x1 = (GLint)(b[2] * sx) + 3, y1 = (GLint)(b[3] * sy) + 3;
			x0 = x0 < 0 ? 0 : x0;
			y0 = y0 < 0 ? 0 : y0;
			x1 = x1 > 1080 ? 1080 : x1;
			y1 = y1 > 1920 ? 1920 : y1;
			if (x0 < cr.v[0] || y0 < cr.v[1] || x1 > cr.v[2] || y1 > cr.v[3]) {
				cr_ms.out++;
				return false;
			}
			for (int y = 0; y < cr.n; y++) {
				const GLint *o = cr.box[y];
				if (x0 < o[2] && x1 > o[0] && y0 < o[3] && y1 > o[1]) {
					cr_ms.over++;
					if (dp_now() > 183.0 && cr_ms.told < 60) {
						cr_ms.told++;
						sweet_drm_log("sweetgl: CR prog %d reads the screen at %d,%d %dx%d, over box %d of %d: %d,%d %dx%d", prog,
						    x0, y0, x1 - x0, y1 - y0, y, cr.n, o[0], o[1], o[2] - o[0], o[3] - o[1]);
					}
					return false;
				}
			}
		}
	}
	return sampled;
}
"""),
    ("""		pc_ms.mpx += (double)pc.sc[2] * pc.sc[3] * 1e-6;
		pn.replays++;
		return;
	}
	pfx_blit();
	{
""", """		pc_ms.mpx += (double)pc.sc[2] * pc.sc[3] * 1e-6;
		pn.replays++;
		cr_set(pc.sc[0], pc.sc[1], pc.sc[0] + pc.sc[2], pc.sc[1] + pc.sc[3]);
		return;
	}
	pfx_blit();
	cr_set(0, 0, 1080, 1920);
	{
"""),
    ("""/* the current draw's one such texture */
""", """static void cr_set(GLint x0, GLint y0, GLint x1, GLint y1);
/* the current draw's one such texture */
"""),
    ("""		pn_end();
		pc.seen = pc.out = false;
""", """		pn_end();
		pc.seen = pc.out = false;
		cr.tex = 0;
"""),
    ("""		pfx.ctx = NULL;
		pfx.tex = pfx.cfb = pfx.prog = 0;
""", """		pfx.ctx = NULL;
		cr.tex = 0;
		pfx.tex = pfx.cfb = pfx.prog = 0;
"""),
    ("""		pfx.ctx = NULL;
		pfx.tex = pfx.cfb = pfx.prog = 0;       /* the other""", """		pfx.ctx = NULL;
		cr.tex = 0;
		pfx.tex = pfx.cfb = pfx.prog = 0;       /* the other"""),
    ("""		memset(&pc_ms, 0, sizeof(pc_ms));
		memset(&lz_ms""", """		sweet_drm_log("sweetgl: CR %u reads of the screen from the cache after other draws; from the screen: %u over a drawn "
		    "box, %u outside the clipped one, %u not followed", cr_ms.reads, cr_ms.over, cr_ms.out, cr_ms.asked);
		cr_ms.reads = cr_ms.over = cr_ms.out = cr_ms.asked = 0;
		memset(&pc_ms, 0, sizeof(pc_ms));
		memset(&lz_ms"""),
], regex=[
    (r"pfx_c_bind\(\);\n\tfm_draw\(mode, first", "pfx_c_bind(0, NULL, first, count);\n\tfm_draw(mode, first"),
    (r"pfx_c_bind\(\);\n\tfm_draw\(mode, 0", "pfx_c_bind(type, indices, 0, count);\n\tfm_draw(mode, 0"),
])


# Round 149 (measuring): did Mesa drop the wallpaper under a clipped frame's
# fill (round 145)? One line per fill from 183 s, at most 60.
edit('eagl.c', [
    ("""		pfx_quad(pfx.tex, 1080, 1920, pc.sc);
		pc.region = false;""", """		memset(&sweet_region, 0, sizeof(sweet_region));
		pfx_quad(pfx.tex, 1080, 1920, pc.sc);
		pc.region = false;
		static unsigned told;
		if (told < 60 && dp_now() > 183.0) {
			told++;
			sweet_drm_log("sweetgl: PCDROP at %.2f s: %s, why 0x%x, batch %u draws %u droppable box %u,%u-%u,%u, scissor "
			    "%u,%u-%u,%u, run of %d", dp_now(), sweet_region.seen == 1 ? "dropped" : sweet_region.seen == 2 ?
			    "FIRST DRAW" : sweet_region.seen == 3 ? "NOTHING TO DROP" : sweet_region.seen == 4 ? "REFUSED" : "NOT SEEN",
			    sweet_region.why, sweet_region.draws, sweet_region.jobs, sweet_region.b[0], sweet_region.b[1],
			    sweet_region.b[2], sweet_region.b[3], sweet_region.s[0], sweet_region.s[1], sweet_region.s[2],
			    sweet_region.s[3], pc.n);
		}"""),
])

# Round 149 (measuring): the first frames of a swipe come 60-130 ms apart
# while the GPU and backboardd wait: SpringBoard is late with its commit. In
# SpringBoard (a510fsbsql=1) a thread samples the main thread every 4 ms in
# the measured phases (183-254 s). Each busy stretch of 40 ms or more is told
# with up to 14 of its stacks, "SBSTACK", frames as c<shared cache offset, slide
# included> or p<pc>; R running, W waiting. Idle = in the run loop's mach_msg.
edit('sweetgl.c', [
    ("""/* 1: SQLite logging installed (SpringBoard, SWEETGL_SQLLOG=1): nothing else runs here */""", """#include <mach/mach.h>
#include <mach-o/dyld.h>
#include <pthread.h>
#include <time.h>

#define SBW_DEEP 40
#define SBW_KEEP 14
struct sbw_stack {
	int n, run;
	uint64_t pc[SBW_DEEP];
};
static thread_t sbw_main;
static uintptr_t sbw_lo, sbw_hi;

static double
sbw_now(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (double)ts.tv_sec + ts.tv_nsec * 1e-9;
}

/* nothing here may take a lock (malloc, stdio) while the main thread is suspended */
static bool
sbw_take(struct sbw_stack *s)
{
	arm_thread_state64_t st;
	mach_msg_type_number_t n = ARM_THREAD_STATE64_COUNT;
	s->n = 0;
	if (thread_suspend(sbw_main) != KERN_SUCCESS) {
		return false;
	}
	bool ok = thread_get_state(sbw_main, ARM_THREAD_STATE64, (thread_state_t)&st, &n) == KERN_SUCCESS;
	if (ok) {
		uintptr_t fp = (uintptr_t)arm_thread_state64_get_fp(st), sp = (uintptr_t)arm_thread_state64_get_sp(st);
		s->pc[s->n++] = (uint64_t)arm_thread_state64_get_pc(st);
		s->pc[s->n++] = (uint64_t)arm_thread_state64_get_lr(st);
		while (s->n < SBW_DEEP && fp >= sp && fp >= sbw_lo && fp + 16 <= sbw_hi && (fp & 7) == 0) {
			uintptr_t next = ((uintptr_t *)fp)[0], ra = ((uintptr_t *)fp)[1];
			if (ra == 0) {
				break;
			}
			s->pc[s->n++] = ra;
			if (next <= fp) {
				break;
			}
			fp = next;
		}
	}
	thread_resume(sbw_main);
	return ok;
}

static void *
sbw_thread(void *arg)
{
	(void)arg;
	static struct sbw_stack keep[SBW_KEEP], cur;
	pthread_setname_np("sweet.sbwatch");
	uint64_t trap = (uint64_t)(uintptr_t)dlsym(RTLD_DEFAULT, "mach_msg2_trap");
	double now = sbw_now();
	if (now < 183.0) {
		usleep((useconds_t)((183.0 - now) * 1e6));
	}
	fprintf(stderr, "SBSTACK: sampling the main thread, mach_msg2_trap %llx\\n", (unsigned long long)trap);
	double t0 = 0;
	unsigned seen = 0, step = 1, total = 0, idle = 0, bursts = 0;
	int kept = 0, low = SBW_DEEP;
	while ((now = sbw_now()) < 254.0) {
		usleep(4000);
		if (!sbw_take(&cur)) {
			continue;
		}
		total++;
		/* idle: waiting for a message with the shortest stack seen doing that (the run loop itself) */
		bool msg = trap != 0 && cur.pc[0] - trap < 16;
		low = msg && cur.n < low ? cur.n : low;
		bool rest = msg && cur.n <= low + 1;
		idle += rest;
		if (!rest) {
			if (seen == 0) {
				t0 = now;
				kept = 0;
				step = 1;
			}
			if (seen % step == 0) {
				if (kept == SBW_KEEP) {         /* full: keep every second one, half as often from now on */
					for (int k = 0; k < SBW_KEEP / 2; k++) {
						keep[k] = keep[2 * k];
					}
					kept = SBW_KEEP / 2;
					step *= 2;
				}
				if (seen % step == 0) {
					thread_basic_info_data_t bi;
					mach_msg_type_number_t c = THREAD_BASIC_INFO_COUNT;
					cur.run = thread_info(sbw_main, THREAD_BASIC_INFO, (thread_info_t)&bi, &c) == KERN_SUCCESS ?
					    bi.run_state : 0;
					keep[kept++] = cur;
				}
			}
			seen++;
			continue;
		}
		if (seen > 0 && now - t0 >= 0.040 && bursts < 90) {
			bursts++;
			fprintf(stderr, "SBSTACK busy %.3f s for %.0f ms, %u samples, %d told\\n", t0, (now - t0) * 1e3, seen, kept);
			for (int k = 0; k < kept; k++) {
				for (int a = 0; a < keep[k].n; a += 14) {
					char line[230];
					int o = snprintf(line, sizeof(line), "SBSTACK %u.%d%s%c", bursts, k, a ? "+" : " ",
					    keep[k].run == TH_STATE_RUNNING ? 'R' : 'W');
					for (int f = a; f < keep[k].n && f < a + 14 && o < (int)sizeof(line) - 20; f++) {
						uint64_t pc = keep[k].pc[f] & 0xfffffffffull;
						bool c = pc >= 0x180000000ull && pc < 0x280000000ull;
						o += snprintf(line + o, sizeof(line) - (size_t)o, " %c%llx", c ? 'c' : 'p',
						    (unsigned long long)(c ? pc - 0x180000000ull : pc));
					}
					fprintf(stderr, "%s\\n", line);
				}
			}
		}
		seen = 0;
	}
	fprintf(stderr, "SBSTACK: done, %u samples, %u idle (stack of %d), %u busy stretches\\n", total, idle, low, bursts);
	return NULL;
}

/* called on the main thread (the library's constructor) */
static void
sbw_start(void)
{
	pthread_t me = pthread_self(), th;
	sbw_main = pthread_mach_thread_np(me);
	sbw_hi = (uintptr_t)pthread_get_stackaddr_np(me);
	sbw_lo = sbw_hi - pthread_get_stacksize_np(me);
	if (pthread_create(&th, NULL, sbw_thread, NULL) == 0) {
		pthread_detach(th);
	}
}

/* 1: SQLite logging installed (SpringBoard, SWEETGL_SQLLOG=1): nothing else runs here */"""),
    ("""		if (sgl_sqllog_install()) {
			return;""", """		if (sgl_sqllog_install()) {
			sbw_start();
			return;"""),
])

# Round 151 (speed), two causes measured in r149:
# 1. Clipped frames still painted the wallpaper under the cached copy (PCDROP
#    0x800, 40 of 60): the box was 1030 or 1057 wide, the pass's 1080. CA cuts
#    those rectangles itself, scissor off, and the automatic scissor left out
#    draws over 90 % of the target. Now only draws over all of it.
# 2. 40 % of SpringBoard's busy time in the swipes was the home pages' icon
#    views being removed and made again (updateVisibleColumnRange...). A folder
#    keeps one more page on each side (SBFloatyFolderView
#    +countOfAdditionalPagesToKeepVisibleInOneDirection), the home screen none.
#    Now it keeps 3 (SWEETGL_KEEP=n, 0: as before). Nothing looks different.
edit('eagl.c', [
    ("""	if ((long)(x1 - x0) * (y1 - y0) * 10 > (long)vp[2] * vp[3] * 9) {
		return false;           /* (nearly) the whole target anyway */
	}""", """	if (x0 <= vp[0] && y0 <= vp[1] && x1 >= vp[0] + vp[2] && y1 >= vp[1] + vp[3]) {
		return false;           /* the whole target anyway */
	}"""),
])
edit('sweetgl.c', [
    ("""/* called on the main thread (the library's constructor) */
static void
sbw_start(void)""", """#include <objc/runtime.h>
static unsigned long sbk_pages = 3;

static unsigned long
sbk_count(id self, SEL cmd)
{
	(void)self;
	(void)cmd;
	return sbk_pages;
}

/* round 151: the home screen's pages next to the shown one keep their icon views */
static void
sbk_start(void)
{
	const char *e = getenv("SWEETGL_KEEP");
	if (e != NULL && e[0] >= '0' && e[0] <= '9') {
		sbk_pages = (unsigned long)(e[0] - '0');
	}
	Class c = objc_getClass("SBRootFolderView"), up = objc_getClass("SBFolderView");
	SEL s = sel_registerName("countOfAdditionalPagesToKeepVisibleInOneDirection");
	Method m = up != Nil ? class_getClassMethod(up, s) : NULL;
	int ok = 0;
	if (sbk_pages != 0 && c != Nil && m != NULL) {
		/* inherited until now: added to the home screen's class only */
		ok = class_addMethod(object_getClass((id)c), s, (IMP)sbk_count, method_getTypeEncoding(m));
	}
	fprintf(stderr, "SBKEEP: %lu more home pages on each side: %s\\n", sbk_pages,
	    ok ? "set" : sbk_pages == 0 ? "off" : c == Nil ? "no class" : m == NULL ? "no method" : "already there");
}

/* called on the main thread (the library's constructor) */
static void
sbw_start(void)"""),
    ("""			sbw_start();
			return;""", """			sbk_start();
			sbw_start();
			return;"""),
])

# Round 153 (measuring): do the home pages kept ready (r151) slow the swipe to
# the Today View down (r148 15.3 fps, r150 12.5; r148's Calendar widget was
# blank there)? One boot, four times the same swipes, 22 s apart from 217 s
# of uptime: 0, 3, 0, 3 more pages. "SBKEEP now" tells each change.
# SWEETGL_KEEPAB=1: on (round 154: no difference, 3 pages stay). The stack sampler ends before (216 s).
edit('sweetgl.c', [
    ("""	(void)self;
	(void)cmd;
	return sbk_pages;""", """	(void)self;
	(void)cmd;
	static int ab = -1;
	static unsigned long last = 99;
	if (ab < 0) {
		const char *e = getenv("SWEETGL_KEEPAB");
		ab = e != NULL && e[0] == '1';
	}
	double t = (double)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9;
	unsigned long n = ab && t >= 217.0 && t < 305.0 && ((int)((t - 217.0) / 22.0) & 1) == 0 ? 0 : sbk_pages;
	if (n != last) {
		last = n;
		fprintf(stderr, "SBKEEP now %lu at %.1f s\\n", n, t);
	}
	return n;"""),
])
edit('sweetgl.c', [
    ("""	while ((now = sbw_now()) < 254.0) {""", """	while ((now = sbw_now()) < 216.0) {"""),
])

# Round 153 (measuring): the draws of a Today View frame (65-75 ms of GPU in
# ~21 passes, the screen stored and loaded again ~9 times; DRAWPROF never saw
# one). Round 142's sessions at 236 s would fall into the A/B phases: two
# sessions from 308 s instead, long enough for a whole frame (~190 draws).
# "CR ... over box" tells 40 more overlaps there.
edit('eagl.c', [
    ("""		if (dp.session >= 11 || ++k % 64 != 0) {""", """		if (dp.session >= 10 || ++k % 64 != 0) {"""),
    ("""		dp.next = dp.next < 236.0 ? 236.0 : dp.next;""", """		dp.next = dp.next < 308.0 ? 308.0 : dp.next;"""),
    ("""vp[3] != 1920 || dp.session >= 11 || t < dp.next) {""", """vp[3] != 1920 || dp.session >= 10 || t < dp.next) {"""),
    ("""		dp.left = 140;""", """		dp.left = dp.session > 8 ? 260 : 140;"""),
    ("""		dp.until = t + 0.6;""", """		dp.until = t + (dp.session > 8 ? 1.5 : 0.6);"""),
    ("""		dp.next = t + (dp.session > 8 ? 2.3 : 6.0);""", """		dp.next = t + (dp.session > 8 ? 4.0 : 6.0);"""),
    ("""					if (dp_now() > 183.0 && cr_ms.told < 60) {""", """					double now = dp_now();
					if (now > 183.0 && cr_ms.told < (now > 306.0 ? 100 : 60)) {"""),
])

# Round 154 (speed), two causes measured in r153 (Today View, 65-75 ms of GPU a frame):
# 1. "BDZ": the Today View has a backdrop group whose layers are 0x0 points
#    (BD log: "capture: layer 0x0", 2 items). CA still copies the whole screen
#    for it (one opaque 1242x2208 draw, ~5.2 ms) in 97 of 114 frames, and the
#    screen's pass is stored and loaded again around it (~4.7 ms). No draw
#    samples the copy. When every layer the group drew in its last pass was
#    empty, the copy is held back as an LZ target (round 144) of a third kind:
#    anything that reads it after all gets it from the screen first ("BDZ read";
#    three of those turn it off). SWEETGL_BDZ=0: off.
# 2. The wallpaper was drawn in full (~21 ms instead of ~7) in ~40 % of the
#    slow frames: all three kept starts were 20-draw ones taken at rest. A
#    start that a longer one follows lost its hits and went first, though every
#    moving frame needs it. Now a start that began another one (or the new
#    one) stays while it is in use (the longest of a frame in the last 20 s).
edit('eagl.c', [
    # 2. which kept start goes
    ("""	int qn, qvalid;
	unsigned hits;
	uint64_t q[PFX_MAX];
} pfx_e[PFX_ENTS];""", """	int qn, qvalid;
	unsigned hits;
	double tl, tl0;         /* round 154: when it was last the longest one of a run, and before that */
	bool stem;              /* another start began with it */
	uint64_t q[PFX_MAX];
} pfx_e[PFX_ENTS];"""),
    ("""			pfx_e[pfx_ei].hits--;   /* a longer start hides the one replayed before it */
		}
		pfx_to(e);
		pfx_e[e].hits++;""", """			pfx_e[pfx_ei].hits--;   /* a longer start hides the one replayed before it */
			pfx_e[pfx_ei].tl = pfx_e[pfx_ei].tl0;
		}
		pfx_to(e);
		pfx_e[e].tl0 = pfx_e[e].tl;
		pfx_e[e].tl = dp_now();
		pfx_e[e].hits++;"""),
    ("""	pfx_e[v].hits = 0;
	pfx_to(v);""", """	pfx_e[v].hits = 0;
	pfx_e[v].tl = pfx_e[v].tl0 = dp_now();
	pfx_e[v].stem = false;
	pfx_to(v);"""),
    # where a frame that missed the cache leaves each kept start
    ("""		if ((x == pfx_ei ? pfx.qvalid : pfx_e[x].qvalid) && pfx.n > pn.best &&""", """		if (pfx.n == 1) {
			pn.df[x] = 0;
		}
		if ((x == pfx_ei ? pfx.qvalid : pfx_e[x].qvalid) && pn.df[x] == 0 &&
		    pfx.n <= (x == pfx_ei ? pfx.qn : pfx_e[x].qn) && q[pfx.n - 1] != s) {
			pn.df[x] = pfx.n;
		}
		if ((x == pfx_ei ? pfx.qvalid : pfx_e[x].qvalid) && pfx.n > pn.best &&"""),
    ("""			char l[700] = "";
			pn.last = t;
			pn.told++;""", """			char l[700] = "";
			pn.last = t;
			pn.told++;
			for (int i = 0; i < PFX_ENTS; i++) {
				size_t o = strlen(l);
				snprintf(l + o, sizeof(l) - o, "%s%d/%d", i == 0 ? "; last run leaves the kept starts at draw " : " ",
				    pn.df[i] - 1, i == pfx_ei ? pfx.qn : pfx_e[i].qn);
			}"""),
    ("""static void
pfx_place(void)
{
	int v = -1;
	for (int i = 0; i < PFX_ENTS; i++) {
		if (i == pfx_ei && pfx.replayed) {
			continue;
		}""", """static bool
pfx_begins(int i, const uint64_t *q, int n)
{
	bool cur = i == pfx_ei;
	int m = (cur ? pfx.qvalid : pfx_e[i].qvalid) ? (cur ? pfx.qn : pfx_e[i].qn) : 0;
	return m > 0 && m < n && memcmp(cur ? pfx.q : pfx_e[i].q, q, sizeof(uint64_t) * (size_t)m) == 0;
}

static void
pfx_place(int k)
{
	int v = -1, most = 0;
	bool keep[PFX_ENTS], all = true;
	double now = dp_now();
	for (int i = 0; i < PFX_ENTS; i++) {
		keep[i] = pfx_begins(i, pfx.cur, k);
		for (int j = 0; j < PFX_ENTS && !keep[i]; j++) {
			bool cur = j == pfx_ei;
			keep[i] = j != i && (cur ? pfx.qvalid : pfx_e[j].qvalid) &&
			    pfx_begins(i, cur ? pfx.q : pfx_e[j].q, cur ? pfx.qn : pfx_e[j].qn);
		}
		pfx_e[i].stem |= keep[i];
		keep[i] = pfx_e[i].stem && now - pfx_e[i].tl < 20.0;
		all &= keep[i] || (i == pfx_ei && pfx.replayed);
	}
	for (int i = 0; i < PFX_ENTS; i++) {
		if (i == pfx_ei && pfx.replayed) {
			continue;
		}
		if (all) {
			/* every one begins another: the longest goes, the shortest serves most frames */
			int n = i == pfx_ei ? pfx.qn : pfx_e[i].qn;
			if (n > most) {
				most = n;
				v = i;
			}
			continue;
		}
		if (keep[i]) {
			continue;
		}"""),
    ("""	pfx_place();
	pfx_clean = 0;          /* the cache changes */""", """	pfx_place(k);
	pfx_clean = 0;          /* the cache changes */"""),
    # 1. a held copy of the screen
    ("""	int base;               /* what the rest holds: 0 the masked layer's copy, 1 the clear colour */""",
     """	int base;               /* what the rest holds: 0 the masked layer's copy, 1 the clear colour, 2 (round 154) the screen, src */
	GLuint src;
	bool drawn;             /* the screen changed since */"""),
    ("""static GLuint lz_fb;
static void *lz_fb_ctx;
""", """static GLuint lz_fb;
static void *lz_fb_ctx;
static struct { int on, arm; unsigned armed, held, reads, nofit, why[8]; } bdz = {.on = -1};
"""),
    ("""	lz_ms.mpx += (double)box[2] * box[3] * 1e-6;
	if (e->base == 0) {""", """	lz_ms.mpx += (double)box[2] * box[3] * 1e-6;
	if (e->base == 2) {
		if (glIsTexture(e->src) && nat_tex[e->src]) {
			pfx_quad(e->src, e->w, e->h, box);
		}
		return;
	}
	if (e->base == 0) {"""),
    ("""		bool drop = !big && (e->base == 1 ||""", """		bool drop = !big && (e->base != 0 ||"""),
    ("""	if (!sampled) {
		return;                 /* left bound from an earlier draw */
	}
	if (e->st == 2 && known && inside) {""", """	if (!sampled) {
		return;                 /* left bound from an earlier draw */
	}
	if (e->base == 2 && e->st == 1) {
		GLint vp[4] = {0};
		glGetIntegerv(GL_VIEWPORT, vp);
		sweet_drm_log("sweetgl: BDZ read: prog %d samples the held copy (tex %u) for a %dx%d target%s", prog, e->tex, vp[2],
		    vp[3], ++bdz.reads >= 3 ? ", off from now on" : "");
		if (bdz.reads >= 3) {
			bdz.on = 0;
		}
	}
	if (e->st == 2 && known && inside) {"""),
    ("""	lz_touch(0);
""", """	lz_touch_layers();
"""),
    ("""static void lz_touch_read_fb(void);
""", """static void lz_touch_read_fb(void);
static void lz_touch_layers(void);
"""),
    ("""/* a copy or read back from the bound read framebuffer comes */
static void
lz_touch_read_fb(void)
{""", """/* round 154: the masked layer's copy is about to change */
static void
lz_touch_layers(void)
{
	for (int i = 0; lz_used > 0 && i < LZ_N; i++) {
		if (lz[i].st != 0 && lz[i].base == 0) {
			lz_touch(lz[i].tex);
		}
	}
}

/* a copy or read back from the bound read framebuffer comes */
static void
lz_touch_read_fb(void)
{"""),
    ("""static void
cr_set(GLint x0, GLint y0, GLint x1, GLint y1)
{
	if (cr_on < 0) {""", """/* round 154: on the worker, before the draws of a backdrop capture that nobody shows */
static void
bdz_note(uint64_t a)
{
	(void)a;
	bdz.arm = 8;            /* CA first draws what it had collected for the screen */
	bdz.armed++;
}

/* the draw that copies the whole screen for such a capture: held back (true) */
static bool
bdz_hold(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if (bdz.arm <= 0) {
		return false;
	}
	bdz.arm--;
	GLint fb = 0, prog = 0, vp[4] = {0}, b[4] = {0};
	GLboolean cm[4] = {0};
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	GLuint t = pf_fb_tex(fb), s = unit_held[0];
	int why = 0;
	if (t == 0 || t >= 8192 || t >= TEXSZ_MAX || nat_tex[t]) {
		return false;           /* the screen itself: the copy is still to come */
	}
	int w = tex_w[t], h = tex_h[t];
	glGetIntegerv(GL_VIEWPORT, vp);
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	struct lz_prog *pi;
	float r[4] = {0};
	if (!lz_enabled() || w * h < LZ_MINPX || tex_src[t].kind != 't' || is_blur_s[t]) {
		why = 1;
	} else if (mode != GL_TRIANGLES || count != 6 || glIsEnabled(GL_BLEND) || glIsEnabled(GL_SCISSOR_TEST) || !cm[0] || !cm[1] ||
	    !cm[2] || !cm[3]) {
		why = 2;
	} else if (s == 0 || s >= TEXSZ_MAX || s >= 8192 || s == t || !nat_tex[s] || tex_argb[s] || tex_w[s] != w || tex_h[s] != h) {
		why = 3;
	} else if (vp[0] != 0 || vp[1] != 0 || vp[2] != w || vp[3] != h || !dp_bbox(itype, indices, first, count, b) || b[0] > 0 ||
	    b[1] > 0 || b[0] + b[2] < w || b[1] + b[3] < h) {
		why = 4;
	} else if ((pi = lz_info(prog)) == NULL || !pi->ok[0] || pi->noff > 0 || prog_texfn_kind(prog) != 0) {
		why = 5;
	} else {
		struct lz e = {.tex = s, .w = w, .h = h};
		if (!lz_reads(&e, prog, pi, 0, itype, indices, first, count, r) || r[0] > 2.0f || r[1] > 2.0f || r[2] < (float)w - 2.0f ||
		    r[3] < (float)h - 2.0f) {
			why = 6;
		}
	}
	bdz.arm = 0;
	if (why != 0) {
		bdz.nofit++;
		if (bdz.why[why]++ < 3) {
			sweet_drm_log("sweetgl: BDZ copy not held (%d): prog %d tex %u %c %dx%d from tex %u, n %d vp %dx%d box %d,%d %dx%d reads "
			    "%.0f,%.0f-%.0f,%.0f", why, prog, t, tex_src[t].kind ? tex_src[t].kind : '-', w, h, s, count, vp[2], vp[3],
			    b[0], b[1], b[2], b[3], (double)r[0], (double)r[1], (double)r[2], (double)r[3]);
		}
		return false;
	}
	(void)pf_drawn(fb);
	lz_new(t, w, h, 2)->src = s;
	bdz.held++;
	return true;
}

static void
cr_set(GLint x0, GLint y0, GLint x1, GLint y1)
{
	if (cr_on < 0) {"""),
    ("""		sweet_drm_log("sweetgl: CR %u reads""", """		if (bdz.armed != 0) {
			sweet_drm_log("sweetgl: BDZ %u captures for empty layers: %u copies of the screen held back, %u did not fit, %u read "
			    "after all in this run%s", bdz.armed, bdz.held, bdz.nofit, bdz.reads, bdz.on == 0 ? " (off)" : "");
			bdz.armed = bdz.held = bdz.nofit = 0;
		}
		sweet_drm_log("sweetgl: CR %u reads"""),
    ("""	pf_draw_note(0, NULL, first, count);
	bool as_set""", """	if (bdz_hold(mode, 0, NULL, first, count)) {
		SGL_POST(65);
		return;
	}
	pf_draw_note(0, NULL, first, count);
	bool as_set"""),
    ("""	pf_draw_note(type, indices, 0, count);
	bool as_set""", """	if (bdz_hold(mode, type, indices, 0, count)) {
		SGL_POST(67);
		return;
	}
	pf_draw_note(type, indices, 0, count);
	bool as_set"""),
    # CA's side: is a capture for nothing?
    ("""void
sgl_hook_log(uint64_t id, uint64_t x0, uint64_t x1, uint64_t x2, uint64_t x3, uint64_t lr)
{""", """/* round 154: per backdrop group, the layers it drew in its last passes (id 12: draw, 13: capture) */
void sgw_post(void (*fn)(uint64_t), uint64_t a);
static void
sgl_bdz(uint64_t id, uint64_t x0, uint64_t x1)
{
	static struct { uint64_t g; uint32_t pass, empty, last_empty, shown; } gr[32];
	static unsigned next;
	uint64_t L = id == 12 ? *(const uint64_t *)(uintptr_t)(x0 + 0x10) : x1;
	uint64_t R = id == 12 ? *(const uint64_t *)(uintptr_t)(x0 + 8) : x0;
	if (bdz.on < 0) {
		const char *e = getenv("SWEETGL_BDZ");
		bdz.on = !(e != NULL && e[0] == '0');
	}
	if (bdz.on == 0 || L == 0 || R == 0) {
		return;
	}
	uint64_t P = *(const uint64_t *)(uintptr_t)(R + 8), RL = *(const uint64_t *)(uintptr_t)(L + 0x18);
	uint64_t N = *(const uint64_t *)(uintptr_t)(L + 0x10);
	uint64_t bd = N ? *(const uint64_t *)(uintptr_t)(N + 0xe8) : 0;
	uint64_t g = bd ? *(const uint64_t *)(uintptr_t)(bd + 0x28) : 0;
	if (P == 0 || RL == 0 || g == 0) {
		return;
	}
	uint32_t pass = *(const uint32_t *)(uintptr_t)(P + 0xe0);
	const double *b = (const double *)(uintptr_t)(RL + 0x40);
	bool empty = b[2] == 0.0 && b[3] == 0.0;
	int i = 0;
	while (i < 32 && gr[i].g != g) {
		i++;
	}
	if (i == 32) {
		if (id == 13) {
			return;                 /* not drawn yet: nothing known */
		}
		i = (int)(next++ % 32);
		gr[i].g = g;
		gr[i].pass = pass;
		gr[i].empty = gr[i].last_empty = 0;
		gr[i].shown = pass - 1000;
	}
	if (gr[i].pass != pass) {
		gr[i].last_empty = pass - gr[i].pass <= 64 ? gr[i].empty : 0;
		gr[i].empty = 0;
		gr[i].pass = pass;
	}
	if (id == 12) {
		if (empty) {
			gr[i].empty++;
		} else {
			gr[i].shown = pass;
		}
		return;
	}
	uint64_t ib = *(const uint64_t *)(uintptr_t)(g + 0x40), ie = *(const uint64_t *)(uintptr_t)(g + 0x48);
	uint64_t key = *(const uint64_t *)(uintptr_t)(bd + 0x18);
	uint32_t n = ib != 0 && ie > ib ? (uint32_t)((ie - ib) / 0xa8) : 0;
	if (empty && n > 0 && *(const uint32_t *)(uintptr_t)(g + 0x1b0) == pass &&
	    *(const uint64_t *)(uintptr_t)(ib + 0xa8 * (uint64_t)(n - 1)) == key && gr[i].last_empty >= n &&
	    pass - gr[i].shown > 64) {
		sgw_post(bdz_note, 0);
	}
}

void
sgl_hook_log(uint64_t id, uint64_t x0, uint64_t x1, uint64_t x2, uint64_t x3, uint64_t lr)
{"""),
    ("""	if (id >= 12) {
		sgl_bd_log(id, x0, x1);""", """	if (id >= 12) {
		sgl_bdz(id, x0, x1);
		sgl_bd_log(id, x0, x1);"""),
])

# Round 155 (speed, App Library): while the App Library slides in, the page
# behind it stands still. CA draws it in full every frame (57 draws, ~8.5 ms),
# blurs it into 313x554 and covers it with that opaque blur. The cache ended at
# draw 39: draw 40, a folder icon, samples a target drawn in an earlier frame
# (the folder's own small blur; the dock has one too), and drawn targets had no
# fingerprint. Now such a texture is told by how often it was uploaded and
# drawn into ("PFX targets by version"); a draw into a target that cannot be
# named makes all of them new, and one drawn into in this frame or the last
# still ends the run as before. Runs may be 96 draws long (was 40). With the
# whole page in the cache the blur reads the cache, and the page itself is
# dropped under the cover. Covers keep the old rule: a blur that changes with
# every frame must not start runs. SWEETGL_RV=0: off.
edit('eagl.c', [
    ("""#define PFX_MAX 40
""", """#define PFX_MAX 96
"""),
    ("""static GLuint pfx_clean;
/* something is about to be drawn into the bound draw framebuffer fb */
static GLuint
pf_drawn(GLint fb)
{
	GLuint t = pf_fb_tex(fb);
""", """static GLuint pfx_clean;
static uint32_t pf_rver[8192], pf_repoch;       /* round 155: draws and clears into a texture; into targets not known */
static uint32_t pf_rfr[8192], pf_efr, pf_frame = 2;     /* the frame of the last one */
static struct { int on; unsigned used, unknown, longest; } pf_rv = {.on = -1};
/* something is about to be drawn into the bound draw framebuffer fb */
static GLuint
pf_drawn(GLint fb)
{
	GLuint t = pf_fb_tex(fb);
	if (t > 0 && t < 8192) {
		pf_rver[t]++;
		pf_rfr[t] = pf_frame;
	} else {
		pf_repoch++;
		pf_efr = pf_frame;
		pf_rv.unknown++;
	}
"""),
    ("""	if (t >= 8192 || t >= TEXSZ_MAX || (rec == NULL && (pf_rt[t] || pf_tbad[t]))) {
		return pfx_no""", """	if (pf_rv.on < 0) {
		const char *e = getenv("SWEETGL_RV");
		pf_rv.on = !(e != NULL && e[0] == '0');
	}
	bool byver = rec == NULL && pf_rv.on > 0 && pfx_onrun && t < 8192 && t < TEXSZ_MAX && (pf_rt[t] || pf_tbad[t]) &&
	    tex_src[t].kind == 't' && !nat_tex[t] && !is_blur_s[t] && pf_frame - pf_rfr[t] >= 2 && pf_frame - pf_efr >= 2;
	if (t >= 8192 || t >= TEXSZ_MAX || (rec == NULL && !byver && (pf_rt[t] || pf_tbad[t]))) {
		return pfx_no"""),
    ("""	if (kind == 'r') {
		ver = rec->h64;
	} else if""", """	if (kind == 'r') {
		ver = rec->h64;
	} else if (byver) {
		const uint32_t v[4] = {pf_tver[t], pf_rver[t], pf_repoch, 0x155};
		ver = pfx_hash(1469598103934665603ull, v, sizeof(v));
		pf_rv.used++;
	} else if"""),
    # a run that a cover ends is worth keeping whole, also when a shorter start was replayed in it
    ("""	if (cover) {
		pfx_end(true);
		pc.clip = 0;""", """	if (cover) {
		if (pf_rv.on > 0 && pfx.active && !pc.clip && !pfx.nosave && pfx.replayed && pfx.match && pfx.track &&
		    pfx.n >= pfx.qn + 8 && pfx.n == pfx.hn[pfx.slot] && fbo == pfx.fbo && sgl_current == pfx.ctx) {
			pfx.grown++;
			pfx_capture(pfx.n, "whole run under a cover");
		}
		pfx_end(true);
		pc.clip = 0;"""),
    ("""	if (how == 2) {
		pn_end();""", """	if (how == 2) {
		pf_frame++;
		pn_end();"""),
    ("""			pf_tver[dt]++;
			pf_tbad[dt] = 1;""", """			pf_tver[dt]++;
			pf_rfr[dt] = pf_frame;
			pf_tbad[dt] = 1;"""),
    ("""	int e = pfx_find(pfx.n);
	if (e >= 0) {""", """	int e = pfx_find(pfx.n);
	if (e >= 0 && (unsigned)pfx.n > pf_rv.longest) {
		pf_rv.longest = (unsigned)pfx.n;
	}
	if (e >= 0) {"""),
    ("""		sweet_drm_log("sweetgl: CR %u reads""", """		sweet_drm_log("sweetgl: PFX targets by version: %u sampled, %u draws into unknown targets, longest start replayed %u draws",
		    pf_rv.used, pf_rv.unknown, pf_rv.longest);
		pf_rv.used = pf_rv.unknown = pf_rv.longest = 0;
		sweet_drm_log("sweetgl: CR %u reads"""),
])

# Round 156 (speed, App Library and swipes): two causes from r155's log.
# 1. The page's cached starts (39, 49, 57, 57, 63 draws and the 10 every swipe
#    needs) did not fit in 3 places: ~20 captures per 8 s, each one a frame
#    that draws everything (~26 ms), the masked layer (7.6 ms) and the copy.
#    Now 6 places (8 MB each); of equally little used ones the oldest goes.
# 2. The masked layer that came from its copy was often drawn all the same:
#    CA draws its next small thing (3 draws) into the same texture, and LZ
#    dropped the hidden layer only 11 times in a phase with ~60 such passes
#    (8.4 ms each; home 89 of ~220). The PC test drops all of them, so on the
#    phone something ends LZ's entry, or Mesa refuses. Now the waiting layer is
#    remembered apart from the entry (lz_lay), until something is drawn into its
#    texture, clears or copies it; only a batch that still waits is dropped, so
#    nothing that was read is lost. "LZ layer kept" says why one is drawn.
edit('eagl.c', [
    ("""#define PFX_ENTS 3
""", """#define PFX_ENTS 6
"""),
    ("""		if (v < 0 || pfx_e[i].hits < pfx_e[v].hits) {""",
     """		if (v < 0 || pfx_e[i].hits < pfx_e[v].hits || (pfx_e[i].hits == pfx_e[v].hits && pfx_e[i].tl < pfx_e[v].tl)) {"""),
    ("""			sweet_drm_log("sweetgl: PFX starts kept: %d %d %d draws, used %u %u %u times", qn[0], qn[1], qn[2],
			    pfx_e[0].hits, pfx_e[1].hits, pfx_e[2].hits);""",
     """			char kl[160] = "";
			for (int i = 0; i < PFX_ENTS; i++) {
				size_t o = strlen(kl);
				snprintf(kl + o, sizeof(kl) - o, " %d/%u", qn[i], pfx_e[i].hits);
			}
			sweet_drm_log("sweetgl: PFX starts kept (draws/used):%s", kl);"""),
    ("""static void
lz_free(struct lz *e)
{
	e->st = 0;
	lz_used--;
}
""", """/* round 156: the masked layer that waits in Mesa, apart from lz[]; line, prog: what ended its entry there */
static struct { GLuint tex; uint32_t tver; int w, h, line; GLint prog; uint64_t h64; } lz_lay;
static struct { unsigned back, big, gone, refused, why[8], told; } lz_ly;

static void
lz_free_at(struct lz *e, int line)
{
	if (e->base == 0 && e->st == 1 && lz_lay.tex == e->tex && lz_lay.line == 0) {
		lz_lay.line = line;
		glGetIntegerv(GL_CURRENT_PROGRAM, &lz_lay.prog);
	}
	e->st = 0;
	lz_used--;
}
#define lz_free(e) lz_free_at(e, __LINE__)
"""),
    ("""static void
lz_touch(GLuint tex)
{
	if (lz_used == 0""", """static void
lz_touch(GLuint tex)
{
	if (tex == 0 || tex == lz_lay.tex) {
		lz_lay.tex = 0;
	}
	if (lz_used == 0"""),
    ("""		lz_new(tex, w, h, 0)->h64 = pfx_m.h64;
""", """		lz_new(tex, w, h, 0)->h64 = pfx_m.h64;
		lz_lay.tex = tex;
		lz_lay.tver = pf_tver[tex];
		lz_lay.w = w;
		lz_lay.h = h;
		lz_lay.h64 = pfx_m.h64;
		lz_lay.line = 0;
		lz_lay.prog = 0;
"""),
    ("""lz_clear(GLbitfield mask, const GLfloat cc[4], bool sc_on, const GLint sc[4])
{
	if (!lz_enabled()""", """lz_clear(GLbitfield mask, const GLfloat cc[4], bool sc_on, const GLint sc[4])
{
	if (lz_lay.tex != 0) {
		GLint lfb = 0;
		glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &lfb);
		GLuint lt = pf_fb_tex(lfb);
		if (lt == 0 || lt == lz_lay.tex) {
			lz_lay.tex = 0;
		}
	}
	if (!lz_enabled()"""),
    ("""static void
lz_draw(GLuint t, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if (lz_used == 0 || sgl_current != pfx.ctx) {
		return;
	}
""", """static void
lz_kept(const struct lz *e, const char *why, int a, GLint b, int x0, int y0, int x1, int y1)
{
	if (lz_ly.told >= 40 || dp_now() < 183.0) {
		return;
	}
	lz_ly.told++;
	GLint prog = 0, sc[4] = {0};
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	sweet_drm_log("sweetgl: LZ layer kept at %.2f s: tex %u %dx%d, next prog %d box %d,%d-%d,%d (scissor %d %d,%d %dx%d): %s %d %d; "
	    "entry ended at eagl.c line %d by prog %d", dp_now(), e->tex, e->w, e->h, prog, x0, y0, x1, y1,
	    glIsEnabled(GL_SCISSOR_TEST), sc[0], sc[1], sc[2], sc[3], why, a, b, lz_lay.line, lz_lay.prog);
}

static void
lz_draw(GLuint t, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if ((lz_used == 0 && lz_lay.tex == 0) || sgl_current != pfx.ctx) {
		return;
	}
"""),
    ("""	struct lz *e = t != 0 && t < 8192 ? lz_of(t) : NULL;
	if (e == NULL) {
		return;
	}
	GLint b[4]""", """	struct lz *e = t != 0 && t < 8192 ? lz_of(t) : NULL;
	if (t == 0) {
		lz_lay.tex = 0;         /* a target that cannot be named: it may be the layer's */
	}
	bool lay = t != 0 && t == lz_lay.tex && lz_lay.tver == pf_tver[t];
	if (e == NULL && lay && lz_enabled()) {
		/* its entry is gone, its batch may still wait */
		e = lz_new(t, lz_lay.w, lz_lay.h, 0);
		e->h64 = lz_lay.h64;
		lz_ly.back++;
	}
	if (t == lz_lay.tex) {
		lz_lay.tex = 0;         /* from here on it holds more than the layer */
	}
	if (e == NULL) {
		return;
	}
	GLint b[4]"""),
    ("""		if (e->base == 0 && !dropped) {
			lz_free(e);     /* its batch has everything, or it is in memory */""", """		if (e->base == 0 && !dropped) {
			if (drop) {
				int bit = 0;
				while (bit < 7 && !(sweet_kill_why >> bit & 1)) {
					bit++;
				}
				lz_ly.why[bit]++;
			}
			lz_ly.big += big;
			lz_ly.gone += !big && !drop;
			lz_ly.refused += drop;
			lz_kept(e, big ? "large" : drop ? "Mesa refused" : "copy gone", drop ? (int)sweet_kill_why : 0, count, x0, y0, x1, y1);
			lz_free(e);     /* its batch has everything, or it is in memory */"""),
    ("""		sweet_drm_log("sweetgl: PC %u clipped runs""", """		sweet_drm_log("sweetgl: LZ layers: %u entries back, kept %u large, %u copy gone, %u refused by Mesa (no batch %u, closed %u, "
		    "effects %u, other target %u, not waiting %u)", lz_ly.back, lz_ly.big, lz_ly.gone, lz_ly.refused, lz_ly.why[0],
		    lz_ly.why[1], lz_ly.why[2], lz_ly.why[3], lz_ly.why[4]);
		lz_ly.back = lz_ly.big = lz_ly.gone = lz_ly.refused = 0;
		memset(lz_ly.why, 0, sizeof(lz_ly.why));
		sweet_drm_log("sweetgl: PC %u clipped runs"""),
])

# Round 157 (speed, App Library): four causes from r156's log.
# 1. CA leaves a scissor of the whole screen on for the header and the status
#    bar (r156: draws of 3x12 px loaded and stored all of 1080x1920, ~6 ms a
#    pass, ~100 passes in 8 s). sgl_auto_scissor only bounded draws without a
#    scissor; now one that is much larger than the draw shrinks to it for the
#    draw itself (sc_shrink), so every fingerprint still sees CA's own.
# 2. The page behind the App Library got a new fingerprint with every swipe,
#    because a folder icon's small backdrop is drawn again and was told apart by
#    how often that happened: 20 captures in 8 s (~25 ms each). Small targets
#    drawn at least 4 frames ago are now known by the pixels the draw reads
#    (ct_hash, once for each time they are drawn; sweet_peek does not wait).
# 3. LZ had 8 places and the App Library clears more targets than that: the
#    masked layer lost its place and was drawn (7 draws, 8.3 ms). Now 32.
# 4. mesa-fixup.py: a capture's blit no longer submits the batches that wait.
edit('eagl.c', [
    ("""#define LZ_N 8
""", """#define LZ_N 32
"""),
    ("""#define PFX_ENTS 6
""", """#define PFX_ENTS 8
"""),
    # 1
    ("""/* before a draw: is it profiled? (describes it in dp.desc) */""", """/* round 157: CA's scissor is much larger than the draw: the draw's box for as long as it is drawn (true: old holds CA's) */
static struct { int on; unsigned n; double mpx; } sc_sh = {.on = -1};

static bool
sc_shrink(bool as_set, GLenum itype, const void *indices, GLint first, GLsizei count, GLint old[4])
{
	if (sc_sh.on < 0) {
		const char *e = getenv("SWEETGL_SHRINK");
		sc_sh.on = !(e != NULL && e[0] == '0');
	}
	if (as_set || sc_sh.on == 0 || !glIsEnabled(GL_SCISSOR_TEST)) {
		return false;
	}
	GLint box[4] = {0}, vp[4] = {0};
	glGetIntegerv(GL_SCISSOR_BOX, old);
	glGetIntegerv(GL_VIEWPORT, vp);
	/* what of it lies in the viewport */
	GLint x0 = old[0] > vp[0] ? old[0] : vp[0], y0 = old[1] > vp[1] ? old[1] : vp[1];
	GLint x1 = old[0] + old[2] < vp[0] + vp[2] ? old[0] + old[2] : vp[0] + vp[2];
	GLint y1 = old[1] + old[3] < vp[1] + vp[3] ? old[1] + old[3] : vp[1] + vp[3];
	long had = x1 > x0 && y1 > y0 ? (long)(x1 - x0) * (y1 - y0) : 0;
	if (had < 16384 || !dp_bbox(itype, indices, first, count, box)) {
		return false;
	}
	/* as sgl_auto_scissor: up to 3 pixels more on every side */
	if (!(dp_f[0] > -1e6f && dp_f[1] > -1e6f && dp_f[2] < 1e6f && dp_f[3] < 1e6f)) {
		return false;
	}
	GLint bx0 = (GLint)__builtin_floorf(dp_f[0]) - 2, by0 = (GLint)__builtin_floorf(dp_f[1]) - 2;
	GLint bx1 = (GLint)__builtin_ceilf(dp_f[2]) + 2, by1 = (GLint)__builtin_ceilf(dp_f[3]) + 2;
	x0 = bx0 > x0 ? bx0 : x0;
	y0 = by0 > y0 ? by0 : y0;
	x1 = bx1 < x1 ? bx1 : x1;
	y1 = by1 < y1 ? by1 : y1;
	if (x1 <= x0 || y1 <= y0) {
		return false;
	}
	long has = (long)(x1 - x0) * (y1 - y0);
	if (has * 4 > had * 3) {
		return false;
	}
	glScissor(x0, y0, x1 - x0, y1 - y0);
	sc_sh.n++;
	sc_sh.mpx += (double)(had - has) * 1e-6;
	return true;
}

/* before a draw: is it profiled? (describes it in dp.desc) */"""),
    ("""	fm_draw(mode, first, count, 0, NULL, false);
	pfx_c_unbind""", """	GLint shs[4];
	bool sh_on = sc_shrink(as_set, 0, NULL, first, count, shs);
	fm_draw(mode, first, count, 0, NULL, false);
	if (sh_on) {
		glScissor(shs[0], shs[1], shs[2], shs[3]);
	}
	pfx_c_unbind"""),
    ("""	fm_draw(mode, 0, count, type, indices, true);
	pfx_c_unbind""", """	GLint shs[4];
	bool sh_on = sc_shrink(as_set, type, indices, 0, count, shs);
	fm_draw(mode, 0, count, type, indices, true);
	if (sh_on) {
		glScissor(shs[0], shs[1], shs[2], shs[3]);
	}
	pfx_c_unbind"""),
    # 2
    ("""/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */""",
     """/* round 157: the draw pfx_sig looks at, for what it reads of a small target */
static struct { GLenum itype; const void *indices; GLint first, prog; GLsizei count; } ct_dw;
static struct { int on; unsigned reads, hits, fresh, whole, fail, kinds; double us, most; } ct = {.on = -1};
static int ct_hash(GLuint t, GLint unit, uint64_t *h);

/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */"""),
    ("""	char kind = rec != NULL ? 'r' : tex_src[t].kind;
	uint64_t ver = 0;
	if (kind == 'r') {
		ver = rec->h64;
	} else if (byver) {""", """	char kind = rec != NULL ? 'r' : tex_src[t].kind;
	uint64_t ver = 0;
	int cts = byver ? ct_hash(t, unit, &ver) : 0;
	if (cts < 0) {
		return pfx_no(__LINE__, (int)t, (int)(pf_frame - pf_rfr[t]), 0);        /* soon */
	}
	if (cts > 0) {
		kind = 'c';             /* whichever texture holds it */
	} else if (kind == 'r') {
		ver = rec->h64;
	} else if (byver) {"""),
    ("""	struct pfx_pinfo *pi = pfx_info(prog);
	if (pi == NULL || pi->bad) {
		return pfx_no(pi != NULL ? pi->why : __LINE__, pi != NULL ? pi->why_a : 0, 0, 0);
	}
""", """	struct pfx_pinfo *pi = pfx_info(prog);
	if (pi == NULL || pi->bad) {
		return pfx_no(pi != NULL ? pi->why : __LINE__, pi != NULL ? pi->why_a : 0, 0, 0);
	}
	ct_dw.itype = itype;
	ct_dw.indices = indices;
	ct_dw.first = first;
	ct_dw.count = count;
	ct_dw.prog = prog;
"""),
    ("""/* before a draw into texture t (0: none): put back what the draw may read or leave showing */""",
     """/* the texels of t that ct_dw samples through texture unit u, into b (false: not known) */
static bool
ct_box(GLuint t, GLint u, int b[4])
{
	struct pfx_pinfo *pp = pfx_info(ct_dw.prog);
	struct lz_prog *pi = lz_info(ct_dw.prog);
	if (pp == NULL || pi == NULL || pp->bad || prog_texfn_kind(ct_dw.prog) != 0) {
		return false;
	}
	struct lz e = {.tex = t, .w = tex_w[t], .h = tex_h[t]};
	bool any = false;
	b[0] = b[1] = 1 << 20;
	b[2] = b[3] = 0;
	for (int i = 0; i < pp->nu; i++) {
		for (GLint j = 0; pp->u[i].ty == GL_SAMPLER_2D && j < pp->u[i].sz; j++) {
			GLint un = -1;
			glGetUniformiv((GLuint)ct_dw.prog, pp->u[i].loc + j, &un);
			if (un != u) {
				continue;
			}
			int k = 0;
			while (k < 4 && !(pi->ok[k] && pi->samp[k] == pp->u[i].loc && j == 0)) {
				k++;
			}
			float f[4];
			if (k == 4 || !lz_reads(&e, ct_dw.prog, pi, k, ct_dw.itype, ct_dw.indices, ct_dw.first, ct_dw.count, f)) {
				return false;
			}
			any = true;
			b[0] = (int)f[0] < b[0] ? (int)f[0] : b[0];
			b[1] = (int)f[1] < b[1] ? (int)f[1] : b[1];
			b[2] = (int)f[2] + 1 > b[2] ? (int)f[2] + 1 : b[2];
			b[3] = (int)f[3] + 1 > b[3] ? (int)f[3] + 1 : b[3];
		}
	}
	b[2] = b[2] > e.w ? e.w : b[2];
	b[3] = b[3] > e.h ? e.h : b[3];
	return any && b[2] > b[0] && b[3] > b[1];
}

#define CT_N 16
#define CT_PX 41616             /* 204x204 */
/* a small target by the pixels this draw reads of it: 1 told, 0 not possible, -1 not yet (the GPU may still draw it) */
static int
ct_hash(GLuint t, GLint unit, uint64_t *h)
{
	static struct { GLuint t; uint32_t tver, rver, epoch; int b[4]; uint64_t h; } c[CT_N];
	static unsigned next;
	static uint32_t px[CT_PX];
	if (ct.on < 0) {
		const char *e = getenv("SWEETGL_CT");
		ct.on = !(e != NULL && e[0] == '0');
	}
	int b[4] = {0}, w = tex_w[t], hh = tex_h[t];
	if (ct.on == 0 || w <= 0 || hh <= 0) {
		return 0;
	}
	bool part = ct_box(t, unit, b);
	if (!part) {
		b[0] = b[1] = 0;
		b[2] = w;
		b[3] = hh;
	}
	long n = (long)(b[2] - b[0]) * (b[3] - b[1]);
	if (n > CT_PX) {
		return 0;
	}
	/* at most 3 frames are on their way to the screen */
	if (pf_frame - pf_rfr[t] < 4 || pf_frame - pf_efr < 4) {
		ct.fresh++;
		return -1;
	}
	for (int i = 0; i < CT_N; i++) {
		if (c[i].t == t && c[i].tver == pf_tver[t] && c[i].rver == pf_rver[t] && c[i].epoch == pf_repoch &&
		    memcmp(c[i].b, b, sizeof(b)) == 0) {
			*h = c[i].h;
			ct.hits++;
			return 1;
		}
	}
	struct timespec t0, t1;
	clock_gettime(CLOCK_MONOTONIC, &t0);
	int f = sweet_peek(t, b[0], b[1], b[2] - b[0], b[3] - b[1], px);
	clock_gettime(CLOCK_MONOTONIC, &t1);
	if (f == 0) {
		ct.fail++;
		return 0;
	}
	double us = (double)(t1.tv_sec - t0.tv_sec) * 1e6 + (double)(t1.tv_nsec - t0.tv_nsec) * 1e-3;
	ct.reads++;
	ct.whole += !part;
	ct.us += us;
	ct.most = us > ct.most ? us : ct.most;
	uint64_t v = pfx_hash(1469598103934665603ull, px, sizeof(px[0]) * (size_t)n);
	PFX_H(v, f);
	PFX_H(v, b[0]);
	PFX_H(v, b[1]);
	PFX_H(v, b[2]);
	PFX_H(v, b[3]);
	bool seen = false;
	for (int i = 0; i < CT_N; i++) {
		seen |= c[i].t != 0 && c[i].h == v;
	}
	ct.kinds += !seen;
	unsigned k = next++ % CT_N;
	c[k].t = t;
	c[k].tver = pf_tver[t];
	c[k].rver = pf_rver[t];
	c[k].epoch = pf_repoch;
	memcpy(c[k].b, b, sizeof(b));
	c[k].h = v;
	*h = v;
	static unsigned told;
	if (told++ < 24) {
		sweet_drm_log("sweetgl: CT tex %u %dx%d: prog %d reads %d,%d-%d,%d%s, content %08x%s, %.0f us", t, w, hh, ct_dw.prog, b[0],
		    b[1], b[2], b[3], part ? "" : " (all: not followed)", (unsigned)v, seen ? " (seen)" : "", us);
	}
	return 1;
}

/* before a draw into texture t (0: none): put back what the draw may read or leave showing */"""),
    ("""		sweet_drm_log("sweetgl: LZ layers: %u entries back""", """		sweet_drm_log("sweetgl: CT %u reads of small targets (%u whole, %.0f us, most %.0f), %u new contents, %u known, %u too fresh, "
		    "%u failed; SC %u large scissors shrunk, %.0f Mpx less", ct.reads, ct.whole, ct.us, ct.most, ct.kinds, ct.hits,
		    ct.fresh, ct.fail, sc_sh.n, sc_sh.mpx);
		ct.reads = ct.whole = ct.kinds = ct.hits = ct.fresh = ct.fail = sc_sh.n = 0;
		ct.us = ct.most = sc_sh.mpx = 0;
		sweet_drm_log("sweetgl: LZ layers: %u entries back"""),
])

# Round 158 (speed, App Library).
# 1. sgl_vcm (the vibrant colour matrix sweetgl puts back into CA's shaders)
#    reads gl_LastFragData, but its shader never asked for the extension, so
#    Mesa refused it ("gl_LastFragData undeclared") and every such draw used
#    the emulation: a glFlush, also for draws that came from the cache. r157:
#    3-4 a frame in the App Library (none on the home screen), each ending the
#    screen's pass, which the next draw then loads again ("Gallium flush",
#    4-15 draws). "fbfetch flushes" now counts CA's feedback draws too.
# 2. A start that would only become longer is copied (~25 ms) once its draws
#    came in 4 frames, not 2: the blur in front of the page made 16-20 new
#    ones in 8 s, used 0-10 times.
# 3. Log: "LAY" = a large layer that was drawn after all, with what happened
#    to its entry in lz[] before (r157: "0 layers dropped", no reason known).
edit('eagl.c', [
    ("""	const char *ext = strstr(src, "sgl_vblur(") ? "#extension GL_OES_standard_derivatives : enable\\n" : "";
""", """	bool vb = strstr(src, "sgl_vblur(") != NULL, vc = strstr(src, "sgl_vcm(") != NULL;
	const char *ext = vb && vc ? "#extension GL_OES_standard_derivatives : enable\\n#extension GL_EXT_shader_framebuffer_fetch : enable\\n" :
	    vb ? "#extension GL_OES_standard_derivatives : enable\\n" :
	    vc ? "#extension GL_EXT_shader_framebuffer_fetch : enable\\n" : "";
"""),
    ("""	{
		extern uint32_t sweet_drm_win_fbfetch;
		sweet_drm_win_fbfetch++;
	}
	sgl_texture_barrier();
""", """	sgl_texture_barrier();
"""),
    ("""sgl_texture_barrier(void)
{
""", """sgl_texture_barrier(void)
{
	extern uint32_t sweet_drm_win_fbfetch;
	sweet_drm_win_fbfetch++;
"""),
    # 2
    ("""/* copy the run's framebuffer, as its first k draws left it (now), into the cache */
""", """#define PG_N 32
static struct { int need; unsigned waited, taken; } pg = {.need = -1};
/* round 158: a longer start pays its copy back only if it stays: its k draws came in enough frames */
static bool
pfx_stays(int k)
{
	static struct { uint64_t h; uint32_t frame, stamp; int n; } g[PG_N];
	static uint32_t stamp;
	if (pg.need < 0) {
		const char *e = getenv("SWEETGL_GROW");
		pg.need = e != NULL && atoi(e) > 0 ? atoi(e) : 4;
	}
	uint64_t h = pfx_hash(1469598103934665603ull, pfx.cur, sizeof(pfx.cur[0]) * (size_t)k);
	int o = 0;
	for (int i = 0; i < PG_N; i++) {
		if (g[i].n > 0 && g[i].h == h) {
			o = i;
			break;
		}
		if (g[i].stamp < g[o].stamp) {
			o = i;
		}
	}
	if (g[o].n == 0 || g[o].h != h) {
		g[o].h = h;
		g[o].n = 1;             /* and the frame before had it too */
		g[o].frame = pf_frame - 1;
	}
	if (g[o].frame != pf_frame) {
		g[o].frame = pf_frame;
		g[o].n++;
	}
	g[o].stamp = ++stamp;
	bool yes = g[o].n >= pg.need;
	pg.taken += yes;
	pg.waited += !yes;
	return yes;
}

/* copy the run's framebuffer, as its first k draws left it (now), into the cache */
"""),
    ("""	if (pfx_find(k) >= 0) {
		return;
	}
	double t = dp_now();
""", """	if (pfx_find(k) >= 0 || (pfx.replayed && !pfx_stays(k))) {
		return;
	}
	double t = dp_now();
"""),
    # 3
    ("""static struct { unsigned back, big, gone, refused, why[8], told; } lz_ly;
""", """static struct { unsigned back, big, gone, refused, why[8], told; } lz_ly;
/* round 158: what happened to the layers' entries last: eagl.c line, texture, program */
#define LV_N 8
static struct { int line; GLuint tex; GLint prog; uint32_t frame; } lv[LV_N];
static unsigned lv_n;
static void
lz_event(int line, GLuint tex)
{
	unsigned k = lv_n++ % LV_N;
	lv[k].line = line;
	lv[k].tex = tex;
	lv[k].frame = pf_frame;
	glGetIntegerv(GL_CURRENT_PROGRAM, &lv[k].prog);
}
#define LZ_EV(tex) lz_event(__LINE__, tex)

void sweetgl_layer_drawn(int lazy, unsigned w, unsigned h, unsigned draws, const char *why, unsigned rw, unsigned rh);
void
sweetgl_layer_drawn(int lazy, unsigned w, unsigned h, unsigned draws, const char *why, unsigned rw, unsigned rh)
{
	static unsigned told;
	struct timespec now;
	clock_gettime(CLOCK_MONOTONIC, &now);
	if (told >= 60 || now.tv_sec < 222) {
		return;
	}
	told++;
	char s[256] = "";
	for (unsigned i = lv_n > LV_N ? lv_n - LV_N : 0; i != lv_n; i++) {
		size_t l = strlen(s);
		snprintf(s + l, sizeof(s) - l, " %d:%u/p%d-%u", lv[i % LV_N].line, lv[i % LV_N].tex, lv[i % LV_N].prog,
		    pf_frame - lv[i % LV_N].frame);
	}
	sweet_drm_log("sweetgl: LAY %ux%u drawn at %ld.%02ld s: %u draws, %s, ended: %s by %ux%u; line:tex/prog-frames ago%s", w, h,
	    (long)now.tv_sec, now.tv_nsec / 10000000, draws, lazy ? "waited" : "did not wait", why, rw, rh, s);
}
"""),
    ("""	if (e->base == 0 && e->st == 1 && lz_lay.tex == e->tex && lz_lay.line == 0) {
""", """	if (e->base == 0 && e->st == 1) {
		lz_event(line, e->tex);
	}
	if (e->base == 0 && e->st == 1 && lz_lay.tex == e->tex && lz_lay.line == 0) {
"""),
    ("""	if (tex == 0 || tex == lz_lay.tex) {
		lz_lay.tex = 0;
	}
""", """	if (tex == 0 || tex == lz_lay.tex) {
		if (lz_lay.tex != 0) {
			LZ_EV(tex);
		}
		lz_lay.tex = 0;
	}
"""),
    ("""		if (lt == 0 || lt == lz_lay.tex) {
			lz_lay.tex = 0;
""", """		if (lt == 0 || lt == lz_lay.tex) {
			LZ_EV(lt);
			lz_lay.tex = 0;
"""),
    ("""		lz_new(tex, w, h, 0)->h64 = pfx_m.h64;
""", """		LZ_EV(tex);
		lz_new(tex, w, h, 0)->h64 = pfx_m.h64;
"""),
    ("""	if (t == lz_lay.tex) {
		lz_lay.tex = 0;         /* from here on it holds more than the layer */
""", """	if (t != 0 && t == lz_lay.tex) {
		LZ_EV(t);
		lz_lay.tex = 0;         /* from here on it holds more than the layer */
"""),
    ("""		sweet_drm_log("sweetgl: LZ layers: %u entries back""", """		sweet_drm_log("sweetgl: PG longer starts: %u copied, %u not yet seen in %d frames", pg.taken, pg.waited, pg.need);
		pg.taken = pg.waited = 0;
		sweet_drm_log("sweetgl: LZ layers: %u entries back"""),
])

# Round 159 (speed).
# 1. texImageIOSurface waited for the worker, only for its YES: 3-5 a second
#    while swiping. A kind of surface that worked before is queued now, with
#    the surface retained; if it ever fails, the log says so.
# 2. The home screen's masked wallpaper layer (1194x1164) waits in Mesa and is
#    never drawn when nobody reads it (rounds 137/144). But CoreAnimation
#    reuses its texture for the blur's source right after, with a clear of
#    only that part, and lz_clear gave the layer up: it was drawn whole
#    (7.6-8.2 ms, in ~30 % of the App Library's and ~45 % of the home screen's
#    swipe frames, "LAY" lines of round 158). Now, as for a small draw
#    (lz_draw): the waiting batch is dropped and only the clear's box is
#    right; the rest comes from the layer's copy if anybody asks for it.
#    SWEETGL_LZPART=0: as before.
# 3. Round 158's native framebuffer fetch for sgl_vcm made the screen's passes
#    ~3 ms a frame slower in the App Library (GPU 39.5 against 36 ms): the
#    emulation again. SWEETGL_VCM=1: native.
edit('eagl.c', [
    # 1
    ("""static id
m_init(id self, SEL cmd, NSUInteger api, id props)
{""", """bool sgw_ahead(void);
void sgw_post(void (*fn)(uint64_t), uint64_t a);

static void
gw_surface_late(uint64_t p)
{
	struct gw_surf *a = (struct gw_surf *)(uintptr_t)p;
	gw_surface(a);
	if (!a->ok) {
		static unsigned told;
		if (told++ < 20) {
			sweet_drm_log("sweetgl: %s queued, but surface %u (fmt %#x/%#x) failed", a->why, IOSurfaceGetID(a->s), a->format,
			    a->type);
		}
	}
	CFRelease(a->s);
	free(a);
}

/* queue a's work if this kind of surface has worked before (then the answer is YES); or run it and note the kind */
static bool
gw_surface_go(struct gw_surf *a)
{
	static struct { uint32_t fourcc, bpe, planes, plane; GLenum target, format, type; } ok[24];
	static int n;
	static pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
	if (a->s == NULL || a->attach || !sgw_ahead()) {
		sgw_call(gw_surface, a);
		return a->ok;
	}
	uint32_t fourcc = IOSurfaceGetPixelFormat(a->s), planes = (uint32_t)IOSurfaceGetPlaneCount(a->s);
	uint32_t bpe = (uint32_t)IOSurfaceGetBytesPerElementOfPlane(a->s, a->plane);
	bool known = false;
	pthread_mutex_lock(&m);
	for (int i = 0; i < n && !known; i++) {
		known = ok[i].fourcc == fourcc && ok[i].bpe == bpe && ok[i].planes == planes && ok[i].plane == a->plane &&
		    ok[i].target == a->target && ok[i].format == a->format && ok[i].type == a->type;
	}
	pthread_mutex_unlock(&m);
	struct gw_surf *q = known ? malloc(sizeof(*q)) : NULL;
	if (q != NULL) {
		*q = *a;
		CFRetain(q->s);
		sgw_post(gw_surface_late, (uint64_t)(uintptr_t)q);
		return true;
	}
	sgw_call(gw_surface, a);
	if (a->ok && !known) {
		pthread_mutex_lock(&m);
		if (n < 24) {
			ok[n].fourcc = fourcc;
			ok[n].bpe = bpe;
			ok[n].planes = planes;
			ok[n].plane = a->plane;
			ok[n].target = a->target;
			ok[n].format = a->format;
			ok[n++].type = a->type;
		}
		pthread_mutex_unlock(&m);
	}
	return a->ok;
}

static id
m_init(id self, SEL cmd, NSUInteger api, id props)
{"""),
    ("""	struct gw_surf a = {c, s, (GLenum)target, (GLenum)format, (GLenum)type, plane, "texImageIOSurface", false, false};
	sgw_call(gw_surface, &a);
	return a.ok;
""", """	struct gw_surf a = {c, s, (GLenum)target, (GLenum)format, (GLenum)type, plane, "texImageIOSurface", false, false};
	return gw_surface_go(&a);
"""),
    # 2
    ("""/* the bound draw framebuffer gets a clear (sc_on: inside sc): true when it is held here */
static bool
lz_clear(""", """/* round 159: clears of a part; whole: of so much that all was put back first */
static struct { int on; unsigned n, killed, whole, refused; GLint last[4]; } lz_pt = {.on = -1};

/* e's target gets a clear of all channels inside sc: true when e's box holds it now, the rest stays as e says */
static bool
lz_clear_part(struct lz *e, const GLint sc[4])
{
	if (lz_pt.on < 0) {
		const char *v = getenv("SWEETGL_LZPART");
		lz_pt.on = !(v != NULL && v[0] == '0');
	}
	int cx0 = sc[0] < 0 ? 0 : sc[0], cy0 = sc[1] < 0 ? 0 : sc[1];
	int cx1 = sc[0] + sc[2] > e->w ? e->w : sc[0] + sc[2], cy1 = sc[1] + sc[3] > e->h ? e->h : sc[1] + sc[3];
	if (!lz_pt.on || cx1 <= cx0 || cy1 <= cy0 || e->base == 2 || (e->st == 1 && e->base != 0)) {
		return false;
	}
	lz_pt.n++;
	memcpy(lz_pt.last, sc, sizeof(lz_pt.last));
	/* whole 16x16 tiles, as lz_draw */
	int x0 = cx0 & ~15, y0 = cy0 & ~15, x1 = (cx1 + 15) & ~15, y1 = (cy1 + 15) & ~15;
	x1 = x1 > e->w ? e->w : x1;
	y1 = y1 > e->h ? e->h : y1;
	if (e->st == 1) {
		if (!pfx_m.valid || pfx_m.h64 != e->h64 || !sweet_kill_writer(e->tex, 1)) {
			lz_pt.refused++;
			return false;           /* its batch has everything */
		}
		lz_pt.killed++;
		lz_ms.layers++;
		e->st = 2;
		e->key = 0;
		e->x0 = e->y0 = e->x1 = e->y1 = 0;
	}
	if (e->x1 <= e->x0) {
		if ((long)(x1 - x0) * (y1 - y0) * 4 <= (long)e->w * e->h * 3) {
			/* the clear itself covers its box but for the edge tiles */
			lz_fill(e, x0, y0, x1, cy0);
			lz_fill(e, x0, cy1, x1, y1);
			lz_fill(e, x0, cy0, cx0, cy1);
			lz_fill(e, cx1, cy0, x1, cy1);
			e->x0 = x0;
			e->y0 = y0;
			e->x1 = x1;
			e->y1 = y1;
			return true;
		}
	} else if (x0 >= e->x0 && y0 >= e->y0 && x1 <= e->x1 && y1 <= e->y1) {
		return true;                    /* it was right there already */
	} else {
		int ux0 = e->x0 < x0 ? e->x0 : x0, uy0 = e->y0 < y0 ? e->y0 : y0;
		int ux1 = e->x1 > x1 ? e->x1 : x1, uy1 = e->y1 > y1 ? e->y1 : y1;
		if ((long)(ux1 - ux0) * (uy1 - uy0) * 2 <= (long)e->w * e->h) {
			lz_grow(e, x0, y0, x1, y1);
			return true;
		}
	}
	lz_pt.whole++;
	lz_grow(e, 0, 0, e->w, e->h);
	lz_free(e);
	return true;
}

/* the bound draw framebuffer gets a clear (sc_on: inside sc): true when it is held here */
static bool
lz_clear("""),
    ("""	if (!full) {
		if (e != NULL) {
			lz_whole(e);
		}
		return false;
	}
""", """	if (!full) {
		if (e != NULL && !(sc_on && cm[0] && cm[1] && cm[2] && cm[3] && lz_clear_part(e, sc))) {
			lz_whole(e);
		}
		return false;
	}
"""),
    ("""		sweet_drm_log("sweetgl: LZ layers: %u entries back""", """		sweet_drm_log("sweetgl: LZ part: %u clears of a part, %u waiting layers dropped by one, %u put back whole, %u refused; "
		    "the last %d,%d %dx%d", lz_pt.n, lz_pt.killed, lz_pt.whole, lz_pt.refused, lz_pt.last[0], lz_pt.last[1],
		    lz_pt.last[2], lz_pt.last[3]);
		sweet_drm_log("sweetgl: LZ layers: %u entries back"""),
    # 3
    ("""	bool vb = strstr(src, "sgl_vblur(") != NULL, vc = strstr(src, "sgl_vcm(") != NULL;
""", """	static int vcm = -1;
	if (vcm < 0) {
		const char *e = getenv("SWEETGL_VCM");
		vcm = e != NULL && e[0] == '1';
	}
	bool vb = strstr(src, "sgl_vblur(") != NULL, vc = vcm && strstr(src, "sgl_vcm(") != NULL;
"""),
])

# Round 160 (speed, App Library).
# 1. CoreAnimation ends every frame with a draw without a GL program (6
#    vertices, 1080x1920, blend off). In an ES 2 context Mesa draws nothing
#    for it (host test: no sample, no pixel in 32 states), but the pass covers
#    the whole screen: the App Library's last pass, its header, took 5.5-7 ms
#    of GPU instead of ~2. Such draws are left out. SWEETGL_PROG0=1: kept.
# 2. While the App Library slides in, the page behind it stands still, and so
#    does its blurred picture, but every frame drew the page (4.6-9 ms),
#    shrank it to 313x554 for the blur (4.3 ms, reading the screen: its pass
#    ends there) and then covered it. The shrinking draw's result is kept by
#    what it reads: the run's draws so far (PFX), which say what the screen
#    holds, and its own state. Seen in two frames, it is copied; from then on
#    a draw of that copy takes its place, the page's pass stays open, and an
#    opaque cover hides the page in Mesa before it is drawn. SWEETGL_MM=0: off.
edit('eagl.c', [
    # 1
    ("""void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{
	SGL_CUR(rctx);
""", """/* round 160: a draw without a program paints nothing, but costs its target's pass the whole viewport */
static bool
p0_skip(GLenum mode, GLsizei count)
{
	static int on = -1;
	static unsigned n, told;
	static double next;
	if (on < 0) {
		const char *e = getenv("SWEETGL_PROG0");
		on = !(e != NULL && e[0] == '1');
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	if (on == 0 || prog != 0) {
		return false;
	}
	n++;
	if (told < 6) {
		GLint vp[4] = {0}, sc[4] = {0}, fb = 0;
		told++;
		glGetIntegerv(GL_VIEWPORT, vp);
		glGetIntegerv(GL_SCISSOR_BOX, sc);
		glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
		sweet_drm_log("sweetgl: P0 a draw without a program left out: mode %#x n %d fb %d vp %d,%d %dx%d scissor %d %d,%d %dx%d "
		    "blend %d", mode, count, fb, vp[0], vp[1], vp[2], vp[3], glIsEnabled(GL_SCISSOR_TEST), sc[0], sc[1], sc[2], sc[3],
		    glIsEnabled(GL_BLEND));
	}
	double t = pfx_now();
	if (t >= next) {
		next = t + 10.0;
		sweet_drm_log("sweetgl: P0 %u draws without a program left out", n);
		n = 0;
	}
	return true;
}

void
sgl_DrawArrays(void *rctx, GLenum mode, GLint first, GLsizei count)
{
	SGL_CUR(rctx);
	if (p0_skip(mode, count)) {
		SGL_POST(65);
		return;
	}
"""),
    ("""sgl_DrawElements(void *rctx, GLenum mode, GLsizei count, GLenum type, const void *indices)
{
	SGL_CUR(rctx);
""", """sgl_DrawElements(void *rctx, GLenum mode, GLsizei count, GLenum type, const void *indices)
{
	SGL_CUR(rctx);
	if (p0_skip(mode, count)) {
		SGL_POST(67);
		return;
	}
"""),
    # 2: what the run's screen holds, for a draw that reads it
    ("""/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */
static bool
pfx_tex(uint64_t *h, GLint unit)
{""", """/* round 160: while key is not 0, tex (the run's screen) holds what the run's draws so far made (key) */
static struct { GLuint tex; uint64_t key; bool used; } mm_scr;
static struct { GLuint tex; uint32_t rver, tver, epoch; } mm_at;        /* the screen's counters before the run's first draw */

/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */
static bool
pfx_tex(uint64_t *h, GLint unit)
{"""),
    ("""	struct pfx_rec *rec = t < 8192 && pf_rt[t] ? pfx_rec_of(t) : NULL;
""", """	const bool scr = mm_scr.key != 0 && t == mm_scr.tex;
	mm_scr.used |= scr;
	struct pfx_rec *rec = !scr && t < 8192 && pf_rt[t] ? pfx_rec_of(t) : NULL;
"""),
    ("""	bool byver = rec == NULL && pf_rv.on > 0""", """	bool byver = !scr && rec == NULL && pf_rv.on > 0"""),
    ("""	if (t >= 8192 || t >= TEXSZ_MAX || (rec == NULL && !byver && (pf_rt[t] || pf_tbad[t]))) {""",
     """	if (t >= 8192 || t >= TEXSZ_MAX || (!scr && rec == NULL && !byver && (pf_rt[t] || pf_tbad[t]))) {"""),
    ("""	char kind = rec != NULL ? 'r' : tex_src[t].kind;
""", """	char kind = scr ? 'S' : rec != NULL ? 'r' : tex_src[t].kind;
"""),
    ("""	if (cts > 0) {
		kind = 'c';             /* whichever texture holds it */
	}""", """	if (scr) {
		ver = mm_scr.key;       /* whichever surface the frame goes to */
	} else if (cts > 0) {
		kind = 'c';             /* whichever texture holds it */
	}"""),
    ("""	uint32_t surf = tex_src[t].surf;
	uint16_t w = tex_src[t].w, hh = tex_src[t].h;
""", """	uint32_t surf = scr ? 0 : tex_src[t].surf;
	uint16_t w = scr ? 0 : tex_src[t].w, hh = scr ? 0 : tex_src[t].h;
"""),
    # the run's screen drawn on through another framebuffer (or context): the run is no longer the whole story
    ("""static GLuint
pf_drawn(GLint fb)
{
	GLuint t = pf_fb_tex(fb);
""", """static void pfx_alien(GLint fb, GLuint t);
static GLuint
pf_drawn(GLint fb)
{
	GLuint t = pf_fb_tex(fb);
	pfx_alien(fb, t);               /* round 160 */
"""),
    # the quad anywhere on the target
    ("""static void
pfx_quad(GLuint tex, int w, int h, const GLint *sc)
{""", """static void
pfx_quad_at(GLuint tex, int x, int y, int w, int h, const GLint *sc, bool cover)
{"""),
    ("""	glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
	glViewport(0, 0, w, h);
	sweet_cover.x0 = 0.0f;""", """	glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
	glViewport(x, y, w, h);
	sweet_cover.x0 = 0.0f;"""),
    ("""	sweet_cover.valid = sc == NULL || pc.region;
""", """	sweet_cover.valid = cover && (sc == NULL || pc.region);
"""),
    ("""static void
pfx_blit(void)
{""", """static void
pfx_quad(GLuint tex, int w, int h, const GLint *sc)
{
	pfx_quad_at(tex, 0, 0, w, h, sc, true);
}

static void
pfx_blit(void)
{"""),
    ("""	pfx_e[e].tl0 = pfx_e[e].tl;
""", """	pfx_e[e].tl0 = pfx_e[e].tl;     /* (mm: below) */
"""),
    ("""	pfx.cur[pfx.n++] = s;
""", """	if (pfx.n == 0) {
		mm_at.tex = pf_fb_tex(fbo);             /* (pf_draw_note has counted this draw) */
		mm_at.rver = mm_at.tex < 8192 ? pf_rver[mm_at.tex] - 1 : 0;
		mm_at.tver = mm_at.tex < 8192 ? pf_tver[mm_at.tex] : 0;
		mm_at.epoch = pf_repoch;
	}
	pfx.cur[pfx.n++] = s;
"""),
    ("""		if (pfx.replayed && i == pfx.qn && ++pfx.ends > 6 && pfx.ends % 8 != 0) {
""", """		if (pfx.replayed && i == pfx.qn && !mm_wanted() && ++pfx.ends > 6 && pfx.ends % 8 != 0) {
"""),
    ("""/* before a draw: true when it ends the cached start of the frame (pfx_post then draws the copy) */
""", """/* round 160: was the run's screen read by such a draw in the last frames? then its runs are followed to their end */
static uint32_t mm_last;
static bool
mm_wanted(void)
{
	return mm_last != 0 && pf_frame - mm_last <= 3;
}

static void
pfx_alien(GLint fb, GLuint t)
{
	if (pfx.active && t != 0 && t == mm_at.tex && (fb != pfx.fbo || sgl_current != pfx.ctx)) {
		static unsigned told;
		if (told++ < 8) {
			sweet_drm_log("sweetgl: PFX run of %d draws ends: its screen is drawn on through fbo %d (not %d)", pfx.n, fb, pfx.fbo);
		}
		pfx_end(false);
	}
}

/* something else than a draw is about to write into texture t: a run of the screen in it ends here */
static void
pfx_tex_change(GLuint t)
{
	if (pfx.active && pfx.ctx == sgl_current && t != 0 && t == mm_at.tex) {
		pfx_fb_change(pfx.fbo, 1);
	}
}

/* before a draw: true when it ends the cached start of the frame (pfx_post then draws the copy) */
"""),
    ("""		sgl_bd_copy("copy", dt, x, y, width, height, 0);
""", """		pfx_tex_change(dt > 0 ? (GLuint)dt : 0);        /* round 160 */
		sgl_bd_copy("copy", dt, x, y, width, height, 0);
"""),
    ("""/*
 * Round 134 (adapt.py): per render target""", """/*
 * Round 160 (adapt.py): the pixels of an opaque draw that shrinks the whole
 * screen, kept by all it depends on (mm_scr: the run's draws for the screen).
 */
#define MM_N 6
#define MM_MINPX 100000
#define MM_MAXPX 400000
static struct mm_ent {
	uint64_t s;             /* 0: free */
	GLuint tex;
	int x, y, w, h, tw, th; /* its box on the target; the copy's own size */
	bool have;
	uint32_t frame, stamp;
} mm_e[MM_N];
static struct {
	int on;
	GLuint fb;
	void *ctx;
	uint32_t stamp;
	int k, why[4];
	unsigned asked, nokey[8], shape, nosig, hits, copies, fresh, told, ndiff, differs;
	int n;                  /* the last such draw's run, to tell what changed */
	uint64_t cur[PFX_MAX];
	int prog[PFX_MAX];
	uint64_t part[PFX_MAX][3];
} mm = {.on = -1};

/* the draw is made of upright rectangles that leave no hole in their common box: its pixels into b (x y w h) */
static bool
mm_solid(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count, GLint b[4])
{
	GLint d[4], vp[4] = {0}, sc[4] = {0};
	if (mode != GL_TRIANGLES || count % 6 != 0 || count > 96 || !dp_bbox(itype, indices, first, count, d)) {
		return false;
	}
	float all[4], r[16][4], xs[32], ys[32];
	memcpy(all, dp_f, sizeof(all));
	int nx = 0, ny = 0, nr = count / 6;
	for (int q = 0; q < nr; q++) {
		/* the six vertices one by one: each on a corner of their box, all four corners taken, no triangle flat */
		const void *ix = indices == NULL ? NULL : (const uint8_t *)indices +
		    (size_t)(q * 6) * (itype == GL_UNSIGNED_SHORT ? 2 : itype == GL_UNSIGNED_BYTE ? 1 : 4);
		int base = indices == NULL ? first + q * 6 : first, id[6];
		if (!dp_bbox(itype, ix, base, 6, d)) {
			return false;
		}
		memcpy(r[q], dp_f, sizeof(r[q]));
		if (!(r[q][2] - r[q][0] > 0.0f && r[q][3] - r[q][1] > 0.0f)) {
			return false;
		}
		for (int v = 0; v < 6; v++) {
			const void *iv = indices == NULL ? NULL : (const uint8_t *)ix +
			    (size_t)v * (itype == GL_UNSIGNED_SHORT ? 2 : itype == GL_UNSIGNED_BYTE ? 1 : 4);
			if (!dp_bbox(itype, iv, indices == NULL ? base + v : first, 1, d)) {
				return false;
			}
			const float e = 0.002f;
			bool l = __builtin_fabsf(dp_f[0] - r[q][0]) < e, rt = __builtin_fabsf(dp_f[0] - r[q][2]) < e;
			bool lo = __builtin_fabsf(dp_f[1] - r[q][1]) < e, hi = __builtin_fabsf(dp_f[1] - r[q][3]) < e;
			if (l == rt || lo == hi) {
				return false;
			}
			id[v] = (rt ? 1 : 0) | (hi ? 2 : 0);
		}
		/* two triangles that share a diagonal: each has three corners, together all four */
		int a = 1 << id[0] | 1 << id[1] | 1 << id[2], c = 1 << id[3] | 1 << id[4] | 1 << id[5];
		if (__builtin_popcount((unsigned)a) != 3 || __builtin_popcount((unsigned)c) != 3 || (a | c) != 15 ||
		    ((a ^ 15) | (c ^ 15)) == 3 || ((a ^ 15) | (c ^ 15)) == 5 || ((a ^ 15) | (c ^ 15)) == 10 || ((a ^ 15) | (c ^ 15)) == 12) {
			return false;
		}
		for (int i = 0; i < 4; i++) {
			float v = r[q][i], *s = i & 1 ? ys : xs;
			int *n = i & 1 ? &ny : &nx, k = 0;
			while (k < *n && __builtin_fabsf(s[k] - v) >= 0.002f) {
				k++;
			}
			if (k == *n) {
				s[(*n)++] = v;
			}
		}
	}
	for (int i = 0; i < nx; i++) {
		for (int j = 0; j < ny; j++) {
			/* the cell up and right of (xs[i], ys[j]) */
			float x1 = 1e30f, y1 = 1e30f;
			for (int k = 0; k < nx; k++) {
				x1 = xs[k] > xs[i] && xs[k] < x1 ? xs[k] : x1;
			}
			for (int k = 0; k < ny; k++) {
				y1 = ys[k] > ys[j] && ys[k] < y1 ? ys[k] : y1;
			}
			if (x1 > 1e29f || y1 > 1e29f) {
				continue;
			}
			float cx = (xs[i] + x1) * 0.5f, cy = (ys[j] + y1) * 0.5f;
			bool in = false;
			for (int q = 0; q < nr && !in; q++) {
				in = cx > r[q][0] && cx < r[q][2] && cy > r[q][1] && cy < r[q][3];
			}
			if (!in) {
				return false;
			}
		}
	}
	/* pixels whose centre lies inside; a side on a centre could go either way */
	GLint e[4];
	for (int i = 0; i < 4; i++) {
		float f = all[i] - 0.5f, c = __builtin_ceilf(f);
		if (!(f > -1e5f && f < 1e5f) || __builtin_fabsf(f - __builtin_roundf(f)) < 0.01f) {
			return false;
		}
		e[i] = (GLint)c;
	}
	glGetIntegerv(GL_VIEWPORT, vp);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	bool son = glIsEnabled(GL_SCISSOR_TEST);
	for (int i = 0; i < 2; i++) {
		e[i] = e[i] > vp[i] ? e[i] : vp[i];
		e[i + 2] = e[i + 2] < vp[i] + vp[i + 2] ? e[i + 2] : vp[i] + vp[i + 2];
		if (son) {
			e[i] = e[i] > sc[i] ? e[i] : sc[i];
			e[i + 2] = e[i + 2] < sc[i] + sc[i + 2] ? e[i + 2] : sc[i] + sc[i + 2];
		}
		e[i] = e[i] > 0 ? e[i] : 0;
	}
	b[0] = e[0];
	b[1] = e[1];
	b[2] = e[2] - e[0];
	b[3] = e[3] - e[1];
	return b[2] > 0 && b[3] > 0;
}

/* what the run's screen (into tex) holds now, 0: it cannot be told (mm.nokey) */
static uint64_t
mm_run(GLuint *tex)
{
	int why = 0;
	GLuint *s = NULL;
	if (pfx.on <= 0 || pfx.ctx != sgl_current) {
		why = 1;
	} else if (!pfx.active) {
		why = 2;                /* cut by a draw that has no fingerprint, or never begun */
	} else if (!pfx.track) {
		why = 3;
	} else if (pc.clip) {
		why = 4;
	} else if (pfx.n <= 0) {
		why = 5;
	} else if ((s = pf_fb_slot(pfx.fbo)) == NULL || *s == 0 || *s >= 8192 || *s >= TEXSZ_MAX || tex_argb[*s]) {
		why = 6;
	} else if (*s != mm_at.tex || pf_rver[*s] - mm_at.rver != (uint32_t)pfx.n || pf_tver[*s] != mm_at.tver ||
	    pf_repoch != mm_at.epoch) {
		why = 7;                /* something else was drawn there, or somewhere unknown */
	}
	if (why != 0) {
		mm.nokey[why]++;
		mm.k = why;
		return 0;
	}
	*tex = *s;
	uint64_t h = pfx_hash(1469598103934665603ull, pfx.cur, sizeof(pfx.cur[0]) * (size_t)pfx.n);
	return h != 0 ? h : 1;
}

/* the page such a draw reads is not the last one's: at which draw, and why (some of them told) */
static void
mm_diff(void)
{
	int n = pfx.n < mm.n ? pfx.n : mm.n, i = 0;
	while (i < n && pfx.cur[i] == mm.cur[i]) {
		i++;
	}
	if (i < pfx.n || i < mm.n) {
		mm.differs++;
		double t = dp_now();
		if (mm.n > 0 && t > 183.0 && mm.ndiff < 60) {
			mm.ndiff++;
			bool both = i < n;
			sweet_drm_log("sweetgl: MM page at %.2f s: %d draws (last %d), unlike it from draw %d: prog %d (last %d)%s%s%s", t, pfx.n,
			    mm.n, i, i < pfx.n ? pfx.cprog[i] : -1, i < mm.n ? mm.prog[i] : -1,
			    both && pfx.cpart[i][0] != mm.part[i][0] ? " vertices" : "",
			    both && pfx.cpart[i][1] != mm.part[i][1] ? " uniforms or textures" : "",
			    both && pfx.cpart[i][2] != mm.part[i][2] ? " state" : "");
		}
	}
	mm.n = pfx.n;
	memcpy(mm.cur, pfx.cur, sizeof(pfx.cur[0]) * (size_t)pfx.n);
	for (int k = 0; k < pfx.n; k++) {
		mm.prog[k] = pfx.cprog[k];
		memcpy(mm.part[k], pfx.cpart[k], sizeof(mm.part[k]));
	}
}

static void
mm_tell(void)
{
	static double next;
	double t = pfx_now();
	if (t < next) {
		return;
	}
	if (next != 0.0 && mm.asked != 0) {
		sweet_drm_log("sweetgl: MM %u draws shrank the screen: %u from the kept copy, %u copied, %u new; %u of another page than "
		    "the last; no key %u (context %u, no run %u, not followed %u, clipped %u, empty %u, target %u, other draws %u), %u no rectangle, "
		    "%u no fingerprint", mm.asked, mm.hits, mm.copies, mm.fresh, mm.differs, mm.nokey[1] + mm.nokey[2] + mm.nokey[3] +
		    mm.nokey[4] + mm.nokey[5] + mm.nokey[6] + mm.nokey[7], mm.nokey[1], mm.nokey[2], mm.nokey[3], mm.nokey[4],
		    mm.nokey[5], mm.nokey[6], mm.nokey[7], mm.shape, mm.nosig);
		mm.asked = mm.hits = mm.copies = mm.fresh = mm.differs = mm.shape = mm.nosig = 0;
		memset(mm.nokey, 0, sizeof(mm.nokey));
	}
	next = t + 10.0;
}

/* before a draw into a target that is not the screen: 2: it is drawn from the kept copy, 1: mm_post copies its pixels */
static int
mm_pre(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if (mm.on < 0) {
		const char *e = getenv("SWEETGL_MM");
		mm.on = !(e != NULL && e[0] == '0');
	}
	if (mm.on <= 0 || pfx.on <= 0 || count < 6 || glIsEnabled(GL_BLEND)) {
		return 0;
	}
	GLint fb = 0, prog = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	struct pfx_pinfo *pi = fb != 0 && fb != pfx.fbo ? pfx_info(prog) : NULL;
	if (pi == NULL || pi->bad || pi->ok != 1) {
		return 0;
	}
	/* a sampler of the program holds a surface as large as the screen */
	GLuint scr = 0;
	for (int i = 0; i < pi->nu && scr == 0; i++) {
		GLint un = -1;
		if (pi->u[i].ty == GL_SAMPLER_2D) {
			glGetUniformiv((GLuint)prog, pi->u[i].loc, &un);
			GLuint t = un >= 0 && un < UNITS ? unit_held[un] : 0;
			scr = t > 0 && t < TEXSZ_MAX && nat_tex[t] ? t : 0;
		}
	}
	GLint d[4], b[4];
	if (scr == 0 || !dp_bbox(itype, indices, first, count, d) || (long)d[2] * d[3] < MM_MINPX || (long)d[2] * d[3] > MM_MAXPX) {
		return 0;
	}
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	mm_tell();
	mm.asked++;
	mm_last = pf_frame;
	GLuint run = 0;
	uint64_t key = mm_run(&run);
	if (key != 0 && run != scr) {
		mm.nokey[mm.k = 6]++;
		key = 0;
	}
	if (key == 0) {
		if (mm.told < 40 && dp_now() > 183.0) {
			mm.told++;
			sweet_drm_log("sweetgl: MM no key (%d) at %.2f s: run of %d, active %d, followed %d, last reason eagl.c line %d (%d %d %d)",
			    mm.k, dp_now(), pfx.n, pfx.active, pfx.track, pfx_why[0], pfx_why[1], pfx_why[2], pfx_why[3]);
		}
		mm.n = 0;
		return 0;
	}
	mm_diff();
	if (!(cm[0] && cm[1] && cm[2] && cm[3]) || !mm_solid(mode, itype, indices, first, count, b)) {
		mm.shape++;
		return 0;
	}
	mm_scr.tex = scr;
	mm_scr.key = key;
	mm_scr.used = false;
	uint64_t s = pfx_sig(mode, itype, indices, first, count, prog);
	mm_scr.key = 0;
	GLuint tg = pf_fb_tex(fb);
	if (s == 0 || !mm_scr.used || tg == 0 || tg >= TEXSZ_MAX || tex_w[tg] == 0) {
		mm.nosig++;
		return 0;
	}
	int tw = tex_w[tg], th = tex_h[tg];
	if (b[0] + b[2] > tw || b[1] + b[3] > th) {
		mm.shape++;
		return 0;
	}
	PFX_H(s, tw);
	PFX_H(s, th);
	if (mm.ctx != sgl_current) {
		memset(mm_e, 0, sizeof(mm_e));          /* another context's names */
		mm.fb = 0;
		mm.ctx = sgl_current;
	}
	int o = 0;
	for (int i = 0; i < MM_N; i++) {
		if (mm_e[i].s == s) {
			o = i;
			break;
		}
		if (mm_e[i].stamp < mm_e[o].stamp) {
			o = i;
		}
	}
	struct mm_ent *e = &mm_e[o];
	mm.k = o;
	if (e->s != s) {
		e->s = s;
		e->have = false;
		e->frame = pf_frame;
		e->stamp = ++mm.stamp;
		e->x = b[0];
		e->y = b[1];
		e->w = b[2];
		e->h = b[3];
		mm.fresh++;
		return 0;
	}
	e->stamp = ++mm.stamp;
	bool again = pf_frame - e->frame <= 8;
	e->frame = pf_frame;
	if (e->w != b[2] || e->h != b[3] || e->x != b[0] || e->y != b[1]) {
		e->s = 0;               /* cannot be: the state is in the fingerprint */
		return 0;
	}
	if (e->have) {
		pfx_quad_at(e->tex, e->x, e->y, e->w, e->h, NULL, e->x == 0 && e->y == 0 && e->w == tw && e->h == th);
		mm.hits++;
		return 2;
	}
	return again ? 1 : 0;
}

/* the draw mm_pre asked for has been made: a copy of its pixels */
static void
mm_post(int how)
{
	if (how != 1) {
		return;
	}
	struct mm_ent *e = &mm_e[mm.k];
	GLint rfb = 0, dfb = 0, active = GL_TEXTURE0, bound = 0, bits[2] = {0, 0};
	GLboolean cm[4] = {1, 1, 1, 1};
	glGetIntegerv(GL_READ_FRAMEBUFFER_BINDING, &rfb);
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &dfb);
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glActiveTexture(GL_TEXTURE0);
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
	(void)glGetError();
	glBindTexture(GL_TEXTURE_2D, pf_fb_tex(dfb));
	glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_RED_SIZE, &bits[0]);
	glGetTexLevelParameteriv(GL_TEXTURE_2D, 0, GL_TEXTURE_ALPHA_SIZE, &bits[1]);
	GLenum err = GL_NO_ERROR;
	if (bits[0] == 8 && bits[1] == 8) {
		if (e->tex == 0) {
			glGenTextures(1, &e->tex);
			e->tw = e->th = 0;
		}
		glBindTexture(GL_TEXTURE_2D, e->tex);
		if (e->tw != e->w || e->th != e->h) {
			glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, e->w, e->h, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
			glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
			glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
			glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
			glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
			e->tw = e->w;
			e->th = e->h;
		}
		if (mm.fb == 0) {
			glGenFramebuffers(1, &mm.fb);
		}
		bool sc_on = glIsEnabled(GL_SCISSOR_TEST);
		glGetBooleanv(GL_COLOR_WRITEMASK, cm);
		if (sc_on) {
			glDisable(GL_SCISSOR_TEST);
		}
		glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
		glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)dfb);
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, mm.fb);
		glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, e->tex, 0);
		glBlitFramebuffer(e->x, e->y, e->x + e->w, e->y + e->h, 0, 0, e->w, e->h, GL_COLOR_BUFFER_BIT, GL_NEAREST);
		err = glGetError();
		glColorMask(cm[0], cm[1], cm[2], cm[3]);
		if (sc_on) {
			glEnable(GL_SCISSOR_TEST);
		}
		glBindFramebuffer(GL_READ_FRAMEBUFFER, (GLuint)rfb);
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)dfb);
	}
	glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
	glActiveTexture((GLenum)active);
	if (bits[0] != 8 || bits[1] != 8 || err != GL_NO_ERROR) {
		sweet_drm_log("sweetgl: MM off: no copy of %dx%d (%d/%d bits, error %#x)", e->w, e->h, bits[0], bits[1], err);
		mm.on = 0;
		return;
	}
	e->have = true;
	mm.copies++;
	static unsigned told;
	if (told++ < 12) {
		sweet_drm_log("sweetgl: MM kept %d,%d %dx%d: the screen after %d draws, shrunk", e->x, e->y, e->w, e->h, pfx.n);
	}
}

/*
 * Round 134 (adapt.py): per render target"""),
])

for _f, _a in (('DrawArrays', '0, NULL, first, count'), ('DrawElements', 'type, indices, 0, count')):
    _d = 'mode, first, count, 0, NULL, false' if _f == 'DrawArrays' else 'mode, 0, count, type, indices, true'
    edit('eagl.c', [("""	unsigned pc_on = pfx_c_bind(%s);
	GLint shs[4];
	bool sh_on = sc_shrink(as_set, %s, shs);
	fm_draw(%s);
	if (sh_on) {
		glScissor(shs[0], shs[1], shs[2], shs[3]);
	}
	pfx_c_unbind(pc_on);
""" % (_a, _a, _d), """	int mm_how = mm_pre(mode, %s);     /* round 160 */
	if (mm_how != 2) {
		unsigned pc_on = pfx_c_bind(%s);
		GLint shs[4];
		bool sh_on = sc_shrink(as_set, %s, shs);
		fm_draw(%s);
		if (sh_on) {
			glScissor(shs[0], shs[1], shs[2], shs[3]);
		}
		pfx_c_unbind(pc_on);
		mm_post(mm_how);
	}
""" % (_a, _a, _a, _d))])

# Round 161 (speed): eagl.c's own state questions (~70 per draw) answered straight from Mesa's context
# (mesa-fixup.py, end of get.c) instead of through the dispatch table and the hashed parameter table.
# SWEETGL_SLOWQ=1 at build time (-DSWEETGL_SLOWQ) keeps the old way.
edit('eagl.c', [('#include "sgw.h"\n', """#include "sgw.h"

#ifndef SWEETGL_SLOWQ
void sweet_q_int(GLenum pname, GLint *v);
GLboolean sweet_q_enabled(GLenum cap);
void sweet_q_attribiv(GLuint index, GLenum pname, GLint *v);
void sweet_q_attribptr(GLuint index, GLenum pname, void **v);
void sweet_q_bool(GLenum pname, GLboolean *v);
void sweet_q_fbatt(GLenum target, GLenum att, GLenum pname, GLint *v);
#define glGetIntegerv sweet_q_int
#define glIsEnabled sweet_q_enabled
#define glGetVertexAttribiv sweet_q_attribiv
#define glGetVertexAttribPointerv sweet_q_attribptr
#define glGetBooleanv sweet_q_bool
#define glGetFramebufferAttachmentParameteriv sweet_q_fbatt
#endif
""")])

# Round 161 (speed): the fingerprint hash took one byte at a time (~1 KB per draw, one multiplication
# each); now eight at a time.
edit('eagl.c', [("""	const uint8_t *b = p;
	for (size_t i = 0; i < n; i++) {
		h ^= b[i];
		h *= 1099511628211ull;
	}
	return h;
}
#define PFX_H(h, v)""", """	const uint8_t *b = p;
	uint64_t w;
	for (; n >= 8; b += 8, n -= 8) {
		memcpy(&w, b, 8);
		h = (h ^ w) * 0x9E3779B97F4A7C15ull;
		h ^= h >> 32;
	}
	if (n > 0) {
		w = (uint64_t)n << 56;
		memcpy(&w, b, n);
		h = (h ^ w) * 0x9E3779B97F4A7C15ull;
		h ^= h >> 32;
	}
	return h;
}
#define PFX_H(h, v)""")])

# Round 161 (speed): a draw's box on the screen is asked for up to eight times per draw (scissor, cover, run,
# waiting batches, clean parts...); between sgl_Draw*'s start and end it is worked out once. Off outside.
edit('eagl.c', [("""static bool
dp_bbox(GLenum itype, const void *indices, GLint first, GLsizei count, GLint box[4])
{
	GLint prog = 0;
""", """static bool
dp_bbox_calc(GLenum itype, const void *indices, GLint first, GLsizei count, GLint box[4])
{
	GLint prog = 0;
"""), ("""/* round 157: CA's scissor is much larger than the draw:""", """/* round 161: the draw being made: 0 none, 1 its box is not known yet, 2 known, 3 there is none */
static struct {
	int st;
	GLint first, box[4], vp[4], prog;
	GLsizei count;
	const void *indices;
	float f[4];
} dp_mm;

static bool
dp_bbox(GLenum itype, const void *indices, GLint first, GLsizei count, GLint box[4])
{
	if (dp_mm.st == 0) {
		return dp_bbox_calc(itype, indices, first, count, box);
	}
	GLint prog = 0, vp[4] = {0};
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetIntegerv(GL_VIEWPORT, vp);
	if (dp_mm.st == 1 || dp_mm.first != first || dp_mm.count != count || dp_mm.indices != indices || dp_mm.prog != prog ||
	    memcmp(dp_mm.vp, vp, sizeof(vp)) != 0) {
		GLint b[4] = {0};
		bool ok = dp_bbox_calc(itype, indices, first, count, b);
		dp_mm.st = ok ? 2 : 3;
		dp_mm.first = first;
		dp_mm.count = count;
		dp_mm.indices = indices;
		dp_mm.prog = prog;
		memcpy(dp_mm.vp, vp, sizeof(vp));
		memcpy(dp_mm.box, b, sizeof(b));
		memcpy(dp_mm.f, dp_f, sizeof(dp_f));
	}
	if (dp_mm.st == 3) {
		return false;
	}
	memcpy(box, dp_mm.box, sizeof(dp_mm.box));
	memcpy(dp_f, dp_mm.f, sizeof(dp_f));
	return true;
}

/* round 157: CA's scissor is much larger than the draw:""")])
for _f in ('DrawArrays', 'DrawElements'):
    _p = os.path.join(out, 'eagl.c')
    _s = open(_p, encoding='utf-8').read()
    _i = _s.index('\nsgl_%s(void *rctx' % _f)
    _j = _s.index('\n}\n', _i)
    _b = _s[_i:_j]
    assert _b.count('\tpf_draw_note(') == 1 and _b.count('\tpfx_post(pf_on);\n') == 1
    _b = _b.replace('\tpf_draw_note(', '\tdp_mm.st = 1;           /* round 161 */\n\tpf_draw_note(').replace(
        '\tpfx_post(pf_on);\n', '\tpfx_post(pf_on);\n\tdp_mm.st = 0;\n')
    _k = _b.index('dp_mm.st = 1;')
    assert 'return' not in _b[_k:]
    _s = _s[:_i] + _b + _s[_j:]
    open(_p, 'w', encoding='utf-8', newline='\n').write(_s)

# Round 162 (speed): the App Library boxes' masks, the same picture 8-10 times a frame, are drawn once and kept.
# Off since round 163 (the masks differ from box to box during the slide: no gain). SWEETGL_MK=1: on.
edit('eagl.c', [('static void lz_touch(unsigned tex);', '''static bool mk_clear(unsigned mask, const float cc[4], bool sc_on, const int sc[4]);    /* round 162 */
static void mk_touch(unsigned tex);
static void mk_forget(void);
static int mk_used;
static void lz_touch(unsigned tex);'''),
    ('	if (!lz_clear(pend_clear.mask, ', '	if (!mk_clear(pend_clear.mask, pend_clear.cc, pend_clear.sc_on, pend_clear.sc) &&\n	    !lz_clear(pend_clear.mask, '),
    ('	if (!lz_clear(mask, cc, glIsEnabled(GL_SCISSOR_TEST), sc)) {', '''	if (!mk_clear(mask, cc, glIsEnabled(GL_SCISSOR_TEST), sc) &&
	    !lz_clear(mask, cc, glIsEnabled(GL_SCISSOR_TEST), sc)) {'''),
    ('''static void
lz_touch(GLuint tex)
{
''', '''static void
lz_touch(GLuint tex)
{
	mk_touch(tex);                  /* round 162 */
'''),
    ('''lz_touch_read_fb(void)
{
	if (lz_used == 0 ||''', '''lz_touch_read_fb(void)
{
	if ((lz_used == 0 && mk_used == 0) ||'''),
    ('	if (lz_used > 0) {\n		GLint lt = 0;', '	if (lz_used > 0 || mk_used > 0) {\n		GLint lt = 0;'),
    ('		lz_used = 0;\n		pfx_recs_off(0);\n', '		lz_used = 0;\n		mk_forget();\n		pfx_recs_off(0);\n'),
    ('		lz_used = 0;\n		lz_fb = 0;\n', '		lz_used = 0;\n		mk_forget();\n		lz_fb = 0;\n'),
    ('''/* round 154: on the worker, before the draws of a backdrop capture that nobody shows */''', r'''/*
 * Round 162 (adapt.py): small masks kept by content. CA draws the rounded
 * mask of every App Library box anew each frame (a clear and two draws
 * without textures into a pool texture, ~1.4 ms of GPU each), always the
 * same picture. Such a clear and its draws are held here instead of going to
 * Mesa; a draw that samples the texture gets our copy of the picture (K),
 * drawn once. Whatever else needs the texture makes the held draws first
 * (mk_flush), in the texture itself, as CA made them.
 */
#define MK_DRAWS 4
#define MK_SNAPS 48
#define MK_RECS 24
#define MK_KEPT 4
#define MK_MINPX 40000
#define MK_BLOB 6144
struct mk_snap {                /* one draw, all it depends on */
	uint64_t s;             /* its fingerprint, 0: free */
	unsigned stamp;
	GLint prog;
	uint32_t ver;
	GLenum mode;
	GLsizei count;
	GLint st[16], sc[4];
	GLfloat bc[4];
	GLboolean cm[4];
	int na, nu;             /* as the program's pfx_pinfo */
	struct { GLint loc, on, size, type, norm, off; GLfloat cv[4]; } a[PFX_NA];
	uint32_t blob[MK_BLOB / 4];     /* vertices one array after the other, then the uniforms, 64 bytes an element */
	int uoff;
};
static struct mk_rec {          /* a texture whose clear and draws are held */
	GLuint tex;             /* 0: free */
	uint32_t tver;
	GLint fb;
	int w, h, n, d[MK_DRAWS];
	bool sc_on;
	GLint sc[4];            /* the clear's scissor, and the box it covers (x0 y0 x1 y1) */
	GLint c[4], u[4];       /* u: box around the draws */
	GLfloat cc[4];
	uint64_t key;
	unsigned stamp;
} mk_r[MK_RECS];
static struct mk_kept {
	uint64_t key;           /* 0: free */
	GLuint tex, fb;
	int w, h;
	uint32_t frame;         /* last used in */
	GLint par[8];
} mk_k[MK_KEPT];
static struct mk_snap *mk_s;
static int mk_used, mk_on = -1;
static unsigned mk_stamp;
static struct { unsigned clears, held, reads, hits, made, again, nofit, noplace, outside, late, touched; double mpx; } mk_ms;
static struct { int u; GLuint tex; } mk_sw[4];
static int mk_nsw;

static bool
mk_enabled(void)
{
	if (mk_on < 0) {
		const char *e = getenv("SWEETGL_MK");
		mk_on = e != NULL && e[0] == '1';       /* round 163: off, 26 of 404 reads found their picture on the phone (r162) */
		if (mk_on > 0 && (mk_s = calloc(MK_SNAPS, sizeof(*mk_s))) == NULL) {
			mk_on = 0;
		}
	}
	return mk_on > 0 && pfx.on > 0 && pfx.ctx != NULL && pfx.ctx == sgl_current;
}

static struct mk_rec *
mk_of(GLuint tex)
{
	for (int i = 0; mk_used > 0 && tex != 0 && i < MK_RECS; i++) {
		if (mk_r[i].tex == tex) {
			if (mk_r[i].tver == pf_tver[tex]) {
				return &mk_r[i];
			}
			mk_r[i].tex = 0;        /* deleted or given new storage */
			mk_used--;
		}
	}
	return NULL;
}

/* the program's uniforms between GL and p (64 bytes an element); false: too many */
static int
mk_uniforms(const struct pfx_pinfo *pi, GLint prog, uint32_t *p, int room, bool set)
{
	int n = 0;
	for (int i = 0; i < pi->nu; i++) {
		for (GLint k = 0; k < pi->u[i].sz; k++, n += 64) {
			if (n + 64 > room) {
				return -1;
			}
			GLint loc = pi->u[i].loc + k;
			GLfloat *f = (GLfloat *)(void *)((uint8_t *)p + n);
			GLint *v = (GLint *)(void *)f;
			bool ints = false;
			switch (pi->u[i].ty) {
			case GL_INT: case GL_INT_VEC2: case GL_INT_VEC3: case GL_INT_VEC4:
			case GL_BOOL: case GL_BOOL_VEC2: case GL_BOOL_VEC3: case GL_BOOL_VEC4:
				ints = true;
			}
			if (!set) {
				memset(f, 0, 64);
				if (ints) {
					glGetUniformiv((GLuint)prog, loc, v);
				} else {
					glGetUniformfv((GLuint)prog, loc, f);
				}
				continue;
			}
			switch (pi->u[i].ty) {
			case GL_FLOAT: glUniform1fv(loc, 1, f); break;
			case GL_FLOAT_VEC2: glUniform2fv(loc, 1, f); break;
			case GL_FLOAT_VEC3: glUniform3fv(loc, 1, f); break;
			case GL_FLOAT_VEC4: glUniform4fv(loc, 1, f); break;
			case GL_FLOAT_MAT2: glUniformMatrix2fv(loc, 1, GL_FALSE, f); break;
			case GL_FLOAT_MAT3: glUniformMatrix3fv(loc, 1, GL_FALSE, f); break;
			case GL_FLOAT_MAT4: glUniformMatrix4fv(loc, 1, GL_FALSE, f); break;
			case GL_INT_VEC2: case GL_BOOL_VEC2: glUniform2iv(loc, 1, v); break;
			case GL_INT_VEC3: case GL_BOOL_VEC3: glUniform3iv(loc, 1, v); break;
			case GL_INT_VEC4: case GL_BOOL_VEC4: glUniform4iv(loc, 1, v); break;
			default: glUniform1iv(loc, 1, v); break;
			}
		}
	}
	return n;
}

static void
mk_fixed(GLint st[16], GLint sc[4], GLfloat bc[4], GLboolean cm[4])
{
	st[0] = glIsEnabled(GL_BLEND);
	glGetIntegerv(GL_BLEND_SRC_RGB, &st[1]);
	glGetIntegerv(GL_BLEND_DST_RGB, &st[2]);
	glGetIntegerv(GL_BLEND_SRC_ALPHA, &st[3]);
	glGetIntegerv(GL_BLEND_DST_ALPHA, &st[4]);
	glGetIntegerv(GL_BLEND_EQUATION_RGB, &st[5]);
	glGetIntegerv(GL_BLEND_EQUATION_ALPHA, &st[6]);
	glGetIntegerv(GL_VIEWPORT, &st[7]);
	st[11] = glIsEnabled(GL_SCISSOR_TEST);
	st[12] = glIsEnabled(GL_CULL_FACE);
	glGetIntegerv(GL_CULL_FACE_MODE, &st[13]);
	glGetIntegerv(GL_FRONT_FACE, &st[14]);
	st[15] = glIsEnabled(GL_DITHER);
	glGetIntegerv(GL_SCISSOR_BOX, sc);
	glGetFloatv(GL_BLEND_COLOR, bc);
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
}

static void
mk_cap(GLenum cap, GLint on)
{
	if (on) {
		glEnable(cap);
	} else {
		glDisable(cap);
	}
}

static void
mk_set_fixed(const GLint st[16], const GLint sc[4], const GLfloat bc[4], const GLboolean cm[4])
{
	mk_cap(GL_BLEND, st[0]);
	glBlendFuncSeparate((GLenum)st[1], (GLenum)st[2], (GLenum)st[3], (GLenum)st[4]);
	glBlendEquationSeparate((GLenum)st[5], (GLenum)st[6]);
	glViewport(st[7], st[8], st[9], st[10]);
	mk_cap(GL_SCISSOR_TEST, st[11]);
	mk_cap(GL_CULL_FACE, st[12]);
	glCullFace((GLenum)st[13]);
	glFrontFace((GLenum)st[14]);
	mk_cap(GL_DITHER, st[15]);
	glScissor(sc[0], sc[1], sc[2], sc[3]);
	glBlendColor(bc[0], bc[1], bc[2], bc[3]);
	glColorMask(cm[0], cm[1], cm[2], cm[3]);
}

/* the draw as the state is now, into d: false: it does not fit */
static bool
mk_take(struct mk_snap *d, GLint prog, GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	struct pfx_pinfo *pi = pfx_info(prog);
	GLint ebuf = 0;
	glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	if (pi == NULL || (indices != NULL && ebuf != 0)) {
		return false;
	}
	d->s = 0;
	d->prog = prog;
	d->ver = pi->ver;
	d->mode = mode;
	d->count = count;
	d->na = pi->na;
	int off = 0;
	for (int i = 0; i < pi->na; i++) {
		GLuint loc = (GLuint)pi->a[i].loc;
		GLint stride = 0, buf = 0;
		void *ptr = NULL;
		d->a[i].loc = (GLint)loc;
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &d->a[i].on);
		if (!d->a[i].on) {
			glGetVertexAttribfv(loc, GL_CURRENT_VERTEX_ATTRIB, d->a[i].cv);
			continue;
		}
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &d->a[i].size);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &d->a[i].type);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_NORMALIZED, &d->a[i].norm);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
		glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &ptr);
		glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
		size_t esz = (d->a[i].type == 0x8D9F || d->a[i].type == 0x8368) ? 4 :
		    pfx_type_size(d->a[i].type) * (size_t)d->a[i].size;
		size_t step = (esz + 3) & ~(size_t)3, st = stride ? (size_t)stride : esz;
		if (ptr == NULL || buf != 0 || esz == 0 || (size_t)off + step * (size_t)count > MK_BLOB) {
			return false;
		}
		d->a[i].off = off;
		for (GLsizei k = 0; k < count; k++) {
			size_t idx = itype == 0 ? (size_t)first + (size_t)k : itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[k] :
			    itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[k] : ((const GLuint *)indices)[k];
			memcpy((uint8_t *)d->blob + off, (const uint8_t *)ptr + idx * st, esz);
			off += (int)step;
		}
	}
	d->uoff = off;
	if (mk_uniforms(pi, prog, d->blob + off / 4, MK_BLOB - off, false) < 0) {
		return false;
	}
	mk_fixed(d->st, d->sc, d->bc, d->cm);
	return true;
}

/* the draw as the state is now, s: its fingerprint; -1: it does not fit */
static int
mk_snap(uint64_t s, GLint prog, GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	int v = -1;
	for (int i = 0; i < MK_SNAPS; i++) {
		if (mk_s[i].s == s) {
			mk_s[i].stamp = ++mk_stamp;
			return i;
		}
	}
	bool ref[MK_SNAPS] = {false};
	for (int i = 0; i < MK_RECS; i++) {
		for (int k = 0; mk_r[i].tex != 0 && k < mk_r[i].n; k++) {
			ref[mk_r[i].d[k]] = true;
		}
	}
	for (int i = 0; i < MK_SNAPS; i++) {
		if (!ref[i] && (v < 0 || mk_s[i].s == 0 || (mk_s[v].s != 0 && mk_s[i].stamp < mk_s[v].stamp))) {
			v = i;
		}
	}
	if (v < 0) {
		return -1;
	}
	struct mk_snap *d = &mk_s[v];
	if (!mk_take(d, prog, mode, itype, indices, first, count)) {
		return -1;
	}
	d->s = s;
	d->stamp = ++mk_stamp;
	return v;
}

struct mk_attr { GLint on, size, type, norm, stride, buf; void *ptr; GLfloat cv[4]; };

static void
mk_attr_get(GLuint loc, struct mk_attr *o)
{
	memset(o, 0, sizeof(*o));
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &o->on);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, &o->size);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &o->type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_NORMALIZED, &o->norm);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &o->stride);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &o->buf);
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &o->ptr);
	glGetVertexAttribfv(loc, GL_CURRENT_VERTEX_ATTRIB, o->cv);
}

/* leaves GL_ARRAY_BUFFER at 0 */
static void
mk_attr_put(GLuint loc, const struct mk_attr *o)
{
	glBindBuffer(GL_ARRAY_BUFFER, (GLuint)o->buf);
	glVertexAttribPointer(loc, o->size, (GLenum)o->type, (GLboolean)o->norm, o->stride, o->ptr);
	glBindBuffer(GL_ARRAY_BUFFER, 0);
	glVertexAttrib4fv(loc, o->cv);
	if (o->on) {
		glEnableVertexAttribArray(loc);
	} else {
		glDisableVertexAttribArray(loc);
	}
}

/* one draw as it was, into the bound draw framebuffer (GL_ARRAY_BUFFER is 0); its program, blending etc. stay */
static void
mk_put(const struct mk_snap *d, int how, uint32_t *was)
{
	struct pfx_pinfo *pi = pfx_info(d->prog);
	if (pi == NULL || pi->ver != d->ver || pi->bad) {
		return;                 /* linked anew since: CA cannot do that between a mask and its use */
	}
	struct mk_attr o[PFX_NA];
	glUseProgram((GLuint)d->prog);
	bool had = mk_uniforms(pi, d->prog, was, MK_BLOB, false) >= 0;
	(void)mk_uniforms(pi, d->prog, (uint32_t *)d->blob + d->uoff / 4, MK_BLOB - d->uoff, true);
	for (int i = 0; i < d->na; i++) {
		GLuint loc = (GLuint)d->a[i].loc;
		mk_attr_get(loc, &o[i]);
		if (d->a[i].on) {
			glEnableVertexAttribArray(loc);
			glVertexAttribPointer(loc, d->a[i].size, (GLenum)d->a[i].type, (GLboolean)d->a[i].norm, 0,
			    (const uint8_t *)d->blob + d->a[i].off);
		} else {
			glDisableVertexAttribArray(loc);
			glVertexAttrib4fv(loc, d->a[i].cv);
		}
	}
	mk_set_fixed(d->st, d->sc, d->bc, d->cm);
	sweet_cover.valid = 0;
	if (how != 0) {
		glDrawArrays(d->mode, 0, d->count);
	} else {
		pf_draw_note(0, NULL, 0, d->count);
		fm_draw(d->mode, 0, d->count, 0, NULL, false);
	}
	for (int i = 0; i < d->na; i++) {
		mk_attr_put((GLuint)d->a[i].loc, &o[i]);
	}
	if (had) {
		(void)mk_uniforms(pi, d->prog, was, MK_BLOB, true);
	}
}

/*
 * What r's clear and draws do, into the bound draw framebuffer: 0 as CA's
 * own (the waiting batches of round 144 see them), 1 into our copy, 2 into
 * the texture through our framebuffer.
 */
static void
mk_play(const struct mk_rec *r, int how)
{
	static uint32_t was[MK_DRAWS][MK_BLOB / 4];
	GLint prog = 0, abuf = 0, st[16], sc[4];
	GLfloat bc[4], cc[4];
	GLboolean cm[4];
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &abuf);
	glGetFloatv(GL_COLOR_CLEAR_VALUE, cc);
	mk_fixed(st, sc, bc, cm);
	int dp_st = dp_mm.st;
	dp_mm.st = 0;
	glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
	glClearColor(r->cc[0], r->cc[1], r->cc[2], r->cc[3]);
	if (how == 1) {
		glDisable(GL_SCISSOR_TEST);     /* what lies outside a cut clear is never read from the copy */
		glClear(GL_COLOR_BUFFER_BIT);
	} else {
		mk_cap(GL_SCISSOR_TEST, r->sc_on);
		glScissor(r->sc[0], r->sc[1], r->sc[2], r->sc[3]);
		if (how == 2 || !lz_clear(GL_COLOR_BUFFER_BIT, r->cc, r->sc_on, r->sc)) {
			glClear(GL_COLOR_BUFFER_BIT);
		}
	}
	glClearColor(cc[0], cc[1], cc[2], cc[3]);
	glBindBuffer(GL_ARRAY_BUFFER, 0);
	for (int k = 0; k < r->n; k++) {
		mk_put(&mk_s[r->d[k]], how, was[k]);
	}
	glBindBuffer(GL_ARRAY_BUFFER, (GLuint)abuf);
	glUseProgram((GLuint)prog);
	mk_set_fixed(st, sc, bc, cm);
	dp_mm.st = dp_st;
}

/* somebody needs the texture itself: its clear and draws are made now */
static void
mk_flush(struct mk_rec *r0)
{
	static GLuint own;
	static void *own_ctx;
	struct mk_rec r = *r0;
	r0->tex = 0;
	mk_used--;
	GLint dfb = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &dfb);
	GLuint *s = pf_fb_slot(r.fb);
	if (s != NULL && *s == r.tex) {
		if (dfb != r.fb) {
			glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)r.fb);
		}
		mk_play(&r, 0);
	} else {
		/* its framebuffer is gone or has another texture now */
		mk_ms.late++;
		lz_touch(r.tex);
		if (own == 0 || own_ctx != sgl_current) {
			glGenFramebuffers(1, &own);
			own_ctx = sgl_current;
		}
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, own);
		glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, r.tex, 0);
		mk_play(&r, 2);
		glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, 0, 0);
		pf_rver[r.tex]++;
		pf_rfr[r.tex] = pf_frame;
		dfb = dfb == (GLint)own ? 0 : dfb;
	}
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)dfb);
}

/* texture tex (0: any) is about to be read or changed by something that is not a draw */
static void
mk_touch(GLuint tex)
{
	if (mk_used == 0 || sgl_current != pfx.ctx) {
		return;
	}
	for (int i = 0; i < MK_RECS; i++) {
		if (mk_r[i].tex != 0 && (tex == 0 || mk_r[i].tex == tex) && mk_of(mk_r[i].tex) == &mk_r[i]) {
			mk_ms.touched++;
			mk_flush(&mk_r[i]);
		}
	}
}

/* the context the held draws belong to is gone */
static void
mk_forget(void)
{
	memset(mk_r, 0, sizeof(mk_r));
	memset(mk_k, 0, sizeof(mk_k));
	mk_used = mk_nsw = 0;
	for (int i = 0; mk_s != NULL && i < MK_SNAPS; i++) {
		mk_s[i].s = 0;
	}
}

/* the bound draw framebuffer gets a clear: true when it is held here */
static bool
mk_clear(GLbitfield mask, const GLfloat cc[4], bool sc_on, const GLint sc[4])
{
	if (!mk_enabled() || (mk_used == 0 && !(mask & GL_COLOR_BUFFER_BIT))) {
		return false;
	}
	GLint fb = 0;
	GLboolean cm[4] = {0};
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	GLuint t = pf_fb_tex(fb);
	if (t == 0 || t >= 8192 || t >= TEXSZ_MAX) {
		if (fb != 0) {
			mk_touch(0);
		}
		return false;
	}
	int w = tex_w[t], h = tex_h[t];
	struct mk_rec *r = mk_of(t);
	GLint c[4] = {0, 0, w, h};
	if (sc_on) {
		c[0] = sc[0] > 0 ? sc[0] : 0;
		c[1] = sc[1] > 0 ? sc[1] : 0;
		c[2] = sc[0] + sc[2] < w ? sc[0] + sc[2] : w;
		c[3] = sc[1] + sc[3] < h ? sc[1] + sc[3] : h;
	}
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	bool all = cm[0] && cm[1] && cm[2] && cm[3] && (mask & GL_COLOR_BUFFER_BIT);
	if (r != NULL) {
		if (all && c[0] <= r->c[0] && c[1] <= r->c[1] && c[2] >= r->c[2] && c[3] >= r->c[3]) {
			mk_ms.again++;          /* nobody needed what it held */
			r->tex = 0;
			mk_used--;
		} else {
			mk_flush(r);
		}
	}
	if (!all || mask != GL_COLOR_BUFFER_BIT || tex_src[t].kind != 't' || nat_tex[t] || is_blur_s[t] || tex_argb[t] ||
	    (long)(c[2] - c[0]) * (c[3] - c[1]) < MK_MINPX || c[2] <= c[0] || c[3] <= c[1] || pf_fb_slot(fb) == NULL) {
		return false;
	}
	struct mk_rec *old = NULL;
	r = NULL;
	for (int i = 0; i < MK_RECS && r == NULL; i++) {
		if (mk_r[i].tex == 0) {
			r = &mk_r[i];
		} else if (old == NULL || mk_r[i].stamp < old->stamp) {
			old = &mk_r[i];
		}
	}
	if (r == NULL) {
		if (mk_of(old->tex) == old) {
			mk_flush(old);
		}
		r = old;
	}
	*r = (struct mk_rec){.tex = t, .tver = pf_tver[t], .fb = fb, .w = w, .h = h, .sc_on = sc_on, .stamp = ++mk_stamp};
	mk_used++;
	memcpy(r->sc, sc, sizeof(r->sc));
	memcpy(r->c, c, sizeof(r->c));
	memcpy(r->cc, cc, sizeof(r->cc));
	r->key = 1469598103934665603ull;
	PFX_H(r->key, w);
	PFX_H(r->key, h);
	r->key = pfx_hash(r->key, c, sizeof(c));
	r->key = pfx_hash(r->key, cc, sizeof(GLfloat) * 4);
	mk_ms.clears++;
	return true;
}

/* our copy of what r holds, NULL: no place for it */
static struct mk_kept *
mk_copy(const struct mk_rec *r)
{
	struct mk_kept *k = NULL;
	for (int i = 0; i < MK_KEPT; i++) {
		if (mk_k[i].key == r->key) {
			mk_ms.hits++;
			mk_k[i].frame = pf_frame;
			return &mk_k[i];
		}
	}
	for (int i = 0; i < MK_KEPT; i++) {
		struct mk_kept *c = &mk_k[i];
		if (c->key != 0 && pf_frame - c->frame < 3) {
			continue;               /* a waiting pass may still read it */
		}
		bool fit = c->tex != 0 && c->w == r->w && c->h == r->h, kfit = k != NULL && k->tex != 0 && k->w == r->w && k->h == r->h;
		if (k == NULL || (fit && !kfit) || (fit == kfit && c->key != 0 && k->key != 0 && c->frame < k->frame)) {
			k = c;
		}
	}
	if (k == NULL) {
		mk_ms.noplace++;
		return NULL;
	}
	GLint dfb = 0, active = GL_TEXTURE0, bound = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &dfb);
	k->key = 0;
	if (k->tex == 0 || k->w != r->w || k->h != r->h) {
		glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
		glActiveTexture(GL_TEXTURE0);
		glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
		if (k->tex == 0) {
			glGenTextures(1, &k->tex);
			glGenFramebuffers(1, &k->fb);
		}
		(void)glGetError();
		glBindTexture(GL_TEXTURE_2D, k->tex);
		glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, r->w, r->h, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
		glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
		memset(k->par, 0, sizeof(k->par));
		glBindTexture(GL_TEXTURE_2D, (GLuint)bound);
		glActiveTexture((GLenum)active);
		k->w = r->w;
		k->h = r->h;
		if (glGetError() != GL_NO_ERROR || k->tex >= 8192 || k->tex >= TEXSZ_MAX) {
			sweet_drm_log("sweetgl: MK off: no copy of %dx%d", r->w, r->h);
			k->w = 0;
			mk_on = 0;
			return NULL;
		}
		tex_src[k->tex].kind = 't';
		tex_src[k->tex].surf = 0;
		tex_src[k->tex].w = tex_w[k->tex] = (uint16_t)r->w;
		tex_src[k->tex].h = tex_h[k->tex] = (uint16_t)r->h;
		nat_tex[k->tex] = 0;
		pf_rt[k->tex] = pf_tbad[k->tex] = 0;
	}
	pf_tver[k->tex]++;
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, k->fb);
	glFramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, k->tex, 0);
	mk_play(r, 1);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)dfb);
	k->key = r->key;
	k->frame = pf_frame;
	mk_ms.made++;
	static unsigned told;
	if (told++ < 24) {
		GLint prog = 0;
		glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
		sweet_drm_log("sweetgl: MK copy %d of tex %u %dx%d: clear %d,%d-%d,%d, %d draws in %d,%d-%d,%d (prog %d...), read by prog "
		    "%d, key %08x", (int)(k - mk_k), r->tex, r->w, r->h, r->c[0], r->c[1], r->c[2], r->c[3], r->n, r->u[0], r->u[1],
		    r->u[2], r->u[3], mk_s[r->d[0]].prog, prog, (unsigned)r->key);
	}
	return k;
}

/* the bound draw framebuffer's texture t has four channels of 8 bits, as our copies */
static bool
mk_format(GLuint t)
{
	static struct { GLuint t; uint32_t tver; bool ok; } f[64];
	unsigned i = t % 64;
	if (f[i].t != t || f[i].tver != pf_tver[t]) {
		static const GLenum q[6] = {GL_FRAMEBUFFER_ATTACHMENT_RED_SIZE, GL_FRAMEBUFFER_ATTACHMENT_GREEN_SIZE,
		    GL_FRAMEBUFFER_ATTACHMENT_BLUE_SIZE, GL_FRAMEBUFFER_ATTACHMENT_ALPHA_SIZE, GL_FRAMEBUFFER_ATTACHMENT_COMPONENT_TYPE,
		    GL_FRAMEBUFFER_ATTACHMENT_COLOR_ENCODING};
		static const GLint want[6] = {8, 8, 8, 8, GL_UNSIGNED_NORMALIZED, GL_LINEAR};
		f[i].t = t;
		f[i].tver = pf_tver[t];
		f[i].ok = true;
		for (int k = 0; k < 6; k++) {
			GLint v = 0;
			glGetFramebufferAttachmentParameteriv(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, q[k], &v);
			f[i].ok &= v == want[k];
		}
	}
	return f[i].ok;
}

/* this draw samples r's texture through unit u: our copy instead (false: not possible) */
static bool
mk_swap(struct mk_rec *r, int u, GLint prog, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	mk_ms.reads++;
	if (r->n == 0 || (long)(r->u[2] - r->u[0]) * (r->u[3] - r->u[1]) < MK_MINPX || mk_nsw >= 4) {
		return false;
	}
	if (r->c[0] > 0 || r->c[1] > 0 || r->c[2] < r->w || r->c[3] < r->h) {
		/* only the cleared part is known: the draw must not read more */
		int b[4];
		ct_dw.itype = itype;
		ct_dw.indices = indices;
		ct_dw.first = first;
		ct_dw.count = count;
		ct_dw.prog = prog;
		if (!ct_box(r->tex, u, b) || b[0] < r->c[0] || b[1] < r->c[1] || b[2] > r->c[2] || b[3] > r->c[3]) {
			mk_ms.outside++;
			return false;
		}
	}
	GLint active = GL_TEXTURE0, bound = 0, par[8] = {0};
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glActiveTexture(GL_TEXTURE0 + (GLenum)u);
	glGetIntegerv(GL_TEXTURE_BINDING_2D, &bound);
	bool ok = (GLuint)bound == r->tex;
	for (int i = 0; ok && i < 8; i++) {
		glGetTexParameteriv(GL_TEXTURE_2D, pfx_pn[i], &par[i]);
	}
	ok = ok && (par[0] == GL_NEAREST || par[0] == GL_LINEAR);
	struct mk_kept *k = ok ? mk_copy(r) : NULL;
	if (k != NULL) {
		glBindTexture(GL_TEXTURE_2D, k->tex);
		if (memcmp(k->par, par, sizeof(par)) != 0) {
			for (int i = 0; i < 8; i++) {
				glTexParameteri(GL_TEXTURE_2D, pfx_pn[i], par[i]);
			}
			memcpy(k->par, par, sizeof(par));
		}
		mk_sw[mk_nsw].u = u;
		mk_sw[mk_nsw++].tex = r->tex;
		unit_held[u] = k->tex;
		mk_ms.mpx += (double)(r->u[2] - r->u[0]) * (r->u[3] - r->u[1]) * 1e-6;
	}
	glActiveTexture((GLenum)active);
	return k != NULL;
}

static double mk_next;

static void
mk_log(void)
{
	double t = pfx_now();
	if (t < mk_next) {
		return;
	}
	mk_next = t + 10.0;
	if (mk_ms.clears + mk_ms.reads != 0) {
		sweet_drm_log("sweetgl: MK 10 s: %u clears held, %u draws held (%u did not fit), %u reads: %u from a copy, %u copies made, "
		    "%u no place, %u outside; %u overwritten unread, %u touched, %u late; %.1f Mpx saved", mk_ms.clears, mk_ms.held,
		    mk_ms.nofit, mk_ms.reads, mk_ms.hits, mk_ms.made, mk_ms.noplace, mk_ms.outside, mk_ms.again, mk_ms.touched,
		    mk_ms.late, mk_ms.mpx);
	}
	memset(&mk_ms, 0, sizeof(mk_ms));
}

/* before a draw: true when it is held here (nothing goes to Mesa) */
static bool
mk_draw(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	mk_nsw = 0;
	if (mk_used == 0 || !mk_enabled()) {
		return false;
	}
	mk_log();
	GLint fb = 0, prog = 0;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	GLuint t = pf_fb_tex(fb);
	if (t == 0 && fb != 0) {
		mk_touch(0);            /* a target that cannot be named */
		return false;
	}
	struct mk_rec *r = t < 8192 ? mk_of(t) : NULL;
	struct pfx_pinfo *pi = pfx_info(prog);
	if (r != NULL) {
		GLint b[4] = {0}, sc[4] = {0};
		bool fit = r->n < MK_DRAWS && pi != NULL && !pi->bad && r->fb == fb && count <= 96 && prog_texfn_kind(prog) == 0;
		for (int i = 0; fit && i < pi->nu; i++) {
			fit = pi->u[i].ty != GL_SAMPLER_2D;
		}
		fit = fit && dp_bbox(itype, indices, first, count, b);
		int x0 = 0, y0 = 0, x1 = 0, y1 = 0;
		fit = fit && dp_f[0] > -1e6f && dp_f[1] > -1e6f && dp_f[2] < 1e6f && dp_f[3] < 1e6f;
		if (fit) {
			/* the pixels whose centres it can cover */
			x0 = (int)__builtin_ceilf(dp_f[0] - 0.51f);
			y0 = (int)__builtin_ceilf(dp_f[1] - 0.51f);
			x1 = (int)__builtin_ceilf(dp_f[2] - 0.49f);
			y1 = (int)__builtin_ceilf(dp_f[3] - 0.49f);
		}
		if (fit && glIsEnabled(GL_SCISSOR_TEST)) {
			glGetIntegerv(GL_SCISSOR_BOX, sc);
			x0 = sc[0] > x0 ? sc[0] : x0;
			y0 = sc[1] > y0 ? sc[1] : y0;
			x1 = sc[0] + sc[2] < x1 ? sc[0] + sc[2] : x1;
			y1 = sc[1] + sc[3] < y1 ? sc[1] + sc[3] : y1;
		}
		x0 = x0 < 0 ? 0 : x0;
		y0 = y0 < 0 ? 0 : y0;
		x1 = x1 > r->w ? r->w : x1;
		y1 = y1 > r->h ? r->h : y1;
		fit = fit && (r->n > 0 || (long)(x1 - x0) * (y1 - y0) >= MK_MINPX) && x0 >= r->c[0] && y0 >= r->c[1] && x1 <= r->c[2] &&
		    y1 <= r->c[3] && mk_format(t);
		sweet_cover.valid = 0;
		uint64_t s = fit ? pfx_sig(mode, itype, indices, first, count, prog) : 0;
		int d = s != 0 ? mk_snap(s, prog, mode, itype, indices, first, count) : -1;
		if (d >= 0) {
			if (r->n == 0) {
				GLint u[4] = {x0, y0, x1, y1};
				memcpy(r->u, u, sizeof(u));
			}
			r->u[0] = x0 < r->u[0] ? x0 : r->u[0];
			r->u[1] = y0 < r->u[1] ? y0 : r->u[1];
			r->u[2] = x1 > r->u[2] ? x1 : r->u[2];
			r->u[3] = y1 > r->u[3] ? y1 : r->u[3];
			r->d[r->n++] = d;
			PFX_H(r->key, s);
			(void)pf_drawn(fb);
			if (pfx.active && pfx.track && fb != pfx.fbo) {
				(void)pfx_rec_draw(fb, mode, itype, indices, first, count);     /* a run goes on following it */
			}
			mk_ms.held++;
			return true;
		}
		mk_ms.nofit += r->n > 0;
		mk_flush(r);
	}
	for (int u = 0; u < UNITS && mk_used > 0; u++) {
		r = unit_held[u] != 0 && unit_held[u] != t && unit_held[u] < 8192 ? mk_of(unit_held[u]) : NULL;
		if (r == NULL) {
			continue;
		}
		bool sampled = pi == NULL || pi->bad, sure = false;
		for (int i = 0; pi != NULL && i < pi->nu; i++) {
			for (GLint j = 0; pi->u[i].ty == GL_SAMPLER_2D && j < pi->u[i].sz; j++) {
				GLint un = -1;
				glGetUniformiv((GLuint)prog, pi->u[i].loc + j, &un);
				sure |= un == u;
			}
		}
		if (sure ? !mk_swap(r, u, prog, itype, indices, first, count) : sampled) {
			mk_flush(r);
		}
	}
	return false;
}

/* after the draw: CA's textures are bound again */
static void
mk_done(void)
{
	if (mk_nsw == 0) {
		return;
	}
	GLint active = GL_TEXTURE0;
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	for (int i = 0; i < mk_nsw; i++) {
		glActiveTexture(GL_TEXTURE0 + (GLenum)mk_sw[i].u);
		glBindTexture(GL_TEXTURE_2D, mk_sw[i].tex);
		unit_held[mk_sw[i].u] = mk_sw[i].tex;
	}
	glActiveTexture((GLenum)active);
	mk_nsw = 0;
}

/* round 154: on the worker, before the draws of a backdrop capture that nobody shows */'''),
    ('''	dp_mm.st = 1;           /* round 161 */
	pf_draw_note(0, NULL, first, count);
''', '''	dp_mm.st = 1;           /* round 161 */
	if (mk_draw(mode, 0, NULL, first, count)) {
		dp_mm.st = 0;
		SGL_POST(65);
		return;
	}
	pf_draw_note(0, NULL, first, count);
'''),
    ('''	dp_mm.st = 1;           /* round 161 */
	pf_draw_note(type, indices, 0, count);
''', '''	dp_mm.st = 1;           /* round 161 */
	if (mk_draw(mode, type, indices, 0, count)) {
		dp_mm.st = 0;
		SGL_POST(67);
		return;
	}
	pf_draw_note(type, indices, 0, count);
''')], regex=[
    (r'(\nsgl_DrawArrays\(void \*rctx.*?\tpfx_post\(pf_on\);\n)', r'\1\tmk_done();\n'),
    (r'(\nsgl_DrawElements\(void \*rctx.*?\tpfx_post\(pf_on\);\n)', r'\1\tmk_done();\n'),
])

# Round 163 (speed): the App Library's glass boxes (sgl_vcm) read what is behind them from memory. Each of them
# ended the screen's pass for that (8 a frame, ~2 ms each with loading and storing the tiles again); only the
# first one after the cover has to. The others stand on pixels the open batch did not touch, apart from the strip
# a label shares with its box: that strip is read from the tile buffer (round 134's split). More than a quarter
# touched, or a batch that is not known in full: one flush, as before. SWEETGL_BX=0: off.
edit('eagl.c', [
    ("""static char *
texfn_rewrite(char *src)
{
""", """static bool
bx_on(void)
{
	static int on = -1;
	if (on < 0) {
		const char *e = getenv("SWEETGL_BX"), *m = getenv("SWEETGL_FBMEM");
		on = !(e != NULL && e[0] == '0') && !(m != NULL && m[0] == '0');
		sweet_drm_log("sweetgl: BX glass boxes read memory without ending the pass each time: %s", on ? "on" : "off");
	}
	return on;
}

static char *
texfn_rewrite(char *src)
{
"""),
    ("		vcm = e != NULL && e[0] == '1';\n", "		vcm = e != NULL ? e[0] == '1' : bx_on();\n"),
    ("""	GLint fb_loc, scale_loc;
	int nuni;
""", """	GLint fb_loc, scale_loc;
	bool vcm;               /* round 163 */
	int nuni;
"""),
    ("""	f->nuni = 0;
	const char *why = ok ? NULL : "link";
""", """	f->nuni = 0;
	f->vcm = strstr(fsrc, "sgl_vcm(") != NULL;
	const char *why = ok ? NULL : "link";
"""),
    ("""	unsigned whole, split, tile, why[12], logged;
""", """	unsigned whole, split, tile, why[12], logged, bx, bxf, bxw[12];
"""),
    ("""/* the pixels the current draw can touch: the viewport within the scissor (the hardware scissor) */
""", """static struct { bool on; GLenum itype; const void *indices; GLint first; GLsizei count; } fm_cur;       /* round 163 */

/* the pixels the current draw can touch: the viewport within the scissor (the hardware scissor) */
"""),
    ("""		b[3] = sc[1] + sc[3] < b[3] ? sc[1] + sc[3] : b[3];
	}
	b[2] = b[2] < b[0] ? b[0] : b[2];
""", """		b[3] = sc[1] + sc[3] < b[3] ? sc[1] + sc[3] : b[3];
	}
	GLint t[4];
	if (fm_cur.on && dp_bbox(fm_cur.itype, fm_cur.indices, fm_cur.first, fm_cur.count, t) && dp_f[0] > -1e6f &&
	    dp_f[1] > -1e6f && dp_f[2] < 1e6f && dp_f[3] < 1e6f) {
		/* round 163: and the draw's own box */
		t[0] = (GLint)__builtin_floorf(dp_f[0]) - 1;
		t[1] = (GLint)__builtin_floorf(dp_f[1]) - 1;
		t[2] = (GLint)__builtin_ceilf(dp_f[2]) + 1;
		t[3] = (GLint)__builtin_ceilf(dp_f[3]) + 1;
		b[0] = t[0] > b[0] ? t[0] : b[0];
		b[1] = t[1] > b[1] ? t[1] : b[1];
		b[2] = t[2] < b[2] ? t[2] : b[2];
		b[3] = t[3] < b[3] ? t[3] : b[3];
	}
	b[2] = b[2] < b[0] ? b[0] : b[2];
"""),
    ("""	uint32_t seq0 = sweet_draw_seq;
	GLint prog = 0;
	struct fm_prog *f = NULL;
""", """	uint32_t seq0 = sweet_draw_seq;
	GLint prog = 0;
	struct fm_prog *f = NULL;
	fm_cur.on = bx_on() && (mode == GL_TRIANGLES || mode == GL_TRIANGLE_STRIP || mode == GL_TRIANGLE_FAN);
	fm_cur.itype = elems ? itype : 0;
	fm_cur.indices = elems ? indices : NULL;
	fm_cur.first = elems ? 0 : first;
	fm_cur.count = count;
"""),
    ("""		if (np == 0 || mem * 4 < area) {
			why = 9;
		}
	}
""", """		if (np == 0 || mem * 4 < area) {
			why = 9;
		}
	}
	if (f->vcm && bx_on() && why != 1 && why != 2 && why != 10) {
		fm_st.bx++;
		if (why != 0 || (any && mem * 4 < area * 3)) {
			/* round 163: end the pass once; what follows in this frame finds its pixels in memory */
			fm_st.bxf++;
			fm_st.bxw[why]++;
			if (why == 3) {
				fm_rec_new(rt);
				r = fm_rec_of(rt);
			}
			sgl_texture_barrier();
			why = np = 0;
			any = false;
			mem = area;
		}
	}
"""),
    ("""	unsigned logged = fm_st.logged;
	memset(&fm_st, 0, sizeof(fm_st));
""", """	if (fm_st.bx != 0) {
		sweet_drm_log("sweetgl: BX %u boxes, %u ended the pass (too much touched %u, first %u, untracked %u, other batch %u, "
		    "unseen draws %u, cleared %u, many %u)", fm_st.bx, fm_st.bxf, fm_st.bxw[0] + fm_st.bxw[9], fm_st.bxw[3],
		    fm_st.bxw[4], fm_st.bxw[5], fm_st.bxw[6], fm_st.bxw[7], fm_st.bxw[8]);
	}
	unsigned logged = fm_st.logged;
	memset(&fm_st, 0, sizeof(fm_st));
"""),
])

# Round 164 (speed): the App Library's four-icon tiles in one draw instead of a copy of the screen, the tile and the
# corners put back. SWEETGL_CN=0: off.
edit('eagl.c', [('static void mk_forget(void);\nstatic int mk_used;', """static void mk_forget(void);
static int mk_used;
static void cn_flush(void);                                                            /* round 164 */
static bool cn_uses(unsigned tex);
static int cn_st;               /* 1: a corner copy was seen, 2: it is held, 3: and the tile after it */"""),
    ('	struct sgl_context *c = rctx;\n	sweetgl_make_current(', '	struct sgl_context *c = rctx;\n	cn_flush();\n	sweetgl_make_current('),
    ("""/* round 154: on the worker, before the draws of a backdrop capture that nobody shows */""", r"""/*
 * Round 164 (adapt.py): rounded corners without reading the screen back. CA
 * draws the App Library's four-icon tiles in three draws: A copies the
 * screen under the four corners into a pool texture, B draws the tile, C
 * puts the corners back through the mask: mix(saved, screen, mask). As B is
 * premultiplied "over", that is B with its picture multiplied by the mask,
 * so A and B are held until C is seen and one draw does it all. Every tile
 * ended the screen's pass twice for this (A reads it, the next A writes what
 * C still reads). Anything else than A, B, C in a row, or shapes that do not
 * fit, and A and B are drawn as CA made them (cn_flush).
 */
#define CN_LEARN 8              /* so many of them unread afterwards before the first one is left out */
struct cn_q {
	float p[4], r[4], t[2][2][3];           /* x0 y0 x1 y1 in window pixels: what is left of it, all of it; texture k's u, v: at r, change per pixel right, up */
	int half;                               /* 0: all of r, else only the triangle with its right angle at corner half - 1 (1: right, 2: up) */
};
static struct {
	int live, clean, na, nb;
	void *ctx;
	GLint fa, fs;                           /* the framebuffers of A, and of B and C */
	GLuint cap, scr, tile;                  /* what A writes and reads, what B reads */
	GLint ub;
	struct cn_q a[4], b;
	GLint bsc[4], vp[4];
	struct mk_snap da, db;
	GLuint prog;
	void *prog_ctx;
	struct { GLuint t; uint32_t tver, rver; } lost[8];
	int nlost;
	double next;
	/* round 167: a copy of these sizes: how often in a row the tile and its corners came after it, and how often it takes */
	struct cn_pat { uint64_t key; int good, need; } pat[16], *p;
	int npat;
} cn = {.live = -1};
static struct { unsigned seen, merged, back, why[16], lost; } cn_ms;

static bool
cn_enabled(void)
{
	if (cn.live < 0) {
		const char *e = getenv("SWEETGL_CN");
		cn.live = !(e != NULL && e[0] == '0') && sgl_native_fbfetch();
		sweet_drm_log("sweetgl: CN rounded tiles in one draw: %s", cn.live ? "on" : "off");
	}
	return cn.live > 0;
}

/* 1: the texture as it is, 2: mix(texture 1, screen, texture 0's alpha), 0: neither */
static int
cn_kind(GLint prog)
{
	static struct { uint32_t ver; int8_t k; } c[4096];
	if (prog <= 0 || prog >= 4096) {
		return 0;
	}
	if (c[prog].k == 0 || c[prog].ver != pf_pver[prog]) {
		static const char *const want[2] = {
		    "voidmain(void){lowpvec4s0=texture2D(texture0,texcoord0_0);gl_FragData[0]=s0;}",
		    "voidmain(void){lowpvec4d0=gl_LastFragData[0];lowpvec4s0=texture2D(texture0,texcoord0_0);"
		    "lowpvec4s1=texture2D(texture1,texcoord1_0);gl_FragData[0]=mix(s1,d0,s0.a);}"};
		char *s = lz_source(prog, GL_FRAGMENT_SHADER), *m = s != NULL ? strstr(s, "void main") : NULL, *o = m;
		struct lz_prog *pi = lz_info(prog);
		c[prog].ver = pf_pver[prog];
		c[prog].k = 3;
		for (char *p = m; p != NULL && *p != 0; p++) {
			if (*p != ' ' && *p != '\n' && *p != '\t' && *p != '\r') {
				*o++ = *p;
			}
		}
		if (m != NULL && pi != NULL && pi->ok[0]) {
			*o = 0;
			c[prog].k = strcmp(m, want[0]) == 0 ? 1 : strcmp(m, want[1]) == 0 && pi->ok[1] ? 2 : 3;
		}
		free(s);
	}
	return c[prog].k == 3 ? 0 : c[prog].k;
}

static bool
cn_array(GLint l, GLint *size, size_t *st, const uint8_t **ptr)
{
	GLint on = 0, buf = 0, type = 0, stride = 0;
	void *p = NULL;
	if (l < 0) {
		return false;
	}
	GLuint loc = (GLuint)l;
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_SIZE, size);
	glGetVertexAttribiv(loc, GL_VERTEX_ATTRIB_ARRAY_STRIDE, &stride);
	glGetVertexAttribPointerv(loc, GL_VERTEX_ATTRIB_ARRAY_POINTER, &p);
	*ptr = p;
	*st = (size_t)(stride ? stride : *size * 4);
	return on && buf == 0 && type == GL_FLOAT && *size >= 2 && *size <= 4 && p != NULL;
}

/* round 165: a draw that cn_quads refuses, the first ones told in full */
static int
cn_odd(int line, GLint prog, int nt, int count, float (*xy)[2], float (*uv)[24][2])
{
	static int told;
	if (told >= 4) {
		return 0;
	}
	told++;
	char l[420] = "";
	int o = 0;
	struct lz_prog *pi = lz_info(prog);
	for (int k = 0; xy == NULL && pi != NULL && k < nt; k++) {
		GLint sz = 0, on = 0, buf = 0, type = 0;
		if (pi->attr[k] >= 0) {
			glGetVertexAttribiv((GLuint)pi->attr[k], GL_VERTEX_ATTRIB_ARRAY_ENABLED, &on);
			glGetVertexAttribiv((GLuint)pi->attr[k], GL_VERTEX_ATTRIB_ARRAY_BUFFER_BINDING, &buf);
			glGetVertexAttribiv((GLuint)pi->attr[k], GL_VERTEX_ATTRIB_ARRAY_TYPE, &type);
			glGetVertexAttribiv((GLuint)pi->attr[k], GL_VERTEX_ATTRIB_ARRAY_SIZE, &sz);
		}
		o += snprintf(l + o, sizeof(l) - (size_t)o, " | texture %d: ok %d attr %d on %d buf %d type %x size %d noff %d", k, pi->ok[k],
		    pi->attr[k], on, buf, type, sz, pi->noff);
	}
	sweet_drm_log("sweetgl: CN odd draw of prog %d, eagl.c line %d%s", prog, line, l);
	/* every corner, short lines: the log cuts them at ~250 characters */
	for (int k = -1; xy != NULL && k < nt; k++) {
		for (int v = 0; v < count; v += 12) {
			o = 0;
			for (int w = v; w < v + 12 && w < count; w++) {
				o += k < 0 ? snprintf(l + o, sizeof(l) - (size_t)o, "%s%.1f %.1f", w % 3 ? "," : " | ", xy[w][0], xy[w][1]) :
				    snprintf(l + o, sizeof(l) - (size_t)o, "%s%.3f %.3f", w % 3 ? "," : " | ", uv[k][w][0], uv[k][w][1]);
			}
			sweet_drm_log("sweetgl: CN odd %s %d%s", k < 0 ? "xy" : k == 0 ? "tex0" : "tex1", v, l);
		}
	}
	return 0;
}

/* the draw's upright rectangles (or halves of them), 6 vertices each: how many, 0: not such a draw. Textures may be turned, mirrored, sheared */
static int
cn_quads(GLint prog, int nt, GLenum itype, const void *indices, GLint first, GLsizei count, struct cn_q *q, int max)
{
	struct lz_prog *pi = lz_info(prog);
	GLint box[4], vp[4] = {0}, ebuf = 0, sz[3] = {0};
	size_t st[3] = {0};
	const uint8_t *p[3] = {NULL};
	GLfloat m[16], tm[2][4];
	if (pi == NULL || count <= 0 || count % 6 != 0 || count / 6 > max || !dp_bbox(itype, indices, first, count, box) ||
	    as_posloc[prog] <= 0 || !cn_array(as_posloc[prog] - 1, &sz[0], &st[0], &p[0])) {
		return cn_odd(__LINE__, prog, nt, count, NULL, NULL);
	}
	if (indices != NULL) {
		glGetIntegerv(GL_ELEMENT_ARRAY_BUFFER_BINDING, &ebuf);
	}
	for (int k = 0; k < nt; k++) {
		if (ebuf != 0 || !pi->ok[k] || pi->noff > 0 || !cn_array(pi->attr[k], &sz[k + 1], &st[k + 1], &p[k + 1])) {
			return cn_odd(__LINE__, prog, nt, count, NULL, NULL);
		}
		glGetUniformfv((GLuint)prog, pi->mat[k], tm[k]);
	}
	glGetUniformfv((GLuint)prog, as_matloc[prog] - 1, m);
	glGetIntegerv(GL_VIEWPORT, vp);
	int n = 0;
	float xya[24][2], uva[2][24][2];
	for (GLsizei i = 0; i < count; i += 6) {
		float (*xy)[2] = &xya[i];
		for (int v = 0; v < 6; v++) {
			size_t x = indices == NULL ? (size_t)(first + i + v) : itype == GL_UNSIGNED_SHORT ? ((const GLushort *)indices)[i + v] :
			    itype == GL_UNSIGNED_BYTE ? ((const GLubyte *)indices)[i + v] : ((const GLuint *)indices)[i + v];
			const float *e = (const float *)(const void *)(p[0] + x * st[0]);
			float z = sz[0] > 2 ? e[2] : 0.0f, w = sz[0] > 3 ? e[3] : 1.0f;
			float cw = m[3] * e[0] + m[7] * e[1] + m[11] * z + m[15] * w;
			if (!(cw > 0.0f)) {
				return cn_odd(__LINE__, prog, nt, count, NULL, NULL);
			}
			xy[v][0] = (float)vp[0] + ((m[0] * e[0] + m[4] * e[1] + m[8] * z + m[12] * w) / cw + 1.0f) * 0.5f * (float)vp[2];
			xy[v][1] = (float)vp[1] + ((m[1] * e[0] + m[5] * e[1] + m[9] * z + m[13] * w) / cw + 1.0f) * 0.5f * (float)vp[3];
			for (int k = 0; k < nt; k++) {
				const float *t = (const float *)(const void *)(p[k + 1] + x * st[k + 1]);
				uva[k][i + v][0] = t[0] * tm[k][0] + tm[k][2];
				uva[k][i + v][1] = t[1] * tm[k][1] + tm[k][3];
			}
		}
	}
	for (GLsizei i = 0; i < count; i += 6) {
		float (*xy)[2] = &xya[i], uv[2][6][2];
		struct cn_q *d = &q[n];
		for (int v = 0; v < 6; v++) {
			for (int k = 0; k < nt; k++) {
				uv[k][v][0] = uva[k][i + v][0];
				uv[k][v][1] = uva[k][i + v][1];
			}
			for (int c = 0; c < 2; c++) {
				d->p[c] = v == 0 || xy[v][c] < d->p[c] ? xy[v][c] : d->p[c];
				d->p[c + 2] = v == 0 || xy[v][c] > d->p[c + 2] ? xy[v][c] : d->p[c + 2];
			}
		}
		if (!(d->p[0] > -1e5f && d->p[1] > -1e5f && d->p[2] < 1e5f && d->p[3] < 1e5f)) {
			return cn_odd(__LINE__, prog, nt, count, xya, uva);
		}
		if (d->p[2] - d->p[0] < 0.01f || d->p[3] - d->p[1] < 0.01f) {
			continue;               /* no pixels */
		}
		int have = 0, at[6], of[4] = {0};
		for (int v = 0; v < 6; v++) {
			at[v] = 0;
			for (int c = 0; c < 2; c++) {
				bool far = xy[v][c] - d->p[c] > d->p[c + 2] - xy[v][c];
				if ((far ? d->p[c + 2] - xy[v][c] : xy[v][c] - d->p[c]) > 0.01f) {
					return cn_odd(__LINE__, prog, nt, count, xya, uva);      /* not upright */
				}
				at[v] |= far << c;
			}
			for (int k = 0; k < nt && (have >> at[v] & 1); k++) {
				float e0 = uv[k][v][0] - uv[k][of[at[v]]][0], e1 = uv[k][v][1] - uv[k][of[at[v]]][1];
				if (!(e0 > -1e-4f && e0 < 1e-4f && e1 > -1e-4f && e1 < 1e-4f)) {
					return cn_odd(__LINE__, prog, nt, count, xya, uva);      /* its two triangles do not fit together */
				}
			}
			if (!(have >> at[v] & 1)) {
				of[at[v]] = v;
			}
			have |= 1 << at[v];
		}
		/* two triangles that make the whole rectangle, the corners they lack lie across; or one of them has no pixels: CA puts
		 * back only the outer triangle of each corner */
		bool g[2];
		int lack[2];
		for (int k = 0; k < 2; k++) {
			const int *a = &at[k * 3];
			g[k] = a[0] != a[1] && a[1] != a[2] && a[0] != a[2];
			lack[k] = 6 - a[0] - a[1] - a[2];
		}
		if (g[0] && g[1] ? lack[0] + lack[1] != 3 : !(g[0] || g[1]) || have != (15 & ~(1 << lack[g[0] ? 0 : 1]))) {
			return cn_odd(__LINE__, prog, nt, count, xya, uva);
		}
		int no = g[0] && g[1] ? -1 : lack[g[0] ? 0 : 1];
		d->half = no < 0 ? 0 : 4 - no;
		memcpy(d->r, d->p, sizeof(d->r));
		for (int k = 0; k < nt; k++) {
			for (int c = 0; c < 2; c++) {
				float e[4];
				for (int w = 0; w < 4; w++) {
					e[w] = w != no ? uv[k][of[w]][c] : 0.0f;
				}
				if (no >= 0) {
					e[no] = e[no ^ 1] + e[no ^ 2] - e[no ^ 3];
				}
				float bend = e[1] + e[2] - e[0] - e[3];
				if (!(bend > -1e-4f && bend < 1e-4f)) {
					return cn_odd(__LINE__, prog, nt, count, xya, uva);
				}
				d->t[k][c][0] = e[0];
				d->t[k][c][1] = (e[1] - e[0]) / (d->p[2] - d->p[0]);
				d->t[k][c][2] = (e[2] - e[0]) / (d->p[3] - d->p[1]);
			}
		}
		n++;
	}
	return n > 0 ? n : cn_odd(__LINE__, prog, nt, count, NULL, NULL);
}

static float
cn_at(const struct cn_q *q, int k, int c, float x, float y)
{
	return q->t[k][c][0] + q->t[k][c][1] * (x - q->r[0]) + q->t[k][c][2] * (y - q->r[1]);
}

/* above 0: inside q's triangle, were its corner's two sides endless */
static float
cn_side(const struct cn_q *q, float x, float y)
{
	int c = q->half - 1;
	float a = (x - q->r[0]) / (q->r[2] - q->r[0]), b = (y - q->r[1]) / (q->r[3] - q->r[1]);
	return 1.0f - (c & 1 ? 1.0f - a : a) - (c & 2 ? 1.0f - b : b);
}

/* q cut to s (x0 y0 x1 y1), false: nothing is left */
static bool
cn_cut(struct cn_q *q, const float s[4])
{
	for (int c = 0; c < 2; c++) {
		q->p[c] = q->p[c] < s[c] ? s[c] : q->p[c];
		q->p[c + 2] = q->p[c + 2] > s[c + 2] ? s[c + 2] : q->p[c + 2];
	}
	return q->p[2] > q->p[0] && q->p[3] > q->p[1];
}

static void
cn_size(GLuint t, float *w, float *h)
{
	*w = (float)(nat_tex[t] ? NAT_W : tex_w[t]);
	*h = (float)(nat_tex[t] ? NAT_H : tex_h[t]);
}

/* the held draws as CA made them */
static void
cn_flush(void)
{
	int st = cn_st;
	cn_st = 0;
	if (st > 0 && cn.p != NULL) {           /* the home screen has corner copies that no tile follows: they are left alone soon */
		cn.p->good = 0;
		cn.p->need = cn.p->need < 64 ? cn.p->need * 2 : 64;
	}
	if (st < 2) {
		return;                 /* 1: only watched, nothing is held */
	}
	cn_ms.back++;
	if (sgl_current != cn.ctx) {
		sweet_drm_log("sweetgl: CN held draws of another context: dropped, off");
		cn.live = 0;
		return;
	}
	static uint32_t was[MK_BLOB / 4];
	GLint dfb = 0, active = GL_TEXTURE0, prog = 0, abuf = 0, fst[16], fsc[4];
	GLfloat fbc[4];
	GLboolean fcm[4];
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &dfb);
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &abuf);
	mk_fixed(fst, fsc, fbc, fcm);
	glBindBuffer(GL_ARRAY_BUFFER, 0);
	int dp_st = dp_mm.st;
	dp_mm.st = 0;
	for (int i = 0; i < st - 1; i++) {
		const struct mk_snap *d = i == 0 ? &cn.da : &cn.db;
		GLint fb = i == 0 ? cn.fa : cn.fs, u = i == 0 ? cn.ub >> 8 : cn.ub & 255;
		GLuint t = i == 0 ? cn.scr : cn.tile, had = u < UNITS ? unit_held[u] : 0;
		GLuint *s = pf_fb_slot(fb);
		if (s == NULL || *s != (i == 0 ? cn.cap : cn.scr)) {
			sweet_drm_log("sweetgl: CN off: framebuffer %d of a held draw is gone", fb);
			cn.live = 0;
			continue;
		}
		glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)fb);
		if (i == 0) {
			pfx_recs_off(cn.cap);
		}
		glActiveTexture(GL_TEXTURE0 + (GLenum)u);
		glBindTexture(GL_TEXTURE_2D, t);
		unit_held[u] = t;
		mk_put(d, 0, was);
		glActiveTexture(GL_TEXTURE0 + (GLenum)u);
		glBindTexture(GL_TEXTURE_2D, had);
		unit_held[u] = had;
	}
	glActiveTexture((GLenum)active);
	glBindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)dfb);
	glBindBuffer(GL_ARRAY_BUFFER, (GLuint)abuf);
	glUseProgram((GLuint)prog);
	mk_set_fixed(fst, fsc, fbc, fcm);
	dp_mm.st = dp_st;
}

/* a held draw samples it */
static bool
cn_uses(GLuint t)
{
	return t == cn.scr || (cn_st > 2 && t == cn.tile);
}

static GLuint
cn_program(void)
{
	if (cn.prog != 0 && cn.prog_ctx == sgl_current) {
		return cn.prog;
	}
	static const char vs[] = "uniform highp mat4 vertex_matrix;\nuniform highp vec4 texmat0, texmat1;\n"
	    "attribute highp vec4 vertex_position;\nattribute highp vec2 vertex_texcoord0, vertex_texcoord1;\n"
	    "attribute highp float vertex_weight;\n"
	    "varying highp vec2 texcoord0_0, texcoord1_0;\nvarying mediump float weight;\nvoid main(void) {\n"
	    "  texcoord0_0 = vertex_texcoord0 * texmat0.xy + texmat0.zw;\n"
	    "  texcoord1_0 = vertex_texcoord1 * texmat1.xy + texmat1.zw;\n"
	    "  weight = vertex_weight;\n  gl_Position = vertex_matrix * vertex_position;\n}\n";
	static const char fs[] = "uniform lowp sampler2D texture0;\nuniform lowp sampler2D texture1;\n"
	    "varying highp vec2 texcoord0_0, texcoord1_0;\nvarying mediump float weight;\nvoid main(void) {\n"
	    "  lowp vec4 s0 = texture2D(texture0, texcoord0_0);\n  mediump float m = texture2D(texture1, texcoord1_0).a;\n"
	    "  gl_FragData[0] = s0 * mix(1., m, weight);\n}\n";
	GLuint v = pfx_shader(GL_VERTEX_SHADER, vs), f = pfx_shader(GL_FRAGMENT_SHADER, fs), p = glCreateProgram();
	GLint ok = 0, was = 0;
	glAttachShader(p, v);
	glAttachShader(p, f);
	glBindAttribLocation(p, 0, "vertex_position");
	glBindAttribLocation(p, 1, "vertex_texcoord0");
	glBindAttribLocation(p, 2, "vertex_texcoord1");
	glBindAttribLocation(p, 3, "vertex_weight");
	glLinkProgram(p);
	glGetProgramiv(p, GL_LINK_STATUS, &ok);
	if (!ok || v == 0 || f == 0) {
		sweet_drm_log("sweetgl: CN off: its program does not link");
		glDeleteProgram(p);
		cn.live = 0;
		return 0;
	}
	if (p < 4096) {
		pf_pver[p]++;
	}
	if (p < PROG_MAX) {
		as_posloc[p] = 0;
	}
	static const GLfloat one[16] = {1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1}, id[4] = {1, 1, 0, 0};
	glGetIntegerv(GL_CURRENT_PROGRAM, &was);
	glUseProgram(p);
	glUniformMatrix4fv(glGetUniformLocation(p, "vertex_matrix"), 1, GL_FALSE, one);
	glUniform4fv(glGetUniformLocation(p, "texmat0"), 1, id);
	glUniform4fv(glGetUniformLocation(p, "texmat1"), 1, id);
	glUniform1i(glGetUniformLocation(p, "texture0"), 0);
	glUniform1i(glGetUniformLocation(p, "texture1"), 1);
	glUseProgram((GLuint)was);
	cn.prog = p;
	cn.prog_ctx = sgl_current;
	return p;
}

#define CN_CUTS 12
static int
cn_line(float *l, int n, float v, float lo, float hi)
{
	if (v <= lo || v >= hi) {
		return n;
	}
	int i = n;
	for (int k = 0; k < n; k++) {
		if (l[k] == v) {
			return n;
		}
	}
	for (; i > 0 && l[i - 1] > v; i--) {
		l[i] = l[i - 1];
	}
	l[i] = v;
	return n + 1;
}

/* B with C's mask, in the framebuffer that is bound (C's); c: C's corners, their texture 0 is the mask */
static bool
cn_merge(const struct cn_q *c, int nc, GLuint mask)
{
	static GLfloat v[CN_CUTS * CN_CUTS * 12][7];
	GLuint p = cn_program();
	struct cn_q b = cn.b;
	float s[4] = {(float)cn.bsc[0], (float)cn.bsc[1], (float)(cn.bsc[0] + cn.bsc[2]), (float)(cn.bsc[1] + cn.bsc[3])};
	if (p == 0) {
		return false;
	}
	if (cn.b.p[2] <= s[0] || !cn_cut(&b, s)) {
		return true;            /* nothing of it is visible */
	}
	float l[2][CN_CUTS];
	int nl[2];
	for (int k = 0; k < 2; k++) {
		l[k][0] = b.p[k];
		l[k][1] = b.p[k + 2];
		nl[k] = 2;
		for (int i = 0; i < nc; i++) {
			nl[k] = cn_line(l[k], nl[k], c[i].p[k], b.p[k], b.p[k + 2]);
			nl[k] = cn_line(l[k], nl[k], c[i].p[k + 2], b.p[k], b.p[k + 2]);
		}
	}
	int n = 0;
	for (int y = 0; y + 1 < nl[1]; y++) {
		for (int x = 0; x + 1 < nl[0]; x++) {
			float r[4] = {l[0][x], l[1][y], l[0][x + 1], l[1][y + 1]};
			float mx = (r[0] + r[2]) * 0.5f, my = (r[1] + r[3]) * 0.5f;
			const struct cn_q *m = NULL;
			for (int i = 0; i < nc; i++) {
				if (mx > c[i].p[0] && mx < c[i].p[2] && my > c[i].p[1] && my < c[i].p[3]) {
					m = &c[i];
				}
			}
			/* side 0: under the mask, 1: the rest of the cell beyond a triangle's long edge */
			for (int side = 0; side < (m != NULL && m->half ? 2 : 1); side++) {
				const float rx[4] = {r[0], r[2], r[2], r[0]}, ry[4] = {r[1], r[1], r[3], r[3]};
				float g[6][2];
				int ng = 0;
				for (int i = 0; i < 4; i++) {
					if (m == NULL || !m->half) {
						g[ng][0] = rx[i];
						g[ng++][1] = ry[i];
						continue;
					}
					int e = (i + 1) & 3;
					float a = cn_side(m, rx[i], ry[i]), z = cn_side(m, rx[e], ry[e]);
					a = a > -1e-4f && a < 1e-4f ? 0.0f : a;
					z = z > -1e-4f && z < 1e-4f ? 0.0f : z;
					if (side == 0 ? a >= 0.0f : a <= 0.0f) {
						g[ng][0] = rx[i];
						g[ng++][1] = ry[i];
					}
					if ((a > 0.0f && z < 0.0f) || (a < 0.0f && z > 0.0f)) {
						g[ng][0] = rx[i] + (rx[e] - rx[i]) * (a / (a - z));
						g[ng++][1] = ry[i] + (ry[e] - ry[i]) * (a / (a - z));
					}
				}
				bool in = m != NULL && side == 0;
				for (int i = 1; i + 1 < ng; i++) {
					const int f[3] = {0, i, i + 1};
					for (int k = 0; k < 3; k++, n++) {
						float px = g[f[k]][0], py = g[f[k]][1];
						v[n][0] = (px - (float)cn.vp[0]) / (float)cn.vp[2] * 2.0f - 1.0f;
						v[n][1] = (py - (float)cn.vp[1]) / (float)cn.vp[3] * 2.0f - 1.0f;
						v[n][2] = cn_at(&b, 0, 0, px, py);
						v[n][3] = cn_at(&b, 0, 1, px, py);
						v[n][4] = in ? cn_at(m, 0, 0, px, py) : 0.0f;
						v[n][5] = in ? cn_at(m, 0, 1, px, py) : 0.0f;
						v[n][6] = in ? 1.0f : 0.0f;
					}
				}
			}
		}
	}
	GLint prog = 0, abuf = 0, active = GL_TEXTURE0, st[16], sc[4];
	GLfloat bc[4];
	GLboolean cm[4];
	GLuint had[2] = {unit_held[0], unit_held[1]};
	struct mk_attr o[4];
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	glGetIntegerv(GL_ARRAY_BUFFER_BINDING, &abuf);
	glGetIntegerv(GL_ACTIVE_TEXTURE, &active);
	mk_fixed(st, sc, bc, cm);
	glBindBuffer(GL_ARRAY_BUFFER, 0);
	static const uint8_t sz[4] = {2, 2, 2, 1}, off[4] = {0, 2, 4, 6};
	for (GLuint i = 0; i < 4; i++) {
		mk_attr_get(i, &o[i]);
		glEnableVertexAttribArray(i);
		glVertexAttribPointer(i, sz[i], GL_FLOAT, GL_FALSE, sizeof(v[0]), &v[0][off[i]]);
	}
	for (int u = 0; u < 2; u++) {
		glActiveTexture(GL_TEXTURE0 + (GLenum)u);
		glBindTexture(GL_TEXTURE_2D, u == 0 ? cn.tile : mask);
		unit_held[u] = u == 0 ? cn.tile : mask;
	}
	glUseProgram(p);
	glEnable(GL_BLEND);
	glBlendFunc(GL_ONE, GL_ONE_MINUS_SRC_ALPHA);
	glBlendEquation(GL_FUNC_ADD);
	glDisable(GL_CULL_FACE);
	GLint x0 = (GLint)__builtin_floorf(b.p[0]), y0 = (GLint)__builtin_floorf(b.p[1]);
	glEnable(GL_SCISSOR_TEST);
	glScissor(x0, y0, (GLint)__builtin_ceilf(b.p[2]) - x0, (GLint)__builtin_ceilf(b.p[3]) - y0);
	int dp_st = dp_mm.st;
	dp_mm.st = 0;
	sweet_cover.valid = 0;
	pf_draw_note(0, NULL, 0, n);
	fm_draw(GL_TRIANGLES, 0, n, 0, NULL, false);
	dp_mm.st = dp_st;
	mk_set_fixed(st, sc, bc, cm);
	glUseProgram((GLuint)prog);
	for (GLuint i = 0; i < 4; i++) {
		mk_attr_put(i, &o[i]);
	}
	glBindBuffer(GL_ARRAY_BUFFER, (GLuint)abuf);
	for (int u = 0; u < 2; u++) {
		glActiveTexture(GL_TEXTURE0 + (GLenum)u);
		glBindTexture(GL_TEXTURE_2D, had[u]);
		unit_held[u] = had[u];
	}
	glActiveTexture((GLenum)active);
	return true;
}

/* before anything else of a draw: held draws go first unless it can be the next of the three */
static void
cn_before(GLenum mode, GLsizei count)
{
	if (cn_st == 0) {
		return;
	}
	GLint prog = 0;
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	bool b = cn_st == 1 ? cn.nb == 0 : cn_st == 2;
	if (mode != GL_TRIANGLES || count != (b ? 6 : 24) || cn_kind(prog) != (b ? 1 : 2) || glIsEnabled(GL_BLEND) != b ||
	    sgl_skip_draw || bdz.arm > 0) {
		cn_ms.why[1]++;
		cn_flush();
	}
}

/* a texture whose copy of the screen was never made is read after all */
static void
cn_reads(GLint prog)
{
	for (int i = 0; i < cn.nlost; i++) {
		GLuint t = cn.lost[i].t;
		if (cn.lost[i].tver != pf_tver[t] || cn.lost[i].rver != pf_rver[t]) {
			cn.lost[i--] = cn.lost[--cn.nlost];     /* drawn anew since */
			cn.clean++;
			continue;
		}
		for (int u = 0; u < UNITS; u++) {
			if (unit_held[u] == t && prog > 0 && prog < PROG_MAX && (prog_units[prog] & 0x8000) && (prog_units[prog] >> u & 1)) {
				cn_ms.lost++;
				sweet_drm_log("sweetgl: CN off: prog %d reads tex %u after its tile (%s)", prog, t,
				    cn.clean >= CN_LEARN ? "one frame wrong" : "nothing lost");
				cn.live = 0;
				cn.nlost = 0;
				return;
			}
		}
	}
}

static void
cn_log(void)
{
	double t = pfx_now();
	if (t < cn.next) {
		return;
	}
	cn.next = t + 10.0;
	if (cn_ms.seen == 0) {
		return;
	}
	char w[200];
	int k = 0;
	for (int i = 0; i < 16; i++) {
		if (cn_ms.why[i] != 0 && k < (int)sizeof(w) - 24) {
			k += snprintf(w + k, sizeof(w) - (size_t)k, " %d:%u", i, cn_ms.why[i]);
		}
	}
	w[k] = 0;
	sweet_drm_log("sweetgl: CN 10 s: %u corner copies, %u tiles in one draw, %u drawn as before; checks that failed%s", cn_ms.seen,
	    cn_ms.merged, cn_ms.back, k ? w : " none");
	memset(&cn_ms, 0, sizeof(cn_ms));
}

/* the draw is held, or done with the two before it (true: nothing more to do) */
static bool
cn_draw(GLenum mode, GLenum itype, const void *indices, GLint first, GLsizei count)
{
	if (!cn_enabled()) {
		return false;
	}
	GLint prog = 0, fb = 0, vp[4], sc[4] = {-32768, -32768, 65536, 65536}, u[2] = {0, 0};
	GLboolean cm[4];
	if (cn.nlost > 0) {
		glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
		cn_reads(prog);
	}
	if (cn_st == 0 && (count != 24 || mode != GL_TRIANGLES || glIsEnabled(GL_BLEND))) {
		return false;
	}
	glGetIntegerv(GL_CURRENT_PROGRAM, &prog);
	int kind = cn_kind(prog);
	struct lz_prog *pi = lz_info(prog);
	if (kind == 0 || pi == NULL || (cn_st == 0 && kind != 1)) {
		cn_flush();
		return false;
	}
	bool hold = cn_st >= 2, live = cn.clean >= CN_LEARN;
	float off[2] = {0};
	int why = 0, step = cn_st == 0 ? 0 : kind == 1 ? 1 : 2;
	glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &fb);
	glGetIntegerv(GL_VIEWPORT, vp);
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	for (int k = 0; k < kind; k++) {
		glGetUniformiv((GLuint)prog, pi->samp[k], &u[k]);
	}
	if (glIsEnabled(GL_SCISSOR_TEST)) {
		glGetIntegerv(GL_SCISSOR_BOX, sc);
	}
	/* no pixel outside the viewport either */
	GLint x1 = sc[0] + sc[2] < vp[0] + vp[2] ? sc[0] + sc[2] : vp[0] + vp[2];
	GLint y1 = sc[1] + sc[3] < vp[1] + vp[3] ? sc[1] + sc[3] : vp[1] + vp[3];
	sc[0] = sc[0] > vp[0] ? sc[0] : vp[0];
	sc[1] = sc[1] > vp[1] ? sc[1] : vp[1];
	sc[2] = x1 - sc[0];
	sc[3] = y1 - sc[1];
	GLuint to = pf_fb_tex(fb), t0 = u[0] >= 0 && u[0] < UNITS ? unit_held[u[0]] : 0;
	if (to == 0 || to >= TEXSZ_MAX || t0 == 0 || t0 >= TEXSZ_MAX || to >= 8192 || t0 == to || !cm[0] || !cm[1] || !cm[2] || !cm[3] ||
	    sc[2] <= 0 || sc[3] <= 0 || sgl_current == NULL) {
		why = 2;
	} else if (step == 0) {
		cn_log();
		if (!nat_tex[t0] || nat_tex[to] || mk_used > 0 || bdz.arm > 0) {
			return false;           /* not a copy of the screen */
		}
		cn.ctx = sgl_current;
		cn.fa = fb;
		cn.cap = to;
		cn.scr = t0;
		cn.nb = 0;
		cn.ub = u[0] << 8;
		cn.na = cn_quads(prog, 1, itype, indices, first, count, cn.a, 4);
		cn_ms.seen++;
		for (int i = 0; i < cn.na; i++) {
			const float *p = cn.a[i].p;
			if (p[0] < (float)sc[0] - 0.01f || p[1] < (float)sc[1] - 0.01f || p[2] > (float)(sc[0] + sc[2]) + 0.01f ||
			    p[3] > (float)(sc[1] + sc[3]) + 0.01f) {
				why = 3;        /* cut by the scissor */
			}
		}
		why = cn.na == 0 ? 4 : why;
		for (int i = 0; i < cn.na; i++) {
			why = cn.a[i].half ? 4 : why;
		}
		for (int i = 0; i < cn.nlost; i++) {
			if (cn.lost[i].t == to) {
				cn.lost[i] = cn.lost[--cn.nlost];       /* overwritten now, unread */
				cn.clean++;
				break;
			}
		}
		uint64_t key = 1469598103934665603ull;
		for (int i = 0; i < cn.na; i++) {
			int32_t sz[2] = {(int32_t)(cn.a[i].p[2] - cn.a[i].p[0] + 0.5f), (int32_t)(cn.a[i].p[3] - cn.a[i].p[1] + 0.5f)};
			key = pfx_hash(key, sz, sizeof(sz));
		}
		cn.p = NULL;
		for (int i = 0; i < 16 && cn.p == NULL; i++) {
			cn.p = cn.pat[i].need > 0 && cn.pat[i].key == key ? &cn.pat[i] : NULL;
		}
		if (cn.p == NULL) {
			cn.p = &cn.pat[cn.npat++ % 16];
			*cn.p = (struct cn_pat){.key = key, .need = 2};
		}
		live = live && cn.p->good >= cn.p->need;
		if (why == 0 && live && !mk_take(&cn.da, prog, mode, itype, indices, first, count)) {
			why = 5;
		}
		if (why != 0) {
			cn_ms.why[why]++;
			return false;
		}
		cn_st = live ? 2 : 1;
		if (live && pfx.active && pfx.track) {
			pfx_fb_change(pfx.fbo, 1);      /* the draw that comes is none of CA's: the cached start cannot follow it */
		}
		return live;
	} else if (to != cn.scr || sgl_current != cn.ctx) {
		why = 6;
	} else if (step == 1) {
		GLint bl[6];
		glGetIntegerv(GL_BLEND_SRC_RGB, &bl[0]);
		glGetIntegerv(GL_BLEND_DST_RGB, &bl[1]);
		glGetIntegerv(GL_BLEND_SRC_ALPHA, &bl[2]);
		glGetIntegerv(GL_BLEND_DST_ALPHA, &bl[3]);
		glGetIntegerv(GL_BLEND_EQUATION_RGB, &bl[4]);
		glGetIntegerv(GL_BLEND_EQUATION_ALPHA, &bl[5]);
		cn.fs = fb;
		cn.tile = t0;
		cn.ub = (cn.ub & 0xff00) | u[0];
		memcpy(cn.bsc, sc, sizeof(sc));
		memcpy(cn.vp, vp, sizeof(vp));
		if (bl[0] != GL_ONE || bl[1] != GL_ONE_MINUS_SRC_ALPHA || bl[2] != GL_ONE || bl[3] != GL_ONE_MINUS_SRC_ALPHA ||
		    bl[4] != GL_FUNC_ADD || bl[5] != GL_FUNC_ADD) {
			why = 7;
		} else if (t0 == cn.cap || t0 == cn.scr || cn_quads(prog, 1, itype, indices, first, count, &cn.b, 1) != 1 || cn.b.half) {
			why = 8;
		} else if (hold && !mk_take(&cn.db, prog, mode, itype, indices, first, count)) {
			why = 5;
		} else {
			cn.nb = 1;
			cn_st = hold ? 3 : 1;
			return hold;
		}
	} else {
		struct cn_q c[4];
		float cw, ch, sw, sh, clip[4] = {(float)sc[0], (float)sc[1], (float)(sc[0] + sc[2]), (float)(sc[1] + sc[3])};
		int n = cn_quads(prog, 2, itype, indices, first, count, c, 4);
		if (n == 0 || cn.nb != 1) {
			why = 9;
		} else if (u[1] < 0 || u[1] >= UNITS || unit_held[u[1]] != cn.cap || t0 == cn.cap || t0 == cn.tile) {
			why = 10;
		} else if (fb != cn.fs || memcmp(vp, cn.vp, sizeof(vp)) != 0) {
			why = 11;
		}
		cn_size(cn.cap, &cw, &ch);
		cn_size(cn.scr, &sw, &sh);
		int m = 0;
		for (int i = 0; i < n && why == 0; i++) {
			/* what C reads there is what A had copied from the same place, at all four corners */
			float q[4][2];
			int no = c[i].half ? 4 - c[i].half : -1;                /* a triangle has no such corner */
			for (int e = 0; e < 4; e++) {
				float x = c[i].p[(e & 1) * 2], y = c[i].p[1 + (e >> 1) * 2];
				q[e][0] = cn_at(&c[i], 1, 0, x, y) * cw;
				q[e][1] = cn_at(&c[i], 1, 1, x, y) * ch;
			}
			int k = 0;
			for (; k < cn.na; k++) {
				const float *p = cn.a[k].p;
				bool in = true;
				for (int e = 0; e < 4; e++) {
					in = in && (e == no || (q[e][0] > p[0] - 0.3f && q[e][0] < p[2] + 0.3f && q[e][1] > p[1] - 0.3f &&
					    q[e][1] < p[3] + 0.3f));
				}
				if (in) {
					break;
				}
			}
			if (k == cn.na) {
				why = 12;
				break;
			}
			for (int e = 0; e < 4; e++) {
				float dx = cn_at(&cn.a[k], 0, 0, q[e][0], q[e][1]) * sw - c[i].p[(e & 1) * 2];
				float dy = cn_at(&cn.a[k], 0, 1, q[e][0], q[e][1]) * sh - c[i].p[1 + (e >> 1) * 2];
				if (e != no && !(dx > -0.3f && dx < 0.3f && dy > -0.3f && dy < 0.3f)) {
					why = 13;
					off[0] = dx;
					off[1] = dy;
				}
			}
			for (int j = 0; j < i && why == 0; j++) {
				if (c[j].p[0] < c[i].p[2] && c[i].p[0] < c[j].p[2] && c[j].p[1] < c[i].p[3] && c[i].p[1] < c[j].p[3] &&
				    (c[j].p[2] - c[i].p[0] > 0.01f && c[i].p[2] - c[j].p[0] > 0.01f && c[j].p[3] - c[i].p[1] > 0.01f &&
				    c[i].p[3] - c[j].p[1] > 0.01f)) {
					why = 14;       /* corners over one another */
				}
			}
		}
		for (int i = 0; i < n && why == 0; i++) {
			if (cn_cut(&c[i], clip)) {
				c[m++] = c[i];
			}
		}
		if (why == 0) {
			bool done = hold && cn_merge(c, m, t0);
			if (hold && !done) {
				why = 15;
			} else {
				cn_ms.merged += done;
				cn_st = 0;
				if (cn.p != NULL && ++cn.p->good >= 16) {
					cn.p->need = 2;
				}
				if (done) {
					(void)pf_drawn(cn.fa);          /* the copy was not made: its texture is another one's from here on */
					pfx_recs_off(cn.cap);
				}
				if (cn.nlost < 8) {
					cn.lost[cn.nlost].t = cn.cap;
					cn.lost[cn.nlost].tver = pf_tver[cn.cap];
					cn.lost[cn.nlost++].rver = pf_rver[cn.cap];
				} else {
					cn.live = 0;
				}
				return done;
			}
		}
	}
	cn_ms.why[why]++;
	static int told;
	if (why >= 7 && told < 6) {
		told++;
		const float *a = cn.a[0].p, *b = cn.b.p;
		sweet_drm_log("sweetgl: CN check %d failed: prog %d, %d + %d rectangles, copy %.2f,%.2f-%.2f,%.2f tex %u, tile %.2f,%.2f-%.2f,%.2f "
		    "tex %u, now tex %u and %u, off by %.2f %.2f", why, prog, cn.na, cn.nb, a[0], a[1], a[2], a[3], cn.cap, b[0], b[1], b[2], b[3], cn.tile, t0,
		    kind == 2 && u[1] >= 0 && u[1] < UNITS ? unit_held[u[1]] : 0, off[0], off[1]);
	}
	cn_flush();
	return false;
}

/* round 154: on the worker, before the draws of a backdrop capture that nobody shows */"""),
    ('	(void)a;\n	bdz.arm = 8;', '	(void)a;\n	cn_flush();\n	bdz.arm = 8;'),
    ('	target = SGL_TGT(target);\n	if (pname >= 0x8E42', """	target = SGL_TGT(target);
	if (cn_st > 1) {
		GLuint t = unit_held[active_unit()];
		if (t != 0 && cn_uses(t)) {
			cn_flush();
		}
	}
	if (pname >= 0x8E42"""),
    ("""	dp_mm.st = 1;           /* round 161 */
	if (mk_draw(mode, 0, NULL, first, count)) {""", """	dp_mm.st = 1;           /* round 161 */
	if (cn_draw(mode, 0, NULL, first, count)) {
		dp_mm.st = 0;
		SGL_POST(65);
		return;
	}
	if (mk_draw(mode, 0, NULL, first, count)) {"""),
    ("""	dp_mm.st = 1;           /* round 161 */
	if (mk_draw(mode, type, indices, 0, count)) {""", """	dp_mm.st = 1;           /* round 161 */
	if (cn_draw(mode, type, indices, 0, count)) {
		dp_mm.st = 0;
		SGL_POST(67);
		return;
	}
	if (mk_draw(mode, type, indices, 0, count)) {"""),
    ('	bool fresh = draw_prep(mode, count);\n	if (fresh) {\n		GLint prog = 0, ebuf = 0;', '	cn_before(mode, count);\n	bool fresh = draw_prep(mode, count);\n	if (fresh) {\n		GLint prog = 0, ebuf = 0;'),
    ('	bool fresh = draw_prep(mode, count);\n	if (fresh) {\n		GLint prog = 0;\n', '	cn_before(mode, count);\n	bool fresh = draw_prep(mode, count);\n	if (fresh) {\n		GLint prog = 0;\n'),
], regex=[
    (r'(\nsgl_%s\(void \*rctx[^{]*\{\n(?:[^}]*?\n)??	SGL_CUR\(rctx\);\n)' % f, r'\1	cn_flush();\n') for f in ('Clear', 'Flush', 'Finish',
        'FinishObjectAPPLE', 'CopyTexSubImage2D', 'ReadPixels', 'BlitFramebufferEXT', 'TexSubImage2D', 'TexImage2D', 'DeleteTextures',
        'FramebufferTexture2DEXT', 'DiscardFramebufferEXT', 'LinkProgramARB')
])

# Round 165 (speed): settings that do nothing are not part of a draw's fingerprint: the blend mode of a draw that does not
# blend, a blend colour nobody uses, which side is culled when none is, a scissor around the whole viewport. A frame's first
# draw inherits them from the last frame, so the same page looked like another one. SWEETGL_DS=0: off.
edit('eagl.c', [("""	hs = pfx_hash(hs, st, sizeof(st));
	GLint sn[16];
""", """	static int ds_on = -1;
	if (ds_on < 0) {
		const char *e = getenv("SWEETGL_DS");
		ds_on = !(e != NULL && e[0] == '0');
	}
	bool usebc = true;
	if (ds_on) {
		usebc = false;
		for (int i = 1; i < 5; i++) {
			usebc |= st[0] && st[i] >= GL_CONSTANT_COLOR && st[i] <= GL_ONE_MINUS_CONSTANT_ALPHA;
			st[i] = st[0] ? st[i] : 0;
		}
		st[5] = st[0] ? st[5] : 0;
		st[6] = st[0] ? st[6] : 0;
		st[13] = st[12] ? st[13] : 0;
		if (st[11] && (mode == GL_TRIANGLES || mode == GL_TRIANGLE_STRIP || mode == GL_TRIANGLE_FAN)) {
			GLint b[4] = {0};
			glGetIntegerv(GL_SCISSOR_BOX, b);
			st[11] = b[0] > st[7] || b[1] > st[8] || (int64_t)b[0] + b[2] < (int64_t)st[7] + st[9] ||
			    (int64_t)b[1] + b[3] < (int64_t)st[8] + st[10];
		}
	}
	hs = pfx_hash(hs, st, sizeof(st));
	memcpy(pfx_st, st, sizeof(pfx_st));
	GLint sn[16];
"""),
    ("""	hs = pfx_hash(hs, bc, sizeof(bc));
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	hs = pfx_hash(hs, cm, sizeof(cm));
""", """	if (!usebc) {
		memset(bc, 0, sizeof(bc));
	}
	hs = pfx_hash(hs, bc, sizeof(bc));
	GLboolean cm[4] = {0};
	glGetBooleanv(GL_COLOR_WRITEMASK, cm);
	hs = pfx_hash(hs, cm, sizeof(cm));
"""),
    ('static uint64_t pfx_part[3];            /*', """static GLint pfx_st[16];                /* round 165: the settings of the draw fingerprinted last, and of a page's first */
static GLint ds_first[2][16];
static uint64_t pfx_part[3];            /*"""),
    ('	memcpy(pfx.cpart[i], pfx_part, sizeof(pfx_part));', """	memcpy(pfx.cpart[i], pfx_part, sizeof(pfx_part));
	if (i == 0) {
		memcpy(ds_first[0], pfx_st, sizeof(pfx_st));
	}"""),
    ("""	mm.n = pfx.n;
	memcpy(mm.cur, pfx.cur,""", """	static int ds_told;
	if (n > 0 && i == 0 && pfx.cprog[0] == mm.prog[0] && pfx.cpart[0][2] != mm.part[0][2] && ds_told < 40) {
		char l[200] = "";
		for (int k = 0, o = 0; k < 16; k++) {
			if (ds_first[0][k] != ds_first[1][k]) {
				o += snprintf(l + o, sizeof(l) - (size_t)o, " %d:%d(%d)", k, ds_first[0][k], ds_first[1][k]);
				if (o > 160) {
					break;
				}
			}
		}
		ds_told++;
		sweet_drm_log("sweetgl: DS first draw of the page, settings that differ:%s", l[0] ? l : " scissor, blend colour or mask");
	}
	memcpy(ds_first[1], ds_first[0], sizeof(ds_first[1]));
	mm.n = pfx.n;
	memcpy(mm.cur, pfx.cur,"""),
])

# Round 166: the tiles' corners are put back as triangles (round 164's section). Measurement: the frame of every swipe that draws the whole page anew (13 draws, ~14.5 ms, then the page
# again): its first draws in lines short enough for the log, and at which draw it differs from the last such frame.
edit('eagl.c', [('#define PN_N 7\n', '#define PN_N 24\n'),
    ('	int n, draws, runs, replays, best, other, df[8];', '	int ncut, cut[4][6];                    /* round 167: runs cut in this frame: draws, program, reason */\n	int n, draws, runs, replays, best, other, df[8];'),
    ('		pfx_tell("cut run", prog);\n', '		pfx_tell("cut run", prog);\n		if (pn.ncut < 4) {\n			int *c = pn.cut[pn.ncut++];\n			c[0] = pfx.n;\n			c[1] = prog;\n			memcpy(&c[2], pfx_why, sizeof(pfx_why));\n		}\n'),
    ('	pn.n = pn.draws = pn.runs = pn.replays', '	pn.ncut = 0;\n	pn.n = pn.draws = pn.runs = pn.replays'),
    ('		if (t > 183.0 && t - pn.last > 0.12) {        /* the measured phases start at ~184 s */',
     '		static int nfull;\n		bool full = pn.draws >= 45 && pn.runs == 1 && pfx.n == 1 && nfull < 5;\n		if (t > 100.0 && t - pn.last > 0.12) {        /* a short run\'s swipes start at ~130 s */'),
    ("""			sweet_drm_log("sweetgl: PFX MISSED frame at %.1f s: %d screen draws, %d runs, %d draws of a kept start, %d in "
			    "another context%s", t, pn.draws, pn.runs, pn.best, pn.other, l);
""", """			char *cut = strstr(l, " | ");
			if (cut != NULL) {
				*cut = 0;
			}
			sweet_drm_log("sweetgl: PFX MISSED frame at %.1f s: %d screen draws, %d runs, %d draws of a kept start, %d in "
			    "another context%s", t, pn.draws, pn.runs, pn.best, pn.other, l);
			static struct { int n; uint64_t cur[PFX_MAX], part[PFX_MAX][3]; GLint prog[PFX_MAX]; } was;
			int n = pfx.n < was.n ? pfx.n : was.n, i = 0;
			while (i < n && pfx.cur[i] == was.cur[i]) {
				i++;
			}
			bool both = i < n;
			sweet_drm_log("sweetgl: PFX MISSED run of %d (missed before: %d), unlike that one from draw %d: prog %d (then %d)%s%s%s", pfx.n,
			    was.n, i, i < pfx.n ? pfx.cprog[i] : -1, i < was.n ? was.prog[i] : -1,
			    both && pfx.cpart[i][0] != was.part[i][0] ? " vertices" : "",
			    both && pfx.cpart[i][1] != was.part[i][1] ? " uniforms or textures" : "",
			    both && pfx.cpart[i][2] != was.part[i][2] ? " state" : "");
			was.n = pfx.n;
			memcpy(was.cur, pfx.cur, sizeof(was.cur[0]) * (size_t)pfx.n);
			memcpy(was.part, pfx.cpart, sizeof(was.part[0]) * (size_t)pfx.n);
			memcpy(was.prog, pfx.cprog, sizeof(was.prog[0]) * (size_t)pfx.n);
			if (full) {
				nfull++;
				for (int c = 0; c < pn.ncut; c++) {
					const int *u = pn.cut[c];
					sweet_drm_log("sweetgl: PFX MISSED: run of %d cut by prog %d, eagl.c line %d (%d %d %d)", u[0], u[1], u[2], u[3], u[4],
					    u[5]);
				}
			}
			for (int a = 0; a < pn.n && full; a += 4) {
				char m[230] = "";
				for (int k = a, o = 0; k < a + 4 && k < pn.n && o < 180; k++) {
					o += snprintf(m + o, sizeof(m) - (size_t)o, " | %d: p%d n%d b%d c%d %d,%d %dx%d%s", k, pn.d[k].prog, pn.d[k].count,
					    pn.d[k].blend, pn.d[k].cover, pn.d[k].box[0], pn.d[k].box[1], pn.d[k].box[2], pn.d[k].box[3],
					    pn.d[k].sc[4] ? " sc" : "");
				}
				sweet_drm_log("sweetgl: PFX MISSED draws%s", m);
			}
"""),
])

# Round 168 (speed): a shorter program for the App Library's glass boxes (sgl_vcm: 20 bundles, 1.6 ms a box, up to 8 boxes a
# frame). The memory-read variant gets a twin: the matrix is applied to the colour before the division by alpha, which is then one
# step for all, and the place in the target's texture comes as a varying (sgl_fbuv) instead of being worked out from gl_FragCoord
# for every pixel. That is right only if all corners have the same w (dp_flat), so the CPU looks. With this round's uniforms
# (mesa-fixup.py) 14 bundles. Same result for every matrix and alpha. The App Library has two matrices, both make alpha from the
# colours too (round 167's short run), so leaving the division out is not possible without knowing that the screen is opaque.
# SWEETGL_GB=0: off.
edit('eagl.c', [
    ("""static const char cm4_func[] =
""", """/* round 168: the same, shorter, from memory */
static const char vcm_func2[] =
    "varying highp vec2 sgl_fbuv;\\n"
    "lowp vec4 sgl_vcm(lowp vec4 s) {\\n"
    "  lowp vec4 d = texture2D(sgl_fb, sgl_fbuv);\\n"
    "  mediump vec4 u = (d.r * color_matrix[0] + d.g * color_matrix[1] + d.b * color_matrix[2]) / max(d.a, .005)\\n"
    "    + (d.a * color_matrix[3] + color_matrix[4]);\\n"
    "  u = clamp(u, 0., 1.);\\n"
    "  u.rgb *= u.a;\\n"
    "  return mix(d, u * clamp(d.a * 255., 0., 1.), s.a);\\n"
    "}\\n";
static const char cm4_func[] =
"""),
    ("""	bool vcm;               /* round 163 */
	int nuni;
""", """	bool vcm;               /* round 163 */
	struct fm_prog *twin;   /* round 168: the shorter variant for draws without perspective, or NULL */
	int nuni;
"""),
    ("""static void
fm_link(GLuint prog)
{
	static unsigned told;
	if (prog == 0 || prog >= PROG_MAX) {
		return;
	}
	struct fm_prog *f = fm_progs[prog];
""", """static bool
gb_on(void)
{
	static int on = -1;
	if (on < 0) {
		const char *e = getenv("SWEETGL_GB");
		on = !(e != NULL && e[0] == '0');
		sweet_drm_log("sweetgl: GB shorter program for glass boxes: %s", on ? "on" : "off");
	}
	return on;
}

/* round 168: src (freed) with sgl_vcm's short formula, or NULL */
static char *
gb_source(char *src)
{
	char *at = strstr(src, vcm_func), *out = NULL;
	if (at != NULL) {
		size_t n = strlen(src) + sizeof(vcm_func2);
		out = malloc(n);
		snprintf(out, n, "%.*s%s%s", (int)(at - src), src, vcm_func2, at + sizeof(vcm_func) - 1);
	}
	free(src);
	return out;
}

/* round 168: vertex shader vs with the place in the target's texture (0..1) in sgl_fbuv; 0: cannot be made */
static GLuint
gb_vertex(GLuint vs)
{
	static const char tail[] = "\\nuniform highp vec4 sgl_fbm;\\nvarying highp vec2 sgl_fbuv;\\nvoid main(void) {\\n  sgl_main();\\n"
	    "  sgl_fbuv = gl_Position.xy / gl_Position.w * sgl_fbm.xy + sgl_fbm.zw;\\n}\\n";
	GLint len = 0, ok = 0;
	glGetShaderiv(vs, GL_SHADER_SOURCE_LENGTH, &len);
	if (len <= 0) {
		return 0;
	}
	char *src = malloc((size_t)len + 1), *out = malloc((size_t)len + sizeof(tail) + 8);
	src[0] = 0;
	glGetShaderSource(vs, len + 1, NULL, src);
	char *at = strstr(src, "void main(");
	GLuint sh = 0;
	if (at != NULL && strstr(at + 1, "void main(") == NULL && strstr(src, "gl_Position") != NULL) {
		sprintf(out, "%.*svoid sgl_main(%s%s", (int)(at - src), src, at + 10, tail);
		sh = glCreateShader(GL_VERTEX_SHADER);
		const GLchar *one = out;
		glShaderSource(sh, 1, &one, NULL);
		glCompileShader(sh);
		glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
		if (!ok) {
			glDeleteShader(sh);
			sh = 0;
		}
	}
	free(src);
	free(out);
	return sh;
}

/* round 134's fm_link; twin (round 168): with the short formula */
static void
fm_make(GLuint prog, struct fm_prog **slot, bool twin)
{
	static unsigned told;
	struct fm_prog *f = *slot;
"""),
    ("""	char *s = fbfetch_rewrite(strdup(fsrc));
	GLuint fs = glCreateShader(GL_FRAGMENT_SHADER);
	const GLchar *one = s;
""", """	char *s = strdup(fsrc);
	if (twin && ((s = gb_source(s)) == NULL || (vs = gb_vertex(vs)) == 0)) {
		free(s);
		sweet_drm_log("sweetgl: GB prog %u: no short variant", prog);
		return;
	}
	s = fbfetch_rewrite(s);
	GLuint fs = glCreateShader(GL_FRAGMENT_SHADER);
	const GLchar *one = s;
"""),
    ("""			sweet_drm_log("sweetgl: FBMEM prog %u: no variant (fragment shader does not compile)", prog);
		}
""", """			sweet_drm_log("sweetgl: FBMEM prog %u: no variant (fragment shader does not compile)", prog);
		}
		if (twin) {
			glDeleteShader(vs);
		}
"""),
    ("""	glDetachShader(v, vs);
	glDetachShader(v, fs);
""", """	glDetachShader(v, vs);
	if (twin) {
		glDeleteShader(vs);
	}
	glDetachShader(v, fs);
"""),
    ("""	f->scale_loc = ok ? glGetUniformLocation(v, "sgl_fb_scale") : -1;
""", """	f->scale_loc = ok ? glGetUniformLocation(v, twin ? "sgl_fbm" : "sgl_fb_scale") : -1;
"""),
    ("		f = fm_progs[prog] = calloc(1, sizeof(*f));\n", "		f = *slot = calloc(1, sizeof(*f));\n"),
    ("""	if (told++ < 32) {
		sweet_drm_log("sweetgl: FBMEM prog %u: memory-read variant %u, %d uniforms copied", prog, v, f->nuni);
	}
}
""", """	if (told++ < 32) {
		sweet_drm_log("sweetgl: FBMEM prog %u: memory-read variant %u, %d uniforms copied%s", prog, v, f->nuni,
		    twin ? " (GB: the shorter one)" : "");
	}
}

static void
fm_link(GLuint prog)
{
	if (prog == 0 || prog >= PROG_MAX) {
		return;
	}
	fm_make(prog, &fm_progs[prog], false);
	struct fm_prog *f = fm_progs[prog];
	if (f != NULL && (f->twin != NULL || (f->var != 0 && f->vcm && gb_on()))) {
		fm_make(prog, &f->twin, true);
	}
}
"""),
    ("	unsigned whole, split, tile, why[12], logged, bx, bxf, bxw[12];\n", "	unsigned whole, split, tile, why[12], logged, bx, bxf, bxw[12], gb;\n"),
    ("""		    "unseen draws %u, cleared %u, many %u)", fm_st.bx, fm_st.bxf, fm_st.bxw[0] + fm_st.bxw[9], fm_st.bxw[3],
		    fm_st.bxw[4], fm_st.bxw[5], fm_st.bxw[6], fm_st.bxw[7], fm_st.bxw[8]);
""", """		    "unseen draws %u, cleared %u, many %u), %u with the shorter program", fm_st.bx, fm_st.bxf, fm_st.bxw[0] + fm_st.bxw[9],
		    fm_st.bxw[3], fm_st.bxw[4], fm_st.bxw[5], fm_st.bxw[6], fm_st.bxw[7], fm_st.bxw[8], fm_st.gb);
"""),
    ("""	glActiveTexture((GLenum)active);
	glUseProgram(f->var);
	for (int i = 0; i < f->nuni; i++) {
""", """	glActiveTexture((GLenum)active);
	bool gb = f->twin != NULL && f->twin->var != 0 && fm_cur.flat && w > 0 && h > 0;
	if (gb) {
		f = f->twin;
		fm_st.gb++;
	}
	glUseProgram(f->var);
	for (int i = 0; i < f->nuni; i++) {
"""),
    ("""	glUniform2f(f->scale_loc, w > 0 ? 1.0f / (GLfloat)w : 1.0f, h > 0 ? 1.0f / (GLfloat)h : 1.0f);
""", """	if (gb) {
		GLint vp[4] = {0};
		glGetIntegerv(GL_VIEWPORT, vp);
		glUniform4f(f->scale_loc, 0.5f * (GLfloat)vp[2] / (GLfloat)w, 0.5f * (GLfloat)vp[3] / (GLfloat)h,
		    ((GLfloat)vp[0] + 0.5f * (GLfloat)vp[2]) / (GLfloat)w, ((GLfloat)vp[1] + 0.5f * (GLfloat)vp[3]) / (GLfloat)h);
	} else {
		glUniform2f(f->scale_loc, w > 0 ? 1.0f / (GLfloat)w : 1.0f, h > 0 ? 1.0f / (GLfloat)h : 1.0f);
	}
"""),
    ("""	const void *indices;
	float f[4];
} dp_mm;
""", """	const void *indices;
	float f[4];
	bool flat;
} dp_mm;
"""),
    ("static struct { bool on; GLenum itype; const void *indices; GLint first; GLsizei count; } fm_cur;",
     "static struct { bool on, flat; GLenum itype; const void *indices; GLint first; GLsizei count; } fm_cur;"),
    ("""		/* round 163: and the draw's own box */
""", """		/* round 163: and the draw's own box */
		fm_cur.flat = dp_flat;
"""),
    ("""	fm_cur.itype = elems ? itype : 0;
""", """	fm_cur.flat = false;
	fm_cur.itype = elems ? itype : 0;
"""),
    ("""static float dp_f[4];           /* round 145: the same as x0 y0 x1 y1, not rounded or clipped */
""", """static float dp_f[4];           /* round 145: the same as x0 y0 x1 y1, not rounded or clipped */
static bool dp_flat;            /* round 168: every corner has the same w (no perspective) */
"""),
    ("""	glGetUniformfv(prog, as_matloc[prog] - 1, m);
	size_t st = (size_t)(stride ? stride : size * 4);
""", """	glGetUniformfv(prog, as_matloc[prog] - 1, m);
	float w0 = 0.0f;
	dp_flat = true;
	size_t st = (size_t)(stride ? stride : size * 4);
"""),
    ("""		if (cw <= 0.0f) {
			return false;
		}
		float cx = (m[0] * x + m[4] * y + m[8] * z + m[12] * w) / cw;
""", """		if (cw <= 0.0f) {
			return false;
		}
		w0 = v == 0 ? cw : w0;
		dp_flat = dp_flat && cw == w0;
		float cx = (m[0] * x + m[4] * y + m[8] * z + m[12] * w) / cw;
"""),
    ("		memcpy(dp_mm.f, dp_f, sizeof(dp_f));\n", "		memcpy(dp_mm.f, dp_f, sizeof(dp_f));\n		dp_mm.flat = dp_flat;\n"),
    ("	memcpy(dp_f, dp_mm.f, sizeof(dp_f));\n", "	memcpy(dp_f, dp_mm.f, sizeof(dp_f));\n	dp_flat = dp_mm.flat;\n"),
])

# Round 168 (speed): surfaces the GPU draws into get a counter of their draws, so a full-screen picture that was drawn once and is
# shown for many frames has a fingerprint (round 167's short run: 91 of 1105 covers of the App Library's page had none, "prog 18 ...
# (189 1 11022336)", a 1242x2208 surface drawn by us, and all 54 draws of the page were made anew). As round 155's rule for
# textures: not drawn into for 2 frames. Also: the list of such surfaces held 64; each swipe makes one, and after the 64th no
# surface at all was trusted any more, icons and app pictures included. SWEETGL_SV=0: off (the list stays without its limit).
edit('eagl.c', [
    ("""static uint32_t pf_srt[64];
static unsigned pf_nsrt;

static bool
pf_surf_drawn(uint32_t id)
{
	for (unsigned i = 0; i < pf_nsrt && i < 64; i++) {
		if (pf_srt[i] == id) {
			return true;
		}
	}
	return pf_nsrt > 64;
}
""", """#define PF_SURFS 65536          /* larger ids are never trusted */
static uint32_t pf_sver[PF_SURFS], pf_sfr[PF_SURFS];    /* round 168: draws into the surface; the frame of the last one */
static unsigned pf_nsrt;        /* surfaces drawn into */

static bool
pf_surf_drawn(uint32_t id)
{
	return id >= PF_SURFS || pf_sver[id] != 0;
}
"""),
    ("""	if (t == pfx_clean) {
		pfx_clean = 0;
	}
	if (t == 0 || t >= 8192 || pf_rt[t]) {
		return t;
	}
	pf_rt[t] = 1;
	if (tex_src[t].kind != 't' && tex_src[t].surf != 0 && !pf_surf_drawn(tex_src[t].surf)) {
		if (pf_nsrt < 64) {
			pf_srt[pf_nsrt] = tex_src[t].surf;
		}
		pf_nsrt++;              /* over 64: no surface is trusted any more */
	}
	return t;
""", """	if (t == pfx_clean) {
		pfx_clean = 0;
	}
	if (t == 0 || t >= 8192) {
		return t;
	}
	if (tex_src[t].kind != 't' && tex_src[t].surf != 0 && tex_src[t].surf < PF_SURFS) {
		uint32_t id = tex_src[t].surf;
		pf_nsrt += pf_sver[id] == 0;
		pf_sver[id] += pf_sver[id] == UINT32_MAX ? 2 : 1;       /* never 0 again */
		pf_sfr[id] = pf_frame;
	}
	pf_rt[t] = 1;
	return t;
"""),
    ("""/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */
""", """/* round 168: covers without a fingerprint, by what they show and how many frames ago it was drawn (0, 1, 2, 3, 4-7, 8 and more) */
static struct { int on, kind; uint32_t age; unsigned n[3][6], used; } sv = {.on = -1};

static bool
sv_enabled(void)
{
	if (sv.on < 0) {
		const char *e = getenv("SWEETGL_SV");
		sv.on = !(e != NULL && e[0] == '0');
		sweet_drm_log("sweetgl: SV surfaces drawn by the GPU have fingerprints: %s", sv.on ? "on" : "off");
	}
	return sv.on > 0;
}

/* a sampled texture: identity, content, sampling parameters (false: its content cannot be told) */
"""),
    ("""	if (t >= 8192 || t >= TEXSZ_MAX || (!scr && rec == NULL && !byver && (pf_rt[t] || pf_tbad[t]))) {
""", """	sv.kind = 0;
	if (t >= 8192 || t >= TEXSZ_MAX || (!scr && rec == NULL && !byver && (pf_rt[t] || pf_tbad[t]))) {
		sv.kind = 1;
		sv.age = t < 8192 ? pf_frame - pf_rfr[t] : 0;
"""),
    ("""		if (base == NULL || bytes == 0 || (bytes > 16384 && pf_surf_drawn(IOSurfaceGetID(s)))) {
			return pfx_no(__LINE__, (int)t, s != NULL, (int)bytes);
		}
		if (bytes <= 16384) {
""", """		uint32_t id = s != NULL ? IOSurfaceGetID(s) : 0;
		bool drawn = bytes > 16384 && pf_surf_drawn(id);
		if (base == NULL || bytes == 0 || (drawn && (id >= PF_SURFS || !sv_enabled() || pf_frame - pf_sfr[id] < 2 ||
		    pf_frame - pf_efr < 2))) {
			sv.kind = 2;
			sv.age = id < PF_SURFS ? pf_frame - pf_sfr[id] : 0;
			return pfx_no(__LINE__, (int)t, s != NULL, (int)bytes);
		}
		if (drawn) {
			/* round 168: its pixels are what these draws made of it (reading them could meet the GPU) */
			const uint32_t v[5] = {id, pf_sver[id], IOSurfaceGetSeed(s), pf_repoch, 0x168};
			ver = pfx_hash(1469598103934665603ull, v, sizeof(v));
			sv.used++;
		} else if (bytes <= 16384) {
"""),
    ("""			pfx.nsigf++;
""", """			pfx.nsigf++;
			sv.n[sv.kind][sv.age < 4 ? sv.age : sv.age < 8 ? 4 : 5]++;
"""),
    ("""		pfx.runs = pfx.broken = pfx.captures = pfx.replays = pfx.hidden = pfx.ncov = pfx.nsigf = 0;
""", """		pfx.runs = pfx.broken = pfx.captures = pfx.replays = pfx.hidden = pfx.ncov = pfx.nsigf = 0;
		if (sv.on >= 0) {
			sweet_drm_log("sweetgl: SV %u reads of a drawn surface known; covers without a fingerprint, by frames since it was drawn "
			    "(0 1 2 3 4-7 8+): texture %u %u %u %u %u %u, surface %u %u %u %u %u %u, other %u", sv.used, sv.n[1][0], sv.n[1][1],
			    sv.n[1][2], sv.n[1][3], sv.n[1][4], sv.n[1][5], sv.n[2][0], sv.n[2][1], sv.n[2][2], sv.n[2][3], sv.n[2][4],
			    sv.n[2][5], sv.n[0][0] + sv.n[0][1] + sv.n[0][2] + sv.n[0][3] + sv.n[0][4] + sv.n[0][5]);
			memset(sv.n, 0, sizeof(sv.n));
			sv.used = 0;
		}
"""),
])

# round 169: marks for the worker's test build (SGL_DEFS=-DSGL_MEMLAT): what a draw's time goes to, by step, and how often each line
# asks Mesa for its state ("sweetgl: WS", "sweetgl: WQ", every 10 s)
if os.environ.get('SGL_DEFS', '').find('SGL_MEMLAT') >= 0:
    s = open(os.path.join(out, 'eagl.c')).read()
    for q, args in (('glGetIntegerv', 'sweet_q_int'), ('glIsEnabled', 'sweet_q_enabled'), ('glGetVertexAttribiv', 'sweet_q_attribiv'),
                    ('glGetVertexAttribPointerv', 'sweet_q_attribptr'), ('glGetBooleanv', 'sweet_q_bool'),
                    ('glGetFramebufferAttachmentParameteriv', 'sweet_q_fbatt')):
        d = '#define %s %s\n' % (q, args)
        assert s.count(d) == 1, q
        s = s.replace(d, '#define %s(...) (ml_q[__LINE__]++, %s(__VA_ARGS__))\n' % (q, args))
    a = s.index('\n#define glGetIntegerv(')
    s = s[:a] + """
extern unsigned ml_q[20000];
#define glGetUniformiv(...) (ml_q[__LINE__]++, glGetUniformiv(__VA_ARGS__))
#define glGetUniformfv(...) (ml_q[__LINE__]++, glGetUniformfv(__VA_ARGS__))
#define glGetProgramiv(...) (ml_q[__LINE__]++, glGetProgramiv(__VA_ARGS__))
#define glGetTexLevelParameteriv(...) (ml_q[__LINE__]++, glGetTexLevelParameteriv(__VA_ARGS__))
#define glGetTexParameteriv(...) (ml_q[__LINE__]++, glGetTexParameteriv(__VA_ARGS__))
""" + s[a:]
    a = s.index('\nsgl_DrawElements(void *rctx'); b = s.index('\n}\n', a)
    f = s[a:b]
    steps = [('if (p0_skip(mode, count)) {', 0), ('cn_before(mode, count);', 1), ('bool fresh = draw_prep(mode, count);', 1), ('sgl_big_draw_check();', 1),
        ('if (bdz_hold(mode, type, indices, 0, count)) {', 0), ('if (cn_draw(mode, type, indices, 0, count)) {', 0),
        ('if (mk_draw(mode, type, indices, 0, count)) {', 0), ('pf_draw_note(type, indices, 0, count);', 1),
        ('bool as_set = sgl_auto_scissor(type, indices, 0, count);', 1), ('sgl_probe(mode, count, type, indices, 0);', 1),
        ('sgl_cover_note(mode, type, indices, 0, count);', 1), ('bool pf_on = pfx_pre(mode, type, indices, 0, count);', 1),
        ('bool dp_on = dp_pre(mode, type, indices, 0, count);', 1), ('bool pm_on = pfx_m_bind();', 1),
        ('int mm_how = mm_pre(mode, type, indices, 0, count);     /* round 160 */', 1), ('unsigned pc_on = pfx_c_bind(type, indices, 0, count);', 1),
        ('bool sh_on = sc_shrink(as_set, type, indices, 0, count, shs);', 1), ('fm_draw(mode, 0, count, type, indices, true);', 1),
        ('pfx_c_unbind(pc_on);', 1), ('mm_post(mm_how);', 1), ('pfx_m_unbind(pm_on);', 1), ('pd_note(type, indices, 0, count);', 1),
        ('dp_post(dp_on);', 1), ('pfx_post(pf_on);', 1), ('mk_done();', 1), ('sgl_auto_scissor_end(as_set);', 1)]
    names = []
    f = f.replace('SGL_CUR(rctx);', 'SGL_CUR(rctx);\n\tuint64_t ml_t = ml_ticks(); ml_draws++;', 1)
    for n, (at, plain) in enumerate(steps):
        assert f.count(at) == 1, at
        names.append(re.search(r'(\w+)\(', at.replace('if (', '')).group(1))
        if plain:
            f = f.replace(at, at + ' ML_MARK(%d);' % n)
        else:
            e = f.index('\n\t}\n', f.index(at)) + 4
            f = f[:e] + ' ML_MARK(%d);' % n + f[e:]
    s = s[:a] + f + s[b:]
    k = s.rindex('void\nsgl_DrawElements(void *rctx')
    s = s[:k] + """extern uint64_t ml_ticks(void), ml_st[32];
extern unsigned ml_draws;
extern const char *ml_names[32];
#define ML_MARK(i) do { uint64_t t = ml_ticks(); ml_st[i] += t - ml_t < 2600000 ? t - ml_t : 0; ml_t = t; } while (0)
const char *ml_names[32] = {%s};

""" % ', '.join('"%s"' % n for n in names) + s[k:]
    # the draw itself inside fm_draw
    s = s.replace('#define glGetIntegerv(', """extern uint64_t ml_ticks(void), ml_gl; extern unsigned ml_gln;
static uint64_t ml_gt;
extern uint64_t ml_mt;
#define ML_GL(call) (ml_gt = ml_mt = ml_ticks(), call, ml_gt = ml_ticks() - ml_gt, ml_gl += ml_gt < 2600000 ? ml_gt : 0, (void)ml_gln++)
#define glDrawElements(...) ML_GL(glDrawElements(__VA_ARGS__))
#define glDrawArrays(...) ML_GL(glDrawArrays(__VA_ARGS__))
#define glGetIntegerv(""", 1)
    open(os.path.join(out, 'eagl.c'), 'w').write(s)
