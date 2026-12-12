"""Prometheus exposition for the predictor's aggregated training state."""

from collections import Counter
from itertools import product
from math import isfinite


TARGETS = ("ttft", "tpot")
QUEUE_BUCKETS = range(5)
CACHE_BUCKETS = range(-1, 20)
PREFIX_BUCKETS = range(4)


def _escape_label(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render_metrics(snapshot):
    """Render a consistent snapshot with the upstream mean-model metric names."""
    families = {}

    def emit(name, value, **labels):
        if not isfinite(value):
            return
        tags = ",".join(f'{key}="{_escape_label(text)}"' for key, text in labels.items())
        key = f"{name}{{{tags}}}" if tags else name
        families.setdefault(name, []).append(f"{key} {value}")

    emit("model_type", 1, type="xgboost")
    emit("objective_type", 1, type="mean")
    emit("ensemble_active", 0)
    emit("ensemble_mode", 0)

    for target in TARGETS:
        emit(f"{target}_intercept", 0.0)
        importances = snapshot["importances"].get(target, {})
        for feature, value in sorted(importances.items()):
            emit(f"{target}_importance", value, feature=feature)

        retained = snapshot["buckets"].get(target, {})
        queue_totals = Counter()
        cache_totals = Counter()
        prefix_totals = Counter()
        for queue, cache, prefix in product(QUEUE_BUCKETS, CACHE_BUCKETS, PREFIX_BUCKETS):
            count = retained.get((queue, cache, prefix), 0)
            cache_label = "unknown" if cache == -1 else cache
            emit(
                "training_samples_count", count, model=target,
                queue_bucket=queue, cache_bucket=cache_label, prefix_bucket=prefix,
            )
            queue_totals[queue] += count
            cache_totals[cache_label] += count
            prefix_totals[prefix] += count

        for queue, count in queue_totals.items():
            emit("training_samples_queue_total", count, model=target, queue_bucket=queue)
        for cache, count in cache_totals.items():
            emit("training_samples_cache_total", count, model=target, cache_bucket=cache)
        for prefix, count in prefix_totals.items():
            limits = f"{prefix / 4:.2f}-{(prefix + 1) / 4:.2f}"
            emit("training_samples_prefix_total", count, model=target, prefix_bucket=prefix, range=limits)

        for index, scores in enumerate(snapshot["scores"].get(target, [])[-5:]):
            emit(f"{target}_mae", scores["mae"], idx=index)
            emit(f"{target}_rmse", scores["rmse"], idx=index)

    lines = []
    for name, samples in families.items():
        lines.append(f"# TYPE {name} gauge")
        lines.extend(samples)
    return "\n".join(lines) + "\n"
