#!/usr/bin/env python3
"""Verify that BRANDING_RELEASE_TOKEN can publish Releases privately.

The token is a PAT stored in the rdgen repository secrets; it is only ever sent
in the Authorization header and never printed. The script checks, in order:

1. the token can see the private branding repository (GET /repos/{repo});
2. the token can list Releases there (GET /repos/{repo}/releases);
3. the token can create and delete a draft Release (POST /repos/{repo}/releases
   with draft=true), which is the exact "Contents: write" permission the
   production publish step needs. Draft releases are not public and do not
   create a tag; the probe draft is deleted immediately. A branch/ref probe is
   intentionally avoided because creating refs can additionally require
   "Workflows: write" for repositories containing workflow files.

Exit code 0 = ready to publish, 1 = misconfigured (with an actionable message).
Stdlib only so it runs on any ubuntu runner without setup steps.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "https://api.github.com"
USER_AGENT = "rdgen-release-token-check"


def api_request(method: str, url: str, token: str, payload: dict | None = None):
    """Return (status, lower-cased headers, body text). Never logs the token."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return (
                resp.status,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read().decode("utf-8", "replace"),
            )
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            {k.lower(): v for k, v in exc.headers.items()},
            exc.read().decode("utf-8", "replace"),
        )


def _json(body: str) -> dict:
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _message(body: str) -> str:
    return str(_json(body).get("message") or "").strip()


def _hint_headers(headers: dict) -> str:
    """Surface the permission hints GitHub returns without leaking anything."""
    parts = []
    for key in (
        "x-accepted-github-permissions",
        "x-accepted-oauth-scopes",
        "x-oauth-scopes",
        "x-ratelimit-remaining",
    ):
        value = headers.get(key)
        if value:
            parts.append(f"{key}={value}")
    return f" [{'; '.join(parts)}]" if parts else ""


def _emit(line: str, out) -> None:
    out(line)


def main(env=None, http=api_request, out=print) -> int:
    env = os.environ if env is None else env
    token = (env.get("BRANDING_RELEASE_TOKEN") or "").strip()
    repo = (env.get("BRANDING_REPOSITORY") or "").strip()
    run_hint = (env.get("GITHUB_RUN_ID") or "").strip() or str(int(time.time()))

    if not repo or "/" not in repo:
        _emit(
            "::error::BRANDING_REPOSITORY must be set to <owner>/<repo> (e.g. htcnokia/rdgen-branding).",
            out,
        )
        return 1
    if not token:
        _emit(
            "::error::Secret BRANDING_RELEASE_TOKEN is empty. Configure a fine-grained PAT "
            f"with Contents: Read and write on {repo}.",
            out,
        )
        return 1

    # 1. Repository visibility / token type
    status, headers, body = http("GET", f"{API}/repos/{repo}", token)
    is_classic = "x-oauth-scopes" in headers
    scopes = headers.get("x-oauth-scopes")
    kind = "classic PAT" if is_classic else "fine-grained PAT"
    if is_classic and scopes is not None:
        _emit(f"Token type: {kind} (x-oauth-scopes: {scopes or '<none>'})", out)
    else:
        _emit(f"Token type: {kind}", out)

    if status == 401:
        _emit(
            "::error::BRANDING_RELEASE_TOKEN was rejected with HTTP 401 "
            f"({_message(body) or 'Bad credentials'}). The PAT is invalid, expired or revoked; "
            "generate a new token and update the Secret.",
            out,
        )
        return 1
    if status == 403:
        if headers.get("x-ratelimit-remaining") == "0":
            _emit(
                "::error::GitHub API rate limit exhausted while checking BRANDING_RELEASE_TOKEN; retry later.",
                out,
            )
        else:
            _emit(
                f"::error::GET /repos/{repo} returned HTTP 403 ({_message(body)}){_hint_headers(headers)}. "
                "A fine-grained PAT must include this repository under Repository access with "
                "Contents: Read and write.",
                out,
            )
        return 1
    if status == 404:
        if is_classic:
            _emit(
                f"::error::GET /repos/{repo} returned HTTP 404. {repo} is private: the classic PAT "
                "is missing the 'repo' scope (or belongs to another account).",
                out,
            )
        else:
            _emit(
                f"::error::GET /repos/{repo} returned HTTP 404. The fine-grained PAT cannot see "
                f"{repo}: set Repository access -> Only select repositories -> {repo} "
                "(and Contents: Read and write).",
                out,
            )
        return 1
    if status != 200:
        _emit(
            f"::error::GET /repos/{repo} returned unexpected HTTP {status} "
            f"({_message(body)}){_hint_headers(headers)}.",
            out,
        )
        return 1

    repo_data = _json(body)
    default_branch = str(repo_data.get("default_branch") or "main")
    private = bool(repo_data.get("private"))
    _emit(
        f"Repository access: OK (private={private}, default_branch={default_branch})",
        out,
    )

    # 2. Release read
    status, headers, body = http(
        "GET", f"{API}/repos/{repo}/releases?per_page=1", token
    )
    if status == 401:
        _emit(
            f"::error::Listing Releases returned HTTP 401 ({_message(body) or 'Bad credentials'}).",
            out,
        )
        return 1
    if status == 403:
        _emit(
            f"::error::Listing Releases returned HTTP 403 ({_message(body)}){_hint_headers(headers)}. "
            "The PAT lacks Contents read access on this repository.",
            out,
        )
        return 1
    if status != 200:
        _emit(
            f"::error::Listing Releases returned unexpected HTTP {status} "
            f"({_message(body)}){_hint_headers(headers)}.",
            out,
        )
        return 1
    _emit("Release read access: OK", out)

    # 3. Write probe: create and delete a draft Release (needs Contents: write).
    # This mirrors the production gh release create call exactly and avoids the
    # extra Workflows permission that ref creation can demand.
    probe_tag = f"ci-token-probe-{run_hint}"
    status, headers, body = http(
        "POST",
        f"{API}/repos/{repo}/releases",
        token,
        {
            "tag_name": probe_tag,
            "name": "CI token permission probe",
            "body": "Temporary draft created by rdgen validate workflow; safe to delete.",
            "draft": True,
            "prerelease": False,
        },
    )
    if status == 401:
        _emit(
            f"::error::Draft Release probe returned HTTP 401 ({_message(body) or 'Bad credentials'}).",
            out,
        )
        return 1
    if status in (403, 404):
        if is_classic:
            fix = (
                "The classic PAT has no write access to this repository; grant the 'repo' "
                "scope (or use a fine-grained PAT with Contents: Read and write)."
            )
        else:
            fix = (
                "The fine-grained PAT can read this repository but cannot write: its "
                "Contents permission is still read-only (or no access). Edit the token at "
                "Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens: "
                "Repository permissions -> Contents -> Read and write -> Save/Update. If you "
                "regenerated the token, also update the BRANDING_RELEASE_TOKEN secret with the "
                "new token value."
            )
        _emit(
            f"::error::Creating a draft Release in {repo} was rejected with HTTP {status} "
            f"({_message(body)}){_hint_headers(headers)}. {fix}",
            out,
        )
        return 1
    if status != 201:
        _emit(
            f"::error::Draft Release probe (tag {probe_tag}) returned unexpected HTTP {status} "
            f"({_message(body)}){_hint_headers(headers)}.",
            out,
        )
        return 1

    release_id = _json(body).get("id")
    if not release_id:
        _emit("::error::Draft Release probe succeeded but returned no release id.", out)
        return 1

    # Clean up the draft Release; failure to clean is reported but not fatal.
    del_status, del_headers, del_body = http(
        "DELETE", f"{API}/repos/{repo}/releases/{release_id}", token
    )
    if del_status == 204:
        _emit(
            f"Release write access: OK (draft Release {probe_tag} created and deleted)",
            out,
        )
    else:
        _emit(
            f"::warning::Probe draft Release {probe_tag} (id {release_id}) could not be deleted "
            f"(HTTP {del_status}: {_message(del_body)}{_hint_headers(del_headers)}); "
            "delete it manually.",
            out,
        )

    _emit(
        f"BRANDING_RELEASE_TOKEN is ready: it can read and write {repo}, so the private "
        "Release publish step will succeed.",
        out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
