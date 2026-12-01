/* Prepared K40 system.apfs on flash: its cryptexes and app layout are already complete. */
static void
persistent_root(const char *dev)
{
	char device[128], path[160];
	const char *prepared;
	struct stat st;
	int ok;

	/* boot_arg() reuses its result buffer. Preserve root_apfs before querying another argument. */
	if (strlen(dev) >= sizeof(device)) {
		printf("persistent root: device name too long\n");
		reboot(RB_HALT);
		_exit(1);
	}
	strcpy(device, dev);
	prepared = boot_arg("root_prepared");
	if (prepared == NULL || strcmp(prepared, "1") != 0) {
		flash_root(device);
		return;
	}
	if (strcmp(device, "ufs_darwin") != 0) {
		printf("persistent root: only the installed darwin partition may be used\n");
		reboot(RB_HALT);
		_exit(1);
	}
	strcpy(path, "/dev/");
	strcpy(path + 5, device);
	ok = mount("apfs", "/flash", MNT_RDONLY, path) == 0;
	check(ok, "mount the prepared iOS system from flash read only");
	if (ok) {
		ok = stat("/flash/sbin/launchd.ios", &st) == 0 && (st.st_mode & 0111) != 0 &&
		    stat("/flash/System/Cryptexes/OS/System/Library/Caches/com.apple.dyld/dyld_shared_cache_arm64", &st) == 0;
		check(ok, "prepared system has launchd and the shared cache");
	}
	if (ok) {
		ok = (stat("/flash/private/preboot", &st) == 0 || synthetic_dir("/flash/private/preboot")) &&
		    (stat("/flash/redwood", &st) == 0 || synthetic_dir("/flash/redwood"));
		check(ok, "prepared root has mount points");
	}
	if (ok) {
		ok = sysctlbyname("kern.hakios_switch_root", NULL, NULL, "/flash private/preboot", 22) == 0;
		check(ok, "switch from the small boot image to the prepared system on flash");
	}
	if (ok) {
		chdir("/");
		ok = bind_dir("/private/preboot", "/redwood");
		check(ok, "boot programs available on /redwood after switching root");
	}
	if (!ok) {
		printf("persistent root: refused incomplete boot; no data restore attempted\n");
		reboot(RB_HALT);
		_exit(1);
	}
	base = "/redwood";
	/* This is the prepared image: Apple's original launchd is still /sbin/launchd.ios. */
	flash_root_mode = 0;
}
