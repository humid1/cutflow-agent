import unittest

from apps.api.client_source import parse_trusted_proxies, resolve_client_source


class ClientSourceTest(unittest.TestCase):
    def test_untrusted_peer_ignores_forwarded_header(self):
        proxies = parse_trusted_proxies('10.0.0.1/32')
        self.assertEqual(resolve_client_source('203.0.113.9', '198.51.100.1', proxies), '203.0.113.9')
        self.assertEqual(resolve_client_source('203.0.113.9', 'invalid', ()), '203.0.113.9')

    def test_trusted_proxy_uses_rightmost_untrusted_forwarded_address(self):
        proxies = parse_trusted_proxies('10.0.0.0/8, 192.0.2.10')
        self.assertEqual(resolve_client_source('10.0.0.5', '198.51.100.7, 10.0.0.6', proxies), '198.51.100.7')
        self.assertEqual(resolve_client_source('192.0.2.10', '198.51.100.7', proxies), '198.51.100.7')
        self.assertEqual(resolve_client_source('10.0.0.5', '2001:db8::1, 10.0.0.6', proxies), '2001:db8::1')

    def test_invalid_or_empty_header_falls_back_to_peer(self):
        proxies = parse_trusted_proxies('10.0.0.1')
        self.assertEqual(resolve_client_source('10.0.0.1', None, proxies), '10.0.0.1')
        self.assertEqual(resolve_client_source('10.0.0.1', '', proxies), '10.0.0.1')
        self.assertEqual(resolve_client_source('10.0.0.1', '198.51.100.1, bad', proxies), '10.0.0.1')
        self.assertEqual(resolve_client_source(None, '198.51.100.1', proxies), None)

    def test_all_trusted_chain_returns_leftmost_address(self):
        proxies = parse_trusted_proxies('10.0.0.0/8')
        self.assertEqual(resolve_client_source('10.0.0.2', '10.0.0.1', proxies), '10.0.0.1')

    def test_invalid_proxy_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_trusted_proxies('not-an-ip')
        self.assertEqual(parse_trusted_proxies(''), ())
        self.assertEqual(parse_trusted_proxies(None), ())


if __name__ == '__main__':
    unittest.main()
