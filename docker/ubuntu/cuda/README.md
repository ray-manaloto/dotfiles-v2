# OpenMP offload on pc

Use `mise run container:up --target pc --cuda` to build the optional CUDA 12.9
stage and expose GPU 0 through the NVIDIA Container Toolkit. With `--target all`,
only pc gets CUDA. Subsequent runs, including lockstep sync, preserve an
existing container's selection. Use `--no-cuda` to return pc to the standard
image. A new container starts with the standard image unless you pass `--cuda`.
A change in image, GPU selection or runtime settings can recreate the development
container. Check for active work before changing these options.

The CUDA layer adds 74 MiB containing the pinned NVIDIA assembler, linker,
fatbinary tool, headers and libdevice. CUDA 12.9 emits the ELF format the LLVM
linkers understand. The LLVM 23 offload runtimes add about 0.7 GB (the
`pc-cuda` image measured 20.0 GB against 19.3 GB for the existing CUDA image).
The host supplies the driver at container startup.

## Built-in LLVM 23 offload (no extra installation)

The `pc-cuda` target also carries OpenMP GPU offload for the image's own
LLVM 23 (`/usr/lib/llvm-23`). No package manager ships an NVPTX device runtime
for LLVM 21-23, and the official release tarball omits `libomptarget`,
`libLLVMOffload` and `libomptarget-nvptx.bc`, so the Dockerfile
`offload-runtimes` stage builds only the runtimes from the matching
`llvm-project-<version>` source (`llvm-src` in `docker/ubuntu/llvm/mise.lock`) with the
tarball's own clang, in two passes: the host side
(`openmp;offload`, plugins `host;cuda`) and the `nvptx64-nvidia-cuda` device
runtime. The result and the two linker wrappers the trimmed tarball excludes
(`clang-linker-wrapper`, `clang-nvlink-wrapper`) are copied into the pc-cuda
image only; the standard image is unchanged.

At run time the CUDA plugin `dlopen`s `libcuda.so.1` from the host driver;
`/opt/cuda-12.9` supplies `ptxas`, `nvlink` and `fatbinary` at compile time only.
`-frtlib-add-rpath` embeds the runtime path, so no `LD_LIBRARY_PATH` is needed.

```sh
clang -fopenmp --offload-arch="$(nvptx-arch | head -n 1)" --cuda-path=/opt/cuda-12.9 \
  -frtlib-add-rpath docker/ubuntu/cpp-cert/probes/omp_offload.c -o /tmp/o
OMP_TARGET_OFFLOAD=MANDATORY /tmp/o   # prints ran_on_host=0
```

`mise run cpp:cert --only A8` runs the same check and reports `N/A` when no
GPU or CUDA toolkit is present. Upstream
[llvm-project#204973](https://github.com/llvm/llvm-project/issues/204973)
was a too-new CUDA driver requirement in the offload runtime, fixed on `main`
only; the pc driver (620.73.04) already passes with the 23.1.7 sources.

## Alternative: clang-p2996 (LLVM 21)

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
