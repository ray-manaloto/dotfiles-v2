# Kaggle private batch kernels

Use private CPU scripts for small Python shards and notebooks for experiments with public or otherwise approved data. The task submits a uniquely named private CPU kernel with outbound internet disabled, waits up to 15 minutes for completion, downloads the result, and checks `job == 55`. A local timeout leaves the remote kernel visible in the account.

```sh
KAGGLE_USERNAME=your-account mise run offload:kaggle:smoke
```

The local CLI authenticates with `KAGGLE_API_TOKEN` through the `[profiles.offload-kaggle]` `fnox` profile rather than short-lived `kaggle auth login` OAuth tokens (`Kaggle/kaggle-cli#1217`), with `six` bundled (`Kaggle/kaggle-cli#1248`). Only the script and kernel metadata are submitted. Remove old private smoke kernels from the account when results are no longer needed. Accelerator GPUs and `enable_internet: true` kernels require one-time account phone verification (`https://www.kaggle.com/settings`); CPU private offline kernels run without it. Check `kaggle quota` before starting GPU work. [CLI documentation](https://github.com/Kaggle/kaggle-api) · [GPU use](https://www.kaggle.com/docs/efficient-gpu-usage) · [Terms](https://www.kaggle.com/terms)

The private CPU smoke returns `job=55` on `x86_64` with `counters=perf_missing`; run CPU hardware-counter measurements on `pc`.
