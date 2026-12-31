"""Tests for first-class reply & inline annotation persistence and model bundling."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.annotations import (
    format_annotations_for_model,
    summarize_annotations_prompt,
    validate_annotations,
)
from agent.runner import _message_hash
from agent.store import TERMINAL
from app import ChatServer
from knowledge import KnowledgeVault, VaultError


class AnnotationsTests(unittest.TestCase):
    def test_validation_accepts_reply_and_comments_and_rejects_bad_payloads(self):
        ref_id = str(uuid4())
        anns = validate_annotations([
            {'id': str(uuid4()), 'kind': 'reply', 'message_id': ref_id, 'quote': 'JWT 24시간', 'comment': ''},
            {'id': str(uuid4()), 'kind': 'comment', 'message_id': ref_id, 'quote': 'SQLite 사용',
             'comment': 'Postgres로 변경', 'prefix': '기본 저장소는 ', 'suffix': '을 권장합니다.'},
        ])
        self.assertEqual(len(anns), 2)
        self.assertEqual(anns[0]['kind'], 'reply')
        self.assertEqual(anns[1]['prefix'], '기본 저장소는 ')
        self.assertEqual(anns[1]['suffix'], '을 권장합니다.')

        # Reject invalid kind / empty quote / bad UUID / too many items
        with self.assertRaises(ValueError):
            validate_annotations([{'id': str(uuid4()), 'kind': 'bogus', 'message_id': ref_id, 'quote': 'x'}])
        with self.assertRaises(ValueError):
            validate_annotations([{'id': str(uuid4()), 'kind': 'comment', 'message_id': ref_id, 'quote': '   '}])
        with self.assertRaises(ValueError):
            validate_annotations([{'id': 'bad-uuid', 'kind': 'comment', 'message_id': ref_id, 'quote': 'x'}])
        with self.assertRaises(ValueError):
            validate_annotations([
                {'id': str(uuid4()), 'kind': 'comment', 'message_id': ref_id, 'quote': f'q{i}'}
                for i in range(21)
            ])

    def test_format_for_model_single_reply_and_multi_comments(self):
        ref_id = str(uuid4())
        single = format_annotations_for_model(
            '이 부분 예시 코드도 보여줘.',
            [{'id': str(uuid4()), 'kind': 'reply', 'message_id': ref_id, 'quote': 'async generator 사용', 'comment': ''}],
        )
        self.assertIn('[Replying to Quoted Excerpt from Previous Assistant Response]', single)
        self.assertIn('> async generator 사용', single)
        self.assertIn('이 부분 예시 코드도 보여줘.', single)

        multi = format_annotations_for_model(
            '',
            [
                {'id': str(uuid4()), 'kind': 'comment', 'message_id': ref_id, 'quote': 'JWT 만료 24시간', 'comment': '1시간으로 축소'},
                {'id': str(uuid4()), 'kind': 'comment', 'message_id': ref_id, 'quote': 'SQLite', 'comment': 'Postgres로 교체'},
            ],
        )
        self.assertIn('1. [Inline Comment]', multi)
        self.assertIn('> JWT 만료 24시간', multi)
        self.assertIn('Instruction: 1시간으로 축소', multi)
        self.assertIn('2. [Inline Comment]', multi)
        self.assertIn('Instruction: Postgres로 교체', multi)
        self.assertIn('Please address the inline annotation instruction(s) above directly.', multi)

        summary = summarize_annotations_prompt([
            {'kind': 'comment', 'quote': 'JWT', 'comment': '1시간으로 축소'},
            {'kind': 'comment', 'quote': 'SQLite', 'comment': 'Postgres로 교체'},
        ])
        self.assertIn('1시간으로 축소', summary)
        self.assertIn('Postgres로 교체', summary)

    def test_vault_roundtrip_and_runner_model_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault = KnowledgeVault(root / 'vault')
            assistant_id = str(uuid4())
            user2_id = str(uuid4())
            ann_id = str(uuid4())
            chat = {
                'id': str(uuid4()),
                'title': 'Annotation Roundtrip',
                'revision': 0,
                'shared': True,
                'concepts': [],
                'model': 'gpt-6.1-sol',
                'reasoning_effort': 'low',
                'messages': [
                    {'id': str(uuid4()), 'role': 'user', 'content': '설계해 줘', 'status': 'complete'},
                    {'id': assistant_id, 'role': 'assistant', 'content': '기본 저장소는 SQLite를 쓰고 JWT는 24시간입니다.', 'status': 'complete'},
                    {
                        'id': user2_id,
                        'role': 'user',
                        'content': '',
                        'status': 'complete',
                        'annotations': [
                            {
                                'id': ann_id,
                                'kind': 'comment',
                                'message_id': assistant_id,
                                'quote': 'JWT는 24시간',
                                'comment': '1시간으로 줄이고 refresh token 추가해 줘',
                                'prefix': 'SQLite를 쓰고 ',
                                'suffix': '입니다.',
                            }
                        ],
                    },
                ],
            }
            saved, _ = vault.save(chat)
            reloaded = vault.get(saved['id'])
            self.assertEqual(len(reloaded['messages'][2]['annotations']), 1)
            reloaded_ann = reloaded['messages'][2]['annotations'][0]
            self.assertEqual(reloaded_ann['id'], ann_id)
            self.assertEqual(reloaded_ann['message_id'], assistant_id)
            self.assertEqual(reloaded_ann['comment'], '1시간으로 줄이고 refresh token 추가해 줘')

            # Message hash must change when annotations change
            h1 = _message_hash(reloaded['messages'][2])
            mutated = dict(reloaded['messages'][2], annotations=[dict(reloaded_ann, comment='2시간으로 변경')])
            self.assertNotEqual(h1, _message_hash(mutated))

            # Verify RunManager injects formatted annotation prompt into model history & config['prompt']
            server = ChatServer(0, root / 'data')
            try:
                answer_id = str(uuid4())
                chat_for_run = dict(chat, id=str(uuid4()), revision=0, messages=[
                    *chat['messages'],
                    {'id': answer_id, 'role': 'assistant', 'content': '', 'status': 'pending'},
                ])
                saved_run_chat, _ = server.vault.save(chat_for_run)
                captured = {}

                def fake_gen(history, config, tools, instructions, on_delta, cancelled, set_upstream,
                             purpose='tool_loop', on_retry=None, on_thinking=None):
                    captured['history'] = list(history)
                    captured['prompt'] = config['prompt']
                    return {
                        'id': 'resp-ann-1',
                        'items': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '반영했습니다.'}]}],
                        'calls': [],
                        'text': '반영했습니다.',
                        'model': 'gpt-6.1-sol',
                        'usage': {'input_tokens': 50, 'output_tokens': 10, 'total_tokens': 60},
                    }

                server.agent.transport.generate = fake_gen
                run = server.agent.create({
                    'chat_id': saved_run_chat['id'],
                    'answer_id': answer_id,
                    'revision': saved_run_chat['revision'],
                    'request_id': answer_id,
                })
                deadline = time.monotonic() + 5
                while (server.agent.store.get(run['id'])['status'] not in TERMINAL
                       or saved_run_chat['id'] in server.active_chats) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(server.agent.store.get(run['id'])['status'], 'completed')
                last_user_in_history = [m for m in captured['history'] if m.get('role') == 'user'][-1]
                self.assertIn('JWT는 24시간', last_user_in_history['content'])
                self.assertIn('1시간으로 줄이고 refresh token 추가해 줘', last_user_in_history['content'])
                self.assertIn('1시간으로 줄이고 refresh token 추가해 줘', captured['prompt'])
            finally:
                server.server_close()

            # Invalid annotation in vault raises VaultError
            bad_chat = dict(chat, id=str(uuid4()), revision=0)
            bad_chat['messages'] = [
                {'id': str(uuid4()), 'role': 'user', 'content': 'hi', 'status': 'complete',
                 'annotations': [{'id': 'not-uuid', 'kind': 'comment', 'message_id': assistant_id, 'quote': 'x'}]}
            ]
            with self.assertRaises(VaultError):
                vault.save(bad_chat)


if __name__ == '__main__':
    unittest.main()
