#!/usr/bin/env python3
"""Current canonical admission inspection; never issue, grant, publish or dispatch."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

VERSION = "charlie_mission_admission_read_v1"
REPOSITORY = "Crewless9086/amadeus-pig-tracking-system"
MAX_READ_SECONDS = 60
CONNECT_OPTIONS = ("-c default_transaction_read_only=on -c statement_timeout=10000 "
                   "-c lock_timeout=3000 -c idle_in_transaction_session_timeout=10000")
IDENTITY_SQL = ("select current_setting('transaction_isolation'),current_setting('transaction_read_only'),"
                "pg_backend_pid(),clock_timestamp(),current_setting('statement_timeout'),"
                "current_setting('lock_timeout'),current_setting('idle_in_transaction_session_timeout')")
SNAPSHOT_FLAGS = ("read_only", "repeatable_read", "role_checked", "bounds_checked",
                  "backend_identity_stable", "rollback_completed", "connection_closed")
FALSE_FLAGS = ("authority_granted", "receipt_issued", "release_authorized",
               "admission_authorized", "operation_authorized", "effects_performed")
CODES = frozenset({"selection_invalid", "configuration_unavailable", "dsn_options_unsupported", "candidate_identity_changed",
    "candidate_data_invalid", "candidate_source_unavailable", "connection_invalid", "snapshot_invalid",
    "snapshot_identity_changed", "snapshot_time_invalid", "read_deadline_exceeded", "read_mutation_refused",
    "canonical_cohort_incomplete", "canonical_unavailable", "canonical_linkage_unavailable",
    "canonical_contract_invalid", "canonical_family_invalid", "canonical_authority_unavailable",
    "canonical_data_invalid", "rollback_failed", "close_failed", "reader_unavailable"})


class ReadRefused(ValueError):
    def __init__(self, code):
        self.code = code if code in CODES else "reader_unavailable"
        super().__init__(self.code)


def _require(condition, code):
    if not condition:
        raise ReadRefused(code)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _hex(value, length=64):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{%d}" % length, value) is not None


def _identifier(value, maximum=200):
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", value) is not None)


def _instant(value):
    _require(isinstance(value, datetime) and value.tzinfo is not None
             and value.utcoffset() is not None, "snapshot_time_invalid")
    return value.astimezone(timezone.utc)


def _utc(value):
    return _instant(value).isoformat().replace("+00:00", "Z")


def _generation(value):
    if type(value) is int:
        _require(value > 0, "canonical_family_invalid")
        value = str(value)
    _require(_identifier(value), "canonical_family_invalid")
    return value


def _empty_result():
    return {"version": VERSION, "status": "READ_ONLY_REFUSED", "success": False,
            "inspection_complete": False, "canonical_inputs_match": False,
            "reason_code": "reader_unavailable", "candidate": None, "canonical": None,
            "snapshot": {**dict.fromkeys(SNAPSHOT_FLAGS, False), "observed_at": None,
                         "completed_at": None}, **dict.fromkeys(FALSE_FLAGS, False)}


def _pull_identity(pull, number, base, head):
    _require(isinstance(pull, dict), "candidate_data_invalid")
    b, h = pull.get("base"), pull.get("head")
    _require(isinstance(b, dict) and isinstance(h, dict), "candidate_data_invalid")
    _require(type(pull.get("number")) is int and pull["number"] == number
             and pull.get("state") == "open" and pull.get("merged_at") is None
             and b.get("ref") == "main" and b.get("sha") == base and h.get("sha") == head,
             "candidate_identity_changed")
    _require((b.get("repo") or {}).get("full_name") == REPOSITORY
             and (h.get("repo") or {}).get("full_name") == REPOSITORY, "candidate_identity_changed")
    branch = h.get("ref")
    _require(_identifier(branch) and ".." not in branch.split("/")
             and not branch.endswith("/"), "candidate_data_invalid")
    return (number, base, head, branch, REPOSITORY)


def _local_candidate(base, head):
    from scripts import charlie_mission_admission_guard as guard
    _require(guard._git_bytes("rev-parse", "HEAD").decode().strip() == base, "candidate_identity_changed")
    b, h = guard._commit(base), guard._commit(head)
    paths = guard._changed_files(b, h)
    patch = guard._git_bytes("diff", "--no-ext-diff", "--no-textconv", "--binary",
                             "--full-index", b, h, "--")
    return {"base_sha": b, "head_sha": h,
            "tree_sha": guard._git_bytes("rev-parse", h + "^{tree}").decode().strip(),
            "changed_files": paths, "diff_sha256": guard.canonical_candidate_diff(paths, patch),
            "governance_reads": guard._governance_read_identities(h)}


def _candidate_data(data, base, head):
    keys = {"base_sha", "head_sha", "tree_sha", "changed_files", "diff_sha256", "governance_reads"}
    _require(isinstance(data, dict) and set(data) == keys, "candidate_data_invalid")
    _require(data["base_sha"] == base and data["head_sha"] == head
             and _hex(data["tree_sha"], 40) and _hex(data["diff_sha256"]), "candidate_identity_changed")
    paths = data["changed_files"]
    _require(isinstance(paths, list) and 0 < len(paths) <= 1000
             and all(isinstance(p, str) and 0 < len(p) <= 500 and not p.startswith(("/", "\\"))
                     and ".." not in p.split("/") for p in paths)
             and len(set(paths)) == len(paths), "candidate_data_invalid")
    _require(isinstance(data["governance_reads"], list) and data["governance_reads"], "candidate_data_invalid")
    _canonical(data["governance_reads"])
    return data


class _BorrowedCursor:
    def __init__(self, raw, check):
        self.raw, self.check = raw, check

    def __enter__(self):
        self.raw.__enter__()
        return self

    def __exit__(self, *args):
        return self.raw.__exit__(*args)

    def execute(self, statement, params=None):
        self.check()
        _require(isinstance(statement, str) and re.match(r"\s*select\b", statement, re.I)
                 and ";" not in statement, "read_mutation_refused")
        return self.raw.execute(statement, params)

    def fetchone(self):
        self.check()
        return self.raw.fetchone()

    def fetchall(self):
        self.check()
        return self.raw.fetchall()


class _BorrowedConnection:
    """Nested store contexts borrow one transaction; only the owner closes it."""
    def __init__(self, raw, check):
        self.raw, self.check = raw, check

    def __enter__(self):
        self.check()
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        self.check()
        return _BorrowedCursor(self.raw.cursor(), self.check)

    def commit(self):
        raise ReadRefused("read_mutation_refused")

    def rollback(self):
        raise ReadRefused("read_mutation_refused")

    def close(self):
        raise ReadRefused("read_mutation_refused")


def _snapshot_identity(connection, check):
    check()
    with connection.cursor() as cursor:
        cursor.execute(IDENTITY_SQL)
        row = cursor.fetchone()
    _require(isinstance(row, (tuple, list)) and len(row) == 7, "snapshot_invalid")
    _require(row[0] == "repeatable read" and str(row[1]).lower() == "on"
             and type(row[2]) is int and 0 < row[2] <= 2147483647
             and str(row[4]).lower() in {"10s", "10000ms"}
             and str(row[5]).lower() in {"3s", "3000ms"}
             and str(row[6]).lower() in {"10s", "10000ms"}, "snapshot_invalid")
    return row[2], _instant(row[3])


def _canonical_projection(guard, mission, metadata, contract, family, authority, candidate, branch):
    _require(isinstance(mission, dict) and isinstance(metadata, dict)
             and isinstance(contract, dict) and isinstance(family, dict), "canonical_data_invalid")
    mid = mission.get("mission_id")
    _require(_identifier(mid, 90), "canonical_data_invalid")
    _require(contract.get("base_sha") == candidate["base_sha"] and contract.get("branch") == branch
             and isinstance(contract.get("allowed_files"), list)
             and sorted(contract["allowed_files"]) == sorted(candidate["changed_files"]), "canonical_contract_invalid")
    from modules.charlie.mission_admission import _nonempty_text_list
    _require(all(_nonempty_text_list(contract.get(key)) for key in (
        "allowed_files", "forbidden_files", "allowed_effects", "forbidden_effects",
        "required_tests", "operational_acceptance")), "canonical_contract_invalid")
    generation = _generation(family.get("generation"))
    _require(_generation(contract.get("generation")) == generation, "canonical_family_invalid")
    root = family.get("root_mission_id")
    _require(_identifier(root, 90), "canonical_family_invalid")
    _require(isinstance(authority, dict) and authority.get("success") is True
             and authority.get("status") == "mission_admission_authority_ready"
             and authority.get("mission_id") == mid and authority.get("root_mission_id") == root
             and authority.get("mission_status") == mission.get("status"), "canonical_authority_unavailable")
    status = mission.get("status")
    _require(isinstance(status, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", status), "canonical_data_invalid")
    _require(_identifier(authority.get("latest_owner_correction_event_id"))
             and _hex(authority.get("latest_correction_digest"))
             and _hex(authority.get("collision_snapshot_sha256"))
             and isinstance(authority.get("active_claims"), list), "canonical_data_invalid")
    _require(guard.collision_snapshot_digest(authority["collision_observed_at"], authority["active_claims"])
             == authority["collision_snapshot_sha256"], "canonical_authority_unavailable")
    admission = authority.get("admission")
    _require(isinstance(admission, dict)
             and ("mission_admission" not in metadata or isinstance(metadata["mission_admission"], dict)),
             "canonical_data_invalid")
    linkage = "review_packet"
    try:
        guard._require_canonical_review_linkage(metadata, candidate["pr_number"], candidate["head_sha"],
            branch, candidate["diff_sha256"], candidate["changed_files"])
    except guard.MissionAdmissionError:
        auth = metadata.get("dispatch_authorization") or {}
        _require(isinstance(auth, dict) and auth.get("status") == "valid"
                 and auth.get("base_sha") == candidate["base_sha"] and auth.get("branch") == branch
                 and sorted(auth.get("allowed_files") or []) == sorted(candidate["changed_files"])
                 and _generation(auth.get("generation")) == generation, "canonical_linkage_unavailable")
        linkage = "dispatch_authorization"
    state = admission.get("status") if admission else "missing"
    if state not in {"valid", "revoked", "consumed", "missing"}:
        state = "unrecognized"
    return {"mission_id": mid, "root_mission_id": root, "generation": generation,
        "mission_status": status, "linkage_kind": linkage, "linkage_match": True,
        "contract_match": True, "family_match": True, "owner_correction_validated": True,
        "collision_digest_match": True, "contract_sha256": _digest(contract), "family_sha256": _digest(family),
        "packet_sha256": guard._canonical_packet_digest(authority, contract),
        "latest_correction_sha256": authority["latest_correction_digest"],
        "collision_snapshot_sha256": authority["collision_snapshot_sha256"],
        "active_claim_count": len(authority["active_claims"]), "admission_present": bool(admission),
        "admission_state": state, "admission_sha256": _digest(admission) if admission else None}


def read_current_candidate(pr_number, expected_head_sha, expected_base_sha, *, environ=None,
                           connect=None, pull_reader=None, git_reader=None, clock=None, monotonic=None):
    result = _empty_result()
    connection, facts, reason = None, None, "reader_unavailable"
    clock = clock or (lambda: datetime.now(timezone.utc))
    mono = monotonic or time.monotonic
    try:
        _require(type(pr_number) is int and pr_number > 0 and _hex(expected_head_sha, 40)
                 and _hex(expected_base_sha, 40), "selection_invalid")
        from scripts import charlie_mission_admission_guard as guard
        source = os.environ if environ is None else environ
        url = str(source.get("CHARLIE_ADMISSION_READ_DATABASE_URL") or "").strip()
        token = str(source.get("GITHUB_TOKEN") or "").strip()
        _require(url and "sslmode=require" in url.lower() and token, "configuration_unavailable")
        from psycopg.conninfo import conninfo_to_dict
        connection_parameters = conninfo_to_dict(url)
        _require(connection_parameters.get("sslmode") == "require", "configuration_unavailable")
        _require("options" not in connection_parameters, "dsn_options_unsupported")
        started, begun = _instant(clock()), mono()
        def check():
            _require(0 <= mono() - begun <= MAX_READ_SECONDS, "read_deadline_exceeded")
        read_pull = pull_reader or guard._github_pull_request
        initial = _pull_identity(read_pull(pr_number, token), pr_number, expected_base_sha, expected_head_sha)
        check()
        candidate = _candidate_data((git_reader or _local_candidate)(expected_base_sha, expected_head_sha),
                                    expected_base_sha, expected_head_sha)
        candidate = {**candidate, "pr_number": pr_number}
        check()
        if connect is None:
            import psycopg
            connect = psycopg.connect
        connection = connect(url, connect_timeout=3, options=CONNECT_OPTIONS)
        _require(getattr(connection, "autocommit", None) is False
                 and not getattr(connection, "closed", True), "connection_invalid")
        with connection.cursor() as cursor:
            cursor.execute("set transaction isolation level repeatable read, read only")
            guard._validate_protected_connection(cursor)
        first = _snapshot_identity(connection, check)
        result["snapshot"].update(read_only=True, repeatable_read=True, role_checked=True, bounds_checked=True)
        borrowed = _BorrowedConnection(connection, check)
        def factory(requested_url):
            _require(requested_url == url and not connection.closed, "connection_invalid")
            check()
            return borrowed
        try:
            mission, metadata, contract, family = guard._canonical_contract_for_pull(
                pr_number, expected_base_sha, expected_head_sha, initial[3], candidate["diff_sha256"],
                candidate["changed_files"], url, connect_factory=factory, require_complete=True)
        except guard.MissionAdmissionError as exc:
            code = ("canonical_cohort_incomplete" if str(exc) == "canonical_candidate_cohort_incomplete"
                    else "canonical_linkage_unavailable")
            raise ReadRefused(code) from None
        authority, code = guard.read_current_mission_admission_authority(mission.get("mission_id"),
                                                database_url=url, connect_factory=factory)
        _require(code < 400, "canonical_authority_unavailable")
        canonical = _canonical_projection(guard, mission, metadata, contract, family, authority, candidate, initial[3])
        last = _snapshot_identity(connection, check)
        _require(first[0] == last[0], "snapshot_identity_changed")
        _require(started <= first[1] <= last[1], "snapshot_time_invalid")
        result["snapshot"].update(backend_identity_stable=True, observed_at=_utc(last[1]))
        facts = ({"pr_number": pr_number, "base_sha": expected_base_sha, "head_sha": expected_head_sha,
            "tree_sha": candidate["tree_sha"], "branch": initial[3], "diff_sha256": candidate["diff_sha256"],
            "changed_file_count": len(candidate["changed_files"]),
            "changed_files_sha256": _digest(sorted(candidate["changed_files"])),
            "governance_reads_sha256": _digest(candidate["governance_reads"])}, canonical, initial, read_pull,
            token, started, begun, last[1])
        reason = "none"
    except ReadRefused as exc:
        reason = exc.code
    except Exception:
        reason = "reader_unavailable"
    finally:
        if connection is not None:
            try:
                connection.rollback()
                result["snapshot"]["rollback_completed"] = True
            except Exception:
                reason, facts = "rollback_failed", None
            try:
                connection.close()
                _require(getattr(connection, "closed", False) is True, "close_failed")
                result["snapshot"]["connection_closed"] = True
            except Exception:
                reason, facts = "close_failed", None
    if facts is not None:
        try:
            candidate, canonical, initial, read_pull, token, started, begun, db_finished = facts
            _require(_pull_identity(read_pull(pr_number, token), pr_number, expected_base_sha, expected_head_sha)
                     == initial, "candidate_identity_changed")
            completed = _instant(clock())
            _require(started <= db_finished <= completed and 0 <= mono()-begun <= MAX_READ_SECONDS,
                     "snapshot_time_invalid")
            _require(all(result["snapshot"][key] for key in SNAPSHOT_FLAGS), "snapshot_invalid")
            result.update(status="PASS_READ_ONLY_CURRENT_CANONICAL_INSPECTION", success=True,
                inspection_complete=True, canonical_inputs_match=True, reason_code="none",
                candidate=candidate, canonical=canonical)
            result["snapshot"]["completed_at"] = _utc(completed)
            return result
        except ReadRefused as exc:
            reason = exc.code
        except Exception:
            reason = "reader_unavailable"
    result["reason_code"] = reason if reason in CODES else "reader_unavailable"
    return result


class _Parser(argparse.ArgumentParser):
    def error(self, _message):
        raise ReadRefused("selection_invalid")


def main(argv=None, *, environ=None, connect=None, pull_reader=None, git_reader=None,
         clock=None, monotonic=None):
    try:
        parser = _Parser()
        parser.add_argument("--pull-request-number", required=True)
        parser.add_argument("--expected-head-sha", required=True)
        parser.add_argument("--expected-base-sha", required=True)
        args = parser.parse_args(argv)
        _require(re.fullmatch(r"[1-9][0-9]{0,9}", args.pull_request_number) is not None, "selection_invalid")
        result = read_current_candidate(int(args.pull_request_number), args.expected_head_sha,
            args.expected_base_sha, environ=environ, connect=connect, pull_reader=pull_reader,
            git_reader=git_reader, clock=clock, monotonic=monotonic)
    except ReadRefused as exc:
        result = _empty_result()
        result["reason_code"] = exc.code
    except Exception:
        result = _empty_result()
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False))
    return 0 if result["success"] is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
