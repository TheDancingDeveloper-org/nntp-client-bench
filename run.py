#!/usr/bin/env python3
"""A reproducible, mock-NNTP comparison harness for download clients.

Article payloads are generated deterministically from every message ID, so a
client's leg never depends on a provider, retained content, or server cache.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from xml.sax.saxutils import escape
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import median
from typing import Any

ROOT = Path(__file__).resolve().parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), "--project-directory", str(ROOT)]
# `down` only considers active Compose profiles.  Select every profile during
# teardown so a leg cannot leave a profile-gated client and its bind mount
# behind for the next leg.
COMPOSE_ALL_PROFILES = COMPOSE + ["--profile", "*"]
CLIENTS = ("rustnzb", "nzbfast", "sabnzbd", "nzbget")
SCENARIOS = ("raw", "queue", "par2-basic", "par2-high-loss", "direct-unpack", "archive-zip", "archive-7z", "archive-rar", "api-validation")
POST_PROCESSING_SCENARIOS = frozenset(SCENARIOS) - {"raw", "queue", "api-validation"}
CLIENT_CAPABILITIES = {
    # RustNZB has native PAR2 repair and archive handling; Direct Unpack is
    # exercised with a real RAR fixture rather than a misleading ZIP stand-in.
    "rustnzb": frozenset(SCENARIOS),
    "nzbfast": frozenset({"raw", "queue", "api-validation"}),
    # SABnzbd's Direct Unpack is RAR-volume specific.  Its ZIP path correctly
    # completes the download but leaves the archive intact, so report that
    # combination as unsupported instead of timing out waiting for extraction.
    "sabnzbd": frozenset({"raw", "queue", "par2-basic", "par2-high-loss", "api-validation"}),
    # The bundled NZBGet image reports ZIP/7z files as non-archive inputs in
    # this fixture, so extraction/direct-unpack scenarios are explicitly
    # unsupported until matching post-processing tooling is provisioned.
    "nzbget": frozenset({"raw", "queue", "par2-basic", "par2-high-loss", "api-validation"}),
}
ARTICLE_SIZE = 750_000
API = {
    "rustnzb": "http://127.0.0.1:19090",
    "sabnzbd": "http://127.0.0.1:18080",
    "nzbget": "http://127.0.0.1:16789",
    "nzbfast": "http://127.0.0.1:16790",
}
NETWORK_API = {
    "rustnzb": "http://rustnzb:9090",
    "sabnzbd": "http://sabnzbd:8080",
    "nzbget": "http://nzbget:6789",
    "nzbfast": "http://nzbfast:6789",
}
SAB_KEY = "0123456789abcdef0123456789abcdef"
NETWORK_PROXY_CONTAINER: str | None = None


def command(args: list[str], *, capture: bool = False, check: bool = True,
            env: dict[str, str] | None = None) -> str:
    command_env = os.environ.copy()
    command_env.update(env or {})
    result = subprocess.run(args, cwd=ROOT, text=True, capture_output=capture, env=command_env)
    if check and result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args)}\n{result.stderr}")
    return result.stdout.strip() if capture else ""


def host_http_json(url: str, *, method: str = "GET", data: bytes | None = None,
                   headers: dict[str, str] | None = None, timeout: int = 20) -> Any:
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def network_http_json(url: str, *, method: str = "GET", data: bytes | None = None,
                      headers: dict[str, str] | None = None, timeout: int = 20) -> Any:
    curl = ["curl", "--fail-with-body", "--silent", "--show-error", "--max-time", str(timeout), "-X", method]
    for name, value in (headers or {}).items():
        curl.extend(("-H", f"{name}: {value}"))
    if data is not None:
        curl.extend(("--data-binary", "@-"))
    curl.append(url)
    # Compose performs project discovery and service lookup for every command;
    # that can take seconds in a dev-container.  Resolve its disposable proxy
    # once per leg, then use Docker's direct exec for the poll hot path.
    global NETWORK_PROXY_CONTAINER
    if NETWORK_PROXY_CONTAINER is None:
        NETWORK_PROXY_CONTAINER = command(COMPOSE + ["ps", "-q", "api-proxy"], capture=True)
    if not NETWORK_PROXY_CONTAINER:
        raise urllib.error.URLError("api-proxy container is not running")
    result = subprocess.run(["docker", "exec", "-i", NETWORK_PROXY_CONTAINER, *curl], cwd=ROOT,
                            input=data, text=False, capture_output=True)
    if result.returncode:
        raise urllib.error.URLError(result.stderr.decode(errors="replace").strip())
    return json.loads(result.stdout.decode())


def multipart(fields: dict[str, str], file_name: str, contents: bytes, field: str = "nzbfile") -> tuple[bytes, str]:
    boundary = f"----benchcompare-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.extend((f"--{boundary}\r\n".encode(),
                       f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                       value.encode(), b"\r\n"))
    chunks.extend((f"--{boundary}\r\n".encode(),
                   f'Content-Disposition: form-data; name="{field}"; filename="{file_name}"\r\n'.encode(),
                   b"Content-Type: application/x-nzb\r\n\r\n", contents, b"\r\n",
                   f"--{boundary}--\r\n".encode()))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def size_bytes(value: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(b|kb|mb|gb|kib|mib|gib)?", value.lower())
    if not match:
        raise argparse.ArgumentTypeError(f"invalid size: {value}")
    number, suffix = match.groups()
    factors = {None: 1, "b": 1, "kb": 1000, "mb": 1000**2, "gb": 1000**3,
               "kib": 1024, "mib": 1024**2, "gib": 1024**3}
    return int(float(number) * factors[suffix])


def make_nzb(run_id: str, files: int, file_size: int, file_indices: list[int] | None = None) -> bytes:
    now = int(time.time())
    body = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<!DOCTYPE nzb PUBLIC "-//newzBin//DTD NZB 1.1//EN" "http://www.newzbin.com/DTD/nzb/nzb-1.1.dtd">',
            '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">']
    indices = file_indices if file_indices is not None else list(range(1, files + 1))
    if len(indices) != files:
        raise ValueError("file_indices length must match files")
    for index in indices:
        filename = f"{run_id}_f{index:03}.bin"
        parts = (file_size + ARTICLE_SIZE - 1) // ARTICLE_SIZE
        subject = escape(
            f'{filename} (1/{parts}) - "{filename}" yEnc (1/{parts})',
            {'"': "&quot;"},
        )
        body.extend((f'  <file poster="bench@benchcompare" date="{now}" subject="{subject}">',
                     "    <groups><group>alt.binaries.test</group></groups>", "    <segments>"))
        for part in range(1, parts + 1):
            length = min(ARTICLE_SIZE, file_size - (part - 1) * ARTICLE_SIZE)
            message_id = f"bench-{file_size}-f{index}-p{part}@nntp-client-bench"
            body.append(f'      <segment bytes="{length}" number="{part}">{message_id}</segment>')
        body.extend(("    </segments>", "  </file>"))
    body.append("</nzb>")
    return ("\n".join(body) + "\n").encode()


def make_fixture_nzb(run_id: str, files: list[dict[str, Any]]) -> bytes:
    """Build an NZB for materialised fixture files served by mock-nntp.

    The article namespace is per leg, while the actual article bytes live in
    ``fixtures/<run_id>``.  That permits intentional loss without weakening
    the deterministic raw scenario.
    """
    now = int(time.time())
    body = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<!DOCTYPE nzb PUBLIC "-//newzBin//DTD NZB 1.1//EN" "http://www.newzbin.com/DTD/nzb/nzb-1.1.dtd">',
            '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">']
    for item in files:
        filename, index, size, parts = item["name"], item["index"], item["size"], item["parts"]
        subject = escape(f'{filename} (1/{parts}) - "{filename}" yEnc (1/{parts})', {'"': "&quot;"})
        body.extend((f'  <file poster="bench@benchcompare" date="{now}" subject="{subject}">',
                     "    <groups><group>alt.binaries.test</group></groups>", "    <segments>"))
        for part in range(1, parts + 1):
            length = min(ARTICLE_SIZE, size - (part - 1) * ARTICLE_SIZE)
            message_id = f"fixture-{run_id}-f{index}-p{part}@nntp-client-bench"
            body.append(f'      <segment bytes="{length}" number="{part}">{message_id}</segment>')
        body.extend(("    </segments>", "  </file>"))
    body.append("</nzb>")
    return ("\n".join(body) + "\n").encode()


def combine_32(lo: int | float | None, hi: int | float | None) -> int:
    return int(lo or 0) + (int(hi or 0) << 32)


def fixture_file_index(run_id: str, job: int) -> int:
    """Use a deterministic-but-unique NNTP file index for every submitted NZB."""
    return int.from_bytes(hashlib.blake2s(f"{run_id}:{job}".encode(), digest_size=4).digest(), "big")


def raw_payload_bytes(file_size: int, file_index: int) -> bytes:
    """Mirror mock-nntp's xorshift payload generator for SHA-256 checking."""
    output = bytearray()
    parts = (file_size + ARTICLE_SIZE - 1) // ARTICLE_SIZE
    for part in range(1, parts + 1):
        length = min(ARTICLE_SIZE, file_size - (part - 1) * ARTICLE_SIZE)
        state = ((file_index * 0x517CC1B727220A95) + part) & ((1 << 64) - 1)
        state = (state * 0x6C62272E07BB0142) & ((1 << 64) - 1)
        state = max(state, 1)
        part_data = bytearray()
        while len(part_data) < length:
            state ^= (state << 13) & ((1 << 64) - 1)
            state ^= state >> 7
            state ^= (state << 17) & ((1 << 64) - 1)
            part_data.extend(state.to_bytes(8, "little"))
        output.extend(part_data[:length])
    return bytes(output)


def raw_expected_files(file_size: int, indices: list[int]) -> list[dict[str, Any]]:
    return [{"path": f"bench_f{index:06}.bin", "size": file_size,
             "sha256": hashlib.sha256(raw_payload_bytes(file_size, index)).hexdigest()}
            for index in indices]


class Adapter:
    def __init__(self, client: str, api_transport: str = "auto"):
        self.client = client
        self.url = API[client]
        self.network_url = NETWORK_API[client]
        self.api_transport = api_transport

    def _url(self, url: str) -> str:
        parsed = urllib.parse.urlsplit(url)
        base = urllib.parse.urlsplit(self.network_url)
        return urllib.parse.urlunsplit((base.scheme, base.netloc, parsed.path, parsed.query, parsed.fragment))

    def _json(self, url: str, *, method: str = "GET", data: bytes | None = None,
              headers: dict[str, str] | None = None, timeout: int = 20) -> Any:
        if self.api_transport != "network":
            try:
                return host_http_json(url, method=method, data=data, headers=headers, timeout=timeout)
            except (OSError, urllib.error.URLError, urllib.error.HTTPError, TimeoutError):
                if self.api_transport == "host":
                    raise
        return network_http_json(self._url(url), method=method, data=data, headers=headers, timeout=timeout)

    def _sab(self, **params: str) -> Any:
        params.update({"apikey": SAB_KEY, "output": "json"})
        url = f"{self.url}/api?{urllib.parse.urlencode(params)}"
        return self._json(url, headers={"Host": "localhost"})

    def _rpc(self, method: str, params: list[Any] | None = None) -> Any:
        payload = json.dumps({"jsonrpc": "2.0", "method": method,
                              "params": params or [], "id": 1}).encode()
        token = base64.b64encode(b"nzbget:benchmark-password").decode()
        response = self._json(f"{self.url}/jsonrpc", method="POST", data=payload,
                              headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"})
        if response.get("error"):
            raise RuntimeError(f"NZBGet RPC {method}: {response['error']}")
        return response["result"]

    def healthy(self) -> bool:
        try:
            if self.client == "rustnzb":
                self._json(f"{self.url}/api/status")
            elif self.client == "nzbget":
                self._rpc("version")
            else:
                self._sab(mode="version")
            return True
        except (OSError, urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, KeyError):
            return False

    def validate_api(self) -> dict[str, Any]:
        """Exercise the client API routes that the controller depends on.

        This is a contract check, not merely a liveness probe: it verifies
        authentication, a read-only status endpoint, and the accepted NZB
        submission shape without changing client state.
        """
        try:
            if self.client == "rustnzb":
                status = self._json(f"{self.url}/api/status")
                queue = self._json(f"{self.url}/api/queue")
                history = self._json(f"{self.url}/api/history")
                ok = isinstance(status, dict) and isinstance(queue, dict) and isinstance(history, dict)
                routes = ["/api/status", "/api/queue", "/api/history"]
            elif self.client == "nzbget":
                version = self._rpc("version")
                status = self._rpc("status")
                groups = self._rpc("listgroups", [0])
                ok = bool(version) and isinstance(status, dict) and isinstance(groups, list)
                routes = ["version", "status", "listgroups"]
            else:
                version = self._sab(mode="version")
                queue = self._sab(mode="queue")
                history = self._sab(mode="history", limit="1")
                ok = isinstance(version, dict) and isinstance(queue, dict) and isinstance(history, dict)
                routes = ["mode=version", "mode=queue", "mode=history"]
            return {"ok": ok, "routes": routes}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def submit(self, filename: str, nzb: bytes) -> None:
        if self.client == "rustnzb":
            body, content_type = multipart({}, filename, nzb)
            self._json(f"{self.url}/api/queue/add", method="POST", data=body,
                       headers={"Content-Type": content_type})
        elif self.client == "nzbget":
            answer = self._rpc("append", [filename, base64.b64encode(nzb).decode(), "", 0,
                                            False, False, "", 0, "SCORE", False, []])
            if not isinstance(answer, int) or answer <= 0:
                raise RuntimeError(f"NZBGet rejected NZB: {answer!r}")
        else:
            body, content_type = multipart({}, filename, nzb, field="name")
            response = self._json(f"{self.url}/api?{urllib.parse.urlencode({'mode': 'addfile', 'apikey': SAB_KEY, 'output': 'json'})}", method="POST", data=body,
                                  headers={"Content-Type": content_type, "Host": "localhost"})
            if response.get("status") is False:
                raise RuntimeError(f"{self.client} rejected NZB: {response}")

    def configure_mock_server(self, connections: int, max_active_downloads: int) -> None:
        """Apply the requested connection/queue settings to the mock leg."""
        if self.client == "rustnzb":
            server = {
                "id": "benchmark-mock",
                "name": "Benchmark synthetic NNTP",
                "host": "mock-nntp",
                "port": 119,
                "ssl": False,
                "ssl_verify": False,
                "username": "bench",
                "password": "bench",
                "connections": connections,
                "priority": 0,
                "enabled": True,
                "retention": 0,
                "pipelining": 1,
                "optional": False,
                "compress": False,
                "ramp_up_delay_ms": 0,
                "recv_buffer_size": 0,
                "proxy_url": None,
                "trusted_fingerprint": None,
                "connect_timeout_secs": 30,
            }
            response = self._json(f"{self.url}/api/config/servers", method="POST",
                                  data=json.dumps(server).encode(),
                                  headers={"Content-Type": "application/json"})
            if response.get("status") is not True:
                raise RuntimeError(f"rustnzb rejected mock server configuration: {response}")
            response = self._json(f"{self.url}/api/config/max-active-downloads", method="PUT",
                                  data=json.dumps({"max_active_downloads": max_active_downloads}).encode(),
                                  headers={"Content-Type": "application/json"})
            if response.get("status") is not True:
                raise RuntimeError(f"rustnzb rejected max active downloads setting: {response}")
            observed = self._json(f"{self.url}/api/config/max-active-downloads")
            if observed.get("max_active_downloads") != max_active_downloads:
                raise RuntimeError("rustnzb did not retain the requested max active downloads setting")

    def state(self, expected_jobs: int) -> tuple[str, float]:
        """Return (running|success|failed, reported download B/s)."""
        if self.client == "rustnzb":
            queue = self._json(f"{self.url}/api/queue")
            speed = float(queue.get("speed_bps", 0) or 0)
            if queue.get("jobs"):
                return "running", speed
            history = self._json(f"{self.url}/api/history").get("entries", [])
            if len(history) < expected_jobs:
                return "running", speed
            statuses = [str(item.get("status", "")).lower() for item in history[:expected_jobs]]
            return ("success" if all(s == "completed" for s in statuses) else "failed"), speed
        if self.client == "nzbget":
            status = self._rpc("status")
            speed = float(combine_32(status.get("DownloadRateLo", status.get("DownloadRate")), status.get("DownloadRateHi")))
            if self._rpc("listgroups", [0]):
                return "running", speed
            history = self._rpc("history", [False])
            if len(history) < expected_jobs:
                return "running", speed
            statuses = [str(item.get("Status", "")) for item in history[:expected_jobs]]
            return ("success" if all(s.startswith("SUCCESS") for s in statuses) else "failed"), speed
        queue = self._sab(mode="queue").get("queue", {})
        speed = float(queue.get("kbpersec", 0) or 0) * 1024
        if queue.get("slots"):
            return "running", speed
        history = self._sab(mode="history", limit=str(expected_jobs)).get("history", {}).get("slots", [])
        if len(history) < expected_jobs:
            return "running", speed
        statuses = [str(item.get("status", "")).upper() for item in history[:expected_jobs]]
        return ("success" if all(s == "COMPLETED" or s.startswith("SUCCESS") for s in statuses) else "failed"), speed


def parse_quantity(value: str) -> float:
    match = re.match(r"([0-9.]+)\s*([KMGTPE]?i?B)?", value or "")
    if not match:
        return 0.0
    number, unit = match.groups()
    units = {None: 1, "B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4,
             "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
    return float(number) * units.get(unit, 1)


@dataclass(frozen=True)
class ContainerStats:
    cpu_pct: float = 0.0
    memory_bytes: int = 0
    block_read_bytes: int = 0
    block_write_bytes: int = 0


class ProcessStatsCollector:
    """Sample a local container init process from procfs without using Docker."""

    def __init__(self, pid: int):
        self.pid = pid
        self._previous_cpu: int | None = None
        self._previous_time: float | None = None
        self._ticks_per_second = os.sysconf(os.sysconf_names["SC_CLK_TCK"])

    def sample(self) -> ContainerStats:
        root = Path("/proc") / str(self.pid)
        stat = (root / "stat").read_text().split()
        # Fields 14 and 15 are utime/stime, indexed from zero after splitting.
        cpu_ticks = int(stat[13]) + int(stat[14])
        now = time.monotonic()
        cpu_pct = 0.0
        if self._previous_cpu is not None and self._previous_time is not None:
            elapsed = now - self._previous_time
            if elapsed > 0:
                cpu_pct = (cpu_ticks - self._previous_cpu) / self._ticks_per_second / elapsed * 100
        self._previous_cpu, self._previous_time = cpu_ticks, now
        memory_bytes = 0
        for line in (root / "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                memory_bytes = int(line.split()[1]) * 1024
                break
        io_values: dict[str, int] = {}
        for line in (root / "io").read_text().splitlines():
            key, value = line.split(":", 1)
            io_values[key] = int(value.strip())
        return ContainerStats(cpu_pct, memory_bytes, io_values.get("read_bytes", 0),
                              io_values.get("write_bytes", 0))


def process_stats_collector(client: str) -> ProcessStatsCollector | None:
    """Resolve the local client PID before the comparison clock begins."""
    container_id = command(COMPOSE + ["ps", "-q", client], capture=True)
    if not container_id:
        return None
    pid = command(["docker", "inspect", "--format", "{{.State.Pid}}", container_id], capture=True,
                  check=False)
    try:
        collector = ProcessStatsCollector(int(pid))
        # Verify the controller can see this Docker daemon's procfs namespace.
        (Path("/proc") / str(collector.pid) / "stat").stat()
        return collector
    except (OSError, ValueError):
        return None


def parse_io(value: str) -> tuple[int, int]:
    """Parse Docker's cumulative ``read / write`` BlockIO field."""
    values = [int(parse_quantity(item.strip())) for item in (value or "").split("/")]
    parsed = (values + [0, 0])[:2]
    return parsed[0], parsed[1]


def container_stats(client: str) -> ContainerStats:
    container_id = command(COMPOSE + ["ps", "-q", client], capture=True)
    if not container_id:
        return ContainerStats()
    raw = command(["docker", "stats", "--no-stream", "--format", "{{json .}}", container_id], capture=True, check=False)
    try:
        stats = json.loads(raw)
        memory = str(stats.get("MemUsage", "")).split("/")[0].strip()
        block_read, block_write = parse_io(str(stats.get("BlockIO", "")))
        return ContainerStats(float(str(stats.get("CPUPerc", "0")).strip("%") or 0),
                              int(parse_quantity(memory)), block_read, block_write)
    except (json.JSONDecodeError, ValueError):
        return ContainerStats()


def fixture_disk_bytes(client: str, *, completed_only: bool = False) -> int:
    """Sample the disposable fixture's mounted download tree without Docker exec.

    A remote Docker daemon can make this path unavailable; in that case the
    result is zero and Docker BlockIO remains the disk activity metric.  The
    final output check still runs inside the client container and is therefore
    authoritative for pass/fail regardless of mount visibility.
    """
    root = ROOT / "state" / client / "downloads"
    if completed_only and client != "nzbfast":
        roots = [root / name for name in ("complete", "completed")]
    else:
        roots = [root]
    total = 0
    try:
        for directory in roots:
            if not directory.is_dir():
                continue
            for path in directory.rglob("*"):
                if path.is_file():
                    total += path.stat().st_size
    except OSError:
        return 0
    return total


@dataclass
class Sample:
    elapsed_s: float
    state: str
    reported_bps: float
    cpu_pct: float | None
    memory_bytes: int | None
    output_disk_bytes: int
    working_disk_bytes: int
    block_read_bytes: int
    block_write_bytes: int


@dataclass
class TraceEvent:
    elapsed_s: float
    phase: str
    event: str
    detail: str | None = None
    duration_s: float | None = None


@dataclass
class Run:
    client: str
    scenario: str
    round: int
    connections: int
    started_at: str
    input_bytes: int
    jobs: int
    status: str
    elapsed_s: float | None
    payload_bytes: int
    # Docker reports container memory usage, not process RSS.  The legacy field
    # name remains in the artifact for compatibility with schema v4 readers.
    peak_rss_bytes: int
    peak_disk_bytes: int
    peak_working_disk_bytes: int = 0
    peak_block_read_bytes: int = 0
    peak_block_write_bytes: int = 0
    profiling_mode: str | None = None
    samples: list[Sample] = field(default_factory=list)
    trace: list[TraceEvent] = field(default_factory=list)
    client_log_tail: str | None = None
    error: str | None = None
    validation: dict[str, Any] | None = None
    # This is diagnostic only.  `elapsed_s` remains the comparison metric and
    # begins at NZB submission, after all startup/configuration work completes.
    setup_elapsed_s: float | None = None


class ResourceProfiler:
    """Collect Docker resource samples without delaying completion polling."""

    def __init__(self, client: str, result: Run, interval: float):
        self.client = client
        self.result = result
        self.started: float | None = None
        self.interval = interval
        self._process_collector = process_stats_collector(client)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._state = "starting"
        self._reported_bps = 0.0
        self._thread = threading.Thread(target=self._run, name=f"{client}-resource-profiler", daemon=True)

    @property
    def profiling_mode(self) -> str:
        return "local-procfs" if self._process_collector else "fixture-only"

    def start(self, started: float) -> None:
        self.started = started
        self._thread.start()

    def observe(self, state: str, reported_bps: float) -> None:
        with self._lock:
            self._state = state
            self._reported_bps = reported_bps

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=max(2.0, self.interval * 2))

    def _sample(self) -> None:
        try:
            # Do not fall back to `docker stats` here.  With a remote daemon
            # and network API transport, that command serializes with
            # `docker exec` and would bias the completion clock again.
            stats = self._process_collector.sample() if self._process_collector else None
            output_disk = fixture_disk_bytes(self.client, completed_only=True)
            working_disk = fixture_disk_bytes(self.client)
            with self._lock:
                state, reported_bps = self._state, self._reported_bps
            self.result.samples.append(Sample(
                round(time.monotonic() - (self.started or time.monotonic()), 3), state, reported_bps,
                stats.cpu_pct if stats else None, stats.memory_bytes if stats else None,
                output_disk, working_disk,
                stats.block_read_bytes if stats else 0, stats.block_write_bytes if stats else 0,
            ))
            self.result.peak_rss_bytes = max(self.result.peak_rss_bytes, stats.memory_bytes if stats else 0)
            self.result.peak_disk_bytes = max(self.result.peak_disk_bytes, output_disk)
            self.result.peak_working_disk_bytes = max(self.result.peak_working_disk_bytes, working_disk)
            self.result.peak_block_read_bytes = max(self.result.peak_block_read_bytes, stats.block_read_bytes)
            self.result.peak_block_write_bytes = max(self.result.peak_block_write_bytes, stats.block_write_bytes)
        except Exception:
            # Profiling is diagnostic: a transient Docker metrics failure must
            # never change a client's benchmark outcome.
            return

    def _run(self) -> None:
        next_sample = time.monotonic()
        while not self._stop.is_set():
            self._sample()
            next_sample += self.interval
            self._stop.wait(max(0.0, next_sample - time.monotonic()))


def scenario_post_processing(scenario: str) -> dict[str, str]:
    rust = {
        "__RUSTNZB_PP__": "1" if scenario in {"par2-basic", "par2-high-loss"}
        else "2" if scenario in {"direct-unpack", "archive-zip", "archive-7z", "archive-rar"} else "0",
        "__RUSTNZB_DIRECT_UNPACK__": "true" if scenario == "direct-unpack" else "false",
    }
    if scenario in {"par2-basic", "par2-high-loss"}:
        return rust | {"__NZBGET_PAR_CHECK__": "force", "__NZBGET_DIRECT_UNPACK__": "no",
                "__NZBGET_UNPACK__": "yes", "__SAB_PP__": "3", "__SAB_DIRECT_UNPACK__": "0",
                "__SAB_UNRAR__": "0", "__SAB_UNZIP__": "1", "__SAB_7ZIP__": "1"}
    if scenario in {"direct-unpack", "archive-zip", "archive-7z", "archive-rar"}:
        return rust | {"__NZBGET_PAR_CHECK__": "manual", "__NZBGET_DIRECT_UNPACK__": "yes" if scenario == "direct-unpack" else "no",
                "__NZBGET_UNPACK__": "yes", "__SAB_PP__": "2",
                "__SAB_DIRECT_UNPACK__": "1" if scenario == "direct-unpack" else "0",
                "__SAB_UNRAR__": "1" if scenario == "archive-rar" else "0",
                "__SAB_UNZIP__": "1" if scenario in {"direct-unpack", "archive-zip"} else "0",
                "__SAB_7ZIP__": "1" if scenario == "archive-7z" else "0"}
    return rust | {"__NZBGET_PAR_CHECK__": "manual", "__NZBGET_DIRECT_UNPACK__": "no",
            "__NZBGET_UNPACK__": "no", "__SAB_PP__": "0", "__SAB_DIRECT_UNPACK__": "0",
            "__SAB_UNRAR__": "0", "__SAB_UNZIP__": "0", "__SAB_7ZIP__": "0"}


def prepare_state(client: str, connections: int, scenario: str = "raw",
                  queue_jobs: int = 1) -> tuple[Path, Path]:
    state = ROOT / "state" / client
    shutil.rmtree(state, ignore_errors=True)
    state.mkdir(parents=True)
    (state / "downloads").mkdir()
    template = ROOT / "configs" / ("nzbfast.json" if client == "nzbfast" else f"{client}.{'toml' if client == 'rustnzb' else 'ini' if client == 'sabnzbd' else 'conf'}")
    target = state / ("config.json" if client == "nzbfast" else "config.toml" if client == "rustnzb" else "sabnzbd.ini" if client == "sabnzbd" else "nzbget.conf")
    rendered = (template.read_text().replace("__CONNECTIONS__", str(connections))
                .replace("__RUSTNZB_MAX_ACTIVE_DOWNLOADS__", str(queue_jobs)))
    for token, value in scenario_post_processing(scenario).items():
        rendered = rendered.replace(token, value)
    target.write_text(rendered)
    if client == "nzbfast":
        (state / "watch").mkdir()
    return state / "downloads", target


def install_client_config(client: str, config: Path) -> None:
    """Copy configuration through Docker rather than relying on a host bind mount.

    Docker may be hosted outside the controller's mount namespace.  `docker cp`
    carries the generated fixture config to that daemon explicitly, then a
    restart makes clients that load config only at startup see it.
    """
    container_id = command(COMPOSE + ["ps", "-q", client], capture=True)
    if not container_id:
        raise RuntimeError(f"could not find {client} container to configure")
    destination = {
        "rustnzb": "/config/config.toml",
        "sabnzbd": "/config/sabnzbd.ini",
        "nzbget": "/config/nzbget.conf",
        "nzbfast": "/config/config.json",
    }[client]
    command(["docker", "cp", str(config), f"{container_id}:{destination}"])
    command(["docker", "restart", container_id])


def clear_client_state(client: str) -> None:
    """Clear the client's bind-mounted runtime state from Docker's namespace."""
    command(COMPOSE + ["exec", "-T", client, "sh", "-c",
                       "rm -rf /downloads/* /config/data /data/* 2>/dev/null || true"])


def build_fixture(run_id: str, scenario: str, size: int) -> dict[str, Any]:
    """Materialise a post-processing workload before the comparison clock."""
    output = command(COMPOSE + ["--profile", "tools", "run", "--build", "--rm", "fixture-builder",
                                "--run-id", run_id, "--scenario", scenario, "--size", str(size)], capture=True)
    for line in reversed(output.splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    raise RuntimeError("fixture-builder did not return a manifest")


def container_file_manifest(client: str) -> list[dict[str, Any]]:
    """Return recursive completed-file SHA-256s from the Docker-visible output."""
    output_paths = "/downloads" if client == "nzbfast" else "/downloads/complete /downloads/completed"
    script = (
        f"for root in {output_paths}; do [ -d \"$root\" ] || continue; "
        "find \"$root\" -type f -exec sh -c 'for path do "
        "size=$(wc -c < \"$path\"); sum=$(sha256sum \"$path\" | cut -d \" \" -f1); "
        "printf \"%s\\t%s\\t%s\\n\" \"$path\" \"$size\" \"$sum\"; done' sh {} +; done"
    )
    result = subprocess.run(COMPOSE + ["exec", "-T", client, "sh", "-c", script], cwd=ROOT,
                            text=True, capture_output=True)
    if result.returncode:
        raise RuntimeError(f"could not checksum client output: {result.stderr.strip()}")
    entries = []
    for line in result.stdout.splitlines():
        try:
            path, size, digest = line.split("\t", 2)
            entries.append({"path": path, "size": int(size), "sha256": digest})
        except ValueError:
            continue
    return entries


def validate_expected_files(client: str, expected: list[dict[str, Any]]) -> tuple[bool, int, str | None]:
    """Match each expected file against a distinct actual output file.

    Matching by (size, sha256) alone would let two expected entries with
    identical content both claim the same physical file, double-counting its
    bytes toward ``matched``.  Consuming actual entries as they are claimed
    keeps the count 1:1 with physical files.
    """
    available = Counter((entry["size"], entry["sha256"]) for entry in container_file_manifest(client))
    missing = []
    matched = 0
    for item in expected:
        key = (item["size"], item["sha256"])
        if available[key] > 0:
            available[key] -= 1
            matched += item["size"]
        else:
            missing.append(item)
    if missing:
        return False, matched, "missing SHA-256 verified output: " + ", ".join(item["path"] for item in missing)
    return True, matched, None


def average_cpu_pct(samples: list[Sample]) -> float | None:
    """Time-weight CPU samples so a delayed sample cannot dominate a run."""
    profiled = [sample for sample in samples if sample.cpu_pct is not None]
    if not profiled:
        return None
    if len(profiled) == 1:
        return profiled[0].cpu_pct
    total = 0.0
    duration = 0.0
    for previous, current in zip(profiled, profiled[1:]):
        span = max(0.0, current.elapsed_s - previous.elapsed_s)
        total += (previous.cpu_pct + current.cpu_pct) * span / 2
        duration += span
    return total / duration if duration else profiled[-1].cpu_pct


def percentile(values: list[float], fraction: float) -> float | None:
    """Return a linearly interpolated percentile for a non-empty sample set."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def profile_totals(samples: list[Sample]) -> tuple[int, int, float | None]:
    """Return counter deltas and observed duration for Docker block I/O samples."""
    if len(samples) < 2:
        return 0, 0, None
    first, last = samples[0], samples[-1]
    duration = max(0.0, last.elapsed_s - first.elapsed_s)
    return (max(0, last.block_read_bytes - first.block_read_bytes),
            max(0, last.block_write_bytes - first.block_write_bytes),
            duration if duration else None)


def wait_ready(adapter: Adapter, timeout: int) -> int:
    deadline = time.monotonic() + timeout
    attempts = 0
    while time.monotonic() < deadline:
        attempts += 1
        if adapter.healthy():
            return attempts
        time.sleep(1)
    raise TimeoutError(f"{adapter.client} did not become ready in {timeout}s")


def client_log_tail(client: str, lines: int) -> str:
    """Preserve recent client diagnostics in the result before fixture teardown."""
    if lines <= 0:
        return ""
    return command(COMPOSE + ["logs", "--no-color", "--tail", str(lines), client],
                   capture=True, check=False)


def run_once(client: str, scenario: str, round_no: int, args: argparse.Namespace) -> Run:
    global NETWORK_PROXY_CONTAINER
    NETWORK_PROXY_CONTAINER = None
    jobs = 1 if scenario == "raw" else args.queue_jobs
    result = Run(client, scenario, round_no, args.connections, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 args.size * jobs, jobs, "setup_failed", None, 0, 0, 0)
    timeline_started = time.monotonic()
    profiler: ResourceProfiler | None = None

    def trace(phase: str, event: str, detail: str | None = None,
              duration_s: float | None = None) -> None:
        elapsed = round(time.monotonic() - timeline_started, 3)
        result.trace.append(TraceEvent(elapsed, phase, event, detail,
                                       round(duration_s, 3) if duration_s is not None else None))
        if args.trace:
            suffix = f"; {detail}" if detail else ""
            timing = f" ({duration_s:.3f}s)" if duration_s is not None else ""
            print(f"  [trace +{elapsed:8.3f}s] {phase}: {event}{timing}{suffix}", flush=True)

    def phase(phase_name: str, detail: str, action: Any) -> Any:
        trace(phase_name, "started", detail)
        began = time.monotonic()
        try:
            value = action()
        except Exception as exc:
            trace(phase_name, "failed", str(exc), time.monotonic() - began)
            raise
        trace(phase_name, "finished", detail, time.monotonic() - began)
        return value

    try:
        trace("leg", "started", f"{scenario}; {jobs} job(s); {args.size * jobs} input bytes")
        if scenario not in CLIENT_CAPABILITIES[client]:
            result.status = "unsupported"
            result.error = f"{client} does not expose the required {scenario} post-processing capability"
            trace("capability", "unsupported", result.error)
            return result
        _, config = phase("prepare_state", "render client configuration",
                          lambda: prepare_state(client, args.connections, scenario,
                                                1 if scenario in POST_PROCESSING_SCENARIOS else jobs))
        run_id = f"bench_{scenario}_r{round_no}_{uuid.uuid4().hex[:8]}"
        phase("teardown_previous", "remove previous fixture", lambda: command(
            COMPOSE_ALL_PROFILES + ["down", "--volumes", "--remove-orphans"], check=False))
        fixture: dict[str, Any] | None = None
        expected: list[dict[str, Any]] = []
        if scenario in POST_PROCESSING_SCENARIOS:
            fixture = phase("build_fixture", f"create {scenario} recovery/extraction fixture",
                            lambda: build_fixture(run_id, scenario, args.size))
            expected = fixture["expected_files"]
            result.input_bytes = int(fixture["expected_bytes"])
            nzbs = [make_fixture_nzb(run_id, fixture["files"])]
            jobs = 1
            result.jobs = jobs
        else:
            indices = [fixture_file_index(run_id, job) for job in range(1, jobs + 1)]
            nzbs = phase("build_nzb", f"generate {jobs} deterministic NZB(s)", lambda: [
                make_nzb(f"{run_id}_j{job:03}", 1, args.size, [index])
                for job, index in enumerate(indices, start=1)
            ])
            expected = raw_expected_files(args.size, indices)
        phase("compose_up", f"start mock NNTP, API proxy, and {client}", lambda: command(
            COMPOSE + ["up", "--detach", "--build", "mock-nntp", "api-proxy", client],
            env={"CLIENT_MEMORY_LIMIT": args.memory_limit}))
        phase("clear_state", "remove client runtime data", lambda: clear_client_state(client))
        phase("install_config", "copy generated configuration and restart client", lambda: install_client_config(client, config))
        adapter = Adapter(client, args.api_transport)
        attempts = phase("wait_ready", f"API ready via {args.api_transport}",
                         lambda: wait_ready(adapter, args.ready_timeout))
        trace("wait_ready", "ready", f"after {attempts} probe(s)")
        phase("configure_server", f"configure mock NNTP with {args.connections} connections",
              lambda: adapter.configure_mock_server(args.connections, jobs))
        if scenario == "api-validation":
            result.validation = phase("api_validation", "validate authenticated status/queue/history routes",
                                      adapter.validate_api)
            result.status = "succeeded" if result.validation.get("ok") else "failed_validation"
            result.error = result.validation.get("error") if not result.validation.get("ok") else None
            result.elapsed_s = 0.0
            trace("api_validation", result.status, json.dumps(result.validation, sort_keys=True))
            return result
        profiler = ResourceProfiler(client, result, args.poll_interval)
        result.profiling_mode = profiler.profiling_mode
        started = time.monotonic()
        result.setup_elapsed_s = round(started - timeline_started, 3)
        trace("benchmark_clock", "started", "NZB submission through validated output; setup excluded")
        profiler.start(started)
        trace("submit", "started", f"submit {jobs} NZB(s)")
        for job, nzb in enumerate(nzbs, start=1):
            adapter.submit(f"{run_id}_j{job:03}.nzb", nzb)
            trace("submit", "job_submitted", f"job {job}/{jobs}")
        trace("submit", "finished", f"{jobs} NZB(s)", time.monotonic() - started)
        trace("download", "polling_started", f"interval {args.poll_interval}s")
        deadline = started + args.timeout
        last_state: str | None = None
        waiting_for_payload = False
        while time.monotonic() < deadline:
            state, speed = adapter.state(jobs)
            elapsed = time.monotonic() - started
            profiler.observe(state, speed)
            if state != last_state:
                trace("download", "state_changed", f"{last_state or 'initial'} -> {state}; "
                      f"{result.peak_disk_bytes} completed bytes observed")
                last_state = state
            if state != "running":
                if state != "success":
                    result.elapsed_s = round(elapsed, 3)
                    result.payload_bytes = result.peak_disk_bytes
                    result.status = "failed_validation"
                    result.error = "client reported a non-success terminal state"
                    trace("validate_output", result.status, result.error, elapsed)
                    return result
                valid, matched, validation_error = validate_expected_files(client, expected)
                result.payload_bytes = matched
                if not valid and elapsed < args.timeout:
                    # Some clients add their history entry before the final atomic
                    # move or post-processing output has become visible.
                    if not waiting_for_payload:
                        trace("validate_output", "waiting", validation_error)
                        waiting_for_payload = True
                    time.sleep(args.poll_interval)
                    continue
                result.elapsed_s = round(elapsed, 3)
                result.status = "succeeded" if valid else "failed_validation"
                result.error = validation_error
                trace("validate_output", result.status,
                      f"SHA-256 matched {matched}/{result.input_bytes} expected bytes", elapsed)
                return result
            time.sleep(args.poll_interval)
        result.status = "timed_out"
        result.error = f"no terminal state after {args.timeout}s"
        trace("download", "timed_out", result.error, args.timeout)
        return result
    except Exception as exc:  # Preserve a failed leg in the report instead of masking it.
        result.status = "error"
        result.error = str(exc)
        trace("leg", "failed", result.error)
        return result
    finally:
        if profiler is not None:
            profiler.stop()
        result.client_log_tail = client_log_tail(client, args.client_log_lines)
        trace("collect_logs", "finished", f"last {args.client_log_lines} client log line(s)")
        if not args.keep_containers:
            phase("teardown", "remove current fixture", lambda: command(
                COMPOSE_ALL_PROFILES + ["down", "--volumes", "--remove-orphans"], check=False))
        trace("leg", "finished", result.status)


def summarise(runs: list[Run]) -> dict[str, Any]:
    grouped: dict[tuple[str, str, int], list[Run]] = {}
    for run in runs:
        grouped.setdefault((run.scenario, run.client, run.connections), []).append(run)
    rows = []
    for (scenario, client, connections), legs in sorted(grouped.items()):
        passed = [leg for leg in legs if leg.status == "succeeded" and leg.elapsed_s is not None]
        timed = [leg for leg in passed if leg.elapsed_s and leg.elapsed_s > 0]
        local_profiled = [leg for leg in passed if leg.profiling_mode == "local-procfs"]
        cpu_values = [average_cpu_pct(leg.samples) for leg in local_profiled]
        cpu_values = [value for value in cpu_values if value is not None]
        peak_cpu = max((sample.cpu_pct or 0.0 for leg in local_profiled for sample in leg.samples), default=0.0)
        memory_values = [sample.memory_bytes for leg in local_profiled for sample in leg.samples
                         if sample.memory_bytes is not None]
        block_profiles = [profile_totals(leg.samples) for leg in local_profiled]
        block_read = max((item[0] for item in block_profiles), default=0)
        block_write = max((item[1] for item in block_profiles), default=0)
        block_rates = [write / duration for _, write, duration in block_profiles if duration]
        throughputs = [leg.input_bytes / leg.elapsed_s / 1024**2 for leg in timed]
        rows.append({"scenario": scenario, "client": client, "connections": connections, "runs": len(legs), "passed": len(passed),
                     "median_elapsed_s": round(median([leg.elapsed_s for leg in passed]), 3) if passed else None,
                     "p95_elapsed_s": round(percentile([leg.elapsed_s for leg in passed], 0.95), 3) if passed else None,
                     "median_mib_s": round(median(throughputs), 2) if throughputs else None,
                     "p95_mib_s": round(percentile(throughputs, 0.95), 2) if throughputs else None,
                     "peak_cpu_pct": round(peak_cpu, 2) if local_profiled else None,
                     "avg_cpu_pct": round(median(cpu_values), 2) if cpu_values else None,
                     "peak_memory_mib": round(max(memory_values) / 1024**2, 2) if memory_values else None,
                     "peak_working_disk_mib": round(max((leg.peak_working_disk_bytes for leg in passed), default=0) / 1024**2, 2),
                     "block_read_mib": round(block_read / 1024**2, 2) if local_profiled else None,
                     "block_write_mib": round(block_write / 1024**2, 2) if local_profiled else None,
                     "avg_block_write_mib_s": round(median(block_rates) / 1024**2, 2) if block_rates else None,
                     # Retain schema-v4 names for consumers of existing artifacts.
                     "peak_rss_mib": round(max((leg.peak_rss_bytes for leg in passed), default=0) / 1024**2, 2),
                     "peak_disk_mib": round(max((leg.peak_disk_bytes for leg in passed), default=0) / 1024**2, 2)})
    return {"summary": rows}


def write_results(runs: list[Run], args: argparse.Namespace) -> Path:
    destination = ROOT / "results"
    destination.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    path = destination / f"comparison_{stamp}.json"
    document = {"schema_version": 5, "harness": "nntp-client-bench", "arguments": vars(args),
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "runs": [asdict(run) for run in runs], **summarise(runs)}
    path.write_text(json.dumps(document, indent=2) + "\n")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="Mock-NNTP comparison harness for RustNZB, NZBFast, SABnzbd, and NZBGet")
    parser.add_argument("--clients", default=",".join(CLIENTS), help="comma-separated subset: " + ", ".join(CLIENTS))
    parser.add_argument("--scenarios", default="raw,queue", help="comma-separated: " + ", ".join(SCENARIOS))
    parser.add_argument("--size", type=size_bytes, default=size_bytes("512MiB"), help="payload size per NZB file (default: 512MiB)")
    parser.add_argument("--queue-jobs", type=int, default=3, help="NZBs in queue scenario (default: 3)")
    parser.add_argument("--connections", type=int, default=8, help="NNTP connections per client (default: 8)")
    parser.add_argument("--connection-limits", default=None,
                        help="comma-separated NNTP connection matrix (for example: 8,20,50,100); overrides --connections")
    parser.add_argument("--rounds", type=int, default=3, help="interleaved rounds; client order rotates (default: 3)")
    parser.add_argument("--timeout", type=int, default=900, help="per-leg terminal timeout in seconds")
    parser.add_argument("--ready-timeout", type=int, default=180, help="client ready timeout in seconds")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="metrics poll interval in seconds")
    parser.add_argument("--memory-limit", default=os.environ.get("CLIENT_MEMORY_LIMIT", "0"),
                        help="hard Docker memory limit for the active client container; 0 disables it (for example: 512MiB)")
    parser.add_argument("--api-transport", choices=("auto", "host", "network"), default="auto",
                        help="controller-to-client API route; auto falls back to the Compose network")
    parser.add_argument("--keep-containers", action="store_true", help="do not tear down final fixture")
    parser.add_argument("--trace", action=argparse.BooleanOptionalAction, default=True,
                        help="emit per-phase timing events to stdout (default: enabled)")
    parser.add_argument("--client-log-lines", type=int, default=200,
                        help="client log lines retained in each JSON artifact (0 disables retention)")
    args = parser.parse_args()
    selected = tuple(item.strip() for item in args.clients.split(",") if item.strip())
    scenarios = tuple(item.strip() for item in args.scenarios.split(",") if item.strip())
    if not selected or any(item not in CLIENTS for item in selected):
        parser.error("--clients must contain only: " + ", ".join(CLIENTS))
    if not scenarios or any(item not in SCENARIOS for item in scenarios):
        parser.error("--scenarios must contain only: " + ", ".join(SCENARIOS))
    if args.queue_jobs < 1 or args.connections < 1 or args.rounds < 1:
        parser.error("--queue-jobs, --connections, and --rounds must be positive")
    try:
        connection_limits = tuple(int(value.strip()) for value in args.connection_limits.split(",")) if args.connection_limits else (args.connections,)
    except ValueError:
        parser.error("--connection-limits must be comma-separated positive integers")
    if not connection_limits or any(value < 1 for value in connection_limits):
        parser.error("--connection-limits must contain positive integers")
    runs: list[Run] = []
    try:
        for connections in connection_limits:
            args.connections = connections
            for round_no in range(1, args.rounds + 1):
                offset = (round_no - 1) % len(selected)
                order = selected[offset:] + selected[:offset]
                for scenario in scenarios:
                    for client in order:
                        print(f"[{scenario}; {connections} connections; round {round_no}/{args.rounds}] {client}", flush=True)
                        leg = run_once(client, scenario, round_no, args)
                        print(f"  {leg.status}" + (f" in {leg.elapsed_s:.3f}s" if leg.elapsed_s is not None else f": {leg.error}"), flush=True)
                        runs.append(leg)
    finally:
        path = write_results(runs, args)
        print(f"Results: {path}")
    return 0 if runs and all(run.status == "succeeded" for run in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
