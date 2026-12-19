"""Failover drill between two real inference servers behind the gateway.

Requires: docker compose -p rahro-failover -f deploy/compose.failover.yaml up --build --wait
Usage:    python loadtest/failover_drill.py --out results/failover

Both providers are llama.cpp servers running the same Qwen2.5-1.5B GGUF on CPU.
The drill sends real Persian chat requests through the gateway while provider A
is killed and later restarted, then cuts A during a committed stream. Every
request is recorded. Standard library only.
"""

import argparse
import json
import os
import platform
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ["docker", "compose", "-p", "rahro-failover", "-f", str(ROOT / "deploy/compose.failover.yaml")]
GATEWAY = "http://127.0.0.1:8180"
DIRECT = {"llama-a": "http://127.0.0.1:8181", "llama-b": "http://127.0.0.1:8182"}
KEY = os.getenv("GATEWAY_KEY", "rahro-local-gateway")
PROMPTS = [
    "در یک جمله بگو هزینه لغو سفر چه زمانی گرفته می‌شود.",
    "در یک جمله بگو اگر وسیله‌ام در ماشین جا ماند چه کنم.",
    "در یک جمله بگو بازپرداخت چقدر طول می‌کشد.",
    "در یک جمله بگو چطور با پشتیبانی تماس بگیرم.",
]


def body(i: int, stream: bool = False, max_tokens: int = 24) -> bytes:
    return json.dumps(
        {
            "model": "support-default",
            "messages": [{"role": "user", "content": PROMPTS[i % len(PROMPTS)]}],
            "max_tokens": max_tokens,
            "temperature": 0,
            "stream": stream,
        }
    ).encode()


def post(i: int, timeout: float = 95) -> dict[str, object]:
    request = urllib.request.Request(
        f"{GATEWAY}/v1/chat/completions",
        data=body(i),
        method="POST",
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
    )
    start = time.monotonic()
    row: dict[str, object] = {"i": i}
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read())
            row |= {
                "status": response.status,
                "provider": response.headers.get("X-Gateway-Provider"),
                "text": payload["choices"][0]["message"]["content"],
                "completion_tokens": (payload.get("usage") or {}).get("completion_tokens"),
            }
    except urllib.error.HTTPError as exc:
        row |= {"status": exc.code, "error": exc.read().decode(errors="replace")[:200]}
    except Exception as exc:  # noqa: BLE001 - every client-side failure is a data point
        row |= {"status": 0, "error": repr(exc)[:200]}
    row["latency_s"] = round(time.monotonic() - start, 3)
    return row


def compose(*args: str) -> None:
    subprocess.run([*COMPOSE, *args], check=True, capture_output=True)


def metrics() -> dict[str, float]:
    text = urllib.request.urlopen(f"{GATEWAY}/metrics", timeout=5).read().decode()
    wanted = ("rahro_gateway_fallbacks_total", "rahro_gateway_circuit_transitions_total", "rahro_gateway_upstream_attempts_total")
    out = {}
    for line in text.splitlines():
        if line.startswith(wanted):
            name, value = line.rsplit(" ", 1)
            out[name] = float(value)
    return out


def wait_healthy(url: str, limit: float = 120) -> float:
    start = time.monotonic()
    while time.monotonic() - start < limit:
        try:
            if urllib.request.urlopen(f"{url}/health", timeout=2).status == 200:
                return time.monotonic() - start
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.25)
    raise TimeoutError(url)


def summary(rows: list[dict[str, object]]) -> dict[str, object]:
    ok = [r for r in rows if r.get("status") == 200]
    latencies = sorted(float(r["latency_s"]) for r in ok)  # type: ignore[arg-type]
    by_provider: dict[str, int] = {}
    for r in ok:
        by_provider[str(r["provider"])] = by_provider.get(str(r["provider"]), 0) + 1
    return {
        "requests": len(rows),
        "succeeded": len(ok),
        "failed": len(rows) - len(ok),
        "by_provider": by_provider,
        "latency_s": {
            "p50": round(statistics.median(latencies), 3) if latencies else None,
            "p95": round(latencies[int(0.95 * (len(latencies) - 1))], 3) if latencies else None,
            "max": latencies[-1] if latencies else None,
        },
    }


def outage(duration: float, kill_at: float, restart_at: float, workers: int) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    events: list[dict[str, object]] = []
    lock = threading.Lock()
    start = time.monotonic()
    counter = iter(range(10**9))

    def worker() -> None:
        while time.monotonic() - start < duration:
            with lock:
                i = next(counter)
            sent = time.monotonic() - start
            row = post(i)
            row["sent_s"] = round(sent, 3)
            with lock:
                rows.append(row)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    time.sleep(kill_at)
    compose("kill", "llama-a")
    events.append({"t_s": round(time.monotonic() - start, 3), "event": "llama-a killed (SIGKILL)"})
    time.sleep(max(0.0, restart_at - (time.monotonic() - start)))
    compose("start", "llama-a")
    events.append({"t_s": round(time.monotonic() - start, 3), "event": "llama-a container started"})
    loaded = wait_healthy(DIRECT["llama-a"])
    events.append({"t_s": round(time.monotonic() - start, 3), "event": f"llama-a healthy after {loaded:.1f}s"})
    for t in threads:
        t.join()
    rows.sort(key=lambda r: float(r["sent_s"]))  # type: ignore[arg-type]
    kill_t = float(events[0]["t_s"])  # type: ignore[arg-type]
    healthy_t = float(events[2]["t_s"])  # type: ignore[arg-type]
    during = [r for r in rows if kill_t <= float(r["sent_s"]) < healthy_t]  # type: ignore[arg-type]
    back = [r for r in rows if float(r["sent_s"]) >= healthy_t and r.get("provider") == "llama-a"]  # type: ignore[arg-type]
    first_back = min((float(r["sent_s"]) for r in back), default=None)  # type: ignore[arg-type]
    return {
        "workers": workers,
        "events": events,
        "overall": summary(rows),
        "before_kill": summary([r for r in rows if float(r["sent_s"]) < kill_t]),  # type: ignore[arg-type]
        "while_a_down": summary(during),
        "after_a_healthy": summary([r for r in rows if float(r["sent_s"]) >= healthy_t]),  # type: ignore[arg-type]
        "first_request_back_on_a_after_healthy_s": round(first_back - healthy_t, 3) if first_back else None,
        "rows": rows,
    }


def stream_cut() -> dict[str, object]:
    """Kill A after the stream is committed: the gateway must not switch providers."""
    request = urllib.request.Request(
        f"{GATEWAY}/v1/chat/completions",
        data=body(0, stream=True, max_tokens=200),
        method="POST",
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
    )
    chunks, done, error_events, killed_after = 0, False, [], None
    text = []
    start = time.monotonic()
    close_error = None
    with urllib.request.urlopen(request, timeout=95) as response:
        provider = response.headers.get("X-Gateway-Provider")
        lines = iter(response)
        while True:
            try:
                raw = next(lines)
            except StopIteration:
                break
            except Exception as exc:  # noqa: BLE001 - an abrupt close is the expected outcome
                close_error = repr(exc)[:200]
                break
            line = raw.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                continue
            event = json.loads(data)
            if "error" in event:
                error_events.append(event["error"])
                continue
            delta = (event.get("choices") or [{}])[0].get("delta", {}).get("content")
            if delta:
                chunks += 1
                text.append(delta)
            if chunks == 5 and killed_after is None:
                compose("kill", "llama-a")
                killed_after = round(time.monotonic() - start, 3)
    compose("start", "llama-a")
    wait_healthy(DIRECT["llama-a"])
    return {
        "provider": provider,
        "killed_after_s": killed_after,
        "content_chunks_received": chunks,
        "partial_text": "".join(text),
        "done_marker_seen": done,
        "terminal_error_events": error_events,
        "client_close_error": close_error,
        # Spec: never switch upstream after commit; end with an error or close without [DONE].
        "passed": provider == "llama-a" and not done,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--duration", type=float, default=120)
    parser.add_argument("--kill-at", type=float, default=25)
    parser.add_argument("--restart-at", type=float, default=70)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    direct = {}
    for name, url in DIRECT.items():
        models = json.loads(urllib.request.urlopen(f"{url}/v1/models", timeout=5).read())
        direct[name] = [m["id"] for m in models["data"]]
    for i in range(4):  # warm both servers through the gateway path and directly
        post(i)
    before = metrics()
    run = outage(args.duration, args.kill_at, args.restart_at, args.workers)
    after_outage = metrics()
    cut = stream_cut()
    report = {
        "host": platform.platform(),
        "providers": {"llama-a": "llama.cpp server, Qwen2.5-1.5B-Instruct Q4_K_M, CPU", "llama-b": "second llama.cpp server, same model"},
        "served_models": direct,
        "config": json.loads((ROOT / "deploy/gateway.failover.json").read_text(encoding="utf-8")),
        "outage": {k: v for k, v in run.items() if k != "rows"},
        "metrics_delta": {k: after_outage.get(k, 0) - before.get(k, 0) for k in after_outage},
        "stream_cut": cut,
    }
    (args.out / "requests.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in run["rows"]), encoding="utf-8"  # type: ignore[union-attr]
    )
    (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("outage", "stream_cut")}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
