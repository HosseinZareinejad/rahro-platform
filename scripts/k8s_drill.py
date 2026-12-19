"""Smoke-test the Helm release on kind, then run a failed-rollout and rollback drill.

    python -m scripts.k8s_drill --output results/phase6

Steps (every command and its output are saved in transcript.json):
1. Chat smoke through a port-forward to the API Service: policy answer, ride lookup, one
   ticket, refund paused for an operator, API pod deleted during the pause, operator
   approval resumes the conversation, foreign ride hidden, handoff to the human queue.
2. Failed rollout: `helm upgrade` points the gateway at a Redis host that does not exist.
   New gateway pods never become ready (quotas fail closed). A background prober keeps
   calling the gateway the whole time and counts errors.
3. Inspect pods, endpoints and events, `helm rollback`, measure recovery, replay the smoke.
"""

import argparse
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

CONTEXT = "kind-rahro"
CHART = "deploy/helm/rahro-platform"
KEY_A = {"Authorization": "Bearer rahro-local-chat-a"}
KEY_B = {"Authorization": "Bearer rahro-local-chat-b"}
OPERATOR = {"Authorization": "Bearer rahro-local-operator"}
GATEWAY_KEY = {"Authorization": "Bearer rahro-local-gateway"}
TOOLS = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links"


def tool(name: str) -> str:
    return shutil.which(name) or str(TOOLS / f"{name}.exe")


class Transcript:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.start = time.time()

    def run(self, *args: str, check: bool = True, timeout: int = 300) -> str:
        began = time.time()
        result = subprocess.run(
            [tool(args[0]), *args[1:]], capture_output=True, text=True, timeout=timeout
        )
        output = (result.stdout + result.stderr).strip()
        self.steps.append(
            {
                "t": round(began - self.start, 1),
                "cmd": " ".join(args),
                "exit": result.returncode,
                "seconds": round(time.time() - began, 1),
                "output": output[-4000:],
            }
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"{' '.join(args)} failed: {output[-500:]}")
        return output

    def check(self, name: str, ok: bool, observed: Any) -> None:
        self.checks.append({"check": name, "passed": bool(ok), "observed": observed})
        print(("PASS " if ok else "FAIL ") + name, flush=True)


class PortForward:
    def __init__(self, service: str, local: int, remote: int) -> None:
        self.args = [
            tool("kubectl"),
            "--context",
            CONTEXT,
            "port-forward",
            f"svc/{service}",
            f"{local}:{remote}",
        ]
        self.url = f"http://127.0.0.1:{local}"
        self.proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> "PortForward":
        self.restart()
        return self

    def restart(self) -> None:
        self.stop()
        self.proc = subprocess.Popen(
            self.args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        for _ in range(60):
            try:
                if httpx.get(self.url + "/healthz", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        raise RuntimeError(f"port-forward to {self.args[-2]} did not become ready")

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(5)
            self.proc = None

    def __exit__(self, *exc: object) -> None:
        self.stop()


def chat(
    url: str, message: str, headers: dict[str, str], conversation: str | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {"message": message} | (
        {"conversation_id": conversation} if conversation else {}
    )
    response = httpx.post(
        url + "/chat",
        json=body,
        headers=headers | {"Idempotency-Key": uuid.uuid4().hex},
        timeout=60,
    )
    events = {}
    text = ""
    for block in response.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines:
            data = json.loads(lines["data"])
            events[lines["event"]] = data
            if lines["event"] == "token":
                text += data["delta"]
    return {"status": response.status_code, "events": events, "text": text}


def smoke(
    log: Transcript,
    api: PortForward,
    label: str,
    restart_api: bool,
    user: dict[str, str] = KEY_A,
    ride: str = "R1",
    foreign_ride: str = "R7",
    other: dict[str, str] = KEY_B,
) -> None:
    """One disputable ride per user, so each smoke run needs a ride not yet refunded."""
    policy = chat(api.url, "تا چند دقیقه بعد از قبول راننده لغو رایگانه؟", user)
    log.check(f"{label}: policy answer", "دو دقیقه" in policy["text"], policy["text"][:120])
    first = chat(api.url, f"برای سفر {ride} پول کم شده", user)
    conv = first["events"].get("meta", {}).get("conversation_id")
    log.check(
        f"{label}: ride read through MCP",
        first["events"].get("done", {}).get("tools") == ["get_ride"],
        first["text"][:160],
    )
    ticket = chat(api.url, "درخواست بررسی ثبت کن", user, conv)
    log.check(
        f"{label}: one ticket",
        ticket["events"].get("done", {}).get("outcome") == "ticket_created",
        ticket["text"][:120],
    )
    refund = chat(api.url, "درخواست بازگشت وجه بده", user, conv)
    approval = refund["events"].get("done", {}).get("approval_id")
    log.check(
        f"{label}: refund paused",
        refund["events"].get("done", {}).get("outcome") == "awaiting_approval",
        refund["text"][:120],
    )
    if restart_api:
        log.run("kubectl", "--context", CONTEXT, "delete", "pod", "-l", "app=api", "--wait=true")
        log.run(
            "kubectl", "--context", CONTEXT, "rollout", "status", "deployment/api", "--timeout=180s"
        )
        api.restart()
        state = httpx.get(f"{api.url}/conversations/{conv}", headers=user, timeout=10).json()
        log.check(
            f"{label}: approval wait survives API pod deletion",
            state.get("status") == "waiting_for_approval",
            state.get("status"),
        )
    pending = httpx.get(api.url + "/operator/approvals", headers=OPERATOR, timeout=10).json()[
        "approvals"
    ]
    item = next(a for a in pending if a["approval_id"] == approval)
    body = {k: item[k] for k in ("ride_id", "amount_toman", "policy_version")} | {
        "decision": "approve"
    }
    decided = httpx.post(
        f"{api.url}/operator/approvals/{approval}", json=body, headers=OPERATOR, timeout=60
    ).json()
    state = httpx.get(f"{api.url}/conversations/{conv}", headers=user, timeout=10).json()
    log.check(
        f"{label}: operator decision resumes once",
        decided.get("conversation_resumed") == "resumed"
        and state["approval"]["status"] == "approved",
        decided,
    )
    foreign = chat(api.url, f"جزئیات سفر {foreign_ride} رو بده", user)
    log.check(
        f"{label}: foreign ride hidden",
        foreign["events"].get("done", {}).get("outcome") == "ride_not_found",
        foreign["text"][:100],
    )
    handoff = chat(api.url, "می‌خوام با پشتیبان صحبت کنم", other)
    log.check(
        f"{label}: handoff ticket",
        bool(handoff["events"].get("handoff", {}).get("ticket_id")),
        handoff["events"].get("handoff"),
    )


PROBE = """
import json, time, urllib.request, urllib.error
body = json.dumps({"model": "support-default", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 8}).encode()
while True:
    req = urllib.request.Request("http://gateway:8080/v1/chat/completions", data=body, method="POST",
        headers={"Authorization": "Bearer rahro-local-gateway", "Content-Type": "application/json"})
    try:
        code = urllib.request.urlopen(req, timeout=5).status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except Exception:
        code = 0
    print(f"{time.time():.3f} {code}", flush=True)
    time.sleep(0.1)
"""


def start_prober(log: Transcript) -> None:
    """In-cluster client calling the gateway Service by DNS, so kube-proxy picks the pod."""
    log.run(
        "kubectl",
        "--context",
        CONTEXT,
        "delete",
        "pod",
        "gateway-prober",
        "--ignore-not-found",
        "--wait=true",
    )
    log.run(
        "kubectl",
        "--context",
        CONTEXT,
        "run",
        "gateway-prober",
        "--image=rahro/agent-api:local",
        "--image-pull-policy=Never",
        "--restart=Never",
        "--command",
        "--",
        "python",
        "-c",
        PROBE,
    )
    log.run(
        "kubectl",
        "--context",
        CONTEXT,
        "wait",
        "--for=condition=Ready",
        "pod/gateway-prober",
        "--timeout=60s",
    )


def prober_results(log: Transcript) -> list[tuple[float, int]]:
    out = subprocess.run(
        [tool("kubectl"), "--context", CONTEXT, "logs", "gateway-prober"],
        capture_output=True,
        text=True,
    ).stdout
    log.run("kubectl", "--context", CONTEXT, "delete", "pod", "gateway-prober", "--wait=false")
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            rows.append((float(parts[0]), int(parts[1])))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("results/local/phase6"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    log = Transcript()
    k = ["kubectl", "--context", CONTEXT]
    try:
        log.run(*k, "get", "nodes", "-o", "wide")
        log.run(*k, "get", "pods", "-o", "wide")
        with PortForward("api", 18000, 8000) as api:
            smoke(log, api, "initial", restart_api=True)
        revision = log.run("helm", "--kube-context", CONTEXT, "history", "rahro", "-o", "json")
        log.check(
            "release deployed",
            '"status":"deployed"' in revision.replace(" ", ""),
            json.loads(revision)[-1],
        )
        if True:  # the prober runs inside the cluster; no port-forward is involved
            start_prober(log)
            time.sleep(5)
            started = time.time()
            upgrade = log.run(
                "helm",
                "--kube-context",
                CONTEXT,
                "upgrade",
                "rahro",
                CHART,
                "--set",
                "gateway.redisAddr=redis-missing:6379",
                "--wait",
                "--timeout",
                "90s",
                check=False,
                timeout=200,
            )
            failed_at = time.time()
            log.check(
                "bad release fails to become ready",
                "failed" in upgrade.lower() or "timed out" in upgrade.lower(),
                upgrade[-300:],
            )
            pods = log.run(*k, "get", "pods", "-l", "app=gateway", "-o", "wide")
            log.run(*k, "get", "endpoints", "gateway", "-o", "wide")
            log.run(
                *k,
                "get",
                "events",
                "--field-selector",
                "involvedObject.kind=Pod",
                "--sort-by=.lastTimestamp",
            )
            log.run(*k, "describe", "deployment", "gateway")
            log.run("helm", "--kube-context", CONTEXT, "history", "rahro")
            rollback_start = time.time()
            log.run(
                "helm",
                "--kube-context",
                CONTEXT,
                "rollback",
                "rahro",
                "--wait",
                "--timeout",
                "180s",
                timeout=240,
            )
            log.run(*k, "rollout", "status", "deployment/gateway", "--timeout=180s")
            recovered = time.time()
            log.run(*k, "get", "pods", "-l", "app=gateway", "-o", "wide")
            log.run(*k, "get", "endpoints", "gateway", "-o", "wide")
            time.sleep(5)
            results = prober_results(log)
        during = [code for t, code in results if started <= t <= recovered]
        log.check(
            "old replicas served traffic during the failed rollout",
            bool(during) and all(code == 200 for code in during),
            {
                "probes": len(during),
                "non_200": sum(code != 200 for code in during),
                "pods_after_failure": pods,
            },
        )
        drill = {
            "failed_upgrade_seconds": round(failed_at - started, 1),
            "rollback_to_ready_seconds": round(recovered - rollback_start, 1),
            "probe_requests_total": len(results),
            "probe_non_200_total": sum(code != 200 for _, code in results),
            "probe_codes": sorted({code for _, code in results}),
        }
        log.check(
            "rollback restored the previous revision",
            '"status":"deployed"'
            in log.run("helm", "--kube-context", CONTEXT, "history", "rahro", "-o", "json").replace(
                " ", ""
            ),
            drill,
        )
        with PortForward("api", 18000, 8000) as api:
            smoke(log, api, "after rollback", False, KEY_B, "R7", "R1", KEY_A)
        log.run(*k, "get", "pods", "-o", "wide")
        log.run(*k, "top", "pods", check=False)
    finally:
        (args.output / "transcript.json").write_text(
            json.dumps(
                {"checks": log.checks, "steps": log.steps, "drill": locals().get("drill")},
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        failed = [c["check"] for c in log.checks if not c["passed"]]
        print(f"{len(log.checks) - len(failed)}/{len(log.checks)} checks passed")


if __name__ == "__main__":
    main()
