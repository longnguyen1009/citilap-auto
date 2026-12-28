"""Offline Desk and Bridge checks. No release build or deployment."""
import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DESK = ROOT / "desk"
BRIDGE = ROOT / "bridge"
QUICK = [
    "tests/test_phase6_web_admin_and_ops_fix.py",
    "tests/test_p3_1_host_client_mode.py",
    "tests/test_ctdozlite.py::test_start_focuses_existing_window_and_routes_flash_message",
    "tests/test_desk_zalo_sync.py::test_local_desk_launcher_never_persists_admin_token_and_preserves_user_config",
    "tests/test_phase11_permissions_and_cache_safety.py::test_operator_settings_policy_update_requires_auth_csrf_and_exposes_no_tokens",
    "tests/test_desk_sale_token_ui.py",
]
EXTENDED = [
    "tests/test_p1_1_zalo_chat_fidelity.py",
    "tests/test_zalo_desk_parity_p0_p1.py",
    "tests/test_phase11_permissions_and_cache_safety.py",
    "tests/test_phase13_authorized_customer_360.py",
    "tests/test_phase15_in_context_sales_tools.py",
    "tests/test_p2_1_sale_layout_and_crm.py",
    "tests/test_closing_suite_v22.py",
    "tests/test_phase12_sale_inbox_ux.py::test_phase12_tags_and_internal_notes_never_send_customer_messages",
    "tests/test_phase17b_and_p1_serial_deposit.py::test_p1_serial_reservation_exclusivity_expiry_and_cancel_release",
    "tests/test_p3_3_replay.py",
    "tests/test_phase17a_web_sale_rbac.py",
    "tests/test_realtime_omnichannel_and_preapproved_post.py::test_sse_overflow_resync_and_cancel",
    "tests/test_realtime_omnichannel_and_preapproved_post.py::test_idle_sse_does_not_occupy_executor",
    "tests/test_desk_bridge_contract.py::test_suggest_ai_dify_releases_lock_rechecks_versions_and_preserves_human_active",
    "tests/test_desk_p3_media_private.py::test_p3_private_reply_full_lifecycle_retry_uncertain_conn_id_and_stop_all",
    "tests/test_dispatch_review_guards.py",
    "tests/test_dispatch_cached_state.py",
    "tests/test_javis_inbox_integration.py::test_inbox_api_delta_sync_guided_draft_profile_yield_and_private_reply",
]
RUST = [
    "desk_chat_fidelity_regressions",
    "desk_p1_1_chat_fidelity",
    "desk_zalo_chat_ui",
    "desk_p1_list_replay",
    "zalo_push_queue_regressions",
    "desk_p2_1_layout_and_crm",
    "desk_layout",
    "desk_ctdozlite_ux",
    "desk_safety",
    "phase13_customer_360",
    "phase15_in_context_sales_tools",
    "desk_p3_1_host_client_separation",
    "desk_ui_transport_regressions",
    "desk_p1_p2_sync",
    "phase11_permissions_and_cache_safety",
    "citilap_multisale_sync_cache",
]
LINT = [
    "app/api/routes_desk.py",
    "app/connectors/ctdozlite.py",
    "app/connectors/zalo_mcp.py",
    "app/core/desk_sync.py",
    "app/core/desk_collab.py",
    "app/core/message_parity.py",
    "tests/test_p1_1_zalo_chat_fidelity.py",
    "app/autosale/identity_links.py",
    "app/autosale/closing_suite.py",
    "app/autosale/sales_tools.py",
    "tests/test_phase15_in_context_sales_tools.py",
    "app/autosale/inbox_pro.py",
    "tests/test_zalo_desk_parity_p0_p1.py",
    "app/api/routes_ops.py",
    "app/api/routes_ui.py",
    "tests/test_phase6_web_admin_and_ops_fix.py",
    "tests/test_desk_sale_token_ui.py",
]


def run(directory, *args):
    print(f"[{directory.name}] {' '.join(args[:5])}", flush=True)
    result = subprocess.run(args, cwd=directory)
    if result.returncode:
        raise SystemExit(result.returncode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="Include all docs/82 acceptance suites")
    full = parser.parse_args().full
    uv = ("uv", "run", "--offline", "--no-sync")
    run(BRIDGE, "node", "--check", "app/web/static/app.js")
    run(BRIDGE, *uv, "ruff", "check", *LINT, "../run_desk_tests.py")
    if full:
        if os.name == "nt":
            run(DESK, "powershell.exe", "-NoProfile", "-Command",
                "$debug = Join-Path $PWD 'target/debug/*'; "
                "if (Get-Process | Where-Object Path -Like $debug) {throw 'Desk debug in use'}")
        suite_args = [item for name in RUST for item in ("--test", name)]
        run(DESK, "cargo", "test", "--locked", "--offline", "--target-dir", "target",
            "--no-fail-fast", *suite_args)
        run(DESK, sys.executable, "-B", "scripts/check_invariants.py")
        run(DESK, sys.executable, "-B", "tests/check_invariants_rules.py")
    selected = QUICK if not full else EXTENDED + [t for t in QUICK if t.split("::")[0] not in EXTENDED]
    run(BRIDGE, *uv, "pytest", "-q", "--tb=short", *selected)
    print("Desk offline checks passed.")


if __name__ == "__main__":
    main()
