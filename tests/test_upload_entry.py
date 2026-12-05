import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import unittest
from vectorizer_server import VectorizerWorker, RetryableBrowserError, InvalidTaskInputError

class UploadEntryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / 'input.png'
        self.file.write_bytes(b'test')
        self.worker = object.__new__(VectorizerWorker)
        self.worker.channel_id = 'isolated-test'
        self.worker.page = Mock()

    def test_hidden_file_input_uploads_once_without_click(self):
        entry = Mock()
        entry.states.has_rect = False
        self.worker.page.ele.return_value = entry
        self.worker._upload_image(str(self.file))
        entry.input.assert_called_once_with(str(self.file.resolve()))
        entry.click.to_upload.assert_not_called()
        entry.run_js.assert_not_called()

    def test_new_visible_button_fallback(self):
        entry = Mock()
        entry.states.has_rect = True
        self.worker.page.ele.side_effect = [None, entry]
        self.worker._upload_image(str(self.file))
        entry.click.to_upload.assert_called_once_with(str(self.file.resolve()))

    def test_hidden_entry_skipped_for_legacy_button(self):
        hidden = Mock()
        hidden.states.has_rect = False
        visible = Mock()
        visible.states.has_rect = True
        self.worker.page.ele.side_effect = [None, hidden, None, None, visible]
        self.worker._upload_image(str(self.file))
        hidden.click.to_upload.assert_not_called()
        visible.click.to_upload.assert_called_once()

    def test_missing_controls_raise_retryable_error(self):
        self.worker.page.ele.return_value = None
        with self.assertRaises(RetryableBrowserError):
            self.worker._upload_image(str(self.file))

    def test_failed_submission_does_not_click_second_control(self):
        entry = Mock()
        entry.input.side_effect = RuntimeError('connection lost')
        self.worker.page.ele.return_value = entry
        with self.assertRaises(RuntimeError):
            self.worker._upload_image(str(self.file))
        self.worker.page.ele.assert_called_once()

    def test_missing_file_never_touches_browser(self):
        with self.assertRaises(InvalidTaskInputError):
            self.worker._upload_image(str(self.file.with_name('missing.png')))
        self.worker.page.ele.assert_not_called()
