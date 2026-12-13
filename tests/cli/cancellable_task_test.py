"""Tests for CancellableTask utility."""

import asyncio
import unittest

from kerkov.core.cancellable_task import InterruptedByUser, run_cancellable


class RunCancellableTest(unittest.TestCase):
    """Tests for run_cancellable()."""

    def _run(self, coro):
        return asyncio.run(coro)

    def test_returns_result_when_coroutine_completes(self):
        async def _work():
            return 42

        event = asyncio.Event()
        result = self._run(run_cancellable(_work(), event))
        self.assertEqual(result, 42)

    def test_raises_interrupted_when_event_set_before_start(self) -> None:
        event = asyncio.Event()
        event.set()

        work = run_cancellable(asyncio.Event().wait(), event)
        with self.assertRaises(InterruptedByUser):
            self._run(asyncio.wait_for(work, timeout=5))

    def test_interrupt_during_work_waits_for_cancellation_before_raising(self) -> None:
        event = asyncio.Event()
        cleaned_up = asyncio.Event()

        async def _work() -> None:
            await asyncio.sleep(0)
            event.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0)
                cleaned_up.set()
                raise

        async def _scenario() -> None:
            async with asyncio.timeout(5):
                with self.assertRaises(InterruptedByUser):
                    await run_cancellable(_work(), event)
            # asyncio.run() cancels leftover tasks during shutdown.
            self.assertTrue(cleaned_up.is_set())

        self._run(_scenario())

    def test_caller_cancellation_takes_the_wrapped_coroutine_with_it(self) -> None:
        """A hard cancel of the caller must not leave the operation running."""
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def _work() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def _scenario() -> None:
            task = asyncio.create_task(run_cancellable(_work(), asyncio.Event()))
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})

        self._run(_scenario())

    def test_propagates_exception_from_coroutine(self):
        async def _fail():
            raise ValueError("boom")

        event = asyncio.Event()

        with self.assertRaises(ValueError):
            self._run(run_cancellable(_fail(), event))


if __name__ == "__main__":
    unittest.main()
