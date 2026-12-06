"""图片来源白名单与 URL 提交回归，下载使用隔离的响应。"""

import configparser
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from PIL import Image

import vectorizer_server as server


INPUT_URL = 'https://assets.example.com/images/sample.jpg'


class InputURLTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = configparser.ConfigParser(interpolation=None)
        environment = patch.dict(os.environ, {'VECTOR_RESULT_OSS_ENABLED': 'false'})
        environment.start()
        self.addCleanup(environment.stop)
        self.processor = SimpleNamespace(
            result_storage=server.OSSResultStorage(self.config),
            temp_folder=str(self.root),
            add_task=Mock(return_value='accepted-task'),
            tasks_queue=SimpleNamespace(qsize=lambda: 1),
        )
        processor_patch = patch.object(server, 'processor', self.processor)
        processor_patch.start()
        self.addCleanup(processor_patch.stop)
        self.client = server.app.test_client()

    def test_approved_image_reaches_task_queue_with_explicit_allowlist(self):
        self.config['oss'] = {'allowed_input_hosts': 'assets.example.com'}
        self.processor.result_storage = server.OSSResultStorage(self.config)
        stream = io.BytesIO()
        Image.new('RGB', (2, 2), 'white').save(stream, format='JPEG')
        contents = stream.getvalue()
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {'Content-Length': str(len(contents))}
        response.iter_content.return_value = [contents]
        with patch.object(server.requests, 'get', return_value=response) as download:
            result = self.client.post('/add_task', json={'input_url': INPUT_URL, 'format': 'svg'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['taskid'], 'accepted-task')
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0], INPUT_URL)
        args, kwargs = self.processor.add_task.call_args
        self.assertEqual(Path(args[0]).read_bytes(), contents)
        self.assertEqual(Path(args[0]).suffix, '.jpg')
        self.assertEqual(Path(args[1]).suffix, '.svg')
        self.assertEqual(kwargs['input_url'], INPUT_URL)

    def test_unapproved_or_deceptive_hosts_are_rejected_before_network_access(self):
        for url in (
            'https://unapproved.example/image.jpg',
            'https://assets.example.com.evil.example/image.jpg',
            'https://assets.example.com@evil.example/image.jpg',
        ):
            with self.subTest(url=url), patch.object(server.requests, 'get') as download:
                result = self.client.post('/add_task', json={'input_url': url})
                self.assertEqual(result.status_code, 400)
                self.assertIn('not an approved OSS host', result.json['message'])
                download.assert_not_called()
        self.processor.add_task.assert_not_called()

    def test_explicit_allowlist_remains_authoritative(self):
        self.config['oss'] = {'allowed_input_hosts': 'custom.example'}
        storage = server.OSSResultStorage(self.config)
        self.assertEqual(storage.allowed_input_hosts, {'custom.example'})


if __name__ == '__main__':
    unittest.main()
