"""账号轮询与熔断回归：包含并发领取、失败转交和重启恢复。"""

import configparser
import io
import os
from pathlib import Path
import queue
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from account_pool import AccountHealth, AccountQueue, load_accounts
from manager_core import ConfigStore
import vectorizer_server as server


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.channels = [SimpleNamespace(channel_id=f'{a}{n}', account_key=a) for a in ('A', 'B') for n in range(1, 4)]
        self.health = AccountHealth(self.root / 'health.sqlite3')
        self.pool = AccountQueue(self.channels, self.health)

    def task(self, number):
        return server.VectorizerTask(number, 'input.png', 'output.svg')

    def test_six_threads_round_robin_accounts_and_browser_slots(self):
        results = queue.Queue()
        threads = []

        def receive(channel):
            try:
                task = self.pool.get_for(channel, timeout=5)
                results.put((task.taskid, channel))
            except Exception as exc:
                results.put(exc)

        for channel in self.channels:
            thread = threading.Thread(target=receive, args=(channel.channel_id,), daemon=True)
            thread.start()
            threads.append(thread)
        deadline = time.monotonic() + 3
        with self.pool.condition:
            while len(self.pool.waiting) < 6 and time.monotonic() < deadline:
                self.pool.condition.wait(.05)
            self.assertEqual(len(self.pool.waiting), 6)
            for number in range(1, 7):
                self.pool.put(self.task(number))
        for thread in threads:
            thread.join(timeout=5)
        received = [results.get_nowait() for _ in range(6)]
        self.assertTrue(all(isinstance(item, tuple) for item in received), received)
        self.assertEqual(sorted(received), [(1, 'A1'), (2, 'B1'), (3, 'A2'), (4, 'B2'), (5, 'A3'), (6, 'B3')])
        self.assertEqual(self.pool.qsize(), 0)
        for channel in self.channels:
            self.pool.task_done(channel.channel_id)

    def test_one_browser_failure_blocks_all_three_siblings(self):
        self.pool.put(self.task(1))
        task = self.pool.get_for('A1')
        self.pool.trip('A1', '登录失败', task=task)
        self.pool.task_done('A1', retry_task=task)
        for channel in ('A1', 'A2', 'A3'):
            with self.assertRaises(queue.Empty):
                self.pool.get_for(channel, timeout=.01)
        retried = self.pool.get_for('B1')
        self.assertIs(retried, task)
        self.pool.task_done('B1')
        self.pool.put(self.task(2))
        self.assertEqual(self.pool.get_for('B2').taskid, 2)
        self.pool.task_done('B2')

    def test_single_account_never_trips_and_next_browser_accepts(self):
        pool = AccountQueue(self.channels[:3], self.health)
        pool.put(self.task(101))
        task = pool.get_for('A1')
        self.assertFalse(pool.trip('A1', '登录失败', task=task))
        self.assertFalse(pool.trip('A2', '空闲失败'))
        pool.finish(task)
        pool.task_done('A1')
        pool.put(self.task(102))
        self.assertEqual(pool.get_for('A2').taskid, 102)
        pool.task_done('A2')
        self.assertEqual(self.health.snapshot(), {})

    def test_single_account_recovers_persisted_circuit_and_attempt(self):
        self.health.trip('A', '旧版失败', generation=0, taskid=101)
        pool = AccountQueue(self.channels[:3], self.health)
        pool.put(self.task(101))
        task = pool.get_for('A1')
        self.assertEqual(task.account_generation, 1)
        self.assertFalse(pool.account_state('A')['is_open'])
        pool.task_done('A1')
        AccountQueue(self.channels[:3], self.health)
        self.assertEqual(self.health.snapshot()['A']['generation'], 1)

    def test_all_accounts_open_keeps_queue_until_manual_reset(self):
        task = self.task(1)
        self.pool.put(task)
        first = self.pool.get_for('A1')
        self.pool.trip('A1', 'A failed', task=first)
        self.pool.task_done('A1', retry_task=first)
        second = self.pool.get_for('B1')
        self.pool.trip('B1', 'B failed', task=second)
        self.pool.task_done('B1', retry_task=second)
        with self.assertRaises(queue.Empty):
            self.pool.get_for('A2', timeout=.05)
        self.assertEqual(self.pool.qsize(), 1)
        self.health.reset('A')
        resumed = self.pool.get_for('A2', timeout=1)
        self.assertIs(resumed, task)
        self.assertEqual(resumed.account_generation, 1)
        self.pool.task_done('A2')

    def test_new_scheduler_does_not_forget_circuit(self):
        self.pool.trip('A1', 'disabled by failure')
        reopened = AccountQueue(self.channels, AccountHealth(self.root / 'health.sqlite3'))
        reopened.put(self.task(1))
        with self.assertRaises(queue.Empty):
            reopened.get_for('A1', timeout=.01)
        self.assertEqual(reopened.get_for('B1').taskid, 1)
        reopened.task_done('B1')

    def test_late_failure_after_manual_reset_does_not_reopen_new_generation(self):
        self.health.trip('A', 'initial failure', generation=0)
        self.health.reset('A')
        self.assertFalse(self.health.trip('A', 'late failure', generation=0, taskid=7))
        self.assertFalse(self.health.snapshot()['A']['is_open'])

    def test_late_success_does_not_close_account_circuit(self):
        task = self.task(1)
        self.pool.put(task)
        self.pool.get_for('A1')
        self.pool.trip('A2', 'sibling failed')
        self.pool.finish(task)
        self.pool.task_done('A1')
        self.assertTrue(self.health.snapshot()['A']['is_open'])

    def test_same_browser_cannot_receive_two_tasks(self):
        self.pool.put(self.task(1))
        self.pool.put(self.task(2))
        self.pool.get_for('A1')
        with self.assertRaises(RuntimeError):
            self.pool.get_for('A1')
        self.pool.task_done('A1')

    def test_duplicate_task_never_dispatched_concurrently(self):
        task = self.task(1)
        self.pool.put(task)
        with self.assertRaises(ValueError):
            self.pool.put(task)
        self.pool.get_for('A1')
        with self.assertRaises(ValueError):
            self.pool.put(task)
        self.pool.task_done('A1')

    def test_legacy_email_grouping_preserves_all_existing_ports(self):
        config = configparser.ConfigParser(interpolation=None)
        for n in range(3):
            config[f'channel:a{n}'] = {'email': 'A@example.com', 'password': 'x', 'browser_port': str(9222 + n)}
        config['channel:b'] = {'email': 'b@example.com', 'password': 'x', 'browser_port': '9225'}
        accounts = load_accounts(config)
        self.assertEqual(len(accounts), 2)
        self.assertEqual(accounts[0].ports, [9222, 9223, 9224])
        self.assertEqual(accounts[1].ports, [9225, 9226, 9227])


class ProcessorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.store = ConfigStore(self.root)
        self.store.save_account('a@example.com', 'test-only')
        self.store.save_account('b@example.com', 'test-only')
        parser = self.store.read()
        parser.set('settings', 'temp_folder', str(self.root / 'temp'))
        parser.set('settings', 'task_db', str(self.root / 'tasks.sqlite3'))
        self.store.write(parser)
        self.input_path = self.root / 'input.png'
        Image.new('RGB', (8, 8), 'white').save(self.input_path)
        self.env = patch.dict(os.environ, {'VECTOR_RESULT_OSS_ENABLED': 'false'})
        self.env.start()
        self.addCleanup(self.env.stop)
        # 使用真实 worker/processor，只禁止线程启动，绝不连接真实账号或浏览器。
        with patch.object(threading.Thread, 'start'):
            self.processor = server.VectorizerProcessor(str(self.store.path))

    def add_and_claim(self, worker_index=0):
        processor = self.processor
        taskid = processor.add_task(str(self.input_path), str(self.root / 'output.svg'))
        worker = processor.workers[worker_index]
        task = processor.tasks_queue.get_for(worker.channel_id)
        self.assertEqual(taskid, task.taskid)
        return task, worker

    def test_two_accounts_have_six_distinct_browsers(self):
        workers = self.processor.workers
        self.assertEqual(len(workers), 6)
        self.assertEqual(len({w.browser_port for w in workers}), 6)
        self.assertEqual(len({w.temp_folder for w in workers}), 6)
        self.assertEqual([w.account_id for w in workers], ['account_1'] * 3 + ['account_2'] * 3)

    def test_single_enabled_account_failure_finishes_without_requeue(self):
        parser = self.store.read()
        parser.set('channel:account_2', 'enabled', 'false')
        self.store.write(parser)
        key = load_accounts(parser)[0].key
        self.processor.account_health.trip(key, '旧版熔断')
        self.assertFalse(self.store.accounts()[0]['circuit_open'])
        with patch.object(threading.Thread, 'start'):
            self.processor = server.VectorizerProcessor(str(self.store.path))
        task, worker = self.add_and_claim()
        task.account_failure = True
        self.assertFalse(self.processor._finish_task(task, -1, '登录失败', worker))
        self.processor.tasks_queue.task_done(worker.channel_id)
        self.assertEqual(self.processor.tasks_queue.qsize(), 0)
        self.assertEqual(self.processor.task_store.get(task.taskid)['status'], 'failed')
        self.assertFalse(worker.get_status()['circuit_open'])
        self.assertEqual(self.processor.get_status()['circuit_open_accounts'], 0)
        next_task, next_worker = self.add_and_claim(1)
        self.assertNotEqual(next_task.taskid, task.taskid)
        self.processor.tasks_queue.task_done(next_worker.channel_id)

    def test_failed_task_switches_account_and_keeps_original_id(self):
        processor = self.processor
        task, worker = self.add_and_claim()
        task.account_failure = True
        self.assertTrue(processor._finish_task(task, -1, '登录失败', worker))
        processor.tasks_queue.task_done(worker.channel_id, retry_task=task)
        row = processor.task_store.get(task.taskid)
        self.assertEqual(row['status'], 'queued')
        self.assertIsNone(row['result_json'])
        self.assertEqual(processor.get_task_result(task.taskid)['code'], 1)
        second = processor.workers[3]
        retried = processor.tasks_queue.get_for(second.channel_id)
        self.assertIs(retried, task)
        self.assertFalse(processor._finish_task(retried, 0, 'success', second))
        processor.tasks_queue.task_done(second.channel_id)
        result = processor.get_task_result(task.taskid)
        self.assertEqual(result['code'], 0)
        self.assertEqual(result['account_id'], 'account_2')
        self.assertEqual(result['retry_count'], 1)
        self.assertEqual(processor.process_count, 1)
        self.assertTrue(all(w.get_status()['circuit_open'] for w in processor.workers[:3]))

    def test_restart_restores_pending_task_and_open_circuit(self):
        task, worker = self.add_and_claim()
        task.account_failure = True
        self.processor._finish_task(task, -1, 'browser unavailable', worker)
        self.processor.tasks_queue.task_done(worker.channel_id, retry_task=task)
        with patch.object(threading.Thread, 'start'):
            reopened = server.VectorizerProcessor(str(self.store.path))
        self.assertEqual(reopened.tasks_queue.qsize(), 1)
        with self.assertRaises(queue.Empty):
            reopened.tasks_queue.get_for(reopened.workers[1].channel_id, timeout=.01)
        recovered = reopened.tasks_queue.get_for(reopened.workers[3].channel_id)
        self.assertEqual(recovered.taskid, task.taskid)
        self.assertEqual(recovered.retry_count, 1)
        reopened.tasks_queue.task_done(reopened.workers[3].channel_id)

    def test_oss_failure_does_not_trip_account_or_revectorize(self):
        task, worker = self.add_and_claim()
        self.processor.result_storage.enabled = True
        with patch.object(self.processor.result_storage, 'upload', side_effect=RuntimeError('storage outage')):
            self.assertFalse(self.processor._finish_task(task, 0, 'success', worker))
        self.processor.tasks_queue.task_done(worker.channel_id)
        self.assertEqual(self.processor.tasks_queue.qsize(), 0)
        self.assertEqual(self.processor.get_task_result(task.taskid)['status'], 'failed')
        self.assertFalse(worker.get_status()['circuit_open'])

    def test_invalid_input_rejected_without_affecting_accounts(self):
        bad = self.root / 'bad.png'
        bad.write_bytes(b'not an image')
        with self.assertRaises(server.InvalidTaskInputError):
            self.processor.add_task(str(bad), str(self.root / 'bad.svg'))
        self.assertEqual(self.processor.tasks_queue.qsize(), 0)
        self.assertEqual(self.processor.account_health.snapshot(), {})

    def test_browser_recovery_failure_requeues_via_real_worker_loop(self):
        task, worker = self.add_and_claim()
        with patch.object(self.processor.tasks_queue, 'get_for', side_effect=[task, SystemExit]), \
             patch.object(worker, '_ensure_browser'), patch.object(worker, '_reconnect_browser') as reconnect, \
             patch.object(worker, '_run_task', side_effect=server.RetryableBrowserError('disconnected')) as run:
            with self.assertRaises(SystemExit):
                worker._work_loop()
        self.assertEqual(run.call_count, 2)
        reconnect.assert_called_once()
        self.assertEqual(self.processor.tasks_queue.qsize(), 1)
        self.assertTrue(worker.get_status()['circuit_open'])
        self.assertFalse(worker.busy)
        self.assertEqual(self.processor.task_store.get(task.taskid)['status'], 'queued')

    def test_readyz_is_unavailable_if_all_accounts_fused(self):
        with patch.object(server, 'processor', self.processor):
            with patch.object(threading.Thread, 'is_alive', return_value=True):
                client = server.app.test_client()
                self.assertEqual(client.get('/readyz').status_code, 200)
                for worker in (self.processor.workers[0], self.processor.workers[3]):
                    self.processor.tasks_queue.trip(worker.channel_id, 'unavailable')
                self.assertEqual(client.get('/healthz').status_code, 200)
                self.assertEqual(client.get('/readyz').status_code, 503)
                data = client.get('/status').get_json()['data']
                self.assertEqual(data['available_accounts'], 0)
                self.assertEqual(data['circuit_open_accounts'], 2)
                self.assertEqual(len(data['workers']), 6)

    def test_gui_reset_is_seen_by_running_scheduler_without_restart(self):
        worker = self.processor.workers[0]
        self.processor.tasks_queue.trip(worker.channel_id, 'test failure')
        self.assertTrue(self.store.accounts()[0]['circuit_open'])
        self.store.reset_account('account_1')
        taskid = self.processor.add_task(str(self.input_path), str(self.root / 'output.svg'))
        resumed = self.processor.tasks_queue.get_for(worker.channel_id, timeout=1)
        self.assertEqual(resumed.taskid, taskid)
        self.processor.tasks_queue.task_done(worker.channel_id)


if __name__ == '__main__':
    unittest.main()
