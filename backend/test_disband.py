"""Local tests for the Disband client; all requests use httpx.MockTransport."""

from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

import disband


class DisbandValidationTests(unittest.TestCase):
    def test_uploading_and_unknown_statuses_are_nonterminal(self) -> None:
        for status in ("uploading", "queued", "processing", "new-future-state"):
            with self.subTest(status=status):
                result = disband._validate_separation_response({"id": "sep_1", "status": status})
                self.assertEqual(result["status"], status)
                self.assertFalse(disband.is_terminal_status(status))

    def test_submission_unknown_is_local_and_nonterminal(self) -> None:
        self.assertEqual(disband.LOCAL_SUBMISSION_UNKNOWN_STATUS, "submission_unknown")
        self.assertFalse(disband.is_terminal_status(disband.LOCAL_SUBMISSION_UNKNOWN_STATUS))
        with self.assertRaises(disband.DisbandResponseError):
            disband._validate_separation_response(
                {"id": "sep_1", "status": disband.LOCAL_SUBMISSION_UNKNOWN_STATUS}
            )

    def test_only_ready_and_failed_are_terminal(self) -> None:
        self.assertTrue(disband.is_terminal_status("ready"))
        self.assertTrue(disband.is_terminal_status("failed"))
        self.assertFalse(disband.is_terminal_status(None))

    def test_ready_accepts_silent_and_multiple_formats(self) -> None:
        result = {
            "id": "sep_1",
            "status": "ready",
            "stems": {
                "instrumental.drums": {"silent": True},
                "vocals": {
                    "mp3": {"url": "https://files.example/vocals.mp3", "bytes": 512},
                    "flac": {"url": "https://files.example/vocals.flac", "bytes": 1024},
                },
            },
        }
        self.assertEqual(disband._validate_separation_response(result), result)

    def test_ready_rejects_malformed_stem_file(self) -> None:
        with self.assertRaises(disband.DisbandResponseError):
            disband._validate_separation_response(
                {"id": "sep_1", "status": "ready", "stems": {"vocals": {"mp3": {"url": "x"}}}}
            )


class DisbandMockTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests: list[httpx.Request] = []
        self.handler = None
        self.original_async_client = httpx.AsyncClient
        self.transport = httpx.MockTransport(self._handle_request)
        self.client_patcher = patch.object(
            disband.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: self.original_async_client(
                transport=self.transport, **kwargs
            ),
        )
        self.client_patcher.start()
        self.base_url_patcher = patch.object(disband, "API_BASE_URL", "https://mock.disband.test/v1")
        self.base_url_patcher.start()
        self.auth_patcher = patch.object(disband, "_authorization_headers", return_value={"Authorization": "Bearer test-secret"})
        self.auth_patcher.start()

    async def asyncTearDown(self) -> None:
        self.auth_patcher.stop()
        self.base_url_patcher.stop()
        self.client_patcher.stop()

    async def _handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is None:
            raise AssertionError("test request handler was not configured")
        response = self.handler(request)
        if hasattr(response, "__await__"):
            response = await response
        return response

    async def test_list_separations_follows_cursor(self) -> None:
        second_separation = {
            "id": "sep_2",
            "name": "practice take.wav",
            "status": "ready",
            "created_at": "2026-12-05T12:00:00Z",
            "charge": 70,
            "duration": 123.4,
            "stems": {"vocals": {"silent": True}},
        }

        def respond(request: httpx.Request) -> httpx.Response:
            query = dict(request.url.params)
            if "cursor" not in query:
                return httpx.Response(
                    200,
                    json={"separations": [{"id": "sep_1", "status": "uploading"}], "next": "cursor-2"},
                )
            self.assertEqual(query["cursor"], "cursor-2")
            self.assertEqual(query["limit"], "25")
            return httpx.Response(
                200,
                json={"separations": [second_separation]},
            )

        self.handler = respond
        results = await disband.list_separations(limit=25)

        self.assertEqual([item["id"] for item in results], ["sep_1", "sep_2"])
        self.assertEqual(results[1], second_separation)
        self.assertEqual(results[1]["name"], "practice take.wav")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0].url.path, "/v1/separations")
        self.assertNotIn("cursor", self.requests[0].url.params)

    async def test_create_sends_optional_name(self) -> None:
        audio = b"\x00\xfflocal-test-audio\x10"
        self.handler = lambda request: httpx.Response(
            202,
            json={"id": "sep_1", "name": "practice take.wav", "status": "queued"},
        )

        result = await disband.create_separation(audio, name="practice take.wav")

        self.assertEqual(result["name"], "practice take.wav")
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/v1/separations")
        self.assertEqual(request.headers["content-type"], "application/octet-stream")
        self.assertEqual(request.content, audio)
        self.assertEqual(request.headers["content-length"], str(len(audio)))
        self.assertEqual(
            request.url.params.get_list("stems"),
            list(disband.MAIN_STEMS),
        )
        self.assertEqual(request.url.params.get_list("formats"), ["mp3"])
        self.assertEqual(request.url.params["name"], "practice take.wav")
        self.assertNotIn("multipart/form-data", request.headers["content-type"])

    async def test_create_rejects_empty_name_without_request(self) -> None:
        with self.assertRaises(ValueError):
            await disband.create_separation(b"local-test-audio", name="  ")
        self.assertEqual(self.requests, [])

    async def test_list_rejects_repeated_cursor(self) -> None:
        self.handler = lambda request: httpx.Response(
            200,
            json={"separations": [], "next": "same-cursor"},
        )
        with self.assertRaises(disband.DisbandResponseError):
            await disband.list_separations()
        self.assertEqual(len(self.requests), 2)

    async def test_create_does_not_retry_http_error_or_leak_key(self) -> None:
        self.handler = lambda request: httpx.Response(
            503,
            json={"type": "test-secret", "detail": "test-secret"},
        )

        with self.assertRaises(disband.DisbandHTTPError) as caught:
            await disband.create_separation(b"local-test-audio")

        self.assertEqual(len(self.requests), 1)
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertNotIn("test-secret", repr(caught.exception))

    async def test_http_error_preserves_documented_request_id_from_json(self) -> None:
        self.handler = lambda request: httpx.Response(
            415,
            json={"type": "unsupported-audio", "request_id": "8a1f2c3d4e5f6a7b"},
        )
        with self.assertRaises(disband.DisbandHTTPError) as caught:
            await disband.create_separation(b"synthetic-audio")
        self.assertEqual(caught.exception.status_code, 415)
        self.assertEqual(caught.exception.problem_type, "unsupported-audio")
        self.assertEqual(caught.exception.request_id, "8a1f2c3d4e5f6a7b")

    async def test_http_error_does_not_infer_request_id_from_undocumented_header(self) -> None:
        self.handler = lambda request: httpx.Response(
            415,
            headers={"X-Request-Id": "header-only-123"},
            json={"type": "unsupported-audio"},
        )
        with self.assertRaises(disband.DisbandHTTPError) as caught:
            await disband.create_separation(b"synthetic-audio")
        self.assertIsNone(caught.exception.request_id)

    async def test_http_error_omits_missing_malformed_or_credential_request_ids(self) -> None:
        responses = (
            httpx.Response(415, content=b"not-json"),
            httpx.Response(415, json={"request_id": "../secret"}),
            httpx.Response(415, json={"request_id": "test-secret"}),
            httpx.Response(415, json={"request_id": "x" * 129}),
        )
        for response in responses:
            with self.subTest(request_id=response.headers.get("x-request-id")):
                self.handler = lambda request, result=response: result
                with self.assertRaises(disband.DisbandHTTPError) as caught:
                    await disband.create_separation(b"synthetic-audio")
                self.assertIsNone(caught.exception.request_id)

    async def test_network_error_does_not_expose_key(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("transport failed with test-secret", request=request)

        self.handler = respond
        with self.assertRaises(disband.DisbandTransportError) as caught:
            await disband.get_separation_status("sep_1")
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    async def test_download_stem_streams_to_file_without_auth_header(self) -> None:
        self.handler = lambda request: httpx.Response(200, content=b"audio-data")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "stem.tmp"
            result = await disband.download_stem(
                "https://files.example/stem.mp3", expected_bytes=10, destination=target
            )
            self.assertEqual(result, 10)
            self.assertEqual(target.read_bytes(), b"audio-data")
        self.assertNotIn("authorization", self.requests[0].headers)

    async def test_download_stem_rejects_oversize_and_wrong_size(self) -> None:
        self.handler = lambda request: httpx.Response(200, content=b"12345")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "stem.tmp"
            with self.assertRaises(disband.DisbandResponseError):
                await disband.download_stem(
                    "https://files.example/stem.mp3", expected_bytes=4, destination=target
                )
            with self.assertRaises(disband.DisbandResponseError):
                await disband.download_stem(
                    "https://files.example/stem.mp3", expected_bytes=100 * 1024 * 1024 + 1,
                    destination=target,
                )

    async def test_download_stem_validates_redirects(self) -> None:
        self.handler = lambda request: httpx.Response(302, headers={"Location": "http://127.0.0.1/private"})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(disband.DisbandResponseError):
                await disband.download_stem(
                    "https://files.example/stem.mp3", destination=Path(directory) / "stem.tmp"
                )
        self.assertEqual(len(self.requests), 1)

    async def test_download_stem_enforces_stream_limit_and_cleans_partial_target(self) -> None:
        self.handler = lambda request: httpx.Response(200, content=b"12345")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "stem.tmp"
            with patch.object(disband, "MAX_STEM_DOWNLOAD_BYTES", 4):
                with self.assertRaises(disband.DisbandResponseError):
                    await disband.download_stem("https://files.example/stem.mp3", destination=target)
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
