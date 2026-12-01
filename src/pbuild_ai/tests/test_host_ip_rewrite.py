"""Connecting by IP: a hostname in the AI server URL is rewritten to its
resolved address so llama.cpp-style DNS rebinding protection (403 "disallowed
Host header") accepts the request — IP literals and loopback names only."""

import json
import socket
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

# Mock yaml before any pbuild_ai import
_yaml = types.ModuleType('yaml')
_yaml.YAMLError = Exception
sys.modules.setdefault('yaml', _yaml)

from pbuild_ai.llm_client import LlmAnalyzer, _rewrite_host_to_ip


def _resolved(ip):
    """getaddrinfo-shaped return value resolving every name to *ip*."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 0))]


class TestRewriteHostToIp(unittest.TestCase):

    def test_hostname_becomes_ip(self):
        with patch('socket.getaddrinfo', return_value=_resolved('10.168.5.120')):
            self.assertEqual(_rewrite_host_to_ip('http://biene:8001/v1'),
                             'http://10.168.5.120:8001/v1')

    def test_ip_literal_untouched(self):
        with patch('socket.getaddrinfo', side_effect=AssertionError('must not resolve')):
            self.assertEqual(_rewrite_host_to_ip('http://10.0.0.7:8080/v1'),
                             'http://10.0.0.7:8080/v1')

    def test_loopback_untouched(self):
        for host in ('localhost', '127.0.0.1', '[::1]'):
            url = f'http://{host}:11434'
            with patch('socket.getaddrinfo', side_effect=AssertionError('must not resolve')):
                self.assertEqual(_rewrite_host_to_ip(url), url)

    def test_https_untouched(self):
        # an IP in the URL would fail certificate verification
        with patch('socket.getaddrinfo', side_effect=AssertionError('must not resolve')):
            self.assertEqual(_rewrite_host_to_ip('https://api.example.com/v1'),
                             'https://api.example.com/v1')

    def test_unresolvable_host_kept(self):
        with patch('socket.getaddrinfo', side_effect=socket.gaierror('no dns')):
            self.assertEqual(_rewrite_host_to_ip('http://biene:8001/v1'),
                             'http://biene:8001/v1')

    def test_userinfo_and_missing_port_preserved(self):
        with patch('socket.getaddrinfo', return_value=_resolved('10.0.0.7')):
            self.assertEqual(_rewrite_host_to_ip('http://user@biene/v1'),
                             'http://user@10.0.0.7/v1')

    def test_path_query_and_fragment_preserved(self):
        with patch('socket.getaddrinfo', return_value=_resolved('10.0.0.7')):
            self.assertEqual(
                _rewrite_host_to_ip('http://biene:8001/v1/chat/completions?x=1#f'),
                'http://10.0.0.7:8001/v1/chat/completions?x=1#f')


class TestInitConnectsViaIp(unittest.TestCase):
    """A server given as a hostname must end up fully on the IP: mode
    detection, model discovery and the chat URL all use the resolved
    address, so a DNS-rebinding-protected server answers normally."""

    def test_hostname_url_discovers_model(self):
        models = json.dumps({"object": "list", "data": [
            {"id": "GLM5.3", "object": "model", "owned_by": "local",
             "meta": {"n_ctx": 65536}}]})

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = models.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            # the mock must serve both the rewrite (port None) and urllib's
            # real connect (which passes the target port in the sockaddr)
            def fake_getaddrinfo(host, p, *args, **kwargs):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', p))]
            with patch('socket.getaddrinfo', side_effect=fake_getaddrinfo):
                ai = LlmAnalyzer(host=f'http://myserver:{port}/v1', model='default')
            self.assertEqual(ai.host, f'http://127.0.0.1:{port}/v1')
            self.assertEqual(ai._base_host, f'http://127.0.0.1:{port}')
            self.assertEqual(ai.chat_api_url, f'http://127.0.0.1:{port}/v1/chat/completions')
            self.assertEqual(ai.model, 'GLM5.3')
            self.assertEqual(ai.max_tokens, 65536)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()