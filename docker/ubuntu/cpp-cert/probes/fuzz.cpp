#include <cstddef>
#include <cstdint>

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* d, size_t n) {
  return n > 0 && d[0] == 0xff ? 0 : 0;
}
