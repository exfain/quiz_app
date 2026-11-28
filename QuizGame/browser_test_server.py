"""Test-only lifecycle barrier for Quick Quiz's subprocess live server.

Closing Chromium is not an acknowledgement that its ASGI applications have
finished. Database fixtures may only be flushed after those applications exit.
"""
import multiprocessing
import traceback
from functools import partial

from daphne.testing import DaphneProcess


class TrackedApplication:
    def __init__(self, application, active, idle, errors):
        self.application = application
        self.active = active
        self.idle = idle
        self.errors = errors

    async def __call__(self, scope, receive, send):
        with self.active.get_lock():
            self.active.value += 1
            self.idle.clear()
        try:
            return await self.application(scope, receive, send)
        except Exception:
            self.errors.put(traceback.format_exc())
            raise
        finally:
            with self.active.get_lock():
                self.active.value -= 1
                if self.active.value == 0:
                    self.idle.set()


def tracked_application(factory, active, idle, errors):
    return TrackedApplication(factory(), active, idle, errors)


class DrainingDaphneProcess(DaphneProcess):
    def __init__(self, host, get_application, **kwargs):
        self.active_applications = multiprocessing.Value('i', 0)
        self.applications_idle = multiprocessing.Event()
        self.applications_idle.set()
        self.application_errors = multiprocessing.SimpleQueue()
        super().__init__(host, partial(
            tracked_application, get_application, self.active_applications,
            self.applications_idle, self.application_errors,
        ), **kwargs)

    def wait_for_idle(self, timeout=10):
        if not self.applications_idle.wait(timeout):
            # Never allow a failed shutdown to race TransactionTestCase's flush.
            self.terminate()
            self.join()
            raise AssertionError(f'{self.active_applications.value} ASGI applications did not finish')
        errors = []
        while not self.application_errors.empty():
            errors.append(self.application_errors.get())
        if errors:
            raise AssertionError('Live-server application errors:\n' + '\n'.join(errors))
