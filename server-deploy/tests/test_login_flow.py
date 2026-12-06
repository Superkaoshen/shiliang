import unittest
from unittest.mock import Mock, patch

from vectorizer_server import VectorizerWorker


class LoginFlowTests(unittest.TestCase):
    def setUp(self):
        self.worker = object.__new__(VectorizerWorker)
        self.worker.channel_id = 'login-test'
        self.worker.email = 'person@example.com'
        self.worker.password = 'test-password'
        self.worker.cookie = ''
        self.worker.cookie_applied = False
        self.worker.last_login_check = 0
        self.worker.page = Mock()
        self.worker.page.eles.return_value = []

    def test_detects_current_signon_link(self):
        link = Mock()
        link.states.has_rect = True
        self.worker.page.ele.return_value = link

        self.assertTrue(self.worker._login_entry_visible())
        self.assertEqual(self.worker.page.ele.call_args.args[0], 'css:a[href*="signon"]')

    def test_finds_login_form_inside_modal_iframe(self):
        frame_element = Mock()
        frame = Mock()
        frame.ele.side_effect = [Mock(), Mock()]
        self.worker.page.ele.return_value = None
        self.worker.page.eles.return_value = [frame_element]
        self.worker.page.get_frame.return_value = frame

        form = self.worker._login_form_context()

        self.assertIsNotNone(form)
        self.assertIs(form[0], frame)
        self.worker.page.get_frame.assert_called_once_with(0, timeout=1)

    def test_ignores_form_inside_hidden_frame_until_top_login_is_clicked(self):
        hidden_frame = Mock()
        hidden_frame.states.has_rect = False
        self.worker.page.ele.return_value = None
        self.worker.page.eles.return_value = [hidden_frame]

        self.assertIsNone(self.worker._login_form_context())
        self.worker.page.get_frame.assert_not_called()

    def test_login_uses_current_top_level_form_and_submit_button(self):
        email = Mock()
        password = Mock()
        submit = Mock()
        submit.states.has_rect = True
        self.worker.page.ele.side_effect = [email, password, submit]

        with patch('vectorizer_server.time.sleep'), \
                patch.object(self.worker, '_login_form_visible', return_value=False), \
                patch.object(self.worker, '_login_entry_visible', return_value=False):
            self.assertTrue(self.worker._perform_login())

        email.clear.assert_called_once_with()
        email.input.assert_called_once_with(self.worker.email)
        password.clear.assert_called_once_with()
        password.input.assert_called_once_with(self.worker.password)
        self.assertEqual(self.worker.page.ele.call_args.args[0], 'css:form#login-form button')
        submit.click.assert_called_once_with()
        self.assertGreater(self.worker.last_login_check, 0)

    def test_login_does_not_treat_create_account_as_logged_out_signal(self):
        self.worker.page.ele.return_value = None
        with patch.object(self.worker, '_ensure_browser'), \
                patch.object(self.worker, '_login_form_visible', return_value=False), \
                patch.object(self.worker, '_login_entry_visible', return_value=False), \
                patch('vectorizer_server.time.time', return_value=1000), \
                patch('vectorizer_server.time.sleep'):
            self.worker.login_check_interval = 300
            self.worker.last_login_check = 0
            self.worker.page.url = 'https://vectorizer.ai/'

            with patch.object(self.worker.page, 'refresh'):
                self.assertTrue(self.worker._check_and_ensure_login())

        self.assertEqual(self.worker.last_login_check, 1000)


if __name__ == '__main__':
    unittest.main()
