#!/usr/bin/env python3
"""Round 138: dispatch table that runs CoreAnimation's GL calls on a worker thread.

usage: gen-worker.py ios-dispatch.txt MESA_INCLUDE_DIR eagl.h dispatch.c OUT.c

Per slot of sgl_dispatch (gen-dispatch.py's dispatch.c):
  - no return value, plain arguments: queued, the caller goes on
  - arrays of known size (uniforms, names to delete): queued with a copy
  - draws, vertex pointers, glGen*, glFlush, ...: by hand in worker.h
  - everything else: queued, the caller waits for the result
worker.h has the queue."""
import re
import sys

layout, inc, eagl_h, dispatch, out = sys.argv[1:6]
hdr = open(inc + '/GL/gl.h').read() + open(inc + '/GL/glext.h').read()
protos = {}
for m in re.finditer(r'(?:GLAPI|GL_APICALL)\s+([\w\s\*]+?)\s*(?:GLAPIENTRY|APIENTRY|GL_APIENTRY)\s+(gl\w+)\s*\(([^)]*)\)', hdr):
    args = m.group(3).strip()
    protos.setdefault(m.group(2), (m.group(1).strip(),
                                   [] if args in ('', 'void') else [a.strip() for a in args.split(',')]))
# eagl.c's own functions as declared there
for m in re.finditer(r'^([\w ]+?[ *]+)sgl_([A-Z]\w+)\(void \*rctx(?:, )?([^)]*)\);', open(eagl_h).read(), re.M):
    args = ' '.join(m.group(3).split())
    protos['gl' + m.group(2)] = (m.group(1).strip(), [a.strip() for a in args.split(',')] if args else [])
slots = {int(l.split()[0]): l.split()[1] for l in open(layout) if l.strip()}
table_src = open(dispatch).read()
table_src = table_src[table_src.index('sgl_dispatch['):table_src.index('sgl_slot_names[')]
direct = re.findall(r'\(void \*\)(\w+),', table_src)

BY_HAND = {'glDrawArrays', 'glDrawElements', 'glVertexAttribPointerARB', 'glEnableVertexAttribArrayARB',
           'glDisableVertexAttribArrayARB', 'glBindBuffer', 'glDeleteBuffers', 'glBindVertexArray', 'glGenTextures',
           'glGenFramebuffersEXT', 'glTexImage2D', 'glGetError',
           # round 159: a frame's end does not wait
           'glFlush', 'glFenceSync', 'glDeleteSync', 'glClientWaitSync', 'glWaitSync', 'glGetSynciv', 'glIsSync'}
NOTHING = {'glLabelObjectEXT'}          # round 159: does nothing (worker.h), whether Mesa has it or not
# client pointers these keep are read at a later draw: such contexts draw synchronously
ODD = re.compile(r'gl(Vertex|Color|TexCoord|Normal|PointSize|Weight|MatrixIndex)Pointer|glVertexAttribIPointer|glVertexAttribDivisor')
# other draws: the real vertex pointers first
DRAWS = {'glDrawRangeElements', 'glDrawArraysInstanced', 'glDrawElementsInstanced'}
WAIT = {'glFinish', 'glFinishFenceAPPLE', 'glFinishObjectAPPLE'}


def split(p):
    m = re.match(r'(.*?)(\w+)$', p)
    return m.group(1).strip(), m.group(2)


def copied(name, params):
    """byte count of the call's one array, or None"""
    m = re.match(r'glUniform([1234])(f|i|ui)v$', name)
    if m:
        return 'value', '(size_t)count * %s * 4' % m.group(1)
    m = re.match(r'glUniformMatrix([234])(?:x([234]))?fv$', name)
    if m:
        return 'value', '(size_t)count * %s * %s * 4' % (m.group(1), m.group(2) or m.group(1))
    m = re.match(r'glVertexAttrib([1234])fv', name)
    if m:
        return 'v', '%s * 4' % m.group(1)
    if name in ('glDeleteTextures', 'glDeleteFramebuffersEXT', 'glDeleteRenderbuffersEXT'):
        return split(params[1])[1], '(size_t)n * 4'
    if name == 'glDiscardFramebufferEXT':
        return split(params[2])[1], '(size_t)n * 4'
    return None


body, table, stat = [], [], {'queued': 0, 'copied': 0, 'by hand': 0, 'waits': 0, 'unsupported': 0}
for i, fn in enumerate(direct):
    name = slots.get(i)
    if name in NOTHING:
        table.append('(void *)sgw_%s' % name[2:])
        stat['by hand'] += 1
        continue
    if fn.startswith('unsupported_'):
        table.append('(void *)0')               # filled from sgl_dispatch (they only log)
        stat['unsupported'] += 1
        continue
    if name in BY_HAND:
        table.append('(void *)sgw_%s' % name[2:])
        stat['by hand'] += 1
        continue
    assert name in protos, 'no prototype for ' + name      # it would run on the caller's thread
    ret, params = protos[name]
    sp = [split(p) for p in params]
    decl = ', '.join(['void *rctx'] + params)
    ftype = '%s (*)(%s)' % (ret, ', '.join(['void *'] + [t for t, _ in sp]))
    # by-value members: no const on the member itself, only behind pointers
    members = ' '.join('%s %s;' % (t, v) for t, v in sp)
    call = '((%s)sgl_dispatch[%d])(%s)' % (ftype, i, ', '.join(['c->rctx'] + ['c->' + v for _, v in sp]))
    sets = ' '.join('c->%s = %s;' % (v, v) for _, v in sp)
    ptr = any('*' in t for t, _ in sp)
    arr = copied(name, params)
    if ret == 'void' and arr and name not in WAIT:
        v, size = arr
        body.append('struct c_%d { void *rctx; %s };\nstatic void x_%d(void *p) { struct c_%d *c = p; %s; }' % (i, members, i, i, call))
        neg = 'count' if 'count' in size else 'n' if '(n ' in size or ')n ' in size else '0'
        body.append('static void m_%d(%s) { size_t sz = %s < 0 || %s == NULL ? 0 : %s; if (sz > SGW_COPY_MAX) sz = 0; '
                    'struct c_%d *c = sgw_put(x_%d, sizeof(*c) + 16 + sz); c->rctx = rctx; %s '
                    'if (sz) { void *d = (void *)(((uintptr_t)(c + 1) + 15) & ~(uintptr_t)15); memcpy(d, %s, sz); c->%s = d; } '
                    'sgw_end(); }' % (i, decl, neg, v, size, i, i, sets, v, v))
        stat['copied'] += 1
    elif ret == 'void' and not ptr and name not in WAIT and not ODD.match(name) and name not in DRAWS:
        body.append('struct c_%d { void *rctx; %s };\nstatic void x_%d(void *p) { struct c_%d *c = p; %s; }' % (i, members, i, i, call))
        body.append('static void m_%d(%s) { struct c_%d *c = sgw_put(x_%d, sizeof(*c)); c->rctx = rctx; %s sgw_end(); }' % (i, decl, i, i, sets))
        stat['queued'] += 1
    else:
        pre = 'sgw_odd(rctx); ' if ODD.match(name) else 'sgw_real_arrays(rctx); ' if name in DRAWS else ''
        r = '' if ret == 'void' else ' %s r;' % ret
        body.append('struct c_%d { void *rctx; %s%s };\nstatic void x_%d(void *p) { struct c_%d *c = *(void **)p; %s%s; }' %
                    (i, members, r, i, i, '' if ret == 'void' else 'c->r = ', call))
        body.append('static %s m_%d(%s) { %sstruct c_%d s, *c = &s; c->rctx = rctx; %s sgw_wait_call(%d, x_%d, c);%s }' %
                    (ret, i, decl, pre, i, sets, i, i, '' if ret == 'void' else ' return s.r;'))
        stat['waits'] += 1
    table.append('(void *)m_%d' % i)

need = {n: i for i, n in slots.items() if n in BY_HAND}
missing = [n for n in BY_HAND if n not in need or direct[need[n]].startswith('unsupported_')]
assert not missing, missing
with open(out, 'w') as f:
    f.write('/* generated by gen-worker.py */\n#include "eagl.h"\n')
    f.write(''.join('#define SLOT_%s %d\n' % (n[2:], i) for n, i in sorted(need.items())))
    f.write('#include "worker.h"\n\n' + '\n'.join(body))
    f.write('\n\nstatic void *const sgw_table[SGL_SLOTS] = {\n' + ''.join('\t%s,\n' % t for t in table) + '};\n')
    f.write('\nvoid\nsgw_fill(void **disp)\n{\n\tfor (int i = 0; i < SGL_SLOTS; i++) {\n'
            '\t\tdisp[i] = sgw_on() && sgw_table[i] != NULL ? sgw_table[i] : sgl_dispatch[i];\n\t}\n}\n')
print('worker: ' + ', '.join('%d %s' % (v, k) for k, v in stat.items()), file=sys.stderr)
