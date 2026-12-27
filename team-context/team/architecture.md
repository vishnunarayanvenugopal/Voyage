# Architecture Overview

VOYAGE coordinates multi-agent software delivery using scoped leases, a dev release train, compounding team memory, and an optional outbound-only local daemon (`director/daemon.py`).

## Context Budget & Shedding
VOYAGE enforces a Goldilocks context budget ceiling (default 25k tokens) with deterministic shedding of lower-priority chunks so every agent prompt stays focused and fast.
