/*
 * bs-sandbox：把智能体（OpenCode 及其子进程）和流水线发起的编译换成另一个用户运行。
 *
 * 为什么不用 Landlock / 用户命名空间：树莓派内核没编进 Landlock（CONFIG_SECURITY_LANDLOCK 未设置，
 * landlock_create_ruleset 返回 ENOSYS），活动 LSM 只有 capability；容器没有 CAP_SYS_ADMIN，
 * Docker 默认 seccomp 下 unshare(CLONE_NEWUSER) 返回 EPERM；TeX Live 2026 的 openin_any 已是空操作。
 * 剩下内核一定会执行的隔离就是 uid：服务是 uid 1000，凭据目录（0700）、签名密钥和数据库（0600）
 * 只有它能读；智能体换成 uid 1001 后读不到这些文件，也读不到服务进程的 /proc/<pid>/environ、mem。
 *
 * 用法：bs-sandbox 命令 [参数...]
 *   以 root 属主 + setuid 位安装（mode 4750，属组 = 服务的组）。隔离用户与服务同组，也能执行它，
 *   但会被第 1 步拒绝；而且它的进程树已设 no_new_privs，setuid 位根本不生效（实测返回 126）。
 *   1. 只接受真实 uid == BS_SERVICE_UID 的调用者，其余一律拒绝；
 *   2. 附加组清空为 {BS_AGENT_GID}，gid/uid 全部（real/effective/saved）换成 BS_AGENT_GID/BS_AGENT_UID，
 *      并确认再也换不回 root；
 *   3. 设置 no_new_privs：之后这个进程树里任何 setuid 程序（包括 bs-sandbox 自己、su、mount）都不再提权；
 *   4. umask 002（与服务同组，服务能清理智能体建的文件），然后 execvp 目标命令。环境变量原样传下去
 *      （由调用方过滤；glibc 对 setuid 程序会自动去掉 LD_* 等危险变量）。
 * 没有 fork、没有常驻的 root 进程；任何一步失败都退出（返回 126），绝不在半降权状态下运行目标。
 *
 * 编译：cc -O2 -Wall -static -o bs-sandbox bs_sandbox.c（uid/gid 可用 -DBS_AGENT_UID=... 覆盖）
 */
#define _GNU_SOURCE
#include <errno.h>
#include <grp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#ifndef BS_SERVICE_UID
#define BS_SERVICE_UID 1000
#endif
#ifndef BS_AGENT_UID
#define BS_AGENT_UID 1001
#endif
#ifndef BS_AGENT_GID
#define BS_AGENT_GID 1000
#endif

static void die(const char *what) {
    fprintf(stderr, "bs-sandbox: %s: %s\n", what, strerror(errno));
    _exit(126);
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "用法：bs-sandbox 命令 [参数...]\n");
        return 126;
    }
    if (getuid() != (uid_t)BS_SERVICE_UID) {
        fprintf(stderr, "bs-sandbox: 只允许服务用户（uid %d）调用\n", BS_SERVICE_UID);
        return 126;
    }
    gid_t groups[1] = {(gid_t)BS_AGENT_GID};
    if (setgroups(1, groups) != 0) die("setgroups");
    if (setresgid(BS_AGENT_GID, BS_AGENT_GID, BS_AGENT_GID) != 0) die("setresgid");
    if (setresuid(BS_AGENT_UID, BS_AGENT_UID, BS_AGENT_UID) != 0) die("setresuid");

    uid_t r, e, s;
    gid_t gr, ge, gs;
    if (getresuid(&r, &e, &s) != 0 || getresgid(&gr, &ge, &gs) != 0) die("getresuid");
    if (r != BS_AGENT_UID || e != BS_AGENT_UID || s != BS_AGENT_UID ||
        gr != BS_AGENT_GID || ge != BS_AGENT_GID || gs != BS_AGENT_GID) {
        fprintf(stderr, "bs-sandbox: 降权结果不对\n");
        return 126;
    }
    if (setuid(0) == 0 || seteuid(0) == 0) {          /* 必须换不回去 */
        fprintf(stderr, "bs-sandbox: 降权后仍能切回 root，拒绝运行\n");
        return 126;
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) die("PR_SET_NO_NEW_PRIVS");
    umask(002);
    execvp(argv[1], argv + 1);
    die(argv[1]);
    return 126;
}
