"""Run the phase 4 load, chaos and quota series and save raw k6 summaries.

Requires the deploy profile (docker compose -p rahro-gw -f deploy/compose.yaml up --wait).
Usage: python loadtest/run_phase4.py --out results/phase4 [--series paired,steps,...]
Uses only the standard library on the host; k6 runs in the pinned grafana/k6 image.
"""

import argparse
import json
import os
import platform
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NETWORK = "rahro-gw_default"
K6 = "grafana/k6:1.2.0"
GATEWAY = "http://gateway:8080/v1/chat/completions"
GATEWAY_2 = "http://gateway-2:8080/v1/chat/completions"
DIRECT = "http://mock-a:8081/v1/chat/completions"
LOADTEST_KEY = os.getenv("LOADTEST_KEY", "rahro-local-loadtest")
QUOTA_KEY = os.getenv("QUOTA_KEY", "rahro-local-quota-demo")
# Declared before the runs: a rate "meets budget" when, in the measured window,
# p99 <= 60 ms with a fixed 20 ms upstream delay, failures < 0.1% and no dropped iterations.
BUDGET = {"p99_ms": 60.0, "error_rate": 0.001, "dropped": 0}


def http_json(method: str, url: str, body: object | None = None) -> object:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read() or b"null")


def control(port: int, **behavior: object) -> None:
    http_json("POST", f"http://127.0.0.1:{port}/control", {"mode": "ok", "delay_ms": 20, "chunk_delay_ms": 20, "error_rate": 0} | behavior)


def prom(query: str) -> list[dict[str, object]]:
    url = "http://127.0.0.1:9090/api/v1/query?query=" + urllib.parse.quote(query)
    return http_json("GET", url)["data"]["result"]  # type: ignore[index]


def k6(out: Path, name: str, **env: str) -> dict[str, object]:
    out.mkdir(parents=True, exist_ok=True)
    args = ["docker", "run", "--rm", "--network", NETWORK, "-v", f"{ROOT / 'loadtest'}:/scripts:ro", "-v", f"{out}:/out"]
    for key, value in (env | {"OUT": f"/out/{name}.json"}).items():
        args += ["-e", f"{key}={value}"]
    args += [K6, "run", "--quiet", "--no-color", "/scripts/chat.js"]
    started = time.time()
    subprocess.run(args, check=True, capture_output=True, env=os.environ | {"MSYS_NO_PATHCONV": "1"})
    summary = json.loads((out / f"{name}.json").read_text())
    return digest(summary) | {"name": name, "env": {k: v for k, v in env.items() if "KEY" not in k}, "started_at": started}


def metric(summary: dict, name: str) -> dict:
    return summary["metrics"].get(name, {}).get("values", {})


def digest(summary: dict) -> dict[str, object]:
    duration = metric(summary, "http_req_duration{scenario:measure}")
    waiting = metric(summary, "http_req_waiting{scenario:measure}")
    reqs = metric(summary, "http_reqs{scenario:measure}")
    return {
        "requests": reqs.get("count"),
        "achieved_rps": round(reqs.get("rate", 0), 1),
        "ok_200": metric(summary, "http_reqs{scenario:measure,status:200}").get("count", 0),
        "status_429": metric(summary, "http_reqs{scenario:measure,status:429}").get("count", 0),
        "status_503": metric(summary, "http_reqs{scenario:measure,status:503}").get("count", 0),
        "failed_rate": metric(summary, "http_req_failed{scenario:measure}").get("rate"),
        "complete_rate": metric(summary, "checks{scenario:measure}").get("rate"),
        "dropped_iterations": metric(summary, "dropped_iterations{scenario:measure}").get("count", 0),
        "latency_ms": {k: round(v, 2) for k, v in duration.items()},
        "first_byte_ms": {k: round(v, 2) for k, v in waiting.items()},
    }


def meets(result: dict) -> bool:
    return (
        result["latency_ms"].get("p(99)", 1e9) <= BUDGET["p99_ms"]
        and (result["failed_rate"] or 0) < BUDGET["error_rate"]
        and result["dropped_iterations"] <= BUDGET["dropped"]
    )


def paired(out: Path) -> dict:
    runs = []
    for repeat in range(1, 4):
        for label, target, key in (("direct", DIRECT, ""), ("proxy", GATEWAY, LOADTEST_KEY)):
            result = k6(out, f"paired-{label}-{repeat}", TARGET=target, KEY=key, RATE="200", DURATION="30s")
            runs.append(result | {"path": label, "repeat": repeat})
            print(label, repeat, result["latency_ms"], flush=True)
    return {"rate": 200, "runs": runs}


def steps(out: Path, rates: tuple[int, ...] = (400, 800, 1600, 2400), tag: str = "step") -> dict:
    results = []
    for rate in rates:
        for label, target, key in (("direct", DIRECT, ""), ("proxy", GATEWAY, LOADTEST_KEY)):
            result = k6(out, f"{tag}-{label}-{rate}", TARGET=target, KEY=key, RATE=str(rate), DURATION="30s")
            results.append(result | {"path": label, "rate": rate, "meets_budget": meets(result)})
            print(label, rate, result["latency_ms"].get("p(99)"), result["dropped_iterations"], result["failed_rate"], flush=True)
    best = {path: max([r["rate"] for r in results if r["path"] == path and r["meets_budget"]] or [0]) for path in ("direct", "proxy")}
    return {"budget": BUDGET, "runs": results, "highest_rate_meeting_budget": best}


def steps_extra(out: Path) -> dict:
    """Repeat the 800 rps point and probe higher rates after the first sweep."""
    return steps(out, (800, 3200, 4800), "step2")


def steps_high(out: Path) -> dict:
    return steps(out, (6400, 8000), "step3")


def overhead(out: Path) -> dict:
    """Cumulative gateway-side overhead histogram (all single-attempt JSON requests so far)."""
    result = {}
    for q in (0.5, 0.9, 0.99):
        rows = prom(f"histogram_quantile({q}, sum by (le) (rahro_gateway_overhead_seconds_bucket))")
        result[f"p{int(q * 100)}_ms"] = round(float(rows[0]["value"][1]) * 1000, 3) if rows else None  # type: ignore[index]
    count = prom("sum(rahro_gateway_overhead_seconds_count)")
    result["samples"] = int(float(count[0]["value"][1])) if count else 0  # type: ignore[index]
    result["definition"] = "gateway receipt to response written, minus upstream request-sent to body-read; histogram bucket interpolation"
    return result


def streaming(out: Path) -> dict:
    runs = []
    for label, target, key in (("direct", DIRECT, ""), ("proxy", GATEWAY, LOADTEST_KEY)):
        result = k6(out, f"stream-{label}", TARGET=target, KEY=key, RATE="100", DURATION="30s", STREAM="1")
        runs.append(result | {"path": label})
        print("stream", label, result["first_byte_ms"], flush=True)
    return {"rate": 100, "chunk_delay_ms": 20, "runs": runs, "note": "first_byte_ms is k6 http_req_waiting, the time to the first SSE byte."}


def counter_sum(query: str) -> float:
    return sum(float(r["value"][1]) for r in prom(query))  # type: ignore[index]


def chaos(out: Path) -> dict:
    before = {q: counter_sum(q) for q in ("sum(rahro_gateway_fallbacks_total)", 'sum(rahro_gateway_upstream_attempts_total{provider="mock-a"})')}
    control(8081, error_rate=0.3)
    try:
        result = k6(out, "chaos-30pct", TARGET=GATEWAY, KEY=LOADTEST_KEY, RATE="200", DURATION="60s", WARMUP="5s")
    finally:
        control(8081)
    time.sleep(6)
    after = {q: counter_sum(q) for q in before}
    stats = http_json("GET", "http://127.0.0.1:8081/stats")
    return result | {
        "fallbacks": after["sum(rahro_gateway_fallbacks_total)"] - before["sum(rahro_gateway_fallbacks_total)"],
        "mock_a_attempts": after['sum(rahro_gateway_upstream_attempts_total{provider="mock-a"})']
        - before['sum(rahro_gateway_upstream_attempts_total{provider="mock-a"})'],
        "mock_a_injected_errors_total": stats["injected_errors"],  # type: ignore[index]
    }


def outage(out: Path) -> dict:
    timeline = []

    def watch(stop: threading.Event) -> None:
        while not stop.is_set():
            alerts = http_json("GET", "http://127.0.0.1:9090/api/v1/alerts")["data"]["alerts"]  # type: ignore[index]
            circuit = {r["metric"].get("instance", "") + "/" + r["metric"]["provider"]: r["value"][1] for r in prom("rahro_gateway_circuit_state")}  # type: ignore[index]
            timeline.append({"t": round(time.time(), 1), "alerts": [{"name": a["labels"]["alertname"], "state": a["state"]} for a in alerts], "circuit": circuit})
            stop.wait(5)

    stop = threading.Event()
    watcher = threading.Thread(target=watch, args=(stop,), daemon=True)
    watcher.start()
    events = []

    def inject() -> None:
        time.sleep(25)
        control(8081, mode="fail")
        events.append({"t": round(time.time(), 1), "event": "mock-a returns 503 for every request"})
        time.sleep(60)
        control(8081)
        events.append({"t": round(time.time(), 1), "event": "mock-a restored"})

    injector = threading.Thread(target=inject, daemon=True)
    injector.start()
    result = k6(out, "outage", TARGET=GATEWAY, KEY=LOADTEST_KEY, RATE="100", DURATION="120s", WARMUP="5s")
    injector.join()
    time.sleep(20)
    stop.set()
    watcher.join()
    fired = sorted({a["name"] for row in timeline for a in row["alerts"] if a["state"] == "firing"})
    return result | {"events": events, "timeline": timeline, "alerts_fired": fired}


def quota(out: Path) -> dict:
    shared = k6(out, "quota-two-replicas", TARGET=f"{GATEWAY},{GATEWAY_2}", KEY=QUOTA_KEY, RATE="10", DURATION="30s", WARMUP="1s")
    subprocess.run(["docker", "compose", "-p", "rahro-gw", "-f", str(ROOT / "deploy/compose.yaml"), "stop", "redis"], check=True, capture_output=True)
    try:
        time.sleep(2)
        ready = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "http://127.0.0.1:8080/readyz"], capture_output=True, text=True).stdout
        down = k6(out, "redis-down", TARGET=GATEWAY, KEY=LOADTEST_KEY, RATE="20", DURATION="10s", WARMUP="1s")
    finally:
        subprocess.run(["docker", "compose", "-p", "rahro-gw", "-f", str(ROOT / "deploy/compose.yaml"), "start", "redis"], check=True, capture_output=True)
    time.sleep(3)
    recovered = k6(out, "redis-recovered", TARGET=GATEWAY, KEY=LOADTEST_KEY, RATE="20", DURATION="10s", WARMUP="1s")
    return {
        "shared_quota": shared | {"rpm_limit": 60, "note": "bucket starts full (60) and refills 1/s"},
        "redis_down": down | {"readyz_status": ready, "on_error": "deny"},
        "redis_recovered": recovered,
    }


def environment() -> dict:
    def run(*args: str) -> str:
        try:
            return subprocess.run(args, capture_output=True, text=True).stdout.strip()
        except OSError:
            return "unknown"

    cpu = platform.processor()
    if os.name == "nt":
        cpu = run("powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor).Name") or cpu
    return {
        "host": platform.platform(),
        "cpu": cpu,
        "docker": run("docker", "version", "--format", "{{.Server.Version}}"),
        "docker_vm": run("docker", "info", "--format", "{{.NCPU}} CPUs, {{.MemTotal}} bytes"),
        "gateway_limits": "2 CPUs, 256 MiB per replica (compose deploy limits)",
        "upstream_delay_ms": 20,
        "k6": K6,
        "gateway_commit": run("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"),
        "note": "k6, both gateways, mocks, Redis and Prometheus share one laptop; results compare paths, not production capacity.",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=ROOT / "results/local/phase4")
    parser.add_argument("--series", default="paired,steps,streaming,chaos,outage,quota")
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    control(8081)
    control(8082)
    existing = out / "report.json"
    report = json.loads(existing.read_text()) if existing.exists() else {"environment": environment()}
    for series in args.series.split(","):
        print("==", series, flush=True)
        report[series] = globals()[series](out / "raw")
        if series == "overhead":
            report[series] = overhead(out)
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    import urllib.parse  # noqa: F401  (used by prom)

    main()
