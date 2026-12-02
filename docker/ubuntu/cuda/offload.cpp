#include <omp.h>
#include <cstdio>

int main() {
    int initial_device = 1;
    int value = 41;
#pragma omp target map(from: initial_device) map(tofrom: value)
    {
        initial_device = omp_is_initial_device();
        ++value;
    }
    std::printf("initial_device=%d value=%d\n", initial_device, value);
    return initial_device == 0 && value == 42 ? 0 : 1;
}
