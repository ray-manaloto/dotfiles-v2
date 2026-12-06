"""Upload only the adjacent probe to the remote CPU function."""

import json
import sys

# The mise-managed Modal CLI supplies this module in its own locked environment.
import modal  # ty: ignore[import-not-found]

app = modal.App("offload-smoke")
image = modal.Image.debian_slim().add_local_python_source("probe")


@app.function(image=image, timeout=60)
def run_probe():
    from probe import probe

    return probe()


@app.local_entrypoint()
def main():
    sys.stdout.write(json.dumps(run_probe.remote()) + "\n")
