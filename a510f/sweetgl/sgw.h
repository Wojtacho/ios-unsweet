/* Round 138: GL worker thread (worker.h, gen-worker.py) as eagl.c sees it. */
#ifndef SGW_H
#define SGW_H

#include <stdbool.h>

bool sgw_on(void);                              /* SWEETGL_WORKER=0: off */
void sgw_fill(void **disp);                     /* the GLI dispatch table CA gets */
void sgw_call(void (*fn)(void *), void *arg);   /* on the worker, after everything queued; waits */
void sgw_ctx_gone(void *rctx);

#endif
