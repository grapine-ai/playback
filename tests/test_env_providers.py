"""The .env loader, model settings (LLM_PROVIDER / LLM_URL / LLM_API_KEY / LLM_MODEL) and judge settings (JUDGE_*)."""
import os
import tempfile
import unittest

import playback as pb
from playback.env import load_env, parse_env
from playback.evals import llm_judge
from playback.providers import ProviderConfigError, judge_enabled, resolve, resolve_judge, selected_provider

from tests.envtools import settings


class ParseEnvTest(unittest.TestCase):
    def test_syntax(self):
        text = """
# comment
A=plain
export B=with-export
C="quoted # not a comment"
D='single quoted'
E=value   # trailing comment
F=        # only a comment: empty
G=
H="line\\nbreak"
  I = spaced
not a valid line
"""
        v = parse_env(text)
        self.assertEqual(v["A"], "plain")
        self.assertEqual(v["B"], "with-export")
        self.assertEqual(v["C"], "quoted # not a comment")
        self.assertEqual(v["D"], "single quoted")
        self.assertEqual(v["E"], "value")
        self.assertEqual(v["F"], "")
        self.assertEqual(v["G"], "")
        self.assertEqual(v["H"], "line\nbreak")
        self.assertEqual(v["I"], "spaced")
        self.assertNotIn("not a valid line", v)

    def test_template_sets_nothing_when_copied_unchanged(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "..", ".env.example"), encoding="utf-8") as f:
            values = parse_env(f.read())
        for key in ("LLM_PROVIDER", "LLM_URL", "LLM_API_KEY", "LLM_MODEL", "JUDGE_ENABLED"):
            self.assertIn(key, values)
        self.assertEqual({k: v for k, v in values.items() if v and k != "JUDGE_ENABLED"}, {})
        self.assertEqual(values["JUDGE_ENABLED"], "false")


class LoadEnvTest(unittest.TestCase):
    def _file(self, text):
        f = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8")
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_real_environment_wins_and_empty_values_are_skipped(self):
        path = self._file("LLM_PROVIDER=from-file\nLLM_MODEL=from-file\nLLM_URL=\n")
        with settings(LLM_PROVIDER="from-env"):
            self.assertEqual(load_env(path), path)
            self.assertEqual(os.environ["LLM_PROVIDER"], "from-env")
            self.assertEqual(os.environ["LLM_MODEL"], "from-file")
            self.assertNotIn("LLM_URL", os.environ)
            load_env(path, override=True)
            self.assertEqual(os.environ["LLM_PROVIDER"], "from-file")

    def test_env_file_variable_and_missing_file(self):
        path = self._file("LLM_MODEL=x\n")
        old = os.environ.get("PLAYBACK_ENV_FILE")
        try:
            with settings():
                os.environ["PLAYBACK_ENV_FILE"] = path
                self.assertEqual(load_env(), path)
                os.environ["PLAYBACK_ENV_FILE"] = path + ".missing"
                self.assertIsNone(load_env())
        finally:
            os.environ.pop("PLAYBACK_ENV_FILE", None)
            if old is not None:
                os.environ["PLAYBACK_ENV_FILE"] = old


class ProviderTest(unittest.TestCase):
    def test_empty_provider_means_offline(self):
        with settings():
            self.assertEqual(selected_provider(), "offline")
            with self.assertRaisesRegex(ProviderConfigError, "set LLM_PROVIDER"):
                resolve()
        with settings(LLM_PROVIDER="OpenRouter"):
            self.assertEqual(selected_provider(), "openrouter")

    def test_builtin_defaults_and_overrides(self):
        with settings(LLM_PROVIDER="openrouter", LLM_API_KEY="k", LLM_MODEL="vendor/model"):
            cfg = resolve()
            self.assertEqual((cfg.name, cfg.api, cfg.base_url, cfg.api_key, cfg.model),
                             ("openrouter", "openai", "https://openrouter.ai/api/v1", "k", "vendor/model"))
        with settings(LLM_PROVIDER="openai", LLM_API_KEY="k", LLM_URL="https://proxy.example/v1"):
            cfg = resolve()
            self.assertEqual((cfg.base_url, cfg.model), ("https://proxy.example/v1", "gpt-6.2-astra"))
            self.assertIn("proxy.example", pb.live_hosts())          # a proxy URL is kept live automatically
        with settings(LLM_PROVIDER="anthropic", LLM_API_KEY="k"):
            cfg = resolve()
            self.assertEqual((cfg.api, cfg.base_url, cfg.model), ("anthropic", None, "claude-opus-5-5"))
        with settings(LLM_PROVIDER="openai", LLM_API_KEY="env-key"):
            cfg = resolve(api_key="arg-key", model="arg-model")    # arguments win over the environment
            self.assertEqual((cfg.api_key, cfg.model), ("arg-key", "arg-model"))

    def test_clear_errors_for_missing_settings(self):
        with settings(LLM_PROVIDER="openrouter"):
            with self.assertRaisesRegex(ProviderConfigError, "LLM_API_KEY is not set"):
                resolve()
        with settings(LLM_PROVIDER="openrouter", LLM_API_KEY="k"):
            with self.assertRaisesRegex(ProviderConfigError, "LLM_MODEL is not set"):
                resolve()
        with settings(LLM_PROVIDER="gateway"):
            with self.assertRaisesRegex(ProviderConfigError, "set LLM_URL"):
                resolve()

    def test_local_and_custom_providers(self):
        with settings(LLM_PROVIDER="ollama", LLM_MODEL="llama3.1"):
            cfg = resolve()
            self.assertEqual((cfg.base_url, cfg.api_key), ("http://127.0.0.1:11434/v1", "not-needed"))
            self.assertIn("127.0.0.1:11434", pb.live_hosts())       # only that port, not the whole host
        with settings(LLM_PROVIDER="gateway", LLM_URL="https://llm.corp.internal/v1", LLM_MODEL="m"):
            cfg = resolve()
            self.assertEqual((cfg.name, cfg.api, cfg.api_key, cfg.model), ("gateway", "openai", "not-needed", "m"))
            self.assertIn("llm.corp.internal", pb.live_hosts())


class JudgeSettingsTest(unittest.TestCase):
    def test_switch(self):
        for value, expected in [(None, False), ("false", False), ("0", False), ("true", True), ("ON", True), ("1", True)]:
            with settings(JUDGE_ENABLED=value):
                self.assertEqual(judge_enabled(), expected, value)

    def test_disabled_judge_makes_no_calls_and_needs_no_settings(self):
        with settings():
            s = llm_judge("rubric")
            self.assertFalse(s.enabled)
            self.assertEqual(s.disabled_reason, "JUDGE_ENABLED is off")

    def test_judge_inherits_llm_settings(self):
        with settings(LLM_PROVIDER="openrouter", LLM_API_KEY="k", LLM_MODEL="agent-model", JUDGE_MODEL="judge-model"):
            cfg = resolve_judge()
            self.assertEqual((cfg.name, cfg.api_key, cfg.model), ("openrouter", "k", "judge-model"))

    def test_judge_with_its_own_provider_does_not_borrow_the_agent_key(self):
        with settings(LLM_PROVIDER="openrouter", LLM_API_KEY="openrouter-key", LLM_MODEL="m", JUDGE_PROVIDER="anthropic"):
            with self.assertRaisesRegex(ProviderConfigError, "JUDGE_API_KEY is not set"):
                resolve_judge()
        with settings(LLM_PROVIDER="offline", JUDGE_PROVIDER="anthropic", JUDGE_API_KEY="ak"):
            cfg = resolve_judge()                                    # offline agent, real judge
            self.assertEqual((cfg.name, cfg.api_key, cfg.model), ("anthropic", "ak", "claude-opus-5-5"))

    def test_enabled_without_any_model_fails_fast(self):
        with settings(JUDGE_ENABLED="true"):
            with self.assertRaisesRegex(ProviderConfigError, "JUDGE_ENABLED is on but no judge model"):
                llm_judge("rubric")


if __name__ == "__main__":
    unittest.main()
