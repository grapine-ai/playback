"""Exporter retry: 429/5xx and connection errors are retried with backoff (honoring Retry-After) up to a
total budget, then the batch is dropped; other 4xx responses are dropped at once. Tracing still never
raises into agent code, and a batch is only ever sent by the exporter thread."""
from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import playback as pb
from playback import tracing


class _ScriptedServer:
    """Records POSTs and answers from a script of (status, headers) pairs; the last entry repeats."""

    def __init__(self, script):
        self.script = script
        self.posts: list[tuple[float, bytes]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.posts.append((time.monotonic(), body))
                status, headers = outer.script[min(len(outer.posts) - 1, len(outer.script) - 1)]
                if status == "drop":
                    self.connection.close()
                    return
                payload = b"{}"
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ExporterRetryTest(unittest.TestCase):
    def setUp(self):
        self.srv = None

    def tearDown(self):
        pb.shutdown()
        if self.srv:
            self.srv.close()

    def _init(self, script):
        self.srv = _ScriptedServer(script)
        pb.init(self.srv.url, service_name="retry-test", flush_interval=60, capture_http=False)

    def _span(self):
        with pb.span("op"):
            pass
        pb.flush()

    def test_429_with_retry_after_is_retried_and_delivered(self):
        self._init([(429, {"Retry-After": "1"}), (200, {})])
        start = time.monotonic()
        self._span()
        elapsed = time.monotonic() - start
        self.assertEqual(len(self.srv.posts), 2)
        self.assertEqual(self.srv.posts[0][1], self.srv.posts[1][1], "the same batch must be resent")
        self.assertGreaterEqual(self.srv.posts[1][0] - self.srv.posts[0][0], 1.0, "Retry-After must be honored")
        self.assertGreaterEqual(elapsed, 1.0)

    def test_503_then_success_delivers(self):
        self._init([(503, {}), (200, {})])
        self._span()
        self.assertEqual(len(self.srv.posts), 2)

    def test_connection_error_is_retried(self):
        self._init([("drop", {}), (200, {})])
        self._span()
        self.assertEqual(len(self.srv.posts), 2)

    def test_401_is_not_retried(self):
        self._init([(401, {})])
        self._span()
        self.assertEqual(len(self.srv.posts), 1)

    def test_queue_is_bounded_and_drops_oldest(self):
        cfg = tracing.Config(base_url="http://127.0.0.1:1", url="http://127.0.0.1:1/v1/traces",
                             api_key="test", service_name="retry-test", flush_interval=60)
        exporter = tracing._Exporter(cfg)
        try:
            with mock.patch.object(tracing, "_QUEUE_MAX_SPANS", 8):
                spans = [object() for _ in range(20)]
                for s in spans:
                    exporter.add(s)
            self.assertEqual(len(exporter.queue), 8)
            self.assertEqual(exporter.dropped, 12)
            self.assertIs(exporter.queue[0], spans[12], "the oldest spans are dropped, the newest kept")
            self.assertIs(exporter.queue[-1], spans[-1])
        finally:
            exporter.stop()

    def test_gives_up_after_the_retry_budget(self):
        self._init([(500, {})])
        with mock.patch.object(tracing, "_EXPORT_RETRY_SECONDS", 2.5):
            start = time.monotonic()
            self._span()
            elapsed = time.monotonic() - start
        # attempts at ~0s and ~1s; the next 2s backoff would pass the 2.5s budget, so it drops the batch
        self.assertEqual(len(self.srv.posts), 2)
        self.assertLess(elapsed, 2.5)
        body = json.loads(self.srv.posts[0][1])
        self.assertIn("resourceSpans", body)


if __name__ == "__main__":
    unittest.main()
