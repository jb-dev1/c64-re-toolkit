/* shorttick.c: an optional speed-up for c64re.emulator. It is loaded into the emulator with LD_PRELOAD.
 *
 * While the emulated machine is stopped, VICE with the vice-mcp add-on looks for a command, sleeps for a sixtieth of a
 * second, and looks again. Every command therefore waits for the end of one or more of these sleeps. This library makes
 * just that sleep shorter: one of exactly 16666 microseconds becomes one of C64RE_TICK_NS nanoseconds, by default 200000,
 * which is 0.2 ms. All other sleeps stay as they are. The emulated machine stands still during the sleep, so its program
 * cannot notice.
 *
 * Build, on Linux:  cc -O2 -fPIC -shared -o shorttick.so shorttick.c -ldl
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

#define WAIT_US 16666
#define WAIT_NS (WAIT_US * 1000L)

static int is_the_wait(const struct timespec *request)
{
    return request && request->tv_sec == 0 && request->tv_nsec == WAIT_NS;
}

static struct timespec short_wait(void)
{
    struct timespec result = {0, 200000};
    const char *text = getenv("C64RE_TICK_NS");
    long value = text ? atol(text) : 0;

    if (value > 0 && value < WAIT_NS) {
        result.tv_nsec = value;
    }
    return result;
}

int clock_nanosleep(clockid_t clock, int flags, const struct timespec *request, struct timespec *remaining)
{
    int (*real)(clockid_t, int, const struct timespec *, struct timespec *) = dlsym(RTLD_NEXT, "clock_nanosleep");
    struct timespec wait = short_wait();

    return real(clock, flags, flags == 0 && is_the_wait(request) ? &wait : request, remaining);
}

int nanosleep(const struct timespec *request, struct timespec *remaining)
{
    int (*real)(const struct timespec *, struct timespec *) = dlsym(RTLD_NEXT, "nanosleep");
    struct timespec wait = short_wait();

    return real(is_the_wait(request) ? &wait : request, remaining);
}

int usleep(useconds_t microseconds)
{
    int (*real)(useconds_t) = dlsym(RTLD_NEXT, "usleep");

    return real(microseconds == WAIT_US ? (useconds_t)(short_wait().tv_nsec / 1000) : microseconds);
}
