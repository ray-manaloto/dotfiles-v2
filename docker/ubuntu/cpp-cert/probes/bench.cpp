#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <vector>

int main(int argc, char**) {
  const std::size_t n = std::size_t{1} << 22;
  std::vector<std::uint32_t> a(n), b(n);
  std::uint64_t x = 88172645463325252ull + std::uint64_t(argc);
  for (std::size_t i = 0; i < n; ++i) {
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    a[i] = std::uint32_t(x);
    b[i] = std::uint32_t(x >> 32);
  }
  std::uint64_t sum = 0;
  for (int r = 0; r < 40; ++r) {
    for (std::size_t i = 0; i < n; ++i) {
      sum += std::uint64_t(a[i] ^ (b[i] >> (r & 7))) * (a[i] | 1u);
    }
  }
  std::sort(a.begin(), a.end());
  std::printf("%llu\n", static_cast<unsigned long long>(sum + a[n / 2]));
}
