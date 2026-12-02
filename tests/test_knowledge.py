"""Storage and retrieval contracts, using disposable synthetic conversations."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from knowledge import KnowledgeVault, VaultError, add_references, words


def chat(title="Apollo API", answer="Apollo uses FastAPI. Timeout is 17 seconds."):
    return {"id": str(uuid4()), "title": title, "revision": 0, "shared": True,
            "concepts": ["Apollo", "FastAPI"], "messages": [
                {"id": str(uuid4()), "role": "user", "content": "Apollo implementation?", "status": "complete"},
                {"id": str(uuid4()), "role": "assistant", "content": answer, "status": "complete"}]}


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("MUSE_TEST_TMP"))
        self.root = Path(self.temp.name)
        self.vault = KnowledgeVault(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_korean_particles_and_punctuation_keep_concepts_but_drop_request_words(self):
        self.assertEqual(words("아폴로의 FastAPI를 다시 알려줘."), ["아폴로", "fastapi"])

    def test_markdown_roundtrip_preserves_unicode_code_and_marker_like_content(self):
        text = "```python\r\ndef f():\r\n    return '한글'\r\n```\r\n<!-- muse-message-v2 {} -->\n끝"
        value = chat(answer=text)
        saved, warning = self.vault.save(value)
        self.assertIsNone(warning)
        self.assertEqual(KnowledgeVault(self.root).get(saved["id"])["messages"][1]["content"], text)
        raw = (self.root / "chats" / (saved["id"] + ".md")).read_bytes()
        self.assertIn(text.encode(), raw)
        self.assertIn("## ChatGPT".encode(), raw)

    def test_stale_save_and_invalid_paths_cannot_overwrite_a_chat(self):
        value = chat()
        saved, _ = self.vault.save(value)
        stale = deepcopy(value); stale["title"] = "overwrite"
        with self.assertRaises(VaultError) as raised:
            self.vault.save(stale)
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(self.vault.get(saved["id"])["title"], value["title"])
        with self.assertRaises(VaultError):
            self.vault.get("../baseten-key")

    def test_alias_search_excludes_private_failed_and_current_chats(self):
        saved, _ = self.vault.save(chat())
        private = chat(answer="Apollo private secret"); private["shared"] = False
        self.vault.save(private)
        failed = chat(title="Unfinished", answer="Apollo unverified partial")
        failed["concepts"] = []; failed["messages"][0]["content"] = "unrelated"
        failed["messages"][1]["status"] = "interrupted"
        self.vault.save(failed)
        self.vault.set_definitions([{"label": "아폴로", "aliases": ["Apollo"]}])
        sources = self.vault.search("아폴로 타임아웃은?")
        self.assertEqual([s["chat_id"] for s in sources], [saved["id"]])
        self.assertIn("17 seconds", sources[0]["excerpt"])
        self.assertFalse(self.vault.search("아폴로", exclude=saved["id"]))

    def test_index_has_provenance_and_cooccurrence_not_inferred_facts(self):
        saved, _ = self.vault.save(chat())
        graph = self.vault.graph()
        self.assertTrue(graph["nodes"])
        self.assertTrue(all(e["type"] == "co_occurs" for e in graph["relations"]))
        self.assertTrue(any(e["chat_id"] == saved["id"] for e in graph["mentions"]))
        self.assertTrue((self.root / "knowledge" / "index.json").is_file())

    def test_archive_removes_retrieval_but_keeps_markdown_and_prevents_stale_resurrection(self):
        saved, _ = self.vault.save(chat())
        self.vault.archive([{"id": saved["id"], "revision": saved["revision"]}])
        self.assertFalse(self.vault.all())
        self.assertFalse(self.vault.search("Apollo"))
        self.assertEqual(len(list((self.root / "trash").glob("*.md"))), 1)
        saved["revision"] = 0
        with self.assertRaises(VaultError):
            self.vault.save(saved)

    def test_search_budget_and_unrelated_queries(self):
        for index in range(7):
            self.vault.save(chat(title=f"Apollo {index}", answer="Apollo " + "x" * 4000))
        sources = self.vault.search("Apollo", budget=1800)
        self.assertLessEqual(sum(len(s["excerpt"]) for s in sources), 1800)
        self.assertLessEqual(len(sources), 5)
        self.assertFalse(self.vault.search("unrelated-zebra-quantum"))
        original = [{"role": "user", "content": "Apollo?"}]
        enriched = add_references(original, sources)
        self.assertEqual(original[0]["content"], "Apollo?")
        self.assertIn("[기억1]", enriched[-1]["content"])
        self.assertIn("참고용 인용", enriched[-1]["content"])

    def test_corrupt_markdown_is_reported_and_not_overwritten(self):
        saved, _ = self.vault.save(chat())
        path = self.root / "chats" / (saved["id"] + ".md")
        path.write_text("damaged original", encoding="utf-8")
        with self.assertRaises(VaultError):
            self.vault.all()
        with self.assertRaises(VaultError):
            self.vault.save(saved)
        self.assertEqual(path.read_text(encoding="utf-8"), "damaged original")

    def test_alias_conflict_does_not_replace_definitions(self):
        valid = [{"label": "아폴로", "aliases": ["Apollo"]}]
        self.vault.set_definitions(valid)
        with self.assertRaises(VaultError):
            self.vault.set_definitions(valid + [{"label": "Other", "aliases": ["Apollo"]}])
        self.assertEqual(self.vault.definitions(), valid)


if __name__ == "__main__":
    unittest.main()
