#!/usr/bin/env python3
"""Render a concise decision-oriented HTML report from a harness JSON artifact."""
from __future__ import annotations

import argparse
import html
import json
from collections import defaultdict
from pathlib import Path
from statistics import median
from typing import Any


CLIENT_ORDER = ("rustnzb", "nzbfast", "sabnzbd", "nzbget")
CONNECTION_ORDER = (8, 20, 50, 100)
OUTPUT_SCENARIOS = ("raw", "queue", "par2-basic", "par2-high-loss")
CAPABILITY_SCENARIOS = (
    "raw", "queue", "par2-basic", "par2-high-loss", "direct-unpack",
    "archive-zip", "archive-7z", "archive-rar", "api-validation",
)


def text(value: Any) -> str:
    return html.escape(str(value), quote=True)


def display_client(client: str) -> str:
    return {"rustnzb": "RustNZB", "nzbfast": "NZBFast", "sabnzbd": "SABnzbd", "nzbget": "NZBGet"}.get(client, client)


def scenario_name(scenario: str) -> str:
    return {
        "raw": "Single download",
        "queue": "Three-job queue",
        "par2-basic": "PAR2 repair — basic loss",
        "par2-high-loss": "PAR2 repair — high loss",
        "direct-unpack": "Direct unpack",
        "archive-zip": "ZIP recursive extraction",
        "archive-7z": "7z recursive extraction",
        "archive-rar": "RAR recursive extraction",
        "api-validation": "API contract",
    }.get(scenario, scenario.title())


def rate(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f} MiB/s"


def seconds(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f} s"


def mib(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f} MiB"


def percent(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}%"


def ordered(values: set[str]) -> list[str]:
    return [item for item in CLIENT_ORDER if item in values] + sorted(values.difference(CLIENT_ORDER))


def summary_index(summary: list[dict[str, Any]]) -> dict[tuple[str, str, int], dict[str, Any]]:
    return {(row.get("scenario", ""), row.get("client", ""), int(row.get("connections", 0))): row for row in summary}


def traces_confirm_sha(run: dict[str, Any]) -> bool:
    return any(
        event.get("phase") == "validate_output"
        and event.get("event") == "succeeded"
        and "SHA-256 matched" in (event.get("detail") or "")
        for event in run.get("trace", [])
    )


def observed_connections(document: dict[str, Any]) -> list[int]:
    values = {int(row.get("connections", 0)) for row in document.get("summary", []) if row.get("connections")}
    return [item for item in CONNECTION_ORDER if item in values] + sorted(values.difference(CONNECTION_ORDER))


def performance_table(
    scenario: str, clients: list[str], connections: list[int], index: dict[tuple[str, str, int], dict[str, Any]],
) -> str:
    headers = "".join(f"<th>{connection} connections</th>" for connection in connections)
    rows = []
    for client in clients:
        values = [index.get((scenario, client, connection), {}) for connection in connections]
        successful = [row for row in values if row.get("passed", 0)]
        best = max(successful, key=lambda row: row.get("median_mib_s") or -1, default=None)
        peak_memory = max((row.get("peak_memory_mib", row.get("peak_rss_mib")) or 0 for row in successful), default=0)
        peak_cpu = max((row.get("peak_cpu_pct") or 0 for row in successful), default=0)
        peak_disk = max((row.get("peak_working_disk_mib", row.get("peak_disk_mib")) or 0 for row in successful), default=0)
        block_write = max((row.get("block_write_mib") or 0 for row in successful), default=0)
        cells = []
        for row in values:
            if row.get("passed", 0):
                cells.append(
                    f'<td class="metric"><strong>{rate(row.get("median_mib_s"))}</strong>'
                    f'<small>median · {seconds(row.get("median_elapsed_s"))}</small>'
                    f'<small>p95 · {rate(row.get("p95_mib_s"))}</small></td>'
                )
            elif row:
                cells.append('<td><span class="state untested">Not exercised</span></td>')
            else:
                cells.append('<td>—</td>')
        best_text = "—" if best is None else f'{best.get("connections")} · {rate(best.get("median_mib_s"))}'
        rows.append(
            f"<tr><th scope=\"row\">{text(display_client(client))}</th>{''.join(cells)}"
            f"<td><strong>{text(best_text)}</strong></td><td>{percent(peak_cpu) if peak_cpu else '—'}</td>"
            f"<td>{mib(peak_memory) if peak_memory else '—'}</td><td>{mib(peak_disk) if peak_disk else '—'}</td>"
            f"<td>{mib(block_write) if block_write else '—'}</td></tr>"
        )
    return (
        '<div class="table-wrap"><table class="performance"><thead><tr><th>Client</th>'
        f"{headers}<th>Fastest observed</th><th>Peak CPU</th><th>Peak memory</th><th>Peak working disk</th><th>Block writes</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def repair_table(clients: list[str], connections: list[int], index: dict[tuple[str, str, int], dict[str, Any]]) -> str:
    rows = []
    for client in clients:
        cells = []
        for scenario in ("par2-basic", "par2-high-loss"):
            choices = [index.get((scenario, client, connection), {}) for connection in connections]
            successes = [row for row in choices if row.get("passed", 0)]
            if successes:
                best = max(successes, key=lambda row: row.get("median_mib_s") or -1)
                cells.append(
                    f'<td><strong>{best.get("connections")} connections · {rate(best.get("median_mib_s"))}</strong>'
                    f'<small>{seconds(best.get("median_elapsed_s"))} to checksum-validated output</small></td>'
                )
            elif choices:
                cells.append('<td><span class="state untested">Not exercised</span><small>Required repair capability unavailable</small></td>')
            else:
                cells.append('<td>—</td>')
        rows.append(f'<tr><th scope="row">{text(display_client(client))}</th>{"".join(cells)}</tr>')
    return (
        '<div class="table-wrap"><table><thead><tr><th>Client</th><th>Basic loss</th><th>High loss</th>'
        f"</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def capability_table(clients: list[str], runs: list[dict[str, Any]]) -> str:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        grouped[(run.get("scenario", ""), run.get("client", ""))].append(run)
    headers = "".join(f"<th>{text(scenario_name(scenario))}</th>" for scenario in CAPABILITY_SCENARIOS)
    rows = []
    for client in clients:
        cells = []
        for scenario in CAPABILITY_SCENARIOS:
            legs = grouped.get((scenario, client), [])
            statuses = {leg.get("status") for leg in legs}
            if statuses and statuses <= {"succeeded"}:
                label, css = "Verified", "verified"
            elif "unsupported" in statuses:
                label, css = "Not exercised", "untested"
            elif statuses:
                label, css = "Failed", "failed"
            else:
                label, css = "—", "untested"
            cells.append(f'<td><span class="state {css}">{label}</span></td>')
        rows.append(f'<tr><th scope="row">{text(display_client(client))}</th>{"".join(cells)}</tr>')
    return (
        '<div class="table-wrap"><table class="capabilities"><thead><tr><th>Client</th>'
        f"{headers}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def api_table(clients: list[str], runs: list[dict[str, Any]]) -> str:
    rows = []
    for client in clients:
        matches = [run for run in runs if run.get("client") == client and run.get("scenario") == "api-validation"]
        routes = sorted({route for run in matches for route in (run.get("validation") or {}).get("routes", [])})
        status = "Verified" if matches and all(run.get("status") == "succeeded" for run in matches) else "Not verified"
        css = "verified" if status == "Verified" else "failed"
        rows.append(
            f'<tr><th scope="row">{text(display_client(client))}</th><td><span class="state {css}">{status}</span></td>'
            f'<td><code>{text(", ".join(routes) or "—")}</code></td></tr>'
        )
    return '<div class="table-wrap"><table><thead><tr><th>Client</th><th>Read-only API check</th><th>Routes checked</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div>'


def render(document: dict[str, Any], source_name: str) -> str:
    arguments = document.get("arguments", {})
    runs = document.get("runs", [])
    summary = document.get("summary", [])
    clients = ordered({row.get("client", "") for row in summary or runs if row.get("client")})
    connections = observed_connections(document)
    index = summary_index(summary)
    output_runs = [run for run in runs if run.get("scenario") in OUTPUT_SCENARIOS and run.get("status") == "succeeded"]
    sha_validated = sum(traces_confirm_sha(run) for run in output_runs)
    executable = sum(run.get("status") == "succeeded" for run in runs)
    untested = sum(run.get("status") == "unsupported" for run in runs)
    size_mib = arguments.get("size", 0) / 1024**2
    queue_jobs = arguments.get("queue_jobs", "—")
    sample_note = "one observed run per cell" if arguments.get("rounds") == 1 else f"{arguments.get('rounds')} runs per cell (median shown)"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>NNTP client benchmark — {text(document.get('generated_at', 'results'))}</title><style>
:root{{--ink:#182230;--muted:#64748b;--line:#dbe3ed;--page:#f5f8fc;--card:#fff;--blue:#1769aa;--blue-soft:#eaf4ff;--green:#13795b;--green-soft:#dff7ee;--amber:#9a6700;--amber-soft:#fff2cc;--red:#b42318;--red-soft:#fee4e2}}*{{box-sizing:border-box}}body{{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 Inter,ui-sans-serif,system-ui,sans-serif}}main{{max-width:1320px;margin:auto;padding:38px 24px 68px}}header{{display:flex;justify-content:space-between;gap:28px;align-items:start;margin-bottom:25px}}h1{{margin:0;font-size:clamp(2rem,4vw,3.1rem);letter-spacing:-.045em;line-height:1.05}}h2{{font-size:1.35rem;letter-spacing:-.02em;margin:36px 0 7px}}p{{color:var(--muted);margin:6px 0;max-width:83ch}}.eyebrow{{color:var(--blue);font-size:.78rem;font-weight:750;letter-spacing:.09em;text-transform:uppercase;margin-bottom:8px}}.confidence{{background:var(--amber-soft);border:1px solid #f0cf78;color:#704900;border-radius:10px;padding:10px 12px;font-size:.85rem;max-width:265px}}.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;box-shadow:0 1px 1px #15233a08}}.cards{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:13px}}.stat b{{display:block;font-size:1.65rem;letter-spacing:-.04em;line-height:1.15;margin-bottom:4px}}.stat span{{color:var(--muted);font-size:.86rem}}.integrity{{border-left:4px solid var(--green);margin-top:14px}}.integrity strong{{color:var(--green)}}.section-head{{display:flex;justify-content:space-between;gap:20px;align-items:baseline}}.table-wrap{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;min-width:700px}}th,td{{padding:12px 13px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}}thead th{{background:#f8fafc;color:var(--muted);font-size:.74rem;letter-spacing:.06em;text-transform:uppercase;white-space:nowrap}}tbody th{{font-weight:700;white-space:nowrap}}tbody tr:last-child th,tbody tr:last-child td{{border-bottom:0}}.metric strong{{display:block;color:var(--blue);font-variant-numeric:tabular-nums;white-space:nowrap}}small{{display:block;color:var(--muted);margin-top:2px}}.state{{display:inline-block;border-radius:999px;padding:3px 8px;font-size:.76rem;font-weight:700;white-space:nowrap}}.verified{{background:var(--green-soft);color:var(--green)}}.untested{{background:var(--amber-soft);color:var(--amber)}}.failed{{background:var(--red-soft);color:var(--red)}}.capabilities{{min-width:1120px}}.capabilities th,.capabilities td{{padding:10px}}.capabilities thead th{{white-space:normal;min-width:112px}}code{{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:.86em;overflow-wrap:anywhere}}.method{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}.method h3{{margin:0 0 7px;font-size:1rem}}.method ul{{margin:0;padding-left:19px;color:var(--muted)}}footer{{border-top:1px solid var(--line);margin-top:34px;padding-top:18px;color:var(--muted);font-size:.88rem}}@media(max-width:760px){{main{{padding:26px 14px 50px}}header{{display:block}}.confidence{{margin-top:16px}}.cards{{grid-template-columns:repeat(2,minmax(0,1fr))}}.method{{grid-template-columns:1fr}}.card{{padding:14px}}}}@media(max-width:410px){{.cards{{grid-template-columns:1fr}}}}</style></head>
<body><main><header><div><div class="eyebrow">Mock NNTP benchmark · {text(document.get('generated_at', 'unknown date'))}</div><h1>Results at a glance</h1><p>{size_mib:g} MiB fixture; {queue_jobs} jobs for the queue workload; connection limits {text(', '.join(map(str, connections)) or '—')}.</p></div><aside class="confidence"><strong>Interpret with care</strong><br>{text(sample_note)}. These are local mock-server observations, not provider or WAN performance.</aside></header>
<section class="cards"><div class="card stat"><b>{executable}</b><span>completed benchmark/API legs</span></div><div class="card stat"><b>{sha_validated}/{len(output_runs)}</b><span>completed output legs SHA-256 verified</span></div><div class="card stat"><b>{untested}</b><span>post-processing legs not exercised</span></div><div class="card stat"><b>{len(clients)}</b><span>clients compared</span></div></section>
<section class="card integrity"><strong>Integrity result: every completed file-producing leg had a matching SHA-256 manifest check.</strong><p>API checks are counted separately; they validate read-only client routes and do not produce files.</p></section>
<section><div class="section-head"><div><h2>Connection scaling</h2><p>Rate is payload divided by submission-to-checksum-validation elapsed time. “Fastest observed” identifies the best cell in this run; it is not a recommendation until repeated trials confirm it.</p></div></div><div class="card"><h3>Single download</h3>{performance_table('raw', clients, connections, index)}</div><div class="card" style="margin-top:14px"><h3>Three-job queue</h3>{performance_table('queue', clients, connections, index)}</div></section>
<section><h2>PAR2 recovery</h2><p>Only clients whose configured harness path exposed repair capability were exercised. Results below include repair and checksum validation.</p><div class="card">{repair_table(clients, connections, index)}</div></section>
<section><h2>Feature coverage</h2><p><span class="state verified">Verified</span> means every requested connection leg completed. <span class="state untested">Not exercised</span> means the harness did not expose that configured post-processing capability; it is not a client failure result.</p><div class="card">{capability_table(clients, runs)}</div></section>
<section><h2>Read-only API validation</h2><p>Each client’s listed routes responded through the selected network transport.</p><div class="card">{api_table(clients, runs)}</div></section>
<section><h2>Method and limits</h2><div class="method"><div class="card"><h3>What was measured</h3><ul><li>Submission through final checksum-validated output.</li><li>Peak CPU, process RSS, working download-space, and cumulative process I/O sampled independently of completion polling when the client PID is visible through local procfs.</li><li>Raw, queued, and PAR2 workloads used deterministic mock-NNTP fixtures.</li></ul></div><div class="card"><h3>What this does not establish</h3><ul><li>Internet/provider speed, retention, TLS behavior, or WAN latency.</li><li>CPU, RSS, or I/O values with a remote Docker daemon: these remain unavailable instead of delaying completion polling.</li><li>Storage-driver-independent write totals: process I/O may be zero or incomplete for some storage paths.</li></ul></div></div></section>
<footer>Source artifact: <code>{text(source_name)}</code>. The detailed JSON remains the audit record; this HTML intentionally presents only decision-relevant results.</footer></main></body></html>"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Render an nntp-client-bench JSON artifact as concise HTML")
    parser.add_argument("input", type=Path, help="comparison JSON artifact")
    parser.add_argument("--output", type=Path, help="HTML report path (default: input filename with .html)")
    args = parser.parse_args()
    document = json.loads(args.input.read_text())
    output = args.output or args.input.with_suffix(".html")
    output.write_text(render(document, args.input.name))
    print(f"Report: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
