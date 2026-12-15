from __future__ import annotations

import unittest
from unittest import mock

import httpx

from fileever import solvers


class ExtractSitekeyTests(unittest.TestCase):
    def test_data_sitekey(self):
        html = '<div class="cf-turnstile" data-sitekey="0x4AAAAAAAgbsMNBuk2d3Qp6"></div>'
        self.assertEqual(solvers.extract_sitekey(html), "0x4AAAAAAAgbsMNBuk2d3Qp6")

    def test_js_render_call(self):
        html = "turnstile.render('#captcha', { sitekey: '0x4AAAAAAAgbsMNBuk2d3Qp6', callback: cb });"
        self.assertEqual(solvers.extract_sitekey(html), "0x4AAAAAAAgbsMNBuk2d3Qp6")

    def test_bare_token(self):
        self.assertEqual(solvers.extract_sitekey("x = '0xAAAAAAAAbbbbccccdddd';"), "0xAAAAAAAAbbbbccccdddd")

    def test_none(self):
        self.assertIsNone(solvers.extract_sitekey("<html>nothing here</html>"))
        self.assertIsNone(solvers.extract_sitekey(""))


class SolverConfigTests(unittest.TestCase):
    def tearDown(self):
        mock.patch.stopall()

    def test_not_configured(self):
        with mock.patch.dict("os.environ", {"CAPSOLVER_API_KEY": "", "TWOCAPTCHA_API_KEY": ""}):
            self.assertFalse(solvers.solver_configured())
            self.assertIsNone(solvers.get_turnstile_token("k", "https://x/"))

    def test_capsolver_configured(self):
        with mock.patch.dict("os.environ", {"CAPSOLVER_API_KEY": "k", "TWOCAPTCHA_API_KEY": ""}):
            self.assertTrue(solvers.solver_configured())

    def test_twocaptcha_configured(self):
        with mock.patch.dict("os.environ", {"CAPSOLVER_API_KEY": "", "TWOCAPTCHA_API_KEY": "k"}):
            self.assertTrue(solvers.solver_configured())


def _mocked_httpx(handler):
    """Patch httpx.Client so solvers' requests hit MockTransport."""
    real_client = httpx.Client

    def factory(**kw):
        return real_client(transport=httpx.MockTransport(handler), **kw)

    return mock.patch("httpx.Client", factory)


class CapsolverClientTests(unittest.TestCase):
    def test_solve_roundtrip(self):
        posts = []

        def handler(request):
            posts.append(str(request.url))
            if "createTask" in str(request.url):
                assert request.headers["Authorization"] == "Bearer key1"
                return httpx.Response(200, json={"taskId": "t1"})
            return httpx.Response(200, json={"status": "ready", "solution": {"token": "tok123"}})

        with mock.patch.dict("os.environ", {"CAPSOLVER_API_KEY": "key1", "TWOCAPTCHA_API_KEY": ""}):
            with _mocked_httpx(handler):
                token = solvers.get_turnstile_token("sk", "https://page/")
        self.assertEqual(token, "tok123")
        self.assertIn("createTask", posts[0])

    def test_failed_task_returns_none(self):
        def handler(request):
            if "createTask" in str(request.url):
                return httpx.Response(200, json={"taskId": "t1"})
            return httpx.Response(200, json={"status": "failed"})

        with mock.patch.dict("os.environ", {"CAPSOLVER_API_KEY": "key1", "TWOCAPTCHA_API_KEY": ""}):
            with _mocked_httpx(handler):
                with mock.patch("time.sleep"):
                    token = solvers.get_turnstile_token("sk", "https://page/")
        self.assertIsNone(token)


class TwoCaptchaClientTests(unittest.TestCase):
    def test_solve_roundtrip(self):
        def handler(request):
            url = str(request.url)
            if "in.php" in url:
                assert "method=turnstile" in url and "sitekey=sk" in url
                return httpx.Response(200, json={"status": 1, "request": "99"})
            return httpx.Response(200, json={"status": 1, "request": "tok456"})

        with mock.patch.dict("os.environ", {"CAPSOLVER_API_KEY": "", "TWOCAPTCHA_API_KEY": "key2"}):
            with _mocked_httpx(handler):
                with mock.patch("time.sleep"):
                    token = solvers.get_turnstile_token("sk", "https://page/")
        self.assertEqual(token, "tok456")


if __name__ == "__main__":
    unittest.main()
