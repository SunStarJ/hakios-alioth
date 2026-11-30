/*
 * USB host mode (OTG) for the Redmi K40 -- a keyboard and a mouse through a USB-C adapter or hub. (2026-12-01)
 *
 *   otg=1   a look, reading only: the PM8150B's Type-C port (peripheral 0x15), its OTG boost (DCDC, 0x11) and its
 *           USB input (0x13) through the PMIC arbiter -- which channels they are, and whether this system may write
 *           through them -- and the USB controller's xHCI capability registers and Qualcomm wrapper. Said at the
 *           start, then again on every change (polled every 250 ms), and what changed once more at the run's end
 *           (hakios_otg_quiesce()). Nothing is written: safe with the loader's own link (no usb= needed), with a
 *           cable or an adapter plugged in and out during the run. otg_xhci=0 leaves the xHCI registers unread.
 *   otg=2.. not there yet: they act as otg=1.
 *
 * What the look is for (work/research/otg-plan-1130.md, step 1): how the firmware leaves the port's mode (sink only?
 * dual role?), what an adapter shows (attached, this phone the source, Rd seen), whether the DCDC and Type-C channels
 * are this system's (0) to write, whether the firmware on the loader's core turns the 5 V on by itself when a device
 * is plugged in, and the xHCI's parameters (ports, slots, scratchpads, context size, which port is USB 2).
 *
 * Register facts: Linux drivers/usb/typec/tcpm/qcom/qcom_pmic_typec_port.c and drivers/regulator/qcom_usb_vbus-
 * regulator.c, the vendor kernel's smb5-reg.h; the arbiter as hakios.torch.c reads it; the controller's addresses and
 * its readability check as hakios.usb.c has them; the xHCI capability layout from the xHCI 1.2 specification.
 */
#include <stdarg.h>
#include <kern/clock.h>
#include <kern/thread.h>
#include <libkern/libkern.h>
#include <mach/mach_types.h>
#include <machine/machine_routines.h>
#include <pexpert/pexpert.h>
#include <sys/hakios.input.h>
#include <sys/systm.h>

extern vm_offset_t ml_io_map(vm_offset_t phys_addr, vm_size_t size);
extern kern_return_t thread_terminate(thread_t thread);
extern void loader_log_putc(char c);
extern void thread_set_thread_name(thread_t thread, const char *name);

void hakios_otg_init(void);
void hakios_otg_quiesce(void);

static uint32_t level, xhci_wanted = 1;
static volatile bool leaving;
static uint64_t polls, changes, failures;

/* every line into the loader's log as well, and to the console while it may be written (not at the run's end) */
static void say(const char *format, ...) __printflike(1, 2);

static void
say(const char *format, ...)
{
	char line[400];
	va_list list;

	va_start(list, format);
	vsnprintf(line, sizeof(line), format, list);
	va_end(list);
	for (const char *c = line; *c != 0; c++) {
		loader_log_putc(*c);
	}
	if (!leaving && ml_get_interrupts_enabled()) {
		printf("%s", line);
	}
}

/*
 * The changes are kept as well, with the seconds since boot, and said again at the run's end: a long run's log keeps
 * its beginning and its end, and a plug-in minutes into the run falls in between.
 */
#define NOTES                   64
static char notes[NOTES][300];
static unsigned noted;

static void note(const char *format, ...) __printflike(1, 2);

static void
note(const char *format, ...)
{
	char *slot = notes[noted++ % NOTES];
	uint64_t ns;
	va_list list;
	int n;

	absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
	n = snprintf(slot, sizeof(notes[0]), "%llu.%03llu s: ", ns / NSEC_PER_SEC, ns / NSEC_PER_MSEC % 1000);
	va_start(list, format);
	vsnprintf(slot + n, sizeof(notes[0]) - (size_t)n, format, list);
	va_end(list);
	say("otg: %s\n", slot);
}

static inline uint32_t
rd(vm_offset_t address)
{
	uint32_t value = *(volatile uint32_t *)address;

	__asm__ volatile ("dmb oshld" ::: "memory");
	return value;
}

static inline void
wr(vm_offset_t address, uint32_t value)
{
	*(volatile uint32_t *)address = value;
	__asm__ volatile ("dsb osh" ::: "memory");
}

/* ---- the PMIC arbiter (version 5), reading only ---------------------------------------------------------------- */

#define ARB_CORE_PHYS           0x0c440000UL    /* the version, and which peripheral each channel is */
#define ARB_CORE_SIZE           0x1100UL
#define ARB_CNFG_PHYS           0x0c40a000UL    /* which system may write through each channel */
#define ARB_CNFG_SIZE           0x1000UL
#define ARB_OBSERVER_PHYS       0x0e600000UL    /* reads: 0x80 per channel for our system (the first) */
#define ARB_OBSERVER_SIZE       0x10000UL
#define ARB_SYSTEM              0               /* who we are to the arbiter: the device tree's "qcom,ee" */

#define ARB_VERSION             0x000
#define ARB_VERSION_5           0x50000000u
#define ARB_VERSION_7           0x70000000u
#define ARB_FEATURES            0x004
#define ARB_CHANNEL(n)          (0x900 + 4 * (n))       /* [19:8] slave and peripheral */
#define ARB_OWNER(n)            (0x700 + 4 * (n))       /* [2:0] the system that may write through channel n */
#define ARB_MAX_CHANNELS        512

#define CHANNEL_COMMAND         0x00
#define CHANNEL_STATUS          0x08
#define OBSERVER_DATA0          0x18
#define OBSERVER_DATA1          0x1c
#define STATUS_DONE             0x1
#define STATUS_FAILURE          0x2
#define STATUS_DENIED           0x4
#define STATUS_DROPPED          0x8
#define COMMAND_READ            (1u << 27)      /* "extended register read long"; [11:4] register, [2:0] bytes - 1 */
#define TRANSFER_TIMEOUT_US     2000
#define DROPPED                 "the transfer was dropped"

struct peripheral {
	const char *    name;
	uint16_t        id;             /* slave << 8 | peripheral */
	uint16_t        channel;
	uint8_t         owner;
	bool            found, writable;
};
static struct peripheral dcdc = { .name = "SMB5 DCDC (the OTG boost)", .id = 0x211 };
static struct peripheral usbin = { .name = "SMB5 USBIN (the USB input)", .id = 0x213 };
static struct peripheral typec = { .name = "SMB5 Type-C port", .id = 0x215 };
static struct peripheral pdphy = { .name = "PD PHY", .id = 0x217 };
static struct peripheral *const peripherals[] = { &dcdc, &usbin, &typec, &pdphy };

static vm_offset_t arb_core, arb_cnfg, arb_observer;

/* (one transfer at a time with the buttons' and the battery's drivers; at the run's end the others are stopped) */
static void
lock(void)
{
	if (!leaving) {
		hakios_spmi_lock();
	}
}

static void
unlock(void)
{
	if (!leaving) {
		hakios_spmi_unlock();
	}
}

static const char *
wait_done(vm_offset_t channel)
{
	uint64_t start = mach_absolute_time(), interval;
	uint32_t status;

	nanoseconds_to_absolutetime(TRANSFER_TIMEOUT_US * (uint64_t)NSEC_PER_USEC, &interval);
	do {
		status = rd(channel + CHANNEL_STATUS);
	} while (!(status & STATUS_DONE) && mach_absolute_time() - start < interval);
	return !(status & STATUS_DONE) ? "no answer from the arbiter" : (status & STATUS_DENIED) ? "the arbiter refuses" :
	       (status & STATUS_FAILURE) ? "the transfer failed" : (status & STATUS_DROPPED) ? DROPPED : NULL;
}

static const char *
spmi_read_once(const struct peripheral *p, uint8_t reg, uint8_t *bytes, uint32_t count)
{
	vm_offset_t channel = arb_observer + 0x10000UL * ARB_SYSTEM + 0x80UL * p->channel;
	const char *problem;
	uint32_t data[2];

	if (!p->found) {
		return "no channel";
	}
	lock();
	wr(channel + CHANNEL_COMMAND, COMMAND_READ | (uint32_t)reg << 4 | (count - 1));
	problem = wait_done(channel);
	data[0] = rd(channel + OBSERVER_DATA0);
	data[1] = count > 4 ? rd(channel + OBSERVER_DATA1) : 0;
	unlock();
	if (problem != NULL) {
		return problem;
	}
	for (uint32_t i = 0; i < count; i++) {
		bytes[i] = (uint8_t)(data[i / 4] >> (8 * (i % 4)));
	}
	return NULL;
}

/* `count' (1 to 8) registers from `reg' on, a dropped transfer asked for again (twice at most); 0xff each if it fails */
static bool
spmi_read(const struct peripheral *p, uint8_t reg, uint8_t *bytes, uint32_t count)
{
	const char *problem = NULL;

	for (int tries = 0; tries < 3; tries++) {
		if ((problem = spmi_read_once(p, reg, bytes, count)) == NULL || strcmp(problem, DROPPED) != 0) {
			break;
		}
	}
	if (problem != NULL) {
		memset(bytes, 0xff, count);
		failures++;
		return false;
	}
	return true;
}

static void
find_channel(struct peripheral *p, uint32_t channels)
{
	for (uint32_t n = 0; n < channels; n++) {
		uint32_t map = rd(arb_core + ARB_CHANNEL(n)), owner;

		if (map == 0 || ((map >> 8) & 0xfff) != p->id) {
			continue;
		}
		owner = rd(arb_cnfg + ARB_OWNER(n)) & 7;
		say("otg: arbiter channel %u is the %s (%#x): written by system %u%s\n", n, p->name, map, owner,
		    owner == ARB_SYSTEM ? ", which is us" : " (NOT us: not ours to write)");
		if (!p->found || owner == ARB_SYSTEM) {
			p->found = true;
			p->channel = (uint16_t)n;
			p->owner = (uint8_t)owner;
			p->writable = owner == ARB_SYSTEM;
		}
	}
	if (!p->found) {
		say("otg: no channel of the arbiter is the %s (%#x)\n", p->name, p->id);
	}
}

/* ---- the USB controller: its power and clocks (GCC), the DWC3's globals, the wrapper and the xHCI --------------- */

#define GCC_BASE                0x00100000ull
#define GCC_USB30_PRIM_GDSCR    0xf004
#define GCC_USB30_PRIM_MASTER   0xf010
#define GCC_USB30_PRIM_SLEEP    0xf018
#define DWC3_BASE               0x0a600000ull   /* the xHCI at +0 (to 0x7fff), the DWC3's globals at +0xc100 */
#define DWC3_GCTL               0xc110
#define DWC3_GSTS               0xc118
#define DWC3_GSNPSID            0xc120
#define DWC3_GUSB2PHYCFG0       0xc200
#define DWC3_GUSB3PIPECTL0      0xc2c0
#define QSCRATCH_GENERAL_CFG    0xf8808         /* [0] PIPE_UTMI_CLK_SEL, [3] PIPE3_PHYSTATUS_SW, [8] PIPE_UTMI_CLK_DIS */
#define QSCRATCH_HS_PHY_CTRL    0xf8810         /* [20] UTMI_OTG_VBUS_VALID, [28] SW_SESSVLD_SEL: the VBUS override */
#define QSCRATCH_SS_PHY_CTRL    0xf8830         /* [24] LANE0_PWR_PRESENT */
#define XHCI_SIZE               0x8000

static vm_offset_t gcc, dwc;

/* Readable only with its power and the master/sleep clocks on (else an external abort): checked before each look. */
static bool
dwc_readable(void)
{
	return gcc != 0 && dwc != 0 && (rd(gcc + GCC_USB30_PRIM_GDSCR) & (1u << 31)) &&
	       !(rd(gcc + GCC_USB30_PRIM_MASTER) & (1u << 31)) && !(rd(gcc + GCC_USB30_PRIM_SLEEP) & (1u << 31));
}

static const char *
port_role(uint32_t gctl)
{
	switch ((gctl >> 12) & 3) {
	case 1: return "host";
	case 2: return "device";
	case 3: return "OTG";
	default: return "?";
	}
}

static void
look_xhci(void)
{
	uint32_t cap = rd(dwc + 0x00), hcs1 = rd(dwc + 0x04), hcs2 = rd(dwc + 0x08), hcs3 = rd(dwc + 0x0c);
	uint32_t hcc1 = rd(dwc + 0x10), dboff = rd(dwc + 0x14), rtsoff = rd(dwc + 0x18), hcc2 = rd(dwc + 0x1c);
	uint32_t scratchpads = ((hcs2 >> 21) & 0x1f) << 5 | ((hcs2 >> 27) & 0x1f);
	uint32_t at;

	if (cap == 0 || cap == 0xffffffffu) {
		say("otg: xHCI: the capability registers read %#x: not answering in this role\n", cap);
		return;
	}
	say("otg: xHCI: CAPLENGTH %#x, version %x.%02x; HCSPARAMS1 %#x (slots %u, interrupters %u, ports %u); "
	    "HCSPARAMS2 %#x (IST %u, ERST max 2^%u, scratchpads %u%s); HCSPARAMS3 %#x\n", cap & 0xff, cap >> 24, (cap >> 16) & 0xff,
	    hcs1, hcs1 & 0xff, (hcs1 >> 8) & 0x7ff, hcs1 >> 24, hcs2, hcs2 & 0xf, (hcs2 >> 4) & 0xf, scratchpads,
	    hcs2 & (1u << 26) ? ", kept across a save/restore" : "", hcs3);
	say("otg: xHCI: HCCPARAMS1 %#x (64-bit %u, %u-byte contexts, port power control %u, extended capabilities at %#x); "
	    "DBOFF %#x, RTSOFF %#x, HCCPARAMS2 %#x\n", hcc1, hcc1 & 1, hcc1 & (1u << 2) ? 64 : 32, (hcc1 >> 3) & 1,
	    (hcc1 >> 16) << 2, dboff, rtsoff, hcc2);
	at = (hcc1 >> 16) << 2;
	for (int i = 0; i < 16 && at != 0 && at + 12 <= XHCI_SIZE; i++) {
		uint32_t v = rd(dwc + at), next = (v >> 8) & 0xff;

		switch (v & 0xff) {
		case 1:
			say("otg: xHCI: at %#x: legacy support %#x (firmware owns it %u, the OS %u), control %#x\n", at, v,
			    (v >> 16) & 1, (v >> 24) & 1, rd(dwc + at + 4));
			break;
		case 2: {
			uint32_t name = rd(dwc + at + 4), ports = rd(dwc + at + 8);

			say("otg: xHCI: at %#x: supported protocol \"%c%c%c%c\" %x.%02x on ports %u to %u (%#x)\n", at,
			    (char)(name & 0xff), (char)((name >> 8) & 0xff), (char)((name >> 16) & 0xff), (char)(name >> 24), v >> 24,
			    (v >> 16) & 0xff, ports & 0xff, (ports & 0xff) + ((ports >> 8) & 0xff) - 1, ports);
			break;
		}
		default:
			say("otg: xHCI: at %#x: capability %u (%#x)\n", at, v & 0xff, v);
			break;
		}
		if (next == 0) {
			break;
		}
		at += next << 2;
	}
}

/* ---- what is read every time ------------------------------------------------------------------------------------- */

struct state {
	uint8_t         tc[8];          /* Type-C 0x06..0x0d: SNK_STATUS, SNK_DEBUG_ACC, SRC_STATUS, SM (0x09), SM (0x0a),
	                                 * MISC_STATUS, (0x0c), LEGACY_CABLE_STATUS */
	uint8_t         tc_cfg[3];      /* Type-C 0x44..0x46: MODE_CFG, (0x45), VCONN_CONTROL */
	uint8_t         tc_rt;          /* Type-C 0x10: INT_RT_STS */
	uint8_t         otg_rt;         /* DCDC 0x10: INT_RT_STS (otg-fail, oc-disable-sw, oc-hiccup, ... switcher-power-ok) */
	uint8_t         otg_cmd;        /* DCDC 0x40: CMD_OTG, [0] the boost on */
	uint8_t         otg_cfg[5];     /* DCDC 0x52..0x56: OTG_CURRENT_LIMIT_CFG, OTG_CFG, (0x54), (0x55), OTG_FAULT_CONDITION_CFG */
	uint8_t         path;           /* DCDC 0x0b: POWER_PATH_STATUS (said, not compared: it follows the charging) */
	uint8_t         in_rt;          /* USBIN 0x10: INT_RT_STS, [4] VBUS from outside */
	uint8_t         apsd[2];        /* USBIN 0x07..0x08: APSD_STATUS, APSD_RESULT_STATUS */
	bool            dwc_ok;
	uint32_t        gctl, gsts, hs_phy, general_cfg, ss_phy;
};

static void
read_state(struct state *s)
{
	memset(s, 0xff, sizeof(*s));
	(void)spmi_read(&typec, 0x06, s->tc, 8);
	(void)spmi_read(&typec, 0x44, s->tc_cfg, 3);
	(void)spmi_read(&typec, 0x10, &s->tc_rt, 1);
	(void)spmi_read(&dcdc, 0x10, &s->otg_rt, 1);
	(void)spmi_read(&dcdc, 0x40, &s->otg_cmd, 1);
	(void)spmi_read(&dcdc, 0x52, s->otg_cfg, 5);
	(void)spmi_read(&dcdc, 0x0b, &s->path, 1);
	(void)spmi_read(&usbin, 0x10, &s->in_rt, 1);
	(void)spmi_read(&usbin, 0x07, s->apsd, 2);
	s->dwc_ok = dwc_readable();
	if (s->dwc_ok) {
		s->gctl = rd(dwc + DWC3_GCTL);
		s->gsts = rd(dwc + DWC3_GSTS);
		s->hs_phy = rd(dwc + QSCRATCH_HS_PHY_CTRL);
		s->general_cfg = rd(dwc + QSCRATCH_GENERAL_CFG);
		s->ss_phy = rd(dwc + QSCRATCH_SS_PHY_CTRL);
	} else {
		s->gctl = s->gsts = s->hs_phy = s->general_cfg = s->ss_phy = 0;
	}
}

static const char *
mode_name(uint8_t cfg)
{
	return cfg == 0xff ? "unread" : (cfg & 0x01) ? "Type-C off" : (cfg & 0x02) ? "sink only" : (cfg & 0x04) ? "source only" :
	       (cfg & 0x10) ? "dual role, try sink" : (cfg & 0x08) ? "dual role, try source" : "dual role";
}

static const char *
partner(uint8_t src)
{
	return src == 0xff ? "unread" : (src & 0x08) ? "Rd on one CC: a device (an OTG adapter or a hub)" :
	       (src & 0x04) ? "Rd and Ra: a device through a powered cable" : (src & 0x02) ? "Ra only: a cable without a device" :
	       (src & 0x01) ? "Ra on both: an audio adapter" : (src & 0x10) ? "a debug accessory" : "nothing";
}

static const char *
charger_kind(uint8_t result)
{
	return result == 0xff ? "unread" : (result & 0x01) ? "a computer (SDP)" : (result & 0x04) ? "a charging port (CDP)" :
	       (result & 0x08) ? "a charger (DCP)" : (result & 0x20) || (result & 0x40) ? "a Quick Charge charger" :
	       (result & 0x10) ? "floating data lines" : (result & 0x02) ? "a proprietary charger" : "none";
}

static void
say_typec(const char *when, const struct state *s, bool as_note)
{
	char line[300];
	uint8_t misc = s->tc[5], sm = s->tc[4];

	snprintf(line, sizeof(line), "%sType-C: %s (machine %#04x); CC %s%s; this phone the %s; partner: %s; as a sink: Rp %#04x; "
	    "VBUS %s%s%s; mode %#04x (%s), VCONN %#04x, legacy %#04x, interrupts %#04x", when,
	    s->tc[3] == 0xff ? "unread" : (s->tc[3] & 0x20) ? "ATTACHED" : "detached", s->tc[3],
	    misc & 0x01 ? "attached" : "open", misc & 0x01 ? (misc & 0x02 ? " (CC2)" : " (CC1)") : "",
	    misc & 0x40 ? "SOURCE" : "sink", partner(s->tc[2]), s->tc[0],
	    sm & 0x20 ? "at 5 V" : sm & 0x40 ? "at 0 V" : "between", misc & 0x20 ? ", detected" : "", misc & 0x10 ? ", ERROR" : "",
	    s->tc_cfg[0], mode_name(s->tc_cfg[0]), s->tc_cfg[2], s->tc[7], s->tc_rt);
	if (as_note) {
		note("%s", line);
	} else {
		say("otg: %s\n", line);
	}
}

static void
say_boost(const char *when, const struct state *s, bool as_note)
{
	char line[300];
	uint8_t limit = s->otg_cfg[0] & 7;

	snprintf(line, sizeof(line), "%sOTG boost: CMD_OTG %#04x (%s); limit %#04x (%u mA); OTG_CFG %#04x (VBUS switched by %s); "
	    "fault cfg %#04x; status %#04x%s%s%s%s; power path %#04x", when, s->otg_cmd,
	    s->otg_cmd == 0xff ? "unread" : (s->otg_cmd & 1) ? "5 V ON" : "off", s->otg_cfg[0], limit <= 5 ? 500u + 500u * limit : 0u,
	    s->otg_cfg[1], s->otg_cfg[1] == 0xff ? "?" : (s->otg_cfg[1] & 0x02) ? "the hardware (Type-C)" : "software (CMD_OTG)",
	    s->otg_cfg[4], s->otg_rt, s->otg_rt != 0xff && (s->otg_rt & 0x01) ? ", OTG FAIL" : "",
	    s->otg_rt != 0xff && (s->otg_rt & 0x02) ? ", over-current (switched off)" : "",
	    s->otg_rt != 0xff && (s->otg_rt & 0x04) ? ", over-current (hiccup)" : "",
	    s->otg_rt != 0xff && (s->otg_rt & 0x80) ? ", switcher power ok" : "", s->path);
	if (as_note) {
		note("%s", line);
	} else {
		say("otg: %s\n", line);
	}
}

static void
say_input(const char *when, const struct state *s, bool as_note)
{
	char line[300];

	snprintf(line, sizeof(line), "%sUSB input: status %#04x (VBUS from outside %s); detection %#04x, result %#04x (%s)", when,
	    s->in_rt, s->in_rt == 0xff ? "?" : (s->in_rt & 0x10) ? "YES" : "no", s->apsd[0], s->apsd[1], charger_kind(s->apsd[1]));
	if (as_note) {
		note("%s", line);
	} else {
		say("otg: %s\n", line);
	}
}

static void
say_controller(const char *when, const struct state *s, bool as_note)
{
	char line[300];

	if (!s->dwc_ok) {
		snprintf(line, sizeof(line), "%scontroller: its power or clocks are off: not read", when);
	} else {
		snprintf(line, sizeof(line), "%scontroller: GCTL %#x (port role %s), GSTS %#x (mode %s); wrapper: GENERAL_CFG %#x, "
		    "HS_PHY_CTRL %#x (VBUS override %s), SS_PHY_CTRL %#x", when, s->gctl, port_role(s->gctl), s->gsts,
		    s->gsts & 1 ? "host" : "device", s->general_cfg, s->hs_phy,
		    (s->hs_phy & ((1u << 20) | (1u << 28))) == ((1u << 20) | (1u << 28)) ? "on" : "off", s->ss_phy);
	}
	if (as_note) {
		note("%s", line);
	} else {
		say("otg: %s\n", line);
	}
}

#define MAX_SAID_CHANGES        400     /* then counted only, with a line every 100 */

static void
compare(const struct state *was, const struct state *now)
{
	bool tc = memcmp(was->tc, now->tc, sizeof(now->tc)) != 0 || memcmp(was->tc_cfg, now->tc_cfg, sizeof(now->tc_cfg)) != 0 ||
	    was->tc_rt != now->tc_rt;
	bool boost = was->otg_rt != now->otg_rt || was->otg_cmd != now->otg_cmd ||
	    memcmp(was->otg_cfg, now->otg_cfg, sizeof(now->otg_cfg)) != 0;
	bool input = was->in_rt != now->in_rt || memcmp(was->apsd, now->apsd, sizeof(now->apsd)) != 0;
	bool controller = was->dwc_ok != now->dwc_ok || was->gctl != now->gctl || was->hs_phy != now->hs_phy ||
	    was->general_cfg != now->general_cfg || was->ss_phy != now->ss_phy || (was->gsts & 1) != (now->gsts & 1);

	if (!tc && !boost && !input && !controller) {
		return;
	}
	changes++;
	if (changes > MAX_SAID_CHANGES) {
		if (changes % 100 == 0) {
			say("otg: %llu changes so far (no longer said one by one)\n", (unsigned long long)changes);
		}
		return;
	}
	if (tc) {
		say_typec("", now, true);
	}
	if (boost) {
		say_boost("", now, true);
	}
	if (input) {
		say_input("", now, true);
	}
	if (controller) {
		say_controller("", now, true);
	}
}

/* ---- the start ----------------------------------------------------------------------------------------------------- */

static bool pmic_ok;

static void
otg_thread(__unused void *parameter, __unused wait_result_t result)
{
	struct state was, now;
	uint32_t version, channels;
	uint8_t id[2];

	say("otg: level %u: a look, reading only: the Type-C port, the OTG boost, the USB input and the controller, every 250 ms\n",
	    level);
	arb_core = ml_io_map(ARB_CORE_PHYS, ARB_CORE_SIZE);
	arb_cnfg = ml_io_map(ARB_CNFG_PHYS, ARB_CNFG_SIZE);
	arb_observer = ml_io_map(ARB_OBSERVER_PHYS, ARB_OBSERVER_SIZE);
	gcc = ml_io_map(GCC_BASE, 0x10000 + 0xf000);
	dwc = ml_io_map(DWC3_BASE, 0x100000);
	if (arb_core == 0 || arb_cnfg == 0 || arb_observer == 0) {
		say("otg: the PMIC arbiter could not be mapped: nothing done\n");
		goto out;
	}
	version = rd(arb_core + ARB_VERSION);
	channels = rd(arb_core + ARB_FEATURES) & 0x7ff;
	if (version < ARB_VERSION_5 || version >= ARB_VERSION_7) {
		say("otg: PMIC arbiter version %#x, not 5: nothing done\n", version);
		goto out;
	}
	if (channels == 0 || channels > ARB_MAX_CHANNELS) {
		channels = ARB_MAX_CHANNELS;
	}
	for (size_t i = 0; i < sizeof(peripherals) / sizeof(peripherals[0]); i++) {
		find_channel(peripherals[i], channels);
		if (peripherals[i]->found && spmi_read(peripherals[i], 0x04, id, 2)) {
			say("otg: the %s says type %#04x, subtype %#04x\n", peripherals[i]->name, id[0], id[1]);
		}
	}
	pmic_ok = typec.found && dcdc.found && usbin.found;
	if (!pmic_ok) {
		say("otg: the Type-C port, the OTG boost or the USB input has no channel: the PMIC is not looked at again\n");
	}
	PE_parse_boot_argn("otg_xhci", &xhci_wanted, sizeof(xhci_wanted));
	if (!dwc_readable()) {
		say("otg: the controller's power or clocks are off: its registers are not read now\n");
	} else {
		say("otg: controller: DWC3 GSNPSID %#x, GUSB2PHYCFG %#x, GUSB3PIPECTL %#x\n", rd(dwc + DWC3_GSNPSID),
		    rd(dwc + DWC3_GUSB2PHYCFG0), rd(dwc + DWC3_GUSB3PIPECTL0));
		if (xhci_wanted) {
			look_xhci();
		} else {
			say("otg: xHCI registers not read (otg_xhci=0)\n");
		}
	}
	read_state(&was);
	say_typec("at the start: ", &was, true);
	say_boost("at the start: ", &was, true);
	say_input("at the start: ", &was, true);
	say_controller("at the start: ", &was, true);
	for (;;) {
		delay_for_interval(250, NSEC_PER_MSEC);
		read_state(&now);
		polls++;
		compare(&was, &now);
		was = now;
		if (polls % (4 * 300) == 0) {           /* every 5 minutes */
			say("otg: still looking: %llu looks, %llu changes, %llu reads failed\n", (unsigned long long)polls,
			    (unsigned long long)changes, (unsigned long long)failures);
		}
	}
out:
	thread_terminate(current_thread());
}

void
hakios_otg_init(void)
{
	thread_t thread;

	if (!PE_parse_boot_argn("otg", &level, sizeof(level)) || level == 0) {
		level = 0;
		return;
	}
	if (level > 1) {
		say("otg: otg=%u is not there yet: a look only, as otg=1\n", level);
		level = 1;
	}
	if (kernel_thread_start(otg_thread, NULL, &thread) == KERN_SUCCESS) {
		thread_set_thread_name(thread, "otg:otg_thread");
		thread_deallocate(thread);
	}
}

/* At the run's end (interrupts off, the other processors stopped): what changed, said again, and the port as it is now. */
void
hakios_otg_quiesce(void)
{
	struct state s;

	if (level == 0) {
		return;
	}
	leaving = true;
	say("otg: what this run saw (%llu looks, %llu changes, %llu reads failed; the last %u kept):\n", (unsigned long long)polls,
	    (unsigned long long)changes, (unsigned long long)failures, noted < NOTES ? noted : NOTES);
	for (unsigned i = noted > NOTES ? noted - NOTES : 0; i < noted; i++) {
		say("otg:   %s\n", notes[i % NOTES]);
	}
	if (pmic_ok) {
		read_state(&s);
		say_typec("at the run's end: ", &s, false);
		say_boost("at the run's end: ", &s, false);
		say_input("at the run's end: ", &s, false);
		say_controller("at the run's end: ", &s, false);
	}
}
