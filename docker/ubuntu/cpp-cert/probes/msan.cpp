int main(int argc, char**) {
  int a[2];
  a[1] = 0;
  return a[argc - 1] == 0 ? 0 : 1;
}
