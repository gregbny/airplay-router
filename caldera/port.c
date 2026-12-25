/* Caldera announces the port it listens on, and can't be told another one: it asks for 32500, gets 32510, and
   believes it has what it asked for, so that front.py takes the calls. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <netinet/in.h>
#include <string.h>
#include <sys/socket.h>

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
