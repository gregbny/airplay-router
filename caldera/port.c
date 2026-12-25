/* Caldera announces the port it listens on, and can't be told another one: it asks for 32500, gets 32510, and
   believes it has what it asked for, so that front.py takes the calls.
   It also tells its volume to the other Calderas by itself, in its messages SetState, at each new connection,
   and SetNodeState: always 100, as its sound goes out whole. They must hear the speakers' one, which front.py keeps in LEVEL. " 30" takes the place of "100": the
   message keeps its length. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>

#define LEVEL "/run/caldera/level"
#define LONGEST 65536
#define FULL "\"volume\":100"

static int is_tcp(int fd) {
    int type = 0;
    socklen_t size = sizeof type;
    return !getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &size) && type == SOCK_STREAM;
}

static void change(struct sockaddr *address, int from, int to) {
    in_port_t *port = address->sa_family == AF_INET ? &((struct sockaddr_in *)address)->sin_port
                    : address->sa_family == AF_INET6 ? &((struct sockaddr_in6 *)address)->sin6_port : 0;
    if (port && *port == htons(from))
        *port = htons(to);
}

int bind(int fd, const struct sockaddr *address, socklen_t length) {
    static int (*next)(int, const struct sockaddr *, socklen_t);
    struct sockaddr_storage copy;
    if (!next)
        next = (int (*)(int, const struct sockaddr *, socklen_t))dlsym(RTLD_NEXT, "bind");
    if (!address || length < sizeof(struct sockaddr_in) || length > sizeof copy || !is_tcp(fd))
        return next(fd, address, length);
    memcpy(&copy, address, length);
    change((struct sockaddr *)&copy, 32500, 32510);
    return next(fd, (struct sockaddr *)&copy, length);
}

int getsockname(int fd, struct sockaddr *address, socklen_t *length) {
    static int (*next)(int, struct sockaddr *, socklen_t *);
    if (!next)
        next = (int (*)(int, struct sockaddr *, socklen_t *))dlsym(RTLD_NEXT, "getsockname");
    int result = next(fd, address, length);
    if (!result && address && length && *length >= sizeof(struct sockaddr_in) && is_tcp(fd))
        change(address, 32510, 32500);
    return result;
}

/* Whether this volume, in a message, is the one Caldera gives as its own: the method comes after the data. */
static int is_told(const char *found, const char *end) {
    static const char method[] = "\"method\":\"";
    const char *name = memmem(found, end - found, method, sizeof method - 1);
    if (!name)
        return 0;
    name += sizeof method - 1;
    return (end - name >= 13 && !memcmp(name, "SetNodeState\"", 13)) || (end - name >= 9 && !memcmp(name, "SetState\"", 9));
}

/* A copy of what is sent with the right volume, to free, or 0 when there is nothing to change. Several messages may go
   at once: the last one counts, so each is changed. */
static char *corrected(const void *data, size_t size) {
    const char *start = data, *end = start + size, *found = start;
    char *copy = 0, level[3];
    if (!data || size < sizeof FULL || size > LONGEST)
        return 0;
    while ((found = memmem(found, end - found, FULL, sizeof FULL - 1))) {
        const char *after = found + sizeof FULL - 1;
        if (is_told(after, end)) {
            if (!copy) {
                int file = open(LEVEL, O_RDONLY | O_CLOEXEC);
                if (file < 0)
                    return 0;
                ssize_t got = read(file, level, sizeof level);
                close(file);
                if (got != sizeof level || !(copy = malloc(size)))
                    return 0;
                memcpy(copy, data, size);
            }
            memcpy(copy + (after - start) - sizeof level, level, sizeof level);
        }
        found = after;
    }
    return copy;
}

ssize_t send(int fd, const void *data, size_t size, int flags) {
    static ssize_t (*next)(int, const void *, size_t, int);
    if (!next)
        next = (ssize_t (*)(int, const void *, size_t, int))dlsym(RTLD_NEXT, "send");
    char *copy = corrected(data, size);
    ssize_t sent = next(fd, copy ? copy : data, size, flags);
    free(copy);
    return sent;
}

ssize_t write(int fd, const void *data, size_t size) {
    static ssize_t (*next)(int, const void *, size_t);
    if (!next)
        next = (ssize_t (*)(int, const void *, size_t))dlsym(RTLD_NEXT, "write");
    char *copy = corrected(data, size);
    ssize_t sent = next(fd, copy ? copy : data, size);
    free(copy);
    return sent;
}

ssize_t sendmsg(int fd, const struct msghdr *message, int flags) {
    static ssize_t (*next)(int, const struct msghdr *, int);
    if (!next)
        next = (ssize_t (*)(int, const struct msghdr *, int))dlsym(RTLD_NEXT, "sendmsg");
    struct iovec parts[16];
    char *copies[16] = {0};
    struct msghdr changed;
    if (!message || message->msg_iovlen > 16)
        return next(fd, message, flags);
    changed = *message;
    changed.msg_iov = parts;
    for (size_t i = 0; i < message->msg_iovlen; i++) {
        parts[i] = message->msg_iov[i];
        if ((copies[i] = corrected(parts[i].iov_base, parts[i].iov_len)))
            parts[i].iov_base = copies[i];
    }
    ssize_t sent = next(fd, &changed, flags);
    for (size_t i = 0; i < message->msg_iovlen; i++)
        free(copies[i]);
    return sent;
}
