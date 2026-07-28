import hashlib
import json
import unittest
from unittest import mock
from pathlib import Path

import run
import render_report


class FixtureTests(unittest.TestCase):
    def test_teardown_selects_every_client_profile(self):
        self.assertEqual(run.COMPOSE_ALL_PROFILES[-2:], ["--profile", "*"])

    def test_startup_socket_errors_are_retryable(self):
        adapter = run.Adapter("rustnzb")
        with mock.patch.object(run, "host_http_json", side_effect=ConnectionResetError), \
             mock.patch.object(run, "network_http_json", side_effect=ConnectionResetError):
            self.assertFalse(adapter.healthy())

    def test_nzbfast_uses_query_mode_and_name_file_field(self):
        adapter = run.Adapter("nzbfast")
        with mock.patch.object(adapter, "_json", return_value={"status": True}) as request:
            adapter.submit("fixture.nzb", b"fixture")
        url = request.call_args.args[0]
        body = request.call_args.kwargs["data"]
        self.assertIn("mode=addfile", url)
        self.assertIn(b'name="name"; filename="fixture.nzb"', body)

    def test_network_transport_uses_the_compose_service_endpoint(self):
        adapter = run.Adapter("rustnzb", "network")
        with mock.patch.object(run, "network_http_json", return_value={"version": "0.1.0"}) as request:
            self.assertTrue(adapter.healthy())
        self.assertEqual(request.call_args.args[0], "http://rustnzb:9090/api/status")

    def test_network_polling_resolves_the_proxy_once_then_uses_direct_docker_exec(self):
        response = mock.Mock(returncode=0, stdout=b'{"ok":true}', stderr=b"")
        with mock.patch.object(run, "command", return_value="proxy-id") as command, \
             mock.patch.object(run.subprocess, "run", return_value=response) as execute:
            run.NETWORK_PROXY_CONTAINER = None
            self.assertEqual(run.network_http_json("http://rustnzb:9090/api/status"), {"ok": True})
            self.assertEqual(run.network_http_json("http://rustnzb:9090/api/status"), {"ok": True})
        self.assertEqual(command.call_count, 1)
        self.assertEqual(execute.call_args.args[0][:4], ["docker", "exec", "-i", "proxy-id"])

    def test_rustnzb_configures_the_mock_server_after_startup(self):
        adapter = run.Adapter("rustnzb")
        with mock.patch.object(adapter, "_json", side_effect=[{"status": True}, {"status": True},
                                                                  {"max_active_downloads": 3}]) as request:
            adapter.configure_mock_server(6, 3)
        self.assertEqual(request.call_args_list[0].args[0], "http://127.0.0.1:19090/api/config/servers")
        self.assertEqual(request.call_args_list[0].kwargs["method"], "POST")
        self.assertEqual(json.loads(request.call_args_list[0].kwargs["data"])["connections"], 6)
        self.assertEqual(request.call_args_list[1].args[0], "http://127.0.0.1:19090/api/config/max-active-downloads")
        self.assertEqual(request.call_args_list[1].kwargs["method"], "PUT")
        self.assertEqual(json.loads(request.call_args_list[1].kwargs["data"])["max_active_downloads"], 3)

    def test_fixture_disk_measurement_does_not_shell_into_the_client(self):
        with mock.patch.object(run.Path, "is_dir", return_value=False), \
             mock.patch.object(run.subprocess, "run") as execute:
            self.assertEqual(run.fixture_disk_bytes("rustnzb"), 0)
        execute.assert_not_called()

    def test_config_install_uses_docker_copy_and_restart(self):
        with mock.patch.object(run, "command", side_effect=["fixture-id", None, None]) as command:
            run.install_client_config("nzbget", Path("/tmp/nzbget.conf"))
        self.assertEqual(command.call_args_list[1].args[0],
                         ["docker", "cp", "/tmp/nzbget.conf", "fixture-id:/config/nzbget.conf"])
        self.assertEqual(command.call_args_list[2].args[0], ["docker", "restart", "fixture-id"])

    def test_state_reset_runs_inside_active_client(self):
        with mock.patch.object(run, "command") as command:
            run.clear_client_state("sabnzbd")
        self.assertEqual(command.call_args.args[0][-3:],
                         ["sh", "-c", "rm -rf /downloads/* /config/data /data/* 2>/dev/null || true"])

    def test_controller_has_grace_for_final_file_move(self):
        source = (run.ROOT / "run.py").read_text()
        self.assertIn("Some clients add their history entry before the final atomic", source)

    def test_grace_period_bounds_elapsed_against_the_configured_timeout(self):
        # elapsed is a duration since `started`; it must be compared against
        # args.timeout, not against `deadline` (an absolute monotonic
        # timestamp), or the grace-period check is effectively always true.
        source = (run.ROOT / "run.py").read_text()
        self.assertIn("if not valid and elapsed < args.timeout:", source)

    def test_size_parser_accepts_binary_and_decimal_units(self):
        self.assertEqual(run.size_bytes("32MiB"), 32 * 1024 * 1024)
        self.assertEqual(run.size_bytes("2GB"), 2_000_000_000)

    def test_generated_nzb_uses_mock_server_contract(self):
        nzb = run.make_nzb("fixture", 1, 1_500_000, [123])
        self.assertIn(b"bench-1500000-f123-p1@nntp-client-bench", nzb)
        self.assertIn(b"bench-1500000-f123-p2@nntp-client-bench", nzb)
        self.assertIn(b'bytes="750000"', nzb)
        self.assertIn(b"&quot;fixture_f123.bin&quot;", nzb)

    def test_submitted_jobs_receive_distinct_article_namespaces(self):
        first = run.fixture_file_index("run", 1)
        self.assertEqual(first, run.fixture_file_index("run", 1))
        self.assertNotEqual(first, run.fixture_file_index("run", 2))

    def test_raw_expected_manifest_uses_sha256(self):
        expected = run.raw_expected_files(17, [4])
        self.assertEqual(expected[0]["size"], 17)
        self.assertEqual(len(expected[0]["sha256"]), 64)

    def test_fixture_nzb_uses_static_mock_article_namespace(self):
        nzb = run.make_fixture_nzb("fixture", [{"name": "payload.zip", "index": 2,
                                                   "size": 750_001, "parts": 2}])
        self.assertIn(b"fixture-fixture-f2-p1@nntp-client-bench", nzb)
        self.assertIn(b"fixture-fixture-f2-p2@nntp-client-bench", nzb)

    def test_validate_expected_files_matches_duplicate_content_one_to_one(self):
        # Two expected entries share identical content, but only one physical
        # actual file has that (size, sha256) - matched bytes must not double
        # count the single physical file against both expected entries.
        digest = hashlib.sha256(b"x").hexdigest()
        expected = [{"path": "a.bin", "size": 1, "sha256": digest},
                    {"path": "b.bin", "size": 1, "sha256": digest}]
        with mock.patch.object(run, "container_file_manifest",
                               return_value=[{"path": "/downloads/complete/a.bin", "size": 1, "sha256": digest}]):
            valid, matched, error = run.validate_expected_files("nzbget", expected)
        self.assertFalse(valid)
        self.assertEqual(matched, 1)
        self.assertIn("b.bin", error)

    def test_post_processing_templates_enable_requested_modes(self):
        sab = run.scenario_post_processing("archive-zip")
        self.assertEqual(sab["__SAB_PP__"], "2")
        direct = run.scenario_post_processing("direct-unpack")
        self.assertEqual(direct["__SAB_DIRECT_UNPACK__"], "1")
        par2 = run.scenario_post_processing("par2-high-loss")
        self.assertEqual(par2["__NZBGET_PAR_CHECK__"], "force")
        self.assertEqual(par2["__RUSTNZB_PP__"], "1")
        self.assertEqual(direct["__RUSTNZB_DIRECT_UNPACK__"], "true")

    def test_rustnzb_template_sets_queue_and_feature_controls(self):
        _, config = run.prepare_state("rustnzb", 20, "direct-unpack", 3)
        rendered = config.read_text()
        self.assertIn("connections = 20", rendered)
        self.assertIn("max_active_downloads = 3", rendered)
        self.assertIn("direct_unpack = true", rendered)
        self.assertIn("post_processing = 2", rendered)

    def test_container_stats_includes_cpu_memory_and_block_io(self):
        stats = '{"CPUPerc":"12.5%","MemUsage":"64MiB / 1GiB","BlockIO":"2MiB / 3MiB"}'
        with mock.patch.object(run, "command", side_effect=["fixture-id", stats]):
            observed = run.container_stats("rustnzb")
        self.assertEqual(observed.cpu_pct, 12.5)
        self.assertEqual(observed.memory_bytes, 64 * 1024**2)
        self.assertEqual(observed.block_read_bytes, 2 * 1024**2)
        self.assertEqual(observed.block_write_bytes, 3 * 1024**2)

    def test_process_stats_collector_reads_cpu_memory_and_io_without_docker_stats(self):
        with mock.patch("run.Path.read_text", side_effect=[
            "123 (rustnzb) S 0 0 0 0 0 0 0 0 0 0 0 0 20 10 0 0 0 0\n",
            "Name:\trustnzb\nVmRSS:\t64 kB\n",
            "read_bytes: 7\nwrite_bytes: 11\n",
        ]), mock.patch.object(run.time, "monotonic", return_value=10.0):
            observed = run.ProcessStatsCollector(123).sample()
        self.assertEqual(observed.memory_bytes, 64 * 1024)
        self.assertEqual(observed.block_read_bytes, 7)
        self.assertEqual(observed.block_write_bytes, 11)

    def test_profile_summary_reports_cpu_memory_working_disk_and_block_io(self):
        leg = run.Run("rustnzb", "raw", 1, 8, "now", 1024**2, 1, "succeeded", 2.0, 1024**2,
                      32 * 1024**2, 8 * 1024**2, peak_working_disk_bytes=64 * 1024**2,
                      profiling_mode="local-procfs")
        leg.samples = [run.Sample(0, "running", 0, 10, 16 * 1024**2, 1, 20, 2, 3),
                       run.Sample(2, "success", 0, 30, 32 * 1024**2, 2, 64, 7, 13)]
        row = run.summarise([leg])["summary"][0]
        self.assertEqual(row["peak_cpu_pct"], 30)
        self.assertEqual(row["avg_cpu_pct"], 20)
        self.assertEqual(row["peak_memory_mib"], 32)
        self.assertEqual(row["peak_working_disk_mib"], 64)
        self.assertEqual(row["block_write_mib"], 0)

    def test_summary_reports_p95_elapsed_and_throughput(self):
        legs = [run.Run("nzbget", "raw", index, 8, "now", 10 * 1024**2,
                        1, "succeeded", elapsed, 10 * 1024**2, 0, 0)
                for index, elapsed in enumerate((1.0, 2.0, 4.0, 8.0), start=1)]
        row = run.summarise(legs)["summary"][0]
        self.assertEqual(row["median_elapsed_s"], 3.0)
        self.assertEqual(row["p95_elapsed_s"], 7.4)
        self.assertEqual(row["median_mib_s"], 3.75)
        self.assertEqual(row["p95_mib_s"], 9.25)

    def test_api_validation_checks_read_only_contract_routes(self):
        adapter = run.Adapter("sabnzbd")
        with mock.patch.object(adapter, "_sab", side_effect=[{"version": "1"}, {"queue": {}}, {"history": {}}]):
            outcome = adapter.validate_api()
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["routes"], ["mode=version", "mode=queue", "mode=history"])

    def test_connection_limit_matrix_is_recorded_in_decision_report(self):
        report = render_report.render(
            {"runs": [{"client": "nzbget", "scenario": "raw", "connections": 50, "status": "succeeded"}],
             "summary": [{"scenario": "raw", "client": "nzbget", "connections": 50, "runs": 1, "passed": 1,
                          "median_elapsed_s": 1, "median_mib_s": 2, "peak_rss_mib": 3, "peak_disk_mib": 4}]}, "fixture.json")
        self.assertIn("Connection scaling", report)
        self.assertIn("50 connections", report)

    def test_html_report_retains_failed_legs_in_feature_coverage(self):
        report = render_report.render(
            {"generated_at": "2026-01-01T00:00:00Z", "arguments": {}, "summary": [],
             "runs": [{"client": "nzbget", "scenario": "raw", "round": 1,
                       "status": "timed_out", "elapsed_s": None, "payload_bytes": 0,
                       "error": "timeout"}]}, "fixture.json")
        self.assertIn("Feature coverage", report)
        self.assertIn("Failed", report)

    def test_html_report_uses_compact_decision_sections(self):
        report = render_report.render(
            {"runs": [{"client": "nzbget", "trace": [{"phase": "compose_up", "event": "finished",
                                                          "elapsed_s": 4.0, "duration_s": 3.2,
                                                          "detail": "start fixture"}],
                       "client_log_tail": "startup complete"}]}, "fixture.json")
        self.assertIn("Connection scaling", report)
        self.assertIn("PAR2 recovery", report)
        self.assertIn("Method and limits", report)
        self.assertNotIn("Detailed phase timeline", report)

    def test_controller_retains_trace_events_and_client_log_tails(self):
        source = (run.ROOT / "run.py").read_text()
        self.assertIn("class TraceEvent", source)
        self.assertIn('parser.add_argument("--trace"', source)
        self.assertIn("client_log_tail", source)
        self.assertIn("setup_elapsed_s", source)
        self.assertIn("benchmark_clock", source)

    def test_client_memory_limit_is_configured_per_compose_up(self):
        compose = (run.ROOT / "docker-compose.yml").read_text()
        self.assertEqual(compose.count("mem_limit: ${CLIENT_MEMORY_LIMIT:-0}"), 4)
        self.assertIn("api-proxy:", compose)

    def test_memory_limit_defaults_from_environment(self):
        self.assertIn('default=os.environ.get("CLIENT_MEMORY_LIMIT", "0")',
                      (run.ROOT / "run.py").read_text())

    def test_extended_matrix_defines_all_sizes_and_a_low_memory_leg(self):
        matrix = (Path(__file__).parents[1] / "scripts" / "run-extended-matrix.sh").read_text()
        self.assertIn("full_1g 1GiB 0", matrix)
        self.assertIn("full_5g 5GiB 0", matrix)
        self.assertIn("full_20g 20GiB 0", matrix)
        self.assertIn('lowmem_5g 5GiB "${LOW_MEMORY_LIMIT:-512MiB}"', matrix)
        self.assertIn('--memory-limit "$memory_limit"', matrix)
        self.assertIn('completed with failed or timed-out legs; retaining its artifact and continuing.', matrix)

    def test_quick_matrix_limits_the_current_cycle_to_one_and_five_gib(self):
        matrix = (Path(__file__).parents[1] / "scripts" / "run-quick-matrix.sh").read_text()
        self.assertIn("full_1g 1GiB", matrix)
        self.assertIn("full_5g 5GiB", matrix)
        self.assertNotIn("20GiB", matrix)
        self.assertNotIn("LOW_MEMORY_LIMIT", matrix)
        self.assertIn('--api-transport "${API_TRANSPORT:-network}"', matrix)

    def test_connection_matrix_covers_the_requested_limits(self):
        matrix = (Path(__file__).parents[1] / "scripts" / "run-connection-matrix.sh").read_text()
        self.assertIn("--connection-limits 8,20,50,100", matrix)


if __name__ == "__main__":
    unittest.main()
