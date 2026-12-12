"""EPP-Opt predictor HTTP server and online training loop."""

import argparse
import json
import logging
import re
import signal
import socket
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from xgboost.core import XGBoostError

from .contracts import Observation
from .predictor_metrics import render_metrics
from .service import Service, parse_candidates

LOG = logging.getLogger(__name__)
MAX_BODY = 256 * 1024
DURATION_PART = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)")
SECONDS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600}


class PredictorHTTPServer(ThreadingHTTPServer):
    def __init__(self, address, service):
        self.service = service
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, PredictorHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            super().handle_error(request, client_address)


class PredictorHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, message, *args):
        LOG.debug(message, *args)

    def respond(self, status, body=b"", content_type="text/plain; charset=utf-8"):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def reject_constant(self, value):
        raise ValueError(f"invalid JSON number {value}")

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY:
            raise ValueError("invalid body size")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("incomplete request body")
        return json.loads(body.decode("utf-8"), parse_constant=self.reject_constant)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in {"/v1/predict", "/v1/observe"}:
            self.close_connection = True
            self.respond(404)
            return
        try:
            payload = self.read_json()
            value = parse_candidates(payload) if path == "/v1/predict" else Observation.parse(payload)
        except (ValueError, OverflowError, TypeError, RecursionError):
            self.close_connection = True
            self.respond(400, b"invalid JSON or request data\n")
            return
        try:
            if path == "/v1/predict":
                response = json.dumps(self.server.service.predict(value), allow_nan=False).encode("utf-8")
                self.respond(200, response, "application/json")
            else:
                self.server.service.observe(value)
                self.respond(204)
        except (XGBoostError, OSError, sqlite3.Error) as error:
            if isinstance(error, (BrokenPipeError, ConnectionResetError, TimeoutError)):
                raise
            LOG.exception("predictor request failed")
            self.respond(503, b"predictor unavailable\n")

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            self.respond(200)
        elif path == "/metrics":
            try:
                body = render_metrics(self.server.service.metrics_snapshot()).encode("utf-8")
            except (sqlite3.Error, XGBoostError):
                LOG.exception("could not collect predictor metrics")
                self.respond(503, b"metrics unavailable\n")
                return
            self.respond(200, body, "text/plain; version=0.0.4; charset=utf-8")
        else:
            self.respond(404)

    do_HEAD = do_GET


def parse_duration(value):
    parts = DURATION_PART.findall(value)
    if not parts or "".join(quantity + unit for quantity, unit in parts) != value:
        raise argparse.ArgumentTypeError("expected a positive duration, such as 60s or 1m")
    interval = sum(float(quantity) * SECONDS[unit] for quantity, unit in parts)
    if not 0 < interval <= threading.TIMEOUT_MAX:
        raise argparse.ArgumentTypeError("invalid training interval")
    return interval


def parse_address(value):
    host, separator, port = value.rpartition(":")
    if not separator or not port.isascii() or not port.isdecimal() or int(port) > 65535:
        raise argparse.ArgumentTypeError("expected host:port or :port")
    return host.removeprefix("[").removesuffix("]"), int(port)


def training_loop(service, stop, interval):
    while not stop.wait(interval):
        try:
            service.train()
        except (OSError, ValueError, sqlite3.Error, XGBoostError):
            LOG.exception("could not update predictor")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", type=parse_address, default=":8080")
    parser.add_argument("--state-dir", type=Path, default="/state")
    parser.add_argument("--calibration", type=Path)
    parser.add_argument("--train-interval", type=parse_duration, default="60s")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    service = Service(options.state_dir, options.calibration)
    stop = threading.Event()

    def stop_on_signal(signum, frame):
        stop.set()

    signal.signal(signal.SIGINT, stop_on_signal)
    signal.signal(signal.SIGTERM, stop_on_signal)
    with PredictorHTTPServer(options.listen, service) as server:
        http_thread = threading.Thread(target=server.serve_forever, daemon=True)
        trainer = threading.Thread(target=training_loop, args=(service, stop, options.train_interval), daemon=True)
        http_thread.start()
        trainer.start()
        stop.wait()
        server.shutdown()
        trainer.join(4)


if __name__ == "__main__":
    main()
