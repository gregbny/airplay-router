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

static int read_level(char *level) {
    int file = open(LEVEL, O_RDONLY | O_CLOEXEC);
    if (file < 0)
        return 0;
    ssize_t got = read(file, level, 3);
    close(file);
    return got == 3;
}

/* The right volume in each message of this text: the last one counts. How many were changed. */
static int put(char *text, size_t size, const char *level) {
    char *end = text + size, *found = text;
    int count = 0;
    while ((found = memmem(found, end - found, FULL, sizeof FULL - 1))) {
        found += sizeof FULL - 1;
        if (is_told(found, end)) {
            memcpy(found - 3, level, 3);
            count++;
        }
    }
    return count;
}

/* Two Calderas have two links, one each way. On the one it has opened itself, a message goes masked, as WebSocket wants
   it: 0x81, the length with 0x80, four bytes of mask, and the text, each byte xor one of the mask. */
static int put_masked(unsigned char *data, size_t size, const char *level) {
    int count = 0;
    while (size > 6 && (data[0] & 0x70) == 0 && (data[1] & 0x80)) {
        size_t length = data[1] & 0x7f, head = 6;
        if (length == 126) {
            length = data[2] << 8 | data[3];
            head = 8;
        }
        if (length == 127 || size < head || length > size - head)
            break;
        unsigned char *mask = data + head - 4, *text = data + head;
        for (size_t i = 0; i < length; i++)
            text[i] ^= mask[i % 4];
        count += put((char *)text, length, level);
        for (size_t i = 0; i < length; i++)
            text[i] ^= mask[i % 4];
        data += head + length;
        size -= head + length;
    }
    return count;
}

/* A copy of what is sent with the right volume, to free, or 0 when there is nothing to change. */
static char *corrected(const void *data, size_t size) {
    const unsigned char *start = data;
    char level[3];
    if (!data || size < sizeof FULL || size > LONGEST)
        return 0;
    int masked = (start[0] & 0x70) == 0 && (start[0] & 0x0f) <= 10 && (start[1] & 0x80);
    if ((!masked && !memmem(data, size, FULL, sizeof FULL - 1)) || !read_level(level))
        return 0;
    char *copy = malloc(size);
    if (!copy)
        return 0;
    memcpy(copy, data, size);
    if (put(copy, size, level) + (masked ? put_masked((unsigned char *)copy, size, level) : 0))
        return copy;
    free(copy);
    return 0;
}

/* The same for a message in parts, in one piece. */
static char *joined(const struct iovec *parts, size_t count, size_t *size) {
    *size = 0;
    for (size_t i = 0; i < count; i++)
        if ((*size += parts[i].iov_len) > LONGEST)
            return 0;
    char *whole = *size >= sizeof FULL ? malloc(*size) : 0;
    if (!whole)
        return 0;
    char *to = whole;
    for (size_t i = 0; i < count; i++) {
        memcpy(to, parts[i].iov_base, parts[i].iov_len);
        to += parts[i].iov_len;
    }
    char *copy = corrected(whole, *size);
    free(whole);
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
    struct iovec part;
    char *copy = message ? joined(message->msg_iov, message->msg_iovlen, &part.iov_len) : 0;
    if (!copy)
        return next(fd, message, flags);
    struct msghdr changed = *message;
    part.iov_base = copy;
    changed.msg_iov = &part;
    changed.msg_iovlen = 1;
    ssize_t sent = next(fd, &changed, flags);
    free(copy);
    return sent;
}

ssize_t writev(int fd, const struct iovec *parts, int count) {
    static ssize_t (*next)(int, const struct iovec *, int);
    if (!next)
        next = (ssize_t (*)(int, const struct iovec *, int))dlsym(RTLD_NEXT, "writev");
    struct iovec part;
    char *copy = parts && count > 0 ? joined(parts, count, &part.iov_len) : 0;
    if (!copy)
        return next(fd, parts, count);
    part.iov_base = copy;
    ssize_t sent = next(fd, &part, 1);
    free(copy);
    return sent;
}
