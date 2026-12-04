# Colab CPU and accelerator jobs

Use Colab for an isolated Python experiment, GPU training run, or interactive notebook research. The pinned `colab` CLI (`pypi:google-colab-cli`) runs one script on a fresh CPU runtime and releases it after execution. The submission sends only the probe; Drive mounts and repository credentials are unnecessary.

```sh
mise run offload:colab:smoke
```

Use the owner's local ADC from `mise run offload:gcp:auth`, including the `colaboratory` scope (`colaboratory.googleapis.com` enabled by `mise run offload:gcp:identity`). The CLI stores session metadata in a temporary `sessions.json` via `--config`. On clean completion the temporary directory is removed; on interruption or failure after `sessions.json` is written, the script preserves that file and prints recovery commands passing its `--config SESSION_CONFIG` (`colab --auth adc --config SESSION_CONFIG sessions` and `colab --auth adc --config SESSION_CONFIG stop -s SESSION_NAME`, replacing `SESSION_NAME` with the name from `sessions`). The probe prints the arithmetic result, architecture, and counter status.

Google AI Ultra includes 2,000 compute units per month, premium accelerators, up to 24 hours of continuous background execution, and native Antigravity CLI (`agy`) integration inside Colab web runtimes. Check the signed-in balance before allocating hardware. [Colab pricing](https://colab.research.google.com/signup) · [Colab FAQ](https://research.google.com/colaboratory/faq.html) · [Additional terms, August 2026](https://research.google.com/colaboratory/tos_v6.html) · [Official CLI instructions](https://github.com/googlecolab/google-colab-cli/tree/v0.8.0)

## Operational Caveats

- Never start reverse tunnels, proxies, or web services unrelated to interactive compute inside Colab runtimes.
- `googlecolab/google-colab-cli#320`: fresh runtimes may return HTTP 403 on `colab ssh`; use `colab run`, `colab exec`, `colab upload`, and `colab download`.
- `googlecolab/google-colab-cli#292`: `colab new --gpu A100`/`H100` may hit 30s POST 503 timeouts via CLI even when `--gpu T4`/`L4`, CPU, or web UI work.
- The CPU smoke returns `job=55` on `x86_64` with `counters=perf_missing`; run CPU hardware-counter benchmarks on `pc`.
