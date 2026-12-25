#!/usr/bin/env python3
"""Local unit tests for check_release_token.py (stdlib unittest only).

Run from the repository root:

    python .github/scripts/test_check_release_token.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_release_token as checker  # noqa: E402

REPO = "htcnokia/rdgen-branding"
TOKEN = "github_pat_SUPER_SECRET_VALUE_123"
ENV = {"BRANDING_RELEASE_TOKEN": TOKEN, "BRANDING_REPOSITORY": REPO, "GITHUB_RUN_ID": "42"}


def make_http(routes):
    """routes: {(method, path_suffix): (status, headers, body)}."""
    calls = []

    def http(method, url, token, payload=None):
        calls.append((method, url, payload))
        for (m, suffix), response in routes.items():
            if method == m and url.endswith(suffix):
                return response
        raise AssertionError(f"unexpected request: {method} {url}")

    return http, calls


def base_routes():
    return {
        ("GET", f"/repos/{REPO}"): (
            200,
            {},
            '{"private": true, "default_branch": "main"}',
        ),
        ("GET", f"/repos/{REPO}/releases?per_page=1"): (200, {}, "[]"),
        ("GET", f"/repos/{REPO}/git/ref/heads/main"): (
            200,
            {},
            '{"object": {"sha": "deadbeef"}}',
        ),
        ("POST", f"/repos/{REPO}/git/refs"): (201, {}, "{}"),
        ("DELETE", f"/repos/{REPO}/git/refs/heads/ci-token-probe-42"): (204, {}, ""),
    }


class CheckReleaseTokenTest(unittest.TestCase):
    def run_check(self, routes, env=None):
        http, calls = make_http(routes)
        lines = []
        rc = checker.main(env=ENV if env is None else env, http=http, out=lines.append)
        return rc, "\n".join(lines), calls

    def test_full_access_passes_and_cleans_up(self):
        rc, out, calls = self.run_check(base_routes())
        self.assertEqual(rc, 0)
        self.assertIn("fine-grained PAT", out)
        self.assertIn("Release read access: OK", out)
        self.assertIn("temporary branch ci-token-probe-42 created and removed", out)
        self.assertIn("BRANDING_RELEASE_TOKEN is ready", out)
        self.assertNotIn(TOKEN, out)
        methods = [c[0] for c in calls]
        self.assertEqual(methods, ["GET", "GET", "GET", "POST", "DELETE"])

    def test_read_only_token_is_diagnosed(self):
        routes = base_routes()
        routes[("POST", f"/repos/{REPO}/git/refs")] = (
            403,
            {"x-accepted-github-permissions": "contents=write"},
            '{"message": "Resource not accessible by personal access token"}',
        )
        rc, out, _ = self.run_check(routes)
        self.assertEqual(rc, 1)
        self.assertIn("Contents -> Read and write", out)
        self.assertIn("contents=write", out)
        self.assertNotIn(TOKEN, out)

    def test_missing_repo_access_is_diagnosed(self):
        routes = {("GET", f"/repos/{REPO}"): (404, {}, '{"message": "Not Found"}')}
        rc, out, _ = self.run_check(routes)
        self.assertEqual(rc, 1)
        self.assertIn("Only select repositories", out)
        self.assertNotIn(TOKEN, out)

    def test_classic_token_without_repo_scope_is_diagnosed(self):
        routes = {
            ("GET", f"/repos/{REPO}"): (
                404,
                {"x-oauth-scopes": ""},
                '{"message": "Not Found"}',
            )
        }
        rc, out, _ = self.run_check(routes)
        self.assertEqual(rc, 1)
        self.assertIn("classic PAT", out)
        self.assertIn("'repo' scope", out)

    def test_invalid_token_is_diagnosed(self):
        routes = {("GET", f"/repos/{REPO}"): (401, {}, '{"message": "Bad credentials"}')}
        rc, out, _ = self.run_check(routes)
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 401", out)
        self.assertIn("invalid, expired or revoked", out)

    def test_missing_token_fails_before_any_request(self):
        routes = {}
        http, calls = make_http(routes)
        lines = []
        rc = checker.main(
            env={"BRANDING_RELEASE_TOKEN": "", "BRANDING_REPOSITORY": REPO},
            http=http,
            out=lines.append,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertIn("BRANDING_RELEASE_TOKEN is empty", "\n".join(lines))

    def test_cleanup_failure_warns_but_still_passes(self):
        routes = base_routes()
        routes[("DELETE", f"/repos/{REPO}/git/refs/heads/ci-token-probe-42")] = (
            500,
            {},
            '{"message": "boom"}',
        )
        rc, out, _ = self.run_check(routes)
        self.assertEqual(rc, 0)
        self.assertIn("::warning::", out)
        self.assertIn("delete it manually", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
