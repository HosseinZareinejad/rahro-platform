"""Gateway autoscaling drill on kind: HPA on CPU, driven by in-cluster k6 traffic.

    python -m scripts.hpa_drill --output results/phase6/hpa

Needs the `rahro` release (scripts.k8s_drill) and metrics-server
(kubectl apply -k deploy/metrics-server/base, or .../mirror when registry.k8s.io is blocked).

1. `helm upgrade` turns on the gateway HPA (min 2, max 6, 60% of the 100m CPU request).
2. A k6 pod sends a ramp to a constant arrival rate through the gateway Service.
3. Every 5 s the script records the HPA status, gateway pod CPU and ready endpoints,
   during the load and for a cool-down window after it, to observe scale-up and scale-down.
Autoscaling is claimed only if the replica count actually changed.
"""

import argparse
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from scripts.k8s_drill import CHART, CONTEXT, Transcript, tool

K6_IMAGE = "grafana/k6:1.2.0"
K6_SCRIPT = """
import http from 'k6/http';
import { check } from 'k6';
export const options = {
  discardResponseBodies: true,
  scenarios: { load: {
    executor: 'ramping-arrival-rate', startRate: 50, timeUnit: '1s',
    preAllocatedVUs: 200, maxVUs: 800,
    stages: [
      { target: __ENV.RATE * 1, duration: '60s' },
      { target: __ENV.RATE * 1, duration: __ENV.HOLD },
      { target: 0, duration: '10s' },
    ],
  } },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};
const body = JSON.stringify({ model: 'support-default', max_tokens: 16,
  messages: [{ role: 'user', content: 'hpa drill' }] });
const params = { headers: { 'Content-Type': 'application/json',
  Authorization: 'Bearer rahro-local-loadtest' } };
export default function () {
  const r = http.post('http://gateway:8080/v1/chat/completions', body, params);
  check(r, { ok: (res) => res.status === 200 });
}
export function handleSummary(data) { return { stdout: JSON.stringify(data) }; }
"""


def kubectl(*args: str, timeout: int = 60) -> str:
    result = subprocess.run(
        [tool("kubectl"), "--context", CONTEXT, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result.stdout


def sample(start: float) -> dict[str, Any]:
    hpa = json.loads(kubectl("get", "hpa", "gateway", "-o", "json") or "{}")
    status = hpa.get("status", {})
    cpu = None
    for metric in status.get("currentMetrics") or []:
        cpu = metric.get("resource", {}).get("current", {}).get("averageUtilization")
    pods = {}
    for line in kubectl("top", "pods", "-l", "app=gateway", "--no-headers").splitlines():
        name, millicores, *_ = line.split()
        pods[name] = millicores
    endpoints = json.loads(
        kubectl("get", "endpointslices", "-l", "kubernetes.io/service-name=gateway", "-o", "json")
        or "{}"
    )
    ready = sum(
        1
        for item in endpoints.get("items", [])
        for ep in item.get("endpoints") or []
        if ep.get("conditions", {}).get("ready")
    )
    return {
        "t_s": round(time.time() - start, 1),
        "current_replicas": status.get("currentReplicas"),
        "desired_replicas": status.get("desiredReplicas"),
        "cpu_utilization_pct": cpu,
        "ready_endpoints": ready,
        "pod_cpu": pods,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rate", type=int, default=600, help="target requests per second")
    parser.add_argument("--hold", default="180s")
    parser.add_argument("--cooldown", type=int, default=240, help="seconds observed after load")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    log = Transcript()

    log.run(
        "helm", "--kube-context", CONTEXT, "upgrade", "rahro", CHART,
        "--set", "gateway.autoscaling.enabled=true", "--wait", "--timeout", "5m",
    )  # fmt: skip
    log.run("kubectl", "--context", CONTEXT, "rollout", "status", "deploy/gateway")
    log.run("kubectl", "--context", CONTEXT, "get", "hpa", "gateway", "-o", "wide")
    for _ in range(24):  # the HPA needs a first metrics sample before it reports CPU
        if sample(time.time())["cpu_utilization_pct"] is not None:
            break
        time.sleep(5)

    log.run("kubectl", "--context", CONTEXT, "delete", "configmap", "hpa-k6", "--ignore-not-found")
    (args.output / "load.js").write_text(K6_SCRIPT.strip() + "\n", encoding="utf-8")
    log.run(
        "kubectl", "--context", CONTEXT, "create", "configmap", "hpa-k6",
        f"--from-file=load.js={args.output / 'load.js'}",
    )  # fmt: skip
    log.run("kubectl", "--context", CONTEXT, "delete", "pod", "hpa-k6", "--ignore-not-found")
    overrides = {
        "spec": {
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "k6",
                    "image": K6_IMAGE,
                    "imagePullPolicy": "Never",
                    "args": ["run", "--quiet", "-e", f"RATE={args.rate}", "-e",
                             f"HOLD={args.hold}", "/scripts/load.js"],
                    "volumeMounts": [{"name": "s", "mountPath": "/scripts"}],
                    "resources": {"requests": {"cpu": "500m"}, "limits": {"cpu": "4"}},
                }
            ],
            "volumes": [{"name": "s", "configMap": {"name": "hpa-k6"}}],
        }
    }  # fmt: skip

    timeline: list[dict[str, Any]] = []
    start = time.time()
    stop = threading.Event()

    def watch() -> None:
        while not stop.is_set():
            timeline.append(sample(start))
            print(json.dumps({k: v for k, v in timeline[-1].items() if k != "pod_cpu"}), flush=True)
            stop.wait(5)

    watcher = threading.Thread(target=watch)
    watcher.start()
    time.sleep(15)  # baseline before load
    load_started = round(time.time() - start, 1)
    log.run(
        "kubectl", "--context", CONTEXT, "run", "hpa-k6", f"--image={K6_IMAGE}",
        "--restart=Never", f"--overrides={json.dumps(overrides)}",
    )  # fmt: skip
    log.run(
        "kubectl", "--context", CONTEXT, "wait", "pod/hpa-k6",
        "--for=jsonpath={.status.phase}=Succeeded", "--timeout=900s", timeout=960,
    )  # fmt: skip
    load_ended = round(time.time() - start, 1)
    raw = kubectl("logs", "hpa-k6", timeout=120)
    summary_line = next(line for line in raw.splitlines()[::-1] if line.startswith("{"))
    k6 = json.loads(summary_line)
    time.sleep(args.cooldown)
    stop.set()
    watcher.join()
    log.run("kubectl", "--context", CONTEXT, "describe", "hpa", "gateway")
    log.run("kubectl", "--context", CONTEXT, "delete", "pod", "hpa-k6", "--wait=false")

    replicas = [s["current_replicas"] for s in timeline if s["current_replicas"] is not None]
    peak = max(replicas)
    first_scale = next(
        (s["t_s"] for s in timeline if (s["desired_replicas"] or 0) > replicas[0]), None
    )
    peak_at = next(s["t_s"] for s in timeline if s["current_replicas"] == peak)
    back_down = next(
        (s["t_s"] for s in timeline if s["t_s"] > peak_at and s["current_replicas"] == replicas[0]),
        None,
    )
    metrics = k6["metrics"]
    http_reqs = metrics["http_reqs"]["values"]
    report = {
        "hpa": {"min": 2, "max": 6, "target_cpu_pct_of_request": 60, "cpu_request": "100m"},
        "load": {
            "target_rps": args.rate,
            "hold": args.hold,
            "started_s": load_started,
            "ended_s": load_ended,
            "requests": http_reqs["count"],
            "achieved_rps": round(http_reqs["rate"], 1),
            "checks_passed_rate": metrics["checks"]["values"]["rate"],
            "http_req_failed_rate": metrics["http_req_failed"]["values"]["rate"],
            "dropped_iterations": metrics.get("dropped_iterations", {})
            .get("values", {})
            .get("count", 0),
            "latency_ms": {
                k: round(v, 2) for k, v in metrics["http_req_duration"]["values"].items()
            },
        },
        "observed": {
            "start_replicas": replicas[0],
            "peak_replicas": peak,
            "end_replicas": replicas[-1],
            "first_scale_up_decision_s_after_load_start": round(first_scale - load_started, 1)
            if first_scale is not None
            else None,
            "peak_reached_s_after_load_start": round(peak_at - load_started, 1),
            "back_to_min_s_after_load_end": round(back_down - load_ended, 1) if back_down else None,
            "max_cpu_utilization_pct": max((s["cpu_utilization_pct"] or 0) for s in timeline),
            "autoscaled": peak > replicas[0],
        },
    }
    (args.output / "timeline.json").write_text(json.dumps(timeline, indent=1), encoding="utf-8")
    (args.output / "k6-summary.json").write_text(json.dumps(k6, indent=1), encoding="utf-8")
    (args.output / "transcript.json").write_text(
        json.dumps({"steps": log.steps}, indent=1), encoding="utf-8"
    )
    (args.output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
