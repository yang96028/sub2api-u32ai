import io
import unittest
from unittest.mock import Mock, patch

from compose_adapter import check_public_health


class PublicHealthTests(unittest.TestCase):
    @patch("compose_adapter.build_opener")
    def test_requires_health_payload_not_just_http_200(self, opener):
        for payload, expected in ((b'{"status":"ok"}', True), (b'<html>ok</html>', False),
                                  (b'{"status":"ok"}' + b' ' * 2048, False)):
            response = Mock(status=200)
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.read = io.BytesIO(payload).read
            opener.return_value.open.return_value = response
            self.assertEqual(check_public_health("https://lab.example/health"), expected)

    @patch("compose_adapter.build_opener")
    def test_network_failure_is_not_healthy(self, opener):
        opener.return_value.open.side_effect = TimeoutError()
        self.assertFalse(check_public_health("https://lab.example/health"))
