"""Quick Quiz must finish cleanup when Daphne closes before a group reply."""
import asyncio
import multiprocessing
import threading
from collections import defaultdict
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from autobahn.exception import Disconnected
from channels.exceptions import StopConsumer
from channels.db import database_sync_to_async
from django.db import IntegrityError
from django.test import SimpleTestCase, TransactionTestCase

from games_hub.authoritative_state import get_runtime_state, resolve_runtime_identity
from games_hub.models import GameRuntimeState, HubGameStep, HubSession

from .consumers import QuizConsumer
from .browser_test_server import TrackedApplication


class QuickQuizSocketLifecycleTests(SimpleTestCase):
    def consumer(self, error):
        consumer = QuizConsumer()
        consumer.room_code = 'CLOSED'
        consumer.room_group_name = 'quiz_CLOSED'
        consumer.channel_name = 'closed-host'
        consumer.participant_name = None
        consumer.channel_layer = AsyncMock()
        consumer.base_send = AsyncMock(side_effect=error)
        return consumer

    def test_closed_transport_finishes_group_and_presence_cleanup(self):
        consumer = self.consumer(Disconnected('Attempt to send on a closed protocol'))
        with (
            patch('games_hub.authoritative_consumer.current_snapshot', return_value=defaultdict(lambda: None)),
            patch('games_hub.authoritative_consumer.disconnect_socket_connection') as disconnect,
        ):
            with self.assertRaises(StopConsumer):
                async_to_sync(consumer.participant_answered)({'answer': {'id': 1}})

        consumer.channel_layer.group_discard.assert_awaited_once_with('quiz_CLOSED', 'closed-host')
        disconnect.assert_called_once_with('closed-host')
        consumer.base_send.assert_awaited_once()

    def test_unexpected_send_failure_is_not_suppressed(self):
        consumer = self.consumer(RuntimeError('unexpected transport failure'))
        with patch('games_hub.authoritative_consumer.current_snapshot', return_value=defaultdict(lambda: None)):
            with self.assertRaisesRegex(RuntimeError, 'unexpected transport failure'):
                async_to_sync(consumer.participant_answered)({'answer': {'id': 1}})
        consumer.channel_layer.group_discard.assert_not_awaited()

    def test_snapshot_database_failure_is_not_suppressed(self):
        consumer = self.consumer(None)
        with patch('games_hub.authoritative_consumer.current_snapshot', side_effect=IntegrityError('broken FK')):
            with self.assertRaisesRegex(IntegrityError, 'broken FK'):
                async_to_sync(consumer.participant_answered)({'answer': {'id': 1}})
        consumer.base_send.assert_not_awaited()


class QuickQuizBrowserShutdownTests(SimpleTestCase):
    def tracker(self, application):
        active = multiprocessing.Value('i', 0)
        idle = multiprocessing.Event()
        idle.set()
        errors = multiprocessing.SimpleQueue()
        self.addCleanup(errors.close)
        return TrackedApplication(application, active, idle, errors)

    def test_disconnect_does_not_release_fixture_barrier_until_application_finishes(self):
        async def scenario():
            disconnected = asyncio.Event()
            finish_confirmation = asyncio.Event()

            async def application(scope, receive, send):
                self.assertEqual((await receive())['type'], 'websocket.disconnect')
                disconnected.set()
                # A pending confirmation / database callback can still run here.
                await finish_confirmation.wait()

            tracker = self.tracker(application)
            task = asyncio.create_task(tracker({}, AsyncMock(return_value={
                'type': 'websocket.disconnect',
            }), AsyncMock()))
            await disconnected.wait()
            self.assertEqual(tracker.active.value, 1)
            self.assertFalse(tracker.idle.is_set())
            finish_confirmation.set()
            await task
            self.assertEqual(tracker.active.value, 0)
            self.assertTrue(tracker.idle.is_set())
            self.assertTrue(tracker.errors.empty())

        async_to_sync(scenario)()

    def test_all_concurrent_applications_must_finish_before_fixture_barrier_opens(self):
        async def scenario():
            entered = [asyncio.Event(), asyncio.Event()]
            release = [asyncio.Event(), asyncio.Event()]

            async def application(scope, receive, send):
                index = scope['index']
                entered[index].set()
                await release[index].wait()

            tracker = self.tracker(application)
            tasks = [asyncio.create_task(tracker({'index': i}, None, None)) for i in range(2)]
            await asyncio.gather(*(event.wait() for event in entered))
            self.assertEqual(tracker.active.value, 2)
            release[0].set()
            await tasks[0]
            self.assertFalse(tracker.idle.is_set())
            release[1].set()
            await tasks[1]
            self.assertTrue(tracker.idle.is_set())

        async_to_sync(scenario)()

    def test_application_errors_remain_visible_to_the_test_runner(self):
        async def application(scope, receive, send):
            raise IntegrityError('broken FK')

        tracker = self.tracker(application)
        with self.assertRaisesRegex(IntegrityError, 'broken FK'):
            async_to_sync(tracker)({}, None, None)
        self.assertTrue(tracker.idle.is_set())
        self.assertIn('IntegrityError: broken FK', tracker.errors.get())


class QuickQuizSnapshotShutdownTests(TransactionTestCase):
    def test_inflight_runtime_creation_finishes_before_session_fixture_is_deleted(self):
        session = HubSession.objects.create(code='CLEANUP', name='Socket cleanup')
        step = HubGameStep.objects.create(session=session, order=0, game_key='quiz', room_code='CLEAN')
        identity_loaded = threading.Event()
        finish_database_work = threading.Event()
        idle = multiprocessing.Event()
        active = multiprocessing.Value('i', 0)
        errors = multiprocessing.SimpleQueue()
        self.addCleanup(errors.close)
        results = []

        def delayed_identity(*args, **kwargs):
            identity = resolve_runtime_identity(*args, **kwargs)
            identity_loaded.set()
            if not finish_database_work.wait(5):
                raise AssertionError('The test did not release runtime creation')
            return identity

        async def application(scope, receive, send):
            results.append(await database_sync_to_async(get_runtime_state)('quiz', 'CLEAN', session.code))

        async def scenario():
            tracker = TrackedApplication(application, active, idle, errors)
            task = asyncio.create_task(tracker({}, None, None))
            try:
                self.assertTrue(await asyncio.to_thread(identity_loaded.wait, 5))
                # This is the original race window: identity holds the session
                # and slot FK, but get_or_create has not inserted its row yet.
                self.assertFalse(idle.is_set())
                self.assertEqual(active.value, 1)
            finally:
                finish_database_work.set()
                await task
            self.assertTrue(idle.is_set())

        with patch('games_hub.authoritative_state.resolve_runtime_identity', side_effect=delayed_identity):
            asyncio.run(scenario())
        self.assertEqual(results[0].session_id, session.pk)
        self.assertEqual(results[0].game_step_id, step.pk)
        self.assertTrue(errors.empty())
        session.delete()
        self.assertFalse(GameRuntimeState.objects.filter(pk=results[0].pk).exists())
