"""Jinja2 Template Rendering & Vietnamese Business Label Helpers for CitiLap Web UI."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from app.api.auth import attach_csrf_cookie, ensure_csrf_token
from app.config import settings
from app.core.engine import stop_all_state
from app.core.models import (
    Account,
    DiscoveredPost,
    DiscoveredPostStatus,
    Task,
    TaskStatus,
)

WEB_ROOT = Path(__file__).resolve().parents[1] / "web"
TEMPLATES_DIR = WEB_ROOT / "templates"
STATIC_DIR = WEB_ROOT / "static"

jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
)

GROUP_MODE_LABELS: dict[str, str] = {
    "SHADOW": "Chỉ quét & viết nháp (An toàn)",
    "AI_DRAFT": "Chờ chủ shop duyệt mới gửi",
    "AI_AUTO": "Tự động gửi trong hạn mức",
    "HUMAN_ONLY": "Chỉ người thật làm",
    "OFF": "Tắt hoàn toàn",
}

MESSENGER_MODE_LABELS: dict[str, str] = {
    "HUMAN_ONLY": "Chỉ Sale trả lời (Khuyên dùng)",
    "AI_DRAFT": "AI viết nháp cho Sale duyệt",
    "AI_AUTO": "AI tự trả lời khách",
}

LOGIN_STATE_META: dict[str, dict[str, str]] = {
    "LOGGED_IN": {"label": "Đã đăng nhập Facebook", "badge": "ok"},
    "WAITING_LOGIN": {"label": "Đang chờ đăng nhập trên Chrome…", "badge": "warn"},
    "CHECKPOINT_REQUIRED": {"label": "Cần xác minh Checkpoint / 2FA", "badge": "danger"},
    "ERROR": {"label": "Lỗi mở trình duyệt", "badge": "danger"},
    "NOT_LOGGED_IN": {"label": "Chưa đăng nhập", "badge": "neutral"},
}

POST_STATUS_LABELS: dict[str, dict[str, str]] = {
    "SHADOW_LOGGED": {"label": "Chờ duyệt (Nháp)", "badge": "warn"},
    "NEW": {"label": "Đã duyệt — Đang chờ gửi", "badge": "info"},
    "COMMENTED": {"label": "Đã bình luận", "badge": "ok"},
    "SKIPPED": {"label": "Đã bỏ qua", "badge": "neutral"},
    "UNCERTAIN": {"label": "Chưa rõ kết quả", "badge": "danger"},
    "UNCERTAIN_ID": {"label": "Thiếu ID bài viết", "badge": "danger"},
    "BLOCKED_CATALOG_CHANGED": {"label": "Đã chặn do giá/kho đổi", "badge": "danger"},
}

PUBLISH_STATUS_LABELS: dict[str, dict[str, str]] = {
    "PLANNED": {"label": "Đã lên lịch", "badge": "info"},
    "SUBMITTED": {"label": "Đã gửi lên Facebook", "badge": "info"},
    "PENDING_APPROVAL": {"label": "Chờ Admin Group duyệt", "badge": "warn"},
    "APPROVED": {"label": "Đã duyệt hiển thị", "badge": "ok"},
    "REJECTED": {"label": "Bị Group từ chối", "badge": "danger"},
    "UNKNOWN": {"label": "Chưa xác định", "badge": "neutral"},
    "BLOCKED_CATALOG_CHANGED": {"label": "Đã chặn do kho đổi", "badge": "danger"},
}

HANDOFF_STATE_LABELS: dict[str, dict[str, str]] = {
    "HUMAN_ACTIVE": {"label": "Sale đang xử lý", "badge": "ok"},
    "WAITING_HUMAN": {"label": "Cần Sale tiếp quản ngay", "badge": "danger"},
    "AI_DRAFT": {"label": "AI đang gợi ý nháp", "badge": "warn"},
    "AI_AUTO": {"label": "AI đang tự trả lời", "badge": "info"},
    "READY_FOR_AI": {"label": "Sẵn sàng trả lại AI", "badge": "neutral"},
}

PERSONA_DESC: dict[str, str] = {
    "sale_1": "Thân thiện · Tư vấn sinh viên, ngân sách mềm",
    "sale_2": "Kỹ thuật · So sánh cấu hình, pin, độ bền",
    "sale_3": "Lịch sự · Khách doanh nhân, máy mỏng nhẹ",
    "sale_4": "Nhanh gọn · Săn kèo gaming, đồ họa",
    "sale_5": "Kỹ lưỡng · Chăm sóc khách cần tư vấn sâu",
}

INTENT_REASON_LABELS: dict[str, str] = {
    "BUY_LAPTOP": "NÊN BÌNH LUẬN — Đúng khách tìm mua laptop",
    "SKIP:OLD_POST": "Bỏ qua — Bài đăng cũ hơn khoảng thời gian quét",
    "SKIP:COMPETITOR_OR_SPAM": "Bỏ qua — Không phải khách hỏi mua (tin bán hàng / rao vặt / spam)",
    "SKIP:OLD_OR_HOT": "Bỏ qua — Bài quá cũ hoặc đã có >15 bình luận",
    "SKIP:UNCERTAIN_ID": "Bỏ qua — Thiếu mã bài viết Facebook ổn định",
    "SKIP:AUTHOR_COOLDOWN": "Bỏ qua — Khách này vừa được tương tác trong 3 ngày gần đây",
    "SKIP:AI_FAILED": "Bỏ qua — AI chưa chấm được hoặc lỗi kết nối model",
    "SKIP:GUARDRAIL_BLOCKED": "Bỏ qua — Không đạt chốt kiểm giá / mẫu câu hợp lệ",
    "SKIP:GROUP_DISABLED": "Bỏ qua — Group đang tắt quyền bình luận",
    "SKIP:LOW_SCORE_OLD": "Bỏ qua — Bài cũ và điểm nhu cầu < 70",
    "SKIP:MODE_OR_ASSIGNMENT": "Bỏ qua — Nick chưa bật quét hoặc không phụ trách Group này",
}


def format_vnd(amount: int | float | None) -> str:
    if amount is None:
        return "—"
    return f"{int(amount):,}đ".replace(",", ".")


def humanize_task_error(error_message: str | None) -> str:
    """Translate raw engine/Playwright error codes into plain Vietnamese for shop owners."""
    raw = (error_message or "").strip()
    if not raw:
        return ""
    up = raw.upper()
    if up.startswith("AUTHOR_RECENTLY_CONTACTED"):
        return "Bị chặn chống spam vì khách này vừa được tương tác trước đó (bấm Gửi lại nếu bạn xác nhận chưa có bình luận trên Facebook)."
    if "DOM_COMMENT_VERIFICATION_FAILED" in up:
        return "Đã thao tác gửi nhưng chưa xác minh được bình luận trên Facebook. Kiểm tra bài gốc bằng đúng tài khoản Sale."
    if "MISSING_COMMENT_BOX_SELECTOR" in up:
        return "Không tìm thấy ô bình luận trên bài viết (bài có thể đã bị khóa bình luận, xóa, hoặc nick chưa vào Group)."
    if "MISSING_GROUP_COMPOSER_SELECTOR" in up:
        return "Không mở được khung Tạo bài viết trong Group (hãy kiểm tra nick Sale đã tham gia Group và đang mở Chrome chưa)."
    if "MISSING_GROUP_POST_SUBMIT_BUTTON" in up:
        return "Đã nhập nội dung nhưng không tìm thấy nút 'Đăng' sáng trên Facebook Group."
    if "DOM_GROUP_POST_VERIFICATION_FAILED" in up:
        return "Đã bấm Đăng nhưng chưa xác nhận được bài xuất hiện (có thể đang chờ Admin Group duyệt — hãy kiểm tra trên Group)."
    if "GROUP_MODE_NOT_AI_AUTO" in up:
        return "Nick Sale đang ở chế độ Nháp/Tắt — hãy bật chế độ 'Tự động gửi trong hạn mức (AI_AUTO)' ở mục Tài khoản."
    if "GROUP_COMMENT_DISABLED" in up:
        return "Group này đang tắt quyền bình luận — hãy bật lại ở tab Danh sách Group."
    if "GROUP_POST_DISABLED" in up:
        return "Group này đang tắt quyền đăng bài — hãy bật lại ở tab Danh sách Group."
    if "ACCOUNT_NOT_ASSIGNED_TO_GROUP" in up:
        return "Nick Sale này không được phân công phụ trách Group này."
    if "MIN_GAP_NOT_MET" in up:
        return "Đang nghỉ giãn cách an toàn giữa 2 lượt gửi — hệ thống sẽ tự gửi ở chu kỳ kế tiếp."
    if "HOURLY_COMMENT_LIMIT_REACHED" in up or "DAILY_COMMENT_LIMIT_REACHED" in up:
        return "Nick Sale đã đạt giới hạn bình luận an toàn trong giờ/ngày hôm nay."
    if "DAILY_POST_LIMIT_REACHED" in up:
        return "Nick Sale đã đạt giới hạn đăng bài trong ngày hôm nay."
    if "BLOCKED_CATALOG" in up:
        return "Tạm chặn vì giá hoặc tình trạng tồn kho của máy vừa thay đổi trên Google Sheets."
    if "CHECKPOINT" in up or "2FA" in up:
        return "Facebook yêu cầu xác minh Checkpoint / 2FA — hãy xử lý trực tiếp trên cửa sổ Chrome."
    if "MISSING_META_PAGE_CREDENTIALS" in up:
        return "Chưa cấu hình Meta Page ID / Access Token cho Fanpage."
    if "STOP_ALL" in up:
        return "Hệ thống đang bật chế độ Tạm dừng toàn cục (STOP_ALL)."
    return raw


jinja_env.filters["vnd"] = format_vnd
jinja_env.filters["humanize_error"] = humanize_task_error


def _compute_static_version() -> str:
    try:
        mtimes = [
            int((STATIC_DIR / fname).stat().st_mtime)
            for fname in ("app.js", "app.css")
            if (STATIC_DIR / fname).is_file()
        ]
        return str(max(mtimes)) if mtimes else "1"
    except Exception:
        return "1"


def render_html(
    request: Request,
    template_name: str,
    context: dict[str, Any],
    *,
    db: Session | None = None,
    active_nav: str = "overview",
    issue_csrf: bool = True,
) -> HTMLResponse:
    csrf_token: str | None = None
    if issue_csrf:
        csrf_token = ensure_csrf_token(request)

    shared: dict[str, Any] = {
        "request": request,
        "active_nav": active_nav,
        "csrf_token": csrf_token or "",
        "static_version": _compute_static_version(),
        "chatwoot_base_url": settings.chatwoot_base_url.rstrip("/"),
        "group_mode_labels": GROUP_MODE_LABELS,
        "messenger_mode_labels": MESSENGER_MODE_LABELS,
        "login_state_meta": LOGIN_STATE_META,
        "post_status_labels": POST_STATUS_LABELS,
        "publish_status_labels": PUBLISH_STATUS_LABELS,
        "handoff_state_labels": HANDOFF_STATE_LABELS,
        "persona_desc": PERSONA_DESC,
        "intent_reason_labels": INTENT_REASON_LABELS,
        "flash_msg": request.query_params.get("msg"),
        "flash_kind": request.query_params.get("kind", "info"),
    }

    if db is not None:
        stop_all, stop_version = stop_all_state(db)
        pending_leads = (
            db.query(DiscoveredPost)
            .filter(DiscoveredPost.status == DiscoveredPostStatus.SHADOW_LOGGED.value)
            .count()
        )
        uncertain_count = (
            db.query(Task)
            .filter(Task.status.in_([TaskStatus.UNCERTAIN.value, TaskStatus.QUARANTINED_RESTORE.value]))
            .count()
        )
        accounts_count = db.query(Account).filter(Account.channel_type == "PERSONAL").count()
        shared.update(
            {
                "stop_all": stop_all,
                "stop_version": stop_version,
                "nav_pending_leads": pending_leads,
                "nav_uncertain_count": uncertain_count,
                "nav_accounts_count": accounts_count,
            }
        )

    shared.update(context)
    template = jinja_env.get_template(template_name)
    # Normalize Jinja2/MarkupSafe apostrophe entity `&#39;` to `&#x27;` (HTML5 equivalent,
    # preserving exact XSS regression test expectations).
    rendered = template.render(**shared).replace("&#39;", "&#x27;")
    resp = HTMLResponse(content=rendered)
    if csrf_token:
        attach_csrf_cookie(resp, csrf_token)
    return resp
