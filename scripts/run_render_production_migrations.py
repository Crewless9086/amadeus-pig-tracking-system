"""Closed Render production-migration rail.

This entry point intentionally accepts no migration or SQL arguments.  The
ordered allowlist below is source-reviewed, and a Render one-off job supplies
the existing service environment (including DATABASE_URL) without credential
copying.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import time
import uuid
from datetime import timezone
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from scripts import rootline_accounting_index as accounting_index
from scripts import charlie_mission_access as charlie_access
from scripts import charlie_admin_ledger_contract as charlie_ledger
from scripts import charlie_email_contract as charlie_email
from scripts import charlie_ceo_worker_contract as charlie_ceo
from scripts import oom_manager_event_index as manager_index

LOCK_KEY = 8_260_820_000_1
HEX_COMMIT = re.compile(r"^[0-9a-f]{40}$")
HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class AllowedMigration:
    migration_id: str
    filename: str
    sha256: str


# Ordered. Append-only review changes are required for every future migration.
ALLOWLIST = (
    AllowedMigration(
        migration_id="202608190002_create_beacon_protected_publication_consumer",
        filename="202608190002_create_beacon_protected_publication_consumer.sql",
        sha256="2d033bdcdf011f9dd417c5d9ae2659c334e139f7815b20a910b12b50e4df7edd",
    ),
    AllowedMigration(
        migration_id="202608200001_add_sales_financial_disposition",
        filename="202608200001_add_sales_financial_disposition.sql",
        sha256="626808c3f6d4e4ee2862cfd78bc6a3bae5f05992006559618d5fb7740db8c920",
    ),
    AllowedMigration(
        migration_id="202608200002_create_pig_welfare_case_lifecycle",
        filename="202608200002_create_pig_welfare_case_lifecycle.sql",
        sha256="f82972f872a3aa6080d9e1d9a4fc45c117a22a0c4f5e328407caefeb044ab14c",
    ),
    AllowedMigration(
        migration_id="202608220001_extend_litter_supersession_for_fact_corrections",
        filename="202608220001_extend_litter_supersession_for_fact_corrections.sql",
        sha256="fccbc84ca2c2b0cf736d079d2341fbb80b218f202df0b1b14b1582e27ef15963",
    ),
    AllowedMigration(
        migration_id="202608220002_allow_herdmaster_farrowing_protected_claims",
        filename="202608220002_allow_herdmaster_farrowing_protected_claims.sql",
        sha256="762825c57d9b6fd95a0e7197fb0cfb965f31988eabb059abc47fafbd6152ca62",
    ),
    AllowedMigration(
        migration_id="202608250001_fence_green_print_lease_device_binding",
        filename="202608250001_fence_green_print_lease_device_binding.sql",
        sha256="7607ddc4f7fb3c6cd77d638525854929545026af0e9160eb751633b29f51459b",
    ),
    AllowedMigration(
        migration_id="202608250002_adopt_green_lost_pre_attempt_claim",
        filename="202608250002_adopt_green_lost_pre_attempt_claim.sql",
        sha256="977f45d6f935d3bf7b39b6bfbe9c696c52fd88db743f8c86c5b73719ff28475e",
    ),
    AllowedMigration(
        migration_id="202608260001_allow_herdmaster_litter_actions_protected_claims",
        filename="202608260001_allow_herdmaster_litter_actions_protected_claims.sql",
        sha256="1470c98984b982597433e9ac5d9fe9b3db81f14bc335441a40d9ac69965ea6c2",
    ),
    AllowedMigration(
        migration_id="20261101150806_extend_rootline_a_irrigation_history",
        filename="20261101150806_extend_rootline_a_irrigation_history.sql",
        sha256="8feb9409fb36ad64b88ff84a1ace4b88f1d3ccc9b89f26cca2cd99cc367f2a79",
    ),
    AllowedMigration(
        migration_id="20261115090517_extend_rootline_e_irrigation_history",
        filename="20261115090517_extend_rootline_e_irrigation_history.sql",
        sha256="69b73b82009a3a769d02920f75c9d43d04de8cb7d372551442f86abf0a4ff7dd",
    ),
    AllowedMigration(
        migration_id="20261116211107_rootline_accounting_nonzero_window_index",
        filename="20261116211107_rootline_accounting_nonzero_window_index.sql",
        sha256="81384d093295b0e1d2a2f8901af9caa6c94ec38df6e7545b09c6bb8e4bcccda9",
    ),
    AllowedMigration(
        migration_id="20261120182628_rootline_ewelink_restoration_scope_index",
        filename="20261120182628_rootline_ewelink_restoration_scope_index.sql",
        sha256="213567a8ce0bf43bc32d45c3510f0255d278d7abb8ab2eb6b246769cb112d29c",
    ),
    AllowedMigration(
        migration_id="20261127181319_rootline_camp_inventory_index",
        filename="20261127181319_rootline_camp_inventory_index.sql",
        sha256="abd47b4f98abc50d9c1dbea7ba1ababb959c9612eaf9733717111b3eb150ca19",
    ),

    AllowedMigration(
        migration_id="20261128085309_rootline_auxiliary_inventory_index",
        filename="20261128085309_rootline_auxiliary_inventory_index.sql",
        sha256="145175822bc981aa01a92fff59f521aff99b40d887d156e0e8e1aca13f7951e4",
    ),
    AllowedMigration(
        migration_id="20261201194000_rootline_notification_transition_index",
        filename="20261201194000_rootline_notification_transition_index.sql",
        sha256="c2c0495038579c0d2685b90c327c9deb48a70d127292e5f55b4c307b064315f8",
    ),
    AllowedMigration(migration_id='20261203090000_rootline_borehole_inventory_index', filename='20261203090000_rootline_borehole_inventory_index.sql', sha256='7cfb252ebb31c1648187021b5972d0353b9f540a627513f7699e756c4edd2eb4'),
    AllowedMigration(migration_id='20261203155813_rootline_parent_history_index', filename='20261203155813_rootline_parent_history_index.sql', sha256='4f85688ee40d99a14cc09620c1101cc73a6f612ff54a7507bd2267d0fb10b97f'),
    AllowedMigration(migration_id='20261205073141_rootline_zone_containment_index', filename='20261205073141_rootline_zone_containment_index.sql', sha256='01b34df5afc059be8c90ac9641f3e1b8f4acd5371b8d4c0ed5f16c81fe9ef230'),
    AllowedMigration(migration_id='20261205104721_rootline_reassessment_pending_index', filename='20261205104721_rootline_reassessment_pending_index.sql', sha256='af3351c2c21beadb30c19f13cefe439345c17b23cb1a97614a36b7116a05da4e'),)


# Exact PR1500 security tail: never reorder or rebaseline the existing prefix.
ALLOWLIST += (AllowedMigration(charlie_access.MIGRATION_ID, charlie_access.FILENAME, charlie_access.SHA256),)
ALLOWLIST += (AllowedMigration(charlie_ledger.MIGRATION_ID, charlie_ledger.FILENAME, charlie_ledger.SQL_SHA256),)

# Exact initialized 21-item prefix, then one additive ROOTLINE lookup index.
ALLOWLIST += (AllowedMigration(accounting_index.ESKOM_MIGRATION_ID,
    accounting_index.ESKOM_MIGRATION_ID + '.sql',
    '492174883aa5bf24cea8faee2db9f406c177104402591353a522c88ecf45be7b'),)

# Root23 appends only this delivered-report index to the exact applied22.
ALLOWLIST += (AllowedMigration(accounting_index.DELIVERED_MIGRATION_ID,
    accounting_index.DELIVERED_MIGRATION_ID + '.sql',
    'b5ea96a50b88638919e4ab5451b77d774e902f5d5477852a2b6092dad1e7cff6'),)

# Root24 appends only the exact outer notification candidate index to applied23.
ALLOWLIST += (AllowedMigration(accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID,
    accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID + '.sql',
    'e01eca5f80c333a747ccca61a500e43ce3b9fcbdf694de649d5e158de74484a4'),)

# Append the original Gmail SQL only after the complete, receipted ROOT24 prefix.
ALLOWLIST += (AllowedMigration(charlie_email.MIGRATION_ID, charlie_email.FILENAME,
    charlie_email.SQL_SHA256),)

# One exact CEO26 tail; the immutable receipted25 prefix is never reordered.
ALLOWLIST += (AllowedMigration(charlie_ceo.MIGRATION_ID, charlie_ceo.FILENAME,
    charlie_ceo.SQL_SHA256),)

# Manager27 extends only the exact, genuinely verified 26-item prefix.
ALLOWLIST += (AllowedMigration(manager_index.MIGRATION_ID, manager_index.FILENAME,
    manager_index.SQL_SHA256),)

# One recorded external migration changed an object already covered by prefix 8.
# This is a closed transition, not an alternate baseline or a generic drift waiver.
# The original checkpoint and historical migration execution remain immutable.
@dataclass(frozen=True)
class PurposeCatalogTransition:
    checkpoint_id: str
    checkpoint_source_commit: str
    service_id: str
    allowlist_sha256: str
    old_catalog_sha256: str
    current_catalog_sha256: str


PURPOSE_CATALOG_TRANSITION = PurposeCatalogTransition(
    checkpoint_id="9b1a7ddd-8408-4fef-ab6e-d7def6c3c5d3",
    checkpoint_source_commit="88e3d53e365685abc97ffc70c33800259fb29672",
    service_id="srv-d6sijjkhg0os73f7regg",
    allowlist_sha256="474f552bbe4613a9db4bc7b383bbd18a3c3aef7611c7750aead8bb8d91e2e468",
    old_catalog_sha256="39a895c03838629de5dbf860a9083a1d10c90d1391c1f5d533ec122115f4d882",
    current_catalog_sha256="fb4f9a3afa1776f5332e1fe2b9196faa0d5ac47c9d73ee7b8bbb067f338ce2cf",
)
PURPOSE_MIGRATION = AllowedMigration(
    migration_id="20261004232451_allow_herdmaster_purpose_protected_claims",
    filename="20261004232451_allow_herdmaster_purpose_protected_claims.sql",
    sha256="4178ab412b19ee991dc445ea24ccfcfc467dc76d8b56170f5b86afcb61752faf",
)
PURPOSE_TRANSITION_ID = "recorded_herdmaster_purpose_16_to_18_v1"
PURPOSE_CONSTRAINT_IDENTITY = (
    "app_private", "oom_protected_action_claims",
    "oom_protected_action_claims_action_kind_check",
)
PURPOSE_OLD_CONSTRAINT_DEFINITION = "CHECK ((action_kind = ANY (ARRAY['mortality'::text, 'grouped_weights'::text, 'herdmaster_breeding_grouped'::text, 'herdmaster_record_farrowing_litter'::text, 'herdmaster_record_litter_first_treatment'::text, 'herdmaster_record_litter_piglet_deaths'::text, 'rootline_irrigation_segment'::text, 'sam_sale_payment'::text, 'beacon_private_album_finish'::text, 'beacon_media_review'::text, 'rootline_fertilizer_mixer_commissioning'::text, 'rootline_fertilizer_mixer_presence_refresh'::text, 'rootline_delegated_family'::text, 'beacon_campaign_review'::text, 'documents_green_print'::text, 'documents_green_physical_acceptance'::text])))"
PURPOSE_CURRENT_CONSTRAINT_DEFINITION = "CHECK ((action_kind = ANY (ARRAY['beacon_campaign_review'::text, 'beacon_media_review'::text, 'beacon_private_album_finish'::text, 'documents_green_physical_acceptance'::text, 'documents_green_print'::text, 'grouped_weights'::text, 'herdmaster_breeding_grouped'::text, 'herdmaster_purpose_correction'::text, 'herdmaster_purpose_review'::text, 'herdmaster_record_farrowing_litter'::text, 'herdmaster_record_litter_first_treatment'::text, 'herdmaster_record_litter_piglet_deaths'::text, 'mortality'::text, 'rootline_delegated_family'::text, 'rootline_fertilizer_mixer_commissioning'::text, 'rootline_fertilizer_mixer_presence_refresh'::text, 'rootline_irrigation_segment'::text, 'sam_sale_payment'::text])))"
PURPOSE_ACTION_KINDS = ('beacon_campaign_review', 'beacon_media_review', 'beacon_private_album_finish', 'documents_green_physical_acceptance', 'documents_green_print', 'grouped_weights', 'herdmaster_breeding_grouped', 'herdmaster_purpose_correction', 'herdmaster_purpose_review', 'herdmaster_record_farrowing_litter', 'herdmaster_record_litter_first_treatment', 'herdmaster_record_litter_piglet_deaths', 'mortality', 'rootline_delegated_family', 'rootline_fertilizer_mixer_commissioning', 'rootline_fertilizer_mixer_presence_refresh', 'rootline_irrigation_segment', 'sam_sale_payment')
PURPOSE_LOCK_TIMEOUT_MS = 3000
PURPOSE_STATEMENT_TIMEOUT_MS = 30000


EXPECTED_LITTER_SUPERSESSION_REASONS = (
    "duplicate_creation_same_farrowing",
    "fact_correction",
)
PREDECESSOR_LITTER_SUPERSESSION_REASONS = (
    "duplicate_creation_same_farrowing",
)
EXPECTED_PROTECTED_ACTION_KINDS = (
    "beacon_campaign_review",
    "beacon_media_review",
    "beacon_private_album_finish",
    "documents_green_physical_acceptance",
    "documents_green_print",
    "grouped_weights",
    "herdmaster_breeding_grouped",
    "herdmaster_record_farrowing_litter",
    "herdmaster_record_litter_first_treatment",
    "herdmaster_record_litter_piglet_deaths",
    "mortality",
    "rootline_delegated_family",
    "rootline_fertilizer_mixer_commissioning",
    "rootline_fertilizer_mixer_presence_refresh",
    "rootline_irrigation_segment",
    "sam_sale_payment",
)
PREDECESSOR_PROTECTED_ACTION_KINDS = tuple(
    value
    for value in EXPECTED_PROTECTED_ACTION_KINDS
    if value not in {"herdmaster_record_litter_first_treatment",
                     "herdmaster_record_litter_piglet_deaths"}
)
FARROWING_PREDECESSOR_ACTION_KINDS = tuple(
    value for value in PREDECESSOR_PROTECTED_ACTION_KINDS
    if value != "herdmaster_record_farrowing_litter"
)
EXPECTED_MIGRATION_LOG_DESCRIPTIONS = {
    manager_index.MIGRATION_ID: manager_index.DESCRIPTION,
    charlie_access.MIGRATION_ID: charlie_access.DESCRIPTION,
    charlie_ledger.MIGRATION_ID: charlie_ledger.DESCRIPTION,
    charlie_email.MIGRATION_ID: charlie_email.DESCRIPTION,
    charlie_ceo.MIGRATION_ID: charlie_ceo.DESCRIPTION,
    accounting_index.MIGRATION_ID: accounting_index.DESCRIPTION,
    accounting_index.RESTORATION_MIGRATION_ID: accounting_index.RESTORATION_DESCRIPTION,
    accounting_index.CAMP_MIGRATION_ID: accounting_index.CAMP_DESCRIPTION,
    accounting_index.AUXILIARY_MIGRATION_ID: accounting_index.AUXILIARY_DESCRIPTION,
    accounting_index.NOTIFICATION_MIGRATION_ID: accounting_index.NOTIFICATION_DESCRIPTION,
    accounting_index.BOREHOLE_MIGRATION_ID: accounting_index.BOREHOLE_DESCRIPTION,
    accounting_index.PARENT_HISTORY_MIGRATION_ID: accounting_index.PARENT_HISTORY_DESCRIPTION,
    accounting_index.CONTAINMENT_MIGRATION_ID: accounting_index.CONTAINMENT_DESCRIPTION,
    accounting_index.REASSESSMENT_MIGRATION_ID: accounting_index.REASSESSMENT_DESCRIPTION,
    accounting_index.ESKOM_MIGRATION_ID: accounting_index.ESKOM_DESCRIPTION,
    accounting_index.DELIVERED_MIGRATION_ID: accounting_index.DELIVERED_DESCRIPTION,
    accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID: accounting_index.NOTIFICATION_CANDIDATE_DESCRIPTION,
    PURPOSE_MIGRATION.migration_id: (
        "Admit exact-preview HERDMASTER purpose review and correction claims; "
        "no farm facts or delegated permissions are changed."
    ),
    "20261115090517_extend_rootline_e_irrigation_history": (
        "Extend existing typed append-only irrigation history to separately "
        "governed E; preserve history, no water credit or activation."
    ),
    "20261101150806_extend_rootline_a_irrigation_history": (
        "Extend existing typed append-only irrigation history to independently "
        "governed A; no water credit or activation."
    ),
    "202608260001_allow_herdmaster_litter_actions_protected_claims": (
        "Admit exact-preview HERDMASTER litter treatment and piglet-loss claims "
        "through the canonical protected action spine."
    ),
    "202608250002_adopt_green_lost_pre_attempt_claim": (
        "Allow one exact active and authorized expired pre-attempt GREEN claim "
        "to be adopted by a fresh local ledger"
    ),
    "202608220001_extend_litter_supersession_for_fact_corrections": (
        "Reuse append-only litter supersession rail for protected factual corrections"
    ),
    "202608220002_allow_herdmaster_farrowing_protected_claims": (
        "Admit exact-preview HERDMASTER farrowing claims through the canonical "
        "protected action spine."
    ),
}

HISTORICAL_CREATED_RELATIONS = {
    "202608190002_create_beacon_protected_publication_consumer": (
        "app_private.beacon_protected_publication_consumers",
    ),
    "202608200002_create_pig_welfare_case_lifecycle": (
        "public.pig_welfare_cases", "public.pig_welfare_case_events",
        "public.pig_welfare_case_fact_links", "public.pig_welfare_case_current",
    ),
}

# Only this reviewed historical prefix may be admitted by the separate one-time
# baseline ceremony.  Later semantic migrations must always execute normally.
BASELINE_ELIGIBLE_IDS = tuple(item.migration_id for item in ALLOWLIST[:3])
LEGACY_ADOPTION_BASELINE_IDS = (ALLOWLIST[3].migration_id,)
LEGACY_ADOPTION_RECEIPT_IDS = tuple(item.migration_id for item in ALLOWLIST[:3])
AUTHORIZED_PRIVATE_SCHEMA_ACL = (
    ("documents_api_executor", "USAGE", False),
    ("documents_green_worker_executor", "USAGE", False),
)
AUTHORIZED_MANAGED_PROTECTED_CLAIM_READ_ROLES = (
    "pg_read_all_data",
    "supabase_etl_admin",
    "supabase_read_only_user",
)

# The drift gate deliberately inventories complete catalog state for the bounded
# objects governed by this closed rail.  Adding a migration means adding only its
# object identities here; columns, constraints, indexes, defaults, functions,
# triggers, RLS and ACLs are discovered generically rather than hand-coded.
CATALOG_RELATIONS = (
    "app_private.migration_log",
    "app_private.oom_protected_action_claims",
    "app_private.beacon_protected_publication_consumers",
    "app_private.production_migration_receipts",
    "app_private.production_migration_receipt_identity_anchors",
    "app_private.production_migration_baselines",
    "app_private.production_migration_catalog_checkpoints",
    "public.sales_transactions",
    "public.pig_welfare_cases",
    "public.pig_welfare_case_events",
    "public.pig_welfare_case_fact_links",
    "public.pig_welfare_case_current",
    "public.litter_supersessions",
    "public.irrigation_events",
    accounting_index.TABLE_NAME,
)
CATALOG_FUNCTIONS = (
    "app_private.claim_document_print_job",
    "app_private.green_print_job_device_active",
    "app_private.guard_charitable_sales_evidence",
    "app_private.guard_production_migration_receipts",
    "app_private.recover_document_print_job_lease",
    "app_private.renew_document_print_job_lease",
    "public.pig_welfare_case_validate_insert",
    "public.pig_welfare_case_event_validate_insert",
    "public.pig_welfare_case_fact_link_validate_insert",
    "public.pig_welfare_case_validate_death_closure",
    "public.pig_welfare_case_block_mutation",
    "public.validate_litter_supersession",
    "public.rootline_append_typed_irrigation_event",
    "public.irrigation_events_block_update_delete",
)

ROOTLINE_A_MIGRATION_ID = "20261101150806_extend_rootline_a_irrigation_history"
ROOTLINE_E_MIGRATION_ID = "20261115090517_extend_rootline_e_irrigation_history"
ROOTLINE_HISTORY_PREDECESSOR = AllowedMigration(
    migration_id="202608050001_harden_irrigation_events_history",
    filename="202608050001_harden_irrigation_events_history.sql",
    sha256="77e581326d60daef48647dcd3364d7907593a4754985cff465330c2df05a5656",
)
# Read-only provenance for the already installed supersession trigger. This
# historical migration is never appended to ALLOWLIST or executed by this rail.
ROOTLINE_SUPERSESSION_GUARD_SOURCE = AllowedMigration(
    migration_id="202607300001_create_litter_supersession_rail",
    filename="202607300001_create_litter_supersession_rail.sql",
    sha256="1c31d0299c86e0d1afd2638b3ec857bdc7a14c123e21cd666c12820236e579f1",
)
ROOTLINE_CATALOG_RELATIONS = ("public.irrigation_events",)
ROOTLINE_CATALOG_FUNCTIONS = (
    "public.rootline_append_typed_irrigation_event",
    "public.irrigation_events_block_update_delete",
)

GREEN_DEVICE_FENCE_MIGRATION_ID = (
    "202608250001_fence_green_print_lease_device_binding"
)
GREEN_LOST_LEDGER_MIGRATION_ID = "202608250002_adopt_green_lost_pre_attempt_claim"
GREEN_DEVICE_FUNCTIONS = {
    "green_print_job_device_active": {
        "arguments": "p_job app_private.document_print_jobs",
        "language": "sql", "return_type": "boolean", "volatility": "s",
        "acl": (),
    },
    "renew_document_print_job_lease": {
        "arguments": (
            "p_job_id text, p_lease_token text, p_worker_id text, "
            "p_lease_seconds integer, p_document_version text, p_pdf_sha256 text, "
            "p_authorization_receipt_id text, p_farm_scope_id text, p_green_id text"
        ),
        "language": "plpgsql", "return_type": "app_private.document_print_jobs",
        "volatility": "v", "acl": (("documents_green_worker_executor", "EXECUTE"),),
    },
    "recover_document_print_job_lease": {
        "arguments": (
            "p_job_id text, p_worker_id text, p_lease_seconds integer, "
            "p_document_version text, p_pdf_sha256 text, p_authorization_receipt_id text, "
            "p_farm_scope_id text, p_green_id text"
        ),
        "language": "plpgsql", "return_type": "app_private.document_print_jobs",
        "volatility": "v", "acl": (("documents_green_worker_executor", "EXECUTE"),),
    },
}
GREEN_DEVICE_PREDECESSOR_FUNCTIONS = {
    name: GREEN_DEVICE_FUNCTIONS[name]
    for name in (
        "renew_document_print_job_lease",
        "recover_document_print_job_lease",
    )
}
GREEN_CLAIM_FUNCTION = {
    "claim_document_print_job": {
        "arguments": (
            "p_farm_scope_id text, p_green_id text, p_worker_id text, "
            "p_lease_seconds integer"
        ),
        "language": "plpgsql", "return_type": "app_private.document_print_jobs",
        "returns_set": True,
        "volatility": "v", "acl": (("documents_green_worker_executor", "EXECUTE"),),
    }
}


BOOTSTRAP_SQL = """
create schema if not exists app_private;
create table if not exists app_private.production_migration_receipts (
    receipt_id uuid primary key,
    migration_id text not null,
    migration_filename text not null,
    migration_sha256 text not null check (migration_sha256 ~ '^[0-9a-f]{64}$'),
    ordinal integer not null check (ordinal > 0),
    outcome text not null check (outcome in ('applied','failed')),
    source_commit text not null check (source_commit ~ '^[0-9a-f]{40}$'),
    render_service_id text not null,
    render_instance_id text not null,
    error_class text,
    applied_at timestamptz not null default clock_timestamp(),
    check ((outcome = 'applied' and error_class is null) or
           (outcome = 'failed' and error_class is not null))
);
create unique index if not exists uq_production_migration_applied
    on app_private.production_migration_receipts(migration_id)
    where outcome = 'applied';
create table if not exists app_private.production_migration_receipt_identity_anchors (
    receipt_id uuid primary key references app_private.production_migration_receipts(receipt_id),
    identity_sha256 text not null check (identity_sha256 ~ '^[0-9a-f]{64}$'),
    anchored_at timestamptz not null default clock_timestamp()
);
create table if not exists app_private.production_migration_baselines (
    baseline_id uuid primary key,
    migration_ids_json jsonb not null check (jsonb_typeof(migration_ids_json) = 'array'),
    migration_checksums_json jsonb not null check (jsonb_typeof(migration_checksums_json) = 'object'),
    source_catalog_sha256 text not null check (source_catalog_sha256 ~ '^[0-9a-f]{64}$'),
    source_catalog_json jsonb not null check (jsonb_typeof(source_catalog_json) = 'object'),
    source_commit text not null check (source_commit ~ '^[0-9a-f]{40}$'),
    render_service_id text not null,
    render_instance_id text not null,
    authorized_at timestamptz not null default clock_timestamp()
);
create unique index if not exists uq_production_migration_baseline_prefix
    on app_private.production_migration_baselines(migration_ids_json);
create table if not exists app_private.production_migration_catalog_checkpoints (
    checkpoint_id uuid primary key,
    allowlist_json jsonb not null check (jsonb_typeof(allowlist_json) = 'array'),
    allowlist_sha256 text not null check (allowlist_sha256 ~ '^[0-9a-f]{64}$'),
    catalog_sha256 text not null check (catalog_sha256 ~ '^[0-9a-f]{64}$'),
    catalog_json jsonb not null check (jsonb_typeof(catalog_json) = 'object'),
    source_commit text not null check (source_commit ~ '^[0-9a-f]{40}$'),
    render_service_id text not null,
    render_instance_id text not null,
    created_at timestamptz not null default clock_timestamp()
);
create unique index if not exists uq_production_migration_catalog_allowlist
    on app_private.production_migration_catalog_checkpoints(allowlist_sha256);
create or replace function app_private.guard_production_migration_receipts()
returns trigger language plpgsql as $$
begin
    raise exception 'production migration receipts are append-only';
end;
$$;
drop trigger if exists trg_guard_production_migration_receipts
    on app_private.production_migration_receipts;
create trigger trg_guard_production_migration_receipts
before update or delete on app_private.production_migration_receipts
for each row execute function app_private.guard_production_migration_receipts();
drop trigger if exists trg_guard_production_migration_receipt_identity_anchors
    on app_private.production_migration_receipt_identity_anchors;
create trigger trg_guard_production_migration_receipt_identity_anchors
before update or delete on app_private.production_migration_receipt_identity_anchors
for each row execute function app_private.guard_production_migration_receipts();
drop trigger if exists trg_guard_production_migration_baselines
    on app_private.production_migration_baselines;
create trigger trg_guard_production_migration_baselines
before update or delete on app_private.production_migration_baselines
for each row execute function app_private.guard_production_migration_receipts();
drop trigger if exists trg_guard_production_migration_catalog_checkpoints
    on app_private.production_migration_catalog_checkpoints;
create trigger trg_guard_production_migration_catalog_checkpoints
before update or delete on app_private.production_migration_catalog_checkpoints
for each row execute function app_private.guard_production_migration_receipts();
"""


def _metadata(environ: dict[str, str]) -> tuple[str, str, str]:
    if environ.get("RENDER") != "true":
        raise RuntimeError("render_runtime_required")
    commit = environ.get("RENDER_GIT_COMMIT", "").strip().lower()
    service_id = environ.get("RENDER_SERVICE_ID", "").strip()
    instance_id = environ.get("RENDER_INSTANCE_ID", "").strip()
    if not HEX_COMMIT.fullmatch(commit):
        raise RuntimeError("exact_render_source_commit_required")
    expected_commit = environ.get("RENDER_MIGRATION_EXPECTED_COMMIT", "").strip().lower()
    if not HEX_COMMIT.fullmatch(expected_commit) or expected_commit != commit:
        raise RuntimeError("render_source_deploy_binding_mismatch")
    if not service_id.startswith(("srv-", "crn-")) or not instance_id:
        raise RuntimeError("exact_render_runtime_identity_required")
    return commit, service_id, instance_id


def _load_sql(item: AllowedMigration) -> str:
    path = (REPO_ROOT / "supabase" / "migrations" / item.filename).resolve()
    expected_parent = (REPO_ROOT / "supabase" / "migrations").resolve()
    if path.parent != expected_parent or path.name != item.filename:
        raise RuntimeError("allowlisted_migration_path_invalid")
    # Git's canonical blob uses LF. Normalize checkout newline materialization
    # before binding so Windows review and Render/Linux execute identical SQL.
    sql = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    if hashlib.sha256(sql.encode("utf-8")).hexdigest() != item.sha256:
        raise RuntimeError(f"allowlisted_migration_checksum_mismatch:{item.migration_id}")
    return sql


def _allowlist_payload(items=None) -> list[dict[str, str]]:
    selected = ALLOWLIST if items is None else items
    return [
        {
            "migration_id": item.migration_id,
            "filename": item.filename,
            "sha256": item.sha256,
        }
        for item in selected
    ]


def _rootline_catalog_scope(items=None) -> tuple[list[str], list[str]]:
    """New objects enter catalog custody only with their exact migration identity."""
    selected = ALLOWLIST if items is None else items
    has_a = any(item.migration_id == ROOTLINE_A_MIGRATION_ID for item in selected)
    has_accounting = any(item.migration_id == accounting_index.MIGRATION_ID for item in selected)
    return (
        [name for name in CATALOG_RELATIONS
         if (has_a or name not in ROOTLINE_CATALOG_RELATIONS)
         and (has_accounting or name != accounting_index.TABLE_NAME)]
        + (list(charlie_access.RELATIONS) if any(item.migration_id == charlie_access.MIGRATION_ID for item in selected) else [])
        + (list(charlie_ledger.RELATIONS) if any(item.migration_id == charlie_ledger.MIGRATION_ID for item in selected) else [])
        + (list(charlie_email.RELATIONS) if any(item.migration_id == charlie_email.MIGRATION_ID for item in selected) else [])
        + (list(charlie_ceo.RELATIONS) if any(item.migration_id == charlie_ceo.MIGRATION_ID for item in selected) else [])
        + ([manager_index.TABLE_NAME] if any(item.migration_id == manager_index.MIGRATION_ID for item in selected) else []),
        [name for name in CATALOG_FUNCTIONS
         if has_a or name not in ROOTLINE_CATALOG_FUNCTIONS]
        + ([manager_index.FUNCTION_NAME] if any(item.migration_id == manager_index.MIGRATION_ID for item in selected) else []),
    )


def _json_sha256(value) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
    ).hexdigest()


def _verify_private_schema(connection, *, required: bool) -> dict | None:
    row = connection.execute(
        """select pg_catalog.pg_get_userbyid(n.nspowner),current_user,n.oid
             from pg_catalog.pg_namespace n where n.nspname='app_private'"""
    ).fetchone()
    if not row:
        if required:
            raise RuntimeError("migration_private_schema_missing")
        return None
    if row[0] != row[1]:
        raise RuntimeError("migration_private_schema_owner_mismatch")
    acl = connection.execute(
        """select coalesce(r.rolname,'PUBLIC'),x.privilege_type,x.is_grantable
             from pg_catalog.pg_namespace n
             cross join lateral pg_catalog.aclexplode(
               coalesce(n.nspacl,pg_catalog.acldefault('n',n.nspowner))
             ) x
             left join pg_catalog.pg_roles r on r.oid=x.grantee
            where n.nspname='app_private' and x.grantee<>n.nspowner
            order by 1,2,3"""
    ).fetchall()
    normalized_acl = tuple(tuple(value for value in row) for row in acl)
    if any(entry not in AUTHORIZED_PRIVATE_SCHEMA_ACL for entry in normalized_acl):
        raise RuntimeError(f"migration_private_schema_acl_mismatch:{acl}")
    authorized_roles = {entry[0] for entry in normalized_acl}
    if authorized_roles:
        posture = connection.execute(
            """select rolname,rolcanlogin,rolinherit,rolsuper,rolcreatedb,rolcreaterole,
                      rolreplication,rolbypassrls
                 from pg_catalog.pg_roles where rolname=any(%s) order by 1""",
            (sorted(authorized_roles),),
        ).fetchall()
        expected = [(role, False, False, False, False, False, False, False)
                    for role in sorted(authorized_roles)]
        if posture != expected:
            raise RuntimeError(f"migration_private_schema_role_posture_mismatch:{posture}")
    return {"owner": row[0], "authorized_acl": [list(x) for x in normalized_acl],
            "unauthorized_privilege_count": 0}


def _catalog_manifest(connection, *, relations=None, functions=None) -> dict:
    """Return deterministic catalog state for this rail's bounded object set."""

    current_relations, current_functions = _rootline_catalog_scope()
    relations = list(relations if relations is not None else current_relations)
    functions = list(functions if functions is not None else current_functions)

    def rows(sql: str, params=()):
        return [list(row) for row in connection.execute(sql, params).fetchall()]

    manifest = {
        "version": "render_migration_catalog_manifest_v5",
        "scope": {
            "relations": relations,
            "functions": functions,
            "schemas": ["app_private"],
        },
        "schemas": rows(
            """select n.nspname,pg_catalog.pg_get_userbyid(n.nspowner)
                 from pg_catalog.pg_namespace n
                where n.nspname='app_private' order by 1"""
        ),
        "schema_acl": rows(
            """select n.nspname,coalesce(r.rolname,'PUBLIC'),x.privilege_type,x.is_grantable
                 from pg_catalog.pg_namespace n
                 cross join lateral pg_catalog.aclexplode(
                   coalesce(n.nspacl,pg_catalog.acldefault('n',n.nspowner))
                 ) x
                 left join pg_catalog.pg_roles r on r.oid=x.grantee
                where n.nspname='app_private' order by 1,2,3,4"""
        ),
        "relations": rows(
            """select n.nspname,c.relname,c.relkind,
                      pg_catalog.pg_get_userbyid(c.relowner),c.relpersistence,
                      c.relrowsecurity,c.relforcerowsecurity,c.relreplident,
                      c.relhasrules,
                      coalesce(array_to_string(c.reloptions,E'\n'),'')
                 from pg_catalog.pg_class c
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                where (n.nspname||'.'||c.relname)=any(%s)
                order by 1,2""",
            (relations,),
        ),
        "relation_acl": rows(
            """select n.nspname,c.relname,coalesce(r.rolname,'PUBLIC'),
                      x.privilege_type,x.is_grantable
                 from pg_catalog.pg_class c
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                 cross join lateral pg_catalog.aclexplode(
                   coalesce(c.relacl,pg_catalog.acldefault('r',c.relowner))
                 ) x
                 left join pg_catalog.pg_roles r on r.oid=x.grantee
                where (n.nspname||'.'||c.relname)=any(%s)
                order by 1,2,3,4,5""",
            (relations,),
        ),
        "columns": rows(
            """select n.nspname,c.relname,a.attnum,a.attname,
                      pg_catalog.format_type(a.atttypid,a.atttypmod),a.attnotnull,
                      a.attidentity,a.attgenerated,
                      coalesce(pg_catalog.pg_get_expr(d.adbin,d.adrelid),'')
                 from pg_catalog.pg_class c
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                 join pg_catalog.pg_attribute a on a.attrelid=c.oid
                    and a.attnum>0 and not a.attisdropped
                 left join pg_catalog.pg_attrdef d
                    on d.adrelid=c.oid and d.adnum=a.attnum
                where (n.nspname||'.'||c.relname)=any(%s)
                order by 1,2,3""",
            (relations,),
        ),
        "column_acl": rows(
            """select n.nspname,c.relname,a.attname,
                      coalesce(r.rolname,'PUBLIC'),x.privilege_type,x.is_grantable
                 from pg_catalog.pg_class c
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                 join pg_catalog.pg_attribute a on a.attrelid=c.oid
                    and a.attnum>0 and not a.attisdropped
                 cross join lateral pg_catalog.aclexplode(a.attacl) x
                 left join pg_catalog.pg_roles r on r.oid=x.grantee
                where (n.nspname||'.'||c.relname)=any(%s)
                order by 1,2,3,4,5,6""",
            (relations,),
        ),
        "constraints": rows(
            """select n.nspname,c.relname,k.conname,k.contype,k.condeferrable,
                      k.condeferred,k.convalidated,
                      pg_catalog.pg_get_constraintdef(k.oid,false)
                 from pg_catalog.pg_constraint k
                 join pg_catalog.pg_class c on c.oid=k.conrelid
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                where (n.nspname||'.'||c.relname)=any(%s)
                order by 1,2,3""",
            (relations,),
        ),
        "foreign_keys": rows(
            """select kn.nspname,k.conname,
                      sn.nspname,src.relname,tn.nspname,tgt.relname,
                      k.condeferrable,k.condeferred,k.convalidated,
                      k.confmatchtype,k.confupdtype,k.confdeltype,
                      pg_catalog.pg_get_constraintdef(k.oid,false)
                 from pg_catalog.pg_constraint k
                 join pg_catalog.pg_class src on src.oid=k.conrelid
                 join pg_catalog.pg_namespace sn on sn.oid=src.relnamespace
                 join pg_catalog.pg_class tgt on tgt.oid=k.confrelid
                 join pg_catalog.pg_namespace tn on tn.oid=tgt.relnamespace
                 join pg_catalog.pg_namespace kn on kn.oid=k.connamespace
                where k.contype='f'
                  and ((sn.nspname||'.'||src.relname)=any(%s)
                    or (tn.nspname||'.'||tgt.relname)=any(%s))
                order by 1,2,3,4,5,6""",
            (relations, relations),
        ),
        "indexes": rows(
            """select n.nspname,c.relname,i.relname,x.indisunique,x.indisprimary,
                      x.indisvalid,x.indisready,
                      pg_catalog.pg_get_indexdef(i.oid)
                 from pg_catalog.pg_index x
                 join pg_catalog.pg_class c on c.oid=x.indrelid
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                 join pg_catalog.pg_class i on i.oid=x.indexrelid
                where (n.nspname||'.'||c.relname)=any(%s)
                order by 1,2,3""",
            (relations,),
        ),
        "triggers": rows(
            """select n.nspname,c.relname,t.tgname,t.tgenabled,t.tgtype,
                      pg_catalog.pg_get_triggerdef(t.oid,false),
                      fn.nspname||'.'||p.proname,
                      pg_catalog.pg_get_function_identity_arguments(p.oid),
                      pg_catalog.pg_get_userbyid(p.proowner)
                 from pg_catalog.pg_trigger t
                 join pg_catalog.pg_class c on c.oid=t.tgrelid
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                 join pg_catalog.pg_proc p on p.oid=t.tgfoid
                 join pg_catalog.pg_namespace fn on fn.oid=p.pronamespace
                where (n.nspname||'.'||c.relname)=any(%s) and not t.tgisinternal
                order by 1,2,3""",
            (relations,),
        ),
        "internal_triggers": rows(
            """with selected_foreign_keys as (
                 select k.oid
                   from pg_catalog.pg_constraint k
                   join pg_catalog.pg_class src on src.oid=k.conrelid
                   join pg_catalog.pg_namespace sn on sn.oid=src.relnamespace
                   join pg_catalog.pg_class tgt on tgt.oid=k.confrelid
                   join pg_catalog.pg_namespace tn on tn.oid=tgt.relnamespace
                  where k.contype='f'
                    and ((sn.nspname||'.'||src.relname)=any(%s)
                      or (tn.nspname||'.'||tgt.relname)=any(%s))
               )
               select n.nspname,c.relname,t.tgname,t.tgenabled,t.tgtype,
                      pg_catalog.pg_get_triggerdef(t.oid,false),
                      coalesce(kn.nspname,''),coalesce(k.conname,''),
                      coalesce(k.contype,' '),coalesce(k.condeferrable,false),
                      coalesce(k.condeferred,false),coalesce(k.convalidated,false),
                      coalesce(sn.nspname,''),coalesce(src.relname,''),
                      coalesce(tn.nspname,''),coalesce(tgt.relname,''),
                      fn.nspname,p.proname,
                      pg_catalog.pg_get_function_identity_arguments(p.oid),
                      pg_catalog.pg_get_userbyid(p.proowner)
                 from pg_catalog.pg_trigger t
                 join pg_catalog.pg_class c on c.oid=t.tgrelid
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                 join pg_catalog.pg_proc p on p.oid=t.tgfoid
                 join pg_catalog.pg_namespace fn on fn.oid=p.pronamespace
                 left join pg_catalog.pg_constraint k on k.oid=t.tgconstraint
                 left join pg_catalog.pg_namespace kn on kn.oid=k.connamespace
                 left join pg_catalog.pg_class src on src.oid=k.conrelid
                 left join pg_catalog.pg_namespace sn on sn.oid=src.relnamespace
                 left join pg_catalog.pg_class tgt on tgt.oid=k.confrelid
                 left join pg_catalog.pg_namespace tn on tn.oid=tgt.relnamespace
                where t.tgisinternal
                  and ((n.nspname||'.'||c.relname)=any(%s)
                    or t.tgconstraint in (select oid from selected_foreign_keys))
                order by 1,2,3""",
            (relations, relations, relations),
        ),
        "rules": rows(
            """select n.nspname,c.relname,r.rulename,r.ev_enabled,
                      r.ev_type,r.is_instead,
                      pg_catalog.regexp_replace(
                        pg_catalog.pg_get_ruledef(r.oid,false),
                        '[[:space:]]+',' ','g'
                      )
                 from pg_catalog.pg_rewrite r
                 join pg_catalog.pg_class c on c.oid=r.ev_class
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                where (n.nspname||'.'||c.relname)=any(%s)
                order by 1,2,3""",
            (relations,),
        ),
        "views": rows(
            """select n.nspname,c.relname,c.relkind,
                      pg_catalog.regexp_replace(
                        pg_catalog.pg_get_viewdef(c.oid,false),
                        '[[:space:]]+',' ','g'
                      ),
                      coalesce(array_to_string(c.reloptions,E'\n'),'')
                 from pg_catalog.pg_class c
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                where (n.nspname||'.'||c.relname)=any(%s)
                  and c.relkind in ('v','m')
                order by 1,2""",
            (relations,),
        ),
        "functions": rows(
            """select n.nspname,p.proname,
                      pg_catalog.pg_get_function_identity_arguments(p.oid),
                      pg_catalog.pg_get_userbyid(p.proowner),l.lanname,
                      pg_catalog.format_type(p.prorettype,null),p.prosecdef,
                      p.proleakproof,p.provolatile,p.proparallel,
                      coalesce(array_to_string(p.proconfig,E'\\n'),''),
                      pg_catalog.pg_get_functiondef(p.oid)
                 from pg_catalog.pg_proc p
                 join pg_catalog.pg_namespace n on n.oid=p.pronamespace
                 join pg_catalog.pg_language l on l.oid=p.prolang
                where (n.nspname||'.'||p.proname)=any(%s)
                order by 1,2,3""",
            (functions,),
        ),
        "function_acl": rows(
            """select n.nspname,p.proname,
                      pg_catalog.pg_get_function_identity_arguments(p.oid),
                      coalesce(r.rolname,'PUBLIC'),x.privilege_type,x.is_grantable
                 from pg_catalog.pg_proc p
                 join pg_catalog.pg_namespace n on n.oid=p.pronamespace
                 cross join lateral pg_catalog.aclexplode(
                   coalesce(p.proacl,pg_catalog.acldefault('f',p.proowner))
                 ) x
                 left join pg_catalog.pg_roles r on r.oid=x.grantee
                where (n.nspname||'.'||p.proname)=any(%s)
                order by 1,2,3,4,5,6""",
            (functions,),
        ),
        "policies": rows(
            """select schemaname,tablename,policyname,permissive,
                      coalesce(array_to_string(roles,','),''),cmd,
                      coalesce(qual,''),coalesce(with_check,'')
                 from pg_catalog.pg_policies
                where (schemaname||'.'||tablename)=any(%s)
                order by 1,2,3""",
            (relations,),
        ),
    }
    return manifest


def _catalog_snapshot(connection, *, relations=None, functions=None) -> tuple[dict, str]:
    manifest = _catalog_manifest(connection, relations=relations, functions=functions)
    if (any(item.migration_id == charlie_access.MIGRATION_ID for item in ALLOWLIST)
            and set(charlie_access.RELATIONS).issubset(manifest["scope"]["relations"])):
        manifest["charlie_security_custody_v1"] = charlie_access.security_custody(connection)
    if charlie_ledger.TABLE in manifest["scope"]["relations"]:
        manifest["charlie_admin_ledger_security_custody_v1"] = charlie_ledger.security_custody(connection)
    if set(charlie_email.RELATIONS).issubset(manifest["scope"]["relations"]):
        manifest["charlie_email_security_custody_v1"] = charlie_email.security_custody(connection)
    return manifest, _json_sha256(manifest)


def _parse_text_membership_check(definition: str, column: str) -> tuple[str, ...]:
    """Accept only PostgreSQL's positive equality/ANY rendering for a text check."""

    compact = re.sub(r"\s+", "", definition)
    escaped_column = re.escape(column)
    single = re.fullmatch(
        rf"CHECK\(\({escaped_column}='([a-z0-9_]+)'::text\)\)",
        compact,
    )
    if single:
        return (single.group(1),)
    array = re.fullmatch(
        rf"CHECK\(\({escaped_column}=ANY\(ARRAY\[(.+)\]\)\)\)",
        compact,
    )
    if not array:
        raise RuntimeError(f"migration_readback_constraint_structure_mismatch:{definition}")
    values = []
    for member in array.group(1).split(","):
        parsed = re.fullmatch(r"'([a-z0-9_]+)'::text", member)
        if not parsed:
            raise RuntimeError(
                f"migration_readback_constraint_structure_mismatch:{definition}"
            )
        values.append(parsed.group(1))
    if len(values) != len(set(values)):
        raise RuntimeError(f"migration_readback_constraint_duplicate_value:{definition}")
    return tuple(sorted(values))


def _constraint_readback(
    connection,
    schema: str,
    table: str,
    name: str,
    column: str | None = None,
) -> tuple[str, tuple[str, ...]]:
    row = connection.execute(
        """select pg_catalog.pg_get_constraintdef(c.oid)
             from pg_catalog.pg_constraint c
             join pg_catalog.pg_class t on t.oid=c.conrelid
             join pg_catalog.pg_namespace n on n.oid=t.relnamespace
            where n.nspname=%s and t.relname=%s and c.conname=%s and c.contype='c'""",
        (schema, table, name),
    ).fetchone()
    if not row or not row[0]:
        raise RuntimeError(f"migration_readback_constraint_missing:{schema}.{table}:{name}")
    definition = row[0]
    expected_column = column or {
        "litter_supersessions_reason_check": "reason",
        "oom_protected_action_claims_action_kind_check": "action_kind",
    }.get(name)
    if not expected_column:
        raise RuntimeError(f"migration_readback_constraint_column_unknown:{name}")
    values = _parse_text_membership_check(definition, expected_column)
    return definition, values


def _migration_log_description(connection, migration_id: str) -> str | None:
    row = connection.execute(
        "select description from app_private.migration_log where migration_id=%s",
        (migration_id,),
    ).fetchone()
    return str(row[0]) if row else None


def _verify_migration_log(connection, migration_id: str, *, required: bool) -> str | None:
    description = _migration_log_description(connection, migration_id)
    expected = EXPECTED_MIGRATION_LOG_DESCRIPTIONS[migration_id]
    if required and description != expected:
        raise RuntimeError(
            f"migration_readback_log_mismatch:{migration_id}:{description!r}"
        )
    if not required and description is not None:
        raise RuntimeError(
            f"migration_precondition_unexpected_log:{migration_id}:{description!r}"
        )
    return description


def _migration_function_body(filename: str) -> str:
    path = (REPO_ROOT / "supabase" / "migrations" / filename).resolve()
    expected_parent = (REPO_ROOT / "supabase" / "migrations").resolve()
    if path.parent != expected_parent or path.name != filename:
        raise RuntimeError("migration_function_source_path_invalid")
    sql = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    matches = re.findall(
        r"create\s+or\s+replace\s+function\s+public\.validate_litter_supersession\(\)"
        r"\s*returns\s+trigger\s+language\s+plpgsql\s+as\s+\$\$(.*?)\$\$;",
        sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if len(matches) != 1:
        raise RuntimeError(f"migration_function_source_mismatch:{filename}")
    return matches[0].strip()


def _function_readback(connection, expected_filename: str) -> tuple[str, str]:
    rows = connection.execute(
        """select p.prosrc,pg_catalog.pg_get_functiondef(p.oid),l.lanname,
                  pg_catalog.format_type(p.prorettype,null),p.prosecdef,
                  p.proleakproof,p.provolatile,p.proparallel,p.proconfig
             from pg_catalog.pg_proc p
             join pg_catalog.pg_namespace n on n.oid=p.pronamespace
             join pg_catalog.pg_language l on l.oid=p.prolang
            where n.nspname='public' and p.proname='validate_litter_supersession'
              and pg_catalog.pg_get_function_identity_arguments(p.oid)=''"""
    ).fetchall()
    if len(rows) != 1:
        raise RuntimeError("migration_readback_validate_litter_supersession_missing_or_ambiguous")
    body, definition, language, return_type, security_definer, leakproof, volatility, parallel, config = rows[0]
    normalized_body = str(body).replace("\r\n", "\n").replace("\r", "\n").strip()
    expected_body = _migration_function_body(expected_filename)
    if normalized_body != expected_body or (
        language,
        return_type,
        security_definer,
        leakproof,
        volatility,
        parallel,
        config,
    ) != ("plpgsql", "trigger", False, False, "v", "u", None):
        raise RuntimeError("migration_readback_validate_litter_supersession_mismatch")
    normalized_definition = str(definition).replace("\r\n", "\n").replace("\r", "\n")
    return normalized_body, normalized_definition


def _green_device_function_bodies(
    filename: str, expected_functions: dict | None = None
) -> dict[str, str]:
    path = (REPO_ROOT / "supabase" / "migrations" / filename).resolve()
    expected_parent = (REPO_ROOT / "supabase" / "migrations").resolve()
    if path.parent != expected_parent or path.name != filename:
        raise RuntimeError("migration_green_function_source_path_invalid")
    sql = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    bodies = {}
    for name in (expected_functions or GREEN_DEVICE_FUNCTIONS):
        matches = re.findall(
            rf"create\s+or\s+replace\s+function\s+app_private\.{name}\s*\(.*?\)"
            rf"\s*returns\s+.*?\s+language\s+(?:sql|plpgsql).*?\s+as\s+\$\$(.*?)\$\$;",
            sql,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if len(matches) != 1:
            raise RuntimeError(f"migration_green_function_source_mismatch:{filename}:{name}")
        bodies[name] = matches[0].strip()
    return bodies


def _verify_green_device_functions(
    connection, filename: str, expected_functions: dict | None = None
) -> dict:
    expected_functions = expected_functions or GREEN_DEVICE_FUNCTIONS
    expected_bodies = _green_device_function_bodies(filename, expected_functions)
    readback = {}
    for name, expected in expected_functions.items():
        rows = connection.execute(
            """select p.prosrc,pg_catalog.pg_get_functiondef(p.oid),
                      pg_catalog.pg_get_function_identity_arguments(p.oid),l.lanname,
                      pg_catalog.format_type(p.prorettype,null),p.proretset,p.prosecdef,
                      p.proleakproof,p.provolatile,p.proparallel,p.proconfig,
                      pg_catalog.pg_get_userbyid(p.proowner),current_user,p.oid
                 from pg_catalog.pg_proc p
                 join pg_catalog.pg_namespace n on n.oid=p.pronamespace
                 join pg_catalog.pg_language l on l.oid=p.prolang
                where n.nspname='app_private' and p.proname=%s""",
            (name,),
        ).fetchall()
        if len(rows) != 1:
            raise RuntimeError(f"migration_green_function_missing_or_ambiguous:{name}")
        (body, definition, arguments, language, return_type, returns_set, security_definer,
         leakproof, volatility, parallel, config, owner, current_role, oid) = rows[0]
        normalized_body = str(body).replace("\r\n", "\n").replace("\r", "\n").strip()
        expected_config = ["search_path=pg_catalog, app_private"]
        if (
            normalized_body != expected_bodies[name]
            or arguments != expected["arguments"]
            or (language, return_type, returns_set, security_definer, leakproof, volatility, parallel)
            != (expected["language"], expected["return_type"],
                expected.get("returns_set", False), True, False,
                expected["volatility"], "u")
            or config != expected_config
            or owner != current_role
        ):
            raise RuntimeError(f"migration_green_function_definition_mismatch:{name}")
        acl = connection.execute(
            """select coalesce(r.rolname,'PUBLIC'),x.privilege_type
                 from pg_catalog.pg_proc p
                 cross join lateral pg_catalog.aclexplode(
                   coalesce(p.proacl,pg_catalog.acldefault('f',p.proowner))) x
                 left join pg_catalog.pg_roles r on r.oid=x.grantee
                where p.oid=%s and x.grantee<>p.proowner order by 1,2""",
            (oid,),
        ).fetchall()
        if tuple(acl) != expected["acl"]:
            raise RuntimeError(f"migration_green_function_acl_mismatch:{name}:{acl}")
        readback[name] = {
            "body_sha256": hashlib.sha256(normalized_body.encode("utf-8")).hexdigest(),
            "definition_sha256": hashlib.sha256(
                str(definition).replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
            ).hexdigest(),
            "acl": [list(row) for row in acl],
        }
    return readback


def _verify_green_device_predecessor(connection) -> dict:
    readback = _verify_green_device_functions(
        connection,
        "202608210001_create_green_print_jobs.sql",
        GREEN_DEVICE_PREDECESSOR_FUNCTIONS,
    )
    target_only = connection.execute(
        "select pg_catalog.to_regprocedure(%s)",
        ("app_private.green_print_job_device_active(app_private.document_print_jobs)",),
    ).fetchone()[0]
    if target_only is not None:
        raise RuntimeError("migration_green_predecessor_has_target_function")
    return readback


def _rootline_trusted_transport(connection, *, function_oid, owner: str) -> dict:
    """Finite hosted broker profiles; no name-only privilege exemption.

    PostgreSQL 16+ exposes separate INHERIT/SET edge flags. An untested older
    broker variant fails closed; the no-broker minimal schema remains supported.
    The genuine owner/superuser administration boundary is reported separately.
    """
    roles = connection.execute(
        """select rolname,oid,rolcanlogin,rolinherit,rolsuper,rolcreatedb,rolcreaterole,
                  rolreplication,rolbypassrls
             from pg_catalog.pg_roles
            where rolname in ('authenticator','supabase_storage_admin') order by rolname"""
    ).fetchall()
    if not roles:
        return {}
    version = connection.execute("select current_setting('server_version_num')::int").fetchone()[0]
    if version < 160000:
        raise RuntimeError("migration_rootline_authenticator_server_version_unqualified")
    by_name = {row[0]: row for row in roles}
    if "authenticator" not in by_name:
        raise RuntimeError("migration_rootline_storage_authenticator_missing")
    expected_attributes = {
        "authenticator": (True, False, False, False, False, False, False),
        "supabase_storage_admin": (True, False, False, False, True, False, False),
    }
    expected_members = {
        "authenticator": ("anon", "authenticated", "service_role"),
        "supabase_storage_admin": ("authenticator",),
    }
    profiles = {}
    for name, role in by_name.items():
        prefix = "authenticator" if name == "authenticator" else "storage"
        if role[2:] != expected_attributes[name]:
            raise RuntimeError(f"migration_rootline_{prefix}_attributes_mismatch")
        members = connection.execute(
            """select authority.rolname,m.admin_option,m.inherit_option,m.set_option,
                      grantor.rolname,grantor.rolsuper
                 from pg_catalog.pg_auth_members m
                 join pg_catalog.pg_roles authority on authority.oid=m.roleid
                 join pg_catalog.pg_roles grantor on grantor.oid=m.grantor
                where m.member=%s order by authority.rolname,grantor.rolname""", (role[1],),
        ).fetchall()
        if members != [(member, False, False, True, "supabase_admin", True)
                       for member in expected_members[name]]:
            raise RuntimeError(f"migration_rootline_{prefix}_memberships_mismatch")
        authority = connection.execute(
            """select pg_catalog.has_function_privilege(%s,%s,'EXECUTE'),
                      pg_catalog.pg_has_role(%s,'service_role','MEMBER'),
                      pg_catalog.pg_has_role(%s,'service_role','USAGE'),
                      pg_catalog.pg_has_role(%s,'service_role','SET'),
                      pg_catalog.pg_has_role(%s,%s,'MEMBER'),
                      pg_catalog.pg_has_role(%s,%s,'USAGE'),
                      pg_catalog.pg_has_role(%s,%s,'SET')""",
            (role[1], function_oid, role[1], role[1], role[1],
             role[1], owner, role[1], owner, role[1], owner),
        ).fetchone()
        if authority != (False, True, False, True, False, False, False):
            raise RuntimeError(f"migration_rootline_{prefix}_effective_authority_mismatch")
        profiles[name] = {"profile": ("noinherit_postgrest_transport_v2" if name == "authenticator"
                else "noinherit_storage_transport_v1"),
            "direct_memberships": [list(row) for row in members],
            "inherited_execute": False, "service_usage": False,
            "function_owner_member_usage_set": [False, False, False]}
    return profiles


def _rootline_function_readback(connection, name: str, item: AllowedMigration) -> dict:
    """Bind the complete function and its service-only boundary, not SQL phrases."""
    sql = _load_sql(item)
    bodies = re.findall(
        rf"create\s+or\s+replace\s+function\s+public\.{re.escape(name)}\s*\(.*?\)"
        r"\s*returns\s+.*?\s+language\s+plpgsql.*?\s+as\s+\$\$(.*?)\$\$;",
        sql, flags=re.IGNORECASE | re.DOTALL,
    )
    if len(bodies) != 1:
        raise RuntimeError(f"migration_rootline_function_source_mismatch:{name}")
    rows = connection.execute(
        """select p.prosrc,pg_catalog.pg_get_functiondef(p.oid),
                  pg_catalog.pg_get_function_identity_arguments(p.oid),l.lanname,
                  pg_catalog.format_type(p.prorettype,null),p.proretset,p.prosecdef,
                  p.proleakproof,p.provolatile,p.proparallel,p.proconfig,
                  pg_catalog.pg_get_userbyid(p.proowner),current_user,p.oid,
                  p.proisstrict,p.prokind
             from pg_catalog.pg_proc p
             join pg_catalog.pg_namespace n on n.oid=p.pronamespace
             join pg_catalog.pg_language l on l.oid=p.prolang
            where n.nspname='public' and p.proname=%s""", (name,),
    ).fetchall()
    if len(rows) != 1:
        raise RuntimeError(f"migration_rootline_function_missing_or_ambiguous:{name}")
    (body, definition, arguments, language, result, returns_set, definer,
     leakproof, volatility, parallel, config, owner, current_role, oid,
     strict, kind) = rows[0]
    typed = name == "rootline_append_typed_irrigation_event"
    expected_args = (
        "p_event_id text, p_event_at timestamp with time zone, p_event_type text, "
        "p_zone_id text, p_planned_minutes numeric, p_actual_minutes numeric, p_details jsonb"
    ) if typed else ""
    expected = (expected_args, "plpgsql", "boolean" if typed else "trigger",
                False, typed, False, "v", "u",
                ["search_path=public, pg_temp"] if typed else None, False, "f")
    normalized = str(body).replace("\r\n", "\n").replace("\r", "\n").strip()
    if (normalized != bodies[0].strip() or owner != current_role
            or (arguments, language, result, returns_set, definer, leakproof,
                volatility, parallel, config, strict, kind) != expected):
        raise RuntimeError(f"migration_rootline_function_definition_mismatch:{name}")
    acl = connection.execute(
        """select coalesce(r.rolname,'PUBLIC'),x.privilege_type,x.is_grantable,
                  pg_catalog.pg_get_userbyid(x.grantor)
             from pg_catalog.pg_proc p
             cross join lateral pg_catalog.aclexplode(
               coalesce(p.proacl,pg_catalog.acldefault('f',p.proowner))) x
             left join pg_catalog.pg_roles r on r.oid=x.grantee
            where p.oid=%s and x.grantee<>p.proowner order by 1,2,3,4""", (oid,),
    ).fetchall()
    service_acl = [("service_role", "EXECUTE", False, owner)]
    if acl != service_acl and (typed or acl != []):
        raise RuntimeError(f"migration_rootline_function_acl_mismatch:{name}")
    # Historical SQL leaves an optional service grant on the trigger function.
    # Both functions still need the same effective and recursive role checks.
    transports = _rootline_trusted_transport(connection, function_oid=oid, owner=owner)
    reachable = connection.execute(
        """select r.rolname,
                  pg_catalog.has_function_privilege(r.oid,%s,'EXECUTE'),
                  pg_catalog.pg_has_role(r.oid,%s,'MEMBER'),
                  pg_catalog.pg_has_role(r.oid,'service_role','MEMBER')
             from pg_catalog.pg_roles r
            where ((not r.rolsuper and r.rolname<>%s) or r.rolname in ('anon','authenticated'))
              and (pg_catalog.pg_has_role(r.oid,%s,'MEMBER')
                or (r.rolname<>'service_role' and not (r.rolname=any(%s))
                    and (pg_catalog.has_function_privilege(r.oid,%s,'EXECUTE')
                         or pg_catalog.pg_has_role(r.oid,'service_role','MEMBER'))))
            order by r.rolname""",
        (oid, owner, owner, owner, sorted(transports), oid),
    ).fetchall()
    if reachable:
        raise RuntimeError(f"migration_rootline_function_effective_authority_mismatch:{name}:{reachable}")
    return {"body_sha256": hashlib.sha256(normalized.encode()).hexdigest(),
            "definition_sha256": hashlib.sha256(str(definition).encode()).hexdigest(),
            "acl": [list(row) for row in acl], "untrusted_execution_or_membership": [],
            "trusted_transports": transports,
            "administrative_boundary": "genuine function owner and superusers; exposed API roles never exempt"}



def _rootline_supersession_guard(connection) -> dict:
    """Read-only proof of the finite installed supersession guard profile."""
    sql = _load_sql(ROOTLINE_SUPERSESSION_GUARD_SOURCE)
    bodies = re.findall(
        r"create\s+or\s+replace\s+function\s+public\.reject_superseded_pig_fact\s*\(\s*\)"
        r"\s*returns\s+trigger\s+language\s+plpgsql\s+as\s+\$\$(.*?)\$\$;",
        sql, flags=re.IGNORECASE | re.DOTALL,
    )
    if len(bodies) != 1:
        raise RuntimeError("migration_rootline_supersession_guard_source_mismatch")
    rows = connection.execute(
        """select p.prosrc,pg_catalog.pg_get_functiondef(p.oid),
                  pg_catalog.pg_get_function_identity_arguments(p.oid),l.lanname,
                  pg_catalog.format_type(p.prorettype,null),p.proretset,p.prosecdef,
                  p.proleakproof,p.provolatile,p.proparallel,p.proconfig,
                  pg_catalog.pg_get_userbyid(p.proowner),current_user,p.oid,
                  p.proisstrict,p.prokind,p.pronargs,p.provariadic
             from pg_catalog.pg_proc p
             join pg_catalog.pg_namespace n on n.oid=p.pronamespace
             join pg_catalog.pg_language l on l.oid=p.prolang
            where n.nspname='public' and p.proname='reject_superseded_pig_fact'"""
    ).fetchall()
    if len(rows) != 1:
        raise RuntimeError("migration_rootline_supersession_guard_missing_or_ambiguous")
    (body, definition, arguments, language, result, returns_set, definer,
     leakproof, volatility, parallel, config, owner, current_role, oid,
     strict, kind, argument_count, variadic) = rows[0]
    normalized = str(body).replace("\r\n", "\n").replace("\r", "\n").strip()
    if (normalized != bodies[0].strip() or owner != current_role
            or (arguments, language, result, returns_set, definer, leakproof,
                volatility, parallel, config, strict, kind, argument_count, variadic)
            != ("", "plpgsql", "trigger", False, False, False,
                "v", "u", None, False, "f", 0, 0)):
        raise RuntimeError("migration_rootline_supersession_guard_definition_mismatch")
    acl = connection.execute(
        """select coalesce(r.rolname,'PUBLIC'),x.privilege_type,x.is_grantable,
                  pg_catalog.pg_get_userbyid(x.grantor)
             from pg_catalog.pg_proc p
             cross join lateral pg_catalog.aclexplode(
               coalesce(p.proacl,pg_catalog.acldefault('f',p.proowner))) x
             left join pg_catalog.pg_roles r on r.oid=x.grantee
            where p.oid=%s and x.grantee<>p.proowner order by 1,2,3,4""", (oid,),
    ).fetchall()
    # Historical SQL's default and the observed hosted API grants are distinct
    # exact profiles. This invoker trigger is not a service-only callable RPC.
    default_acl = [("PUBLIC", "EXECUTE", False, owner)]
    hosted_acl = [(role, "EXECUTE", False, owner)
                  for role in ("PUBLIC", "anon", "authenticated", "service_role")]
    if acl not in (default_acl, hosted_acl):
        raise RuntimeError("migration_rootline_supersession_guard_acl_mismatch")
    dependency = connection.execute(
        """select c.relkind,c.relpersistence,pg_catalog.pg_get_userbyid(c.relowner),
                  c.relrowsecurity,c.relforcerowsecurity,
                  pg_catalog.format_type(a.atttypid,a.atttypmod),a.attnotnull
             from pg_catalog.pg_class c
             join pg_catalog.pg_namespace n on n.oid=c.relnamespace
             join pg_catalog.pg_attribute a on a.attrelid=c.oid
              and a.attname='pig_id' and a.attnum>0 and not a.attisdropped
            where n.nspname='public' and c.relname='litter_cohort_dispositions'"""
    ).fetchall()
    if dependency != [("r", "p", owner, False, False, "text", True)]:
        raise RuntimeError("migration_rootline_supersession_guard_dependency_mismatch")
    return {"source_sha256": ROOTLINE_SUPERSESSION_GUARD_SOURCE.sha256,
            "body_sha256": hashlib.sha256(normalized.encode()).hexdigest(),
            "definition_sha256": hashlib.sha256(str(definition).encode()).hexdigest(),
            "acl_profile": "hosted_api_grants" if acl == hosted_acl else "historical_default",
            "acl": [list(row) for row in acl], "dependency": list(dependency[0])}


def _rootline_history_index(connection, name: str, *, zones=None) -> dict:
    rows = connection.execute(
        """select n.nspname,c.relname,am.amname,x.indisunique,x.indisprimary,
                  x.indisvalid,x.indisready,x.indnkeyatts,x.indnatts,
                  x.indoption::smallint[],
                  array(select pg_catalog.pg_get_indexdef(i.oid,k,false)
                    from generate_series(1,x.indnatts) k),
                  pg_catalog.pg_get_expr(x.indpred,x.indrelid,false),
                  pg_catalog.pg_get_indexdef(i.oid),i.relowner=c.relowner,
                  x.indnullsnotdistinct,x.indisexclusion,x.indimmediate,x.indislive,
                  i.reloptions
             from pg_catalog.pg_index x
             join pg_catalog.pg_class i on i.oid=x.indexrelid
             join pg_catalog.pg_namespace ni on ni.oid=i.relnamespace
             join pg_catalog.pg_class c on c.oid=x.indrelid
             join pg_catalog.pg_namespace n on n.oid=c.relnamespace
             join pg_catalog.pg_am am on am.oid=i.relam
            where ni.nspname='public' and i.relname=%s""", (name,),
    ).fetchall()
    if len(rows) != 1:
        raise RuntimeError(f"migration_rootline_index_missing:{name}")
    (schema, table, method, unique, primary, valid, ready, keys, columns,
     options, expressions, predicate, definition, same_owner, nulls_not_distinct,
     exclusion, immediate, live, reloptions) = rows[0]
    compact = lambda value: re.sub(r"\s+", "", str(value))
    if zones is not None:
        expected_expressions = ["zone_id", "event_at", "irrigation_event_id"]
        members = ", ".join("'" + zone + "'::text" for zone in zones)
        expected_predicate = f"(zone_id = ANY (ARRAY[{members}]))"
        expected_options = [0, 3, 0]  # DESC uses NULLS FIRST; all others ASC/LAST.
    else:
        expected_expressions = ["((details ->> 'execution_id'::text))", "event_type",
                                "COALESCE((details ->> 'attempt'::text), ''::text)"]
        expected_predicate = "((details ->> 'contract_version'::text) = 'rootline_irrigation_outcome_v1'::text)"
        expected_options = [0, 0, 0]
    if ((schema, table, method, unique, primary, valid, ready, keys, columns, same_owner)
            != ("public", "irrigation_events", "btree", zones is None, False,
                True, True, 3, 3, True)
            or options != expected_options
            or (nulls_not_distinct, exclusion, immediate, live, reloptions)
               != (False, False, True, True, None)
            or [compact(value) for value in expressions] != [compact(value) for value in expected_expressions]
            or compact(predicate) != compact(expected_predicate)):
        raise RuntimeError(f"migration_rootline_index_definition_mismatch:{name}")
    return {"definition_sha256": hashlib.sha256(str(definition).encode()).hexdigest()}


def _rootline_history_boundary(connection) -> dict:
    table = connection.execute(
        """select c.relkind,c.relpersistence,pg_catalog.pg_get_userbyid(c.relowner),
                  current_user,c.relhasrules
             from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
            where n.nspname='public' and c.relname='irrigation_events'"""
    ).fetchone()
    if not table or table[:2] != ("r", "p") or table[2] != table[3] or table[4]:
        raise RuntimeError("migration_rootline_history_relation_mismatch")
    # Validate the full insert contract before the first A checkpoint can
    # adopt it. Required omitted columns/defaults and extra CHECKs can reject
    # every A append even when all nine explicitly supplied columns are valid.
    columns = connection.execute(
        """select a.attname,pg_catalog.format_type(a.atttypid,a.atttypmod),
                  a.attnotnull,a.attidentity,a.attgenerated,
                  pg_catalog.pg_get_expr(d.adbin,d.adrelid)
             from pg_catalog.pg_attribute a
             left join pg_catalog.pg_attrdef d
               on d.adrelid=a.attrelid and d.adnum=a.attnum
            where a.attrelid='public.irrigation_events'::regclass
              and a.attnum>0 and not a.attisdropped
            order by a.attname"""
    ).fetchall()
    expected_columns = sorted([
        ("irrigation_event_id", "text", True, "", "", None),
        ("source_id", "text", False, "", "", None),
        ("event_at", "timestamp with time zone", True, "", "", None),
        ("event_type", "text", True, "", "", None),
        ("actor", "text", False, "", "", None),
        ("daily_plan_id", "text", False, "", "", None),
        ("plan_item_id", "text", False, "", "", None),
        ("zone_id", "text", False, "", "", None),
        ("planned_minutes", "numeric(8,2)", False, "", "", None),
        ("actual_minutes", "numeric(8,2)", False, "", "", None),
        ("reason", "text", False, "", "", None),
        ("weather_snapshot", "jsonb", True, "", "", "'{}'::jsonb"),
        ("power_snapshot", "jsonb", True, "", "", "'{}'::jsonb"),
        ("details", "jsonb", True, "", "", "'{}'::jsonb"),
        ("source_sheet_row", "integer", False, "", "", None),
        ("import_batch_id", "text", False, "", "", None),
        ("created_at", "timestamp with time zone", True, "", "", "now()"),
    ])
    if columns != expected_columns:
        raise RuntimeError("migration_rootline_history_columns_or_identity_mismatch")
    constraints = connection.execute(
        """select c.contype,
                  array(select a.attname from unnest(c.conkey) with ordinality k(n,ord)
                    join pg_catalog.pg_attribute a on a.attrelid=c.conrelid and a.attnum=k.n
                    order by k.ord),
                  case when c.contype='c' then pg_catalog.pg_get_constraintdef(c.oid) end,
                  fn.nspname,ft.relname,
                  array(select a.attname from unnest(c.confkey) with ordinality k(n,ord)
                    join pg_catalog.pg_attribute a on a.attrelid=c.confrelid and a.attnum=k.n
                    order by k.ord),
                  case when c.contype='f' then c.confmatchtype end,
                  case when c.contype='f' then c.confupdtype end,
                  case when c.contype='f' then c.confdeltype end,
                  c.confdelsetcols is null,c.convalidated,c.condeferrable,c.condeferred,
                  c.connoinherit,c.conislocal,c.coninhcount
             from pg_catalog.pg_constraint c
             left join pg_catalog.pg_class ft on ft.oid=c.confrelid
             left join pg_catalog.pg_namespace fn on fn.oid=ft.relnamespace
            where c.conrelid='public.irrigation_events'::regclass
            order by c.contype,c.conname"""
    ).fetchall()
    expected_constraints = [
        ("c", [name], f"CHECK ((({name} IS NULL) OR ({name} >= (0)::numeric)))",
         None, None, [], None, None, None, True, True, False, False, False, True, 0)
        for name in ("actual_minutes", "planned_minutes")
    ] + [
        ("f", [column], None, "public", target, [column], "s", "a", "n",
         True, True, False, False, True, True, 0)
        for column, target in (("daily_plan_id", "irrigation_daily_plans"),
            ("plan_item_id", "irrigation_plan_items"), ("source_id", "telemetry_sources"),
            ("zone_id", "irrigation_zones"))
    ] + [("p", ["irrigation_event_id"], None, None, None, [], None, None, None,
          True, True, False, False, True, True, 0)]
    # Names may differ; exact column/target/action and validation semantics may
    # not. Include ALL kinds so extra UNIQUE/EXCLUDE/FK cannot become a checkpoint.
    key = lambda row: (row[0], tuple(row[1]))
    if sorted(constraints, key=key) != sorted(expected_constraints, key=key):
        raise RuntimeError("migration_rootline_history_constraint_inventory_mismatch")
    version = connection.execute("select current_setting('server_version_num')::int").fetchone()[0]
    residuals = connection.execute(
        """select coalesce(r.rolname,'PUBLIC'),x.privilege_type,x.is_grantable,
                  pg_catalog.pg_get_userbyid(x.grantor)
             from pg_catalog.pg_class c
             cross join lateral pg_catalog.aclexplode(
               coalesce(c.relacl,pg_catalog.acldefault('r',c.relowner))) x
             left join pg_catalog.pg_roles r on r.oid=x.grantee
            where c.oid='public.irrigation_events'::regclass
              and x.grantee<>c.relowner order by 1,2,3,4"""
    ).fetchall()
    permitted = {"SELECT", "REFERENCES", "TRIGGER"} | ({"MAINTAIN"} if version >= 170000 else set())
    if any(role not in {"anon", "authenticated", "service_role"}
            or privilege not in permitted or grantable or grantor != table[2]
            for role, privilege, grantable, grantor in residuals):
        raise RuntimeError("migration_rootline_history_direct_write_acl")
    column_acl = connection.execute(
        """select a.attname from pg_catalog.pg_attribute a
             cross join lateral pg_catalog.aclexplode(a.attacl) x
            where a.attrelid='public.irrigation_events'::regclass and a.attnum>0"""
    ).fetchall()
    if column_acl:
        raise RuntimeError("migration_rootline_history_column_acl")
    # Residual TRIGGER/REFERENCES/PG17 MAINTAIN are a source-compatible finite
    # profile, not a claim that all DDL authority is harmless. Exact append-only
    # trigger and function semantics remain required below and on replay.
    guard = _rootline_function_readback(
        connection, "irrigation_events_block_update_delete", ROOTLINE_HISTORY_PREDECESSOR)
    triggers = connection.execute(
        """select t.tgname,t.tgenabled,t.tgtype,fn.nspname,p.proname,
                  pg_catalog.pg_get_function_identity_arguments(p.oid),t.tgnargs,
                  t.tgqual is null,t.tgconstraint=0,t.tgdeferrable,t.tginitdeferred
             from pg_catalog.pg_trigger t join pg_catalog.pg_class c on c.oid=t.tgrelid
             join pg_catalog.pg_namespace n on n.oid=c.relnamespace
             join pg_catalog.pg_proc p on p.oid=t.tgfoid
             join pg_catalog.pg_namespace fn on fn.oid=p.pronamespace
            where n.nspname='public' and c.relname='irrigation_events' and not t.tgisinternal
            order by t.tgname"""
    ).fetchall()
    append_only = ("trg_irrigation_events_no_update_delete", "O", 27, "public",
                   "irrigation_events_block_update_delete", "", 0, True, True, False, False)
    supersession = ("reject_superseded_pig_fact", "O", 31, "public",
                    "reject_superseded_pig_fact", "", 0, True, True, False, False)
    if triggers not in ([append_only], sorted([append_only, supersession])):
        raise RuntimeError("migration_rootline_history_guard_mismatch")
    # Validate the extra function every precondition/readback/replay, without
    # changing historical checkpoint scopes or modifying either protection.
    supersession_guard = _rootline_supersession_guard(connection) if supersession in triggers else None
    indexes = {
        "execution_phase": _rootline_history_index(connection, "irrigation_events_rootline_execution_phase_uq"),
        "bc_cutoff": _rootline_history_index(connection, "irrigation_events_rootline_zone_cutoff_idx", zones=("B12345", "C12345")),
    }
    return {"append_only_guard": guard, "preserved_indexes": indexes,
            **({"supersession_guard": supersession_guard} if supersession_guard else {}),
            "history_constraint_count": len(constraints),
            "table_residual_acl": [list(row) for row in residuals],
            "column_acl_count": 0}


def _verify_rootline_a_history(connection, item: AllowedMigration, *, target: bool) -> dict:
    if target:
        successor = _rootline_receipted_e_successor(connection, item)
        if successor is not None:
            return successor
    boundary = _rootline_history_boundary(connection)
    function = _rootline_function_readback(connection, "rootline_append_typed_irrigation_event",
                                          item if target else ROOTLINE_HISTORY_PREDECESSOR)
    if target:
        index = _rootline_history_index(connection, "irrigation_events_rootline_abc_zone_cutoff_idx",
                                       zones=("A12345", "B12345", "C12345"))
        description = _verify_migration_log(connection, item.migration_id, required=True)
        return {**boundary, "typed_append_function": function, "abc_cutoff_index": index,
                "migration_log_description_sha256": hashlib.sha256(description.encode()).hexdigest()}
    if connection.execute(
        "select pg_catalog.to_regclass('public.irrigation_events_rootline_abc_zone_cutoff_idx')"
    ).fetchone()[0] is not None:
        raise RuntimeError("migration_rootline_a_unreceipted_index")
    _verify_migration_log(connection, item.migration_id, required=False)
    return {**boundary, "typed_append_function": function}


def _rootline_receipted_e_successor(connection, a_item: AllowedMigration) -> dict | None:
    """A's immutable receipt survives E, only with an anchored exact successor."""
    e_item = next((entry for entry in ALLOWLIST
                   if entry.migration_id == ROOTLINE_E_MIGRATION_ID), None)
    if e_item is None:
        return None
    if not connection.execute(
        """select exists(select 1 from app_private.production_migration_receipts
           where migration_id=%s and outcome='applied')""", (e_item.migration_id,)
    ).fetchone()[0]:
        return None
    service = connection.execute(
        """select render_service_id from app_private.production_migration_receipts
           where migration_id=%s and outcome='applied'""", (a_item.migration_id,)
    ).fetchone()
    if service is None:
        raise RuntimeError("migration_rootline_a_receipt_required_for_e_successor")
    receipts = []
    for entry in (a_item, e_item):
        ordinal = next(index for index, value in enumerate(ALLOWLIST, 1)
                       if value.migration_id == entry.migration_id)
        receipt = _verify_receipt_row(connection, entry, ordinal,
            service_id=service[0], outcome="applied", create_anchor=False)
        if receipt["identity_anchor_missing"]:
            raise RuntimeError("migration_rootline_successor_receipt_anchor_required")
        receipts.append(receipt)
    readback = _verify_rootline_e_history(connection, e_item, target=True)
    return {**readback, "preserved_a_receipt_id": receipts[0]["receipt_id"],
            "verified_e_successor_receipt_id": receipts[1]["receipt_id"]}


def _verify_rootline_e_history(connection, item: AllowedMigration, *, target: bool) -> dict:
    a_item = next(entry for entry in ALLOWLIST
                  if entry.migration_id == ROOTLINE_A_MIGRATION_ID)
    boundary = _rootline_history_boundary(connection)
    function = _rootline_function_readback(connection,
        "rootline_append_typed_irrigation_event", item if target else a_item)
    abc_index = _rootline_history_index(connection,
        "irrigation_events_rootline_abc_zone_cutoff_idx",
        zones=("A12345", "B12345", "C12345"))
    _verify_migration_log(connection, a_item.migration_id, required=True)
    result = {**boundary, "typed_append_function": function,
              "abc_cutoff_index": abc_index}
    if target:
        result["abce_cutoff_index"] = _rootline_history_index(connection,
            "irrigation_events_rootline_abce_zone_cutoff_idx",
            zones=("A12345", "B12345", "C12345", "E12345"))
        description = _verify_migration_log(connection, item.migration_id, required=True)
        result["migration_log_description_sha256"] = hashlib.sha256(description.encode()).hexdigest()
    else:
        if connection.execute(
            "select pg_catalog.to_regclass('public.irrigation_events_rootline_abce_zone_cutoff_idx')"
        ).fetchone()[0] is not None:
            raise RuntimeError("migration_rootline_e_unreceipted_index")
        _verify_migration_log(connection, item.migration_id, required=False)
    return result


def _mating_id_nullable(connection) -> bool:
    row = connection.execute(
        """select not a.attnotnull
             from pg_catalog.pg_attribute a
            where a.attrelid='public.litter_supersessions'::regclass
              and a.attname='mating_id' and a.attnum > 0 and not a.attisdropped"""
    ).fetchone()
    if not row:
        raise RuntimeError("migration_precondition_mating_id_missing")
    return bool(row[0])


def _verify_litter_validator_trigger(connection) -> dict:
    rows = connection.execute(
        """select t.tgenabled,t.tgtype,fn.nspname,p.proname,
                  pg_catalog.pg_get_function_identity_arguments(p.oid),
                  pg_catalog.pg_get_triggerdef(t.oid,false),
                  pg_catalog.pg_get_userbyid(p.proowner),
                  pg_catalog.pg_get_userbyid(c.relowner),current_user
             from pg_catalog.pg_trigger t
             join pg_catalog.pg_class c on c.oid=t.tgrelid
             join pg_catalog.pg_namespace tn on tn.oid=c.relnamespace
             join pg_catalog.pg_proc p on p.oid=t.tgfoid
             join pg_catalog.pg_namespace fn on fn.oid=p.pronamespace
            where tn.nspname='public' and c.relname='litter_supersessions'
              and t.tgname='validate_litter_supersession_insert'
              and not t.tgisinternal"""
    ).fetchall()
    if len(rows) != 1:
        raise RuntimeError("migration_readback_litter_validator_trigger_missing_or_ambiguous")
    (enabled, trigger_type, function_schema, function_name, function_args,
     definition, function_owner, table_owner, current_role) = rows[0]
    if (
        enabled != "O"
        or trigger_type != 7  # ROW | BEFORE | INSERT
        or function_schema != "public"
        or function_name != "validate_litter_supersession"
        or function_args != ""
        or function_owner != current_role
        or table_owner != current_role
    ):
        raise RuntimeError("migration_readback_litter_validator_trigger_mismatch")
    normalized = re.sub(r"\s+", " ", str(definition)).strip()
    expected = (
        "CREATE TRIGGER validate_litter_supersession_insert BEFORE INSERT ON "
        "public.litter_supersessions FOR EACH ROW EXECUTE FUNCTION "
        "validate_litter_supersession()"
    )
    if normalized != expected:
        raise RuntimeError("migration_readback_litter_validator_trigger_definition_mismatch")
    before_insert_triggers = connection.execute(
        """select t.tgname
             from pg_catalog.pg_trigger t
             join pg_catalog.pg_class c on c.oid=t.tgrelid
             join pg_catalog.pg_namespace n on n.oid=c.relnamespace
            where n.nspname='public' and c.relname='litter_supersessions'
              and not t.tgisinternal and (t.tgtype & 2)=2 and (t.tgtype & 4)=4
            order by t.tgname"""
    ).fetchall()
    if before_insert_triggers != [("validate_litter_supersession_insert",)]:
        raise RuntimeError(
            f"migration_readback_litter_before_insert_trigger_inventory_mismatch:"
            f"{before_insert_triggers}"
        )
    return {
        "enabled": enabled,
        "trigger_type": trigger_type,
        "function_owner_matches_table_owner": True,
        "definition_sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
    }


def _verify_protected_claim_acl(connection) -> dict:
    owner = connection.execute(
        """select pg_catalog.pg_get_userbyid(c.relowner),current_user
             from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
            where n.nspname='app_private' and c.relname='oom_protected_action_claims'"""
    ).fetchone()
    if not owner or owner[0] != owner[1]:
        raise RuntimeError("migration_readback_protected_claim_owner_mismatch")
    rows = connection.execute(
        """with recursive target as (
               select c.oid,c.relacl,c.relowner
                 from pg_catalog.pg_class c
                 join pg_catalog.pg_namespace n on n.oid=c.relnamespace
                where n.nspname='app_private'
                  and c.relname='oom_protected_action_claims'
             ), privilege_names(privilege_type) as (
               values ('SELECT'),('INSERT'),('UPDATE'),('DELETE'),
                      ('TRUNCATE'),('REFERENCES'),('TRIGGER')
             ), memberships(member,roleid) as (
               select m.member,m.roleid from pg_catalog.pg_auth_members m
               union
               select x.member,m.roleid from memberships x
               join pg_catalog.pg_auth_members m on m.member=x.roleid
             ), candidate_roles as (
               select r.oid,r.rolname from pg_catalog.pg_roles r
                where (r.rolcanlogin or r.rolname in ('anon','authenticated')) and not r.rolsuper
               union
               select g.oid,g.rolname from pg_catalog.pg_roles login
               join memberships m on m.member=login.oid
               join pg_catalog.pg_roles g on g.oid=m.roleid
                where (login.rolcanlogin or login.rolname in ('anon','authenticated')) and not login.rolsuper
             ), forbidden as (
               select 'PUBLIC'::text as role_name,x.privilege_type
                 from target t
                 cross join lateral pg_catalog.aclexplode(
                   coalesce(t.relacl,pg_catalog.acldefault('r',t.relowner))
                 ) x
                where x.grantee=0
               union all
               select r.rolname,p.privilege_type
                 from target t
                 join candidate_roles r on r.oid <> t.relowner
                 cross join privilege_names p
                where pg_catalog.has_table_privilege(r.oid,t.oid,p.privilege_type)
               union all
               select r.rolname,'COLUMN:'||a.attname||':'||p.privilege_type
                 from target t join pg_catalog.pg_attribute a on a.attrelid=t.oid
                 join candidate_roles r on r.oid <> t.relowner
                 cross join (values ('SELECT'),('INSERT'),('UPDATE'),('REFERENCES')) p(privilege_type)
                where a.attnum>0 and not a.attisdropped
                  and pg_catalog.has_column_privilege(r.oid,t.oid,a.attnum,p.privilege_type)
             )
             select role_name,privilege_type from forbidden order by 1,2"""
    ).fetchall()
    managed_read_roles = sorted(
        {
            role_name
            for role_name, privilege_type in rows
            if role_name in AUTHORIZED_MANAGED_PROTECTED_CLAIM_READ_ROLES
            and (
                privilege_type == "SELECT"
                or privilege_type.startswith("COLUMN:")
                and privilege_type.endswith(":SELECT")
            )
        }
    )
    unauthorized = [
        row
        for row in rows
        if not (
            row[0] in AUTHORIZED_MANAGED_PROTECTED_CLAIM_READ_ROLES
            and (
                row[1] == "SELECT"
                or row[1].startswith("COLUMN:") and row[1].endswith(":SELECT")
            )
        )
    ]
    if unauthorized:
        raise RuntimeError(
            f"migration_readback_protected_claim_acl_mismatch:{unauthorized}"
        )
    return {
        "unauthorized_privilege_count": 0,
        "managed_read_roles": managed_read_roles,
    }


def _verify_receipt_guard(connection, *, require_anchor: bool = True) -> dict:
    _verify_private_schema(connection, required=True)
    catalog = connection.execute(
        """select c.relname,pg_catalog.pg_get_userbyid(c.relowner),current_user,
                  array_agg(a.attname||':'||pg_catalog.format_type(a.atttypid,a.atttypmod)
                            ||':'||a.attnotnull order by a.attnum)
             from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
             join pg_catalog.pg_attribute a on a.attrelid=c.oid and a.attnum>0 and not a.attisdropped
            where n.nspname='app_private' and c.relname in
             ('production_migration_receipts','production_migration_receipt_identity_anchors',
              'production_migration_baselines','production_migration_catalog_checkpoints')
            group by c.relname,c.relowner"""
    ).fetchall()
    expected_columns = {
        "production_migration_receipts": [
            "receipt_id:uuid:true","migration_id:text:true","migration_filename:text:true",
            "migration_sha256:text:true","ordinal:integer:true","outcome:text:true",
            "source_commit:text:true","render_service_id:text:true","render_instance_id:text:true",
            "error_class:text:false","applied_at:timestamp with time zone:true"],
        "production_migration_receipt_identity_anchors": [
            "receipt_id:uuid:true","identity_sha256:text:true","anchored_at:timestamp with time zone:true"],
        "production_migration_baselines": [
            "baseline_id:uuid:true","migration_ids_json:jsonb:true",
            "migration_checksums_json:jsonb:true","source_catalog_sha256:text:true",
            "source_catalog_json:jsonb:true","source_commit:text:true",
            "render_service_id:text:true","render_instance_id:text:true",
            "authorized_at:timestamp with time zone:true"],
        "production_migration_catalog_checkpoints": [
            "checkpoint_id:uuid:true","allowlist_json:jsonb:true",
            "allowlist_sha256:text:true","catalog_sha256:text:true",
            "catalog_json:jsonb:true","source_commit:text:true",
            "render_service_id:text:true","render_instance_id:text:true",
            "created_at:timestamp with time zone:true"],
    }
    found = {row[0]: row for row in catalog}
    required = set(expected_columns) if require_anchor else {"production_migration_receipts"}
    if set(found) != required or any(found[n][1] != found[n][2] or found[n][3] != expected_columns[n] for n in required):
        raise RuntimeError("migration_receipt_catalog_shape_or_owner_mismatch")
    if require_anchor:
        index_rows = connection.execute(
            """select i.relname,x.indisunique,x.indisprimary,
                      pg_catalog.pg_get_indexdef(i.oid)
                 from pg_catalog.pg_index x
                 join pg_catalog.pg_class t on t.oid=x.indrelid
                 join pg_catalog.pg_namespace n on n.oid=t.relnamespace
                 join pg_catalog.pg_class i on i.oid=x.indexrelid
                where n.nspname='app_private' and t.relname in
                 ('production_migration_receipts',
                  'production_migration_receipt_identity_anchors',
                  'production_migration_baselines',
                  'production_migration_catalog_checkpoints')"""
        ).fetchall()
        indexes = {row[0]: row for row in index_rows}
        required_indexes = {
            "production_migration_receipts_pkey": (True, True, "(receipt_id)"),
            "uq_production_migration_applied": (
                True,
                False,
                "(migration_id) WHERE (outcome = 'applied'::text)",
            ),
            "production_migration_receipt_identity_anchors_pkey": (
                True,
                True,
                "(receipt_id)",
            ),
            "production_migration_baselines_pkey": (True, True, "(baseline_id)"),
            "uq_production_migration_baseline_prefix": (
                True,
                False,
                "(migration_ids_json)",
            ),
            "production_migration_catalog_checkpoints_pkey": (
                True,
                True,
                "(checkpoint_id)",
            ),
            "uq_production_migration_catalog_allowlist": (
                True,
                False,
                "(allowlist_sha256)",
            ),
        }
        if set(indexes) != set(required_indexes):
            raise RuntimeError(
                f"migration_receipt_catalog_index_inventory_mismatch:{sorted(indexes)}"
            )
        for name, (unique, primary, definition_suffix) in required_indexes.items():
            row = indexes[name]
            if row[1] is not unique or row[2] is not primary or definition_suffix not in row[3]:
                raise RuntimeError(f"migration_receipt_catalog_index_mismatch:{name}")
    if require_anchor:
        fk = connection.execute(
            """select count(*) from pg_catalog.pg_constraint c
               join pg_catalog.pg_class t on t.oid=c.conrelid join pg_catalog.pg_namespace n on n.oid=t.relnamespace
              where n.nspname='app_private' and t.relname='production_migration_receipt_identity_anchors'
                and c.contype='f' and pg_catalog.pg_get_constraintdef(c.oid)=
                'FOREIGN KEY (receipt_id) REFERENCES app_private.production_migration_receipts(receipt_id)'"""
        ).fetchone()[0]
        if fk != 1:
            raise RuntimeError("migration_receipt_anchor_fk_mismatch")
    acl_drift = connection.execute(
        """select c.relname,coalesce(r.rolname,'PUBLIC'),x.privilege_type
             from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
             cross join lateral pg_catalog.aclexplode(coalesce(c.relacl,pg_catalog.acldefault('r',c.relowner))) x
             left join pg_catalog.pg_roles r on r.oid=x.grantee
            where n.nspname='app_private' and c.relname in
             ('production_migration_receipts','production_migration_receipt_identity_anchors',
              'production_migration_baselines','production_migration_catalog_checkpoints')
              and x.grantee<>c.relowner
            union all
           select c.relname,coalesce(r.rolname,'PUBLIC'),'COLUMN:'||a.attname||':'||x.privilege_type
             from pg_catalog.pg_class c join pg_catalog.pg_namespace n on n.oid=c.relnamespace
             join pg_catalog.pg_attribute a on a.attrelid=c.oid and a.attnum>0 and not a.attisdropped
             cross join lateral pg_catalog.aclexplode(a.attacl) x
             left join pg_catalog.pg_roles r on r.oid=x.grantee
            where n.nspname='app_private' and c.relname in
             ('production_migration_receipts','production_migration_receipt_identity_anchors',
              'production_migration_baselines','production_migration_catalog_checkpoints')
              and x.grantee<>c.relowner"""
    ).fetchall()
    if acl_drift:
        raise RuntimeError(f"migration_receipt_catalog_acl_mismatch:{acl_drift}")
    rows = connection.execute(
        """select c.relname,t.tgname,t.tgenabled,t.tgtype,fn.nspname,p.proname,
                  pg_catalog.pg_get_function_identity_arguments(p.oid),
                  p.prosrc,l.lanname,p.prosecdef,p.proleakproof,p.provolatile,p.proparallel,p.proconfig,
                  p.proowner,c.relowner
             from pg_catalog.pg_trigger t
             join pg_catalog.pg_class c on c.oid=t.tgrelid
             join pg_catalog.pg_namespace tn on tn.oid=c.relnamespace
             join pg_catalog.pg_proc p on p.oid=t.tgfoid
             join pg_catalog.pg_namespace fn on fn.oid=p.pronamespace
             join pg_catalog.pg_language l on l.oid=p.prolang
            where tn.nspname='app_private'
              and ((c.relname='production_migration_receipts'
                    and t.tgname='trg_guard_production_migration_receipts')
                or (c.relname='production_migration_receipt_identity_anchors'
                    and t.tgname='trg_guard_production_migration_receipt_identity_anchors')
                or (c.relname='production_migration_baselines'
                    and t.tgname='trg_guard_production_migration_baselines')
                or (c.relname='production_migration_catalog_checkpoints'
                    and t.tgname='trg_guard_production_migration_catalog_checkpoints'))
              and not t.tgisinternal"""
    ).fetchall()
    expected_triggers = {
        "production_migration_receipts": "trg_guard_production_migration_receipts",
    }
    if require_anchor:
        expected_triggers["production_migration_receipt_identity_anchors"] = (
            "trg_guard_production_migration_receipt_identity_anchors"
        )
        expected_triggers["production_migration_baselines"] = (
            "trg_guard_production_migration_baselines"
        )
        expected_triggers["production_migration_catalog_checkpoints"] = (
            "trg_guard_production_migration_catalog_checkpoints"
        )
    inventory = connection.execute(
        """select c.relname,t.tgname from pg_catalog.pg_trigger t
             join pg_catalog.pg_class c on c.oid=t.tgrelid
             join pg_catalog.pg_namespace n on n.oid=c.relnamespace
            where n.nspname='app_private' and c.relname in
             ('production_migration_receipts','production_migration_receipt_identity_anchors',
              'production_migration_baselines','production_migration_catalog_checkpoints')
              and not t.tgisinternal order by 1,2"""
    ).fetchall()
    expected_inventory = sorted(expected_triggers.items())
    if inventory != expected_inventory:
        raise RuntimeError(f"migration_receipt_guard_trigger_inventory_mismatch:{inventory}")
    rows = [row for row in rows if row[0] in expected_triggers]
    if len(rows) != len(expected_triggers):
        raise RuntimeError("migration_receipt_guard_missing_or_ambiguous")
    normalized_body = ""
    for row in rows:
        (table_name, trigger_name, enabled, trigger_type, function_schema,
         function_name, function_args, body, language, security_definer,
         leakproof, volatility, parallel, config, function_owner, table_owner) = row
        normalized_body = re.sub(r"\s+", " ", str(body)).strip()
        if (
            expected_triggers.get(table_name) != trigger_name
            or enabled != "O"
            or trigger_type != 27  # ROW | BEFORE | UPDATE | DELETE
            or function_schema != "app_private"
            or function_name != "guard_production_migration_receipts"
            or function_args != ""
            or normalized_body
            != "begin raise exception 'production migration receipts are append-only'; end;"
            or (language, security_definer, leakproof, volatility, parallel, config)
            != ("plpgsql", False, False, "v", "u", None)
            or function_owner != table_owner
        ):
            raise RuntimeError("migration_receipt_guard_mismatch")
    return {
        "enabled": "O",
        "trigger_type": 27,
        "guarded_tables": sorted(expected_triggers),
        "function_owner_matches_table_owner": True,
        "body_sha256": hashlib.sha256(normalized_body.encode("utf-8")).hexdigest(),
    }


def _verify_receipt_row(
    connection,
    item: AllowedMigration,
    ordinal: int | None,
    *,
    service_id: str,
    outcome: str,
    receipt_id: str | None = None,
    create_anchor: bool = True,
) -> dict:
    rows = connection.execute(
        """select receipt_id::text,migration_id,migration_filename,migration_sha256,
                  ordinal,outcome,source_commit,render_service_id,render_instance_id,
                  error_class,applied_at
             from app_private.production_migration_receipts
            where migration_id=%s and outcome=%s""",
        (item.migration_id, outcome),
    ).fetchall()
    if receipt_id is not None:
        rows = [row for row in rows if row[0] == receipt_id]
    if len(rows) != 1:
        raise RuntimeError(
            f"migration_receipt_missing_or_ambiguous:{item.migration_id}:{outcome}"
        )
    row = rows[0]
    if row[3] != item.sha256:
        raise RuntimeError(f"applied_migration_checksum_conflict:{item.migration_id}")
    expected_error = None if outcome == "applied" else row[9]
    if (
        row[1] != item.migration_id
        or row[2] != item.filename
        or (ordinal is not None and row[4] != ordinal)
        or not isinstance(row[4], int) or row[4] <= 0
        or row[5] != outcome
        or not HEX_COMMIT.fullmatch(str(row[6] or ""))
        or row[7] != service_id
        or not str(row[8] or "").strip()
        or (outcome == "applied" and row[9] is not None)
        or (outcome == "failed" and not str(expected_error or "").strip())
        or row[10] is None
    ):
        raise RuntimeError(f"migration_receipt_identity_mismatch:{item.migration_id}:{outcome}")
    identity_payload = {
        "receipt_id": row[0],
        "migration_id": row[1],
        "migration_filename": row[2],
        "migration_sha256": row[3],
        "ordinal": row[4],
        "outcome": row[5],
        "source_commit": row[6],
        "render_service_id": row[7],
        "render_instance_id": row[8],
        "error_class": row[9],
        "applied_at": row[10].astimezone(timezone.utc).isoformat(timespec="microseconds"),
    }
    identity_sha256 = hashlib.sha256(
        json.dumps(
            identity_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
    ).hexdigest()
    anchor = connection.execute(
        """select identity_sha256
             from app_private.production_migration_receipt_identity_anchors
            where receipt_id=%s""",
        (row[0],),
    ).fetchone()
    anchored_now = False
    if anchor is None:
        if create_anchor:
            connection.execute(
                """insert into app_private.production_migration_receipt_identity_anchors
                   (receipt_id,identity_sha256) values(%s,%s)""",
                (row[0], identity_sha256),
            )
            anchored_now = True
            stored = connection.execute(
                "select identity_sha256 from app_private.production_migration_receipt_identity_anchors where receipt_id=%s",
                (row[0],),
            ).fetchone()
            if stored != (identity_sha256,):
                raise RuntimeError("migration_receipt_identity_anchor_insert_mismatch")
    elif anchor[0] != identity_sha256:
        raise RuntimeError(
            f"migration_receipt_identity_anchor_mismatch:{item.migration_id}:{outcome}"
        )
    return {
        "receipt_id": row[0],
        "migration_filename": row[2],
        "ordinal": row[4],
        "source_commit": row[6],
        "render_service_id": row[7],
        "render_instance_id": row[8],
        "applied_at": row[10],
        "identity_sha256": identity_sha256,
        "identity_anchored_now": anchored_now,
        "identity_anchor_missing": anchor is None and not create_anchor,
    }


def _validate_legacy_adoption_transport(environ):
    """Validate compact transport syntax without reading canonical state."""
    raw = environ.get("RENDER_MIGRATION_LEGACY_ADOPTION_JSON", "").strip()
    compact_id = environ.get("RENDER_MIGRATION_LEGACY_ADOPTION_AUTHORIZATION_ID", "").strip()
    compact_digest = environ.get("RENDER_MIGRATION_LEGACY_ADOPTION_PACKET_SHA256", "").strip()
    if raw:
        raise RuntimeError("migration_legacy_adoption_raw_transport_forbidden")
    if bool(compact_id) != bool(compact_digest):
        raise RuntimeError("migration_legacy_adoption_authorization_transport_incomplete")
    if not compact_id:
        return None
    if not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        compact_id,
    ) or not re.fullmatch(r"[0-9a-f]{64}", compact_digest):
        raise RuntimeError("migration_legacy_adoption_authorization_invalid")
    return compact_id, compact_digest


def _requested_legacy_adoption(connection, environ, *, commit: str, service_id: str):
    """Validate the externally authorized, catalog-bound pre-trust shape."""
    transport = _validate_legacy_adoption_transport(environ)
    if transport is None:
        return None
    authorization_id, compact_digest = transport
    value = None
    manifest, digest = _catalog_snapshot(connection)
    guard = connection.execute("""select t.tgenabled,t.tgtype,p.proname,n.nspname
      from pg_catalog.pg_trigger t join pg_catalog.pg_class c on c.oid=t.tgrelid
      join pg_catalog.pg_namespace cn on cn.oid=c.relnamespace
      join pg_catalog.pg_proc p on p.oid=t.tgfoid join pg_catalog.pg_namespace n on n.oid=p.pronamespace
      where cn.nspname='app_private' and c.relname='production_migration_receipts'
      and t.tgname='trg_guard_production_migration_receipts' and not t.tgisinternal""").fetchall()
    if guard != [("O", 27, "guard_production_migration_receipts", "app_private")]:
        raise RuntimeError("migration_legacy_adoption_receipt_guard_mismatch")
    rows = connection.execute("""select receipt_id::text,migration_id,migration_filename,migration_sha256,
      ordinal,outcome,source_commit,render_service_id,render_instance_id,error_class,applied_at
      from app_private.production_migration_receipts""").fetchall()
    if value is None:
        canonical_receipts = []
        for row in sorted(rows, key=lambda item: item[1]):
            canonical_receipts.append({
                "legacy_batch_id": row[1],
                "identity": {
                    "receipt_id": row[0], "migration_id": row[1],
                    "migration_filename": row[2], "migration_sha256": row[3],
                    "ordinal": row[4], "outcome": row[5], "source_commit": row[6],
                    "render_service_id": row[7], "render_instance_id": row[8],
                    "error_class": row[9],
                    "applied_at": row[10].astimezone(timezone.utc).isoformat(timespec="microseconds"),
                },
            })
        value = {
            "authorization_id": authorization_id,
            "expected_commit": commit,
            "render_service_id": service_id,
            "source_catalog_sha256": digest,
            "receipts": canonical_receipts,
        }
        actual_packet_digest = hashlib.sha256(json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual_packet_digest, compact_digest):
            raise RuntimeError("migration_legacy_adoption_authorization_digest_mismatch")
    if value.get("expected_commit") != commit or value.get("render_service_id") != service_id:
        raise RuntimeError("migration_legacy_adoption_runtime_binding_mismatch")
    if value.get("source_catalog_sha256") != digest:
        raise RuntimeError("migration_legacy_adoption_catalog_mismatch")
    expected = value.get("receipts")
    if not isinstance(expected, list):
        raise RuntimeError("migration_legacy_adoption_receipt_set_mismatch")
    authorized_by_id = {}
    for authorized in expected:
        if not isinstance(authorized, dict) or not isinstance(authorized.get("identity"), dict):
            raise RuntimeError("migration_legacy_adoption_receipt_set_mismatch")
        migration_id = authorized["identity"].get("migration_id")
        if migration_id in authorized_by_id:
            raise RuntimeError("migration_legacy_adoption_receipt_set_mismatch")
        authorized_by_id[migration_id] = authorized
    if set(authorized_by_id) != set(LEGACY_ADOPTION_RECEIPT_IDS):
        raise RuntimeError("migration_legacy_adoption_receipt_set_mismatch")
    rows_by_id = {}
    for row in rows:
        if row[1] in rows_by_id:
            raise RuntimeError("migration_legacy_adoption_receipt_set_mismatch")
        rows_by_id[row[1]] = row
    if set(rows_by_id) != set(LEGACY_ADOPTION_RECEIPT_IDS):
        raise RuntimeError("migration_legacy_adoption_receipt_count_mismatch")
    verified = []
    for item in ALLOWLIST[:3]:
        authorized = authorized_by_id[item.migration_id]
        row = rows_by_id[item.migration_id]
        actual = {"receipt_id": row[0], "migration_id": row[1], "migration_filename": row[2],
          "migration_sha256": row[3], "ordinal": row[4], "outcome": row[5], "source_commit": row[6],
          "render_service_id": row[7], "render_instance_id": row[8], "error_class": row[9],
          "applied_at": row[10].astimezone(timezone.utc).isoformat(timespec="microseconds")}
        if (not str(authorized.get("legacy_batch_id") or "").strip()
                or authorized.get("identity") != actual
                or (actual["migration_id"], actual["migration_filename"], actual["migration_sha256"], actual["outcome"])
                   != (item.migration_id, item.filename, item.sha256, "applied")):
            raise RuntimeError(f"migration_legacy_adoption_receipt_identity_mismatch:{item.migration_id}")
        verified.append((item, actual["ordinal"], actual["receipt_id"]))
    fourth = ALLOWLIST[3]
    _verify_migration_precondition(connection, fourth, already_applied=True)
    _verify_migration_readback(connection, fourth)
    return {"baseline_id": authorization_id, "migration_ids": list(LEGACY_ADOPTION_BASELINE_IDS),
      "migration_checksums": {fourth.migration_id: fourth.sha256}, "source_catalog_sha256": digest,
      "source_catalog": manifest, "verified_receipts": verified}


def _requested_baseline(connection, environ: dict[str, str]) -> dict | None:
    raw_ids = environ.get("RENDER_MIGRATION_BASELINE_IDS", "").strip()
    raw_digest = environ.get("RENDER_MIGRATION_BASELINE_CATALOG_SHA256", "").strip().lower()
    raw_id = environ.get("RENDER_MIGRATION_BASELINE_AUTHORIZATION_ID", "").strip()
    supplied = (bool(raw_ids), bool(raw_digest), bool(raw_id))
    if not any(supplied):
        return None
    if not all(supplied):
        raise RuntimeError("migration_baseline_authorization_incomplete")
    ids = tuple(value.strip() for value in raw_ids.split(",") if value.strip())
    if not ids or ids != BASELINE_ELIGIBLE_IDS[: len(ids)]:
        raise RuntimeError(f"migration_baseline_prefix_not_eligible:{ids}")
    if not HEX_SHA256.fullmatch(raw_digest):
        raise RuntimeError("migration_baseline_catalog_sha256_invalid")
    try:
        baseline_id = str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise RuntimeError("migration_baseline_authorization_id_invalid") from exc
    manifest, digest = _catalog_snapshot(connection)
    if digest != raw_digest:
        raise RuntimeError(
            f"migration_baseline_catalog_mismatch:expected={raw_digest}:actual={digest}"
        )
    checksums = {
        item.migration_id: item.sha256 for item in ALLOWLIST if item.migration_id in ids
    }
    return {
        "baseline_id": baseline_id,
        "migration_ids": list(ids),
        "migration_checksums": checksums,
        "source_catalog_sha256": digest,
        "source_catalog": manifest,
    }


def _insert_baseline(
    connection,
    baseline: dict,
    *,
    commit: str,
    service_id: str,
    instance_id: str,
) -> None:
    connection.execute(
        """insert into app_private.production_migration_baselines
           (baseline_id,migration_ids_json,migration_checksums_json,
            source_catalog_sha256,source_catalog_json,source_commit,
            render_service_id,render_instance_id)
           values(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            baseline["baseline_id"],
            json.dumps(baseline["migration_ids"], separators=(",", ":")),
            json.dumps(baseline["migration_checksums"], sort_keys=True, separators=(",", ":")),
            baseline["source_catalog_sha256"],
            json.dumps(baseline["source_catalog"], sort_keys=True, separators=(",", ":")),
            commit,
            service_id,
            instance_id,
        ),
    )
    row = connection.execute(
        """select baseline_id::text,migration_ids_json,migration_checksums_json,
                  source_catalog_sha256,source_catalog_json
             from app_private.production_migration_baselines
            where baseline_id=%s""",
        (baseline["baseline_id"],),
    ).fetchone()
    expected = (
        baseline["baseline_id"],
        baseline["migration_ids"],
        baseline["migration_checksums"],
        baseline["source_catalog_sha256"],
        baseline["source_catalog"],
    )
    if row != expected:
        raise RuntimeError("migration_baseline_insert_readback_mismatch")


def _load_baseline(connection) -> dict | None:
    rows = connection.execute(
        """select baseline_id::text,migration_ids_json,migration_checksums_json,
                  source_catalog_sha256,source_catalog_json,source_commit,
                  render_service_id,render_instance_id
             from app_private.production_migration_baselines"""
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise RuntimeError("migration_baseline_missing_or_ambiguous")
    row = rows[0]
    ids = tuple(row[1])
    if not ids or (
        ids != BASELINE_ELIGIBLE_IDS[: len(ids)]
        and ids != LEGACY_ADOPTION_BASELINE_IDS
    ):
        raise RuntimeError(f"migration_baseline_stored_prefix_invalid:{ids}")
    expected_checksums = {
        item.migration_id: item.sha256 for item in ALLOWLIST if item.migration_id in ids
    }
    if row[2] != expected_checksums:
        raise RuntimeError("migration_baseline_stored_checksum_mismatch")
    if row[3] != _json_sha256(row[4]):
        raise RuntimeError("migration_baseline_stored_catalog_digest_mismatch")
    if (
        not HEX_COMMIT.fullmatch(str(row[5] or ""))
        or not str(row[6] or "").startswith(("srv-", "crn-"))
        or not str(row[7] or "").strip()
    ):
        raise RuntimeError("migration_baseline_stored_identity_mismatch")
    return {
        "baseline_id": row[0],
        "migration_ids": ids,
        "migration_checksums": row[2],
        "source_catalog_sha256": row[3],
    }


def _lock_purpose_claims(connection) -> None:
    """Hold the named constraint against DDL while ordinary claim DML continues."""
    # Keep any stricter connection setting; both bounds last only this transaction.
    for name, maximum_ms in (
        ("statement_timeout", PURPOSE_STATEMENT_TIMEOUT_MS),
        ("lock_timeout", PURPOSE_LOCK_TIMEOUT_MS),
    ):
        timeout = connection.execute(
            "select setting::bigint from pg_catalog.pg_settings where name=%s", (name,)
        ).fetchone()[0]
        bounded = min(timeout, maximum_ms) if timeout else maximum_ms
        connection.execute(
            "select pg_catalog.set_config(%s,%s,true)", (name, f"{bounded}ms")
        )
    connection.execute(
        "lock table only app_private.oom_protected_action_claims "
        "in share update exclusive mode"
    )


def _verify_purpose_downstream(connection) -> dict:
    """Prove the recorded 18-kind state; never execute or re-record its migration."""
    _lock_purpose_claims(connection)
    _load_sql(PURPOSE_MIGRATION)
    # FOR SHARE also excludes non-key description UPDATE, unlike KEY SHARE.
    # The authenticated catalogue includes migration_log's primary key.
    logs = connection.execute(
        "select migration_id,description,applied_at "
        "from only app_private.migration_log where migration_id=%s for share",
        (PURPOSE_MIGRATION.migration_id,),
    ).fetchall()
    if (len(logs) != 1 or logs[0][0] != PURPOSE_MIGRATION.migration_id
            or logs[0][1] != EXPECTED_MIGRATION_LOG_DESCRIPTIONS[PURPOSE_MIGRATION.migration_id]
            or logs[0][2] is None):
        raise RuntimeError("migration_purpose_log_missing_or_changed")
    definition, kinds = _constraint_readback(connection, *PURPOSE_CONSTRAINT_IDENTITY)
    if definition != PURPOSE_CURRENT_CONSTRAINT_DEFINITION or kinds != PURPOSE_ACTION_KINDS:
        raise RuntimeError("migration_purpose_constraint_mismatch")
    acl = _verify_protected_claim_acl(connection)
    return {
        "migration_id": PURPOSE_MIGRATION.migration_id,
        "migration_sha256": PURPOSE_MIGRATION.sha256,
        "migration_log_description_sha256": hashlib.sha256(logs[0][1].encode()).hexdigest(),
        "migration_log_applied_at": logs[0][2].astimezone(timezone.utc).isoformat(),
        "constraint_json_sha256": _json_sha256(definition),
        "action_kinds": list(kinds),
        "protected_claim_acl": acl,
    }


def _verify_purpose_prefix_custody(connection, *, service_id: str) -> dict:
    """Use existing immutable baseline/anchored receipt modes, without adopting."""
    baseline = _load_baseline(connection)
    baseline_ids = set(baseline["migration_ids"] if baseline else ())
    prefix = ALLOWLIST[:8]
    if not baseline_ids.issubset({item.migration_id for item in prefix}):
        raise RuntimeError("migration_purpose_baseline_outside_prefix")
    custody = []
    for item in prefix:
        if item.migration_id in baseline_ids:
            if connection.execute(
                "select exists(select 1 from app_private.production_migration_receipts "
                "where migration_id=%s and outcome='applied')", (item.migration_id,),
            ).fetchone()[0]:
                raise RuntimeError("migration_purpose_baseline_receipt_overlap")
            custody.append({"migration_id": item.migration_id, "mode": "baseline"})
            continue
        receipt = _verify_receipt_row(
            connection, item, None, service_id=service_id, outcome="applied",
            create_anchor=False,
        )
        if receipt["identity_anchor_missing"]:
            raise RuntimeError("migration_purpose_unanchored_receipt")
        custody.append({
            "migration_id": item.migration_id, "mode": "anchored_receipt",
            "receipt_id": receipt["receipt_id"],
            "identity_sha256": receipt["identity_sha256"],
        })
    return {"baseline": baseline, "items": custody}


def _verify_purpose_catalog_transition(connection, latest, manifest, digest, *, service_id):
    """Admit precisely one known old/new catalogue pair, retaining both originals."""
    pins = PURPOSE_CATALOG_TRANSITION
    if (service_id != pins.service_id or latest[0] != pins.checkpoint_id
            or latest[5] != pins.checkpoint_source_commit or latest[6] != pins.service_id
            or len(latest[1]) != 8 or latest[1] != _allowlist_payload(ALLOWLIST[:8])
            or latest[2] != pins.allowlist_sha256 or latest[3] != pins.old_catalog_sha256
            or digest != pins.current_catalog_sha256):
        raise RuntimeError("migration_purpose_transition_identity_mismatch")
    old = latest[4]
    if (_json_sha256(old) != pins.old_catalog_sha256
            or _json_sha256(manifest) != pins.current_catalog_sha256):
        raise RuntimeError("migration_purpose_transition_catalog_digest_mismatch")
    def named_row(catalog):
        rows = catalog.get("constraints")
        if not isinstance(rows, list):
            raise RuntimeError("migration_purpose_transition_constraint_inventory")
        matches = [(i, row) for i, row in enumerate(rows)
                   if isinstance(row, list) and tuple(row[:3]) == PURPOSE_CONSTRAINT_IDENTITY]
        if len(matches) != 1 or len(matches[0][1]) != 8:
            raise RuntimeError("migration_purpose_transition_constraint_identity")
        return matches[0]
    old_index, old_row = named_row(old)
    new_index, new_row = named_row(manifest)
    if (old_index != new_index or old_row[:7] != new_row[:7]
            or old_row[3:7] != ["c", False, False, True]
            or old_row[7] != PURPOSE_OLD_CONSTRAINT_DEFINITION
            or new_row[7] != PURPOSE_CURRENT_CONSTRAINT_DEFINITION):
        raise RuntimeError("migration_purpose_transition_constraint_mismatch")
    # Construct the one explicit expected successor; no normalization of either input.
    expected = json.loads(json.dumps(old))
    expected["constraints"][old_index][7] = PURPOSE_CURRENT_CONSTRAINT_DEFINITION
    if expected != manifest or _json_sha256(expected) != digest:
        raise RuntimeError("migration_purpose_transition_other_catalog_drift")
    purpose = _verify_purpose_downstream(connection)
    custody = _verify_purpose_prefix_custody(connection, service_id=service_id)
    return {
        "transition_id": PURPOSE_TRANSITION_ID,
        "old_catalog_sha256": pins.old_catalog_sha256,
        "current_catalog_sha256": pins.current_catalog_sha256,
        "purpose": purpose, "prefix_custody": custody,
        "original_checkpoint_preserved": True,
    }


def _prior_catalog_without_prepared_restoration(connection, manifest, *, migration_id=accounting_index.RESTORATION_MIGRATION_ID):
    result = manifest
    for contract in accounting_index._contracts(migration_id):
        name, definition, _create, _error = contract
        identity = ("public", "sam_live_stock_conversation_review_events", name)
        rows = [row for row in result.get("indexes", []) if tuple(row[:3]) == identity]
        if not rows:
            continue
        expected = [*identity, False, False, True, True, definition]
        if len(rows) != 1 or list(rows[0]) != expected:
            raise RuntimeError(_error + "_catalog_mismatch")
        accounting_index._verify_contract(connection, contract)
        result = {**result, "indexes": [row for row in result["indexes"]
                                       if tuple(row[:3]) != identity]}
    return result


def _verify_catalog_checkpoint(connection, *, service_id: str | None = None) -> dict:
    _lock_purpose_claims(connection)
    rows = connection.execute(
        """select checkpoint_id::text,allowlist_json,allowlist_sha256,
                  catalog_sha256,catalog_json,source_commit,
                  render_service_id,render_instance_id,created_at
             from app_private.production_migration_catalog_checkpoints
            order by jsonb_array_length(allowlist_json) desc,created_at desc,checkpoint_id desc"""
    ).fetchall()
    if not rows:
        raise RuntimeError("migration_catalog_checkpoint_required")
    current_payload = _allowlist_payload()
    validated = []
    for row in rows:
        payload = row[1]
        if (
            not isinstance(payload, list)
            or not payload
            or payload != current_payload[: len(payload)]
            or row[2] != _json_sha256(payload)
            or row[3] != _json_sha256(row[4])
            or not HEX_COMMIT.fullmatch(str(row[5] or ""))
            or not str(row[6] or "").startswith(("srv-", "crn-"))
            or not str(row[7] or "").strip()
        ):
            raise RuntimeError("migration_catalog_checkpoint_identity_mismatch")
        validated.append(row)
    latest = validated[0]
    if len(validated) > 1 and len(validated[1][1]) == len(latest[1]):
        raise RuntimeError("migration_catalog_checkpoint_latest_ambiguous")
    # Scope is derived from the exact migration identities recorded in the
    # checkpoint, not from its distance from today's allowlist tail.  A later
    # migration may add no catalog functions (as with the HERDMASTER action-
    # kind admission), so positional inference would incorrectly subtract a
    # function that the prior checkpoint already and immutably covered.
    checkpoint_ids = {str(item.get("migration_id") or "") for item in latest[1]}
    unavailable_functions = set()
    if "202608250001_fence_green_print_lease_device_binding" not in checkpoint_ids:
        unavailable_functions.update({
            "app_private.green_print_job_device_active",
            "app_private.recover_document_print_job_lease",
            "app_private.renew_document_print_job_lease",
        })
    if "202608250002_adopt_green_lost_pre_attempt_claim" not in checkpoint_ids:
        unavailable_functions.add("app_private.claim_document_print_job")
    if ROOTLINE_A_MIGRATION_ID not in checkpoint_ids:
        unavailable_functions.update(ROOTLINE_CATALOG_FUNCTIONS)
    expected_relations = [
        name for name in CATALOG_RELATIONS
        if (ROOTLINE_A_MIGRATION_ID in checkpoint_ids or name not in ROOTLINE_CATALOG_RELATIONS)
        and (accounting_index.MIGRATION_ID in checkpoint_ids or name != accounting_index.TABLE_NAME)
    ]
    if charlie_access.MIGRATION_ID in checkpoint_ids:
        expected_relations += list(charlie_access.RELATIONS)
    if charlie_ledger.MIGRATION_ID in checkpoint_ids:
        expected_relations += list(charlie_ledger.RELATIONS)
    if charlie_email.MIGRATION_ID in checkpoint_ids:
        expected_relations += list(charlie_email.RELATIONS)
    if charlie_ceo.MIGRATION_ID in checkpoint_ids:
        expected_relations += list(charlie_ceo.RELATIONS)
    expected_functions = [
        name for name in CATALOG_FUNCTIONS if name not in unavailable_functions
    ]
    if manager_index.MIGRATION_ID in checkpoint_ids:
        expected_relations += [manager_index.TABLE_NAME]
        expected_functions += [manager_index.FUNCTION_NAME]
    expected_scope = {
        "relations": expected_relations,
        "functions": expected_functions,
        "schemas": ["app_private"],
    }
    if latest[4].get("scope") != expected_scope:
        raise RuntimeError("migration_catalog_checkpoint_scope_mismatch")
    manifest, digest = _catalog_snapshot(
        connection, relations=expected_relations, functions=expected_functions
    )
    # A concurrent restoration build can survive a rolled-back receipt transaction.
    # Compare the immutable predecessor without only those exact valid additive rows;
    # every other catalog field still must match. Once receipted, no subtraction.
    restoration_id = accounting_index.RESTORATION_MIGRATION_ID
    if (restoration_id not in checkpoint_ids
            and any(item.migration_id == restoration_id for item in ALLOWLIST)):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest)
        digest = _json_sha256(manifest)
    camp_id = accounting_index.CAMP_MIGRATION_ID
    if (camp_id not in checkpoint_ids
            and any(item.migration_id == camp_id for item in ALLOWLIST)):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=camp_id)
        digest = _json_sha256(manifest)
    auxiliary_id = accounting_index.AUXILIARY_MIGRATION_ID
    if (auxiliary_id not in checkpoint_ids
            and any(item.migration_id == auxiliary_id for item in ALLOWLIST)):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=auxiliary_id)
        digest = _json_sha256(manifest)
    notification_id = accounting_index.NOTIFICATION_MIGRATION_ID
    if (notification_id not in checkpoint_ids
            and any(item.migration_id == notification_id for item in ALLOWLIST)):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=notification_id)
        digest = _json_sha256(manifest)
    borehole_id = accounting_index.BOREHOLE_MIGRATION_ID
    if borehole_id not in checkpoint_ids and any(item.migration_id == borehole_id for item in ALLOWLIST):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=borehole_id)
        digest = _json_sha256(manifest)
    reassessment_id = accounting_index.REASSESSMENT_MIGRATION_ID
    if reassessment_id not in checkpoint_ids and any(item.migration_id == reassessment_id for item in ALLOWLIST):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=reassessment_id)
        digest = _json_sha256(manifest)
    containment_id = accounting_index.CONTAINMENT_MIGRATION_ID
    if containment_id not in checkpoint_ids and any(item.migration_id == containment_id for item in ALLOWLIST):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=containment_id)
        digest = _json_sha256(manifest)
    parent_history_id = accounting_index.PARENT_HISTORY_MIGRATION_ID
    if parent_history_id not in checkpoint_ids and any(item.migration_id == parent_history_id for item in ALLOWLIST):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=parent_history_id)
        digest = _json_sha256(manifest)
    eskom_id = accounting_index.ESKOM_MIGRATION_ID
    if eskom_id not in checkpoint_ids and any(item.migration_id == eskom_id for item in ALLOWLIST):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=eskom_id)
        digest = _json_sha256(manifest)
    delivered_id = accounting_index.DELIVERED_MIGRATION_ID
    if delivered_id not in checkpoint_ids and any(item.migration_id == delivered_id for item in ALLOWLIST):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=delivered_id)
        digest = _json_sha256(manifest)
    candidate_id = accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID
    if candidate_id not in checkpoint_ids and any(item.migration_id == candidate_id for item in ALLOWLIST):
        manifest = _prior_catalog_without_prepared_restoration(connection, manifest, migration_id=candidate_id)
        digest = _json_sha256(manifest)
    transition = None
    if digest != latest[3] or manifest != latest[4]:
        try:
            transition = _verify_purpose_catalog_transition(
                connection, latest, manifest, digest, service_id=service_id
            )
        except RuntimeError as exc:
            raise RuntimeError(
                f"migration_catalog_drift:checkpoint={latest[3]}:current={digest}:{exc}"
            ) from exc
    result = {
        "checkpoint_id": latest[0],
        "allowlist": latest[1],
        "allowlist_sha256": latest[2],
        "catalog_sha256": latest[3],
    }
    if transition:
        result["recorded_purpose_transition"] = transition
    return result


def _ensure_catalog_checkpoint(
    connection,
    *,
    commit: str,
    service_id: str,
    instance_id: str,
    prior_purpose_checkpoint: dict | None = None,
) -> dict:
    payload = _allowlist_payload()
    allowlist_sha256 = _json_sha256(payload)
    manifest, catalog_sha256 = _catalog_snapshot(connection)
    if prior_purpose_checkpoint is not None:
        # A's objects are outside prefix 8. Recheck that entire old scope after
        # A's readback and immediately before sealing the distinct successor.
        current_prior = _verify_catalog_checkpoint(connection, service_id=service_id)
        if current_prior != prior_purpose_checkpoint:
            raise RuntimeError("migration_purpose_transition_changed_before_checkpoint")
    existing = connection.execute(
        """select checkpoint_id::text,catalog_sha256,catalog_json
             from app_private.production_migration_catalog_checkpoints
            where allowlist_sha256=%s""",
        (allowlist_sha256,),
    ).fetchall()
    if existing:
        if len(existing) != 1 or existing[0][1] != catalog_sha256 or existing[0][2] != manifest:
            raise RuntimeError("migration_catalog_checkpoint_conflict")
        return {
            "checkpoint_id": existing[0][0],
            "allowlist_sha256": allowlist_sha256,
            "catalog_sha256": catalog_sha256,
            "created_now": False,
        }
    checkpoint_id = str(uuid.uuid4())
    connection.execute(
        """insert into app_private.production_migration_catalog_checkpoints
           (checkpoint_id,allowlist_json,allowlist_sha256,catalog_sha256,
            catalog_json,source_commit,render_service_id,render_instance_id)
           values(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            checkpoint_id,
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            allowlist_sha256,
            catalog_sha256,
            json.dumps(manifest, sort_keys=True, separators=(",", ":")),
            commit,
            service_id,
            instance_id,
        ),
    )
    stored = connection.execute(
        """select allowlist_json,allowlist_sha256,catalog_sha256,catalog_json
             from app_private.production_migration_catalog_checkpoints
            where checkpoint_id=%s""",
        (checkpoint_id,),
    ).fetchone()
    if stored != (payload, allowlist_sha256, catalog_sha256, manifest):
        raise RuntimeError("migration_catalog_checkpoint_insert_readback_mismatch")
    return {
        "checkpoint_id": checkpoint_id,
        "allowlist_sha256": allowlist_sha256,
        "catalog_sha256": catalog_sha256,
        "created_now": True,
    }


def _anchor_verified_receipt_identity(connection, receipt: dict) -> dict:
    if receipt.get("identity_anchor_missing"):
        connection.execute(
            """insert into app_private.production_migration_receipt_identity_anchors
               (receipt_id,identity_sha256) values(%s,%s)""",
            (receipt["receipt_id"], receipt["identity_sha256"]),
        )
        receipt = {**receipt, "identity_anchored_now": True, "identity_anchor_missing": False}
    return receipt


def _verify_migration_precondition(
    connection,
    item: AllowedMigration,
    *,
    already_applied: bool,
) -> str | dict:
    if item.migration_id == manager_index.MIGRATION_ID:
        manager_index.verify_target(connection)
        manager_index.verify_index(connection)
        _verify_migration_log(connection, item.migration_id, required=already_applied)
        return "target" if already_applied else "prepared"
    if item.migration_id == charlie_ceo.MIGRATION_ID:
        if already_applied:
            return charlie_ceo.verify(connection, _catalog_snapshot)
        return charlie_ceo.prepare(connection, _catalog_snapshot)
    if item.migration_id == charlie_email.MIGRATION_ID:
        if already_applied:
            return charlie_email.verify(connection, _catalog_snapshot)
        return charlie_email.prepare(connection, _catalog_snapshot)
    if item.migration_id == charlie_ledger.MIGRATION_ID:
        if already_applied:
            return charlie_ledger.verify(connection, _catalog_snapshot)
        return charlie_ledger.prepare(connection, _catalog_snapshot)
    if item.migration_id == charlie_access.MIGRATION_ID:
        if already_applied:
            return charlie_access.verify(connection, _catalog_snapshot)
        return charlie_access.prepare(connection, _catalog_snapshot)
    if item.migration_id in accounting_index.MIGRATION_IDS:
        accounting_index.verify_index(connection, migration_id=item.migration_id)
        _verify_migration_log(connection, item.migration_id, required=already_applied)
        return "target" if already_applied else "prepared"
    if item.migration_id == ROOTLINE_E_MIGRATION_ID:
        _verify_rootline_e_history(connection, item, target=already_applied)
        return "target" if already_applied else "predecessor"
    if item.migration_id == ROOTLINE_A_MIGRATION_ID:
        _verify_rootline_a_history(connection, item, target=already_applied)
        return "target" if already_applied else "predecessor"
    if item.migration_id == GREEN_LOST_LEDGER_MIGRATION_ID:
        target_error = None
        try:
            _verify_green_device_functions(connection, item.filename, GREEN_CLAIM_FUNCTION)
        except RuntimeError as exc:
            target_error = exc
        if target_error is None:
            if not already_applied:
                raise RuntimeError("migration_precondition_green_claim_target_without_receipt")
            return "target"
        try:
            _verify_green_device_functions(
                connection,
                "202608210001_create_green_print_jobs.sql",
                GREEN_CLAIM_FUNCTION,
            )
        except RuntimeError as exc:
            raise RuntimeError(
                f"migration_precondition_green_claim_function_drift:{exc}"
            ) from exc
        if already_applied:
            raise RuntimeError("migration_precondition_green_claim_predecessor_with_receipt")
        return "predecessor"
    if item.migration_id == GREEN_DEVICE_FENCE_MIGRATION_ID:
        target_error = None
        try:
            _verify_green_device_functions(connection, item.filename)
        except RuntimeError as exc:
            target_error = exc
        if target_error is None:
            if not already_applied:
                raise RuntimeError("migration_precondition_green_target_without_receipt")
            return "target"
        try:
            _verify_green_device_predecessor(connection)
        except RuntimeError as exc:
            raise RuntimeError(
                f"migration_precondition_green_function_drift:{exc}"
            ) from exc
        if already_applied:
            raise RuntimeError("migration_precondition_green_predecessor_with_receipt")
        return "predecessor"
    historical_relations = HISTORICAL_CREATED_RELATIONS.get(item.migration_id, ())
    if historical_relations and not already_applied:
        existing = [name for name in historical_relations if connection.execute(
            "select pg_catalog.to_regclass(%s) is not null", (name,)
        ).fetchone()[0]]
        if existing:
            raise RuntimeError(f"migration_precondition_historical_object_exists:{existing}")
    if item.migration_id == "202608220001_extend_litter_supersession_for_fact_corrections":
        _verify_litter_validator_trigger(connection)
        _, reasons = _constraint_readback(
            connection,
            "public",
            "litter_supersessions",
            "litter_supersessions_reason_check",
        )
        nullable = _mating_id_nullable(connection)
        if reasons == PREDECESSOR_LITTER_SUPERSESSION_REASONS:
            if already_applied or nullable:
                raise RuntimeError("migration_precondition_litter_predecessor_mismatch")
            _function_readback(
                connection, "202607300001_create_litter_supersession_rail.sql"
            )
            _verify_migration_log(connection, item.migration_id, required=False)
            return "predecessor"
        if reasons == EXPECTED_LITTER_SUPERSESSION_REASONS:
            if not nullable:
                raise RuntimeError("migration_precondition_litter_target_mismatch")
            _function_readback(
                connection,
                "202608220001_extend_litter_supersession_for_fact_corrections.sql",
            )
            _verify_migration_log(connection, item.migration_id, required=True)
            return "target"
        raise RuntimeError(f"migration_precondition_litter_constraint_mismatch:{reasons}")
    if item.migration_id == "202608220002_allow_herdmaster_farrowing_protected_claims":
        _verify_protected_claim_acl(connection)
        _, action_kinds = _constraint_readback(
            connection,
            "app_private",
            "oom_protected_action_claims",
            "oom_protected_action_claims_action_kind_check",
        )
        if action_kinds == FARROWING_PREDECESSOR_ACTION_KINDS:
            if already_applied:
                raise RuntimeError("migration_precondition_action_predecessor_mismatch")
            _verify_migration_log(connection, item.migration_id, required=False)
            return "predecessor"
        if action_kinds == PREDECESSOR_PROTECTED_ACTION_KINDS:
            _verify_migration_log(connection, item.migration_id, required=True)
            return "target"
        if action_kinds == PURPOSE_ACTION_KINDS and already_applied:
            _verify_purpose_downstream(connection)
            _verify_migration_log(connection, item.migration_id, required=True)
            _verify_migration_log(
                connection, "202608260001_allow_herdmaster_litter_actions_protected_claims",
                required=True,
            )
            return "recorded_purpose_downstream"
        if action_kinds == EXPECTED_PROTECTED_ACTION_KINDS and already_applied:
            # A later append-only migration legitimately supersedes this
            # migration's target.  Prove both ordered migration-log facts;
            # never treat an unreceipted constraint expansion as replay.
            _verify_migration_log(connection, item.migration_id, required=True)
            _verify_migration_log(
                connection,
                "202608260001_allow_herdmaster_litter_actions_protected_claims",
                required=True,
            )
            return "downstream_target"
        raise RuntimeError(f"migration_precondition_action_constraint_mismatch:{action_kinds}")
    if item.migration_id == "202608260001_allow_herdmaster_litter_actions_protected_claims":
        _verify_protected_claim_acl(connection)
        _, action_kinds = _constraint_readback(connection, "app_private",
            "oom_protected_action_claims", "oom_protected_action_claims_action_kind_check")
        if action_kinds == PREDECESSOR_PROTECTED_ACTION_KINDS:
            if already_applied:
                raise RuntimeError("migration_precondition_litter_actions_predecessor_mismatch")
            _verify_migration_log(connection, item.migration_id, required=False)
            return "predecessor"
        if action_kinds == PURPOSE_ACTION_KINDS and already_applied:
            _verify_purpose_downstream(connection)
            _verify_migration_log(connection, item.migration_id, required=True)
            return "recorded_purpose_downstream"
        if action_kinds == EXPECTED_PROTECTED_ACTION_KINDS:
            _verify_migration_log(connection, item.migration_id, required=True)
            return "target"
        raise RuntimeError(f"migration_precondition_litter_actions_constraint_mismatch:{action_kinds}")
    if item.migration_id == "202608200001_add_sales_financial_disposition" and not already_applied:
        columns = connection.execute(
            """select column_name from information_schema.columns where table_schema='public'
               and table_name='sales_transactions' and column_name in
               ('financial_disposition','receivable_total','financial_disposition_evidence_json','financial_disposition_evidence_sha256')"""
        ).fetchall()
        if columns:
            raise RuntimeError("migration_precondition_historical_financial_columns_exist")
    return "historical_absent" if not already_applied else "historical_receipted"


def _verify_migration_readback(connection, item: AllowedMigration, *, preimage=None) -> dict:
    if item.migration_id == manager_index.MIGRATION_ID:
        manager_index.verify_target(connection)
        manager_index.verify_index(connection)
        _verify_migration_log(connection, item.migration_id, required=True)
        return {"index_exact_valid_ready_live": True, "migration_log_present": True}
    if item.migration_id == charlie_ceo.MIGRATION_ID:
        return charlie_ceo.verify(connection, _catalog_snapshot, before=preimage)
    if item.migration_id == charlie_email.MIGRATION_ID:
        return charlie_email.verify(connection, _catalog_snapshot, before=preimage)
    if item.migration_id == charlie_ledger.MIGRATION_ID:
        return charlie_ledger.verify(connection, _catalog_snapshot, before=preimage)
    if item.migration_id == charlie_access.MIGRATION_ID:
        return charlie_access.verify(connection, _catalog_snapshot, before=preimage)
    if item.migration_id in accounting_index.MIGRATION_IDS:
        accounting_index.verify_index(connection, migration_id=item.migration_id)
        _verify_migration_log(connection, item.migration_id, required=True)
        return {"index_exact_valid_ready": True, "migration_log_present": True}
    if item.migration_id == ROOTLINE_E_MIGRATION_ID:
        return _verify_rootline_e_history(connection, item, target=True)
    if item.migration_id == ROOTLINE_A_MIGRATION_ID:
        return _verify_rootline_a_history(connection, item, target=True)
    if item.migration_id == GREEN_LOST_LEDGER_MIGRATION_ID:
        functions = _verify_green_device_functions(
            connection, item.filename, GREEN_CLAIM_FUNCTION
        )
        description = _verify_migration_log(connection, item.migration_id, required=True)
        return {
            "migration_receipt_required": True,
            "lost_ledger_adoption_function_count": len(functions),
            "migration_log_description_sha256": hashlib.sha256(
                description.encode("utf-8")
            ).hexdigest(),
            "functions": functions,
        }
    if item.migration_id == GREEN_DEVICE_FENCE_MIGRATION_ID:
        functions = _verify_green_device_functions(connection, item.filename)
        return {
            "migration_receipt_required": True,
            "device_fence_function_count": len(functions),
            "functions": functions,
        }
    if item.migration_id == "202608220001_extend_litter_supersession_for_fact_corrections":
        trigger = _verify_litter_validator_trigger(connection)
        constraint, reasons = _constraint_readback(
            connection,
            "public",
            "litter_supersessions",
            "litter_supersessions_reason_check",
        )
        if reasons != EXPECTED_LITTER_SUPERSESSION_REASONS:
            raise RuntimeError(f"migration_readback_reason_constraint_mismatch:{reasons}")
        if not _mating_id_nullable(connection):
            raise RuntimeError("migration_readback_mating_id_not_nullable")
        function_body, function_definition = _function_readback(
            connection,
            "202608220001_extend_litter_supersession_for_fact_corrections.sql",
        )
        log_description = _verify_migration_log(
            connection, item.migration_id, required=True
        )
        return {
            "migration_log_present": True,
            "migration_log_description_sha256": hashlib.sha256(
                log_description.encode("utf-8")
            ).hexdigest(),
            "reason_constraint_sha256": hashlib.sha256(constraint.encode("utf-8")).hexdigest(),
            "reason_values": list(reasons),
            "validate_litter_supersession_body_sha256": hashlib.sha256(
                function_body.encode("utf-8")
            ).hexdigest(),
            "validate_litter_supersession_sha256": hashlib.sha256(
                function_definition.encode("utf-8")
            ).hexdigest(),
            "validator_trigger": trigger,
        }
    if item.migration_id == "202608220002_allow_herdmaster_farrowing_protected_claims":
        acl = _verify_protected_claim_acl(connection)
        constraint, action_kinds = _constraint_readback(
            connection,
            "app_private",
            "oom_protected_action_claims",
            "oom_protected_action_claims_action_kind_check",
        )
        if action_kinds == PURPOSE_ACTION_KINDS:
            _verify_purpose_downstream(connection)
        if action_kinds not in (
            PREDECESSOR_PROTECTED_ACTION_KINDS,
            EXPECTED_PROTECTED_ACTION_KINDS,
            PURPOSE_ACTION_KINDS,
        ):
            raise RuntimeError(f"migration_readback_action_constraint_mismatch:{action_kinds}")
        if action_kinds in (EXPECTED_PROTECTED_ACTION_KINDS, PURPOSE_ACTION_KINDS):
            _verify_migration_log(
                connection,
                "202608260001_allow_herdmaster_litter_actions_protected_claims",
                required=True,
            )
        log_description = _verify_migration_log(
            connection, item.migration_id, required=True
        )
        return {
            "migration_log_present": True,
            "migration_log_description_sha256": hashlib.sha256(
                log_description.encode("utf-8")
            ).hexdigest(),
            "action_kind_constraint_sha256": hashlib.sha256(
                constraint.encode("utf-8")
            ).hexdigest(),
            "action_kinds": list(action_kinds),
            "protected_claim_acl": acl,
        }
    if item.migration_id == "202608260001_allow_herdmaster_litter_actions_protected_claims":
        acl = _verify_protected_claim_acl(connection)
        constraint, action_kinds = _constraint_readback(connection, "app_private",
            "oom_protected_action_claims", "oom_protected_action_claims_action_kind_check")
        if action_kinds == PURPOSE_ACTION_KINDS:
            _verify_purpose_downstream(connection)
        elif action_kinds != EXPECTED_PROTECTED_ACTION_KINDS:
            raise RuntimeError(f"migration_readback_litter_actions_constraint_mismatch:{action_kinds}")
        description = _verify_migration_log(connection, item.migration_id, required=True)
        return {"migration_log_present": True,
            "migration_log_description_sha256": hashlib.sha256(description.encode()).hexdigest(),
            "action_kind_constraint_sha256": hashlib.sha256(constraint.encode()).hexdigest(),
            "action_kinds": list(action_kinds), "protected_claim_acl": acl}
    description = _migration_log_description(connection, item.migration_id)
    if not description:
        raise RuntimeError(f"migration_readback_historical_log_missing:{item.migration_id}")
    for relation in HISTORICAL_CREATED_RELATIONS.get(item.migration_id, ()):
        if not connection.execute("select pg_catalog.to_regclass(%s) is not null", (relation,)).fetchone()[0]:
            raise RuntimeError(f"migration_readback_historical_relation_missing:{relation}")
    return {"migration_log_present": True, "migration_log_description_sha256": hashlib.sha256(description.encode()).hexdigest()}


def _prepare_accounting_index(connection, runtime_env, *, service_id):
    """Only the initialized, verified production prefix may prepare this index.

    Verification (including existing protective locks) precedes concurrent DDL.
    Normal transaction gates run again afterward. A later rollback leaves only
    the valid prepared index; replay verifies it and then retries the transaction.
    """
    selected = next((item for item in reversed(ALLOWLIST)
                     if item.migration_id in accounting_index.MIGRATION_IDS), None)
    if selected is None:
        return None
    if any(runtime_env.get(name, "").strip() for name in (
        "RENDER_MIGRATION_BASELINE_IDS", "RENDER_MIGRATION_BASELINE_CATALOG_SHA256",
        "RENDER_MIGRATION_BASELINE_AUTHORIZATION_ID", "RENDER_MIGRATION_LEGACY_ADOPTION_JSON",
        "RENDER_MIGRATION_LEGACY_ADOPTION_AUTHORIZATION_ID", "RENDER_MIGRATION_LEGACY_ADOPTION_PACKET_SHA256",
    )):
        raise RuntimeError("rootline_accounting_index_requires_initialized_prefix")
    # No bootstrap or log write is allowed before this eligibility gate.
    with connection.transaction():
        _verify_private_schema(connection, required=True)
        for relation in (
            "app_private.production_migration_receipts",
            "app_private.production_migration_receipt_identity_anchors",
            "app_private.production_migration_baselines",
            "app_private.production_migration_catalog_checkpoints",
        ):
            if not connection.execute("select pg_catalog.to_regclass(%s) is not null", (relation,)).fetchone()[0]:
                raise RuntimeError("rootline_accounting_index_requires_initialized_prefix")
        _verify_receipt_guard(connection)
        _verify_catalog_checkpoint(connection, service_id=service_id)
        baseline = _load_baseline(connection)
        baseline_ids = set(baseline["migration_ids"] if baseline else ())
        security_tail = any(item.migration_id == charlie_access.MIGRATION_ID for item in ALLOWLIST)
        ledger_tail = any(item.migration_id == charlie_ledger.MIGRATION_ID for item in ALLOWLIST)
        email_tail = any(item.migration_id == charlie_email.MIGRATION_ID for item in ALLOWLIST)
        ceo_tail = any(item.migration_id == charlie_ceo.MIGRATION_ID for item in ALLOWLIST)
        index_prefix = (ALLOWLIST[:-2] if ceo_tail else ALLOWLIST[:-1]) if email_tail else ALLOWLIST
        candidate_tail = selected.migration_id == accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID
        delivered_tail = selected.migration_id == accounting_index.DELIVERED_MIGRATION_ID
        if ceo_tail:
            # CEO26 may be pending only after the exact fully receipted25 prefix.
            if (len(ALLOWLIST) != 26
                    or ALLOWLIST[-1].migration_id != charlie_ceo.MIGRATION_ID
                    or ALLOWLIST[-2].migration_id != charlie_email.MIGRATION_ID
                    or _json_sha256(_allowlist_payload(ALLOWLIST[:-1])) != charlie_ceo.PRIOR_PREFIX_SHA256
                    or not email_tail or not candidate_tail
                    or index_prefix[-1] != selected
                    or _json_sha256(_allowlist_payload(index_prefix)) != charlie_email.PRIOR_PREFIX_SHA256):
                raise RuntimeError("charlie_ceo_requires_exact_receipted25_prefix")
            if not connection.execute("select exists(select 1 from app_private.production_migration_receipts where migration_id=%s and outcome='applied')", (charlie_email.MIGRATION_ID,)).fetchone()[0]:
                raise RuntimeError("charlie_ceo_requires_exact_receipted25_prefix")
        elif email_tail:
            # Gmail25 requires the complete, already-receipted ROOT24.
            # Missing predecessors are refused, never batched into this stage.
            if (len(ALLOWLIST) != 25
                    or ALLOWLIST[-1].migration_id != charlie_email.MIGRATION_ID
                    or index_prefix[-1] != selected
                    or not candidate_tail
                    or _json_sha256(_allowlist_payload(index_prefix)) != charlie_email.PRIOR_PREFIX_SHA256):
                raise RuntimeError("charlie_email_requires_exact_receipted_rootline24_prefix")
            if not connection.execute("select exists(select 1 from app_private.production_migration_receipts where migration_id=%s and outcome='applied')", (accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID,)).fetchone()[0]:
                raise RuntimeError("charlie_email_requires_exact_receipted_rootline24_prefix")
        if candidate_tail:
            if (len(index_prefix) != 24 or index_prefix[-1] != selected
                    or index_prefix[-2].migration_id != accounting_index.DELIVERED_MIGRATION_ID
                    or _json_sha256(_allowlist_payload(index_prefix[:-1])) != '6fd217bdf9d66db2eaa8a47b4c26a3b6ec65a9f41f9c7e5a029c3565cbb81fac'):
                raise RuntimeError("rootline_notification_candidate_requires_exact_receipted_23_prefix")
            if not connection.execute("select exists(select 1 from app_private.production_migration_receipts where migration_id=%s and outcome='applied')", (accounting_index.DELIVERED_MIGRATION_ID,)).fetchone()[0]:
                raise RuntimeError("rootline_notification_candidate_requires_exact_receipted_23_prefix")
        if delivered_tail:
            if (len(index_prefix) != 23 or index_prefix[-1] != selected
                    or index_prefix[-2].migration_id != accounting_index.ESKOM_MIGRATION_ID
                    or _json_sha256(_allowlist_payload(index_prefix[:-1])) != '16519128613097a8c696c5f4c0d82a49254bfd7ff1085ad9370dddc887738be9'):
                raise RuntimeError("rootline_delivered_requires_exact_receipted_22_prefix")
            if not connection.execute("select exists(select 1 from app_private.production_migration_receipts where migration_id=%s and outcome='applied')", (accounting_index.ESKOM_MIGRATION_ID,)).fetchone()[0]:
                raise RuntimeError("rootline_delivered_requires_exact_receipted_22_prefix")
        eskom_tail = selected.migration_id == accounting_index.ESKOM_MIGRATION_ID
        if eskom_tail:
            # This successor cannot prepare by batching either permission tail.
            # The loop below verifies every existing receipt/baseline and postimage.
            if (len(index_prefix) != 22 or index_prefix[-1] != selected
                    or index_prefix[-2].migration_id != charlie_ledger.MIGRATION_ID
                    or index_prefix[-3].migration_id != charlie_access.MIGRATION_ID
                    or index_prefix[-4].migration_id != accounting_index.REASSESSMENT_MIGRATION_ID):
                raise RuntimeError("rootline_eskom_requires_exact_receipted_21_prefix")
        if ledger_tail and not (eskom_tail or delivered_tail or candidate_tail):
            if (ALLOWLIST[-1].migration_id != charlie_ledger.MIGRATION_ID
                    or ALLOWLIST[-2].migration_id != charlie_access.MIGRATION_ID
                    or ALLOWLIST[-3] != selected):
                raise RuntimeError("charlie_ledger_requires_exact_receipted_security_prefix")
            if not connection.execute("select exists(select 1 from app_private.production_migration_receipts where migration_id=%s and outcome='applied')", (charlie_access.MIGRATION_ID,)).fetchone()[0]:
                raise RuntimeError("charlie_ledger_requires_exact_receipted_security_prefix")
        if security_tail and not (eskom_tail or delivered_tail or candidate_tail):
            offset = -2 if ledger_tail else -1
            if ALLOWLIST[offset].migration_id != charlie_access.MIGRATION_ID or ALLOWLIST[offset-1] != selected:
                raise RuntimeError("charlie_access_requires_exact_receipted_index_prefix")
            if not connection.execute("select exists(select 1 from app_private.production_migration_receipts where migration_id=%s and outcome='applied')", (selected.migration_id,)).fetchone()[0]:
                raise RuntimeError("charlie_access_requires_exact_receipted_index_prefix")
        for ordinal, item in enumerate(ALLOWLIST, 1):
            exists = connection.execute("""select exists(select 1
                from app_private.production_migration_receipts
                where migration_id=%s and outcome='applied')""", (item.migration_id,)).fetchone()[0]
            if item.migration_id in baseline_ids:
                if exists:
                    raise RuntimeError("migration_baseline_receipt_overlap:" + item.migration_id)
                continue
            if not exists:
                # Only this exact security tail may be pending after the entire
                # ROOTLINE index prefix. It does not grant concurrent DDL authority.
                if ceo_tail:
                    if item.migration_id != charlie_ceo.MIGRATION_ID:
                        raise RuntimeError("charlie_ceo_requires_receipted_predecessor:" + item.migration_id)
                    _verify_migration_log(connection, item.migration_id, required=False)
                    continue
                if email_tail and item.migration_id == charlie_email.MIGRATION_ID:
                    _verify_migration_log(connection, item.migration_id, required=False)
                    continue
                if ledger_tail and not (eskom_tail or delivered_tail or candidate_tail) and item.migration_id == charlie_ledger.MIGRATION_ID:
                    _verify_migration_log(connection, item.migration_id, required=False)
                    continue
                if security_tail and not ledger_tail and not eskom_tail and not candidate_tail and item.migration_id == charlie_access.MIGRATION_ID:
                    _verify_migration_log(connection, item.migration_id, required=False)
                    continue
                if item.migration_id != selected.migration_id:
                    raise RuntimeError("rootline_accounting_index_predecessor_not_applied:" + item.migration_id)
                _verify_migration_log(connection, item.migration_id, required=False)
                continue
            receipt = _verify_receipt_row(connection, item, None, service_id=service_id,
                                          outcome="applied", create_anchor=False)
            if receipt.get("identity_anchor_missing"):
                raise RuntimeError("legacy_migration_receipt_identity_unverifiable:" + item.migration_id)
            _verify_migration_precondition(connection, item, already_applied=True)
            _verify_migration_readback(connection, item)
    return accounting_index.prepare_index(connection, selected.migration_id)

def _prepare_manager_event_index(connection, runtime_env, *, service_id):
    """Strict normal successor only; no baseline/bootstrap or missing predecessor."""
    if (len(ALLOWLIST) != 27 or ALLOWLIST[-1] != AllowedMigration(
            manager_index.MIGRATION_ID, manager_index.FILENAME, manager_index.SQL_SHA256)
            or _json_sha256(_allowlist_payload(ALLOWLIST[:-1])) != manager_index.PRIOR_PREFIX_SHA256):
        raise RuntimeError("manager_index_requires_exact26_prefix")
    if any(runtime_env.get(name, "").strip() for name in (
        "RENDER_MIGRATION_BASELINE_IDS", "RENDER_MIGRATION_BASELINE_CATALOG_SHA256",
        "RENDER_MIGRATION_BASELINE_AUTHORIZATION_ID", "RENDER_MIGRATION_LEGACY_ADOPTION_JSON",
        "RENDER_MIGRATION_LEGACY_ADOPTION_AUTHORIZATION_ID", "RENDER_MIGRATION_LEGACY_ADOPTION_PACKET_SHA256",
    )):
        raise RuntimeError("manager_index_requires_initialized26")
    with connection.transaction():
        _verify_private_schema(connection, required=True)
        for relation in (
            "app_private.production_migration_receipts",
            "app_private.production_migration_receipt_identity_anchors",
            "app_private.production_migration_baselines",
            "app_private.production_migration_catalog_checkpoints",
        ):
            if not connection.execute("select pg_catalog.to_regclass(%s) is not null", (relation,)).fetchone()[0]:
                raise RuntimeError("manager_index_requires_initialized26")
        _verify_receipt_guard(connection)
        checkpoint = _verify_catalog_checkpoint(connection, service_id=service_id)
        baseline = _load_baseline(connection)
        baseline_ids = set(baseline["migration_ids"] if baseline else ())
        # The adopted fourth-item baseline retained the first three receipts
        # from two batches. Verify their anchored positions as a complete set.
        adopted_ordinals = []
        for ordinal, item in enumerate(ALLOWLIST, 1):
            exists = connection.execute("""select exists(select 1 from app_private.production_migration_receipts
                where migration_id=%s and outcome='applied')""", (item.migration_id,)).fetchone()[0]
            if item.migration_id in baseline_ids:
                if exists:
                    raise RuntimeError("migration_baseline_receipt_overlap:" + item.migration_id)
                continue
            if not exists:
                if ordinal != 27:
                    raise RuntimeError("manager_index_predecessor_not_applied:" + item.migration_id)
                _verify_migration_log(connection, item.migration_id, required=False)
                expected_checkpoint = _allowlist_payload(ALLOWLIST[:-1])
                continue
            adopted = (baseline_ids == set(LEGACY_ADOPTION_BASELINE_IDS)
                       and item.migration_id in LEGACY_ADOPTION_RECEIPT_IDS)
            receipt = _verify_receipt_row(
                connection, item, None if adopted else ordinal, service_id=service_id,
                outcome="applied", create_anchor=False,
            )
            if receipt.get("identity_anchor_missing"):
                raise RuntimeError("legacy_migration_receipt_identity_unverifiable:" + item.migration_id)
            if adopted:
                adopted_ordinals.append(receipt["ordinal"])
                if ordinal == 3 and adopted_ordinals not in ([1, 1, 2], [1, 2, 3]):
                    raise RuntimeError("manager_index_legacy_receipt_ordinal_mismatch")
            _verify_migration_precondition(connection, item, already_applied=True)
            _verify_migration_readback(connection, item)
            if ordinal == 27:
                expected_checkpoint = _allowlist_payload()
        if checkpoint["allowlist"] != expected_checkpoint:
            raise RuntimeError("manager_index_requires_exact26_or_receipted27_checkpoint")
    return manager_index.prepare_index(connection, _catalog_snapshot)


def _acquire_manager_migration_lock(connection):
    """New tail only: at most one second waiting, no snapshot held while asleep."""
    settings = dict(connection.execute("select name,setting::integer from pg_catalog.pg_settings where name in ('statement_timeout','lock_timeout')").fetchall())
    # This dedicated session also runs the older checkpoint and receipt code.
    # Keep stricter provider limits for its entire lifetime, including preflight.
    limits = {"lock_timeout": 1000, "statement_timeout": 180000}
    max_settings = {k: min(settings[k] or cap, cap) for k, cap in limits.items()}
    if settings != max_settings:
        for name, value in max_settings.items():
            if settings[name] != value:
                connection.execute("select pg_catalog.set_config(%s,%s,false)", (name, str(value)))
        settings = dict(connection.execute(
            "select name,setting::integer from pg_catalog.pg_settings "
            "where name in ('statement_timeout','lock_timeout')"
        ).fetchall())
        if settings != max_settings:
            raise RuntimeError("manager_index_session_timeout_not_acknowledged")
    wait_seconds = min(1.0, settings['lock_timeout'] / 1000) if settings['lock_timeout'] else 1.0
    deadline = time.monotonic() + wait_seconds
    while True:
        if connection.execute("select pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("migration_lock_busy:manager_event_index:no_changes")
        time.sleep(min(0.1, remaining))


ACCOUNTING_LOCK_WAIT_SECONDS = 180.0


def _acquire_migration_lock(connection):
    if not any(item.migration_id in accounting_index.MIGRATION_IDS for item in ALLOWLIST):
        connection.execute("select pg_advisory_lock(%s)", (LOCK_KEY,))
        return
    # A blocking advisory-lock SELECT holds a snapshot. CREATE INDEX CONCURRENTLY
    # can wait for that snapshot, deadlocking the builder against its contender.
    # Each failed try completes in autocommit before the outside-SQL pause.
    deadline = time.monotonic() + ACCOUNTING_LOCK_WAIT_SECONDS
    while True:
        if connection.execute("select pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("migration_lock_busy:rootline_accounting_index:no_changes")
        time.sleep(min(0.1, remaining))


def run(database_url: str, environ: dict[str, str] | None = None) -> dict:
    import psycopg

    runtime_env = environ or dict(os.environ)
    commit, service_id, instance_id = _metadata(runtime_env)
    _validate_legacy_adoption_transport(runtime_env)
    sql_by_id = [(item, _load_sql(item)) for item in ALLOWLIST]
    report = {"source_commit": commit, "service_id": service_id, "migrations": []}
    active_item: AllowedMigration | None = None
    applying_new_item = False

    # Session advisory locking is deliberately outside the one mutation
    # transaction. The selected reviewed concurrent index is prepared after read-only
    # eligibility checks. SQL migrations, receipts and checkpoints remain atomic.
    with psycopg.connect(database_url, connect_timeout=10, autocommit=True) as connection:
        if any(item.migration_id == manager_index.MIGRATION_ID for item in ALLOWLIST):
            _acquire_manager_migration_lock(connection)
        else:
            _acquire_migration_lock(connection)
        try:
            preparation_key = ("notification_candidate_index_preparation" if any(
                item.migration_id == accounting_index.NOTIFICATION_CANDIDATE_MIGRATION_ID for item in ALLOWLIST) else
                "delivered_report_index_preparation" if any(
                item.migration_id == accounting_index.DELIVERED_MIGRATION_ID for item in ALLOWLIST) else
                "eskom_device_history_index_preparation" if any(
                item.migration_id == accounting_index.ESKOM_MIGRATION_ID for item in ALLOWLIST) else
                "reassessment_pending_index_preparation" if any(
                item.migration_id == accounting_index.REASSESSMENT_MIGRATION_ID for item in ALLOWLIST) else
                "zone_containment_index_preparation" if any(
                item.migration_id == accounting_index.CONTAINMENT_MIGRATION_ID for item in ALLOWLIST) else
                "parent_history_index_preparation" if any(
                item.migration_id == accounting_index.PARENT_HISTORY_MIGRATION_ID for item in ALLOWLIST) else
                "borehole_inventory_index_preparation" if any(
                item.migration_id == accounting_index.BOREHOLE_MIGRATION_ID for item in ALLOWLIST)
                else "notification_transition_index_preparation" if any(
                item.migration_id == accounting_index.NOTIFICATION_MIGRATION_ID for item in ALLOWLIST)
                else "auxiliary_inventory_index_preparation" if any(
                item.migration_id == accounting_index.AUXILIARY_MIGRATION_ID for item in ALLOWLIST)
                else "camp_inventory_index_preparation" if any(
                item.migration_id == accounting_index.CAMP_MIGRATION_ID for item in ALLOWLIST)
                else "restoration_index_preparation" if any(
                item.migration_id == accounting_index.RESTORATION_MIGRATION_ID for item in ALLOWLIST)
                else "accounting_index_preparation")
            if any(item.migration_id == manager_index.MIGRATION_ID for item in ALLOWLIST):
                preparation_key = "manager_event_index_preparation"
                report[preparation_key] = _prepare_manager_event_index(
                    connection, runtime_env, service_id=service_id
                )
            else:
                report[preparation_key] = _prepare_accounting_index(
                    connection, runtime_env, service_id=service_id
                )
            try:
                with connection.transaction():
                    if any(item.migration_id == manager_index.MIGRATION_ID for item in ALLOWLIST):
                        manager_index.lock_prepared_catalog(connection, report[preparation_key], _catalog_snapshot)
                    receipt_table_exists = connection.execute(
                        "select pg_catalog.to_regclass('app_private.production_migration_receipts') is not null"
                    ).fetchone()[0]
                    if receipt_table_exists:
                        if any(
                            runtime_env.get(name, "").strip()
                            for name in (
                                "RENDER_MIGRATION_BASELINE_IDS",
                                "RENDER_MIGRATION_BASELINE_CATALOG_SHA256",
                                "RENDER_MIGRATION_BASELINE_AUTHORIZATION_ID",
                            )
                        ):
                            raise RuntimeError("migration_baseline_already_initialized")
                        _verify_private_schema(connection, required=True)
                        trust_table_flags = [
                            connection.execute("select pg_catalog.to_regclass(%s) is not null", (name,)).fetchone()[0]
                            for name in (
                                "app_private.production_migration_receipt_identity_anchors",
                                "app_private.production_migration_baselines",
                                "app_private.production_migration_catalog_checkpoints",
                            )]
                        trust_tables_exist = all(trust_table_flags)
                        if any(trust_table_flags) and not trust_tables_exist:
                            raise RuntimeError("migration_trust_tables_partial_state")
                        if trust_tables_exist:
                            if any(runtime_env.get(name, "").strip() for name in (
                                "RENDER_MIGRATION_LEGACY_ADOPTION_JSON",
                                "RENDER_MIGRATION_LEGACY_ADOPTION_AUTHORIZATION_ID",
                                "RENDER_MIGRATION_LEGACY_ADOPTION_PACKET_SHA256",
                            )):
                                raise RuntimeError("migration_legacy_adoption_already_initialized")
                            receipt_guard = _verify_receipt_guard(connection)
                            report["prior_catalog_checkpoint"] = _verify_catalog_checkpoint(
                                connection, service_id=service_id
                            )
                        else:
                            adoption = _requested_legacy_adoption(
                                connection, runtime_env, commit=commit, service_id=service_id
                            )
                            if adoption is None:
                                raise RuntimeError("migration_legacy_adoption_authorization_required")
                            connection.execute(BOOTSTRAP_SQL)
                            receipt_guard = _verify_receipt_guard(connection)
                            for item, legacy_ordinal, receipt_id in adoption.pop("verified_receipts"):
                                receipt = _verify_receipt_row(
                                    connection, item, legacy_ordinal, service_id=service_id,
                                    outcome="applied", receipt_id=receipt_id,
                                )
                                if not receipt["identity_anchored_now"]:
                                    raise RuntimeError("migration_legacy_adoption_anchor_not_created")
                            _insert_baseline(
                                connection, adoption, commit=commit,
                                service_id=service_id, instance_id=instance_id,
                            )
                            report["legacy_adoption"] = {
                                "authorization_id": adoption["baseline_id"],
                                "source_catalog_sha256": adoption["source_catalog_sha256"],
                                "receipt_count": len(LEGACY_ADOPTION_RECEIPT_IDS),
                            }
                    else:
                        _verify_private_schema(connection, required=False)
                        requested_baseline = _requested_baseline(connection, runtime_env)
                        connection.execute(BOOTSTRAP_SQL)
                        receipt_guard = _verify_receipt_guard(connection)
                        if requested_baseline:
                            _insert_baseline(
                                connection,
                                requested_baseline,
                                commit=commit,
                                service_id=service_id,
                                instance_id=instance_id,
                            )

                    baseline = _load_baseline(connection)
                    baseline_ids = set(baseline["migration_ids"] if baseline else ())
                    for ordinal, (item, sql) in enumerate(sql_by_id, 1):
                        active_item = item
                        applying_new_item = False
                        if item.migration_id == manager_index.MIGRATION_ID:
                            manager_index.verify_prepared_catalog(connection, report[preparation_key], _catalog_snapshot)
                        if item.migration_id in baseline_ids:
                            applied_exists = connection.execute(
                                """select exists(select 1
                                     from app_private.production_migration_receipts
                                    where migration_id=%s and outcome='applied')""",
                                (item.migration_id,),
                            ).fetchone()[0]
                            if applied_exists:
                                raise RuntimeError(
                                    f"migration_baseline_receipt_overlap:{item.migration_id}"
                                )
                            report["migrations"].append(
                                {
                                    "migration_id": item.migration_id,
                                    "sha256": item.sha256,
                                    "outcome": "baseline_verified",
                                    "baseline_id": baseline["baseline_id"],
                                    "baseline_catalog_sha256": baseline[
                                        "source_catalog_sha256"
                                    ],
                                    "receipt_guard": receipt_guard,
                                }
                            )
                            continue

                        prior_exists = connection.execute(
                            """select exists(select 1
                                 from app_private.production_migration_receipts
                                where migration_id=%s and outcome='applied')""",
                            (item.migration_id,),
                        ).fetchone()[0]
                        if prior_exists:
                            prior = _verify_receipt_row(
                                connection,
                                item,
                                None,
                                service_id=service_id,
                                outcome="applied",
                                create_anchor=False,
                            )
                            _verify_migration_precondition(
                                connection, item, already_applied=True
                            )
                            readback = _verify_migration_readback(connection, item)
                            if prior.get("identity_anchor_missing"):
                                raise RuntimeError(
                                    f"legacy_migration_receipt_identity_unverifiable:"
                                    f"{item.migration_id}"
                                )
                            report["migrations"].append(
                                {
                                    "migration_id": item.migration_id,
                                    "sha256": item.sha256,
                                    "outcome": "already_applied",
                                    "receipt_id": prior["receipt_id"],
                                    "applied_source_commit": prior["source_commit"],
                                    "applied_at": prior["applied_at"].isoformat(),
                                    "receipt_identity": {
                                        **prior,
                                        "applied_at": prior["applied_at"].isoformat(),
                                    },
                                    "receipt_guard": receipt_guard,
                                    "readback": readback,
                                }
                            )
                            continue

                        applying_new_item = True
                        preimage = _verify_migration_precondition(
                            connection, item, already_applied=False
                        )
                        connection.execute(sql)
                        readback = (_verify_migration_readback(connection, item, preimage=preimage)
                                    if item.migration_id in {charlie_access.MIGRATION_ID, charlie_ledger.MIGRATION_ID, charlie_email.MIGRATION_ID, charlie_ceo.MIGRATION_ID}
                                    else _verify_migration_readback(connection, item))
                        receipt_id = str(uuid.uuid4())
                        connection.execute(
                            """insert into app_private.production_migration_receipts
                               (receipt_id,migration_id,migration_filename,migration_sha256,
                                ordinal,outcome,source_commit,render_service_id,render_instance_id)
                               values(%s,%s,%s,%s,%s,'applied',%s,%s,%s)""",
                            (
                                receipt_id,
                                item.migration_id,
                                item.filename,
                                item.sha256,
                                ordinal,
                                commit,
                                service_id,
                                instance_id,
                            ),
                        )
                        receipt = _verify_receipt_row(
                            connection,
                            item,
                            ordinal,
                            service_id=service_id,
                            outcome="applied",
                            receipt_id=receipt_id,
                        )
                        report["migrations"].append(
                            {
                                "migration_id": item.migration_id,
                                "sha256": item.sha256,
                                "outcome": "applied",
                                "receipt_id": receipt_id,
                                "receipt_identity": {
                                    **receipt,
                                    "applied_at": receipt["applied_at"].isoformat(),
                                },
                                "receipt_guard": receipt_guard,
                                "readback": readback,
                            }
                        )

                    prior_checkpoint = report.get("prior_catalog_checkpoint", {})
                    report["catalog_checkpoint"] = _ensure_catalog_checkpoint(
                        connection,
                        commit=commit,
                        service_id=service_id,
                        instance_id=instance_id,
                        prior_purpose_checkpoint=(
                            prior_checkpoint if "recorded_purpose_transition" in prior_checkpoint else None
                        ),
                    )
                    if any(item.migration_id == manager_index.MIGRATION_ID for item in ALLOWLIST):
                        manager_index.verify_prepared_catalog(connection, report[preparation_key], _catalog_snapshot)
            except Exception as exc:
                if active_item is not None and applying_new_item:
                    prepared = report.get(preparation_key)
                    if prepared is not None:
                        raise RuntimeError(
                            f"migration_transaction_failed_and_rolled_back:{active_item.migration_id}:"
                            f"receipt=none:{preparation_key.removesuffix('_preparation')}_may_persist:preparation={prepared}"
                        ) from exc
                    raise RuntimeError(
                        f"migration_failed_and_rolled_back:{active_item.migration_id}:receipt=none"
                    ) from exc
                raise
        finally:
            connection.execute("select pg_advisory_unlock(%s)", (LOCK_KEY,))
    return report


def main() -> int:
    if len(sys.argv) != 1:
        raise SystemExit("This rail accepts no migration or SQL arguments.")
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise SystemExit("DATABASE_URL is not configured in the Render service environment.")
    print(json.dumps(run(database_url), sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
