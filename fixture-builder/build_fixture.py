#!/usr/bin/env python3
"""Create deterministic post-processing fixtures for the mock NNTP server."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

ARTICLE_SIZE = 750_000


def deterministic_bytes(size: int, label: str) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < size:
        output.extend(hashlib.sha256(f"{label}:{counter}".encode()).digest())
        counter += 1
    return bytes(output[:size])


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(*args: str, cwd: Path) -> None:
    subprocess.run(args, cwd=cwd, check=True, stdout=subprocess.DEVNULL)


def make_payload(tree: Path, size: int, run_id: str) -> list[Path]:
    files = [
        tree / "nested" / "alpha.bin",
        tree / "nested" / "deeper" / "beta.bin",
        tree / "root.bin",
    ]
    sizes = [size // 2, size // 3, size - (size // 2) - (size // 3)]
    for index, (path, file_size) in enumerate(zip(files, sizes, strict=True), start=1):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(deterministic_bytes(max(file_size, 1), f"{run_id}:{index}"))
    return files


def archive(work: Path, archive_type: str) -> Path:
    if archive_type == "zip":
        target = work / "payload.zip"
        run("zip", "-q", "-r", str(target), "payload", cwd=work)
        return target
    if archive_type == "7z":
        target = work / "payload.7z"
        run("7z", "a", "-bd", "-t7z", str(target), "payload", cwd=work)
        return target
    command = os.environ.get("FIXTURE_RAR_CMD")
    if not command:
        raise RuntimeError("RAR fixture creation requires a licensed RAR writer; set FIXTURE_RAR_CMD in a custom fixture-builder image")
    target = work / "payload.rar"
    run(*[part.format(archive=target) for part in shlex.split(command)], cwd=work)
    return target


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--scenario", required=True,
                        choices=("par2-basic", "par2-high-loss", "direct-unpack", "archive-zip", "archive-7z", "archive-rar"))
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--fixtures", type=Path, default=Path("/fixtures"))
    args = parser.parse_args()

    root = args.fixtures / args.run_id
    shutil.rmtree(root, ignore_errors=True)
    work = root / "work"
    payload = work / "payload"
    articles = root / "articles"
    articles.mkdir(parents=True)
    payload_files = make_payload(payload, args.size, args.run_id)
    expected = [{"path": str(path.relative_to(payload)), "size": path.stat().st_size, "sha256": sha256(path)}
                for path in payload_files]

    if args.scenario.startswith("par2-"):
        data = work / "recovery.bin"
        data.write_bytes(deterministic_bytes(args.size, f"{args.run_id}:recovery"))
        expected = [{"path": "recovery.bin", "size": data.stat().st_size, "sha256": sha256(data)}]
        redundancy = "10" if args.scenario == "par2-basic" else "60"
        run("par2", "create", "-s750000", f"-r{redundancy}", "recovery.par2", "recovery.bin", cwd=work)
        delivered = sorted(work.glob("recovery.*"))
        loss_percent = 5 if args.scenario == "par2-basic" else 35
    else:
        # Direct Unpack is specifically a RAR-volume feature.  A ZIP fixture
        # only exercises ordinary post-download extraction and would make a
        # successful result claim the wrong feature.
        extension = "rar" if args.scenario == "direct-unpack" else args.scenario.removeprefix("archive-")
        delivered = [archive(work, extension)]
        loss_percent = 0

    files = []
    missing: list[str] = []
    for index, path in enumerate(delivered, start=1):
        content = path.read_bytes()
        name = path.name
        (articles / f"{index}.bin").write_bytes(content)
        (articles / f"{index}.name").write_text(name)
        parts = (len(content) + ARTICLE_SIZE - 1) // ARTICLE_SIZE
        if loss_percent:
            # Omit at least one stable, distributed whole yEnc part from the
            # primary data file only. PAR2 volume files remain available.
            missing_count = max(1, (parts * loss_percent + 99) // 100)
            for part in range(1, parts + 1):
                if index == 1 and (part - 1) * missing_count // parts != part * missing_count // parts:
                    missing.append(f"{index}:{part}")
        files.append({"index": index, "name": name, "size": len(content), "parts": parts})
    (articles / "missing.txt").write_text("\n".join(missing) + ("\n" if missing else ""))
    manifest = {
        "run_id": args.run_id,
        "scenario": args.scenario,
        "files": files,
        "expected_files": expected,
        "expected_bytes": sum(item["size"] for item in expected),
        "loss_percent": loss_percent,
    }
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    # The controller may not share Docker's bind-mount namespace, so stdout is
    # the authoritative handoff path for the compact fixture manifest.
    print(json.dumps(manifest, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
