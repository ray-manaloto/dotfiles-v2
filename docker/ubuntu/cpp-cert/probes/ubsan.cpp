#include <climits>

int main(int argc, char**) {
  int big = INT_MAX;
  big += argc;
  return big == 0;
}
