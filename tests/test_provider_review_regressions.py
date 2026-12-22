"""Malformed upstream responses are bounded provider errors, never leaked exceptions."""
import json
import unittest
import urllib.request
from unittest.mock import Mock

from core.provider import NoRedirect, Provider, ProviderError


class ProviderSafetyTests(unittest.TestCase):
    def test_cross_host_redirect_is_refused(self):
        request = urllib.request.Request("https://one.example", headers={"Authorization": "Bearer synthetic"})
        self.assertIsNone(NoRedirect().redirect_request(request, None, 302, "Found", {}, "https://two.example"))


class ProviderEnvelopeTests(unittest.TestCase):
    def provider(self, body):
        provider = Provider('https://example.invalid/chat/completions', 'fake', 'not-a-key')
        response = Mock()
        response.read.return_value = json.dumps(body).encode()
        provider.opener = Mock()
        provider.opener.open.return_value.__enter__ = Mock(return_value=response)
        provider.opener.open.return_value.__exit__ = Mock(return_value=False)
        return provider

    def test_non_object_response_is_sanitized(self):
        for value in [None, [], 'upstream error', 500]:
            with self.subTest(value=value):
                with self.assertRaises(ProviderError):
                    self.provider(value).complete([])

    def test_invalid_usage_is_sanitized(self):
        with self.assertRaises(ProviderError):
            self.provider({'usage': [], 'choices': []}).complete([])

    def test_optional_null_usage_does_not_discard_valid_reply(self):
        provider = self.provider({'usage': None, 'choices': [{'message': {'content': '{"reply":"Ответ"}'}}]})
        self.assertEqual(provider.complete([])['reply'], 'Ответ')
        self.assertIsNone(provider.usage_records[-1]['cost_usd'])
