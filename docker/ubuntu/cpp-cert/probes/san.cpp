#include <climits>
#include <thread>

int g;

int main(int argc, char**) {
  std::thread t([] {
    for (int i = 0; i < 100000; ++i) {
      g++;
    }
  });
  for (int i = 0; i < 100000; ++i) {
    g++;
  }
  t.join();
  int* p = new int[2];
  int r = p[argc + 1];
  delete[] p;
  int big = INT_MAX;
  big += argc;
  return r + big;
}
