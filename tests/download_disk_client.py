"""Stream one gateway download to disk in a separate local test process."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from threading import Event
from time import perf_counter

from browser_memory import resident_bytes

CHUNK_BYTES = 1024 * 1024


def download(fixture):
    size = fixture["size"]
    etag = f'"{fixture["sha256"]}"'
    path = Path(fixture["destination"])

    def transfer(output, start, count, *, range_validator=None):
        headers = {"Cookie": fixture["cookie"]}
        if range_validator is not None:
            headers.update({"Range": f"bytes={start}-", "If-Range": range_validator})
        with closing(HTTPConnection("127.0.0.1", fixture["port"], timeout=30)) as connection:
            connection.request("GET", fixture["route"], headers=headers)
            with connection.getresponse() as response:
                trace = response.getheader("X-Trace-Id")
                expected_status = 206 if range_validator else 200
                expected_length = size - start
                assert response.status == expected_status, (response.status, expected_status, trace)
                assert response.getheader("Accept-Ranges") == "bytes", trace
                assert response.getheader("Content-Length") == str(expected_length), trace
                assert response.getheader("ETag") == etag, trace
                if range_validator:
                    assert response.getheader("Content-Range") == f"bytes {start}-{size - 1}/{size}", trace
                while count:
                    chunk = response.read(min(CHUNK_BYTES, count))
                    if not chunk:
                        raise RuntimeError(f"Download was truncated with {count} bytes remaining, trace {trace}")
                    output.write(chunk)
                    count -= len(chunk)
                return response.getheader("ETag")

    stop = Event()
    client_pid, backend_pid = os.getpid(), fixture["backendPid"]

    def sample_memory():
        client_peak, backend_peak, samples = 0, 0, 0
        while True:
            client_peak = max(client_peak, resident_bytes(client_pid))
            backend_peak = max(backend_peak, resident_bytes(backend_pid))
            samples += 1
            if stop.wait(0.025):
                return {"clientPeak": client_peak, "backendPeak": backend_peak, "samples": samples}

    with ThreadPoolExecutor(max_workers=1) as executor:
        samples = executor.submit(sample_memory)
        started = perf_counter()
        try:
            if fixture["resumeAt"] is None:
                with path.open("wb") as output:
                    transfer(output, 0, size)
            else:
                with path.open("wb") as output:
                    validator = transfer(output, 0, fixture["resumeAt"])
                # The first connection was closed before EOF. Resume from the persisted bytes.
                offset = path.stat().st_size
                assert offset == fixture["resumeAt"], offset
                with path.open("ab") as output:
                    transfer(output, offset, size - offset, range_validator=validator)
            elapsed_ms = (perf_counter() - started) * 1000
        finally:
            stop.set()
        return {"elapsedMs": elapsed_ms, **samples.result()}


if __name__ == "__main__":
    print(json.dumps(download(json.load(sys.stdin))))
