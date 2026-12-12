"""Validate the JSON shared by the Go router, seed files, and predictor."""

import json
import math
from dataclasses import dataclass

ROUTES = {"amd", "nvidia", "ap-nd", "np-ad"}
TARGETS = ("ttft", "tpot")
GroupKey = tuple[str, str, str]
BucketKey = tuple[int, int, int]


def object_fields(value, allowed):
    if not isinstance(value, dict) or value.keys() - allowed:
        raise ValueError("invalid JSON object")
    return value


def integer(value, low=0, high=(1 << 63) - 1):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("integer out of range")
    return value


def number(value, minimum, maximum=math.inf):
    if type(value) not in (int, float):
        raise ValueError("invalid number")
    value = float(value)
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError("number out of range")
    return value


def nonempty_string(value):
    if not isinstance(value, str) or not value:
        raise ValueError("required string")
    value.encode("utf-8")
    return value


@dataclass(frozen=True)
class Load:
    cached_tokens: int
    running: int
    waiting: int
    kv_cache_usage: float | None = None
    tokens_in_flight: int | None = None

    @classmethod
    def parse(cls, raw, input_tokens):
        raw = object_fields({} if raw is None else raw, {
            "cached_tokens", "running", "waiting", "kv_cache_usage", "tokens_in_flight",
        })
        kv = raw.get("kv_cache_usage")
        tokens = raw.get("tokens_in_flight")
        return cls(
            integer(zero_if_null(raw.get("cached_tokens")), high=input_tokens),
            integer(zero_if_null(raw.get("running"))),
            integer(zero_if_null(raw.get("waiting"))),
            None if kv is None else number(kv, 0, 1),
            None if tokens is None else integer(tokens),
        )


@dataclass(frozen=True)
class Features:
    model: str
    runtime: str
    route: str
    input_tokens: int
    output_budget: int
    prefill: Load
    decode: Load
    in_flight: int = 0

    @classmethod
    def parse(cls, raw):
        raw = object_fields(raw, {
            "model", "runtime", "route", "input_tokens", "output_budget", "prefill", "decode", "in_flight",
        })
        route = nonempty_string(raw.get("route"))
        if route not in ROUTES:
            raise ValueError("unknown route")
        input_tokens = integer(raw.get("input_tokens"), low=1)
        prefill = Load.parse(raw.get("prefill"), input_tokens)
        decode = Load.parse(raw.get("decode"), input_tokens)
        if route in {"amd", "nvidia"} and prefill != decode:
            raise ValueError("whole-request endpoint features disagree")
        return cls(
            nonempty_string(raw.get("model")), nonempty_string(raw.get("runtime")), route,
            input_tokens, integer(raw.get("output_budget"), low=1), prefill, decode,
            integer(zero_if_null(raw.get("in_flight"))),
        )

    def group(self) -> GroupKey:
        return self.model, self.runtime, self.route

    def bucket(self, target) -> BucketKey:
        load = self.prefill if target == "ttft" else self.decode
        # Boundaries and indices match the upstream trainer's three axes.
        queue_bucket = sum(load.waiting > boundary for boundary in (0, 2, 5, 10))
        cache_bucket = -1 if load.kv_cache_usage is None else min(int(load.kv_cache_usage * 20), 19)
        prefix_bucket = min((load.cached_tokens * 4) // self.input_tokens, 3)
        return queue_bucket, cache_bucket, prefix_bucket


@dataclass(frozen=True)
class Observation:
    request_id: str
    features: Features
    output_tokens: int
    ttft_ms: float
    e2e_ms: float
    prediction_version: str = ""

    @classmethod
    def parse(cls, raw):
        raw = object_fields(raw, {
            "request_id", "features", "output_tokens", "ttft_ms", "e2e_ms", "prediction_version",
        })
        count = integer(raw.get("output_tokens"), low=1)
        ttft = number(raw.get("ttft_ms"), 0)
        e2e = number(raw.get("e2e_ms"), ttft)
        version = raw.get("prediction_version")
        if version is None:
            version = ""
        if ttft <= 0 or (count > 1 and e2e == ttft) or not isinstance(version, str):
            raise ValueError("invalid observation")
        return cls(nonempty_string(raw.get("request_id")), Features.parse(raw.get("features")), count, ttft, e2e, version)

    def label(self, target):
        if target == "ttft":
            return self.ttft_ms
        if self.output_tokens > 1:
            return (self.e2e_ms - self.ttft_ms) / (self.output_tokens - 1)
        return None


def zero_if_null(value):
    return 0 if value is None else value


def load_seed(path):
    if path is None:
        return ()
    rows = {}
    with path.open() as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                observation = Observation.parse(json.loads(line))
                if observation.request_id in rows:
                    raise ValueError("duplicate request ID")
                rows[observation.request_id] = observation
            except (ValueError, TypeError, OverflowError) as error:
                raise ValueError(f"invalid calibration observation at line {line_number}") from error
    return tuple(rows.values())
