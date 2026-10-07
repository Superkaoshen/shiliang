import json
import sqlite3
import time


DB_PATH = r"D:\vectorizer_service\temp\tasks.sqlite3"
MESSAGE = "Task cancelled while clearing the service queue"


def main():
    now = time.time()
    result = json.dumps(
        {
            "code": -1,
            "status": "failed",
            "retryable": False,
            "message": MESSAGE,
            "finished_at": now,
        },
        ensure_ascii=False,
    )

    with sqlite3.connect(DB_PATH) as connection:
        rows = connection.execute(
            "SELECT taskid FROM tasks WHERE status IN ('queued', 'processing')"
        ).fetchall()
        connection.execute(
            """
            UPDATE tasks
            SET status = 'failed',
                phase = 'failed',
                finished_at = ?,
                message = ?,
                result_json = ?
            WHERE status IN ('queued', 'processing')
            """,
            (now, MESSAGE, result),
        )
        connection.commit()

    print(f"Cancelled {len(rows)} queued/processing tasks")


if __name__ == "__main__":
    main()
