"""Offline local HTTP integration tests, including Windows credential encryption."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import error, request
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import account
from config import Settings
from test_knowledge import chat as make_chat
from test_provider import Upstream, sse, response, DUMMY


@unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
class AppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("GPT_TEST_TMP"))
        self.root = Path(self.temp.name)
        self.server = app.ChatServer(0, self.root)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = self.server.origin

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(2)
        self.temp.cleanup()

    def call(self, path, body=None, **headers):
        defaults = {"Content-Type":"application/json", "Origin":self.origin, "X-GPT-Request":"1"} if body is not None else {}
        defaults.update(headers)
        req = request.Request(self.origin + path, data=json.dumps(body).encode() if body is not None else None, headers=defaults)
        try:
            with request.urlopen(req, timeout=5) as res:
                return res.status, res.read(), res.headers
        except error.HTTPError as res:
            with res: return res.code, res.read(), res.headers

    def save_key(self):
        self.assertEqual(self.call("/api/key", {"key":DUMMY})[0], 200)

    def pending_chat(self, model="gpt-6.1-sol", question="Apollo timeout?"):
        chat = make_chat(title="New local chat")
        chat.update(model=model, concepts=[])
        chat["messages"][0]["content"] = question
        chat["messages"][-1].update(content="", status="pending")
        return self.server.vault.save(chat)[0]

    def ask(self, chat, **kwargs):
        return self.call("/api/chat", {"chat_id":chat["id"], "answer_id":chat["messages"][-1]["id"],
                                      "revision":chat["revision"], **kwargs})

    def test_port_selection_avoids_occupied_port_in_requested_range(self):
        first = app.create_server(None, self.root / 'port-first')
        try:
            second = app.create_server(None, self.root / 'port-second')
            try:
                self.assertTrue(3000 <= first.server_port <= 5000)
                self.assertTrue(3000 <= second.server_port <= 5000)
                self.assertNotEqual(first.server_port, second.server_port)
            finally: second.server_close()
        finally: first.server_close()

    def test_key_is_encrypted_persistent_and_isolated_from_old_provider(self):
        (self.root / "baseten-key.dpapi").write_bytes(b"old-provider-test-only")
        self.assertFalse(json.loads(self.call("/api/status")[1])["configured"])
        self.save_key()
        self.assertNotIn(DUMMY.encode(), self.server.store.path.read_bytes())
        self.assertEqual(app.SecretStore(self.root).load(), DUMMY)
        self.assertEqual((self.root / "baseten-key.dpapi").read_bytes(), b"old-provider-test-only")
        raw = self.call("/api/status")[1]
        self.assertNotIn(DUMMY.encode(), raw)
        self.assertEqual(json.loads(raw)["app"], "openai-local-chat-v1")
        self.assertEqual(self.call("/api/key/delete", {})[0], 200)
        self.assertFalse(self.server.store.path.exists())

    def test_origin_host_and_request_header_guards(self):
        self.assertEqual(self.call("/api/status", Host="evil.invalid")[0], 403)
        self.assertEqual(self.call("/api/key", {"key":DUMMY}, Origin="https://evil.invalid")[0], 403)
        self.assertEqual(self.call("/api/key", {"key":DUMMY}, **{"X-GPT-Request":""})[0], 403)
        self.assertEqual(self.call("/api/settings", {"model":"gpt-6-luna"}, **{"Sec-Fetch-Site":"cross-site"})[0], 403)

    def test_no_key_prevents_api_calls(self):
        with patch.object(app, "openai_request") as mock:
            self.assertEqual(self.call("/api/chat", {"messages":[{"role":"user", "content":"q"}]})[0], 401)
        mock.assert_not_called()

    def test_model_settings_persist_and_invalid_values_do_not_replace_them(self):
        self.assertEqual(self.call("/api/settings", {"model":"gpt-6-luna", "max_output_tokens":8192})[0], 200)
        self.assertEqual(Settings(self.root).load(), {"model":"gpt-6-luna", "max_output_tokens":8192,
                                                    "reasoning_effort":"default", "reasoning_by_model":{}})
        for body in ({"model":"https://evil.invalid"}, {"max_output_tokens":0}, {"max_output_tokens":True}):
            self.assertEqual(self.call("/api/settings", body)[0], 400)
        self.assertEqual(Settings(self.root).load()["model"], "gpt-6-luna")

    def test_corrupt_settings_and_vault_are_reported(self):
        self.server.store.path.write_bytes(b"not-a-dpapi-blob")
        data = json.loads(self.call("/api/status")[1])
        self.assertFalse(data["configured"]); self.assertTrue(data["vault_error"])
        (self.root / "settings.json").write_text("broken", encoding="utf-8")
        self.assertEqual(self.call("/api/settings")[0], 422)

    def test_ad_hoc_chat_uses_explicit_model_and_keeps_history(self):
        self.save_key()
        messages = [{"role":"user", "content":"first"}, {"role":"assistant", "content":"answer"}, {"role":"user", "content":"continue"}]
        with patch.object(app, "openai_request", return_value=Upstream(sse(model="gpt-6-luna"))) as mock:
            code, raw, _ = self.call("/api/chat", {"messages":messages, "model":"gpt-6-luna"})
        self.assertEqual(code, 200)
        mock.assert_called_once_with(DUMMY, messages, True, "gpt-6-luna", 16384, "default")
        self.assertEqual(json.loads(raw.splitlines()[-1])["type"], "done")

    def test_saved_chat_uses_its_model_and_preserves_usage_in_markdown(self):
        self.save_key()
        target = self.pending_chat(model="gpt-6-luna")
        self.server.settings.save({"model":"gpt-6-astra", "max_output_tokens":8192})
        with patch.object(app, "openai_request", return_value=Upstream(sse("코드 답변", "gpt-6-luna-2026-11-01"))) as mock:
            code, raw, _ = self.ask(target, model="gpt-6-astra")
        self.assertEqual(code, 200)
        self.assertEqual(mock.call_args.args[3:], ("gpt-6-luna", 8192, "default"))
        saved = app.KnowledgeVault(self.root).get(target["id"])
        answer = saved["messages"][-1]
        self.assertEqual(answer["model"], "gpt-6-luna-2026-11-01")
        self.assertEqual(answer["usage"]["total_tokens"], 29)
        self.assertEqual(answer["content"], "코드 답변")
        self.assertEqual(answer["status"], "complete")
        self.assertEqual(json.loads(raw.splitlines()[-1])["revision"], saved["revision"])

    def test_cross_chat_references_can_be_enabled_and_disabled(self):
        self.save_key(); self.server.vault.save(make_chat())
        for enabled in (True, False):
            target = self.pending_chat()
            with patch.object(app, "openai_request", return_value=Upstream(sse("17 seconds"))) as mock:
                self.assertEqual(self.ask(target, use_knowledge=enabled)[0], 200)
            self.assertEqual("<local_reference_data>" in mock.call_args.args[1][-1]["content"], enabled)
            saved = self.server.vault.get(target["id"])
            self.assertEqual(bool(saved["messages"][-1]["sources"]), enabled)

    def test_nonstream_response_and_output_limit_note(self):
        self.save_key(); target = self.pending_chat()
        body = json.dumps(response("partial code", status="incomplete", reason="max_output_tokens")).encode()
        with patch.object(app, "openai_request", return_value=Upstream(body, "application/json")):
            _, raw, _ = self.ask(target, stream=False)
        self.assertEqual(json.loads(raw.splitlines()[-1])["finish_reason"], "length")
        self.assertIn("길이 제한", self.server.vault.get(target["id"])["messages"][-1]["note"])

    def test_partial_response_is_saved_as_failed_and_not_retrieved(self):
        self.save_key(); target = self.pending_chat(question="unrelated")
        body = b'data: {"type":"response.output_text.delta","delta":"unique-partial"}\n\n'
        with patch.object(app, "openai_request", return_value=Upstream(body)):
            _, raw, _ = self.ask(target)
        self.assertEqual(json.loads(raw.splitlines()[-1])["type"], "error")
        answer = self.server.vault.get(target["id"])["messages"][-1]
        self.assertEqual(answer["content"], "unique-partial")
        self.assertEqual(answer["status"], "failed")
        self.assertFalse(self.server.vault.search("unique-partial"))

    def test_provider_failure_keeps_saved_question(self):
        self.save_key(); target = self.pending_chat()
        with patch.object(app, "openai_request", side_effect=app.AppError("Offline failure", 502)):
            self.assertEqual(self.ask(target)[0], 502)
        self.assertEqual(self.server.vault.get(target["id"])["messages"][-1]["status"], "failed")

    def test_bad_messages_and_model_never_reach_provider(self):
        self.save_key()
        with patch.object(app, "openai_request") as mock:
            for messages in ([], [{"role":"system", "content":"bad"}], [{"role":"user", "content":42}]):
                self.assertEqual(self.call("/api/chat", {"messages":messages})[0], 400)
            self.assertEqual(self.call("/api/chat", {"messages":[{"role":"user", "content":"q"}], "model":"https://evil.invalid"})[0], 400)
        mock.assert_not_called()

    def test_static_headers_and_private_files(self):
        self.save_key()
        code, raw, headers = self.call("/")
        self.assertEqual(code, 200); self.assertIn(b"GPT Local", raw)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        for path in ("/data/openai-key.dpapi", "/static/../data/openai-key.dpapi", "/app.py"):
            self.assertEqual(self.call(path)[0], 404)

    def test_live_models_cache_is_invalidated_by_key_replacement_and_deletion(self):
        self.save_key()
        with patch.object(account, "openai_get", return_value={"data":[{"id":"account-only-model"}]}) as api:
            self.assertEqual(json.loads(self.call("/api/models")[1])["models"], [{"id":"account-only-model"}])
            self.call("/api/models"); self.assertEqual(api.call_count, 1)
            self.call("/api/key", {"key":"sk-DISPOSABLE-MOCK-ROTATED-KEY"})
            self.call("/api/models"); self.assertEqual(api.call_args.args[0], "sk-DISPOSABLE-MOCK-ROTATED-KEY")
            self.call("/api/key/delete", {})
            self.assertEqual(self.call("/api/models")[0], 401)
            self.assertEqual(api.call_count, 2)

    def test_admin_key_is_encrypted_separate_guarded_never_used_for_chat(self):
        self.save_key()
        self.assertEqual(self.call("/api/admin-key", {"key":"sk-admin-offline"}, Origin="https://evil.invalid")[0],403)
        self.assertEqual(self.call("/api/admin-key", {"key":"sk-admin-offline"})[0],200)
        self.assertNotIn(b"sk-admin-offline",self.server.admin_store.path.read_bytes())
        self.assertEqual(self.server.store.load(),DUMMY)
        self.assertEqual(self.call("/data/openai-admin-key.dpapi")[0],404)
        with patch.object(account, "openai_get", return_value={"data":[],"has_more":False}) as api:
            raw = self.call("/api/usage/organization", {})[1]
        self.assertEqual(api.call_args.args[0],"sk-admin-offline"); self.assertNotIn(b"sk-admin-offline",raw)
        self.assertEqual(self.call("/api/admin-key/delete", {})[0],200)
        self.assertEqual(json.loads(self.call("/api/usage/organization", {})[1])["status"],"admin_required")

    def test_receipts_survive_chat_deletion_and_ad_hoc_calls_are_counted(self):
        self.save_key(); target = self.pending_chat()
        with patch.object(app,"openai_request",side_effect=lambda *a: Upstream(sse())):
            self.ask(target)
            saved = self.server.vault.get(target["id"])
            self.call("/api/chats/archive", {"chats":[{"id":saved["id"],"revision":saved["revision"]}]})
            self.call("/api/chat", {"messages":[{"role":"user","content":"another"}]})
        value = json.loads(self.call("/api/usage/local")[1])
        self.assertEqual(value["requests"],2); self.assertEqual(value["total_tokens"],58)

    def test_corrupt_optional_usage_database_preserves_chat_and_reports_unknown(self):
        self.save_key(); target = self.pending_chat()
        self.server.usage.path.write_bytes(b"corrupt-test-only")
        with patch.object(app,"openai_request",return_value=Upstream(sse())):
            code,raw,_ = self.ask(target)
        self.assertEqual(code,200)
        done = json.loads(raw.splitlines()[-1])
        self.assertEqual(done["type"],"done"); self.assertIn("사용량",done["warning"])
        self.assertEqual(self.server.vault.get(target["id"])["messages"][-1]["status"],"complete")
        self.assertEqual(self.call("/api/usage/local")[0],500)
        self.assertEqual(self.server.usage.path.read_bytes(),b"corrupt-test-only")

    def test_three_concurrent_chats_are_isolated_and_only_same_chat_is_locked(self):
        self.save_key()
        targets = [self.pending_chat(question=f"isolated-{i}") for i in range(3)]
        release = [threading.Event() for _ in targets]
        entered = [threading.Event() for _ in targets]
        def blocked(key, messages, streaming, model, limit, effort):
            i = int(messages[-1]["content"].split("-")[-1])
            entered[i].set()
            if not release[i].wait(4): raise app.AppError("offline barrier timeout",502)
            if i == 0: raise app.AppError("isolated failure",502)
            return Upstream(sse(f"answer-{i}"))
        with patch.object(app,"openai_request",side_effect=blocked), ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(self.ask, chat, use_knowledge=False) for chat in targets]
            try:
                self.assertTrue(all(event.wait(2) for event in entered),"all three providers must enter before any completes")
                self.assertEqual(set(json.loads(self.call("/api/chats")[1])["active_chats"]),{c["id"] for c in targets})
                self.assertEqual(self.ask(targets[0])[0],409)
                self.assertEqual(self.call("/api/chats/save",{"chat":targets[1]})[0],409)
                self.assertEqual(self.call("/api/chats/archive",{"chats":[{"id":targets[1]["id"],"revision":targets[1]["revision"]}]})[0],409)
                idle = self.pending_chat(question="independent")
                self.assertEqual(self.call("/api/chats/save",{"chat":idle})[0],200)
                release[0].set(); self.assertEqual(jobs[0].result(timeout=3)[0],502)
                self.assertEqual(self.server.active_chats,{targets[1]["id"],targets[2]["id"]})
                release[2].set(); self.assertEqual(jobs[2].result(timeout=3)[0],200)
                self.assertEqual(self.server.vault.get(targets[2]["id"])["messages"][-1]["content"],"answer-2")
                self.assertIn(targets[1]["id"],self.server.active_chats)
            finally:
                for event in release: event.set()
            self.assertEqual(jobs[1].result(timeout=3)[0],200)
        self.assertFalse(self.server.active_chats)
        self.assertEqual(self.server.vault.get(targets[0]["id"])["messages"][-1]["status"],"failed")
        self.assertEqual(self.server.vault.get(targets[1]["id"])["messages"][-1]["content"],"answer-1")
        self.assertEqual(json.loads(self.call("/api/usage/local")[1])["requests"],2)

    def test_stored_chat_effort_reaches_provider_and_is_preserved_in_markdown(self):
        self.save_key(); target = self.pending_chat()
        target["reasoning_effort"] = "high"
        target = self.server.vault.save(target)[0]
        with patch.object(app,"openai_request",return_value=Upstream(sse())) as api:
            self.assertEqual(self.ask(target,reasoning_effort="none")[0],200)
        self.assertEqual(api.call_args.args[-1],"high")
        saved = self.server.vault.get(target["id"])
        self.assertEqual(saved["reasoning_effort"],"high")
        self.assertEqual(saved["messages"][-1]["reasoning_effort"],"high")
        self.assertIn("추론 수준: high",(self.root/'chats'/(target['id']+'.md')).read_text(encoding='utf-8'))

    def test_reasoning_options_settings_and_invalid_requests(self):
        profile = json.loads(self.call("/api/reasoning?model=gpt-6.1-sol")[1])
        self.assertIn("max",profile["levels"]); self.assertNotIn("none",profile["levels"])
        self.assertEqual(json.loads(self.call("/api/reasoning?model=gpt-4.1")[1])["levels"],[])
        self.assertEqual(self.call("/api/settings",{"model":"gpt-6.1-sol","reasoning_effort":"none"})[0],400)
        self.save_key()
        with patch.object(app,"openai_request") as api:
            self.assertEqual(self.call("/api/chat",{"messages":[{"role":"user","content":"q"}],"reasoning_effort":"ultra"})[0],400)
            self.assertEqual(self.call("/api/chat",{"chat_id":[]})[0],400)
        api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
