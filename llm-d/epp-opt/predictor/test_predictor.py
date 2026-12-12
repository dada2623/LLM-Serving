import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from .contracts import ROUTES, Features, Observation
from .regression import Regression, is_holdout
from .service import Service
from .storage import SampleStore


def observation(identifier, route="amd", **kwargs):
    prefill = kwargs.get("prefill", {"cached_tokens": 0, "running": 0, "waiting": 0})
    decode = kwargs.get("decode", prefill)
    count = kwargs.get("output_tokens", 5)
    ttft = kwargs.get("ttft_ms", 250)
    return {
        "request_id": identifier,
        "features": {
            "model": "test", "runtime": "r1", "route": route, "input_tokens": 2048,
            "output_budget": kwargs.get("output_budget", 128), "prefill": prefill, "decode": decode,
        },
        "output_tokens": count,
        "ttft_ms": ttft,
        "e2e_ms": ttft + (count - 1) * 10,
    }


def calibration_observations():
    for route in sorted(ROUTES):
        for index in range(24):
            load = {"cached_tokens": (index % 2) * 1024, "running": index % 2, "waiting": index % 2}
            yield observation(f"seed-{route}-{index}", route, prefill=load)


class ContractTests(unittest.TestCase):
    def test_legacy_and_known_zero_distinction(self):
        legacy = Features.parse(observation("legacy")["features"])
        self.assertEqual(legacy.bucket("ttft"), (0, -1, 0))
        self.assertIsNone(legacy.prefill.tokens_in_flight)
        all_zero = {"cached_tokens": 0, "waiting": 0, "running": 0, "kv_cache_usage": 0, "tokens_in_flight": 0}
        current = Features.parse(observation("new", prefill=all_zero)["features"])
        self.assertEqual(current.bucket("ttft"), (0, 0, 0))
        self.assertEqual(current.prefill.tokens_in_flight, 0)

    def test_queue_kv_and_prefix_boundaries_are_per_target(self):
        for waiting, queue_bucket in ((0, 0), (1, 1), (2, 1), (3, 2), (5, 2), (6, 3), (10, 3), (11, 4)):
            prefill = {"cached_tokens": 512, "waiting": waiting, "kv_cache_usage": 0.05}
            decode = {"cached_tokens": 2048, "waiting": waiting, "kv_cache_usage": 1}
            f = Features.parse(observation("bounds", "ap-nd", prefill=prefill, decode=decode)["features"])
            self.assertEqual(f.bucket("ttft"), (queue_bucket, 1, 1))
            self.assertEqual(f.bucket("tpot"), (queue_bucket, 19, 3))

    def test_one_output_token_never_produces_tpot_label(self):
        once = Observation.parse(observation("single", output_tokens=1))
        many = Observation.parse(observation("multi"))
        self.assertEqual(once.label("ttft"), 250)
        self.assertIsNone(once.label("tpot"))
        self.assertEqual(many.label("tpot"), 10)


class StorageTests(unittest.TestCase):
    def test_migration_deduplication_independent_buckets_and_newest_retention(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            legacy = state / "observations.json"
            legacy.write_text(json.dumps([observation("old"), observation("next")]))
            store = SampleStore(state, legacy, capacity=2)
            store.observe(Observation.parse(observation("next", ttft_ms=999)))
            store.observe(Observation.parse(observation("ttft-only", output_tokens=1)))
            store.observe(Observation.parse(observation("other-group", "nvidia")))

            rows = {(target, row.request_id): row.ttft_ms for (_, target), row in store.observations()}
            self.assertNotIn(("ttft", "old"), rows)
            self.assertEqual(rows[("ttft", "next")], 250)
            self.assertIn(("tpot", "old"), rows)
            self.assertNotIn(("tpot", "ttft-only"), rows)
            self.assertEqual(store.bucket_counts()["ttft"], {(0, -1, 0): 3})
            legacy.write_text(json.dumps([observation("rollback-only")]))
            restored = SampleStore(state, legacy, capacity=2)
            self.assertFalse(any(row.request_id == "rollback-only" for _, row in restored.observations()))


class ServiceTests(unittest.TestCase):
    def test_real_models_train_predict_and_restore_all_four_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            seed = state / "seed.jsonl"
            seed_rows = list(calibration_observations())
            seed.write_text("".join(json.dumps(row) + "\n" for row in seed_rows))
            legacy = state / "observations.json"
            legacy.write_text(json.dumps([observation("old-online")]))
            service = Service(state, seed)
            queries = [(route, Features.parse(observation("q", route)["features"])) for route in ROUTES]
            result = service.predict(queries)
            self.assertNotEqual(result["version"], "")
            self.assertEqual(set(result["predictions"]), ROUTES)
            for fit in result["predictions"].values():
                self.assertAlmostEqual(fit["ttft_ms"], 250, places=3)
                self.assertAlmostEqual(fit["tpot_ms"], 10, places=3)
            self.assertEqual(Service(state, seed).predict(queries), result)
            self.assertEqual(service.store.bucket_counts()["ttft"], {(0, -1, 0): 1})
            self.assertFalse(service.train())

            known_zero = {"cached_tokens": 0, "running": 0, "waiting": 0, "kv_cache_usage": 0, "tokens_in_flight": 0}
            live = Features.parse(observation("new", prefill=known_zero)["features"])
            self.assertIn("live", service.predict([("live", live)])["predictions"])
            beyond_coverage = asdict(queries[0][1])
            beyond_coverage["input_tokens"] = 4096
            self.assertFalse(service.predict([("too-long", Features.parse(beyond_coverage))])["predictions"])

            # A rejected candidate or failed persistence must leave both the
            # active pointer and the previous on-disk snapshot usable.
            service.observe(Observation.parse(observation("new-online", prefill=known_zero)))
            with patch.object(Regression, "train", side_effect=ValueError("invalid fit")), self.assertLogs(level="ERROR"):
                self.assertFalse(service.train())
            self.assertEqual(service.predict(queries), result)
            with patch("predictor.service.atomic_json", side_effect=OSError("read-only snapshot")):
                with self.assertRaises(OSError):
                    service.train()
            self.assertEqual(service.predict(queries), result)
            self.assertEqual(Service(state, seed).predict(queries), result)
            self.assertTrue(service.train())
            self.assertNotEqual(service.predict(queries)["version"], result["version"])
            high_load = {**known_zero, "kv_cache_usage": 0.85, "tokens_in_flight": 900}
            new_features = Features.parse(observation("newer", prefill=high_load)["features"])
            self.assertIn("newer", service.predict([("newer", new_features)])["predictions"])

    def test_single_token_only_model_uses_independent_ttft_label_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            service = Service(Path(temporary))
            for index in range(24):
                row = observation(f"single-{index}", output_tokens=1, output_budget=1)
                service.observe(Observation.parse(row))
            self.assertTrue(service.train())
            data = observation("query", output_budget=1)["features"]
            result = service.predict([("one", Features.parse(data))])
            self.assertEqual(result["predictions"]["one"]["tpot_ms"], 0)
            self.assertFalse(service.metrics_snapshot()["scores"]["tpot"])

    def test_holdout_is_stable_and_disjoint(self):
        self.assertTrue(is_holdout("seed-3"))
        self.assertFalse(is_holdout("seed-2"))


if __name__ == "__main__":
    unittest.main()
