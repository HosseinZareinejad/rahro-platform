# Phase 6: local Kubernetes, failed rollout and rollback

Recorded on 2026-12-19 with `python -m scripts.k8s_drill` against a kind cluster (`deploy/kind-config.yaml`, Kubernetes v1.37.0, one node, containerd 2.3.4) on the same laptop. **19/19 checks passed.** [Commands, outputs and checks](transcript.json)

## What is deployed

The `rahro-platform` chart ([`deploy/helm/rahro-platform`](../../deploy/helm/rahro-platform)) runs these components:

- two Go gateway replicas
- two mock providers
- Redis
- Postgres as a StatefulSet with a 1 GiB PVC
- the mock backend, the MCP server and the agent API

Images are loaded with `kind load docker-image` and never pulled. Every container has CPU and memory requests and limits, readiness and liveness probes, a read-only root filesystem and a non-root user. The Python services also have a startup probe. The backend and API wait in an init container until Postgres accepts TCP. Secrets come from a Secret built from values (local demo credentials). Deployments use `maxUnavailable: 0, maxSurge: 1`.

**Outside the cluster:** Qdrant and the E5 model service (in-cluster policy answers use the lexical stand-in), Langfuse, Prometheus, Grafana and llama.cpp. No metrics-server is installed, so there is no HPA and no autoscaling claim.

**Environment note:** Docker Desktop's VM on this laptop exposes cgroup v1, and the kubelet in Kubernetes 1.35+ refuses cgroup v1 by default. The kind config sets `failCgroupV1: false`, a deprecated mode. The first `kind create` without it failed with `kubelet is configured to not run on a host using cgroup v1`.

## Smoke test inside the cluster (before and after the drill)

Through a port-forward to the `api` Service, with both demo passengers:

- a cited policy answer
- a ride read through MCP
- one ticket
- a refund paused for an operator
- **the API pod deleted during the pause** (the replacement was ready in 4.0 s and the conversation was still `waiting_for_approval`)
- the operator decision resuming the thread once
- another passenger's ride hidden
- a handoff ticket

The run after rollback repeated the flow with the second passenger and their own disputable ride.

## Failed rollout

1. `helm upgrade` (revision 2) pointed the gateway at a Redis host that does not exist. With quotas failing closed, the new pod's `/readyz` returned 503. The kubelet recorded `Readiness probe failed: HTTP probe failed with statuscode: 503`.
2. The Deployment showed `2 desired | 1 updated | 3 total | 2 available | 1 unavailable`. The old ReplicaSet kept 2/2 pods. The `gateway` endpoints listed only the two old pod IPs.
3. `helm upgrade --wait --timeout 90s` failed after **90.5 s** with `resource Deployment/default/gateway not ready`, and the revision was marked `failed`.
4. An in-cluster client called the `gateway` Service by DNS every 100 ms from before the upgrade until after recovery. **All 807 requests returned 200**, with 0 errors.
5. `helm rollback` returned the release to the deployed state. The rollout was ready **0.5 s** after the rollback command, because the old replicas had never been removed. The unready pod was terminated.

## Limits

- One node, so there are no node failures, zone spread or disruption budgets.
- No ingress controller. Access is through `kubectl port-forward` for the demo.
- The failure was a configuration error caught by readiness, the case `maxUnavailable: 0` protects against. A release that passes readiness but misbehaves would need canary analysis, which this setup does not have.
- Recovery time measures this local setup, not a production rollback.
