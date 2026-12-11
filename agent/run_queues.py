"""Independent execution capacity for chat runs and their delegated work."""
from queue import Empty, Queue
from threading import Lock, Thread


class RunQueues:
    def __init__(self, execute, stopping, *, parents=3, children=4, released=None):
        if parents < 1 or children < 1:
            raise ValueError('Both kinds of run need an execution slot')
        self.execute = execute
        self.stopping = stopping
        self.released = released
        self.queues = (Queue(), Queue())
        self.pending = set()
        self.lock = Lock()
        self.threads = []
        for index, count in enumerate((parents, children)):
            label = ('chat', 'child')[index]
            for number in range(count):
                thread = Thread(target=self._work, args=(self.queues[index],),
                                name=f'agent-{label}-{number}', daemon=True)
                thread.start()
                self.threads.append(thread)

    def enqueue(self, run_id, *, child=False):
        with self.lock:
            if self.stopping.is_set() or run_id in self.pending:
                return False
            self.pending.add(run_id)
            self.queues[child].put(run_id)
            return True

    def _work(self, queue):
        while not self.stopping.is_set():
            try:
                run_id = queue.get(timeout=.25)
            except Empty:
                continue
            try:
                self.execute(run_id)
            finally:
                with self.lock:
                    self.pending.discard(run_id)
                queue.task_done()
                if self.released is not None and not self.stopping.is_set():
                    self.released(run_id)

    def join(self):
        for thread in self.threads:
            thread.join(timeout=2)
