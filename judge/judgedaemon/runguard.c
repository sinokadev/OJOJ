/*
 * runguard - run a program with resource limits and report its resource usage.
 *
 * Inspired by DOMjudge's runguard. Compiled automatically by the judge daemon.
 *
 * usage: runguard [options] -- command [args...]
 *   -t SEC     CPU time limit (seconds, float). RLIMIT_CPU = ceil(SEC)+1.
 *   -w SEC     wall clock limit (seconds, float). Process group is SIGKILLed.
 *   -m BYTES   address space limit (RLIMIT_AS). Stack limit is set to the same value.
 *   -s BYTES   stack limit (overrides the default derived from -m).
 *   -f BYTES   file size limit (RLIMIT_FSIZE).
 *   -p N       process limit (RLIMIT_NPROC). Only meaningful with -u.
 *   -u UID     setuid to UID before exec (requires root).
 *   -g GID     setgid to GID before exec (requires root).
 *   -d DIR     working directory.
 *   -i FILE    stdin  (default /dev/null)
 *   -o FILE    stdout (default /dev/null)
 *   -e FILE    stderr (default /dev/null)
 *   -M FILE    write metadata here (default: stdout)
 *
 * Metadata format (one "key: value" per line):
 *   exitcode, signal, cpu-time, user-time, sys-time, wall-time,
 *   memory-bytes, time-result (""|"timelimit"), exec-errno
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <math.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void set_limit(int resource, rlim_t soft, rlim_t hard) {
    struct rlimit rl;
    rl.rlim_cur = soft;
    rl.rlim_max = hard;
    if (setrlimit(resource, &rl) != 0) {
        /* Try lowering only the soft limit if we may not change the hard one. */
        struct rlimit cur;
        if (getrlimit(resource, &cur) == 0) {
            rl.rlim_max = cur.rlim_max;
            if (rl.rlim_cur > rl.rlim_max) rl.rlim_cur = rl.rlim_max;
            setrlimit(resource, &rl);
        }
    }
}

static void redirect(const char *path, int fd, int flags) {
    if (path && strcmp(path, "-") == 0) return;
    const char *p = path ? path : "/dev/null";
    int f = open(p, flags, 0644);
    if (f < 0) {
        dprintf(2, "runguard: cannot open %s: %s\n", p, strerror(errno));
        _exit(126);
    }
    if (dup2(f, fd) < 0) _exit(126);
    if (f != fd) close(f);
}

int main(int argc, char **argv) {
    double cpu_limit = 0, wall_limit = 0;
    long long mem_limit = 0, stack_limit = 0, fsize_limit = 0;
    long nproc = 0;
    long uid = -1, gid = -1;
    const char *dir = NULL, *in = NULL, *out = NULL, *err = NULL, *meta = NULL;
    int opt;

    while ((opt = getopt(argc, argv, "+t:w:m:s:f:p:u:g:d:i:o:e:M:")) != -1) {
        switch (opt) {
            case 't': cpu_limit = atof(optarg); break;
            case 'w': wall_limit = atof(optarg); break;
            case 'm': mem_limit = atoll(optarg); break;
            case 's': stack_limit = atoll(optarg); break;
            case 'f': fsize_limit = atoll(optarg); break;
            case 'p': nproc = atol(optarg); break;
            case 'u': uid = atol(optarg); break;
            case 'g': gid = atol(optarg); break;
            case 'd': dir = optarg; break;
            case 'i': in = optarg; break;
            case 'o': out = optarg; break;
            case 'e': err = optarg; break;
            case 'M': meta = optarg; break;
            default:
                fprintf(stderr, "usage: runguard [options] -- command [args...]\n");
                return 2;
        }
    }
    if (optind >= argc) {
        fprintf(stderr, "runguard: no command given\n");
        return 2;
    }

    int errpipe[2];
    if (pipe2(errpipe, O_CLOEXEC) != 0) {
        perror("runguard: pipe2");
        return 2;
    }

    double start = now_sec();
    pid_t pid = fork();
    if (pid < 0) {
        perror("runguard: fork");
        return 2;
    }

    if (pid == 0) {
        close(errpipe[0]);
        setpgid(0, 0);
        if (dir && chdir(dir) != 0) {
            dprintf(2, "runguard: chdir %s: %s\n", dir, strerror(errno));
            _exit(126);
        }
        redirect(in, 0, O_RDONLY);
        redirect(out, 1, O_WRONLY | O_CREAT | O_TRUNC);
        redirect(err, 2, O_WRONLY | O_CREAT | O_TRUNC);

        set_limit(RLIMIT_CORE, 0, 0);
        if (mem_limit > 0) {
            set_limit(RLIMIT_AS, (rlim_t)mem_limit, (rlim_t)mem_limit);
        }
        if (stack_limit <= 0) stack_limit = mem_limit;
        if (stack_limit > 0) {
            set_limit(RLIMIT_STACK, (rlim_t)stack_limit, (rlim_t)stack_limit);
        }
        if (cpu_limit > 0) {
            rlim_t soft = (rlim_t)ceil(cpu_limit) + 1;
            set_limit(RLIMIT_CPU, soft, soft + 1);
        }
        if (fsize_limit > 0) {
            set_limit(RLIMIT_FSIZE, (rlim_t)fsize_limit, (rlim_t)fsize_limit);
        }
        if (gid >= 0) {
            if (setgroups(0, NULL) != 0 || setgid((gid_t)gid) != 0) {
                int e = errno;
                if (write(errpipe[1], &e, sizeof e) < 0) {}
                _exit(126);
            }
        }
        if (uid >= 0) {
            if (nproc > 0) set_limit(RLIMIT_NPROC, (rlim_t)nproc, (rlim_t)nproc);
            if (setuid((uid_t)uid) != 0) {
                int e = errno;
                if (write(errpipe[1], &e, sizeof e) < 0) {}
                _exit(126);
            }
        }
        signal(SIGPIPE, SIG_DFL);
        execvp(argv[optind], &argv[optind]);
        int e = errno;
        if (write(errpipe[1], &e, sizeof e) < 0) {}
        _exit(127);
    }

    close(errpipe[1]);

    int status = 0;
    struct rusage ru;
    memset(&ru, 0, sizeof ru);
    int wall_killed = 0;
    struct timespec nap = {0, 2 * 1000 * 1000}; /* 2ms */

    for (;;) {
        pid_t r = wait4(pid, &status, WNOHANG, &ru);
        if (r == pid) break;
        if (r < 0 && errno != EINTR) {
            perror("runguard: wait4");
            break;
        }
        if (wall_limit > 0 && now_sec() - start > wall_limit) {
            kill(-pid, SIGKILL);
            kill(pid, SIGKILL);
            wall_killed = 1;
            while (wait4(pid, &status, 0, &ru) < 0 && errno == EINTR) {}
            break;
        }
        nanosleep(&nap, NULL);
    }
    double wall = now_sec() - start;
    /* Clean up any processes left in the group. */
    kill(-pid, SIGKILL);

    int exec_errno = 0;
    if (read(errpipe[0], &exec_errno, sizeof exec_errno) != (ssize_t)sizeof exec_errno) exec_errno = 0;
    close(errpipe[0]);

    double utime = ru.ru_utime.tv_sec + ru.ru_utime.tv_usec / 1e6;
    double stime = ru.ru_stime.tv_sec + ru.ru_stime.tv_usec / 1e6;
    double cpu = utime + stime;
    int timelimit = wall_killed || (cpu_limit > 0 && cpu > cpu_limit);

    FILE *mf = stdout;
    if (meta) {
        mf = fopen(meta, "w");
        if (!mf) {
            perror("runguard: meta file");
            return 2;
        }
    }
    int exitcode = WIFEXITED(status) ? WEXITSTATUS(status) : -1;
    int sig = WIFSIGNALED(status) ? WTERMSIG(status) : 0;
    fprintf(mf, "exitcode: %d\n", exitcode);
    fprintf(mf, "signal: %d\n", sig);
    fprintf(mf, "cpu-time: %.3f\n", cpu);
    fprintf(mf, "user-time: %.3f\n", utime);
    fprintf(mf, "sys-time: %.3f\n", stime);
    fprintf(mf, "wall-time: %.3f\n", wall);
    fprintf(mf, "memory-bytes: %lld\n", (long long)ru.ru_maxrss * 1024LL);
    fprintf(mf, "time-result: %s\n", timelimit ? "timelimit" : "");
    fprintf(mf, "wall-killed: %d\n", wall_killed);
    fprintf(mf, "exec-errno: %d\n", exec_errno);
    if (meta) fclose(mf);
    return 0;
}
