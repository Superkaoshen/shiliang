"""Client for the Vectorizer service.

Large inputs use the service's presigned OSS flow by default so the image does
not pass through the internal-tunnel HTTP request. The legacy multipart path
remains available with ``use_oss=False`` for compatibility.
"""

from __future__ import annotations

import mimetypes
import os
import time
from pathlib import Path

import requests
import urllib3


urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class VectorizerClient:
    def __init__(
        self,
        base_url="http://127.0.0.1:7090",
        request_timeout=30,
        verify_ssl=False,
        use_oss=True,
    ):
        self.base_url = base_url.rstrip('/')
        self.request_timeout = request_timeout
        self.verify_ssl = verify_ssl
        self.use_oss = use_oss
        self.session = requests.Session()

    def _raise_for_service_error(self, response):
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code >= 400:
            message = payload.get('message') or response.text or f'HTTP {response.status_code}'
            raise RuntimeError(f'Vectorizer service request failed: {message}')
        if payload.get('code') not in (0, None):
            raise RuntimeError(payload.get('message') or 'Vectorizer service request failed')
        return payload

    def _submit_oss_task(self, image_path, fmt):
        image_path = Path(image_path)
        content_type = mimetypes.guess_type(image_path.name)[0] or 'application/octet-stream'

        presign_response = self.session.post(
            f'{self.base_url}/oss/presign',
            json={'filename': image_path.name, 'content_type': content_type},
            timeout=self.request_timeout,
            verify=self.verify_ssl,
        )
        presign = self._raise_for_service_error(presign_response).get('data') or {}
        upload_url = presign.get('upload_url')
        input_url = presign.get('input_url')
        if not upload_url or not input_url:
            raise RuntimeError('Presign response did not contain upload_url and input_url')

        with image_path.open('rb') as image_file:
            upload_response = self.session.put(
                upload_url,
                data=image_file,
                headers={'Content-Type': content_type},
                timeout=(self.request_timeout, 300),
                verify=self.verify_ssl,
            )
        if not 200 <= upload_response.status_code < 300:
            raise RuntimeError(
                f'OSS direct upload failed with HTTP {upload_response.status_code}'
            )

        task_response = self.session.post(
            f'{self.base_url}/add_task',
            json={
                'input_url': input_url,
                'filename': image_path.name,
                'format': fmt,
            },
            timeout=self.request_timeout,
            verify=self.verify_ssl,
        )
        payload = self._raise_for_service_error(task_response)
        return payload.get('id') or payload.get('taskid')

    def _submit_multipart_task(self, image_path, fmt):
        with open(image_path, 'rb') as image_file:
            response = self.session.post(
                f'{self.base_url}/add_task',
                files={'file': (os.path.basename(image_path), image_file)},
                data={'format': fmt},
                timeout=(self.request_timeout, 300),
                verify=self.verify_ssl,
            )
        payload = self._raise_for_service_error(response)
        return payload.get('id') or payload.get('taskid')

    def _wait_for_result(self, taskid, timeout, poll_interval):
        deadline = time.monotonic() + timeout
        interval = max(0.5, poll_interval)
        while time.monotonic() < deadline:
            response = self.session.get(
                f'{self.base_url}/try_get',
                params={'taskid': taskid},
                timeout=self.request_timeout,
                verify=self.verify_ssl,
            )
            if response.status_code == 404:
                raise RuntimeError(f'Task {taskid} was not found by the service')
            payload = self._raise_for_service_error(response)
            if payload.get('code') == 0 or payload.get('status') == 'success':
                return payload
            if payload.get('code') == -1 or payload.get('status') == 'failed':
                retryable = payload.get('retryable', False)
                suffix = ' (retryable)' if retryable else ''
                raise RuntimeError(
                    f"Task {taskid} failed{suffix}: {payload.get('message', 'unknown error')}"
                )
            time.sleep(interval)
            interval = min(10, interval * 1.25)
        raise TimeoutError(f'Task {taskid} did not finish within {timeout} seconds')

    def image_to_vector(
        self,
        image_path,
        fmt='eps',
        save_path=None,
        timeout=3000,
        poll_interval=2,
        use_oss=None,
    ):
        """Convert an image and return an OSS result URL or local output path."""
        fmt = (fmt or 'eps').lower()
        if fmt not in ('eps', 'svg'):
            fmt = 'eps'
        use_oss = self.use_oss if use_oss is None else use_oss

        if use_oss:
            taskid = self._submit_oss_task(image_path, fmt)
        else:
            taskid = self._submit_multipart_task(image_path, fmt)
        if not taskid:
            raise RuntimeError('Service did not return a task ID')

        result = self._wait_for_result(taskid, timeout, poll_interval)
        result_url = result.get('result_url')
        if result_url:
            return result_url

        response = self.session.get(
            f'{self.base_url}/get_image',
            params={'taskid': taskid},
            stream=True,
            timeout=(self.request_timeout, 300),
            verify=self.verify_ssl,
        )
        if response.status_code != 200:
            raise RuntimeError(f'Failed to download result for task {taskid}')
        if save_path is None:
            save_path = os.path.splitext(image_path)[0] + f'.{fmt}'
        with open(save_path, 'wb') as output:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    output.write(chunk)
        return save_path

    def image_to_eps(self, image_path, save_eps_path=None, timeout=120, poll_interval=2):
        return self.image_to_vector(
            image_path,
            fmt='eps',
            save_path=save_eps_path,
            timeout=timeout,
            poll_interval=poll_interval,
        )


if __name__ == '__main__':
    client = VectorizerClient('http://127.0.0.1:7090')
    print(client.image_to_vector('test.png', fmt='eps'))
