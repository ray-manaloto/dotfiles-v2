#include <meta>
#include <print>

struct S {
  int a;
  double b;
};

int main() {
  constexpr auto n = std::meta::nonstatic_data_members_of(
      ^^S, std::meta::access_context::unchecked()).size();
  std::println("members={}", n);
}
