/* Confirm a persistent boot after the system has stayed up for 45 seconds. */
#include "mini.h"
#define BLOCK 4096
#define STATE_BLOCK (2042368ULL + 2ULL * 24576ULL)
struct persistent_boot_state {
	char magic[8];
	uint64_t trying;
	uint32_t tries, flags;
	uint64_t good, boots, bad, sum;
};
_Static_assert(sizeof(struct persistent_boot_state) == 56, "loader boot state layout");
static uint64_t state_sum(const unsigned char *p)
{
	uint64_t h = 0xcbf29ce484222325ULL;
	for (int i = 0; i < 48; i++) { h ^= p[i]; h *= 0x100000001b3ULL; }
	return h;
}
int main(int argc, char **argv, char **envp)
{
	unsigned char block[BLOCK], back[BLOCK];
	struct persistent_boot_state state;
	int fd, claim = 1, release = 0, ok = 0;
	(void)argc; (void)argv; (void)envp;
	for (int i = 0; i < 45; i++) usleep(1000000);
	fd = open("/dev/rufs_darwin", O_RDWR, 0);
	if (fd < 0) return 1;
	if (sysctlbyname("kern.hakios.var_busy", NULL, NULL, &claim, sizeof(claim)) != 0) {
		close(fd); return 1;
	}
	if (pread(fd, block, BLOCK, STATE_BLOCK * BLOCK) == BLOCK) {
		memcpy(&state, block, sizeof(state));
		if (memcmp(state.magic, "HKSTATE1", 8) == 0 && state.trying != 0 && state.sum == state_sum(block)) {
			state.good = state.trying; state.tries = 0; state.bad = 0;
			state.sum = state_sum((const unsigned char *)&state);
			memcpy(block, &state, sizeof(state));
			ok = pwrite(fd, block, BLOCK, STATE_BLOCK * BLOCK) == BLOCK &&
			    pread(fd, back, BLOCK, STATE_BLOCK * BLOCK) == BLOCK && memcmp(block, back, BLOCK) == 0;
		}
	}
	(void)sysctlbyname("kern.hakios.var_busy", NULL, NULL, &release, sizeof(release));
	close(fd);
	printf("persistent boot: %s\n", ok ? "boot guard acknowledged" : "boot guard not changed");
	return ok ? 0 : 1;
}
