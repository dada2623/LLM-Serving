"""Upstream v0.9.0 XGBoost mean regression for EPP-Opt feature vectors."""

import base64
import hashlib
import math
from dataclasses import dataclass

import numpy as np
from xgboost import XGBRegressor

FEATURE_NAMES = (
    "input_tokens", "output_budget",
    "prefill_effective_input_tokens", "prefill_running", "prefill_waiting",
    "decode_effective_input_tokens", "decode_running", "decode_waiting", "in_flight",
    "prefill_kv_cache_usage", "decode_kv_cache_usage",
    "prefill_tokens_in_flight", "decode_tokens_in_flight",
)
COVERED_FEATURES = 9

# llm-d-latency-predictor v0.9.0, training/training_server.py, mean objective.
# Restrict each fit to one CPU thread so online refits respect the predictor Pod limit.
XGB_PARAMETERS = {
    "n_estimators": 200,
    "max_depth": 6,
    "learning_rate": 0.05,
    "subsample": 0.8,
    "colsample_bytree": 0.8,
    "min_child_weight": 5,
    "gamma": 0.2,
    "reg_alpha": 0.01,
    "reg_lambda": 0.1,
    "tree_method": "hist",
    "device": "cpu",
    "n_jobs": 1,
    "random_state": 42,
    "verbosity": 1,
    "enable_categorical": True,
    "objective": "reg:squarederror",
}


def feature_vector(features):
    p, d = features.prefill, features.decode
    return (
        features.input_tokens, features.output_budget,
        features.input_tokens - p.cached_tokens, p.running, p.waiting,
        features.input_tokens - d.cached_tokens, d.running, d.waiting, features.in_flight,
        p.kv_cache_usage, d.kv_cache_usage, p.tokens_in_flight, d.tokens_in_flight,
    )


def dataset_signature(train, validation, target):
    digest = hashlib.sha256()
    for rows in (train, validation):
        for row in rows:
            digest.update(repr((row.request_id, feature_vector(row.features), row.label(target))).encode())
            digest.update(b"\n")
        digest.update(b"\n")
    return digest.hexdigest()


def is_holdout(request_id):
    return hashlib.sha256(request_id.encode()).digest()[0] < 64


@dataclass(frozen=True)
class Scores:
    mae: float
    rmse: float
    wape: float
    count: int


@dataclass(frozen=True)
class Regression:
    model: XGBRegressor
    bounds: tuple[tuple[float, float], ...]
    signature: str

    @classmethod
    def train(cls, observations, target, signature):
        matrix = np.asarray([feature_vector(row.features) for row in observations], dtype=np.float32)
        labels = np.asarray([row.label(target) for row in observations], dtype=np.float32)
        model = XGBRegressor(**XGB_PARAMETERS)
        model.fit(matrix, labels)
        bounds = tuple((float(column.min()), float(column.max())) for column in matrix.T[:COVERED_FEATURES])
        return cls(model, bounds, signature)

    def covers(self, vector):
        # Keep the existing coverage check on the nine original features. A
        # sparse value in a new optional column must not invalidate old seeds.
        return all(
            low <= np.float32(value) <= high
            for value, (low, high) in zip(vector[:COVERED_FEATURES], self.bounds, strict=True)
        )

    def predict(self, vectors):
        return self.model.predict(np.asarray(vectors, dtype=np.float32))

    def score(self, observations, target):
        predicted = self.predict([feature_vector(row.features) for row in observations])
        if not np.all(np.isfinite(predicted) & (predicted > 0)):
            return None
        actual = np.asarray([row.label(target) for row in observations], dtype=np.float64)
        absolute_errors = np.abs(predicted - actual)
        return Scores(float(absolute_errors.mean()), float(np.sqrt(np.square(absolute_errors).mean())),
                      float(absolute_errors.sum() / actual.sum()), len(observations))

    def export(self):
        return {
            "model": base64.b64encode(self.model.get_booster().save_raw(raw_format="ubj")).decode("ascii"),
            "bounds": self.bounds,
            "signature": self.signature,
        }

    @classmethod
    def load(cls, payload):
        bounds = tuple(tuple(map(float, item)) for item in payload["bounds"])
        if len(bounds) != COVERED_FEATURES or any(
            len(bound) != 2 or not all(map(math.isfinite, bound)) or bound[0] > bound[1]
            for bound in bounds
        ):
            raise ValueError("invalid saved feature bounds")
        model = XGBRegressor(**XGB_PARAMETERS)
        model.load_model(bytearray(base64.b64decode(payload["model"], validate=True)))
        if model.n_features_in_ != len(FEATURE_NAMES):
            raise ValueError("incompatible saved XGBoost features")
        return cls(model, bounds, payload["signature"])
