"""OpenAI wire-contract tests. No live API calls or real credentials."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib import error, request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import provider

DUMMY = "not-a-real-openai-key-for-testing"


class Upstream(io.BytesIO):
    def __init__(self, body, content_type="text/event-stream"):
        super().__init__(body)
        self.headers = {"Content-Type": content_type}


def response(text="안녕하세요", model="gpt-6.1-sol", status="completed", reason=None):
    return {"id": "resp_test", "status": status, "model": model,
            "incomplete_details": {"reason": reason} if reason else None,
            "output": [{"type": "reasoning", "summary": [{"text": "private-reasoning"}]},
                       {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": 21, "output_tokens": 8, "total_tokens": 29}}


def sse(text="안녕하세요", model="gpt-6.1-sol", status="completed", reason=None):
    events = [{"type": "response.created", "response": {"status": "in_progress"}},
              {"type": "response.reasoning_summary_text.delta", "delta": "private-reasoning"},
              {"type": "response.output_text.delta", "delta": text},
              {"type": "response.incomplete" if status == "incomplete" else "response.completed",
               "response": response(text, model, status, reason)}]
    return "".join("data: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n" for event in events).encode()


class ProviderTests(unittest.TestCase):
    def test_payload_uses_selected_model_responses_store_false_and_fixed_https(self):
        messages = [{"role": "user", "content": "질문"}, {"role": "assistant", "content": "이전 답변"},
                    {"role": "user", "content": "continue"}]
        with patch.object(request, "build_opener") as build:
            provider.openai_request(DUMMY, messages, True, "gpt-6-luna", 8192)
        req = build.return_value.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.openai.com/v1/responses")
        self.assertEqual(json.loads(req.data), {"model": "gpt-6-luna", "input": messages,
                                               "stream": True, "store": False, "max_output_tokens": 8192})
        self.assertEqual(req.get_header("Authorization"), "Bearer " + DUMMY)
        handlers = build.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsNone(handlers[1].redirect_request(req, None, 302, "", {}, "https://evil.invalid"))

    def test_http_errors_do_not_echo_provider_body_or_credentials(self):
        for status in (400, 401, 403, 404, 429, 500, 302):
            with self.subTest(status=status), patch.object(request, "build_opener") as build:
                build.return_value.open.side_effect = error.HTTPError(provider.API_URL, status, DUMMY, {}, io.BytesIO(DUMMY.encode()))
                with self.assertRaises(provider.APIError) as raised:
                    provider.openai_request(DUMMY, [{"role": "user", "content": "q"}], False)
                self.assertNotIn(DUMMY, raised.exception.message)

    def test_visible_text_stream_and_usage_ignore_reasoning(self):
        events = list(provider.response_events(Upstream(sse("```python\nprint('한글')\n```")), True))
        self.assertEqual(events[0]["content"], "```python\nprint('한글')\n```")
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["usage"]["total_tokens"], 29)
        self.assertNotIn("private-reasoning", json.dumps(events))

    def test_nonstream_parses_output_array_and_refusal(self):
        value = response("first")
        value["output"].append({"type":"message", "role":"assistant", "content":[{"type":"refusal", "refusal":"cannot help"}]})
        events = list(provider.response_events(Upstream(json.dumps(value).encode(), "application/json"), False))
        self.assertEqual(events[0]["content"], "first\n\ncannot help")
        self.assertEqual(events[-1]["model"], "gpt-6.1-sol")

    def test_refusal_delta_is_displayed(self):
        body = "data: " + json.dumps({"type":"response.refusal.delta", "delta":"cannot help"}) + "\n\n"
        body += "data: " + json.dumps({"type":"response.completed", "response":response("cannot help")}) + "\n\n"
        events = list(provider.response_events(Upstream(body.encode()), True))
        self.assertEqual(events[0]["content"], "cannot help")

    def test_incomplete_output_limit_is_explicit(self):
        events = list(provider.response_events(Upstream(sse("partial", status="incomplete", reason="max_output_tokens")), True))
        self.assertEqual(events[-1]["finish_reason"], "length")
        self.assertEqual(events[0]["content"], "partial")

    def test_missing_terminal_failed_and_empty_responses_are_errors(self):
        for body in (b"data: [DONE]\n\n", b'data: {"type":"response.output_text.delta","delta":"partial"}\n\n',
                     b'data: {"type":"response.failed","response":{"error":"secret-body"}}\n\n',
                     sse("")):
            with self.subTest(body=body), self.assertRaises(provider.APIError):
                list(provider.response_events(Upstream(body), True))

    def test_completed_payload_can_supply_text_when_no_deltas_arrive(self):
        body = ("data: " + json.dumps({"type":"response.completed", "response":response("fallback")}) + "\n\n").encode()
        events = list(provider.response_events(Upstream(body), True))
        self.assertEqual(events[0]["content"], "fallback")
        self.assertEqual(events[-1]["type"], "done")
