"""Local tests for the Disband client; all requests use httpx.MockTransport."""

from __future__ import annotations

import unittest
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
        self.handler = lambda request: httpx.Response(
            202,
            json={"id": "sep_1", "name": "practice take.wav", "status": "queued"},
        )

        result = await disband.create_separation(b"local-test-audio", name="practice take.wav")

        self.assertEqual(result["name"], "practice take.wav")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].method, "POST")
        self.assertEqual(self.requests[0].url.params["name"], "practice take.wav")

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

    async def test_network_error_does_not_expose_key(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("transport failed with test-secret", request=request)

        self.handler = respond
        with self.assertRaises(disband.DisbandTransportError) as caught:
            await disband.get_separation_status("sep_1")
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)


if __name__ == "__main__":
    unittest.main()
