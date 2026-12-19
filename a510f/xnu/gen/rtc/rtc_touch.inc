/*
 * A510F round 113: the real date and time from the S2MPU03's RTC (Samsung
 * drivers/rtc/rtc-sec.c, include/linux/mfd/samsung/rtc.h). The RTC is its
 * own I2C device on the PMIC bus, address 0x06 (RTC_I2C_ADDR = 0x0C >> 1),
 * read in the same form as the PMIC:
 *   0x00 CTRL (bit 0 BCD, bit 1 24-hour), 0x02 UPDATE, 0x04..0x0a SEC MIN
 *   HOUR WEEKDAY(one bit) DATE MONTH YEAR(2000 + n).
 * Writing UPDATE with RUDR (bit 0) latches the counters for reading, as
 * s2m_rtc_update(S2M_RTC_READ) does with the other bits of UPDATE cleared
 * (on the S2MPU03 bit 1 is WUDR = write the time, bit 4 AUDR = write the
 * alarm, bit 2 FREEZE: never set here). Android keeps the RTC in UTC, so
 * the value is taken as UTC. Read only: the RTC is never written. Used when
 * the fields are valid and the time is not before this kernel's build floor
 * (a510f_clock_floor); otherwise the build-time floor stays.
 * Boot-arg a510frtc=0: off.
 */
#define RTC_ADDR        0x06
#define RTC_REG_CTRL    0x00
#define RTC_REG_UPDATE  0x02
#define RTC_REG_SEC     0x04

static unsigned
rtc_bcd(uint8_t v, bool bcd)
{
	return bcd ? (unsigned)((v >> 4) * 10 + (v & 0x0f)) : v;
}

/* days since 1970-01-01 of a proleptic Gregorian date (Howard Hinnant's days_from_civil) */
static long
rtc_days(long y, unsigned m, unsigned d)
{
	y -= m <= 2;
	long era = (y >= 0 ? y : y - 399) / 400;
	unsigned yoe = (unsigned)(y - era * 400);
	unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
	unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
	return era * 146097 + (long)doe - 719468;
}

static void
a510f_rtc_calendar(void)
{
	int on = 1;
	PE_parse_boot_argn("a510frtc", &on, sizeof(on));
	if (!on) {
		printf("A510F RTC: off (a510frtc=0)\n");
		return;
	}
	uint8_t ctrl = 0xee, upd = 0xee, d[7];
	memset(d, 0xee, sizeof(d));
	bat_addr = RTC_ADDR;
	int e = pmic_read(RTC_REG_CTRL, &ctrl);
	if (!e) {
		e = pmic_read(RTC_REG_UPDATE, &upd);
	}
	if (!e) {
		e = pmic_write(RTC_REG_UPDATE, (uint8_t)((upd & ~0x17u) | 0x01u));
	}
	IOSleep(2);                                     /* Samsung: usleep 1 ms after the update write */
	for (int i = 0; i < 7 && !e; i++) {
		e = pmic_read((uint8_t)(RTC_REG_SEC + i), &d[i]);
	}
	bat_addr = PMIC_ADDR;
	printf("A510F RTC: read %d: ctrl 0x%02x update 0x%02x, sec..year %02x %02x %02x %02x %02x %02x %02x\n",
	    e, ctrl, upd, d[0], d[1], d[2], d[3], d[4], d[5], d[6]);
	if (e) {
		return;
	}
	bool bcd = (ctrl & 0x01) != 0, h24 = (ctrl & 0x02) != 0;
	unsigned sec = rtc_bcd(d[0] & 0x7f, bcd), min = rtc_bcd(d[1] & 0x7f, bcd);
	unsigned hour = rtc_bcd(d[2] & 0x1f, bcd), mday = rtc_bcd(d[4] & 0x3f, bcd);
	unsigned mon = rtc_bcd(d[5] & 0x1f, bcd), year = 2000 + rtc_bcd(d[6] & 0x7f, bcd);
	if (!h24) {                                     /* 12-hour: bit 6 PM (Samsung sets it from 12:00 either way) */
		hour = (hour % 12) + ((d[2] & 0x40) ? 12 : 0);
	}
	if (sec > 59 || min > 59 || hour > 23 || mday < 1 || mday > 31 || mon < 1 || mon > 12) {
		printf("A510F RTC: fields not valid, calendar kept\n");
		return;
	}
	long t = rtc_days(year, mon, mday) * 86400L + hour * 3600L + min * 60L + sec;
	clock_sec_t now = 0;
	clock_usec_t us = 0;
	clock_get_calendar_microtime(&now, &us);
	printf("A510F RTC: %04u-%02u-%02u %02u:%02u:%02u UTC (%s, %s) = %ld, calendar now %ld\n",
	    year, mon, mday, hour, min, sec, bcd ? "BCD" : "binary", h24 ? "24 h" : "12 h", t, (long)now);
	if (t < (long)now) {
		printf("A510F RTC: earlier than the calendar (build floor): kept\n");
		return;
	}
	clock_set_calendar_microtime((clock_sec_t)t, 0);
	printf("A510F RTC: calendar set to %ld\n", t);
}

