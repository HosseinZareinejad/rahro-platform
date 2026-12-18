"""Download pinned model artifacts with checksum verification and HTTP resume."""

import argparse
import hashlib
import json
import shutil
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.ranged_download import fetch_ranges

ROOT = Path(__file__).resolve().parents[1]


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(target: Path, url: str, expected: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and digest(target) == expected:
        print(f"verified {target.name} ({target.parent.name})", flush=True)
        return
    temp = target.with_suffix(target.suffix + ".part")
    for attempt in range(10):
        size = temp.stat().st_size if temp.exists() else 0
        headers = {"Accept-Encoding": "identity", "User-Agent": "Rahro-model-fetch/1"}
        request_url = url
        if size:
            headers["Range"] = f"bytes={size}-"
            request_url += f"?resume={size}"
        try:
            with urllib.request.urlopen(
                urllib.request.Request(request_url, headers=headers), timeout=35
            ) as response:
                resumed = response.status == 206 and response.headers.get(
                    "Content-Range", ""
                ).startswith(f"bytes {size}-")
                if response.status != 200 and not resumed:
                    raise OSError("unexpected response to model download")
                remaining = response.headers.get("Content-Length")
                start = size if resumed else 0
                with temp.open("ab" if resumed else "wb") as stream:
                    shutil.copyfileobj(response, stream, length=1 << 20)
                if remaining is not None and temp.stat().st_size != start + int(remaining):
                    raise OSError("incomplete model response")
            if digest(temp) != expected:
                temp.unlink()
                raise OSError("model checksum mismatch")
            temp.replace(target)
            print(f"verified {target.name} ({target.parent.name})", flush=True)
            return
        except (OSError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 404, 416) and size:
                if digest(temp) == expected:
                    temp.replace(target)
                    print(f"verified {target.name} ({target.parent.name})", flush=True)
                    return
                # Range support can vary across CDN targets. Restart without changing the model pin.
                temp.unlink(missing_ok=True)
            if attempt == 9:
                raise RuntimeError(
                    f"Unable to download {target.parent.name}/{target.name}"
                ) from exc
            print(
                f"retry {target.parent.name}/{target.name} after {type(exc).__name__}", flush=True
            )
            time.sleep(min(2**attempt, 12))


def main() -> None:
    lock = json.loads((ROOT / "data/model-lock.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="*", metavar="MODEL")
    args = parser.parse_args()
    if invalid := set(args.models) - set(lock):
        parser.error(
            f"unknown model(s) {', '.join(sorted(invalid))}. Choose from {', '.join(lock)}"
        )

    def fetch_model(name: str) -> None:
        model = lock[name]
        for file in model["files"]:
            target = ROOT / ".models" / name / file["name"]
            url = (
                f"https://huggingface.co/{model['repo']}/resolve/{model['revision']}/{file['path']}"
            )
            if file["bytes"] >= 32 << 20:
                fetch_ranges(target, url, file["sha256"], file["bytes"])
            else:
                fetch(target, url, file["sha256"])

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(fetch_model, args.models or ["e5", "minilm", "bge"]))


if __name__ == "__main__":
    main()
