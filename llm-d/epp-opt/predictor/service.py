"""Train and serve independent TTFT and TPOT estimators for each EPP-Opt path."""

import hashlib
import heapq
import json
import logging
import math
import threading
from collections import defaultdict, deque
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter

from xgboost.core import XGBoostError

from .contracts import TARGETS, Features, GroupKey, load_seed, nonempty_string, object_fields
from .regression import FEATURE_NAMES, Regression, dataset_signature, feature_vector, is_holdout
from .storage import STATE_VERSION, SampleStore, atomic_json

LOG = logging.getLogger(__name__)
MIN_TRAINING = 3
MIN_VALIDATION = 2
MAX_VALIDATION = 256
MAX_SCORE_HISTORY = 5


@dataclass(frozen=True)
class Snapshot:
    version: str
    groups: dict[GroupKey, dict[str, Regression]]
    scores: dict[str, list[dict[str, float]]]

    def export(self):
        return {
            "version": self.version,
            "features": FEATURE_NAMES,
            "scores": self.scores,
            "groups": [
                {"key": group, "models": {target: fit.export() for target, fit in sorted(models.items())}}
                for group, models in sorted(self.groups.items())
            ],
        }

    @classmethod
    def restore(cls, path):
        with path.open() as stream:
            payload = json.load(stream)
        if tuple(payload["features"]) != FEATURE_NAMES:
            raise ValueError("incompatible saved feature schema")
        groups = {}
        for group in payload["groups"]:
            key = tuple(nonempty_string(value) for value in group["key"])
            if len(key) != 3 or key in groups or group["models"].keys() - set(TARGETS):
                raise ValueError("invalid saved model group")
            groups[key] = {target: Regression.load(fit) for target, fit in group["models"].items()}
        scores = {target: payload["scores"][target][-MAX_SCORE_HISTORY:] for target in TARGETS}
        if not groups:
            raise ValueError("missing saved model groups")
        return cls(nonempty_string(payload["version"]), groups, scores)


class Service:
    def __init__(self, state_dir, calibration=None):
        self.seed = load_seed(calibration)
        self.seed_ids = {row.request_id for row in self.seed}
        self.seed_rows = sorted(
            (((row.features.group(), target), row) for row in self.seed for target in TARGETS
             if row.label(target) is not None),
            key=itemgetter(0),
        )
        if calibration is not None:
            LOG.info("loaded %d calibration observations", len(self.seed))
        directory = state_dir / STATE_VERSION
        directory.mkdir(mode=0o750, parents=True, exist_ok=True)
        self.store = SampleStore(directory, state_dir / "observations.json")
        self.snapshot_path = directory / "snapshot.json"
        self.training_lock = threading.Lock()
        self.active = Snapshot("", {}, {target: [] for target in TARGETS})
        try:
            self.active = Snapshot.restore(self.snapshot_path)
            LOG.info("restored predictor version %s", self.active.version)
        except FileNotFoundError:
            self.train()
        except (OSError, ValueError, KeyError, TypeError, OverflowError, XGBoostError):
            LOG.exception("could not restore XGBoost snapshot; training from persisted samples")
            self.train()

    def observe(self, observation):
        if observation.request_id not in self.seed_ids:
            self.store.observe(observation)

    def partitions(self):
        online = (entry for entry in self.store.observations() if entry[1].request_id not in self.seed_ids)
        rows = heapq.merge(self.seed_rows, online, key=itemgetter(0))
        for key, group in groupby(rows, key=itemgetter(0)):
            yield key, (row for _, row in group)

    def train(self):
        if not self.training_lock.acquire(blocking=False):
            return False
        try:
            return self.train_snapshot()
        finally:
            self.training_lock.release()

    def train_snapshot(self):
        current = self.active
        next_groups = {group: models.copy() for group, models in current.groups.items()}
        accepted = {target: [] for target in TARGETS}
        for (group, target), observations in self.partitions():
            train, validation = [], deque(maxlen=MAX_VALIDATION)
            for observation in observations:
                partition = validation if is_holdout(observation.request_id) else train
                partition.append(observation)
            if len(train) < MIN_TRAINING or len(validation) < MIN_VALIDATION:
                continue
            signature = dataset_signature(train, validation, target)
            previous = current.groups.get(group, {}).get(target)
            if previous is not None and previous.signature == signature:
                continue
            try:
                candidate = Regression.train(train, target, signature)
                scores = candidate.score(validation, target)
                previous_scores = previous.score(validation, target) if previous is not None else None
            except (ValueError, XGBoostError):
                LOG.exception("could not train %s for %r", target, group)
                continue
            limit = 0.5 if previous_scores is None else previous_scores.wape * 1.05 + 0.01
            if scores is None or not math.isfinite(scores.wape) or scores.wape > limit:
                continue
            next_groups.setdefault(group, {})[target] = candidate
            accepted[target].append(scores)
        if not any(accepted.values()):
            return False

        histories = {target: history.copy() for target, history in current.scores.items()}
        for target, metrics in accepted.items():
            if metrics:
                count = sum(metric.count for metric in metrics)
                histories[target].append({
                    "mae": sum(metric.mae * metric.count for metric in metrics) / count,
                    "rmse": math.sqrt(sum(metric.rmse ** 2 * metric.count for metric in metrics) / count),
                })
                histories[target] = histories[target][-MAX_SCORE_HISTORY:]
        signatures = [(group, target, fit.signature) for group, models in sorted(next_groups.items())
                      for target, fit in sorted(models.items())]
        version = hashlib.sha256(json.dumps(signatures).encode()).hexdigest()[:16]
        snapshot = Snapshot(version, next_groups, histories)
        atomic_json(self.snapshot_path, snapshot.export())
        self.active = snapshot
        LOG.info("published predictor version %s with %d groups", version, len(next_groups))
        return True

    def predict(self, candidates):
        snapshot = self.active
        by_group = defaultdict(list)
        for index, (_, features) in enumerate(candidates):
            by_group[features.group()].append((index, features, feature_vector(features)))
        estimates = defaultdict(dict)
        for group, items in by_group.items():
            for target, fit in snapshot.groups.get(group, {}).items():
                eligible = [(index, vector) for index, features, vector in items
                            if (target == "ttft" or features.output_budget > 1) and fit.covers(vector)]
                if not eligible:
                    continue
                for (index, _), value in zip(eligible, fit.predict([vector for _, vector in eligible]), strict=True):
                    if math.isfinite(value) and value > 0:
                        estimates[index][f"{target}_ms"] = float(value)
        predictions = {}
        for index, (identifier, features) in enumerate(candidates):
            estimate = estimates[index]
            if "ttft_ms" not in estimate or (features.output_budget > 1 and "tpot_ms" not in estimate):
                continue
            estimate.setdefault("tpot_ms", 0.0)
            predictions[identifier] = estimate
        return {"version": snapshot.version, "predictions": predictions}

    def metrics_snapshot(self):
        snapshot = self.active
        importances = {target: defaultdict(float) for target in TARGETS}
        model_counts = {target: 0 for target in TARGETS}
        for models in snapshot.groups.values():
            for target, fit in models.items():
                model_counts[target] += 1
                for name, importance in zip(FEATURE_NAMES, fit.model.feature_importances_, strict=True):
                    importances[target][name] += float(importance)
        return {
            "buckets": self.store.bucket_counts(),
            "scores": snapshot.scores,
            "importances": {
                target: {name: value / model_counts[target] for name, value in features.items()}
                for target, features in importances.items()
            },
        }


def parse_candidates(payload):
    raw = object_fields({} if payload is None else payload, {"candidates"}).get("candidates")
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 256:
        raise ValueError("expected at most 256 candidates")
    candidates = []
    for item in raw:
        candidate = object_fields(item, {"id", "features"})
        candidates.append((nonempty_string(candidate.get("id")), Features.parse(candidate.get("features"))))
    return candidates
