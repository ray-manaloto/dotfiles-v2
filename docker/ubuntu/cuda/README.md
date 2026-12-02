# OpenMP offload on pc

Use `mise run container:up --target pc --cuda` to build the optional CUDA 12.9
stage and expose GPU 0 through the NVIDIA Container Toolkit. With `--target all`,
only pc gets CUDA. Subsequent runs, including lockstep sync, preserve an
existing container's selection. Use `--no-cuda` to return pc to the standard
image. A new container starts with the standard image unless you pass `--cuda`.
A change in image, GPU selection or debugger profile can recreate the development
container. Check for active work before changing these options.

The additional 74 MiB contains the pinned NVIDIA assembler, linker, fatbinary
tool, headers and libdevice. CUDA 12.9 emits the ELF format this LLVM 21 linker
understands. The host supplies the driver at container startup.

Use a Linux x86-64 clang-p2996 installation built with NVPTX and the OpenMP
offload runtime. The verified build came from [Bloomberg's clang-p2996 at
562409c7](https://github.com/bloomberg/clang-p2996/commit/562409c7942690d59ea470762515f88f24b16e23).
On pc, set `P2996_PREFIX` to that installation's root (containing `bin/clang++`).
Copy it into a new directory on the running development container's persistent
`/build` volume as the development user.

```sh
set -o pipefail
tar -C "$P2996_PREFIX" -cf - . |
  docker exec -i -u dev dotfiles-v2 sh -ec 'mkdir /build/clang-p2996-562409c7 && tar -xf - -C /build/clang-p2996-562409c7'
```

Inside the pc container, run the probe from the checkout when GPU memory is available.

```sh
export P2996=/build/clang-p2996-562409c7
nvidia-smi --query-gpu=name,memory.free --format=csv
"$P2996/bin/clang++" -fopenmp --offload-arch=sm_75 --cuda-path=/opt/cuda-12.9 \
  docker/ubuntu/cuda/offload.cpp -o /tmp/offload
OMP_TARGET_OFFLOAD=MANDATORY /tmp/offload
```

A successful device run prints `initial_device=0 value=42` and exits zero.
