from pathlib import Path
import os
from urllib.parse import quote

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, redirect, render_template, request, send_from_directory
from modules.auth.owner_access import (
    configure_owner_access,
    owner_login_get,
    owner_login_post,
    telegram_farm_login_post,
    mortality_session_identity,
    mortality_csrf_token,
    weaning_csrf_token,
    weaning_session_identity,
    treatment_session_identity,
    treatment_csrf_token,
    owner_session_is_valid,
    owner_logout_post,
    owner_admin_principal,
    owner_status,
    owner_status_payload,
    require_owner_admin_access,
    require_owner_page_access,
    require_owner_read_access,
    require_strict_owner_read_access,
)
from modules.beacon.content_operations import (
    build_beacon_content_candidate,
    gather_beacon_content_evidence,
)
from modules.beacon.meta_ads_insights_preview import (
    build_meta_ads_insights_preview,
)
from modules.beacon.meta_ads_evidence_import import (
    execute_meta_ads_import_packet,
    prepare_meta_ads_import_packet,
)
from modules.beacon.weekly_owner_review import (
    PACKET_ID as WEEKLY_OWNER_REVIEW_PACKET_ID,
    load_post_one_thumbnail,
)
from modules.beacon.weekly_owner_review_decisions import (
    get_weekly_owner_review_decision,
    record_weekly_owner_review_decision,
)
from modules.pig_weights.pig_weights_routes import pig_weights_bp
from modules.pig_weights.mating_routes import mating_bp
from modules.orders.order_routes import orders_bp
from modules.reports.report_routes import reports_bp
from modules.sales.sales_transaction_routes import sales_bp
from modules.telemetry.telemetry_routes import telemetry_bp
from modules.telemetry.rootline_owner_control_routes import rootline_owner_controls_bp
from modules.auth.rootline_access import rootline_csrf_token
from modules.oom_sakkie.routes import oom_sakkie_bp
from modules.charlie.routes import charlie_bp
from modules.charlie.email_routes import email_bp
from modules.documents.green_print_api import green_print_api_bp
from services.database_service import (
    check_irrigation_schema,
    check_database_foundation,
    check_database_health,
    check_order_schema,
    check_sales_transaction_payment_date_schema,
    check_sales_transaction_schema,
    check_telemetry_power_schema,
    check_telemetry_rollup_schema,
    check_telemetry_weather_schema,
)

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

app = Flask(__name__)
configure_owner_access(app)
app.register_blueprint(pig_weights_bp, url_prefix="/api/pig-weights")
app.register_blueprint(mating_bp, url_prefix="/api/pig-weights")
app.register_blueprint(orders_bp, url_prefix="/api")
app.register_blueprint(reports_bp, url_prefix="/api")
app.register_blueprint(sales_bp, url_prefix="/api")
app.register_blueprint(telemetry_bp, url_prefix="/api")
app.register_blueprint(rootline_owner_controls_bp, url_prefix="/api")
app.register_blueprint(oom_sakkie_bp, url_prefix="/api")
app.register_blueprint(charlie_bp, url_prefix="/api")
app.register_blueprint(email_bp, url_prefix="/api")
app.register_blueprint(green_print_api_bp, url_prefix="/api")

# Render owns the morning lifecycle. Durable database/provider claims arbitrate
# process restarts and multiple web workers; local development remains inert.
from modules.oom_sakkie.morning_runtime import start_production_morning_runtime
start_production_morning_runtime()
from modules.oom_sakkie.family_activation_runtime import start_family_access_activation
start_family_access_activation()
from modules.oom_sakkie.beacon_media_review_worker import start_private_media_review_worker
start_private_media_review_worker()
from modules.sales.sam_live_stock_operating_loop import start_sam_live_stock_operating_loop
start_sam_live_stock_operating_loop()
from modules.charlie.email_runtime import start_email_runtime
start_email_runtime()
from modules.charlie.executive_runtime import start_ceo_runtime
start_ceo_runtime()


@app.context_processor
def owner_access_navigation():
    status = owner_status_payload()
    return {"owner_session_valid": status["session_valid"],
            "owner_session_role": status["session_role"]}


@app.route("/")
def home():
    return render_template("dashboard.html")


@app.route("/owner-attention")
def owner_attention_page():
    guard = require_strict_owner_read_access()
    if guard:
        return guard
    return render_template("owner-attention.html")


@app.route("/rootline/policy-review")
def rootline_policy_review_page():
    guard = require_strict_owner_read_access()
    if guard:
        return guard
    return render_template("rootline-policy-review.html")


@app.route("/pigs")
def pigs_page():
    return render_template("pig-list.html")


@app.route("/sales-availability")
def sales_availability_page():
    return render_template("sales-availability.html")


@app.route("/sales-dashboard")
def sales_dashboard_page():
    return render_template("sales-dashboard.html")


@app.route("/sales/meat-leads")
def meat_sales_leads_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("meat-sales-leads.html")


@app.route("/sales/meat-reference")
def meat_sales_reference_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("meat-sales-reference.html")


@app.route("/sales/sam-pricing")
def sam_pricing_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("sam-pricing.html")


@app.route("/owner/login", methods=["GET"])
def owner_login_page():
    return owner_login_get()


@app.route("/owner/login", methods=["POST"])
def owner_login_submit():
    return owner_login_post()


@app.route("/owner/telegram/login", methods=["POST"])
def telegram_farm_login_submit():
    return telegram_farm_login_post()


@app.route("/owner/logout", methods=["POST"])
def owner_logout_submit():
    return owner_logout_post()


@app.route("/owner/status", methods=["GET"])
def owner_status_route():
    return owner_status()


@app.route("/sales/beacon-media")
def beacon_media_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("beacon-media.html")


@app.route("/api/beacon/content-operations", methods=["GET"])
def beacon_content_operations_read():
    guard = require_owner_read_access()
    if guard:
        return guard
    evidence = gather_beacon_content_evidence()
    candidate = build_beacon_content_candidate(evidence)
    decision, decision_state = get_weekly_owner_review_decision()
    candidate["weekly_owner_review_decision"] = decision
    candidate["weekly_owner_review_decision_state"] = decision_state
    candidate["runtime_status"] = {
        "endpoint_available": True,
        "owner_authenticated_read_succeeded": True,
        **candidate.pop("capability_status"),
    }
    return jsonify(candidate), 200


@app.route(
    "/api/beacon/weekly-owner-review/<packet_id>/decision",
    methods=["POST"],
)
def beacon_weekly_owner_review_decision(packet_id):
    guard = require_owner_admin_access()
    if guard:
        return guard
    payload = request.get_json(silent=True) or {}
    if "owner_identity" in payload:
        return jsonify({
            "success": False,
            "status": "client_owner_identity_prohibited",
            "publication_authority_status": "publication_not_authorized",
            "publish": False,
            "meta_call": False,
            "upload": False,
            "scheduled": False,
            "send": False,
            "spend": False,
            "business_data_mutation": False,
        }), 400
    if payload.get("packet_id") != packet_id:
        return jsonify({
            "success": False,
            "status": "weekly_owner_review_packet_mismatch",
            "publication_authority_status": "publication_not_authorized",
            "publish": False,
            "meta_call": False,
            "upload": False,
            "scheduled": False,
            "send": False,
            "spend": False,
            "business_data_mutation": False,
        }), 409
    result, status = record_weekly_owner_review_decision(
        payload,
        owner_identity=owner_admin_principal(),
    )
    return jsonify(result), status


@app.route(
    "/api/beacon/weekly-owner-review/<packet_id>/media/<asset_id>",
    methods=["GET"],
)
def beacon_weekly_owner_review_media(packet_id, asset_id):
    guard = require_owner_read_access()
    if guard:
        return guard
    if packet_id != WEEKLY_OWNER_REVIEW_PACKET_ID:
        return jsonify({
            "success": False,
            "status": "weekly_owner_review_packet_not_found",
            "posts_publicly": False,
            "calls_meta": False,
            "writes_performed": False,
        }), 404
    result, status = load_post_one_thumbnail(asset_id)
    if status != 200:
        return jsonify(result), status
    return Response(
        result["data"],
        status=200,
        mimetype=result["mime_type"],
        headers={
            "Cache-Control": "no-store, private",
            "X-Content-Type-Options": "nosniff",
            "X-Beacon-Packet": WEEKLY_OWNER_REVIEW_PACKET_ID,
            "X-Beacon-Dimensions": f"{result['width']}x{result['height']}",
        },
    )


@app.route("/api/beacon/meta-ads-insights-preview", methods=["GET"])
def beacon_meta_ads_insights_preview_read():
    guard = require_owner_read_access()
    if guard:
        return guard
    result, status = build_meta_ads_insights_preview(
        start_date=request.args.get("start"),
        end_date=request.args.get("end"),
        level=request.args.get("level", "ad"),
    )
    return jsonify(result), status


@app.route("/api/beacon/meta-ads-import-packet", methods=["GET"])
def beacon_meta_ads_import_packet_prepare():
    guard = require_owner_read_access()
    if guard:
        return guard
    result, status = prepare_meta_ads_import_packet(
        start_date=request.args.get("start"),
        end_date=request.args.get("end"),
        level=request.args.get("level", "ad"),
    )
    return jsonify(result), status


@app.route("/api/beacon/meta-ads-import-packet/execute", methods=["POST"])
def beacon_meta_ads_import_packet_execute():
    guard = require_owner_admin_access()
    if guard:
        return guard
    result, status = execute_meta_ads_import_packet(
        request.get_json(silent=True) or {}
    )
    return jsonify(result), status


@app.route("/sales/meat-driver")
def meat_driver_page():
    return render_template("meat-driver.html")


@app.route("/sales/meat-production")
def meat_production_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("meat-production.html")


@app.route("/pig-allocation")
def pig_allocation_page():
    return render_template("pig-allocation.html")


@app.route("/purpose-review")
def purpose_review_page():
    litter_id = str(request.args.get("litter_id") or "").strip()
    suffix = f"&litter_id={quote(litter_id, safe='')}" if litter_id else ""
    return redirect(f"/pig-allocation?mode=purpose-review{suffix}", code=302)


@app.route("/meat-planning")
def meat_planning_page():
    return render_template("meat-planning.html")


@app.route("/oom-sakkie")
def oom_sakkie_page():
    return render_template("oom-sakkie.html")


@app.route("/weather")
def weather_operations_page():
    return render_template("weather.html")


@app.route("/power")
def power_operations_page():
    return render_template("power.html")


@app.route("/irrigation")
def irrigation_operations_page():
    guard = require_owner_page_access()
    if guard is not None:
        return guard
    return render_template("irrigation.html", rootline_csrf_token=rootline_csrf_token())


@app.route("/charlie")
def charlie_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("charlie.html")


@app.route("/charlie-v2")
def charlie_v2_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("charlie-v2.html")


@app.route("/charlie-agents")
def charlie_agents_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("charlie-agents.html")


@app.route("/assets/<path:filename>")
def public_assets(filename):
    return send_from_directory(Path(app.static_folder) / "assets", filename)


@app.route("/sales/slaughter")
def slaughter_sale_page():
    return render_template("slaughter-sale.html")


@app.route("/sales/slaughter/<sale_id>")
def slaughter_sale_detail_page(sale_id):
    return render_template("slaughter-sale-detail.html", sale_id=sale_id)


@app.route("/sales/transactions/<sale_id>")
def sales_transaction_detail_page(sale_id):
    return render_template("slaughter-sale-detail.html", sale_id=sale_id)


@app.route("/orders")
def orders_page():
    return render_template("orders.html")


@app.route("/matings")
def matings_page():
    return render_template("matings.html")


@app.route("/litters")
def litters_page():
    return render_template("litters.html")


@app.route("/orders/new")
def add_order_page():
    guard = require_owner_page_access()
    if guard:
        return guard
    return render_template("add-order.html")


@app.route("/orders/<order_id>")
def order_detail_page(order_id):
    return render_template("order-detail.html")


@app.route("/master/add-pig")
def add_pig_page():
    return render_template("add-pig.html")


@app.route("/master/add-product")
def add_product_page():
    return render_template("add-product.html")


@app.route("/master/add-pen")
def add_pen_page():
    return render_template("add-pen.html")


@app.route("/master/add-litter")
def add_litter_page():
    return render_template("add-litter.html")


@app.route("/master/add-mating")
def add_mating_page():
    return render_template("add-mating.html")


@app.route("/breeding-analytics")
def breeding_analytics_page():
    return render_template("breeding-analytics.html")


@app.route("/breeding-analytics/<pig_id>")
def breeding_analytics_detail_page(pig_id):
    return render_template("breeding-analytics-detail.html")


@app.route("/pig/<pig_id>")
def pig_detail_page(pig_id):
    identity = mortality_session_identity()
    return render_template("pig-detail.html", mortality_identity=identity,
        legacy_removal_authorized=owner_session_is_valid("admin"),
        mortality_csrf=mortality_csrf_token(),
        mortality_language=(identity or {}).get("language", "en"))


@app.route("/pig/<pig_id>/family-tree")
def family_tree_page(pig_id):
    return render_template("family-tree.html")


@app.route("/pig/<pig_id>/weights")
def pig_weight_history_page(pig_id):
    return render_template("pig-weight-history.html")


@app.route("/pig/<pig_id>/treatment")
def pig_treatment_page(pig_id):
    return render_template("pig-treatment.html")


@app.route("/pig/<pig_id>/treatments")
def pig_treatment_history_page(pig_id):
    return render_template("pig-treatment-history.html")


@app.route("/pig/<pig_id>/movement")
def pig_movement_page(pig_id):
    return render_template("pig-movement.html")


@app.route("/pig/<pig_id>/movements")
def pig_movement_history_page(pig_id):
    return render_template("pig-movement-history.html")


@app.route("/litter/<litter_id>")
def litter_detail_page(litter_id):
    return render_template("litter-detail.html", weaning_identity=weaning_session_identity(),
        weaning_csrf=weaning_csrf_token(), treatment_identity=treatment_session_identity(),
        treatment_csrf=treatment_csrf_token())


@app.route("/pig-weights")
def pig_weights_page():
    return render_template("pig-weights.html")


@app.route("/bulk-weights")
def bulk_weights_page():
    return render_template("bulk-weights.html")


@app.route("/weight-report")
def weight_report_page():
    return render_template("weight-report.html")


@app.route("/print-sheets")
def print_sheets_page():
    return render_template("print-sheets.html")


@app.route("/paring-werpselrekord")
def mating_litter_record_page():
    return render_template("paring-werpselrekord.html")


@app.route("/verwagte-jongdatums")
def expected_farrowing_dates_page():
    return render_template("verwagte-jongdatums.html")


@app.route("/health")
def health():
    return {"status": "ok"}, 200


@app.route("/health/revision")
def revision_health():
    """Expose bounded public deployment identity and loaded visibility state."""
    revision = str(os.environ.get("RENDER_GIT_COMMIT") or "").strip().lower()
    provider_verified = os.environ.get("RENDER") == "true"
    revision_valid = (
        len(revision) == 40
        and all(character in "0123456789abcdef" for character in revision)
    )
    identity_complete = provider_verified and revision_valid
    from modules.telemetry.rootline_input_health import input_health_enabled
    import re
    service = str(os.environ.get("RENDER_SERVICE_ID") or "")
    instance = str(os.environ.get("RENDER_INSTANCE_ID") or "")
    service_valid = provider_verified and re.fullmatch(r"srv-[a-z0-9]{20}", service) is not None
    instance_valid = provider_verified and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", instance) is not None
    return {
        "status": "ok" if identity_complete else "deployment_identity_unavailable",
        "provider": "render" if provider_verified else "unknown",
        "revision": revision if identity_complete else "",
        "identity_complete": identity_complete,
        "rootline_input_health_enabled": input_health_enabled(),
        "service_id": service if service_valid else "unknown",
        "instance_id": instance if instance_valid else "unknown",
    }, (200 if identity_complete else 503), {"Cache-Control": "no-store"}


@app.route("/health/database")
def database_health():
    body, status_code = check_database_health()
    return body, status_code


@app.route("/health/database/foundation")
def database_foundation_health():
    body, status_code = check_database_foundation()
    return body, status_code


@app.route("/health/database/order-schema")
def database_order_schema_health():
    body, status_code = check_order_schema()
    return body, status_code


@app.route("/health/database/sales-transaction-schema")
def database_sales_transaction_schema_health():
    body, status_code = check_sales_transaction_schema()
    return body, status_code


@app.route("/health/database/sales-payment-date-schema")
def database_sales_payment_date_schema_health():
    body, status_code = check_sales_transaction_payment_date_schema()
    return body, status_code


@app.route("/health/database/telemetry-power-schema")
def database_telemetry_power_schema_health():
    body, status_code = check_telemetry_power_schema()
    return body, status_code


@app.route("/health/database/telemetry-weather-schema")
def database_telemetry_weather_schema_health():
    body, status_code = check_telemetry_weather_schema()
    return body, status_code


@app.route("/health/database/irrigation-schema")
def database_irrigation_schema_health():
    body, status_code = check_irrigation_schema()
    return body, status_code


@app.route("/health/database/telemetry-rollup-schema")
def database_telemetry_rollup_schema_health():
    body, status_code = check_telemetry_rollup_schema()
    return body, status_code


if __name__ == "__main__":
    app.run(debug=True)
