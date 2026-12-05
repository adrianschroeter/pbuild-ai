"""Connecting by IP: the configured AI server name stays primary, but when a
llama.cpp-style server rejects a name in the Host header (403 "disallowed Host
header") pbuild-ai falls back to the resolved IPv4/IPv6 address. IP literals,
loopback names and https URLs are never rewritten, and AI_KEEP_HOST=1
disables the fallback."""

import json
import os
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

from pbuild_ai.llm_client import (LlmAnalyzer, _is_host_header_rejection,
                                  _rewrite_host_to_ip)


def _resolved(ip):
    """getaddrinfo-shaped return value resolving every name to *ip*."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 0))]


class TestRewriteHostToIp(unittest.TestCase):

    def test_hostname_becomes_ip(self):
        with patch('socket.getaddrinfo', return_value=_resolved('10.168.5.120')):
            self.assertEqual(_rewrite_host_to_ip('http://biene:8001/v1'),
                             'http://10.168.5.120:8001/v1')

    def test_ipv4_is_preferred_over_ipv6(self):
        # An AAAA record first must not win: local servers often listen on v4
        # only, and an unreachable IPv6 address would break the fallback.
        infos = [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2001:db8::1', 0, 0, 0)),
                 (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.7', 0))]
        with patch('socket.getaddrinfo', return_value=infos):
            self.assertEqual(_rewrite_host_to_ip('http://biene:8001'),
                             'http://10.0.0.7:8001')

    def test_ipv6_only_still_rewritten_with_brackets(self):
        infos = [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2001:db8::1', 0, 0, 0))]
        with patch('socket.getaddrinfo', return_value=infos):
            self.assertEqual(_rewrite_host_to_ip('http://biene:8001'),
                             'http://[2001:db8::1]:8001')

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


class TestHostHeaderRejectionDetection(unittest.TestCase):

    def test_403_naming_the_host_header(self):
        self.assertTrue(_is_host_header_rejection(
            RuntimeError('HTTP Error 403: Forbidden — {"error":"disallowed Host header"}')))

    def test_other_403_is_not_a_host_problem(self):
        self.assertFalse(_is_host_header_rejection(
            RuntimeError('HTTP Error 403: Forbidden — bad api key')))

    def test_401_is_not_matched(self):
        self.assertFalse(_is_host_header_rejection(
            RuntimeError('HTTP Error 401: Unauthorized — Host header missing')))


class TestFallback(unittest.TestCase):
    """Constructing with model= avoids model discovery, so no request runs;
    an explicit /v1 URL makes the mode explicit without probing."""

    def test_name_is_kept_and_failover_rewrites_url(self):
        with patch('socket.getaddrinfo', return_value=_resolved('10.0.0.7')):
            ai = LlmAnalyzer(host='http://biene:8001/v1', model='m')
            self.assertEqual(ai.host, 'http://biene:8001/v1')
            self.assertEqual(ai.chat_api_url,
                             'http://biene:8001/v1/chat/completions')
            url = ai._failover_url('http://biene:8001/v1/chat/completions')
            self.assertEqual(url, 'http://10.0.0.7:8001/v1/chat/completions')
            # The switch sticks for the rest of the run.
            self.assertEqual(ai.host, 'http://10.0.0.7:8001/v1')
            self.assertEqual(ai.chat_api_url,
                             'http://10.0.0.7:8001/v1/chat/completions')
            # And it is only done once.
            self.assertEqual(
                ai._failover_url('http://10.0.0.7:8001/v1/chat/completions'), '')

    def test_failover_keeps_the_path_of_a_shorter_base_url(self):
        # _base_host lacks the /v1 suffix; slicing by host length would drop it.
        with patch('socket.getaddrinfo', return_value=_resolved('10.0.0.7')):
            ai = LlmAnalyzer(host='http://biene:8001/v1', model='m')
            self.assertEqual(ai._failover_url('http://biene:8001/v1/models'),
                             'http://10.0.0.7:8001/v1/models')

    def test_ai_keep_host_disables_the_fallback(self):
        with patch('socket.getaddrinfo', return_value=_resolved('10.0.0.7')), \
                patch.dict(os.environ, {'AI_KEEP_HOST': '1'}):
            ai = LlmAnalyzer(host='http://biene:8001/v1', model='m')
            self.assertEqual(ai._ip_host_variant(), '')
            self.assertEqual(
                ai._failover_url('http://biene:8001/v1/chat/completions'), '')
            self.assertEqual(ai.host, 'http://biene:8001/v1')


class TestInitConnectsViaIp(unittest.TestCase):
    """A server that rejects a Host header given as a name must be detected
    and used through its IP, so a DNS-rebinding-protected server answers
    normally."""

    MODELS = json.dumps({"object": "list", "data": [
        {"id": "GLM5.3", "object": "model", "owned_by": "local",
         "meta": {"n_ctx": 65536}}]})

    def _server(self, reject_names):
        models = self.MODELS.encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != '/v1/models':
                    body = b'{"error":"not found"}'
                    self.send_response(404)
                elif reject_names and not self.headers.get('Host', '').startswith('127.0.0.1'):
                    body = b'{"error":"disallowed Host header"}'
                    self.send_response(403)
                else:
                    body = models
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _getaddrinfo(self):
        # the mock must serve both the rewrite (port None) and urllib's real
        # connect (which passes the target port in the sockaddr)
        def fake_getaddrinfo(host, p, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', p))]
        return fake_getaddrinfo

    def test_name_is_kept_when_the_server_answers(self):
        port = self._server(reject_names=False)
        with patch('socket.getaddrinfo', side_effect=self._getaddrinfo()):
            ai = LlmAnalyzer(host=f'http://myserver:{port}/v1', model='default')
        self.assertEqual(ai.host, f'http://myserver:{port}/v1')
        self.assertEqual(ai.chat_api_url,
                         f'http://myserver:{port}/v1/chat/completions')
        self.assertEqual(ai.model, 'GLM5.3')
        self.assertEqual(ai.max_tokens, 65536)

    def test_rejected_host_header_switches_to_ip(self):
        port = self._server(reject_names=True)
        with patch('socket.getaddrinfo', side_effect=self._getaddrinfo()):
            ai = LlmAnalyzer(host=f'http://myserver:{port}/v1', model='default')
        # The explicit /v1 URL skips the probe; discovery then triggers the
        # failover, and the whole client continues on the IP.
        self.assertEqual(ai.host, f'http://127.0.0.1:{port}/v1')
        self.assertEqual(ai.chat_api_url,
                         f'http://127.0.0.1:{port}/v1/chat/completions')

    def test_keep_host_env_prevents_the_switch(self):
        port = self._server(reject_names=True)
        try:
            with patch('socket.getaddrinfo', side_effect=self._getaddrinfo()), \
                    patch.dict(os.environ, {'AI_KEEP_HOST': 'yes'}):
                ai = LlmAnalyzer(host=f'http://myserver:{port}/v1', model='m')
        except Exception:
            self.skipTest('discovery failed as expected')
            return
        self.assertEqual(ai.host, f'http://myserver:{port}/v1')

    def test_chat_request_fails_over_after_host_rejection(self):
        """Without model discovery (explicit --model) the first chat POST is
        where the rejection shows up; it must be retried through the IP."""
        answer = json.dumps({"choices": [{"message": {
            "role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0) or 0))
                if not self.headers.get('Host', '').startswith('127.0.0.1'):
                    body = b'{"error":"disallowed Host header"}'
                    self.send_response(403)
                else:
                    body = answer
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        with patch('socket.getaddrinfo', side_effect=self._getaddrinfo()):
            ai = LlmAnalyzer(host=f'http://myserver:{port}/v1', model='m')
            result = ai._request(ai.chat_api_url,
                                 {"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(result, {"message": {"role": "assistant", "content": "ok"}})
        self.assertEqual(ai.host, f'http://127.0.0.1:{port}/v1')


if __name__ == '__main__':
    unittest.main()
