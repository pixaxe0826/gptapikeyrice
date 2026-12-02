"""Documented effort ranges, backwards-compatible settings, and wire contract."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib import request

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from config import Settings, reasoning_profile, validate_effort
import provider
from knowledge import checked_chat, parse_chat, render_chat
from test_knowledge import chat


class ReasoningTests(unittest.TestCase):
    def test_model_profiles_include_snapshots_and_finetunes(self):
        self.assertNotIn("none",reasoning_profile("gpt-6.1-sol-2026-11-01")["levels"])
        self.assertIn("none",reasoning_profile("gpt-6-luna")["levels"])
        self.assertIn("minimal",reasoning_profile("gpt-5")["levels"])
        self.assertNotIn("max",reasoning_profile("gpt-5.5")["levels"])
        self.assertEqual(reasoning_profile("ft:gpt-4.1:org:name:id")["levels"],[])
        self.assertFalse(reasoning_profile("future-text-model")["known"])
        with self.assertRaises(ValueError): validate_effort("none","gpt-6.1-sol")
        with self.assertRaises(ValueError): validate_effort("high","gpt-4o")

    def test_existing_settings_and_model_preferences_survive_roundtrip(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("GPT_TEST_TMP")) as directory:
            settings = Settings(directory)
            settings.path.write_text(json.dumps({"model":"gpt-6.1-sol","max_output_tokens":8192}),encoding="utf-8")
            self.assertEqual(settings.load()["reasoning_effort"],"default")
            settings.save({"model":"gpt-6.1-sol","reasoning_effort":"high"})
            settings.save({"model":"gpt-6-luna","reasoning_effort":"low"})
            restored = Settings(directory).save({"model":"gpt-6.1-sol"})
            self.assertEqual(restored["reasoning_effort"],"high")
            self.assertEqual(restored["reasoning_by_model"]["gpt-6-luna"],"low")
            with self.assertRaises(ValueError): settings.save({"model":"gpt-6.1-sol","reasoning_effort":"none"})
            self.assertEqual(settings.load()["reasoning_effort"],"high")

    def test_legacy_chat_gets_default_without_changing_original_messages(self):
        original = checked_chat(chat(answer="```python\n    print('한글')\n```"))
        value = parse_chat(render_chat(original))
        self.assertEqual(value["reasoning_effort"],"default")
        self.assertEqual(value["messages"][-1]["reasoning_effort"],"default")
        value["reasoning_effort"] = "high"
        value = parse_chat(render_chat(value))
        self.assertEqual(value["reasoning_effort"],"high")
        self.assertEqual(value["messages"][-1]["reasoning_effort"],"default")
        self.assertEqual(value["messages"][-1]["content"],original["messages"][-1]["content"])

    def test_responses_payload_omits_default_and_includes_explicit_effort(self):
        for model,effort in (("gpt-6.1-sol","default"),("gpt-6.1-sol","max"),("gpt-6-luna","none"),("future-model","high")):
            with self.subTest(model=model,effort=effort),patch.object(request,"build_opener") as build:
                provider.openai_request("sk-offline-test",[{"role":"user","content":"q"}],True,model,8192,effort)
                body = json.loads(build.return_value.open.call_args.args[0].data)
                if effort == "default": self.assertNotIn("reasoning",body)
                else: self.assertEqual(body["reasoning"],{"effort":effort})
        with patch.object(request,"build_opener") as build:
            with self.assertRaises(provider.APIError): provider.openai_request("sk-offline-test",[],False,"gpt-6.1-sol",8192,"none")
            build.assert_not_called()
