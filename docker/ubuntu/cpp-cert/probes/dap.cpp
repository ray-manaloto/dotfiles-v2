#include <cstdio>
#include <string>
#include <vector>

struct Point {
  int x;
  double y;
};

int main() {
  std::vector<int> v{1, 2, 3};
  std::string s = "p2996";
  Point pt{7, 2.5};
  std::printf("%zu %s %d\n", v.size(), s.c_str(), pt.x);  // breakpoint line: 14
  return 0;
}
