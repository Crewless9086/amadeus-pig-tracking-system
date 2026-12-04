"""Read-only first worker for verifying the CHARLIE Render release PR."""

from __future__ import annotations

from datetime import datetime, timezone
import re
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
    capabilities=("render_release_pr_scope",),
    source_contract=(f"GitHub pull request {REPOSITORY}#{PR_NUMBER}",),
    handler=lambda request: review_release_pr(request),
)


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
    diff_url = f"https://github.com/{REPOSITORY}/pull/{PR_NUMBER}.diff"
    headers = {"Accept": "text/plain", "User-Agent": "CHARLIE-Release-Auditor/1.0"}
    try:
        patch = _get_text(diff_url, headers, http_open=http_open)
    except Exception as exc:
        return {"success": False, "status": "release_audit_source_unavailable",
                "source_error_type": type(exc).__name__,
                "unresolved_questions": ["GitHub did not provide the current PR diff."]}
    filenames = set(re.findall(r"^diff --git a/(.*?) b/.*$", patch, re.M))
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
        f"The live GitHub diff for PR #{PR_NUMBER} contains {len(filenames)} changed files. "
        + ("The complete expected release-loop file set is present."
           if passed else "The release gate is not met: " + "; ".join(gap_parts) + ".")
    )
    return {
        "success": True, "status": "release_pr_scope_reviewed", "capability": "render_release_pr_scope",
        "direct_answer": answer,
        "facts": [{"name": "changed_files", "value": len(filenames)},
                  {"name": "required_files_missing", "value": missing},
                  {"name": "unexpected_files", "value": unexpected},
                  {"name": "release_gate_passed", "value": passed}],
        "sources": [{"name": f"GitHub PR #{PR_NUMBER} diff", "url": diff_url, "authority": "live changed-file patch"}],
        "freshness": {"observed_at": datetime.now(timezone.utc).isoformat(), "mode": "live_github_diff"},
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
