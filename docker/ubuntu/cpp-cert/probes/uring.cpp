#include <cerrno>
#include <cstdio>
#include <cstring>
#include <liburing.h>

int main() {
    io_uring ring{};
    int rc = io_uring_queue_init(1, &ring, 0);
    if (rc < 0) {
        std::fprintf(stderr, "queue_init: %s\n", std::strerror(-rc));
        return 1;
    }
    io_uring_sqe* sqe = io_uring_get_sqe(&ring);
    if (sqe == nullptr) {
        std::fprintf(stderr, "get_sqe: submission queue full\n");
        io_uring_queue_exit(&ring);
        return 1;
    }
    io_uring_prep_nop(sqe);
    rc = io_uring_submit(&ring);
    if (rc == 1) {
        io_uring_cqe* completion = nullptr;
        rc = io_uring_wait_cqe(&ring, &completion);
        if (rc == 0 && completion == nullptr) {
            rc = -EIO;
        } else if (rc == 0) {
            rc = completion->res;
            io_uring_cqe_seen(&ring, completion);
        }
    } else if (rc >= 0) {
        rc = -EIO;
    }
    io_uring_queue_exit(&ring);
    if (rc < 0) std::fprintf(stderr, "NOP: %s\n", std::strerror(-rc));
    return rc != 0;
}
