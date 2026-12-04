"""Read-only first worker for verifying the CHARLIE Render release PR."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import urllib.request

from modules.charlie.agent_runtime import AgentDefinition
from modules.oom_sakkie.model_budget import budgeted_urlopen


REPOSITORY = "Crewless9086/amadeus-pig-tracking-system"
PR_NUMBER = 1498
REQUIRED_FILES = {
    "modules/charlie/admin_work.py",
    "modules/charlie/private_planner.py",
    "modules/charlie/private_runtime.py",
    "modules/charlie/private_tools.py",
    "modules/agents/charlie_release_auditor.py",
    "supabase/migrations/202612040001_create_charlie_admin_work_items.sql",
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
    api = f"https://api.github.com/repos/{REPOSITORY}/pulls/{PR_NUMBER}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "CHARLIE-Release-Auditor/1.0"}
    try:
        pr = _get_json(api, headers, http_open=http_open, environ=environ)
        files = _get_json(api + "/files?per_page=100", headers, http_open=http_open, environ=environ)
    except Exception as exc:
        return {"success": False, "status": "release_audit_source_unavailable",
                "source_error_type": type(exc).__name__,
                "unresolved_questions": ["GitHub did not provide a verifiable current PR snapshot."]}
    if not isinstance(pr, dict) or not isinstance(files, list):
        return {"success": False, "status": "release_audit_response_invalid",
                "unresolved_questions": ["GitHub returned an unexpected PR response."]}
    filenames = {str(item.get("filename") or "") for item in files if isinstance(item, dict)}
    missing = sorted(REQUIRED_FILES - filenames)
    title = str(pr.get("title") or "")
    state = str(pr.get("state") or "unknown")
    body = str(pr.get("body") or "")
    says_not_delegated = "does not yet dispatch" in body.lower() or "does not execute or delegate" in body.lower()
    passed = not missing and not says_not_delegated
    answer = (
        f"PR #{PR_NUMBER} ({title}) is {state}. Live GitHub metadata shows "
        f"{len(filenames)} changed files at head {str((pr.get('head') or {}).get('sha') or '')[:12]}. "
        + ("The release-loop implementation files are present; the PR scope is consistent with delegated work tracking."
           if passed else f"The release gate is not met: {len(missing)} required implementation file(s) are missing"
           + (" and the PR description still says it does not delegate work." if says_not_delegated else "."))
    )
    return {
        "success": True, "status": "release_pr_scope_reviewed", "capability": "render_release_pr_scope",
        "direct_answer": answer,
        "facts": [{"name": "pr_state", "value": state}, {"name": "head_sha", "value": (pr.get("head") or {}).get("sha")},
                  {"name": "changed_files", "value": len(filenames)}, {"name": "required_files_missing", "value": missing},
                  {"name": "description_claims_no_delegation", "value": says_not_delegated}, {"name": "release_gate_passed", "value": passed}],
        "sources": [{"name": f"GitHub PR #{PR_NUMBER}", "url": f"https://github.com/{REPOSITORY}/pull/{PR_NUMBER}", "authority": "live repository metadata and changed-file list"}],
        "freshness": {"observed_at": datetime.now(timezone.utc).isoformat(), "mode": "live_github_api"},
        "confidence": 0.99, "unresolved_questions": [],
        "recommendations": [] if passed else ["Finish the missing implementation and update the PR description before merge."],
        "summary": answer, "release_gate_passed": passed, "write_authority": False,
    }


def _get_json(url, headers, *, http_open=None, environ=None):
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = http_open or budgeted_urlopen
    kwargs = {"timeout": 20}
    if opener is budgeted_urlopen:
        kwargs.update({"purpose": "charlie_release_audit", "environ": environ or __import__("os").environ})
    with opener(request, **kwargs) as response:
        status = int(getattr(response, "status", 200))
        if status < 200 or status >= 300:
            raise RuntimeError(f"github_http_{status}")
        return json.loads(response.read().decode("utf-8"))
