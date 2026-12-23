import json
import unittest

from playback.fixtures import Replay, fixture_key, is_skipped, normalize_url, redact_body, redact_headers, set_skip_hosts, DEFAULT_SKIP_HOSTS


def fx(method, url, body="", status=200, resp="{}"):
    return {"method": method, "url": url, "request": {"headers": {}, "body": body},
            "response": {"status": status, "reason": "", "headers": {"content-type": "application/json"}, "bodyEncoding": "utf8", "body": resp}}


class FixtureKeyTest(unittest.TestCase):
    def test_query_order_and_fragment_do_not_matter(self):
        self.assertEqual(normalize_url("HTTP://Api.X/p?b=2&a=1#frag"), "http://api.x/p?a=1&b=2")
        self.assertEqual(fixture_key("get", "http://x/p?b=2&a=1", ""), fixture_key("GET", "http://x/p?a=1&b=2", ""))

    def test_json_body_canonical_and_secrets_ignored(self):
        k1 = fixture_key("POST", "http://x/r", json.dumps({"a": 1, "b": {"c": 2}, "api_key": "one"}))
        k2 = fixture_key("POST", "http://x/r", json.dumps({"b": {"c": 2}, "a": 1, "api_key": "two"}))
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, fixture_key("POST", "http://x/r", json.dumps({"a": 2, "b": {"c": 2}})))

    def test_ignored_params_and_body_keys(self):
        self.assertEqual(fixture_key("GET", "http://x/p?ts=1&q=a", "", ignore_query_params=["ts"]),
                         fixture_key("GET", "http://x/p?ts=2&q=a", "", ignore_query_params=["ts"]))
        self.assertEqual(fixture_key("POST", "http://x", '{"id":"1","q":1}', ignore_body_keys=["id"]),
                         fixture_key("POST", "http://x", '{"id":"2","q":1}', ignore_body_keys=["id"]))

    def test_redaction(self):
        self.assertEqual(redact_headers({"Authorization": "Bearer x", "Accept": "a", "traceparent": "t"}),
                         {"authorization": "[REDACTED]", "accept": "a"})
        self.assertEqual(json.loads(redact_body('{"password":"p","nested":{"Token":"t"},"x":1}')),
                         {"password": "[REDACTED]", "nested": {"Token": "[REDACTED]"}, "x": 1})
        self.assertEqual(redact_body("not json"), "not json")

    def test_skip_hosts(self):
        self.assertTrue(is_skipped("api.anthropic.com"))
        self.assertTrue(is_skipped("eu.api.openai.com"))
        self.assertFalse(is_skipped("api.mycorp.com"))
        set_skip_hosts([*DEFAULT_SKIP_HOSTS, "llm.mycorp.com"])
        try:
            self.assertTrue(is_skipped("llm.mycorp.com"))
        finally:
            set_skip_hosts(DEFAULT_SKIP_HOSTS)


class ReplayTest(unittest.TestCase):
    def test_same_key_served_in_recorded_order_then_repeats_last(self):
        r = Replay([fx("GET", "http://x/a", resp='{"n":1}'), fx("GET", "http://x/a", resp='{"n":2}')])
        self.assertEqual([r.next("GET", "http://x/a", "")["response"]["body"] for _ in range(3)], ['{"n":1}', '{"n":2}', '{"n":2}'])
        self.assertEqual(r.stats()["hits"], 3)

    def test_exhausted_error_and_miss(self):
        r = Replay([fx("GET", "http://x/a")], on_exhausted="error")
        self.assertIsNotNone(r.next("GET", "http://x/a", ""))
        self.assertIsNone(r.next("GET", "http://x/a", ""))
        self.assertIsNone(r.next("GET", "http://x/b", ""))
        self.assertEqual(len(r.stats()["misses"]), 2)

    def test_unused_count(self):
        r = Replay([fx("GET", "http://x/a"), fx("POST", "http://x/b", body='{"q":1}')])
        r.next("GET", "http://x/a", "")
        self.assertEqual(r.stats()["unused"], 1)


if __name__ == "__main__":
    unittest.main()
