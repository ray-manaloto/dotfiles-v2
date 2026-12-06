# Modal Python jobs

Send isolated Python test shards and short CPU or GPU experiments to a dedicated workspace environment. The smoke runs one CPU function with a 60-second execution timeout. The remote image contains the probe and needs no secrets. The local CLI uses MODAL_TOKEN_ID and MODAL_TOKEN_SECRET from the offload-modal fnox profile.

```sh
MODAL_ENVIRONMENT=offload mise run offload:modal:smoke
```

Read the returned JSON for the remote architecture and counter status. Missing perf means the image could not test counter access. A new Starter workspace can initially show zero usable credit and a zero spending limit. Activating the USD 30 monthly credit can require a payment method. Check the workspace billing view before submitting work. Concurrency, resource selections, elapsed time and spend controls determine how much work fits. [Pricing](https://modal.com/pricing) · [Terms](https://modal.com/legal/terms) · [Running functions](https://modal.com/docs/guide/apps)
