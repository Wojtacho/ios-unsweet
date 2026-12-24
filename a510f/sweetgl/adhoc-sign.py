#!/usr/bin/env python3
"""adhoc-sign.py LIB [IDENT]: replaces ld64.lld's ad-hoc signature by one laid out like `codesign -s -`
(code directory with both special slots, empty requirements, empty CMS blob), then checks it again."""
import hashlib, struct, sys

LC_SEGMENT_64, LC_CODE_SIGNATURE, PAGE = 0x19, 0x1d, 4096


def commands(d):
    o = 32
    for _ in range(struct.unpack_from('<I', d, 16)[0]):
        cmd, size = struct.unpack_from('<II', d, o)
        yield o, cmd
        o += size


def layout(d):
    sig = text = linkedit = None
    for o, cmd in commands(d):
        if cmd == LC_CODE_SIGNATURE:
            sig = o
        elif cmd == LC_SEGMENT_64:
            name = bytes(d[o + 8:o + 24]).rstrip(b'\0')
            text = o if name == b'__TEXT' else text
            linkedit = o if name == b'__LINKEDIT' else linkedit
    assert None not in (sig, text, linkedit), 'missing load command'
    return sig, text, linkedit


def sign(path, ident):
    d = bytearray(open(path, 'rb').read())
    assert struct.unpack_from('<I', d, 0)[0] == 0xfeedfacf, 'not a thin 64-bit Mach-O'
    sig, text, linkedit = layout(d)
    limit = struct.unpack_from('<I', d, sig + 8)[0]
    ncode, ident = (limit + PAGE - 1) // PAGE, ident.encode() + b'\0'
    reqs, cms = struct.pack('>III', 0xfade0c01, 12, 0), struct.pack('>II', 0xfade0b01, 8)
    hoff = 88 + len(ident) + 2 * 32
    cdlen = hoff + ncode * 32
    total = 12 + 3 * 8 + cdlen + len(reqs) + len(cms)
    room = (total + 15) & ~15
    # the load commands lie in page 0: they change before it is hashed
    fileoff, _ = struct.unpack_from('<QQ', d, linkedit + 40)
    size = limit + room - fileoff
    struct.pack_into('<I', d, sig + 12, room)
    struct.pack_into('<Q', d, linkedit + 48, size)
    struct.pack_into('<Q', d, linkedit + 32, (size + 16383) & ~16383)
    base, seglimit = struct.unpack_from('<QQ', d, text + 40)
    cd = struct.pack('>9I4B4IQ3Q', 0xfade0c02, cdlen, 0x20400, 2, hoff, 88, 2, ncode, limit, 32, 2, 0, 12,
                     0, 0, 0, 0, 0, base, seglimit, 0)
    assert len(cd) == 88
    cd += ident + hashlib.sha256(reqs).digest() + bytes(32)
    cd += b''.join(hashlib.sha256(d[k:min(k + PAGE, limit)]).digest() for k in range(0, limit, PAGE))
    assert len(cd) == cdlen
    at = 12 + 3 * 8
    blob = struct.pack('>III', 0xfade0cc0, total, 3) + struct.pack(
        '>6I', 0, at, 2, at + cdlen, 0x10000, at + cdlen + len(reqs)) + cd + reqs + cms
    del d[limit:]
    d += blob.ljust(room, b'\0')
    open(path, 'wb').write(d)


def check(path):
    d = open(path, 'rb').read()
    sig, _, linkedit = layout(d)
    at, size = struct.unpack_from('<II', d, sig + 8)
    fileoff, filesize = struct.unpack_from('<QQ', d, linkedit + 40)
    assert at + size == fileoff + filesize == len(d), 'the signature is not the end of the file'
    magic, _, count = struct.unpack_from('>III', d, at)
    assert magic == 0xfade0cc0
    slots = {k: at + o for k, o in (struct.unpack_from('>II', d, at + 12 + 8 * i) for i in range(count))}
    cd = slots[0]
    f = struct.unpack_from('>9I', d, cd)
    for k in range(f[7]):
        assert hashlib.sha256(d[k * PAGE:min((k + 1) * PAGE, f[8])]).digest() == d[cd + f[4] + 32 * k:cd + f[4] + 32 * k + 32], k
    reqs = d[slots[2]:slots[2] + struct.unpack_from('>I', d, slots[2] + 4)[0]]
    assert hashlib.sha256(reqs).digest() == d[cd + f[4] - 64:cd + f[4] - 32]
    print('signed: version %#x, flags %#x, %d pages, slots %s, every hash right' % (f[2], f[3], f[7], sorted(slots)))


if __name__ == '__main__':
    sign(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else 'sweetgl')
    check(sys.argv[1])
