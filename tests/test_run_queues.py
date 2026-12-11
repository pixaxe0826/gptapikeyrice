from threading import Barrier, Event
from tempfile import TemporaryDirectory
from unittest import TestCase

from agent.run_queues import RunQueues
from agent.store import RunStore, encode, now


class RunQueueTests(TestCase):
    def test_four_children_have_capacity_with_all_three_chat_slots_busy(self):
        stopping = Event()
        parents = Barrier(4)
        children = Barrier(5)
        release = Event()

        def run(name):
            (children if name.startswith('child') else parents).wait(4)
            release.wait(5)

        scheduler = RunQueues(run, stopping)
        try:
            for i in range(3):
                self.assertTrue(scheduler.enqueue(f'parent-{i}'))
            parents.wait(4)
            for i in range(4):
                self.assertTrue(scheduler.enqueue(f'child-{i}',child=True))
            children.wait(4)
            self.assertFalse(scheduler.enqueue('child-0',child=True))
        finally:
            stopping.set()
            release.set()
            scheduler.join()

    def test_existing_main_chat_lookup_ignores_child_rows(self):
        with TemporaryDirectory() as folder:
            store = RunStore(folder)
            config = {'model':'fixture','reasoning_effort':'default'}
            parent, _ = store.create('chat','answer','request',config,[])
            stamp = now()
            with store.connect() as db:
                db.execute('''INSERT INTO runs(id,chat_id,answer_id,request_id,status,config,history,created_at,
                   updated_at,parent_run_id,depth,task_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                   ('child','chat','answer','child request','running',encode(config),'[]',stamp,stamp,parent['id'],1,'probe'))
            self.assertEqual(store.latest('chat')['id'],parent['id'])
            self.assertEqual(store.get('child')['depth'],1)
            self.assertEqual({item['id'] for item in store.active()},{'child',parent['id']})
            self.assertEqual(RunStore(folder).get(parent['id'])['depth'],0)
