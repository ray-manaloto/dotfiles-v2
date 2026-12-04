# Kaggle private batch kernels

Use private CPU scripts for small Python shards and notebooks for experiments with public or otherwise approved data. The task submits a uniquely named private CPU kernel with outbound internet disabled, waits up to 15 minutes for completion, downloads the result, checks `job == 55`, and runs best-effort remote cleanup (`kaggle kernels delete -y`) of the exact kernel ID on completion, error, timeout, Ctrl-C, SIGTERM, or a failed push. A nonzero push exit does not prove the server never saved the kernel.

```sh
KAGGLE_USERNAME=your-account mise run offload:kaggle:smoke
```

The local CLI authenticates with `KAGGLE_API_TOKEN` through the `[profiles.offload-kaggle]` `fnox` profile rather than short-lived `kaggle auth login` OAuth tokens (`Kaggle/kaggle-cli#1217`), with `six` bundled (`Kaggle/kaggle-cli#1248`). Only the script and kernel metadata are submitted. If best-effort remote cleanup fails (for example, while a timed-out kernel is still running), the smoke prints the exact kernel ID and manual `kaggle kernels delete -y` command to stderr without masking the primary error. Accelerator GPUs and `enable_internet: true` kernels require one-time account phone verification (`https://www.kaggle.com/settings`); CPU private offline kernels run without it. Check `kaggle quota` before starting GPU work. [CLI documentation](https://github.com/Kaggle/kaggle-api) · [GPU use](https://www.kaggle.com/docs/efficient-gpu-usage) · [Terms](https://www.kaggle.com/terms)

The private CPU smoke returns `job=55` on `x86_64` with `counters=perf_missing`; run CPU hardware-counter measurements on `pc`.
