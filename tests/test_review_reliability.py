import json
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import homelab_core as core


class PersistenceAndLlamaTests(unittest.TestCase):
    def test_failed_serialization_preserves_previous_energy_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "energy.json"
            original = '{"daily":{"2026-10-22":123}}'
            target.write_text(original)
            with patch.object(core, "_ENERGY_FILE", str(target)), \
                    patch.object(core.json, "dump", side_effect=OSError("fixture failure")), \
                    self.assertLogs(core._log, level="WARNING"):
                core._save_energy()
            self.assertEqual(target.read_text(), original)
            self.assertEqual(list(Path(tmp).iterdir()), [target])

    def test_failed_replace_preserves_file_and_success_commits_new_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "energy.json"
            target.write_text("old")
            with patch.object(core, "_ENERGY_FILE", str(target)), patch.object(core, "_energy_data", {"value": 1}):
                with patch.object(core.os, "replace", side_effect=OSError("fixture failure")), \
                        self.assertLogs(core._log, level="WARNING"):
                    core._save_energy()
                self.assertEqual(target.read_text(), "old")
                core._save_energy()
            self.assertEqual(json.loads(target.read_text()), {"value": 1})
            self.assertEqual(list(Path(tmp).iterdir()), [target])

    def test_llama_resets_are_detected_after_starting_from_zero(self):
        key = core._LLM_TRACKED[0]
        with patch.object(core, "_LLM_COUNTERS", {}):
            flags = [core._llm_restarted({key: n}) for n in (0, 100, 10, 20, 0)]
        self.assertEqual(flags, [False, False, True, False, True])

    def test_prometheus_parser_keys_labelled_and_plain_lines_by_metric_name(self):
        parsed = core._parse_prometheus(
            "# TYPE llamacpp:uptime_seconds gauge\n"
            "llamacpp:uptime_seconds 12.5\n"
            'vllm:generation_tokens_total{model_name="qwen3.8-flash-next-iq3_s"} 26362\n'
            "unclosed{a=\"x\n"
        )
        self.assertEqual(parsed, {"llamacpp:uptime_seconds": 12.5,
                                  "vllm:generation_tokens_total": 26362.0})

    def test_llama_response_omits_configured_url_and_raw_exceptions(self):
        secret_url = "https://user:fixture-secret@llama.invalid"
        metrics = Mock(text="llamacpp:tokens_predicted_total 10\n")
        slots = Mock(json=lambda: [])
        with patch.object(core, "LLAMA_SERVER_URL", secret_url), \
                patch.object(core, "LLAMA_BOLT_URL", ""), patch.object(core, "LLAMA_COMPANION_URL", ""), \
                patch.object(core.requests, "get", side_effect=[metrics, slots]):
            response = core.get_llama()
        self.assertNotIn("url", response)
        self.assertNotIn("fixture-secret", json.dumps(response))
        with patch.object(core, "LLAMA_SERVER_URL", secret_url), \
                patch.object(core, "LLAMA_BOLT_URL", ""), patch.object(core, "LLAMA_COMPANION_URL", ""), \
                patch.object(core.requests, "get", side_effect=OSError(secret_url)):
            self.assertEqual(core.get_llama(), {"error": "llama servers unreachable"})

    def test_llama_restart_clears_averages_and_suppresses_cross_process_deltas(self):
        key = core._LLM_TRACKED[0]
        metrics = Mock(text=f"{key} 10\n")
        slots = Mock(json=lambda: [])
        with patch.object(core, "LLAMA_SERVER_URL", "https://fixture.invalid"), \
                patch.object(core, "LLAMA_BOLT_URL", ""), patch.object(core, "LLAMA_COMPANION_URL", ""), \
                patch.object(core, "_LLM_COUNTERS", {key: 100}), \
                patch.object(core, "_LLM_LAST", {key: 100}), \
                patch.object(core, "_LLM_ACTIVE", {"name": "llama-server"}), \
                patch.object(core, "_LLM_AVG", {"gen": 42}), \
                patch.object(core.requests, "get", side_effect=[metrics, slots]), \
                patch.object(core, "_live_rate", return_value=None) as rate:
            result = core.get_llama()
            self.assertEqual(core._LLM_AVG, {})
        self.assertIsNone(result["gen_tps_avg"])
        self.assertTrue(all(call.args[0] == {} for call in rate.call_args_list))

    def test_vllm_prefill_excludes_prefix_cache_hits(self):
        # 500 prompt tokens arrived, 400 of them were cache hits → only 100
        # tokens of real prefill over 10 s of TTFT time = 10 t/s, not 90.
        cur = {"vllm:generation_tokens_total": 10, "vllm:prompt_tokens_total": 1600,
               "vllm:prefix_cache_hits_total": 900,
               "vllm:time_to_first_token_seconds_sum": 12.0}
        prev = {"vllm:prompt_tokens_total": 1100, "vllm:prefix_cache_hits_total": 500,
                "vllm:time_to_first_token_seconds_sum": 2.0}
        with patch.object(core, "_LLM_AVG", {}):
            stats = core._vllm_stats(cur, prev, "radiance-qwen4", 2.0)
        self.assertEqual(stats["prompt_tps"], 10.0)
        self.assertEqual(stats["prompt_tps_avg"], 10.0)

    def test_vllm_prefill_never_counts_cached_tokens_in_fallback(self):
        common = {"vllm:generation_tokens_total": 10}
        # fully cached window: every arriving prompt token was a hit → no rate
        cur = dict(common, **{"vllm:prompt_tokens_total": 1500,
                              "vllm:prefix_cache_hits_total": 1500,
                              "vllm:time_to_first_token_seconds_sum": 1.1})
        prev = dict(common, **{"vllm:prompt_tokens_total": 1000,
                               "vllm:prefix_cache_hits_total": 1000,
                               "vllm:time_to_first_token_seconds_sum": 1.0})
        with patch.object(core, "_LLM_AVG", {}):
            stats = core._vllm_stats(cur, prev, "radiance-qwen4", 2.0)
        self.assertIsNone(stats["prompt_tps"])
        self.assertIsNone(stats["prompt_tps_avg"])
        # cached prompt scheduled but first token not yet timed (ΔTTFT == 0):
        # the 1000 uncached tokens, never the 29000 hits, may yield a rate
        cur = {"vllm:prompt_tokens_total": 30000, "vllm:prefix_cache_hits_total": 29000,
               "vllm:time_to_first_token_seconds_sum": 5.0, "vllm:generation_tokens_total": 0}
        prev = {"vllm:prompt_tokens_total": 0, "vllm:prefix_cache_hits_total": 0,
                "vllm:time_to_first_token_seconds_sum": 5.0, "vllm:generation_tokens_total": 0}
        with patch.object(core, "_LLM_AVG", {}):
            stats = core._vllm_stats(cur, prev, "radiance-qwen4", 2.0)
        self.assertEqual(stats["prompt_tps"], 500.0)   # 1000 uncached / 2 s, not 15000

    def test_radiance_uses_live_counters_and_sends_no_key(self):
        def scrape(decoded, prefilled, step_seconds, decode_seconds, live=0):
            label = '{model_name="muse-glimmer",engine="0"}'
            return Mock(text="".join(f"{name}{label} {value}\n" for name, value in (
                ("vllm:generation_tokens_total", 1000),       # completed requests only
                ("vllm:request_decode_time_seconds_sum", 20),
                ("vllm:inter_token_latency_seconds_sum", 0.5),  # counts requests
                ("vllm:inter_token_latency_seconds_count", 34),
                ("vllm:prompt_tokens_total", 5000),
                ("vllm:prefix_cache_hits_total", 4000),
                ("vllm:prefix_cache_queries_total", 5000),
                ("vllm:num_requests_running", 1),
                ("radiance:decode_tokens_total", decoded),
                ("radiance:draft_tokens_total", 200),
                ("radiance:draft_accepted_total", 80),
                ("radiance:prefill_tokens_total", prefilled),
                ("radiance:prefill_tokens_per_second", live),
                ("radiance:engine_step_seconds_total", step_seconds),
                ("radiance:engine_step_seconds_decode_total", decode_seconds),
            )))

        with patch.object(core, "RADIANCE_GLIMMER_URL", "http://radiance-glimmer.invalid"), \
                patch.object(core, "_LLM_LAST", {}), patch.object(core, "_LLM_COUNTERS", {}), \
                patch.object(core, "_LLM_AVG", {}), patch.object(core, "_LLM_SCRAPE", {"t": 0.0}), \
                patch.object(core, "_LLM_ACTIVE", {"name": None}), \
                patch.object(core.time, "monotonic", side_effect=[100.0, 102.0, 104.0, 106.0]), \
                patch.object(core.requests, "get",
                             side_effect=[scrape(1100, 8000, 30, 20),
                                          scrape(1300, 8000, 32, 22, live=90),   # decode only
                                          scrape(1300, 11000, 34, 22, live=1400),
                                          scrape(1300, 11000, 34, 22, live=1100)]) as get:
            first, second, third, fourth = [core.get_llama() for _ in range(4)]
        self.assertEqual(get.call_args.args[0], "http://radiance-glimmer.invalid/metrics")
        self.assertNotIn("headers", get.call_args.kwargs)
        self.assertEqual(first["server"], "radiance-glimmer")
        self.assertEqual(first["litellm_model"], "muse-glimmer")
        self.assertEqual(second["phase"], "generation")
        self.assertEqual(second["gen_tps"], 100.0)
        self.assertEqual(second["gen_tps_avg"], 50.0)
        self.assertEqual(second["draft_accept"], 0.4)
        self.assertEqual(second["cache_hit"], 0.8)
        self.assertEqual(first["prompt_tps_avg"], 800.0)   # 8000 tokens in 30-20 s
        self.assertIsNone(second["prompt_tps"])            # old gauge value, only decoding
        self.assertEqual(third["phase"], "prompt")
        self.assertEqual(third["prompt_tps"], 1400.0)      # Radiance's gauge, not a delta
        self.assertEqual(fourth["phase"], "prompt")        # chunks queued, card still busy
        self.assertEqual(fourth["prompt_tps"], 1100.0)

    def test_next_radiance_container_is_probed_when_the_first_is_down(self):
        metrics = Mock(text="vllm:num_requests_running 1\n")
        with patch.object(core, "RADIANCE_GLIMMER_URL", "http://radiance-glimmer.invalid"), \
                patch.object(core, "RADIANCE_QWEN4_URL", "http://radiance-qwen4.invalid"), \
                patch.object(core, "_LLM_LAST", {}), patch.object(core, "_LLM_COUNTERS", {}), \
                patch.object(core, "_LLM_AVG", {}), patch.object(core, "_LLM_SCRAPE", {"t": 0.0}), \
                patch.object(core, "_LLM_ACTIVE", {"name": None}), \
                patch.object(core.requests, "get", side_effect=[OSError("glimmer down"), metrics]):
            result = core.get_llama()
        self.assertEqual(result["server"], "radiance-qwen4")
        self.assertNotIn("litellm_model", result)

    def test_strata_uses_live_gauges_and_sends_no_key(self):
        def scrape(tok_s=0, read=0, prefill=0, running=1):
            label = '{model_name="nemochonk-ultra"}'
            return Mock(text="".join(f"{name}{label} {value}\n" for name, value in (
                ("vllm:num_requests_running", running),
                ("vllm:num_requests_waiting", 0),
                ("vllm:generation_tokens_total", 750),
                ("vllm:prompt_tokens_total", 5000),
                ("vllm:prefix_cache_hits_total", 4000),
                ("vllm:prefix_cache_queries_total", 5000),
                ("vllm:inter_token_latency_seconds_sum", 0.5),  # counts requests
                ("vllm:inter_token_latency_seconds_count", 4),
                ("strata:totals_decode_seconds_total", 15),
                ("strata:totals_prompt_seconds_total", 2),
                ("strata:live_tok_s", tok_s),
                ("strata:live_prompt_read", read),
                ("strata:live_prefill_tok_s_mean", prefill),
            )))

        names = ("RADIANCE_GLIMMER_URL", "RADIANCE_QWEN4_URL", "PYROCLAST_NANO_URL",
                 "LLAMA_SERVER_URL", "LLAMA_BOLT_URL", "LLAMA_COMPANION_URL")
        with patch.multiple(core, STRATA_NANO_URL="http://relay.invalid/nano",
                            **{name: "" for name in names}), \
                patch.object(core, "_LLM_ACTIVE", {"name": None}), \
                patch.object(core.requests, "get",
                             side_effect=[scrape(read=4096, prefill=1100),
                                          scrape(tok_s=45, prefill=1100),
                                          scrape(running=0)]) as get:
            reading, writing, idle = [core.get_llama() for _ in range(3)]
        self.assertEqual(get.call_args.args[0], "http://relay.invalid/nano/metrics")
        self.assertNotIn("headers", get.call_args.kwargs)
        self.assertEqual(reading["server"], "strata-nano")
        self.assertNotIn("litellm_model", reading)  # the route is Pyroclast's now
        self.assertEqual((reading["phase"], reading["prompt_tps"]), ("prompt", 1100))
        self.assertEqual((writing["phase"], writing["gen_tps"]), ("generation", 45))
        self.assertIsNone(writing["prompt_tps"])          # old gauge value
        self.assertEqual(writing["gen_tps_avg"], 50.0)    # 750 tokens in 15 s
        self.assertEqual(writing["prompt_tps_avg"], 500.0)  # 1000 uncached in 2 s
        self.assertEqual(writing["cache_hit"], 0.8)
        self.assertEqual((idle["phase"], idle["gen_tps"]), ("idle", None))

    def test_bad_strata_scrape_falls_through_to_bolt(self):
        running = "vllm:num_requests_running 1\n"
        waiting = "vllm:num_requests_waiting 0\n"
        for body in ('{"live":{"state":"generating"}}', running, waiting,
                     waiting + "vllm:num_requests_running NaN\n",
                     running + "vllm:num_requests_waiting +Inf\n",
                     running + "vllm:num_requests_waiting -1\n",
                     waiting + "vllm:num_requests_running 0.5\n",
                     running + waiting + "vllm:generation_tokens_total NaN\n",
                     running + waiting + "strata:live_tok_s +Inf\n"):
            bolt = Mock(text="llamacpp:tokens_predicted_total 42\n")
            with self.subTest(body=body), patch.multiple(
                    core, STRATA_NANO_URL="http://relay.invalid/nano", LLAMA_BOLT_URL="http://bolt.invalid",
                    RADIANCE_GLIMMER_URL="", RADIANCE_QWEN4_URL="", PYROCLAST_NANO_URL="",
                    LLAMA_SERVER_URL="", LLAMA_COMPANION_URL="",
                    _LLM_ACTIVE={"name": None}, _LLM_LAST={}, _LLM_AVG={}, _LLM_COUNTERS={},
                    _LLM_SCRAPE={"t": 0.0}, _LLM_SLOT={}), \
                    patch.object(core.requests, "get", side_effect=[Mock(text=body), bolt, Mock(json=lambda: [])]):
                result = core.get_llama()
                self.assertEqual((result["server"], result["tokens_predicted"]), ("llama-bolt", 42))
                self.assertEqual(core._LLM_ACTIVE["name"], "llama-bolt")

    @staticmethod
    def _pyroclast(written=0, read=0, read_ms=0, decoding=0, active=0, prompt=None,
                   done=0, done_s=0, cached=0, done_read=0, last=None):
        metrics = Mock(text="".join(f"llamacpp:{name} {value}\n" for name, value in (
            ("prompt_tokens_total", done_read), ("prompt_tokens_cached_total", cached),
            ("tokens_predicted_total", done), ("tokens_predicted_seconds_total", done_s),
            ("requests_processing", active), ("requests_deferred", 0))))
        body = {"active": active, "decoding": decoding, "prompt": prompt,
                "tokens_total": written, "read": [read, read_ms], "last": last}
        return metrics, Mock(json=lambda: body)

    def test_pyroclast_takes_live_speeds_from_stats(self):
        names = ("RADIANCE_GLIMMER_URL", "RADIANCE_QWEN4_URL", "STRATA_NANO_URL",
                 "LLAMA_SERVER_URL", "LLAMA_BOLT_URL", "LLAMA_COMPANION_URL")
        last = {"draft_n": 40, "draft_n_accepted": 20}
        answers = [
            *self._pyroclast(active=1, prompt=[0, 9000, 0, 0]),
            *self._pyroclast(active=1, read=4000, read_ms=2000, prompt=[4000, 9000, 0, 0]),
            *self._pyroclast(active=1, decoding=1, read=9000, read_ms=4000, written=100),
            *self._pyroclast(active=1, decoding=1, read=9000, read_ms=4000, written=260),
            *self._pyroclast(read=9000, read_ms=4000, written=300, done=300, done_s=4,
                             done_read=9000, cached=1000, last=last),
        ]
        with patch.multiple(core, PYROCLAST_NANO_URL="http://relay.invalid/pyroclast",
                            **{name: "" for name in names},
                            _LLM_ACTIVE={"name": None}, _LLM_LAST={}, _LLM_AVG={}, _LLM_COUNTERS={},
                            _LLM_SCRAPE={"t": 0.0}), \
                patch.object(core.time, "monotonic", side_effect=[10.0, 12.0, 14.0, 16.0, 18.0]), \
                patch.object(core.requests, "get", side_effect=answers) as get:
            first, reading, starting, writing, idle = [core.get_llama() for _ in range(5)]
        self.assertEqual([c.args[0] for c in get.call_args_list[:2]],
                         ["http://relay.invalid/pyroclast/metrics", "http://relay.invalid/pyroclast/stats"])
        self.assertEqual((first["server"], first["litellm_model"]), ("pyroclast-nano", "mistral-5-nano-ultra"))
        self.assertEqual((first["phase"], first["gen_tps"], first["prompt_tps"]), ("prompt", None, None))
        self.assertEqual((reading["phase"], reading["prompt_tps"]), ("prompt", 2000.0))
        self.assertEqual(starting["phase"], "generation")
        self.assertIsNone(starting["gen_tps"])  # began inside the window, nothing finished
        self.assertEqual((writing["gen_tps"], writing["tokens_predicted"]), (80.0, 260))
        self.assertEqual((idle["gen_tps"], idle["gen_tps_avg"]), (75.0, 75.0))
        self.assertEqual((idle["draft_accept"], idle["cache_hit"]), (0.5, 0.1))

    def test_pyroclast_qwen4_owns_the_existing_alias(self):
        base = "http://relay.invalid/pyroclast-qwen4"
        with patch.multiple(core, PYROCLAST_QWEN4_URL=base, RADIANCE_GLIMMER_URL="",
                            _LLM_ACTIVE={"name": None}, _LLM_LAST={}, _LLM_AVG={},
                            _LLM_COUNTERS={}, _LLM_SCRAPE={"t": 0.0}, _LLM_SLOT={}), \
                patch.object(core.requests, "get", side_effect=self._pyroclast(written=35)) as get:
            result = core.get_llama()
        self.assertEqual([c.args[0] for c in get.call_args_list], [base+"/metrics", base+"/stats"])
        self.assertEqual((result["server"], result["litellm_model"], result["tokens_predicted"]),
                         ("pyroclast-qwen4", "qwen4-35b", 35))

    def test_bad_pyroclast_stats_fall_through_to_bolt(self):
        good_metrics, _ = self._pyroclast()
        fine = {"read": [0, 0], "tokens_total": 0, "decoding": 0, "active": 0}
        endless = Mock(text=good_metrics.text.replace("requests_processing 0", "requests_processing +Inf"))
        for metrics, stats in (
                (good_metrics, {}), (good_metrics, {**fine, "tokens_total": None}),
                (good_metrics, {**fine, "read": [float("nan"), 0]}), (good_metrics, {**fine, "last": "none"}),
                (good_metrics, {**fine, "last": {"draft_n": "1"}}), (endless, fine)):
            bolt = Mock(text="llamacpp:tokens_predicted_total 42\n")
            with self.subTest(metrics=metrics.text, stats=stats), patch.multiple(
                    core, PYROCLAST_NANO_URL="http://relay.invalid/pyroclast",
                    LLAMA_BOLT_URL="http://bolt.invalid", RADIANCE_GLIMMER_URL="", RADIANCE_QWEN4_URL="",
                    STRATA_NANO_URL="", LLAMA_SERVER_URL="", LLAMA_COMPANION_URL="",
                    _LLM_ACTIVE={"name": None}, _LLM_LAST={}, _LLM_AVG={}, _LLM_COUNTERS={},
                    _LLM_SCRAPE={"t": 0.0}, _LLM_SLOT={}), \
                    patch.object(core.requests, "get", side_effect=[
                        metrics, Mock(json=lambda: stats), bolt, Mock(json=lambda: [])]):
                self.assertEqual(core.get_llama()["server"], "llama-bolt")

    def test_llama_feature_is_enabled_by_each_radiance_url_alone(self):
        names = ("LLAMA_SERVER_URL", "LLAMA_BOLT_URL", "LLAMA_COMPANION_URL",
                 "RADIANCE_GLIMMER_URL", "RADIANCE_QWEN4_URL", "PYROCLAST_NANO_URL",
                 "PYROCLAST_QWEN4_URL", "STRATA_NANO_URL")
        for setting in names[3:]:
            with self.subTest(setting=setting), patch.multiple(
                    core, **{name: "http://llm.invalid" if name == setting else "" for name in names}):
                self.assertTrue(core.get_features()["llama"])


class CacheConcurrencyTests(unittest.TestCase):
    def test_usage_misses_are_coalesced(self):
        barrier = threading.Barrier(2)

        def caller():
            barrier.wait(timeout=3)
            return core.get_opencode_go_usage()

        def upstream(*_args, **_kwargs):
            time.sleep(0.03)  # simulate overlapping requests, never real network
            return Mock(status_code=200, json=lambda: {"usage": {"rolling": {"percent": 10}}})

        with patch.object(core, "_read_opencode_go_key", return_value="dummy"), \
                patch.object(core, "_opencode_cache", {"data": None, "ts": 0}), \
                patch.object(core.requests, "get", side_effect=upstream) as get:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: caller(), range(2)))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(results[0], results[1])

    def test_limits_misses_are_coalesced(self):
        barrier = threading.Barrier(2)

        def caller():
            barrier.wait(timeout=3)
            return core.get_opencode_go_limits()

        def upstream(*_args, **_kwargs):
            time.sleep(0.03)
            return Mock(status_code=200, json=Mock(return_value={
                "data": [{"id": "fixture", "go": {"monthly_usage": {"go": 100}}}]
            }))

        with patch.object(core, "_read_opencode_go_key", return_value="dummy"), \
                patch.object(core, "_opencode_limits_cache", {"data": None, "ts": 0, "fail_ts": 0}), \
                patch.object(core.requests, "get", side_effect=upstream) as get:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: caller(), range(2)))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(results[0], results[1])


class IntegrationOutageTests(unittest.TestCase):
    """Configured-but-unreachable integrations must not look like empty data."""

    def test_portainer_outage_is_an_error_not_an_empty_host(self):
        ok_response = Mock(ok=True, json=lambda: [{"Id": "fixture" * 10, "Names": ["/fixture"],
                                                   "State": "running", "Status": "Up",
                                                   "Image": "fixture/img:1", "Ports": []}])
        with patch.object(core, "LIFECYCLE_URL", "https://gateway.invalid"):
            with patch.object(core, "_eids", [1]), \
                    patch.object(core, "_portainer_request", side_effect=OSError("mock outage")):
                self.assertEqual(core.get_containers(), ([], "error"))
            with patch.object(core, "get_eids", return_value=[]):
                self.assertEqual(core.get_containers(), ([], "error"))
            with patch.object(core, "_eids", [1]), \
                    patch.object(core, "_portainer_request", return_value=ok_response):
                containers, source = core.get_containers()
                self.assertEqual((len(containers), source), (1, "portainer"))
            with patch.object(core, "_eids", [1, 2]), \
                    patch.object(core, "_portainer_request",
                                 side_effect=[ok_response, OSError("mock outage")]):
                containers, source = core.get_containers()
                self.assertEqual((len(containers), source), (1, "portainer"))
        with patch.object(core, "LIFECYCLE_URL", ""), \
                patch.object(core, "get_eids", return_value=[]):
            self.assertEqual(core.get_containers(), ([], "none"))

    def test_ollama_outage_is_an_error_but_unconfigured_stays_empty(self):
        with patch.object(core, "OLLAMA_URL", "http://fixture.invalid"), \
                patch.object(core.requests, "get", side_effect=OSError("mock outage")):
            self.assertEqual(core.get_ollama_model(), {"error": "unavailable"})
        with patch.object(core, "OLLAMA_URL", "http://fixture.invalid"), \
                patch.object(core.requests, "get", return_value=Mock(ok=False)):
            self.assertEqual(core.get_ollama_model(), {"error": "unavailable"})
        with patch.object(core, "OLLAMA_URL", ""):
            self.assertEqual(core.get_ollama_model(), [])


class ContainerOutageRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(core, "prime_counters"), patch.object(core, "start_energy_tracker"), \
                patch.object(core, "start_desktop_monitor"):
            import main
        cls.client = TestClient(main.app)

    def test_api_reports_unreachable_portainer_instead_of_an_empty_list(self):
        with patch.object(core, "get_containers", return_value=([], "error")):
            self.assertEqual(self.client.get("/api/containers").json(),
                             {"error": "portainer unavailable"})
        with patch.object(core, "get_containers", return_value=(["fixture"], "portainer")):
            self.assertEqual(self.client.get("/api/containers").json(), ["fixture"])
