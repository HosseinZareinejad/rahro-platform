"""Transfer large pinned weights in independently retryable byte ranges."""

import hashlib
import http.client
import shutil
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BLOCK = 12 << 20


def fetch_ranges(target: Path, url: str, expected: str, size: int, block: int = BLOCK) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and target.stat().st_size == size:
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == expected:
                print(f"verified {target.parent.name}/{target.name}", flush=True)
                return
    directory = target.parent / f".parts-{target.name}-{block}"
    directory.mkdir(exist_ok=True)
    starts = list(range(0, size, block))

    def transfer(start: int) -> Path:
        end = min(start + block, size) - 1
        path = directory / str(start)
        if path.is_file() and path.stat().st_size == end - start + 1:
            return path
        pending = path.with_suffix(".partial")
        for attempt in range(10):
            written = pending.stat().st_size if pending.exists() else 0
            begin = start + written
            if begin > end:
                pending.replace(path)
                return path
            request = urllib.request.Request(
                url,
                headers={
                    "Range": f"bytes={begin}-{end}",
                    "Accept-Encoding": "identity",
                    "User-Agent": "Rahro-model-fetch/1",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    if (
                        response.status != 206
                        or response.headers.get("Content-Range") != f"bytes {begin}-{end}/{size}"
                    ):
                        raise OSError("unexpected response to byte range")
                    with pending.open("ab") as stream:
                        shutil.copyfileobj(response, stream, length=256 << 10)
                if pending.stat().st_size != end - start + 1:
                    raise OSError("incomplete byte range")
                pending.replace(path)
                return path
            except (OSError, http.client.HTTPException) as exc:
                if attempt == 9:
                    raise RuntimeError(
                        f"Unable to download {target.parent.name}/{target.name} range {begin}-{end}"
                    ) from exc
                time.sleep(min(2**attempt, 12))
        raise RuntimeError("unreachable")

    completed = 0
    with ThreadPoolExecutor(max_workers=8) as workers:
        from concurrent.futures import as_completed

        for job in as_completed([workers.submit(transfer, start) for start in starts]):
            job.result()
            completed += 1
            if completed % 8 == 0 or completed == len(starts):
                print(
                    f"{target.parent.name}/{target.name}: {completed}/{len(starts)} parts",
                    flush=True,
                )
    temporary = target.with_suffix(target.suffix + ".assemble")
    digest = hashlib.sha256()
    with temporary.open("wb") as stream:
        for start in starts:
            with (directory / str(start)).open("rb") as part:
                while buffer := part.read(1 << 20):
                    stream.write(buffer)
                    digest.update(buffer)
    if temporary.stat().st_size != size or digest.hexdigest() != expected:
        temporary.unlink()
        raise ValueError(f"Checksum mismatch: {target.parent.name}/{target.name}")
    temporary.replace(target)
    for start in starts:
        (directory / str(start)).unlink()
    directory.rmdir()
    print(f"verified {target.parent.name}/{target.name}", flush=True)
