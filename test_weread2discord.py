import unittest
from unittest.mock import Mock, patch

import weread2discord


class CallGatewayRetryTests(unittest.TestCase):
    def setUp(self):
        weread2discord._last_gateway_request_at = None
        self.interval_patcher = patch.object(
            weread2discord, "GATEWAY_REQUEST_INTERVAL_SECONDS", 0)
        self.interval_patcher.start()
        self.addCleanup(self.interval_patcher.stop)

    @staticmethod
    def response(status_code, payload=None, text="", headers=None):
        result = Mock()
        result.status_code = status_code
        result.ok = 200 <= status_code < 400
        result.text = text
        result.headers = headers or {}
        result.json.return_value = payload if payload is not None else {}
        return result

    def test_weread_2014_waits_at_least_one_minute_before_retry(self):
        limited = self.response(
            499,
            {"errcode": -2014, "errmsg": "请求频率超限，请稍后再试"},
            text='{"errcode":-2014}',
        )
        success = self.response(200, {"errcode": 0, "books": []})

        with patch.object(
                weread2discord.requests, "post", side_effect=[limited, success]
        ) as post, patch.object(weread2discord.time, "sleep") as sleep, patch.object(
                weread2discord.random, "uniform", return_value=0):
            result = weread2discord.call_gateway("test-key", "/user/notebooks")

        self.assertEqual(result["books"], [])
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(60.0)

    def test_http_200_rate_limit_text_uses_rate_limit_backoff(self):
        limited = self.response(200, text="请求频率超限，请稍后再试")
        limited.json.side_effect = ValueError("not JSON")
        success = self.response(200, {"errcode": 0, "books": []})

        with patch.object(
                weread2discord.requests, "post", side_effect=[limited, success]
        ) as post, patch.object(weread2discord.time, "sleep") as sleep, patch.object(
                weread2discord.random, "uniform", return_value=0):
            result = weread2discord.call_gateway("test-key", "/user/notebooks")

        self.assertEqual(result["books"], [])
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(60.0)

    def test_http_200_message_only_rate_limit_json_uses_rate_limit_backoff(self):
        limited = self.response(
            200,
            {"message": "请求频率超限，请稍后再试"},
            text='{"message":"请求频率超限，请稍后再试"}',
        )
        success = self.response(200, {"errcode": 0, "books": []})

        with patch.object(
                weread2discord.requests, "post", side_effect=[limited, success]
        ), patch.object(weread2discord.time, "sleep") as sleep, patch.object(
                weread2discord.random, "uniform", return_value=0):
            weread2discord.call_gateway("test-key", "/user/notebooks")

        sleep.assert_called_once_with(60.0)

    def test_invalid_http_200_json_is_retried_instead_of_returned_as_success(self):
        invalid = self.response(200, text="<html>temporary gateway response</html>")
        invalid.json.side_effect = ValueError("not JSON")
        success = self.response(200, {"books": []})

        with patch.object(
                weread2discord.requests, "post", side_effect=[invalid, success]
        ) as post, patch.object(weread2discord.time, "sleep") as sleep, patch.object(
                weread2discord.random, "uniform", return_value=0):
            result = weread2discord.call_gateway("test-key", "/user/notebooks")

        self.assertEqual(result["books"], [])
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(5.0)

    def test_rate_limit_terms_in_normal_book_and_highlight_content_are_not_throttled(self):
        payload = {
            "books": [{"title": "API rate limit"}],
            "updated": [{"markText": "频率限制"}],
        }
        success = self.response(
            200,
            payload,
            text='{"books":[{"title":"API rate limit"}],'
                 '"updated":[{"markText":"频率限制"}]}',
        )

        with patch.object(
                weread2discord.requests, "post", return_value=success
        ), patch.object(weread2discord.time, "sleep") as sleep:
            result = weread2discord.call_gateway("test-key", "/user/notebooks")

        self.assertEqual(result, payload)
        sleep.assert_not_called()

    def test_retry_after_header_is_honored(self):
        limited = self.response(
            429,
            {"errmsg": "rate limit"},
            headers={"Retry-After": "120"},
        )
        success = self.response(200, {"errcode": 0})

        with patch.object(
                weread2discord.requests, "post", side_effect=[limited, success]
        ), patch.object(weread2discord.time, "sleep") as sleep, patch.object(
                weread2discord.random, "uniform", return_value=0):
            weread2discord.call_gateway("test-key", "/user/notebooks")

        sleep.assert_called_once_with(120.0)

    def test_nonstandard_http_5xx_statuses_use_transient_backoff(self):
        failures = [self.response(code, text=f"HTTP {code}")
                    for code in (501, 505, 599)]
        success = self.response(200, {"errcode": 0})

        with patch.object(
                weread2discord.requests, "post",
                side_effect=failures + [success]
        ) as post, patch.object(weread2discord.time, "sleep") as sleep, patch.object(
                weread2discord.random, "uniform", return_value=0):
            weread2discord.call_gateway("test-key", "/user/notebooks")

        self.assertEqual(post.call_count, 4)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list], [5.0, 10.0, 20.0])

    def test_authentication_failure_is_not_retried(self):
        unauthorized = self.response(401, text="unauthorized")

        with patch.object(
                weread2discord.requests, "post", return_value=unauthorized
        ) as post, patch.object(weread2discord.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "鉴权失败"):
                weread2discord.call_gateway("test-key", "/user/notebooks")

        post.assert_called_once()
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
