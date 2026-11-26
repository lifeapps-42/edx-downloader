"""Wire format for consumers of the CLI's --json option."""

from __future__ import annotations

import json
import sys
import time
from typing import Any

import httpx

from edx_dl.client import EdxAuthError, EdxNotEnrolledError, grant_rejected


def emit(record_type: str, **fields: Any) -> None:
    line = json.dumps({"type": record_type, **fields}, ensure_ascii=False)
    sys.stdout.buffer.write((line + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def error_details(exc: Exception, *, login: bool = False) -> dict[str, Any]:
    # Exception text can contain credentials, signed URLs or server response bodies.
    if isinstance(exc, EdxAuthError):
        cause = exc.__cause__
        if isinstance(cause, httpx.HTTPStatusError) and not grant_rejected(cause):
            return error_details(cause)
        return {"code": "auth_required", "message": "Run edx-dl login to continue."}
    if isinstance(exc, EdxNotEnrolledError):
        return {"code": "course_unavailable", "message": "Course not found or not accessible."}
    if isinstance(exc, httpx.HTTPStatusError):
        if login and grant_rejected(exc):
            return {"code": "invalid_credentials", "message": "edX rejected the email or password."}
        return {"code": "http_error", "message": "HTTP request failed.",
                "http_status": exc.response.status_code}
    if isinstance(exc, httpx.RequestError):
        return {"code": "network_error", "message": "Network request failed."}
    if isinstance(exc, OSError):
        return {"code": "io_error", "message": "Could not read or write a local file."}
    if isinstance(exc, (ValueError, KeyError, TypeError, AttributeError, httpx.InvalidURL)):
        return {"code": "invalid_data", "message": "Invalid course, session or response data."}
    return {"code": "internal_error", "message": "Unexpected downloader error."}


class DownloadEvents:
    """Report one sequential course download."""

    def __init__(self, course_id: str, title: str) -> None:
        self.course_id = course_id
        self.title = title
        self.total = 0
        self.file_id = 0
        self.next_progress = 0.0
        self.counts = dict(downloaded=0, existing=0, failed=0, unavailable=0)

    def start(self, total: int) -> None:
        self.total = total
        emit("started", course_id=self.course_id, title=self.title, total_files=total)

    def start_file(self, path: str, lang: str | None) -> None:
        self.file_id += 1
        self.next_progress = 0.0
        if lang is None:
            emit("file_started", id=self.file_id, kind="video", path=path)
        else:
            emit("file_started", id=self.file_id, kind="transcript", path=path, lang=lang)

    def progress(self, done: int, total: int | None) -> None:
        now = time.monotonic()
        if now >= self.next_progress:
            emit("progress", id=self.file_id, bytes_done=done, bytes_total=total)
            self.next_progress = now + 0.2

    def finish_file(self, status: str, error: dict[str, Any] | None = None) -> None:
        self.counts[status] += 1
        fields = {"error": error} if error else {}
        emit("file_finished", id=self.file_id, status=status, **fields)

    def finish(self) -> bool:
        partial = bool(self.counts["failed"] or self.counts["unavailable"])
        emit("result", data={"status": "partial" if partial else "complete",
                             "total_files": self.total, **self.counts})
        return partial
