"""Empty Sunsynk measurements never become fresh zero-valued power truth."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock, patch

import pytest
from modules.telemetry import power_service as power
from tests.test_power_telemetry import _mock_psycopg_connection

AT = datetime(2026, 12, 3, 12, 50, 35, tzinfo=timezone.utc)


def packet():
    # Sanitized provider shape from the observed empty sample. Collection time
    # is present, but provider measurement time and all output observations are not.
    return {"source_id": power.DEFAULT_POWER_SOURCE_ID, "reading_at": AT.isoformat(),
        "soc": 0, "batt_power": 0, "pv_total": 0, "load_power": 0,
        "grid_power": 0, "inv_pac": None,
        "raw_payload": {"flow": {"code": 0, "data": {"time": None, "soc": 0,
            "battPower": 0, "loadOrEpsPower": 0, "pvPower": 0}},
            "output": {"code": 0, "data": {"fac": None, "pac": None, "pInv": None,
                "vip": [{"volt": None, "current": None, "power": None}]}}}}


@pytest.mark.parametrize("measurement_time", [None, "", "   "])
@pytest.mark.parametrize("vip", [None, [], [{"volt": None, "current": None, "power": None}], [None, 1, "bad"]])
def test_proven_empty_sample_rejected_before_any_database_connection(monkeypatch, measurement_time, vip):
    value=packet();value["raw_payload"]["flow"]["data"]["time"]=measurement_time
    value["raw_payload"]["output"]["data"]["vip"]=vip
    value["raw_payload"]["private"]="private-provider-token"
    monkeypatch.setenv(power.INGEST_API_KEY_ENV,"synthetic")
    driver=Mock();driver.connect.side_effect=AssertionError("must not connect")
    with patch.dict("sys.modules", {"psycopg": driver}):
        result,status=power.ingest_power_reading(value,"synthetic",database_url="synthetic-local-fixture")
    assert status==400 and result["status"]=="validation_failed"
    assert result["errors"]==["sunsynk_measurement_unavailable"]
    assert result["source"]["writes_to_supabase"] is False
    driver.connect.assert_not_called()
    assert "private-provider-token" not in json.dumps(result)


@pytest.mark.parametrize("field", ["fac","pac","pInv","volt","current","power"])
@pytest.mark.parametrize("value", [0, "0", 50, "230.1", -1])
def test_actual_supplied_electrical_observation_including_zero_is_not_empty(field,value):
    sample=packet();out=sample["raw_payload"]["output"]["data"]
    if field in {"volt","current","power"}:out["vip"][0][field]=value
    else:out[field]=value
    normalized=power._normalize_power_payload(sample)
    assert normalized["battery_soc_pct"]==0 and normalized["reading_at"]==AT


@pytest.mark.parametrize("value", [True,False,"invalid","",float("nan"),float("inf"),[],{}])
def test_nonobservations_do_not_make_empty_sample_valid(value):
    sample=packet();out=sample["raw_payload"]["output"]["data"]
    out.update(fac=value,pac=value,pInv=value,vip=[{"volt":value,"current":value,"power":value}])
    with pytest.raises(ValueError,match="^sunsynk_measurement_unavailable$"):
        power._normalize_power_payload(sample)


@pytest.mark.parametrize("soc", [0,68,70])
def test_valid_measurement_time_preserves_genuine_zero_night_and_healthy_soc(soc):
    value=packet();value["soc"]=soc
    value["raw_payload"]["flow"]["data"]["time"]="2026-12-03 14:49:00"
    normalized=power._normalize_power_payload(value)
    assert normalized["battery_soc_pct"]==soc and normalized["solar_power_w"]==0
    assert normalized["reading_at"]==AT


@pytest.mark.parametrize("raw", [None,[],"opaque",{}, {"flow":None,"output":{}},
    {"flow":{"data":[]},"output":{"data":{}}}, {"flow":{"data":{}},"output":{"data":None}}])
def test_unrecognized_legacy_payloads_remain_compatible(raw):
    value=packet();value["raw_payload"]=raw
    assert power._normalize_power_payload(value)["battery_soc_pct"]==0


def test_other_provider_and_default_source_behavior():
    value=packet();value["source_id"]="other-inverter"
    assert power._normalize_power_payload(value)["battery_soc_pct"]==0
    del value["source_id"]
    with pytest.raises(ValueError,match="sunsynk_measurement_unavailable"):
        power._normalize_power_payload(value)
    value["raw_payload"]={"flow":{"data":{}},"output":{"data":{}}}
    with pytest.raises(ValueError,match="sunsynk_measurement_unavailable"):
        power._normalize_power_payload(value)


def test_repeated_empty_packets_do_not_refresh_latest_or_write_history(monkeypatch):
    monkeypatch.setenv(power.INGEST_API_KEY_ENV,"synthetic")
    cursor=Mock();_,driver=_mock_psycopg_connection(cursor)
    rows=[]
    cursor.execute.side_effect=lambda sql,params:rows.append((sql,deepcopy(params)))
    good=packet();good["soc"]=68;good["raw_payload"]["flow"]["data"]["time"]="2026-12-03 14:45:00"
    with patch.dict("sys.modules",{"psycopg":driver}):
        assert power.ingest_power_reading(good,"synthetic",database_url="fixture")[1]==201
        original=deepcopy(rows)
        for minutes in [5,10,20]:
            bad=packet();bad["reading_at"]=(AT+timedelta(minutes=minutes)).isoformat()
            assert power.ingest_power_reading(bad,"synthetic",database_url="fixture")[1]==400
        assert rows==original and driver.connect.call_count==1
        saved=rows[-1][1]
        current=(saved["source_id"],"Synthetic inverter","sunsynk",15,saved["reading_at"],
            *(saved[k] for k in ("battery_soc_pct","battery_power_w","solar_power_w","pv1_power_w","pv2_power_w","load_power_w","grid_power_w","generator_power_w","inverter_output_w","battery_state","grid_state","generator_state")),
            json.loads(saved["flags"]),saved["summary_status"],saved["summary_headline"],json.loads(saved["summary_notes"]))
        assert power._format_current_power_response(current,now=AT+timedelta(minutes=20))["source"]["is_stale"] is True
        later=deepcopy(good);later["soc"]=70;later["reading_at"]=(AT+timedelta(minutes=25)).isoformat()
        assert power.ingest_power_reading(later,"synthetic",database_url="fixture")[1]==201
        assert len(rows)==4 and rows[-1][1]["battery_soc_pct"]==70


def test_historical_empty_sample_fails_closed_without_skipping_history(monkeypatch):
    from contextlib import contextmanager
    cursor=Mock();cursor.fetchone.return_value=(power.DEFAULT_POWER_SOURCE_ID,"Synthetic","sunsynk",15,packet())
    connection,_=_mock_psycopg_connection(cursor)
    @contextmanager
    def connect(**kwargs):yield connection
    monkeypatch.setattr("modules.oom_sakkie.bounded_postgres_read.connect_bounded_read",connect)
    result,status=power.get_current_power_state(database_url="fixture",as_of=AT)
    assert status==503 and result["status"]=="power_current_read_failed"
    assert result["source"]["writes_to_supabase"] is False
    assert cursor.execute.call_count==1
    assert "current" not in result
