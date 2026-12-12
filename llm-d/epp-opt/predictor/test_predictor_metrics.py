import unittest

from .predictor_metrics import render_metrics


class PredictorMetricsTests(unittest.TestCase):
    def test_aggregated_buckets_and_scores(self):
        text = render_metrics({
            "buckets": {
                "ttft": {(0, 0, 0): 3, (0, -1, 0): 5, (4, 19, 3): 7},
                "tpot": {(0, 0, 0): 1},
            },
            "scores": {"ttft": [{"mae": 0.8, "rmse": 1.2}]},
            "importances": {"ttft": {"prefill_kv_cache_usage": 0.25}},
        })
        self.assertIn('model_type{type="xgboost"} 1\n', text)
        self.assertIn('objective_type{type="mean"} 1\n', text)
        self.assertIn('ttft_importance{feature="prefill_kv_cache_usage"} 0.25\n', text)
        self.assertIn('ttft_mae{idx="0"} 0.8\n', text)
        self.assertIn('ttft_rmse{idx="0"} 1.2\n', text)
        self.assertIn('training_samples_count{model="ttft",queue_bucket="0",cache_bucket="0",prefix_bucket="0"} 3\n', text)
        self.assertIn('training_samples_count{model="ttft",queue_bucket="0",cache_bucket="unknown",prefix_bucket="0"} 5\n', text)
        self.assertIn('training_samples_queue_total{model="ttft",queue_bucket="0"} 8\n', text)
        self.assertIn('training_samples_cache_total{model="ttft",cache_bucket="unknown"} 5\n', text)
        self.assertIn('training_samples_prefix_total{model="ttft",prefix_bucket="3",range="0.75-1.00"} 7\n', text)
        self.assertIn('training_samples_cache_total{model="tpot",cache_bucket="0"} 1\n', text)

    def test_all_bucket_series_exist_and_are_grouped(self):
        text = render_metrics({"buckets": {}, "scores": {}, "importances": {}})
        lines = text.splitlines()
        index = lines.index("# TYPE training_samples_count gauge")
        samples = lines[index + 1 : index + 1 + 2 * 5 * 21 * 4]
        self.assertTrue(all(line.startswith("training_samples_count{") and line.endswith(" 0") for line in samples))
        self.assertEqual(lines[index + 1 + len(samples)], "# TYPE training_samples_queue_total gauge")
        self.assertNotIn("ttft_mae", text)


if __name__ == "__main__":
    unittest.main()
