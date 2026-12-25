/* Caldera announces the port it listens on, and can't be told another one: it asks for 32500, and gets 32510,
   so that front.py takes the calls. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <netinet/in.h>
#include <string.h>
#include <sys/socket.h>

int bind(int fd, const struct sockaddr *address, socklen_t length) {
    static int (*next)(int, const struct sockaddr *, socklen_t);
    struct sockaddr_storage copy;
    int type = 0;
    socklen_t size = sizeof type;
    if (!next)
        next = (int (*)(int, const struct sockaddr *, socklen_t))dlsym(RTLD_NEXT, "bind");
    if (address && length <= sizeof copy && (address->sa_family == AF_INET || address->sa_family == AF_INET6)
        && !getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &size) && type == SOCK_STREAM) {
        memcpy(&copy, address, length);
        in_port_t *port = address->sa_family == AF_INET ? &((struct sockaddr_in *)&copy)->sin_port : &((struct sockaddr_in6 *)&copy)->sin6_port;
        if (*port == htons(32500)) {
            *port = htons(32510);
            return next(fd, (struct sockaddr *)&copy, length);
        }
    }
    return next(fd, address, length);
}
