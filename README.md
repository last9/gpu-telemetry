<!-- Copyright (c) Meta Platforms, Inc. and affiliates. -->
# l9gpu

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Go](https://img.shields.io/badge/go-1.25%2B-00ADD8)
[![PyPI](https://img.shields.io/pypi/v/l9gpu)](https://pypi.org/project/l9gpu/)
[![Artifact Hub](https://img.shields.io/endpoint?url=https://artifacthub.io/badge/repository/l9gpu)](https://artifacthub.io/packages/search?repo=l9gpu)

[Comparison](#comparison) · [Dashboards](#dashboards--alerts) · [Quick Start](#quick-start-kubernetes) · [Architecture](#architecture) · [Docs](#documentation)

Built by [Last9](https://last9.io). Send GPU telemetry to [Last9 GPU Observability](https://last9.io/gpu-observability/) or any OTLP backend. See the [GPU Telemetry docs](https://last9.io/docs/integrations/gpu-telemetry/) and [GPU metrics guide](https://last9.io/blog/the-gpu-metrics-that-actually-matter/).

DCGM exporter tells you a GPU is hot. It won't tell you whose job is frying it.

Most GPU observability stops at the hardware (utilization, temperature, ECC)
and hands you a `gpu.uuid` without answering *who's paying for this idle H100?*

`l9gpu` closes the loop. One agent per node emits vendor-neutral OTLP with
**workload attribution baked in**: Kubernetes pod, namespace, deployment;
Slurm job, user, partition. Point it at any OTLP backend for per-team,
per-job, and per-model accounting without building a pipeline.

It works on NVIDIA, AMD, and Intel Gaudi today, and emits standard OpenTelemetry
rather than a bespoke format. There's no vendor backend in the agent itself.

<p align="center">
  <img src="./docs/diagrams/l9gpu_observability_overview.jpg" alt="What L9 GPU Telemetry Observes: workload-aware, vendor-agnostic GPU observability" width="820"/>
</p>

---

## What Workload Attribution Adds

Raw DCGM output gives you the card and the host, not the workload:

```promql
DCGM_FI_DEV_GPU_UTIL{gpu="3", UUID="GPU-9c2a1b40...", Hostname="gpu-node-h100-01"} 2
```

Through `k8sprocessor` or `slurmprocessor`, `l9gpu` attaches the owner directly to the metric:

```promql
# Kubernetes (via k8sprocessor)
gpu_utilization_ratio{
  gpu_model="NVIDIA H100 80GB HBM3",
  gpu_index="3",
  host_name="gpu-node-h100-01",
  k8s_cluster_name="prod-us-west",
  k8s_namespace_name="research",
  k8s_pod_name="jupyter-forgotten-notebook-9d1e",
  k8s_deployment_name="jupyter-research"
} 0.02

# Slurm (via slurmprocessor)
gpu_utilization_ratio{
  gpu_model="AMD Instinct MI300X",
  gpu_index="0",
  slurm_job_id="482910",
  slurm_user="alice",
  slurm_account="llm-pretrain",
  slurm_partition="gpu-mi300x"
} 0.91
```

---

## Comparison

| Capability | `l9gpu` | `dcgm-exporter` | `amd-device-metrics-exporter` |
|---|---|---|---|
| **Hardware** | NVIDIA, AMD (MI300X/325X), Intel Gaudi 2/3 | NVIDIA | AMD |
| **Protocol** | OTLP (metrics + logs) | Prometheus scrape | Prometheus scrape |
| **Kubernetes attribution** | Pod, namespace, deployment, job (`k8sprocessor`) | Pod label via kubelet | Pod label via kubelet |
| **Slurm attribution** | Job, user, account, partition, QoS (`slurmprocessor`) | None | None |
| **Inference engines** | vLLM, SGLang, TGI, Triton, NIM | None | None |
| **Idle & cost tracking** | `cost_monitor`, `fleet_health` | None | None |
| **Node health checks** | `health_checks` CLI (prolog, epilog, Nagios) | None | None |

---

## Quick Start: Kubernetes

```bash
# Classic Helm repo
helm repo add l9gpu https://last9.github.io/gpu-telemetry
helm install l9gpu l9gpu/l9gpu -n monitoring --create-namespace \
  --set monitoring.sink=otel \
  --set monitoring.cluster=my-cluster \
  --set otlpSecretName=l9gpu-otlp

# or OCI
helm install l9gpu oci://ghcr.io/last9/gpu-telemetry/l9gpu --version 0.2.2 -n monitoring
```

Create the OTLP secret first:

```bash
kubectl create secret generic l9gpu-otlp -n monitoring \
  --from-literal=OTEL_EXPORTER_OTLP_ENDPOINT=<your-otlp-endpoint> \
  --from-literal=OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <your-token>"
```

AMD / Gaudi nodes: `--set collectors.nvidia=false --set collectors.amd=true`
(or `collectors.gaudi=true`).

Full Helm guide: [`docs/HELM.md`](./docs/HELM.md). Topology examples
(EKS + DCGM, multi-GPU, sidecar collector): [`deploy/helm/l9gpu/examples/`](./deploy/helm/l9gpu/examples).

## Quick Start: Bare Metal / systemd

```bash
pip install l9gpu
export OTEL_EXPORTER_OTLP_ENDPOINT=<your-otlp-endpoint>
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <your-token>"

l9gpu nvml_monitor  --sink otel --cluster my-cluster  # NVIDIA
l9gpu amd_monitor   --sink otel --cluster my-cluster  # AMD
l9gpu gaudi_monitor --sink otel --cluster my-cluster  # Intel Gaudi
```

Sanity-check without OTLP: `l9gpu nvml_monitor --sink stdout --once`.

systemd unit files: [`systemd/`](./systemd/).

---

## What l9gpu is not

- **Not a Prometheus exporter.** It emits OTLP. Your Collector handles
  Prometheus scraping if you want it.
- **Not a backend.** `l9gpu` exports standard OTLP to whatever speaks OTLP.
  There's no Last9 lock-in in the agent.
- **Not a DCGM replacement.** DCGM profiling (SM occupancy, tensor pipe,
  NVLink) is complementary; bundle both through one Collector pipeline.
- **Not only NVIDIA.** AMD MI300X / MI325X and Intel Gaudi 2/3 are first-class.

---

## Architecture

<p align="center">
  <img src="https://raw.githubusercontent.com/last9/gpu-telemetry/main/docs/diagrams/l9gpu_architecture_flow.svg" alt="l9gpu architecture flow" width="780"/>
</p>

Collectors on each node normalize NVML / DCGM / amdsmi / hl-smi into the
`gpu.*` OTel namespace and ship OTLP to a Collector. The Collector enriches
with [`k8sprocessor`](./k8sprocessor/) or [`slurmprocessor`](./slurmprocessor/)
and fans out.

Every cycle (default 60s) emits **metrics** (one OTLP gauge per GPU per
metric) and **logs** (one OTLP log per GPU per cycle with the full snapshot,
useful for backends that prefer log-shaped events or for replaying history).

Full walk-through: [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md).

---

## Workload attribution

**Kubernetes:** [`k8sprocessor`](./k8sprocessor/) enriches each GPU data
point with `k8s.pod.name`, `k8s.namespace.name`, `k8s.deployment.name`,
`k8s.job.name`, `cloud.availability_zone`, `cloud.region`. Setup,
RBAC, label allow-lists: [`docs/K8S_WORKLOAD_ATTRIBUTION.md`](./docs/K8S_WORKLOAD_ATTRIBUTION.md).

**Slurm:** [`slurmprocessor`](./slurmprocessor/) attaches `slurm.job.id`,
`slurm.user`, `slurm.account`, partition, QoS:

```yaml
processors:
  slurm:
    cache_duration: 60
    cache_filepath: /tmp/slurmprocessor_cache.json
    query_slurmctld: false
```

Full config: [`slurmprocessor/README.md`](./slurmprocessor/README.md).

---

## Dashboards & alerts

Pre-built Grafana dashboards live in [`dashboards/grafana/`](./dashboards/grafana/)
and on [Grafana.com](https://grafana.com/orgs/last9/dashboards) (covering
multi-cluster fleets, per-pod workloads, hardware health, DCGM profiling,
inference engines, and idle detection). Import any of the published dashboards
in Grafana via **Dashboards -> New -> Import** using its ID:

| Dashboard | Grafana.com ID | Source JSON |
|---|---|---|
| Multi-Cluster GPU Fleet Overview | [`26270`](https://grafana.com/grafana/dashboards/26270) | [`00-multi-cluster-fleet.json`](./dashboards/grafana/00-multi-cluster-fleet.json) |
| EKS GPU Workload (Per-Pod View) | [`26271`](https://grafana.com/grafana/dashboards/26271) | [`02-eks-gpu-workload.json`](./dashboards/grafana/02-eks-gpu-workload.json) |
| GPU Hardware Health (ECC, XID, Throttling) | [`26272`](https://grafana.com/grafana/dashboards/26272) | [`insights/03-hardware-health.json`](./dashboards/grafana/insights/03-hardware-health.json) |
| LLM Inference Performance (vLLM, SGLang, TGI, Triton, NIM) | [`26273`](https://grafana.com/grafana/dashboards/26273) | [`insights/02-inference-performance.json`](./dashboards/grafana/insights/02-inference-performance.json) |

![Multi-Cluster GPU Fleet Overview showing NVIDIA H100 and AMD MI300X clusters](./docs/screenshots/grafana-multi-cluster-fleet.png)

![Per-pod GPU utilization, memory, power, and temperature attribution](./docs/screenshots/grafana-workload-pod-view.png)

<details>
<summary>Hardware Health dashboard (ECC errors, temperature, throttling)</summary>

![GPU Hardware Health dashboard showing ECC errors and device temperatures](./docs/screenshots/grafana-hardware-health.png)

</details>

Alert rules live in [`alerts/prometheus/`](./alerts/prometheus/) (17 pre-built
alert rules across 3 `PrometheusRule` CRDs: fleet, GPU infrastructure, LLM
inference) and [`alerts/grafana/`](./alerts/grafana/). Enable via Helm:
`helm upgrade --set alerts.enabled=true …`.

---

## Pre-built collector

Skip `ocb` and run a ready-made Collector with `k8sprocessor` +
`slurmprocessor` baked in:

```bash
docker run --rm -v $PWD/config.yaml:/etc/l9gpu/config.yaml:ro \
  ghcr.io/last9/l9gpu-collector:latest --config=/etc/l9gpu/config.yaml
```

Details and binary/tarball install: [`docs/COLLECTOR.md`](./docs/COLLECTOR.md).

---

## Components

| Directory | Language | Role |
|---|---|---|
| [`l9gpu/`](./l9gpu/) | Python | Node-level collector (DaemonSet / systemd). Emits OTLP metrics + logs. |
| [`k8sprocessor/`](./k8sprocessor/) | Go | OTel Collector processor. Enriches with K8s pod / workload / cloud metadata. |
| [`slurmprocessor/`](./slurmprocessor/) | Go | OTel Collector processor. Enriches with Slurm job metadata. |
| [`k8shelper/`](./k8shelper/) | Go | Shared K8s API helper library. |
| [`shelper/`](./shelper/) | Go | Shared Slurm helper library. |

---

## Hardware support

NVIDIA A100, H100 / H200, B200 / GB200, T4, A10, L4 (NVML + DCGM)  ·  AMD
MI300X, MI325X (amdsmi)  ·  Intel Gaudi 2, Gaudi 3 (hl-smi).

Full metric catalog with units and attributes: [`docs/METRICS.md`](./docs/METRICS.md).

---

## Demo

One-command EKS stack deploying vLLM, SGLang, TGI, and Triton alongside l9gpu
NVML, DCGM, cost, fleet-health, and per-engine monitors:

```bash
./deploy/demo/launch.sh
```

---

## Documentation

- [Architecture](./docs/ARCHITECTURE.md): system design, topology, data flow
- [Metrics reference](./docs/METRICS.md): every metric, unit, attribute
- [Integration guide](./docs/INTEGRATION.md): PromQL, OTel Collector recipes, cloud notes
- [K8s workload attribution](./docs/K8S_WORKLOAD_ATTRIBUTION.md): RBAC, enrichment, label allow-lists
- [Scaling](./docs/SCALING.md): cardinality management for large fleets
- [GPU & LLM observability](./docs/GPU_LLM_OBSERVABILITY.md): vLLM / NIM / Triton specifics
- [Helm install](./docs/HELM.md) · [Pre-built collector](./docs/COLLECTOR.md)
- [AWS testing cookbook](./docs/AWS_TESTING.md): end-to-end EC2 and EKS walk-through
- [`l9gpu` CLI reference](./l9gpu/README.md) · [`slurmprocessor`](./slurmprocessor/README.md) · [`shelper`](./shelper/README.md)

### Further reading

- [Last9 GPU Observability](https://last9.io/gpu-observability/) and [GPU Telemetry integration docs](https://last9.io/docs/integrations/gpu-telemetry/)
- [The GPU Metrics That Actually Matter](https://last9.io/blog/the-gpu-metrics-that-actually-matter/)
- [10,000 GPUs, One TSDB: Cardinality at GPU Scale](https://last9.io/blog/10-000-gpus-one-tsdb-cardinality-at-gpu-scale/)
- [Predicting GPU Failures Before They Cost You](https://last9.io/blog/predicting-gpu-failures-before-they-cost-you/)
- [Every Token Has a Price: Per-Request GPU Cost Attribution](https://last9.io/blog/every-token-has-a-price-per-request-gpu-cost-attribution/)
- [NVIDIA DCGM Exporter: Setup and GPU Metrics Guide](https://last9.io/blog/dcgm-exporter/)

---

## Contributing

PRs welcome. See [`CONTRIBUTING.md`](./CONTRIBUTING.md) for dev setup, tests,
and PR flow. By contributing you agree your work is licensed under the same
terms as the rest of the project. Security reports: [`SECURITY.md`](./SECURITY.md).

## Credits & attribution

`l9gpu` (the Python package), `shelper`, and `slurmprocessor` are derived
from Meta's [facebookresearch/gcm](https://github.com/facebookresearch/gcm)
project (MIT and Apache-2.0). We extended them with Kubernetes workload
attribution, AMD / Intel Gaudi collectors, vLLM / SGLang / TGI / Triton /
NIM monitors, cost and fleet-health signals, and OTLP-native export.
`k8shelper/` and `k8sprocessor/` are original Last9 work. See
[`NOTICE`](./NOTICE) for the full breakdown.

## License

MIT for `l9gpu`, `k8shelper`, `k8sprocessor`. Apache-2.0 for `slurmprocessor`,
`shelper`. Each subdirectory carries its own `LICENSE` where it differs from
the repo root.
