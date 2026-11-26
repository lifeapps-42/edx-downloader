import base64
import io
import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from edx_dl import cli, client


def video(name, sources=None, transcripts=None, web_only=False):
    return {"type": "video", "display_name": name, "student_view_data": {
        "encoded_videos": sources or {}, "transcripts": transcripts or {}, "only_on_web": web_only,
    }}


class JsonCliTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.stack.enter_context(TemporaryDirectory()))
        self.stack.enter_context(patch.object(client, "CONFIG_DIR", self.directory))
        self.stack.enter_context(patch.object(client, "CONFIG_FILE", self.directory / "config.json"))

    def invoke(self, *args, stdin=b"", tty=False, json_output=True):
        # Exercise the same parser, exception boundary and binary pipes as edx-dl.
        with ExitStack() as stack:
            source = io.TextIOWrapper(io.BytesIO(stdin))
            stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
            stderr = io.StringIO()
            stack.enter_context(patch.object(source, "isatty", return_value=tty))
            stack.enter_context(patch.multiple(sys, argv=["edx-dl", *args], stdin=source,
                                               stdout=stdout, stderr=stderr))
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code or 0
            else:
                code = 0
            stdout.flush()
            text = stdout.buffer.getvalue().decode("utf-8")
            if not json_output:
                return code, text
            self.assertEqual(stderr.getvalue(), "")
            self.assertTrue(text.endswith("\n"))
            return code, [json.loads(line) for line in text.splitlines()]

    def mock_http(self, handler):
        real_client = httpx.Client
        transport = httpx.MockTransport(handler)
        self.stack.enter_context(patch.object(httpx, "Client", lambda **kw: real_client(transport=transport, **kw)))

    def test_login_password_sources_and_secrets(self):
        with patch.object(client, "login", return_value={"username": "Ana", "access_token": "secret"}) as login:
            for ending in (b"\n", b"\r\n", b""):
                password = "  пароль  "
                code, records = self.invoke("login", "--email", "a@example.org", "--json",
                                            stdin=password.encode() + ending)
                self.assertEqual((code, records), (0, [{"type": "result", "data": {"username": "Ana"}}]))
                login.assert_called_with("a@example.org", password)
            self.invoke("login", "--json", "--email=a", "--password=explicit", tty=True)
            login.assert_called_with("a", "explicit")

    def test_bad_arguments_do_not_prompt_or_echo_values(self):
        for args, data, tty in [
            (["login", "--json"], b"secret", False),
            (["login", "--email=a", "--json"], b"", False),
            (["login", "--email=a", "--json"], b"\r\n", False),
            (["login", "--email=a", "--json"], b"\xff", False),
            (["login", "--email=a", "--json"], b"secret", True),
            (["login", "--email=a", "--json", "--unknown=secret"], b"", False),
            (["download", "--json"], b"", False),
        ]:
            with self.subTest(args=args, tty=tty):
                code, [record] = self.invoke(*args, stdin=data, tty=tty)
                self.assertEqual((code, record["error"]["code"]), (2, "invalid_arguments"))
                self.assertNotIn("secret", str(record))

    def test_login_and_refresh_errors(self):
        def reject(request):
            return httpx.Response(400, json={"error": "invalid_grant", "detail": "secret"})
        self.mock_http(reject)
        code, [record] = self.invoke("login", "--json", "--email=a", stdin=b"password")
        self.assertEqual((code, record["error"]["code"]), (1, "invalid_credentials"))
        client.CONFIG_FILE.write_text(json.dumps(dict(username="a", access_token="old", refresh_token="secret")))
        code, [record] = self.invoke("courses", "--json")
        self.assertEqual((code, record["error"]["code"]), (1, "auth_required"))
        with patch.object(client, "_refresh_access_token", side_effect=httpx.HTTPStatusError(
            "secret", request=httpx.Request("POST", "https://example.org"),
            response=httpx.Response(503),
        )):
            code, [record] = self.invoke("courses", "--json")
            self.assertEqual((code, record["error"]["code"], record["error"]["http_status"]), (1, "http_error", 503))
            self.assertNotIn("secret", str(record))

    def test_session_lifecycle(self):
        signed_out = (0, [{"type": "result", "data": {"username": None}}])
        self.assertEqual(self.invoke("status", "--json"), signed_out)
        # An unexpired JWT with a preferred username, using only a mocked login endpoint.
        claims = base64.urlsafe_b64encode(b'{"exp":4102444800,"preferred_username":"alex"}').decode()
        def authenticate(request):
            self.assertEqual(request.method, "POST")
            self.assertIn(b"grant_type=password", request.content)
            return httpx.Response(200, json={"access_token": f"x.{claims}.x", "refresh_token": "secret"})

        self.mock_http(authenticate)
        signed_in = (0, [{"type": "result", "data": {"username": "alex"}}])
        self.assertEqual(self.invoke("login", "--json", "--email=a", stdin=b"password"), signed_in)
        self.assertEqual(self.invoke("status", "--json"), signed_in)
        self.assertEqual(self.invoke("status", json_output=False), (0, "Logged in as alex\n"))
        self.assertEqual(self.invoke("logout", "--json"), signed_out)
        self.assertFalse(client.CONFIG_FILE.exists())
        self.assertEqual(self.invoke("logout", json_output=False), (0, "Logged out locally.\n"))
        self.assertEqual(self.invoke("status", json_output=False), (0, "Not logged in.\n"))
        self.assertEqual(self.invoke("status", "--json"), signed_out)
        self.assertEqual(self.invoke("courses", "--json")[1][0]["error"]["code"], "auth_required")

    def test_status_distinguishes_signed_out_from_unknown(self):
        session = {"username": "alex", "access_token": "expired"}
        client.CONFIG_FILE.write_text(json.dumps(session))
        signed_out = (0, [{"type": "result", "data": {"username": None}}])
        self.assertEqual(self.invoke("status", "--json"), signed_out)
        session["refresh_token"] = "refresh"
        client.CONFIG_FILE.write_text(json.dumps(session))
        responses = iter([httpx.Response(400, json={"error": "invalid_grant"}), httpx.Response(503)])
        self.mock_http(lambda request: next(responses))
        self.assertEqual(self.invoke("status", "--json"), signed_out)
        code, [record] = self.invoke("status", "--json")
        self.assertEqual((code, record["error"]["code"], record["error"]["http_status"]), (1, "http_error", 503))
        with patch.object(client, "_refresh_access_token", side_effect=httpx.ConnectError("offline")):
            code, [record] = self.invoke("status", "--json")
            self.assertEqual((code, record["error"]["code"]), (1, "network_error"))
        self.assertEqual(json.loads(client.CONFIG_FILE.read_text()), session)

    def test_late_refresh_cannot_restore_logged_out_session(self):
        client.CONFIG_FILE.write_text(json.dumps(dict(username="alex", access_token="old", refresh_token="r")))
        def finish_after_logout(refresh):
            client.logout()
            return {"access_token": "late-token", "refresh_token": "late-refresh"}

        with patch.object(client, "_refresh_access_token", side_effect=finish_after_logout):
            self.assertEqual(self.invoke("status", "--json"), (0, [{"type": "result", "data": {"username": None}}]))
        self.assertFalse(client.CONFIG_FILE.exists())

    def test_logout_with_corrupt_or_inaccessible_config(self):
        client.CONFIG_FILE.write_text("broken")
        code, [error] = self.invoke("status", "--json")
        self.assertEqual((code, error["error"]["code"]), (1, "invalid_data"))
        with patch.object(Path, "unlink", side_effect=PermissionError):
            code, [error] = self.invoke("logout", "--json")
            self.assertEqual((code, error["error"]["code"]), (1, "io_error"))
        self.assertTrue(client.CONFIG_FILE.exists())
        self.assertEqual(self.invoke("logout", "--json")[0], 0)
        self.assertFalse(client.CONFIG_FILE.exists())

    def test_courses_order_empty_and_terminal_table(self):
        with patch.object(client, "ensure_token", return_value=("jwt", "a")), patch.object(client, "fetch_enrollment_pages") as fetch:
            empty = {"primary": None, "enrollments": {"count": 0, "next": None, "results": []}}
            fetch.return_value = [empty]
            self.assertEqual(self.invoke("courses", "--json"), (0, [{"type": "result", "data": {"courses": []}}]))
            courses = [dict(id="b", name="Biology", org="X"), dict(id="a", name="Math", org="Y")]
            fetch.return_value = [{"enrollments": {"results": [{"course": c} for c in [*courses, courses[0]]]}}]
            code, [result] = self.invoke("courses", "--json")
            expected = [dict(c, image_url=None, about_url=None, enrollment={}, is_primary=False) for c in courses]
            self.assertEqual((code, result["data"]["courses"]), (0, expected))
            code, text = self.invoke("courses", json_output=False)
            self.assertEqual(code, 0)
            self.assertIn("Enrolled Courses", text)
            self.assertEqual(text.count("Biology"), 1)

    def test_courses_merge_primary_and_flatten_all_enrollment_pages(self):
        primary = {"course": {"id": "one", "media": {"course_image": {"uri": "/covers/1"}},
                              "course_about": "/about/1", "extra": [False, None]},
                   "course_assignments": {"past_assignments": []}}
        next_link = "?page=2&page_size=25&cursor=a%2Bb&filter=x&filter=y"
        pages = [
            {"configs": {}, "user_timezone": "UTC",
             "enrollments": {"next": next_link, "results": [
                 {"course": {"id": "one", "name": "First name"}, "mode": "audit"}]}},
            {"primary": primary, "extra": {"future_field": 42},
             "enrollments": {"next": None, "results": [
                 {"course": {"id": "two", "media": None, "course_image": "https://cdn.example/img",
                             "course_about": ""}, "mode": "verified", "certificate": {"url": "/cert"}},
                 {"course": {"id": "one", "name": "Other name"}, "mode": "honor"}]}},
        ]
        requests = []
        def respond(request):
            requests.append(request)
            self.assertLessEqual(len(requests), 2)
            return httpx.Response(200, json=pages[len(requests) - 1])

        self.mock_http(respond)
        with patch.object(client, "ensure_token", return_value=("jwt", "a")):
            code, [record] = self.invoke("courses", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(dict(requests[0].url.params), {"page_size": "50", "requested_fields": "course_progress"})
        self.assertEqual(requests[1].url.query.decode(), next_link[1:])
        self.assertEqual(record["data"], {"courses": [
            {
                **primary["course"], "name": "First name", "org": "",
                "image_url": client.BASE_URL + "/covers/1", "about_url": client.BASE_URL + "/about/1",
                "enrollment": {"mode": "audit", "course_assignments": {"past_assignments": []}},
                "is_primary": True,
            },
            {
                "id": "two", "name": "", "org": "", "media": None,
                "course_image": "https://cdn.example/img", "course_about": "",
                "image_url": "https://cdn.example/img", "about_url": None,
                "enrollment": {"mode": "verified", "certificate": {"url": "/cert"}},
                "is_primary": False,
            },
        ]})

    def course(self, videos):
        blocks = {
            "root": {"display_name": "Курс", "descendants": ["chapter"]},
            "chapter": {"type": "chapter", "descendants": ["section"]},
            "section": {"type": "sequential", "descendants": list(videos)},
            **videos,
        }
        self.stack.enter_context(patch.object(client, "ensure_token", return_value=("jwt", "a")))
        self.stack.enter_context(patch.object(client, "fetch_course_blocks", return_value={"root": "root", "blocks": blocks}))

    def download(self, *options):
        return self.invoke("download", "course-v1:A+B+C", "--json", "-o", str(self.directory), *options)

    def test_download_stream_and_resume(self):
        self.course({"v": video("Intro", {"desktop_mp4": {"url": "https://example.org/video"}},
                                {"en": "https://example.org/en"})})
        calls = []
        def serve(request):
            calls.append(request.url.path)
            if request.url.path == "/en" and len(calls) == 2:
                return httpx.Response(503)
            return httpx.Response(200, stream=httpx.ByteStream(b"x" * 100000))
        self.mock_http(serve)

        code, records = self.download("--subs", "en,en,es")
        self.assertEqual(code, 3)
        self.assertEqual(records[0], dict(type="started", course_id="course-v1:A+B+C", title="Курс", total_files=2))
        starts = [r for r in records if r["type"] == "file_started"]
        video_path = self.directory / starts[0]["path"]
        self.assertEqual(video_path.read_bytes(), b"x" * 100000)
        self.assertEqual(starts[1]["lang"], "en")
        progress = next(r for r in records if r["type"] == "progress")
        self.assertEqual(progress["id"], starts[0]["id"])
        self.assertGreater(progress["bytes_done"], 0)
        self.assertIsNone(progress["bytes_total"])
        self.assertEqual(records[-2]["error"]["http_status"], 503)
        self.assertEqual(records[-1]["data"], dict(status="partial", total_files=2, downloaded=1, existing=0, failed=1, unavailable=0))

        code, records = self.download("--subs", "all")
        self.assertEqual(calls, ["/video", "/en", "/en"])
        self.assertEqual((code, records[-1]["data"]["status"], records[-1]["data"]["existing"]), (0, "complete", 1))
        self.assertEqual([r["status"] for r in records if r["type"] == "file_finished"], ["existing", "downloaded"])

    def test_interrupted_video_can_be_retried_and_empty_response_is_partial(self):
        class Interrupted(httpx.SyncByteStream):
            def __iter__(self):
                yield b"x" * 65536
                raise httpx.ReadError("interrupted")

        self.course({"v": video("Intro", {"desktop_mp4": {"url": "https://example.org/v"}})})
        responses = iter([
            httpx.Response(200, headers={"Content-Length": "100000"}, stream=Interrupted()),
            httpx.Response(200, content=b""),
            httpx.Response(200, content=b"finished"),
        ])
        self.mock_http(lambda request: next(responses))
        code, records = self.download()
        target = self.directory / records[1]["path"]
        self.assertFalse(target.exists())
        self.assertEqual(records[2], {"type": "progress", "id": 1, "bytes_done": 65536, "bytes_total": 100000})
        self.assertEqual((code, records[-2]["error"]["code"]), (3, "network_error"))
        code, records = self.download()
        self.assertEqual((code, records[-2]["error"]["code"]), (3, "invalid_data"))
        self.assertFalse(target.exists())
        code, records = self.download()
        self.assertEqual((code, records[-2]["status"], target.read_bytes()), (0, "downloaded", b"finished"))

    def test_terminal_login_and_download(self):
        with patch.object(client, "login", return_value={"username": "alex"}) as login:
            code, text = self.invoke("login", "--email", "alex", "--password", "--json", json_output=False)
            login.assert_called_once_with("alex", "--json")
            self.assertEqual(code, 0)
            self.assertIn("Logged in as alex", text)
        self.course({"v": video("Intro", web_only=True)})
        code, text = self.invoke("download", "course-v1:A+B+C", json_output=False)
        self.assertEqual(code, 0)
        self.assertIn("skip (web-only)", text)
        self.assertIn("Download complete.", text)
        self.assertNotIn("file_finished", text)

    def test_all_unavailable(self):
        self.course({"1": video("Web", web_only=True), "2": video("Missing"),
                     "3": video("YT", {"youtube": {"url": "https://youtu.be/abcdefgh123"}})})
        with patch("edx_dl.downloader.shutil.which", return_value=None):
            code, records = self.download()
        self.assertEqual((code, records[-1]["data"]["unavailable"]), (3, 3))
        self.assertEqual([r["error"]["code"] for r in records if "error" in r],
                         ["web_only", "no_video_source", "yt_dlp_missing"])

    def test_download_without_a_plan(self):
        code, [error] = self.download()
        self.assertEqual((code, error["error"]["code"]), (1, "auth_required"))
        self.course({})
        code, records = self.download()
        self.assertEqual([r["type"] for r in records], ["started", "result"])
        self.assertEqual((code, records[-1]["data"]["status"], records[-1]["data"]["total_files"]), (0, "complete", 0))


if __name__ == "__main__":
    unittest.main()
