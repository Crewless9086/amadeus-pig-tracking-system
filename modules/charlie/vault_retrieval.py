import hashlib
import re
from pathlib import Path

from modules.charlie.core_workflow import AGENT_DOCTRINE_PATHS
from modules.charlie.source_map import implementation_source_packet


REPO_ROOT = Path(__file__).resolve().parents[2]
VAULT_ROOT = REPO_ROOT / "docs" / "09-vault-brain"
VAULT_RETRIEVAL_VERSION = "charlie_vault_retrieval_v2"
OWNER_PREFERENCE_VERSION = "charlie_owner_preferences_v1"

BASE_REQUIRED_DOCS = [
    "docs/09-vault-brain/00-governance/AGENTIC_OPERATING_MISSION_STANDARD.md",
    "docs/09-vault-brain/00-governance/CONTROL_TOWER_ASSESSMENT_AND_DISPATCH_PROTOCOL.md",
    "docs/09-vault-brain/00-governance/DOCUMENT_LIFECYCLE_AND_LEGACY_RETIREMENT_STANDARD.md",
    "docs/01-architecture/AGENTIC_FARM_RUNTIME_PROGRAMME.md",
    "docs/06-operations/CONTROL_TOWER_MISSION_REGISTER.md",
    "docs/09-vault-brain/INDEX.md",
    "docs/09-vault-brain/00-governance/SOURCE_OF_TRUTH_RULES.md",
    "docs/09-vault-brain/00-governance/UPDATE_RULES.md",
    "docs/09-vault-brain/00-governance/BRAIN_GUARD.md",
    "docs/09-vault-brain/01-identity/SYSTEM_HIERARCHY.md",
    "docs/09-vault-brain/01-identity/CHARLIE.md",
    "docs/09-vault-brain/01-identity/CHARLIE_CORE.md",
    "docs/09-vault-brain/02-agents/AGENT_REGISTRY.md",
    "docs/09-vault-brain/04-workflows/CHARLIE_MISSION_WORKFLOW.md",
    "docs/09-vault-brain/07-standards/EVIDENCE_AND_REVIEW_STANDARD.md",
    "docs/09-vault-brain/07-standards/TESTING_STANDARD.md",
    "docs/09-vault-brain/09-examples/README.md",
]

CURRENT_CONTEXT_DOCS = [
    "docs/06-operations/CONTROL_TOWER_MISSION_REGISTER.md",
    "docs/09-vault-brain/10-source-map/ACTIVE_DOCS_SOURCE_MAP.md",
]

COMMON_MANDATORY_DOCS = [
    "docs/09-vault-brain/00-governance/AGENTIC_OPERATING_MISSION_STANDARD.md",
    "docs/09-vault-brain/00-governance/CONTROL_TOWER_ASSESSMENT_AND_DISPATCH_PROTOCOL.md",
    "docs/09-vault-brain/00-governance/DOCUMENT_LIFECYCLE_AND_LEGACY_RETIREMENT_STANDARD.md",
    "docs/09-vault-brain/00-governance/BRAIN_GUARD.md",
    "docs/09-vault-brain/00-governance/SOURCE_OF_TRUTH_RULES.md",
    "docs/09-vault-brain/02-agents/AGENT_REGISTRY.md",
    "docs/01-architecture/AGENTIC_FARM_RUNTIME_PROGRAMME.md",
    "docs/06-operations/CONTROL_TOWER_FEEDBACK_HANDOVER_TEMPLATE.md",
]

MANDATORY_MISSION_PACKS = {
    "charlie_admin": [
        "docs/09-vault-brain/02-agents/owner-command/CHARLIE.md",
        "docs/09-vault-brain/02-agents/owner-command/ADMIN.md",
        "docs/09-vault-brain/07-standards/EVIDENCE_AND_REVIEW_STANDARD.md",
        "docs/09-vault-brain/07-standards/TESTING_STANDARD.md",
        "docs/09-vault-brain/07-standards/DEPLOYMENT_STANDARD.md",
    ],
    "core": [
        "docs/09-vault-brain/01-identity/CHARLIE_CORE.md",
        "docs/09-vault-brain/02-agents/owner-command/CHARLIE.md",
        "docs/09-vault-brain/04-workflows/CHARLIE_MISSION_WORKFLOW.md",
        "docs/09-vault-brain/07-standards/EVIDENCE_AND_REVIEW_STANDARD.md",
        "docs/09-vault-brain/07-standards/TESTING_STANDARD.md",
        "docs/09-vault-brain/07-standards/DEPLOYMENT_STANDARD.md",
    ],
    "oom_sakkie": [
        "docs/09-vault-brain/02-agents/farm/OOM_SAKKIE.md",
        "docs/09-vault-brain/03-business/AMADEUS_FARM.md",
        "docs/09-vault-brain/08-business-rules/FARM_RULES.md",
    ],
    "rootline": [
        "docs/09-vault-brain/02-agents/farm/ROOTLINE.md",
        "docs/09-vault-brain/04-workflows/ROOTLINE_CONTROL_ARCHITECTURE.md",
        "docs/09-vault-brain/08-business-rules/ROOTLINE_WATER_ENERGY_RULES.md",
        "docs/09-vault-brain/08-business-rules/FARM_RULES.md",
    ],
    "herdmaster": [
        "docs/09-vault-brain/02-agents/farm/HERDMASTER.md",
        "docs/09-vault-brain/04-workflows/HERDMASTER_PURPOSE_REVIEW_WORKFLOW.md",
        "docs/09-vault-brain/08-business-rules/HERDMASTER_PIG_ALLOCATION_ALERT_RULES.md",
        "docs/09-vault-brain/08-business-rules/PIG_PURPOSE_RULES.md",
        "docs/09-vault-brain/06-data/FARM_DATA_MODEL.md",
    ],
    "sam_livestock": [
        "docs/09-vault-brain/02-agents/sales/SAM.md",
        "docs/09-vault-brain/04-workflows/SAM_LIVE_STOCK_SALES_WORKFLOW.md",
        "docs/09-vault-brain/08-business-rules/LIVE_STOCK_SALES_RULES.md",
        "docs/09-vault-brain/06-data/ORDER_DATA_MODEL.md",
        "docs/09-vault-brain/07-standards/CUSTOMER_RESPONSE_STANDARD.md",
        "docs/09-vault-brain/07-standards/OUTBOUND_DELIVERY_TRUTH_STANDARD.md",
    ],
    "sam_meat": [
        "docs/09-vault-brain/02-agents/sales/SAM.md",
        "docs/09-vault-brain/04-workflows/SAM_MEAT_SALES_WORKFLOW.md",
        "docs/09-vault-brain/08-business-rules/MEAT_SALES_RULES.md",
        "docs/09-vault-brain/08-business-rules/PAYMENT_RULES.md",
        "docs/09-vault-brain/07-standards/CUSTOMER_RESPONSE_STANDARD.md",
        "docs/09-vault-brain/07-standards/OUTBOUND_DELIVERY_TRUTH_STANDARD.md",
    ],
    "beacon_campaign": [
        "docs/09-vault-brain/02-agents/marketing/BEACON.md",
        "docs/09-vault-brain/04-workflows/BEACON_CAMPAIGN_WORKFLOW.md",
        "docs/09-vault-brain/08-business-rules/MARKETING_RULES.md",
        "docs/09-vault-brain/08-business-rules/MEDIA_PRIVACY_RULES.md",
    ],
    "beacon_livestock_awareness": [
        "docs/09-vault-brain/02-agents/marketing/BEACON.md",
        "docs/09-vault-brain/04-workflows/BEACON_CAMPAIGN_WORKFLOW.md",
        "docs/09-vault-brain/04-workflows/BEACON_LIVE_STOCK_AWARENESS_WORKFLOW.md",
        "docs/09-vault-brain/08-business-rules/MARKETING_RULES.md",
        "docs/09-vault-brain/08-business-rules/MEDIA_PRIVACY_RULES.md",
    ],
    "ui": [
        "docs/09-vault-brain/07-standards/AMADEUS_FARM_UI_FACELIFT_STANDARD.md",
        "docs/09-vault-brain/07-standards/UI_DASHBOARD_STANDARD.md",
        "docs/09-vault-brain/07-standards/CHARLIE_CORE_UI_MISSION_STANDARD.md",
        "docs/09-vault-brain/07-standards/EVIDENCE_AND_REVIEW_STANDARD.md",
        "docs/09-vault-brain/07-standards/TESTING_STANDARD.md",
    ],
    "documents": [
        "docs/09-vault-brain/07-standards/OUTBOUND_DELIVERY_TRUTH_STANDARD.md",
    ],
}

INCOMPLETE_MISSION_PACKS = {
    "documents": "canonical Documents agent/workflow doctrine is not yet owner-reviewed",
}

FORBIDDEN_DOCTRINE_PREFIXES = (
    "planning/",
    "docs/99-archive/",
    "docs/05-ai/",
    "docs/08-business-modules/",
    "static/assets/agents/",
    "external_sources/",
)

FORBIDDEN_DOCTRINE_EXACT = {
    "docs/06-operations/CONTROL_TOWER_MISSION_REGISTER.md",
    "docs/06-operations/GENERAL_TERMINAL_INTAKE_CONTRACT.md",
    "docs/00-start-here/README.md",
    "docs/00-start-here/CURRENT_STATE.md",
    "docs/00-start-here/NEXT_STEPS.md",
    "docs/00-start-here/WORKFLOW.md",
    "docs/00-start-here/DEPLOYMENT_SOP.md",
    "docs/00-start-here/CHARLIE_MISSION_PROTOCOL.md",
    "docs/00-start-here/PRODUCT_VISION.md",
}

ALLOWED_OUTSIDE_VAULT_DOCTRINE = {
    "docs/01-architecture/AGENTIC_FARM_RUNTIME_PROGRAMME.md",
    "docs/06-operations/CONTROL_TOWER_FEEDBACK_HANDOVER_TEMPLATE.md",
}

TEMPLATE_REQUIRED_DOCS = {
    "software_build": [
        "docs/09-vault-brain/05-playbooks/FEATURE_BUILD.md",
        "docs/09-vault-brain/07-standards/DEPLOYMENT_STANDARD.md",
        "docs/09-vault-brain/07-standards/SECURITY_AND_SECRETS_STANDARD.md",
    ],
    "system_improvement": [
        "docs/09-vault-brain/05-playbooks/AGENT_BUILD.md",
        "docs/09-vault-brain/05-playbooks/LIVE_OPERATIONS_FIX.md",
        "docs/09-vault-brain/07-standards/DEPLOYMENT_STANDARD.md",
    ],
    "business_plan": [
        "docs/09-vault-brain/03-business/README.md",
        "docs/09-vault-brain/05-playbooks/INCOME_STREAM.md",
        "docs/09-vault-brain/08-business-rules/LEGAL_AND_POPIA_REVIEW.md",
    ],
    "content_engine": [
        "docs/09-vault-brain/03-business/BEACON_MARKETING.md",
        "docs/09-vault-brain/05-playbooks/MARKETING_CAMPAIGN.md",
        "docs/09-vault-brain/08-business-rules/MARKETING_RULES.md",
        "docs/09-vault-brain/08-business-rules/MEDIA_PRIVACY_RULES.md",
    ],
    "automation_workflow": [
        "docs/09-vault-brain/04-workflows/N8N_WORKFLOW_SUITE.md",
        "docs/09-vault-brain/05-playbooks/LIVE_OPERATIONS_FIX.md",
        "docs/09-vault-brain/07-standards/SECURITY_AND_SECRETS_STANDARD.md",
    ],
    "income_stream": [
        "docs/09-vault-brain/03-business/MEAT_SALES.md",
        "docs/09-vault-brain/03-business/LIVE_PIG_SALES.md",
        "docs/09-vault-brain/03-business/AMADEUS_PRIVATE_TRANSFERS.md",
        "docs/09-vault-brain/05-playbooks/INCOME_STREAM.md",
        "docs/09-vault-brain/05-playbooks/SAM_MEAT_HUMAN_SALES_PLAYBOOK.md",
        "docs/09-vault-brain/08-business-rules/MEAT_SALES_RULES.md",
        "docs/09-vault-brain/08-business-rules/PAYMENT_RULES.md",
    ],
}

KEYWORD_DOCS = {
    "bulk": ["docs/09-vault-brain/06-data/FARM_DATA_MODEL.md"],
    "weight": ["docs/09-vault-brain/06-data/FARM_DATA_MODEL.md", "docs/09-vault-brain/08-business-rules/FARM_RULES.md"],
    "litter": ["docs/09-vault-brain/06-data/FARM_DATA_MODEL.md", "docs/09-vault-brain/09-examples/GOLD_STANDARD_LITTER_SUMMARY_PR89.md"],
    "summary": ["docs/09-vault-brain/09-examples/GOLD_STANDARD_LITTER_SUMMARY_PR89.md"],
    "read-service": ["docs/09-vault-brain/09-examples/GOLD_STANDARD_LITTER_SUMMARY_PR89.md"],
    "pig": ["docs/09-vault-brain/06-data/FARM_DATA_MODEL.md", "docs/09-vault-brain/08-business-rules/PIG_PURPOSE_RULES.md"],
    "order": ["docs/09-vault-brain/06-data/ORDER_DATA_MODEL.md", "docs/09-vault-brain/08-business-rules/PAYMENT_RULES.md"],
    "sam": [
        "docs/09-vault-brain/02-agents/sales/SAM.md",
        "docs/09-vault-brain/02-agents/sales/SAM_MEAT_PERSONALITY.md",
        "docs/09-vault-brain/04-workflows/SAM_MEAT_SALES_WORKFLOW.md",
        "docs/09-vault-brain/05-playbooks/SAM_MEAT_HUMAN_SALES_PLAYBOOK.md",
        "docs/09-vault-brain/09-examples/SAM_MEAT_GOLD_STANDARD_REPLIES.md",
    ],
    "meat": [
        "docs/09-vault-brain/03-business/MEAT_SALES.md",
        "docs/09-vault-brain/02-agents/sales/MEAT_SALES_AGENT.md",
        "docs/09-vault-brain/02-agents/sales/SAM_MEAT_PERSONALITY.md",
        "docs/09-vault-brain/04-workflows/SAM_MEAT_SALES_WORKFLOW.md",
        "docs/09-vault-brain/05-playbooks/SAM_MEAT_HUMAN_SALES_PLAYBOOK.md",
        "docs/09-vault-brain/08-business-rules/MEAT_SALES_RULES.md",
        "docs/09-vault-brain/09-examples/SAM_MEAT_GOLD_STANDARD_REPLIES.md",
    ],
    "live": [
        "docs/09-vault-brain/03-business/LIVE_PIG_SALES.md",
        "docs/09-vault-brain/02-agents/sales/LIVE_PIG_SALES_AGENT.md",
        "docs/09-vault-brain/04-workflows/SAM_LIVE_STOCK_SALES_WORKFLOW.md",
        "docs/09-vault-brain/05-playbooks/SAM_LIVE_STOCK_HUMAN_SALES_PLAYBOOK.md",
        "docs/09-vault-brain/08-business-rules/LIVE_STOCK_SALES_RULES.md",
        "docs/09-vault-brain/09-examples/SAM_LIVE_STOCK_GOLD_STANDARD_REPLIES.md",
    ],
    "livestock": [
        "docs/09-vault-brain/03-business/LIVE_PIG_SALES.md",
        "docs/09-vault-brain/02-agents/sales/LIVE_PIG_SALES_AGENT.md",
        "docs/09-vault-brain/04-workflows/SAM_LIVE_STOCK_SALES_WORKFLOW.md",
        "docs/09-vault-brain/05-playbooks/SAM_LIVE_STOCK_HUMAN_SALES_PLAYBOOK.md",
        "docs/09-vault-brain/08-business-rules/LIVE_STOCK_SALES_RULES.md",
        "docs/09-vault-brain/09-examples/SAM_LIVE_STOCK_GOLD_STANDARD_REPLIES.md",
    ],
    "weaner": [
        "docs/09-vault-brain/03-business/LIVE_PIG_SALES.md",
        "docs/09-vault-brain/02-agents/sales/LIVE_PIG_SALES_AGENT.md",
        "docs/09-vault-brain/08-business-rules/LIVE_STOCK_SALES_RULES.md",
    ],
    "piglet": [
        "docs/09-vault-brain/03-business/LIVE_PIG_SALES.md",
        "docs/09-vault-brain/02-agents/sales/LIVE_PIG_SALES_AGENT.md",
        "docs/09-vault-brain/08-business-rules/LIVE_STOCK_SALES_RULES.md",
    ],
    "beacon": ["docs/09-vault-brain/02-agents/marketing/BEACON.md", "docs/09-vault-brain/03-business/BEACON_MARKETING.md"],
    "fred": ["docs/09-vault-brain/02-agents/transport/FRED.md", "docs/09-vault-brain/03-business/AMADEUS_PRIVATE_TRANSFERS.md"],
    "dashboard": ["docs/09-vault-brain/07-standards/UI_DASHBOARD_STANDARD.md", "docs/09-vault-brain/09-examples/GOLD_STANDARD_DASHBOARD.md"],
    "ui": ["docs/09-vault-brain/07-standards/CHARLIE_CORE_UI_MISSION_STANDARD.md", "docs/09-vault-brain/07-standards/UI_DASHBOARD_STANDARD.md"],
    "frontend": ["docs/09-vault-brain/07-standards/CHARLIE_CORE_UI_MISSION_STANDARD.md", "docs/09-vault-brain/07-standards/UI_DASHBOARD_STANDARD.md"],
    "screenshot": ["docs/09-vault-brain/07-standards/CHARLIE_CORE_UI_MISSION_STANDARD.md", "docs/09-vault-brain/07-standards/EVIDENCE_AND_REVIEW_STANDARD.md"],
    "blocked": ["docs/09-vault-brain/09-examples/GOLD_STANDARD_RECOVERY_PACKET.md"],
    "recovery": ["docs/09-vault-brain/09-examples/GOLD_STANDARD_RECOVERY_PACKET.md"],
    "artifact": ["docs/09-vault-brain/09-examples/GOLD_STANDARD_REVIEW_PACKET.md", "docs/09-vault-brain/09-examples/GOLD_STANDARD_RECOVERY_PACKET.md"],
    "supabase": ["docs/09-vault-brain/06-data/SUPABASE_CONTRACTS.md", "docs/09-vault-brain/05-playbooks/DATA_MIGRATION.md"],
    "n8n": ["docs/09-vault-brain/04-workflows/N8N_WORKFLOW_SUITE.md"],
    "telegram": ["docs/09-vault-brain/04-workflows/CHARLIE_MISSION_WORKFLOW.md"],
}

OWNER_PREFERENCES = [
    "Clean structure beats scattered documents or hidden state.",
    "Buttons and owner actions must be visible, reliable, and not overflow.",
    "CHARLIE CORE must cite and update the Vault Brain when workflow, agent, data, business, or review rules change.",
    "Do not present weak UI, missing screenshots, stale evidence, or vague review packets as ready.",
    "Keep CHARLIE distinct from CHARLIE CORE: CHARLIE is the AI command identity; CHARLIE CORE is the workflow system.",
    "Owner approval is mandatory before merge, deploy, customer sends, public posts, payments, reservations, migrations, or farm lifecycle writes.",
    "Deployed agents must continuously observe, act, verify and follow up; briefs, request answers, source, PRs, deployments and terminal canaries are not agent completion.",
    "Reduce Charl's routine relay, monitoring, investigation and approval work; never convert missing automation into recurring owner labour.",
]


def retrieve_vault_sources(mission, limit=14, excerpt_chars=900, agent="", include_full_text=False):
    mission = mission if isinstance(mission, dict) else {}
    limit = max(1, min(int(limit or 14), 30))
    agent = str(agent or "").strip().lower()
    query = _mission_query(mission)
    tokens = _tokens(query)
    template = _workflow_template(mission)
    agent_docs = _agent_required_docs(agent)
    mission_pack_keys = classify_mission_packs(mission)
    mandatory_pack_docs = _unique(
        COMMON_MANDATORY_DOCS
        + [path for key in mission_pack_keys for path in MANDATORY_MISSION_PACKS.get(key, [])]
    )
    pack_blockers = [
        {"pack": key, "reason": INCOMPLETE_MISSION_PACKS[key]}
        for key in mission_pack_keys
        if key in INCOMPLETE_MISSION_PACKS
    ]
    required = _unique(
        BASE_REQUIRED_DOCS
        + agent_docs
        + TEMPLATE_REQUIRED_DOCS.get(template, [])
        + mandatory_pack_docs
        + CURRENT_CONTEXT_DOCS
    )
    candidates = {path: {"path": path, "reasons": ["required_base_or_template"], "score": 40} for path in required}
    for path in mandatory_pack_docs:
        candidates[path]["reasons"] = ["mandatory_mission_pack"]
        candidates[path]["score"] = 120
    for path in agent_docs:
        candidates[path]["reasons"] = ["active_stage_agent_doctrine"]
        candidates[path]["score"] = max(130, candidates[path]["score"])
    authority_priority = {
        "docs/09-vault-brain/00-governance/AGENTIC_OPERATING_MISSION_STANDARD.md": 200,
        "docs/09-vault-brain/00-governance/CONTROL_TOWER_ASSESSMENT_AND_DISPATCH_PROTOCOL.md": 195,
        "docs/01-architecture/AGENTIC_FARM_RUNTIME_PROGRAMME.md": 190,
        "docs/06-operations/CONTROL_TOWER_MISSION_REGISTER.md": 185,
        "docs/09-vault-brain/00-governance/DOCUMENT_LIFECYCLE_AND_LEGACY_RETIREMENT_STANDARD.md": 180,
        "docs/09-vault-brain/INDEX.md": 175,
    }
    for path, score in authority_priority.items():
        if path in candidates:
            candidates[path]["score"] = score

    for token, paths in KEYWORD_DOCS.items():
        if token in tokens or token in query.lower():
            for path in paths:
                item = candidates.setdefault(path, {"path": path, "reasons": [], "score": 0})
                item["score"] += 30
                item["reasons"].append(f"keyword:{token}")

    for path in _vault_markdown_files():
        if path in candidates:
            continue
        text = _read_repo_text(path)
        if not _eligible_current_vault_text(path, text):
            continue
        text_tokens = _tokens(path + " " + text[:5000])
        overlap = len(tokens.intersection(text_tokens))
        if overlap:
            candidates[path] = {"path": path, "reasons": [f"token_overlap:{overlap}"], "score": min(25, overlap * 3)}

    # Limits apply only to supplementary context. Every common/mission/agent
    # requirement and current-state/routing input survives additive pack caps.
    full_text_required_docs = _unique(mandatory_pack_docs + agent_docs + CURRENT_CONTEXT_DOCS)
    pinned = set(full_text_required_docs)
    ordered = sorted(candidates.values(), key=lambda item: (-item["score"], item["path"]))
    optional_slots = max(0, limit - len(pinned))
    selected_paths = pinned | {
        item["path"] for item in [row for row in ordered if row["path"] not in pinned][:optional_slots]
    }
    ranked = [item for item in ordered if item["path"] in selected_paths]
    excerpt_limit = max(0, int(excerpt_chars or 0))
    invalid_mandatory = []
    for item in ranked:
        text = _read_repo_text(item["path"])
        available = bool(text.strip())
        if available and item["path"] in mandatory_pack_docs and not _eligible_current_vault_text(item["path"], text):
            invalid_mandatory.append(item["path"])
        if item["path"] == CURRENT_CONTEXT_DOCS[0]:
            item["source_class"] = "current_state_evidence"
        elif item["path"] == CURRENT_CONTEXT_DOCS[1]:
            item["source_class"] = "authority_routing"
        elif item["path"] in ALLOWED_OUTSIDE_VAULT_DOCTRINE:
            item["source_class"] = "controlling_exception"
        elif _is_forbidden_doctrine_source(item["path"]):
            item["source_class"] = "reference_evidence"
        else:
            item["source_class"] = "vault_doctrine"
        item["status"] = "loaded" if available else "missing"
        item["read_status"] = "complete_file_read" if available else "unavailable"
        item["full_text_required"] = item["path"] in pinned
        item["content_chars"] = len(text)
        item["content_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest() if available else ""
        item["excerpt"] = text[:excerpt_limit] if available else ""
        item["excerpt_truncated"] = available and len(item["excerpt"]) < len(text)
        item["delivery"] = "excerpt" if item["excerpt"] else "metadata_only"
        if include_full_text and item["full_text_required"] and available:
            item["full_text"] = text
            item["delivery"] = "full_text"
    missing_full_text = [item["path"] for item in ranked if item["full_text_required"] and item["status"] != "loaded"]
    return {
        "version": VAULT_RETRIEVAL_VERSION,
        "query": query,
        "agent": agent,
        "agent_doctrine_docs": agent_docs,
        "mission_pack_keys": mission_pack_keys,
        "mandatory_pack_docs": mandatory_pack_docs,
        "pack_blockers": pack_blockers,
        "workflow_template": template,
        "selected_count": len(ranked),
        "required_docs": required,
        "sources": ranked,
        "implementation_sources": implementation_source_packet(mission),
        "missing_docs": [item["path"] for item in ranked if item["status"] != "loaded"],
        "missing_mandatory_docs": [path for path in mandatory_pack_docs if path in missing_full_text],
        "invalid_mandatory_docs": invalid_mandatory,
        "full_text_required_docs": full_text_required_docs,
        "current_context_docs": list(CURRENT_CONTEXT_DOCS),
        "missing_full_text_required_docs": missing_full_text,
        "read_evidence_scope": "Complete file reads and supplied text prove content availability, not model reading or comprehension.",
        "selection_rule": "mandatory mission packs + workflow template + keyword mapping + local token overlap",
    }


def classify_mission_packs(mission):
    """Return deterministic, additive doctrine packs for the complete mission."""
    text = _mission_query(mission).lower().replace("_", " ").replace("-", " ")
    packs = []

    def has(*terms):
        return any(term in text for term in terms)

    if has("charlie core", "control tower", "mission queue", "runner", "watchdog"):
        packs.append("core")
    if has("gmail", "charlie admin", "charlie email"):
        packs.append("charlie_admin")
    if has("oom sakkie", "farm manager"):
        packs.append("oom_sakkie")
    if has("rootline", "irrigation", "borehole", "fertiliser", "water plan", "valve"):
        packs.append("rootline")
    if has("herdmaster", "herd master", "pig allocation", "purpose review", "weaning", "farrowing", "breeding", "litter care", "welfare case"):
        packs.append("herdmaster")
    if has("sam", "livestock order", "live pig", "pig order"):
        packs.append("sam_meat" if has("meat", "pork", "butcher", "carcass") else "sam_livestock")
    if has("beacon"):
        awareness = has("livestock", "piglet", "litter", "farm awareness", "facebook", "meta")
        packs.append("beacon_livestock_awareness" if awareness else "beacon_campaign")
    if has(" ui ", "user interface", "frontend", "dashboard", "facelift", "page layout", "mobile layout") or text.startswith("ui "):
        packs.append("ui")
    if has("document catalogue", "document delivery", "generate pdf", "printer job", "sales document"):
        packs.append("documents")
    return _unique(packs)


def _agent_required_docs(agent):
    docs = []
    doctrine = AGENT_DOCTRINE_PATHS.get(str(agent or "").strip().lower(), "")
    if doctrine:
        docs.append(doctrine)
    if agent in {"product_architect", "product_reviewer"}:
        docs.extend([
            "docs/09-vault-brain/07-standards/UI_DASHBOARD_STANDARD.md",
            "docs/09-vault-brain/07-standards/CHARLIE_CORE_UI_MISSION_STANDARD.md",
            "docs/09-vault-brain/09-examples/GOLD_STANDARD_DASHBOARD.md",
        ])
    if agent in {"risk_agent", "qa_red_team", "security_reviewer", "brain_guard", "council_synthesis"}:
        docs.extend([
            "docs/09-vault-brain/00-governance/BRAIN_GUARD.md",
            "docs/09-vault-brain/07-standards/SECURITY_AND_SECRETS_STANDARD.md",
        ])
    if agent in {"evidence_reviewer", "reviewer"}:
        docs.append("docs/09-vault-brain/07-standards/EVIDENCE_AND_REVIEW_STANDARD.md")
    if agent in {"business_model_agent", "business_reviewer"}:
        docs.extend([
            "docs/09-vault-brain/03-business/README.md",
            "docs/09-vault-brain/05-playbooks/INCOME_STREAM.md",
        ])
    return _unique(docs)


def owner_preference_packet():
    return {
        "version": OWNER_PREFERENCE_VERSION,
        "owner": "CHARL",
        "preferences": list(OWNER_PREFERENCES),
        "enforcement": [
            "Brain Guard blocks weak Vault usage.",
            "Reviewer must provide owner-visible evidence and action clarity.",
            "UI missions require visual review evidence before owner review.",
        ],
    }


def evaluate_vault_source_coverage(artifacts, retrieval_packet):
    artifacts = artifacts if isinstance(artifacts, dict) else {}
    retrieval_packet = retrieval_packet if isinstance(retrieval_packet, dict) else {}
    required = set(retrieval_packet.get("required_docs") if isinstance(retrieval_packet.get("required_docs"), list) else [])
    selected = {item.get("path") for item in retrieval_packet.get("sources", []) if isinstance(item, dict)}
    missing_mandatory = sorted(set(
        retrieval_packet.get("missing_mandatory_docs")
        if isinstance(retrieval_packet.get("missing_mandatory_docs"), list)
        else []
    ))
    mandatory = set(retrieval_packet.get("mandatory_pack_docs") or [])
    available = {item.get("path") for item in retrieval_packet.get("sources", [])
                 if isinstance(item, dict) and item.get("status") == "loaded"}
    missing_mandatory = sorted(set(missing_mandatory) | (mandatory - available))
    invalid_mandatory = retrieval_packet.get("invalid_mandatory_docs") or []
    pack_blockers = retrieval_packet.get("pack_blockers") if isinstance(retrieval_packet.get("pack_blockers"), list) else []
    cited = set()
    uncited_agents = []
    forbidden_doctrine_sources = set()
    for agent, artifact in artifacts.items():
        if not isinstance(artifact, dict):
            continue
        sources = set(_artifact_vault_sources(artifact))
        cited.update(sources)
        for source in _artifact_declared_vault_sources(artifact):
            if _is_forbidden_doctrine_source(source):
                forbidden_doctrine_sources.add(source)
        if not any(source.startswith("docs/09-vault-brain/") for source in sources):
            uncited_agents.append(agent)
    missing_required = sorted(required - cited)
    selected_not_cited = sorted(selected - cited)
    score = 100
    if uncited_agents:
        score -= min(40, len(uncited_agents) * 10)
    if missing_required:
        score -= min(35, len(missing_required) * 4)
    if selected_not_cited:
        score -= min(20, len(selected_not_cited) * 2)
    if missing_mandatory or invalid_mandatory or pack_blockers or forbidden_doctrine_sources:
        score = 0
    score = max(0, score)
    return {
        "version": "charlie_vault_source_coverage_v1",
        "score": score,
        "passed": (
            score >= 45
            and not uncited_agents
            and not missing_mandatory
            and not invalid_mandatory
            and not pack_blockers
            and not forbidden_doctrine_sources
            and bool(cited.intersection(selected or required))
        ),
        "cited_sources": sorted(cited),
        "uncited_agents": sorted(uncited_agents),
        "missing_required_docs": missing_required,
        "selected_not_cited": selected_not_cited,
        "missing_mandatory_docs": missing_mandatory,
        "invalid_mandatory_docs": invalid_mandatory,
        "evidence_scope": "Citation coverage and file availability only; not proof of complete model reading or comprehension.",
        "pack_blockers": pack_blockers,
        "forbidden_doctrine_sources": sorted(forbidden_doctrine_sources),
    }


def _artifact_declared_vault_sources(artifact):
    artifact = artifact if isinstance(artifact, dict) else {}
    sources = artifact.get("vault_sources_used")
    if isinstance(sources, str):
        sources = [sources]
    if not isinstance(sources, list):
        sources = []
    return [
        str(source or "").strip().replace(chr(92), "/")
        for source in sources
        if str(source or "").strip()
    ]


def _is_forbidden_doctrine_source(source):
    normalized = str(source or "").strip().replace(chr(92), "/")
    if normalized.casefold() in {path.casefold() for path in ALLOWED_OUTSIDE_VAULT_DOCTRINE}:
        return False
    lower = normalized.lower()
    name = lower.rsplit("/", 1)[-1]
    return (
        lower in {path.casefold() for path in FORBIDDEN_DOCTRINE_EXACT}
        or lower.startswith(FORBIDDEN_DOCTRINE_PREFIXES)
        or "handover" in name
        or "/09-examples/" in lower
        or name == "changelog.md"
        or "scorecard" in name
    )


def _artifact_vault_sources(artifact):
    sources = []
    for key in ("vault_sources_used", "inputs_used", "files_inspected"):
        value = artifact.get(key)
        if isinstance(value, str):
            sources.append(value)
        elif isinstance(value, list):
            sources.extend(value)
    canonical = artifact.get("canonical") if isinstance(artifact.get("canonical"), dict) else {}
    for key in ("vault_sources_used", "inputs_used", "files_inspected"):
        value = canonical.get(key)
        if isinstance(value, str):
            sources.append(value)
        elif isinstance(value, list):
            sources.extend(value)
    return [str(source or "").strip().replace("\\", "/") for source in sources if str(source or "").strip()]


def autonomy_readiness_packet(command_center=None):
    command_center = command_center if isinstance(command_center, dict) else {}
    checks = {
        "vault_retrieval": True,
        "brain_guard_runtime_gate": True,
        "owner_preferences": True,
        "tool_permissions": True,
        "model_registry": True,
        "learning_loop": bool(command_center.get("improvements")),
        "dashboard_visibility": True,
        "normalized_vault_tables": bool(((command_center.get("vault") or {}).get("health") or {}).get("success")),
        "autonomous_release": False,
        "self_approval": False,
    }
    passed = sum(1 for value in checks.values() if value)
    percent = round((passed / len(checks)) * 100)
    return {
        "version": "charlie_autonomy_readiness_v1",
        "percent": percent,
        "safe_mode": "supervised_missions_only",
        "checks": checks,
        "conclusion": "CHARLIE CORE is stronger for supervised missions, but owner approval remains mandatory for release, money, customers, public output, migrations, and lifecycle writes.",
    }


def _mission_query(mission):
    vault = mission.get("vault") if isinstance(mission.get("vault"), dict) else {}
    metadata = mission.get("metadata") if isinstance(mission.get("metadata"), dict) else {}
    pieces = [
        mission.get("mission_type", ""),
        mission.get("title", ""),
        mission.get("raw_text", ""),
        vault.get("problem_statement", ""),
        vault.get("desired_outcome", ""),
        str(metadata.get("owner_comments", "")),
    ]
    return " ".join(str(piece or "") for piece in pieces).strip()


def _workflow_template(mission):
    for source in [
        (mission.get("metadata") or {}).get("charlie_core") if isinstance(mission.get("metadata"), dict) else {},
        mission.get("vault") if isinstance(mission.get("vault"), dict) else {},
    ]:
        project_truth = source.get("project_truth") if isinstance(source, dict) and isinstance(source.get("project_truth"), dict) else {}
        template = str(project_truth.get("workflow_template") or "").strip()
        if template:
            return template
    text = _mission_query(mission).lower()
    if "income" in text or "sales" in text or "fred" in text or "sam" in text:
        return "income_stream"
    if "n8n" in text or "automation" in text:
        return "automation_workflow"
    if "marketing" in text or "beacon" in text or "content" in text:
        return "content_engine"
    if "business" in text or "strategy" in text:
        return "business_plan"
    if "workflow" in text or "runner" in text or "dashboard" in text:
        return "system_improvement"
    return "software_build"


def _vault_markdown_files():
    if not VAULT_ROOT.exists():
        return []
    paths = []
    for path in VAULT_ROOT.rglob("*.md"):
        try:
            relative = path.resolve().relative_to(REPO_ROOT)
        except ValueError:
            continue
        paths.append(str(relative).replace("\\", "/"))
    return sorted(paths)


def _eligible_current_vault_text(path, text):
    """Keep superseded evidence out of ordinary current-world retrieval."""
    normalized_path = str(path or "").replace("\\", "/").lower()
    if _is_forbidden_doctrine_source(normalized_path):
        return False
    if "/09-examples/" in normalized_path or normalized_path.endswith("/changelog.md"):
        return False
    header = str(text or "")[:1200].lower()
    stale_markers = (
        "status: historical",
        "status: superseded",
        "status: retired",
        "status: quarantined",
        "historical snapshot",
        "superseded for current operational use",
    )
    return not any(marker in header for marker in stale_markers)


def _read_repo_text(relative_path):
    path = (REPO_ROOT / str(relative_path or "").replace("\\", "/")).resolve()
    try:
        path.relative_to(REPO_ROOT)
    except ValueError:
        return ""
    if not path.exists() or not path.is_file():
        return ""
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return ""


def _tokens(value):
    return {token for token in re.findall(r"[a-z0-9_]{3,}", str(value or "").lower()) if token not in {"the", "and", "for", "with", "that", "this"}}


def _unique(items):
    result = []
    seen = set()
    for item in items:
        text = str(item or "").replace("\\", "/").strip()
        if text and text not in seen:
            result.append(text)
            seen.add(text)
    return result
