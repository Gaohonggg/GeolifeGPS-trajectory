"""Message của lần chạy tính sẵn và hàng đợi `geolife-precompute`.

Mỗi message là một user của một lần chạy:

    {"kind": "precompute", "run_id": "2026-12-04T09:00:00.000Z", "user_id": 83}

Message chỉ mang `user_id`; worker tự đọc file điểm của user như endpoint sync. Điểm của user lớn nhất là file
parquet 61 MB, vượt xa giới hạn kích thước một message SQS. `kind` để function worker, vốn nhận cả job của client
(`{"job_id"}`) lẫn message tính sẵn, chọn đúng nhánh xử lý.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError

KIND = "precompute"
SEND_BATCH = 10   # SendMessageBatch nhận tối đa 10 message mỗi lần gọi


class QueueUnavailable(Exception):
    """Không gửi được message hoặc không đổi được visibility của message."""


@dataclass(frozen=True)
class PrecomputeMessage:
    run_id: str
    user_id: int

    def body(self) -> str:
        return json.dumps({"kind": KIND, "run_id": self.run_id, "user_id": self.user_id})

    @classmethod
    def parse(cls, body: str) -> PrecomputeMessage:
        """Message tính sẵn từ body; ValueError nếu body không đúng dạng."""
        try:
            d = json.loads(body)
            if d.get("kind") != KIND:
                raise ValueError(f"kind is not {KIND!r}")
            return cls(run_id=str(d["run_id"]), user_id=int(d["user_id"]))
        except (TypeError, KeyError, AttributeError, json.JSONDecodeError) as e:
            raise ValueError(f"malformed precompute message: {body[:200]!r}") from e


def is_precompute(body: str) -> bool:
    """Body có `"kind": "precompute"`; job của client không có trường này."""
    try:
        d = json.loads(body)
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(d, dict) and d.get("kind") == KIND


class SqsPrecomputeQueue:
    def __init__(self, url: str, client=None):
        self.url = url
        self.sqs = client or boto3.client("sqs")

    def send_all(self, messages: list[PrecomputeMessage]) -> None:
        """Gửi theo từng nhóm 10 message. Message nào bị SQS từ chối thì raise sau khi gửi xong các nhóm."""
        failed = []
        for i in range(0, len(messages), SEND_BATCH):
            entries = [{"Id": str(j), "MessageBody": m.body()}
                       for j, m in enumerate(messages[i:i + SEND_BATCH])]
            try:
                r = self.sqs.send_message_batch(QueueUrl=self.url, Entries=entries)
            except (BotoCoreError, ClientError) as e:
                raise QueueUnavailable(f"send_message_batch on {self.url}: {e}") from e
            failed += [messages[i + int(f["Id"])].user_id for f in r.get("Failed", [])]
        if failed:
            raise QueueUnavailable(f"{len(failed)} messages rejected by {self.url}, users {failed}")

    def retry_later(self, receipt_handle: str, delay_s: float) -> None:
        """Message hiện lại trên hàng đợi sau `delay_s` giây thay vì sau cả visibility timeout."""
        try:
            self.sqs.change_message_visibility(QueueUrl=self.url, ReceiptHandle=receipt_handle,
                                               VisibilityTimeout=int(delay_s))
        except (BotoCoreError, ClientError) as e:
            raise QueueUnavailable(f"change_message_visibility on {self.url}: {e}") from e
