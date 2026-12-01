# OpenMP offload on pc

Use `mise run container:up --target pc --cuda` to build the optional CUDA 12.9
stage and expose GPU 0 through the NVIDIA Container Toolkit. With `--target all`,
only pc gets CUDA. Subsequent runs, including lockstep sync, preserve an
existing container's selection. Use `--no-cuda` to return pc to the standard
image. A new container starts with the standard image unless you pass `--cuda`.
A change in image, GPU selection or debugger profile can recreate the development
container. Check for active work before changing these options.

The full NVPTX-enabled clang-p2996 build uses its own OpenMP offload runtime.
The additional 74 MiB contains the pinned NVIDIA assembler, linker, fatbinary
tool, headers and libdevice. CUDA 12.9 emits the ELF format this LLVM 21 linker
understands. The host supplies the driver at container startup.

Inside the pc container, set `P2996` to the full compiler installation. From
the checkout, run the one-integer offload probe when GPU memory is available.

```sh
nvidia-smi --query-gpu=name,memory.free --format=csv
"$P2996/bin/clang++" -fopenmp --offload-arch=sm_75 --cuda-path=/opt/cuda-12.9 \
  docker/ubuntu/cuda/offload.cpp -o /tmp/offload
OMP_TARGET_OFFLOAD=MANDATORY /tmp/offload
```

A successful device run prints `initial_device=0 value=42` and exits zero.
