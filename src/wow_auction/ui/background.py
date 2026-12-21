"""Coalesced local I/O; workers never access Tk and accepted writes drain on close."""
import queue
import threading


class BackgroundReader:
    def __init__(self, name="auction-market-reader"):
        self.results = queue.Queue()
        self._pending, self._lock = {}, threading.Lock()
        self._ready, self._closed = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()

    def submit(self, key, generation, function, *, finish_on_close=False):
        with self._lock:
            if not self._closed.is_set():
                self._pending[key] = generation, function, finish_on_close
                self._ready.set()

    def _run(self):
        while True:
            self._ready.wait()
            with self._lock:
                if self._closed.is_set() and not self._pending:
                    return
                if not self._pending:
                    self._ready.clear()
                    continue
                key = next(iter(self._pending))
                generation, function, _ = self._pending.pop(key)
            try:
                payload, error = function(), None
            except Exception as exc:
                payload, error = None, type(exc).__name__
            if not self._closed.is_set():
                self.results.put((key, generation, payload, error))
            # An idle worker must not keep the last page or its query alive.
            del function, payload

    def close(self):
        with self._lock:
            self._closed.set()
            self._pending = {key: task for key, task in self._pending.items() if task[2]}
        self._ready.set()

    def defer_reads(self):
        with self._lock:
            deferred = {key: task for key, task in self._pending.items() if not task[2]}
            for key in deferred:
                self._pending.pop(key)
            return deferred
