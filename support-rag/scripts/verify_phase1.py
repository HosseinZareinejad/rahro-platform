"""Build and verify the actual Compose stack in an isolated project."""

import argparse
import json
import os
import platform
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {
    "normal": ("ok", "ok"),
    "failure": ("fail", "ok"),
    "stopped": ("ok", "ok"),
    "timeout": ("timeout", "ok"),
    "rate_limit": ("rate_limit", "ok"),
    "early_close": ("early_close", "ok"),
    "cut": ("cut", "ok"),
    "rejected": ("reject", "ok"),
    "exhausted": ("fail", "fail"),
    "all_timeout": ("timeout", "timeout"),
    "cancel": ("hang_after", "ok"),
}


def revision(path: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()


def verify(skip_build: bool, selected: list[str], output: Path | None) -> None:
    project = "rahro-phase1-check-" + uuid.uuid4().hex[:8]
    base = ["docker", "compose", "-p", project, "-f", str(ROOT / "compose.yaml")]
    env = dict(os.environ, CHAT_PUBLISH="127.0.0.1:", PYTHONIOENCODING="utf-8")
    results = []
    started = False

    def compose(
        *args: str, capture: bool = False, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            base + list(args),
            cwd=ROOT,
            env=env,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE if capture else None,
            check=check,
            timeout=300,
        )

    try:
        if not skip_build:
            compose("build", "mock-a", "gateway", "api")
        for case in selected:
            first, second = PROFILES[case]
            env.update(MOCK_A_MODE=first, MOCK_B_MODE=second)
            print(f"Checking {case}", flush=True)
            started = True
            compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "40")
            if case == "stopped":
                compose("stop", "mock-a")
            response = compose(
                "exec", "-T", "api", "python", "-m", "scripts.smoke", case, capture=True
            )
            result = json.loads(response.stdout)
            logs = compose("logs", "--no-color", "--no-log-prefix", "gateway", capture=True).stdout
            attempts = [
                log
                for line in logs.splitlines()
                if line.startswith("{")
                and (log := json.loads(line)).get("request_id") == result["trace_id"]
            ]
            if not attempts and case == "cancel":
                # The upstream increments its cancel counter just before gateway finishes logging.
                for _ in range(3):
                    logs = compose(
                        "logs", "--no-color", "--no-log-prefix", "gateway", capture=True
                    ).stdout
                    attempts = [
                        log
                        for line in logs.splitlines()
                        if line.startswith("{")
                        and (log := json.loads(line)).get("request_id") == result["trace_id"]
                    ]
                    if attempts:
                        break
            expected = ["mock-a", "mock-b"] if result.get("backup_attempted") else ["mock-a"]
            if [log.get("provider") for log in attempts] != expected:
                raise RuntimeError(
                    f"Expected trace-correlated attempts {expected} for {case}: {attempts}"
                )
            result["gateway_attempts"] = [
                {key: item[key] for key in ("provider", "outcome", "status", "elapsed_ms")}
                for item in attempts
            ]
            results.append(result)
            print(f"PASS {case} {result['trace_id']}", flush=True)
    except Exception:
        if started:
            compose("ps", "--all", check=False)
            compose("logs", "--tail", "40", check=False)
        raise
    finally:
        if started:
            compose("down", "--timeout", "5")
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        gateway_path = ROOT / os.environ.get("GATEWAY_CONTEXT", "../llm-gateway")
        versions = subprocess.check_output(
            ["docker", "version", "--format", "{{.Client.Version}} / {{.Server.Version}}"],
            text=True,
            timeout=10,
        ).strip()
        compose_version = subprocess.check_output(
            ["docker", "compose", "version", "--short"],
            text=True,
            timeout=10,
        ).strip()
        report = {
            "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
            "host": platform.platform(),
            "docker_client_server": versions,
            "docker_compose": compose_version,
            "source": {"support_rag": revision(ROOT), "llm_gateway": revision(gateway_path)},
            "checks": results,
        }
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{len(results)} live Compose checks passed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--case", action="append", choices=PROFILES)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(errors="backslashreplace")
    verify(args.skip_build, args.case or list(PROFILES), args.output)
