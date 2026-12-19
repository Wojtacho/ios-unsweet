"""Regenerate a510f/xnu/patches/0147-a510f-rtc.patch from gen/rtc/rtc_touch.inc.

a510f_touch.c (from 0110 + 0135): bat_xfer() takes its I2C address from
bat_addr (PMIC_ADDR unless the RTC code switches it), the RTC code goes
before touch_thread(), and the touch thread reads the RTC once right after
it found a working PMIC read mode (it owns that bus); rtc_poll() in its
loop writes the RTC once NTP gave the time (round 114).
Run from anywhere: python3 a510f/xnu/gen/rtc/mk0147.py
"""
import os
import shutil
import subprocess
import tempfile

G = os.path.dirname(os.path.abspath(__file__))
P = os.path.normpath(os.path.join(G, '..', '..', 'patches'))
F = 'bsd/dev/a510f_touch.c'

T = tempfile.mkdtemp()
try:
    run = lambda *a: subprocess.run(a, cwd=T, check=True, capture_output=True, text=True).stdout
    run('git', 'init', '-q')
    for pn in ('0110-a510f-touchscreen.patch', '0135-a510f-wifi-sdio.patch'):
        run('git', 'apply', '--include=' + F, os.path.join(P, pn))
    run('git', 'add', '-A')
    run('git', '-c', 'user.name=x', '-c', 'user.email=x@x', 'commit', '-q', '-m', 'base')
    p = os.path.join(T, F)
    s = open(p, encoding='utf-8', newline='').read()

    def rep(a, b):
        global s
        assert s.count(a) == 1, (s.count(a), a[:70])
        s = s.replace(a, b)

    rep('#define PMIC_ADDR       0x66\n',
        '#define PMIC_ADDR       0x66\n'
        'static uint16_t bat_addr = PMIC_ADDR;   /* round 113: the RTC (0x06) shares the bus */\n')
    rep('((uint32_t)(PMIC_ADDR & 0x3fff) << 10) : ((uint32_t)(PMIC_ADDR & 0x7f) << 10), HS_ADDR);',
        '((uint32_t)(bat_addr & 0x3fff) << 10) : ((uint32_t)(bat_addr & 0x7f) << 10), HS_ADDR);')
    inc = open(os.path.join(G, 'rtc_touch.inc'), encoding='utf-8').read()
    rep('static void\ntouch_thread(__unused void *arg, __unused wait_result_t w)\n',
        inc + 'static void\ntouch_thread(__unused void *arg, __unused wait_result_t w)\n')
    rep('\tif (bat_ok) {\n\t\ta510f_cpu_raise();\n',
        '\tif (bat_ok) {\n\t\ta510f_rtc_calendar();\n\t\ta510f_cpu_raise();\n')
    rep('\t\tkeys_poll();\n\t\tvib_poll();\n',
        '\t\tkeys_poll();\n\t\tvib_poll();\n\t\trtc_poll();                     /* round 114: RTC write after NTP */\n')
    open(p, 'w', encoding='utf-8', newline='').write(s)
    diff = run('git', 'diff', '--no-color', '--', F)
finally:
    shutil.rmtree(T, ignore_errors=True)
assert diff.startswith('diff --git'), diff[:200]
out = os.path.join(P, '0147-a510f-rtc.patch')
open(out, 'w', encoding='utf-8', newline='\n').write(diff)
print('wrote', out, diff.count('\n'), 'lines')
