/* The persistent boot volume already contains init; no second RAM disk is required. */
#include "mini.h"
int main(int argc, char **argv, char **envp)
{
	char *args[] = { "/sbin/init", NULL };
	int fd = open("/dev/console", O_RDWR, 0);
	(void)argc; (void)argv;
	dup2(fd, 0); dup2(fd, 1); dup2(fd, 2);
	if (fd > 2) close(fd);
	execve(args[0], args, envp);
	printf("persistent stage0: init did not start: %s\n", strerror(errno));
	reboot(0x08);
	return 1;
}
