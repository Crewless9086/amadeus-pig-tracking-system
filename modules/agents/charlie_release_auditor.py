"""Read-only first worker for verifying the CHARLIE Render release PR."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import json
import hashlib
import urllib.request

from modules.charlie.agent_runtime import AgentDefinition


REPOSITORY = "Crewless9086/amadeus-pig-tracking-system"
PR_NUMBER = 1498
REQUIRED_FILES = {
    "docs/06-operations/CHARLIE_ADMIN_FIRST_RELEASE.md",
    "modules/agents/charlie_release_auditor.py",
    "modules/charlie/admin_work.py",
    "modules/charlie/agent_runtime.py",
    "modules/charlie/private_planner.py",
    "modules/charlie/private_policy.py",
    "modules/charlie/private_runtime.py",
    "modules/charlie/private_tools.py",
    "supabase/migrations/202612040001_create_charlie_admin_work_items.sql",
    "tests/test_charlie_admin_work_completion.py",
}

CHARLIE_RELEASE_AUDITOR = AgentDefinition(
    agent_id="charlie-release-auditor",
    name="CHARLIE Release Auditor",
    domain="release_readiness",
    authority_tier="read_only",
    capabilities=("render_release_pr_scope", "github_pr_scope_read"),
    source_contract=(f"GitHub pull request {REPOSITORY}#{PR_NUMBER}",
                     f"Read-only stable PR metadata and complete changed-file list in {REPOSITORY}; no release authority."),
    handler=lambda request: review_pr_metadata(request) if request.get("capability") == "github_pr_scope_read" else review_release_pr(request),
    repair_handler=lambda request, result, _gaps: result if result.get("source_rate_limited") or request.get("capability") == "github_pr_scope_read" else review_release_pr(request),
)


class _NoPrRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("github_pr_redirect_denied")


def review_pr_metadata(request, *, http_open=None):
    """One fixed-repository public metadata read, never a release gate."""
    context = request.get("known_context") if isinstance(request, dict) else None
    if (not isinstance(context, dict) or set(context) != {"repository", "pull_request_number"}
            or context["repository"] != REPOSITORY
            or type(context["pull_request_number"]) is not int
            or not 1 <= context["pull_request_number"] <= 2147483647):
        return {"success": False, "status": "pr_metadata_target_invalid"}
    number = context["pull_request_number"]
    url = f"https://api.github.com/repos/{REPOSITORY}/pulls/{number}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "CHARLIE-Readonly-PR-Audit/1.0"}
    opener = http_open or urllib.request.build_opener(_NoPrRedirect()).open
    try:
        before = json.loads(_get_text(url, headers, http_open=opener))
        files = json.loads(_get_text(url + "/files?per_page=100", headers, http_open=opener))
        after = json.loads(_get_text(url, headers, http_open=opener))
        for value in (before, after):
            if (not isinstance(value, dict) or type(value.get("number")) is not int
                    or value["number"] != number
                    or value.get("base", {}).get("repo", {}).get("full_name") != REPOSITORY
                    or not re.fullmatch(r"[0-9a-f]{40}", str(value.get("head", {}).get("sha", "")))
                    or not re.fullmatch(r"[0-9a-f]{40}", str(value.get("base", {}).get("sha", "")))
                    or type(value.get("changed_files")) is not int
                    or not 0 <= value["changed_files"] <= 100
                    or value.get("state") not in {"open", "closed"}
                    or type(value.get("merged")) is not bool):
                raise ValueError("github_pr_metadata_invalid")
        identity = lambda value: (value["number"], value["head"]["sha"], value["base"]["sha"],
                                  value["changed_files"], value["state"], value["merged"])
        if identity(before) != identity(after):
            raise ValueError("github_pr_metadata_changed")
        if (not isinstance(files, list) or len(files) != before["changed_files"]
                or any(not isinstance(row, dict) or not isinstance(row.get("filename"), str)
                       or not row["filename"] or len(row["filename"]) > 500 for row in files)):
            raise ValueError("github_pr_files_incomplete")
        names = [row["filename"] for row in files]
        if len(set(names)) != len(names):
            raise ValueError("github_pr_files_duplicate")
    except Exception as exc:
        return {"success": False, "status": "pr_metadata_source_unavailable",
                "source_error_type": type(exc).__name__}
    answer = (f"PR #{number} at {after['head']['sha'][:12]} has {len(names)} changed files. "
              "The stable metadata and complete file list were read; no release or business action was authorized.")
    return {"success": True, "status": "pr_metadata_read", "capability": "github_pr_scope_read",
        "read_completed": True, "review_target": dict(context), "direct_answer": answer, "summary": answer,
        "facts": [{"name": "changed_files", "value": len(names)},
                  {"name": "filenames", "value": sorted(names)}],
        "sources": [{"name": f"GitHub PR #{number}", "url": url,
                     "head_sha": after["head"]["sha"], "base_sha": after["base"]["sha"],
                     "file_list_sha256": hashlib.sha256(json.dumps(sorted(names)).encode()).hexdigest()}],
        "freshness": {"observed_at": datetime.now(timezone.utc).isoformat(), "mode": "live_github_revision"},
        "confidence": .99, "unresolved_questions": [], "write_authority": False,
        "business_completed": False}


def review_release_pr(request, *, http_open=None, environ=None):
    """Compare live PR metadata/files to the minimum delegated-loop gate."""
    request = request if isinstance(request, dict) else {}
    context = request.get("known_context") if isinstance(request.get("known_context"), dict) else {}
    repo = str(context.get("repository") or REPOSITORY).strip()
    try:
        number = int(context.get("pull_request_number") or PR_NUMBER)
    except (TypeError, ValueError):
        number = 0
    if repo != REPOSITORY or number != PR_NUMBER:
        return {"success": False, "status": "release_audit_scope_not_supported",
                "unresolved_questions": ["This worker is limited to the CHARLIE Render Release 1 PR."]}
    api_url = f"https://api.github.com/repos/{REPOSITORY}/pulls/{PR_NUMBER}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "CHARLIE-Release-Auditor/1.0"}
    try:
        before = json.loads(_get_text(api_url, headers, http_open=http_open))
        files = json.loads(_get_text(api_url + "/files?per_page=100", headers, http_open=http_open))
        after = json.loads(_get_text(api_url, headers, http_open=http_open))
        for metadata in (before, after):
            if (not isinstance(metadata, dict) or metadata.get("number") != PR_NUMBER
                    or metadata.get("base", {}).get("repo", {}).get("full_name", "").lower() != REPOSITORY.lower()
                    or not re.fullmatch(r"[0-9a-f]{40}", str(metadata.get("head", {}).get("sha", "")))
                    or not re.fullmatch(r"[0-9a-f]{40}", str(metadata.get("base", {}).get("sha", "")))):
                raise ValueError("github_metadata_invalid")
        identity = lambda value: (value["head"]["sha"], value["base"]["sha"], value.get("changed_files"), value.get("state"), value.get("merged"))
        if identity(before) != identity(after):
            raise ValueError("github_revision_changed_during_review")
        if (not isinstance(files, list) or not 0 < len(files) <= 100
                or before.get("changed_files") != len(files)
                or any(not isinstance(row, dict) or not isinstance(row.get("filename"), str) for row in files)):
            raise ValueError("github_files_incomplete")
        filenames = {row["filename"] for row in files}
        if len(filenames) != len(files):
            raise ValueError("github_duplicate_files")
    except Exception as exc:
        response_headers = getattr(exc, "headers", None) or {}
        rate_limited = getattr(exc, "code", None) in {403, 429} and (
            response_headers.get("X-RateLimit-Remaining") == "0" or getattr(exc, "code", None) == 429)
        reset = response_headers.get("X-RateLimit-Reset") or ""
        try:
            retry_at = datetime.fromtimestamp(int(reset), timezone.utc).isoformat() if rate_limited and reset else None
        except (ValueError, OverflowError, OSError):
            retry_at = None
        return {"success": False, "status": "release_audit_source_unavailable",
                "source_error_type": type(exc).__name__,
                "source_http_status": getattr(exc, "code", None),
                "source_rate_limited": rate_limited, "source_retry_at": retry_at,
                "unresolved_questions": ["GitHub did not provide a complete stable PR revision and file list."]}
    if not filenames:
        return {"success": False, "status": "release_audit_response_invalid",
                "unresolved_questions": ["GitHub returned no changed files for the PR."]}
    missing = sorted(REQUIRED_FILES - filenames)
    unexpected = sorted(filenames - REQUIRED_FILES)
    passed = not missing and not unexpected
    gap_parts = []
    if missing:
        gap_parts.append(f"{len(missing)} required file(s) are missing")
    if unexpected:
        gap_parts.append(f"{len(unexpected)} unexpected file(s) are present")
    answer = (
        f"PR #{PR_NUMBER} at {after['head']['sha'][:12]} contains {len(filenames)} changed files. "
        + ("The complete expected release-loop file set is present."
           if passed else "The file-scope check is not met: " + "; ".join(gap_parts) + ".")
        + " This checks file scope only; it does not authorize merge, migration or deployment."
    )
    return {
        "success": True, "status": "release_pr_scope_reviewed", "capability": "render_release_pr_scope",
        "direct_answer": answer,
        "facts": [{"name": "changed_files", "value": len(filenames)},
                  {"name": "required_files_missing", "value": missing},
                  {"name": "unexpected_files", "value": unexpected},
                  {"name": "release_gate_passed", "value": passed}],
        "sources": [{"name": f"GitHub PR #{PR_NUMBER}", "url": api_url, "authority": "stable live PR metadata and complete file list",
                     "head_sha": after["head"]["sha"], "base_sha": after["base"]["sha"],
                     "file_list_sha256": hashlib.sha256(json.dumps(sorted(filenames)).encode()).hexdigest()}],
        "freshness": {"observed_at": datetime.now(timezone.utc).isoformat(), "mode": "live_github_revision"},
        "confidence": 0.99, "unresolved_questions": [],
        "recommendations": [] if passed else ["Align the PR file set with the expected Release 1 scope before merge."],
        "summary": answer, "release_gate_passed": passed, "write_authority": False,
    }


def _get_text(url, headers, *, http_open=None):
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = http_open or urllib.request.urlopen
    with opener(request, timeout=20) as response:
        status = int(getattr(response, "status", 200))
        if status < 200 or status >= 300:
            raise RuntimeError(f"github_http_{status}")
        payload = response.read(512_001)
        if len(payload) > 512_000:
            raise RuntimeError("github_response_too_large")
        return payload.decode("utf-8")
