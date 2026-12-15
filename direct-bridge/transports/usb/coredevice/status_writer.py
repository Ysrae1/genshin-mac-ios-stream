"""One private status writer: one active immutable string and one latest pending."""
import asyncio
import threading
import time


class StatusWriter:
    def __init__(self, path, write):
        self.path, self.write = path, write
        self.condition = threading.Condition()
        self.thread = None
        self.pending = None
        self.busy = False
        self.terminal = False
        self.closing = False
        self.last_error = None
        self.metrics = dict(on_event_loop_thread=False, writes=0, failures=0,
                            overwritten_pending=0, last_io_ms=0.0, max_io_ms=0.0)

    def submit(self, encoded, *, terminal=False, diagnostic=False):
        if type(encoded) is not str:
            raise TypeError('status snapshot must be immutable JSON text')
        with self.condition:
            if self.terminal or self.closing:
                return False
            if self.pending is not None:
                self.metrics['overwritten_pending'] += 1
            self.pending = (encoded, diagnostic)
            self.terminal = terminal
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name='usb-status-writer')
                self.thread.start()
            self.condition.notify_all()
        return True

    def snapshot_metrics(self):
        with self.condition:
            return dict(self.metrics)

    def _run(self):
        while True:
            with self.condition:
                while self.pending is None and not self.closing and not self.terminal:
                    self.condition.wait()
                if self.pending is None:
                    return
                encoded, diagnostic = self.pending
                self.pending = None
                self.busy = True
            started = time.monotonic() if diagnostic else None
            error = None
            try:
                self.write(self.path, encoded)
            except Exception as failure:
                error = failure
            finally:
                duration = (time.monotonic() - started) * 1000 if started is not None else None
                with self.condition:
                    self.busy = False
                    self.last_error = error
                    self.metrics['writes'] += 1
                    self.metrics['failures'] += error is not None
                    if duration is not None:
                        self.metrics['last_io_ms'] = duration
                        self.metrics['max_io_ms'] = max(self.metrics['max_io_ms'], duration)
                    self.condition.notify_all()

    def _wait_idle(self):
        with self.condition:
            while self.busy or self.pending is not None:
                self.condition.wait()

    async def flush(self):
        await asyncio.to_thread(self._wait_idle)
        if self.last_error is not None:
            raise self.last_error

    async def close(self):
        with self.condition:
            self.closing = True
            self.condition.notify_all()
            thread = self.thread
        if thread is not None:
            # Joining filesystem work must not block the forwarding event loop.
            join = asyncio.create_task(asyncio.to_thread(thread.join))
            try:
                await asyncio.shield(join)
            except asyncio.CancelledError:
                await join
                raise
        if self.last_error is not None:
            raise self.last_error
