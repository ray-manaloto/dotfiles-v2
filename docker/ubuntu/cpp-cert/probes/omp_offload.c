#include <omp.h>
#include <stdio.h>
int main(void) {
  int on_host = 1, v = 0;
  #pragma omp target map(from: on_host, v)
  { on_host = omp_is_initial_device(); v = 42; }
  printf("devices=%d initial_device=%d ran_on_host=%d value=%d\n",
         omp_get_num_devices(), on_host, on_host, v);
  return (on_host == 0 && v == 42) ? 0 : 1;
}
