#include <array>
#include <cstdio>
#include <sys/mman.h>

int main() {
    std::array<char, 4096> buffer{};
    if (mlock(buffer.data(), buffer.size()) != 0) {
        std::perror("mlock");
        return 1;
    }
    if (munlock(buffer.data(), buffer.size()) != 0) {
        std::perror("munlock");
        return 1;
    }
    return 0;
}
