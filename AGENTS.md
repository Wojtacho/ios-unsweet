# Working on ios-sweet

- For the Samsung SM-A510F (branch `a510f`), read the newest sections at the end
  of `a510f/NOTES.md` before starting. The root `NOTES.md` covers the Redmi
  Note 10 Pro (sweet) port this one is based on.
- The user switches agents frequently. Add a dated section to `a510f/NOTES.md`
  after each milestone and before stopping. Record commits, CI run IDs, exact
  build/boot results and unfinished work. Distinguish observations from guesses.
- Commit completed changes. Use `gh` for GitHub Actions kernel builds and logs.
  Local single-file cross-compiles are useful before spending a CI run.
- SM-A510F (eMMC, no fastboot): `twrp-write/auto.py` writes test kernels to BOOT
  and test scripts to OTA over TWRP's adb; both are routine. The iOS root spans
  SYSTEM..USERDATA. RECOVERY holds an adb-only TWRP: leave it as it is. Never
  touch the bootloader, EFS, modem and other partitions listed as off limits in
  `a510f/NOTES.md`. Keep the backups intact, and confirm any other destructive
  step with the user before running it.
- Redmi Note 10 Pro (sweet) only: device bring-up uses temporary `fastboot boot`
  images. Preserve the Android
  installation and partition backups. The user approved (2026-10-15) using
  internal UFS for iOS and said Android may be deleted: the iOS root goes
  into the existing `userdata` partition (no GPT changes). Keep bootloaders,
  recovery, modem, persist and the backups intact, and confirm each
  destructive step with the user before running it.
- Keep device dumps, serial numbers and downloaded Apple artifacts out of git.
