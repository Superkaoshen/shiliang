import os
import tempfile
import time

import requests
from flask import Flask, Response, jsonify, request, stream_with_context

from test_api import BASE_URL, test_upload


app = Flask(__name__)

# A vectorization task commonly takes several minutes in production.
RESULT_TIMEOUT_SECONDS = int(
    os.environ.get("VECTOR_RESULT_TIMEOUT_SECONDS", "1800")
)
RESULT_POLL_INTERVAL_SECONDS = float(
    os.environ.get("VECTOR_RESULT_POLL_INTERVAL_SECONDS", "2")
)


@app.route("/upload", methods=["POST"])
def upload_image():
    if "file" not in request.files:
        return jsonify({"error": "missing file"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "empty filename"}), 400

    input_path = None
    with tempfile.NamedTemporaryFile(
        delete=False,
        suffix=os.path.splitext(file.filename)[-1],
    ) as input_tmp:
        file.save(input_tmp)
        input_path = input_tmp.name

    try:
        task_id = test_upload(input_path)
        if not task_id:
            return jsonify({"error": "image upload failed"}), 502

        # The main service exposes /try_get. The old /get_result endpoint
        # never existed, so polling it made this wrapper always time out.
        deadline = time.monotonic() + RESULT_TIMEOUT_SECONDS
        poll_interval = max(0.5, RESULT_POLL_INTERVAL_SECONDS)
        while time.monotonic() < deadline:
            try:
                response = requests.get(
                    f"{BASE_URL}/try_get",
                    params={"taskid": task_id},
                    verify=False,
                    timeout=10,
                )
                if response.status_code == 404:
                    return jsonify(
                        {"error": "task not found", "task_id": task_id}
                    ), 404
                response.raise_for_status()
                result = response.json()
            except (requests.RequestException, ValueError) as exc:
                app.logger.warning("poll task %s failed: %s", task_id, exc)
                time.sleep(poll_interval)
                continue

            if result.get("code") == 0 or result.get("status") == "success":
                break
            if result.get("code") == -1 or result.get("status") == "failed":
                return jsonify(
                    {
                        "error": "vectorization failed",
                        "task_id": task_id,
                        "message": result.get("message", "unknown error"),
                    }
                ), 502
            time.sleep(poll_interval)
        else:
            return jsonify(
                {
                    "error": "processing timeout",
                    "task_id": task_id,
                    "timeout_seconds": RESULT_TIMEOUT_SECONDS,
                }
            ), 504

        # Proxy the generated file directly from the main service. Do not
        # write a second temporary output file: Flask may execute cleanup
        # callbacks before send_file has finished reading that file.
        image_response = None
        try:
            image_response = requests.get(
                f"{BASE_URL}/get_image",
                params={"taskid": task_id},
                verify=False,
                stream=True,
                timeout=(10, 1800),
            )
            image_response.raise_for_status()
            fmt = (request.form.get("format") or "eps").lower()
            suffix = ".svg" if fmt == "svg" else ".eps"
        except requests.RequestException as exc:
            return jsonify(
                {
                    "error": "generated file relay failed",
                    "task_id": task_id,
                    "message": str(exc),
                }
            ), 502
        finally:
            # The response generator below owns the upstream response after
            # this point. It closes it only after all bytes are forwarded.
            pass

        def relay():
            try:
                for chunk in image_response.iter_content(
                    chunk_size=1024 * 1024
                ):
                    if chunk:
                        yield chunk
            finally:
                image_response.close()

        mimetype = (
            "image/svg+xml" if suffix == ".svg" else "application/postscript"
        )
        response = Response(
            stream_with_context(relay()),
            mimetype=mimetype,
            direct_passthrough=True,
        )
        response.headers["Content-Disposition"] = (
            f'attachment; filename="result{suffix}"'
        )
        content_length = image_response.headers.get("Content-Length")
        if content_length:
            response.headers["Content-Length"] = content_length
        return response
    finally:
        if input_path:
            try:
                os.remove(input_path)
            except OSError:
                pass


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
