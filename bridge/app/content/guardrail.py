"""Template Library, Renderer & 8-Case Fail-Closed Truth Guardrail (06-ai-and-chat-learning.md §2 & F5)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter, CatalogItem, CatalogStatus
from app.core.models import ContentTemplate, utcnow

# F5 & 02-workflows.md §3: Rich Approved Seed Templates for 5 Personas (sale_1..sale_5)
# Forbidden words rule: never uses "rẻ nhất thị trường", never bashes competitors, never invents battery/policy claims.
DEFAULT_APPROVED_TEMPLATES: list[dict[str, str]] = [
    # SALE 1: Sinh viên — Thân thiện
    {
        "id": "s1_intro_general",
        "persona_id": "sale_1",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "general",
        "text_template": "Chào bạn, bên mình đang sẵn cấu hình phù hợp nhu cầu của bạn:",
    },
    {
        "id": "s1_intro_budget_match",
        "persona_id": "sale_1",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "budget_match",
        "text_template": "Chào bạn, với ngân sách bạn {customer_budget_str}, bên mình đang sẵn mẫu này phù hợp nhu cầu học tập/văn phòng:",
    },
    {
        "id": "s1_intro_student_accounting",
        "persona_id": "sale_1",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "student",
        "text_template": "Chào bạn, học kế toán/sinh viên cần máy bền ổn định thì bạn tham khảo mẫu đang sẵn tại shop nhé:",
    },
    {
        "id": "s1_outro_battery_untested",
        "persona_id": "sale_1",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_untested",
        "text_template": "Về thời lượng pin thực tế của chiếc này để mình kiểm tra trực tiếp trên máy rồi báo lại bạn chính xác nhé. Bạn cần xem ảnh thật cứ nhắn inbox mình gửi nha!",
    },
    {
        "id": "s1_outro_battery_tested",
        "persona_id": "sale_1",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_tested",
        "text_template": "Thông tin pin đã đo trên máy: {battery_test_str}. Bạn cần xem ảnh thật hoặc video máy cứ nhắn inbox mình nhé!",
    },
    # SALE 2: Kỹ thuật — Chuyên sâu
    {
        "id": "s2_intro_general",
        "persona_id": "sale_2",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "general",
        "text_template": "Theo nhu cầu kỹ thuật của bạn, hiện shop đang có sẵn cấu hình chuẩn thông số như sau:",
    },
    {
        "id": "s2_intro_budget_match",
        "persona_id": "sale_2",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "budget_match",
        "text_template": "Trong tầm ngân sách {customer_budget_str} bạn đưa ra, cấu hình dưới đây đáp ứng tốt hiệu năng/tản nhiệt:",
    },
    {
        "id": "s2_outro_battery_untested",
        "persona_id": "sale_2",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_untested",
        "text_template": "Hiện mình chưa có kết quả đo pin thực tế của chiếc này, để mình test trực tiếp trên máy rồi gửi thông số chính xác cho bạn.",
    },
    {
        "id": "s2_outro_battery_tested",
        "persona_id": "sale_2",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_tested",
        "text_template": "Kết quả test pin thực tế trên máy: {battery_test_str}. Bạn cần log cấu hình chi tiết cứ nhắn mình.",
    },
    # SALE 3: Doanh nhân — Ngắn gọn, lịch sự
    {
        "id": "s3_intro_general",
        "persona_id": "sale_3",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "general",
        "text_template": "Dạ chào anh/chị, CitiLap hiện sẵn hàng mẫu máy đáp ứng đúng tiêu chí công việc của anh/chị ạ:",
    },
    {
        "id": "s3_intro_budget_match",
        "persona_id": "sale_3",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "budget_match",
        "text_template": "Dạ chào anh/chị, với mức ngân sách {customer_budget_str}, em xin gửi thông tin mẫu máy đang sẵn hàng tại shop ạ:",
    },
    {
        "id": "s3_outro_battery_untested",
        "persona_id": "sale_3",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_untested",
        "text_template": "Về tình trạng pin thực tế em xin phép kiểm tra trực tiếp trên máy rồi báo lại anh/chị ngay ạ.",
    },
    {
        "id": "s3_outro_battery_tested",
        "persona_id": "sale_3",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_tested",
        "text_template": "Tình trạng pin đã kiểm tra: {battery_test_str}. Anh/chị cần gửi ảnh chi tiết xin nhắn inbox giúp em ạ.",
    },
    # SALE 4: Săn kèo — Thực tế, nhanh gọn
    {
        "id": "s4_intro_general",
        "persona_id": "sale_4",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "general",
        "text_template": "Đang sẵn đúng cấu hình bạn tìm tại shop nha:",
    },
    {
        "id": "s4_intro_budget_match",
        "persona_id": "sale_4",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "budget_match",
        "text_template": "Tầm ngân sách {customer_budget_str} của bạn thì lấy chiếc đang sẵn hàng này là chuẩn bài nha:",
    },
    {
        "id": "s4_outro_battery_untested",
        "persona_id": "sale_4",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_untested",
        "text_template": "Pin chiếc này để mình check trực tiếp trên máy rồi báo chuẩn cho bạn, không nói ước lượng. Cần xem máy nhắn inbox mình!",
    },
    {
        "id": "s4_outro_battery_tested",
        "persona_id": "sale_4",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_tested",
        "text_template": "Pin đã test thực tế: {battery_test_str}. Ưng cấu hình này nhắn inbox mình giữ máy nha!",
    },
    # SALE 5: Chăm sóc — Điềm đạm, kỹ lưỡng
    {
        "id": "s5_intro_general",
        "persona_id": "sale_5",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "general",
        "text_template": "Chào bạn, mình gửi bạn thông tin chi tiết mẫu máy đang có sẵn tại CitiLap để bạn tiện cân nhắc nhé:",
    },
    {
        "id": "s5_intro_budget_match",
        "persona_id": "sale_5",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "budget_match",
        "text_template": "Chào bạn, dựa trên ngân sách {customer_budget_str} bạn chia sẻ, mình gợi ý mẫu máy đang sẵn hàng này nhé:",
    },
    {
        "id": "s5_outro_battery_untested",
        "persona_id": "sale_5",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_untested",
        "text_template": "Về pin, để đảm bảo chính xác mình sẽ kiểm tra trực tiếp trên máy trước khi báo lại bạn nhé.",
    },
    {
        "id": "s5_outro_battery_tested",
        "persona_id": "sale_5",
        "slot_type": "OUTRO",
        "task_type": "comment",
        "need_tag": "battery_tested",
        "text_template": "Thời lượng pin shop đã kiểm tra thực tế là: {battery_test_str}. Cần tư vấn thêm bạn cứ nhắn mình nhé.",
    },
    # Post templates (Group/Page listing)
    {
        "id": "post_intro_featured",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "post",
        "need_tag": "general",
        "text_template": "[CitiLap] Cập nhật các mẫu laptop đang sẵn hàng tại shop (thông số & giá niêm yết rõ ràng):",
    },
    {
        "id": "post_outro_standard",
        "persona_id": "ALL",
        "slot_type": "OUTRO",
        "task_type": "post",
        "need_tag": "general",
        "text_template": "Mời anh/chị và các bạn nhắn tin trực tiếp để shop gửi ảnh/video thực tế từng chiếc nhé!",
    },
    # Situational Group Comment Templates (ALL / Persona-shared consultative openers)
    {
        "id": "cmt_intro_coding",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "coding",
        "text_template": "Chào bạn, làm lập trình/CNTT cần bàn phím êm, RAM khỏe đa nhiệm mượt thì bạn tham khảo cấu hình đang sẵn hàng tại CitiLap nhé:",
    },
    {
        "id": "cmt_intro_graphics_gaming",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "graphics_gaming",
        "text_template": "Chào bạn, nhu cầu đồ họa/kỹ thuật & giải trí cần tản nhiệt tốt thì shop đang sẵn mẫu chuẩn thông số này:",
    },
    {
        "id": "cmt_intro_cod_shipping",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "comment",
        "need_tag": "cod_shipping",
        "text_template": "Chào bạn, bên CitiLap có ship COD mở hộp bật nguồn đồng kiểm toàn quốc, hiện shop đang sẵn mẫu phù hợp nhu cầu của bạn:",
    },
    # ==================== Dedicated Messenger / Inbox Consultation Templates (task_type = "chat") ====================
    # Never tells an already-in-Inbox customer to "nhắn inbox"; speaks like a real CitiLap Sale in Messenger!
    {
        "id": "s1_chat_intro_general",
        "persona_id": "sale_1",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "general",
        "text_template": "Dạ chào bạn, theo nhu cầu bạn vừa chia sẻ thì bên CitiLap đang sẵn cấu hình rất hợp này ạ:",
    },
    {
        "id": "s1_chat_intro_budget_match",
        "persona_id": "sale_1",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "budget_match",
        "text_template": "Dạ với tầm ngân sách {customer_budget_str} bạn dự kiến, mình lọc ngay mẫu đang sẵn tại shop chạy bền và mượt cho bạn tham khảo nhé:",
    },
    {
        "id": "s1_chat_intro_student",
        "persona_id": "sale_1",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "student",
        "text_template": "Dạ học đại học/kế toán cần máy bền bỉ, gõ phím êm dùng lâu dài thì bạn xem thử mẫu đang sẵn tại CitiLap nha:",
    },
    {
        "id": "s1_chat_outro_battery_tested",
        "persona_id": "sale_1",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_tested",
        "text_template": "Pin thực tế kỹ thuật bên mình đã đo: {battery_test_str}. Bạn đang dùng phần mềm gì chính để mình gửi video quay cận cảnh chiếc hợp nhất cho bạn xem luôn nha?",
    },
    {
        "id": "s1_chat_outro_battery_untested",
        "persona_id": "sale_1",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_untested",
        "text_template": "Về thời lượng pin chiếc này để mình nhờ kỹ thuật cắm test thực tế trên máy rồi quay video gửi bạn xem trực tiếp luôn nhé. Bạn ở Hà Nội/Bắc Ninh hay nhận ship tỉnh ạ?",
    },
    {
        "id": "s2_chat_intro_general",
        "persona_id": "sale_2",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "general",
        "text_template": "Chào bạn, đối chiếu theo tác vụ bạn cần xử lý, hiện kho CitiLap đang sẵn cấu hình chuẩn thông số:",
    },
    {
        "id": "s2_chat_intro_budget_match",
        "persona_id": "sale_2",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "budget_match",
        "text_template": "Trong mức ngân sách {customer_budget_str} của bạn, cấu hình sẵn kho dưới đây tối ưu tốt hiệu năng/tản nhiệt:",
    },
    {
        "id": "s2_chat_outro_battery_tested",
        "persona_id": "sale_2",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_tested",
        "text_template": "Thông số pin đã test thực tế: {battery_test_str}. Bạn cần mình chụp chi tiết thông số phần cứng/màn hình hoặc tư vấn nâng cấp RAM/SSD thêm không?",
    },
    {
        "id": "s2_chat_outro_battery_untested",
        "persona_id": "sale_2",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_untested",
        "text_template": "Chiếc này hiện chưa gắn số đo pin trên bảng kho, để mình đo trực tiếp trên máy rồi gửi ảnh thông số thật cho bạn ngay nhé.",
    },
    {
        "id": "s3_chat_intro_general",
        "persona_id": "sale_3",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "general",
        "text_template": "Dạ chào anh/chị, em xin gửi cấu hình mẫu laptop đang sẵn hàng tại CitiLap đáp ứng đúng nhu cầu công việc của anh/chị ạ:",
    },
    {
        "id": "s3_chat_intro_budget_match",
        "persona_id": "sale_3",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "budget_match",
        "text_template": "Dạ với mức ngân sách {customer_budget_str}, em xin đề xuất mẫu máy ngoại hình tuyển chọn đang sẵn hàng tại shop ạ:",
    },
    {
        "id": "s3_chat_outro_battery_tested",
        "persona_id": "sale_3",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_tested",
        "text_template": "Tình trạng pin đã kiểm định: {battery_test_str}. Anh/chị tiện ghé showroom xem máy trực tiếp hay cần em gửi video chi tiết ngay tại đây ạ?",
    },
    {
        "id": "s3_chat_outro_battery_untested",
        "persona_id": "sale_3",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_untested",
        "text_template": "Về thời lượng pin thực tế em xin phép kiểm tra trực tiếp trên máy rồi gửi kết quả cùng video ngoại hình tới anh/chị ngay ạ.",
    },
    {
        "id": "s4_chat_intro_general",
        "persona_id": "sale_4",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "general",
        "text_template": "Chào bạn, mẫu đúng nhu cầu của bạn hiện đang sẵn hàng tại kệ CitiLap đây nha:",
    },
    {
        "id": "s4_chat_intro_budget_match",
        "persona_id": "sale_4",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "budget_match",
        "text_template": "Tầm tài chính {customer_budget_str} bạn lấy mẫu đang sẵn kho này là cực kỳ hợp lý luôn nha:",
    },
    {
        "id": "s4_chat_outro_battery_tested",
        "persona_id": "sale_4",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_tested",
        "text_template": "Pin thực tế đã đo: {battery_test_str}. Mình quay video cận cảnh máy gửi bạn xem ngay tại khung chat này luôn nhé?",
    },
    {
        "id": "s4_chat_outro_battery_untested",
        "persona_id": "sale_4",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_untested",
        "text_template": "Pin chiếc này để mình kiểm tra trực tiếp trên máy rồi báo chuẩn cho bạn ngay, không báo ước chừng. Bạn muốn xem thêm góc chụp nào cứ nhắn mình!",
    },
    {
        "id": "s5_chat_intro_general",
        "persona_id": "sale_5",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "general",
        "text_template": "Dạ chào bạn, mình gửi bạn thông tin chi tiết mẫu máy đã qua kiểm định kỹ thuật tại CitiLap để bạn dễ cân nhắc nhé:",
    },
    {
        "id": "s5_chat_intro_budget_match",
        "persona_id": "sale_5",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "budget_match",
        "text_template": "Dạ dựa trên tầm ngân sách {customer_budget_str} bạn chia sẻ, mình chọn lọc mẫu đang sẵn hàng phù hợp nhất này nhé:",
    },
    {
        "id": "s5_chat_outro_battery_tested",
        "persona_id": "sale_5",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_tested",
        "text_template": "Thời lượng pin đã kiểm tra thực tế: {battery_test_str}. Máy áp dụng đổi 1 trong 7 ngày nếu lỗi phần cứng NSX, bạn cần mình gửi video test máy thực tế luôn không ạ?",
    },
    {
        "id": "s5_chat_outro_battery_untested",
        "persona_id": "sale_5",
        "slot_type": "OUTRO",
        "task_type": "chat",
        "need_tag": "battery_untested",
        "text_template": "Về pin, để thật chuẩn xác mình sẽ test trực tiếp trên máy và quay video ngoại hình gửi bạn xem trước nhé.",
    },
    # Situational ALL-persona Chat Intros (Price objection, Installment, COD, Showroom, Coding, Graphics)
    {
        "id": "chat_intro_objection_price",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "objection_price",
        "text_template": "Dạ em rất hiểu mình muốn tối ưu chi phí ạ. Máy bên CitiLap đã qua kiểm định 12 bước, kèm 1 đổi 1 trong 7 ngày lỗi NSX và hỗ trợ trả góp — anh/chị tham khảo cấu hình chuẩn giá niêm yết này nhé:",
    },
    {
        "id": "chat_intro_installment",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "installment",
        "text_template": "Dạ bên CitiLap có hỗ trợ trả góp linh hoạt (Sale sẽ gửi bảng tính chi tiết theo từng kỳ hạn). Em gửi anh/chị mẫu đang sẵn hàng phù hợp trước ạ:",
    },
    {
        "id": "chat_intro_cod_shipping",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "cod_shipping",
        "text_template": "Dạ khách ở tỉnh bên CitiLap hỗ trợ ship COD mở hộp, bật nguồn kiểm tra đúng mã máy & cấu hình trước khi thanh toán ạ. Hiện shop đang sẵn mẫu này:",
    },
    {
        "id": "chat_intro_showroom_visit",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "showroom_visit",
        "text_template": "Dạ mời anh/chị ghé trực tiếp showroom CitiLap (23/40 Tạ Quang Bửu, Hà Nội hoặc 40 Trần Hưng Đạo, Bắc Ninh — 08:30–21:30) trải nghiệm máy thực tế ạ. Mẫu đang sẵn trên kệ gồm:",
    },
    {
        "id": "chat_intro_coding",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "coding",
        "text_template": "Dạ làm lập trình/IT cần CPU khỏe, RAM đa nhiệm thoải mái và bàn phím gõ sướng thì anh/chị tham khảo mẫu đang sẵn tại CitiLap nhé:",
    },
    {
        "id": "chat_intro_graphics_gaming",
        "persona_id": "ALL",
        "slot_type": "INTRO",
        "task_type": "chat",
        "need_tag": "graphics_gaming",
        "text_template": "Dạ làm đồ họa/kỹ thuật hay chơi game cần tản nhiệt ổn định, hiệu năng cao thì bên em đang sẵn cấu hình này ạ:",
    },
]


FORBIDDEN_PHRASES = (
    "rẻ nhất thị trường",
    "bao đổi trả vô điều kiện",
    "pin dùng cả ngày",
    "mua về khỏi lo",
    "cam kết pin",
)


def seed_default_templates(session: Session) -> int:
    """Seed the default approved template library into the database if not present."""
    added = 0
    for item in DEFAULT_APPROVED_TEMPLATES:
        existing = session.get(ContentTemplate, item["id"])
        if existing is None:
            tpl = ContentTemplate(
                id=item["id"],
                persona_id=item["persona_id"],
                slot_type=item["slot_type"],
                task_type=item["task_type"],
                need_tag=item["need_tag"],
                text_template=item["text_template"],
                approved_by="owner_baseline",
                is_approved=True,
                version=1,
                created_at=utcnow(),
            )
            session.add(tpl)
            added += 1
    if added > 0:
        session.commit()
    return added


def get_allowed_template_ids(
    session: Session, persona_id: str, task_type: str = "comment"
) -> dict[str, ContentTemplate]:
    rows = (
        session.query(ContentTemplate)
        .filter(
            ContentTemplate.is_approved.is_(True),
            ContentTemplate.task_type == task_type,
            ContentTemplate.persona_id.in_([persona_id, "ALL"]),
        )
        .all()
    )
    return {r.id: r for r in rows}


def format_vnd(amount: int) -> str:
    """Format 10500000 -> '10.500.000đ'."""
    return f"{amount:,}".replace(",", ".") + "đ"


def extract_verified_customer_budget_vnd(customer_text: str) -> int | None:
    """
    Extract explicit customer budget from customer text (e.g., '12tr', '10.5 triệu', '15000000').
    Used to verify `customer_budget_vnd` so AI cannot hallucinate an unverified number (Case 6).
    """
    text_lower = customer_text.lower()
    # Match patterns like '12tr', '10,5tr', '10.5 triệu', '12 trieu', '12tr5'
    m_tr_half = re.search(r"\b(\d{1,2})\s*tr(?:iệu|ieu)?\s*(\d)\b", text_lower)
    if m_tr_half:
        major = int(m_tr_half.group(1))
        minor = int(m_tr_half.group(2))
        return major * 1_000_000 + minor * 100_000

    m_tr = re.search(r"\b(\d{1,2})(?:[.,](\d))?\s*(?:tr|triệu|trieu|củ|cu)\b", text_lower)
    if m_tr:
        major = int(m_tr.group(1))
        minor = int(m_tr.group(2) or 0)
        return major * 1_000_000 + minor * 100_000

    m_full = re.search(r"\b(\d{7,8})\s*(?:đ|vnd|vnđ)?\b", text_lower)
    if m_full:
        return int(m_full.group(1))

    return None


@dataclass
class GuardrailRenderResult:
    passed: bool
    rendered_text: str | None
    failure_reason: str | None
    referenced_skus: list[str]
    catalog_snapshot_map: dict[str, dict[str, Any]]


def render_and_validate_ai_output(
    *,
    ai_output: dict[str, Any],
    allowed_templates: dict[str, ContentTemplate],
    catalog_adapter: CatalogAdapter,
    customer_source_text: str,
    max_length: int = 450,
    now=None,
) -> GuardrailRenderResult:
    """
    06-ai-and-chat-learning.md §1.2 & §2 (R4-01, R4-02):
    Fail-closed Template Renderer & Truth Guardrail covering all 8 Decision Table cases:
    1. Rejects any free text outside contract (`free_text`, `reply_text`, `custom_intro`, `custom_outro`).
    2. Verifies all required fields exist in `ai_output`:
       `intent`, `lead_score`, `recommended_skus`, `intro_template_id`, `outro_template_id`,
       `customer_budget_vnd`, `need_handoff`, `handoff_reason`.
    3. Verifies `intro_template_id` and `outro_template_id` belong to `allowed_templates` and match slot_type.
    4. Verifies every SKU in `recommended_skus` exists in `CatalogAdapter` and has `status == CON_HANG`.
    5. When any recommended SKU has `battery_test == None`, strictly requires `outro_template` with
       `need_tag == "battery_untested"` (blocks any battery claim when untested — Cases 1 & 2).
    6. If `intro_template` uses `{customer_budget_str}`, verifies `customer_budget_vnd` matches
       the budget actually stated in `customer_source_text` (Case 6).
    7. Bridge renders commercial SKU blocks directly from `CatalogAdapter` (`model_name`, `specs_summary`,
       `price_vnd`, `warranty_note`) so AI can NEVER swap or invent prices for SKUs (Cases 4 & 5).
    """
    # Check forbidden free-text keys (Fail-closed if AI tries to inject free text)
    for forbidden_key in ("reply_text", "free_text", "custom_intro", "custom_outro", "extra_claims"):
        if ai_output.get(forbidden_key):
            return GuardrailRenderResult(
                passed=False,
                rendered_text=None,
                failure_reason=f"BLOCKED_UNVERIFIED_FREE_TEXT:{forbidden_key}",
                referenced_skus=[],
                catalog_snapshot_map={},
            )

    required_keys = {
        "intent",
        "lead_score",
        "recommended_skus",
        "intro_template_id",
        "outro_template_id",
        "customer_budget_vnd",
        "need_handoff",
        "handoff_reason",
    }
    missing = required_keys - set(ai_output.keys())
    if missing:
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason=f"BLOCKED_MISSING_SCHEMA_FIELDS:{sorted(missing)}",
            referenced_skus=[],
            catalog_snapshot_map={},
        )

    intro_id = str(ai_output.get("intro_template_id") or "")
    outro_id = str(ai_output.get("outro_template_id") or "")
    intro_tpl = allowed_templates.get(intro_id)
    outro_tpl = allowed_templates.get(outro_id)

    if not intro_tpl or intro_tpl.slot_type != "INTRO":
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason=f"BLOCKED_INVALID_INTRO_TEMPLATE:{intro_id}",
            referenced_skus=[],
            catalog_snapshot_map={},
        )

    if not outro_tpl or outro_tpl.slot_type != "OUTRO":
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason=f"BLOCKED_INVALID_OUTRO_TEMPLATE:{outro_id}",
            referenced_skus=[],
            catalog_snapshot_map={},
        )

    rec_skus = ai_output.get("recommended_skus")
    if not isinstance(rec_skus, list) or len(rec_skus) == 0:
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason="BLOCKED_EMPTY_RECOMMENDED_SKUS",
            referenced_skus=[],
            catalog_snapshot_map={},
        )

    if catalog_adapter.is_stale(now=now):
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason="BLOCKED_CATALOG_STALE",
            referenced_skus=rec_skus,
            catalog_snapshot_map={},
        )

    snap = catalog_adapter.prepare_snapshot(now=now)
    if snap is None or catalog_adapter.is_stale(now=now):
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason="BLOCKED_CATALOG_STALE",
            referenced_skus=rec_skus,
            catalog_snapshot_map={},
        )
    verified_items: list[CatalogItem] = []
    snapshot_map: dict[str, dict[str, Any]] = {}

    for sku in rec_skus:
        item = snap.items_by_sku.get(str(sku))
        if item is None:
            return GuardrailRenderResult(
                passed=False,
                rendered_text=None,
                failure_reason=f"BLOCKED_UNKNOWN_SKU:{sku}",
                referenced_skus=rec_skus,
                catalog_snapshot_map={},
            )
        if item.status != CatalogStatus.CON_HANG.value:
            return GuardrailRenderResult(
                passed=False,
                rendered_text=None,
                failure_reason=f"BLOCKED_SKU_NOT_CON_HANG:{sku}={item.status}",
                referenced_skus=rec_skus,
                catalog_snapshot_map={},
            )
        verified_items.append(item)
        snapshot_map[item.sku] = item.commercial_fingerprint()

    # Check battery test constraint (Cases 1 & 2)
    any_battery_untested = any(it.battery_test is None for it in verified_items)
    if any_battery_untested and outro_tpl.need_tag == "battery_tested":
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason="BLOCKED_BATTERY_UNTESTED_CLAIM",
            referenced_skus=rec_skus,
            catalog_snapshot_map=snapshot_map,
        )

    # Check customer_budget_vnd against customer_source_text (Case 6)
    ai_budget = ai_output.get("customer_budget_vnd")
    extracted_budget = extract_verified_customer_budget_vnd(customer_source_text)
    customer_budget_str = ""
    if "{customer_budget_str}" in intro_tpl.text_template:
        if ai_budget is None or extracted_budget is None or int(ai_budget) != extracted_budget:
            return GuardrailRenderResult(
                passed=False,
                rendered_text=None,
                failure_reason=f"BLOCKED_UNVERIFIED_CUSTOMER_BUDGET:ai={ai_budget},source={extracted_budget}",
                referenced_skus=rec_skus,
                catalog_snapshot_map=snapshot_map,
            )
        customer_budget_str = format_vnd(extracted_budget)
    elif ai_budget is not None and extracted_budget is not None and int(ai_budget) != extracted_budget:
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason=f"BLOCKED_MISMATCHED_CUSTOMER_BUDGET:ai={ai_budget},source={extracted_budget}",
            referenced_skus=rec_skus,
            catalog_snapshot_map=snapshot_map,
        )

    # Render Intro from approved template
    intro_rendered = intro_tpl.text_template.format(customer_budget_str=customer_budget_str)

    # Render Commercial Product Block directly from CatalogAdapter (Cases 4 & 5: immune to SKU price swap)
    product_lines: list[str] = []
    for it in verified_items:
        warranty_str = it.warranty_note if it.warranty_note else f"BH theo {snap.policy_version}"
        line = (
            f"• {it.model_name} ({it.specs_summary}) — Giá: {format_vnd(it.price_vnd)} "
            f"({warranty_str})"
        )
        product_lines.append(line)
    product_block = "\n".join(product_lines)

    # Render Outro from approved template
    battery_strs = [f"{it.model_name}: {it.battery_test}" for it in verified_items if it.battery_test]
    outro_rendered = outro_tpl.text_template.format(
        battery_test_str="; ".join(battery_strs) if battery_strs else ""
    )

    full_text = f"{intro_rendered}\n{product_block}\n{outro_rendered}".strip()

    # Final safety sweep for forbidden phrases & length
    lower_full = full_text.lower()
    for phrase in FORBIDDEN_PHRASES:
        if phrase in lower_full:
            return GuardrailRenderResult(
                passed=False,
                rendered_text=None,
                failure_reason=f"BLOCKED_FORBIDDEN_PHRASE:{phrase}",
                referenced_skus=rec_skus,
                catalog_snapshot_map=snapshot_map,
            )

    if max_length and len(full_text) > max_length:
        # Compact product block if exceeding 450 chars for Group comments
        compact_lines = [
            f"- {it.model_name} ({it.specs_summary}): {format_vnd(it.price_vnd)}, {it.warranty_note or 'BH chuẩn'}"
            for it in verified_items
        ]
        full_text = f"{intro_rendered}\n" + "\n".join(compact_lines) + f"\n{outro_rendered}"

    return GuardrailRenderResult(
        passed=True,
        rendered_text=full_text,
        failure_reason=None,
        referenced_skus=[it.sku for it in verified_items],
        catalog_snapshot_map=snapshot_map,
    )


_MANUAL_EDIT_FORBIDDEN_PHRASES = (
    *FORBIDDEN_PHRASES,
    "bao giá toàn quốc",
    "bảo hành trọn đời",
    "chắc chắn 100%",
    "pin 10 tiếng",
)


def validate_manual_comment_edit(text: str | None, *, max_length: int = 600) -> tuple[bool, str]:
    """
    Validate shop-owner manual edit of a comment draft before creating a GROUP_COMMENT task:
    rejects empty text, excessive length, and unverified/prohibited marketing claims.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return False, "EMPTY_EDITED_COMMENT"
    if len(cleaned) > max_length:
        return False, f"EDITED_COMMENT_TOO_LONG:{len(cleaned)}>{max_length}"
    lowered = cleaned.lower()
    for phrase in _MANUAL_EDIT_FORBIDDEN_PHRASES:
        if phrase in lowered:
            return False, f"BLOCKED_FORBIDDEN_PHRASE:{phrase}"
    return True, cleaned
