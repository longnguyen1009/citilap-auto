"""Template Library, Renderer & 8-Case Fail-Closed Truth Guardrail (06-ai-and-chat-learning.md §2 & F5)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter, CatalogItem, CatalogStatus
from app.config import settings
from app.core.models import ContentTemplate, utcnow
from app.laptop_advisor import PATTERNS, hardware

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
        "text_template": "Dạ sẵn hàng bạn ơi! Mình gửi ngay mẫu chuẩn cấu hình và giá tốt nhất đang có tại CitiLap cho bạn xem nhé:",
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
        "text_template": "Bạn ưng chiếc này nhắn mình quay video máy thật + đo pin trực tiếp gửi bạn xem ngay nha! Bên mình bảo hành 1 đổi 1 trong 7 ngày và Ship COD đồng kiểm toàn quốc ạ.",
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
        "text_template": "Dạ sẵn hàng anh/chị ơi! Em gửi ngay mẫu đang có tại kho CitiLap đúng nhu cầu mình cần ạ:",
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
        "text_template": "Anh/chị ưng mẫu này nhắn em gửi ngay ảnh thật/video quay cận cảnh + kiểm tra pin thực tế nhé ạ! Shop hỗ trợ xem trực tiếp hoặc Ship COD mở hộp đồng kiểm toàn quốc.",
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


_LEGACY_UPGRADABLE_TEMPLATES: dict[str, set[str]] = {
    "s1_chat_intro_general": {
        "Dạ chào bạn, theo nhu cầu bạn vừa chia sẻ thì bên CitiLap đang sẵn cấu hình rất hợp này ạ:",
    },
    "s1_chat_outro_battery_untested": {
        "Về thời lượng pin chiếc này để mình nhờ kỹ thuật cắm test thực tế trên máy rồi quay video gửi bạn xem trực tiếp luôn nhé. Bạn ở Hà Nội/Bắc Ninh hay nhận ship tỉnh ạ?",
    },
    "s3_chat_intro_general": {
        "Dạ chào anh/chị, em xin gửi cấu hình mẫu laptop đang sẵn hàng tại CitiLap đáp ứng đúng nhu cầu công việc của anh/chị ạ:",
    },
    "s3_chat_outro_battery_untested": {
        "Về thời lượng pin thực tế em xin phép kiểm tra trực tiếp trên máy rồi gửi kết quả cùng video ngoại hình tới anh/chị ngay ạ.",
    },
}


def seed_default_templates(session: Session) -> int:
    """Seed the default approved template library into the database if not present."""
    added = 0
    changed = 0
    from app.hunting.advisor import QUESTIONS

    consult = [
        dict(id=f"hunt_ask_{key}", persona_id="ALL", task_type="comment", slot_type="OUTRO",
             need_tag="battery_untested", text_template=question)
        for key, question in QUESTIONS.items()
    ]
    consult.append(dict(id="hunt_intro", persona_id="ALL", task_type="comment", slot_type="INTRO",
                        need_tag="consultation", text_template="Mình ở CitiLap. Bạn tham khảo cấu hình bên mình đang có nhé."))
    for item in [*DEFAULT_APPROVED_TEMPLATES, *consult]:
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
        elif (
            existing.id in _LEGACY_UPGRADABLE_TEMPLATES
            and existing.text_template in _LEGACY_UPGRADABLE_TEMPLATES[existing.id]
            and existing.text_template != item["text_template"]
        ):
            existing.text_template = item["text_template"]
            changed += 1
    if added > 0 or changed > 0:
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
        warranty_note = (it.warranty_note or "").strip()
        warranty_suffix = f" ({warranty_note})" if warranty_note else ""
        line = (
            f"• {it.model_name} ({it.specs_summary}) — Giá: {format_vnd(it.price_vnd)}"
            f"{warranty_suffix}"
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
            (
                f"- {it.model_name} ({it.specs_summary}): {format_vnd(it.price_vnd)}, {(it.warranty_note or '').strip()}"
                if (it.warranty_note or "").strip()
                else f"- {it.model_name} ({it.specs_summary}): {format_vnd(it.price_vnd)}"
            )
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


_OOS_PRICE_OR_CURRENCY_RE = re.compile(
    r"(?i)\b\d+(?:[.,]\d+)?\s*(?:tr|triệu|trieu|củ|cu|k|nghìn|nghin|ngàn|ngan|vnd|vnđ|đ)\b"
)
_OOS_ACK_EXACT: frozenset[str] = frozenset(
    {
        "vang",
        "vang a",
        "da",
        "da vang",
        "da ok",
        "ok",
        "oke",
        "okela",
        "ok a",
        "ok em",
        "ok shop",
        "oke a",
        "oke shop",
        "cam on",
        "cam on em",
        "cam on shop",
        "thank",
        "thanks",
        "tks",
        "de anh xem",
        "de em xem",
        "de minh xem",
        "uk",
        "um",
    }
)


def _fold_vi_simple(text: str) -> str:
    import unicodedata

    raw = unicodedata.normalize("NFD", str(text or "").lower())
    no_marks = "".join(ch for ch in raw if unicodedata.category(ch) != "Mn")
    no_marks = no_marks.replace("đ", "d")
    no_marks = re.sub(r"[^a-z0-9\s]", " ", no_marks)
    return " ".join(no_marks.split())


def build_out_of_stock_sales_reply(
    customer_text: str,
    *,
    conversation_history: list[str] | None = None,
) -> str:
    """
    Deterministic, Truth-Safe conversational reply when `CON_HANG == 0`:
    never invents models or prices; uses verified `CITILAP_BRAND` store/policy info.
    """
    from app.autosale.brand_policy import CITILAP_BRAND

    folded = _fold_vi_simple(customer_text)
    locs = CITILAP_BRAND.get("locations") or []
    hn = locs[0] if len(locs) > 0 else {}
    bn = locs[1] if len(locs) > 1 else {}
    warranty = CITILAP_BRAND.get("warranty") or {}
    shipping = CITILAP_BRAND.get("shipping") or {}
    hotline_hn = str(CITILAP_BRAND.get("hotline_hn") or "0899.188.186")
    hours = str(CITILAP_BRAND.get("support_hours") or "09:00 – 20:00")

    if not folded or folded in _OOS_ACK_EXACT or (
        len(folded.split()) <= 4
        and any(tok in folded for tok in ("vang", "cam on", "thank", "tks", "ok", "oke", "da a"))
    ):
        return (
            "Dạ vâng ạ! Khi nào anh/chị cần tư vấn cấu hình máy hoặc muốn qua showroom xem máy trực tiếp "
            f"cứ nhắn em nhé ạ. Hotline hỗ trợ nhanh: {hotline_hn}."
        )

    if any(
        kw in folded
        for kw in ("dia chi", "o dau", "showroom", "cua hang", "chi nhanh", "mo cua", "may gio", "den xem")
    ):
        hn_addr = str(hn.get("address") or "Số 23/40 Tạ Quang Bửu, Hai Bà Trưng, Hà Nội")
        bn_addr = str(bn.get("address") or "Số 40 Trần Hưng Đạo, TP. Bắc Ninh")
        return (
            "Dạ showroom CitiLap hiện có:\n"
            f"• Hà Nội: {hn_addr} (SĐT: {hn.get('phone') or hotline_hn})\n"
            f"• Bắc Ninh: {bn_addr} (SĐT: {bn.get('phone') or '0842.044.999'})\n"
            f"Giờ mở cửa: {hours}. Tuy nhiên hiện tại kho máy sẵn bán đang tạm hết / chờ cập nhật lô mới; "
            "anh/chị để lại nhu cầu (văn phòng, lập trình, gaming) để bên em giữ suất báo ngay khi máy về nhé ạ!"
        )

    if any(
        kw in folded
        for kw in ("bao hanh", "doi tra", "ship", "cod", "giao hang", "tra gop", "test may")
    ):
        w_used = str(warranty.get("used_laptop") or "Bảo hành 3 tháng tiêu chuẩn CitiLap (tùy chọn mở rộng 12 tháng)")
        ret_note = str(warranty.get("return_note") or "Lỗi 1 đổi 1 trong 7 ngày đầu tiên")
        cod_note = str(shipping.get("cod_inspection") or "Ship COD toàn quốc được mở hộp đồng kiểm trước khi thanh toán")
        return (
            "Dạ chính sách bên CitiLap luôn minh bạch ạ:\n"
            f"• {w_used}; {ret_note}.\n"
            f"• {cod_note}, và hỗ trợ trả góp (trả trước từ 0%).\n"
            "Hiện tại kho máy sẵn hàng bên em đang tạm hết và chờ cập nhật bảng hàng mới; anh/chị đang tìm dòng máy hay tầm ngân sách nào để bên em note lại báo ngay khi có hàng ạ?"
        )

    if any(
        kw in folded
        for kw in ("chao", "hello", "hi", "alo", "shop oi", "ad oi", "em oi", "tu van")
    ) and not any(
        kw in folded
        for kw in ("gia", "bao nhieu", "may", "laptop", "thinkpad", "dell", "asus", "lenovo", "hp", "con hang")
    ):
        return (
            "Dạ CitiLap chào anh/chị ạ! Hiện tại kho máy sẵn bán bên em đang tạm hết và chuẩn bị cập nhật thêm hàng mới. "
            "Anh/chị đang quan tâm máy dùng cho công việc gì và tầm ngân sách khoảng bao nhiêu để bên em lưu thông tin, có máy về em nhắn báo anh/chị sớm nhất nhé ạ!"
        )

    _ = conversation_history  # reserved for context checks
    return (
        "Dạ hiện tại các mã máy sẵn bán trong kho CitiLap đang tạm hết hoặc đang được cập nhật lô hàng mới, "
        "nên em chưa báo giá chính xác ngay lúc này được ạ. Anh/chị cho em xin nhu cầu sử dụng (văn phòng, đồ họa, gaming...) "
        f"và tầm ngân sách dự kiến để chuyên viên bên em kiểm tra hàng sắp về hoặc liên hệ hotline {hotline_hn} hỗ trợ anh/chị ngay ạ!"
    )


def generate_conversational_out_of_stock_reply(
    *,
    customer_text: str,
    conversation_history: list[str] | None = None,
) -> str:
    """
    Generate a natural CitiLap sales response when `CON_HANG == 0`.
    Optionally uses configured Cloud AI / 9Router in production when enabled, with strict
    zero-price / zero-hallucinated-model validation and deterministic `CITILAP_BRAND` fallback.
    """
    deterministic = build_out_of_stock_sales_reply(
        customer_text,
        conversation_history=conversation_history,
    )
    if settings.offline_test_mode or settings.ai_provider_mode != "direct_9router":
        return deterministic

    try:
        from app.ai.providers import call_cloud_chat_completion
        from app.autosale.brand_policy import CITILAP_BRAND

        locs = CITILAP_BRAND.get("locations") or []
        hn_addr = locs[0].get("address", "") if locs else ""
        bn_addr = locs[1].get("address", "") if len(locs) > 1 else ""
        hist_block = "\n".join((conversation_history or [])[-6:])
        sys_prompt = (
            "Bạn là nhân viên tư vấn bán hàng thân thiện, lịch sự của CitiLap.\n"
            "TÌNH TRẠNG KHO HIỆN TẠI: Kho máy sẵn hàng (`CON_HANG`) hiện tại ĐANG TẠM HẾT (0 máy sẵn bán).\n"
            "QUY TẮC BẮT BUỘC:\n"
            "1. TUYỆT ĐỐI KHÔNG tự bịa tên mã máy cụ thể, cấu hình chi tiết hay bất kỳ con số giá bán nào.\n"
            "2. Nếu khách chào, cảm ơn hoặc xác nhận ('vâng ạ', 'ok', 'cảm ơn'): đáp lại tự nhiên, lễ phép, ngắn gọn.\n"
            "3. Nếu khách hỏi mua máy / hỏi giá / hỏi còn hàng: thành thật báo kho sẵn hàng hiện đang tạm hết hoặc đang chờ cập nhật lô mới, đồng thời hỏi nhu cầu & ngân sách dự kiến để báo ngay khi máy về.\n"
            "4. Thông tin cửa hàng chính xác (chỉ dùng khi khách hỏi): "
            f"Hà Nội: {hn_addr}; Bắc Ninh: {bn_addr}; Giờ mở cửa: {CITILAP_BRAND.get('support_hours')}; "
            f"Hotline: {CITILAP_BRAND.get('hotline_hn')}; Bảo hành 3-6 tháng, 1 đổi 1 trong 7 ngày, Ship COD đồng kiểm.\n"
            "5. Viết tiếng Việt tự nhiên, ngắn gọn 1-3 câu như nhân viên Sale thật, xưng 'em' và gọi 'anh/chị'."
        )
        user_msg = f"Lịch sử chat gần đây:\n{hist_block}\n\nTin nhắn mới của khách: {customer_text.strip()}"
        ok, resp, _meta = call_cloud_chat_completion(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_msg},
            ],
            role="select",
            temperature=0.3,
            max_tokens=220,
        )
        if ok and isinstance(resp, dict):
            choices = resp.get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg_obj = choices[0].get("message") or {}
                cand = str(msg_obj.get("content") or "").strip()
                if cand and len(cand) <= 600:
                    if not _OOS_PRICE_OR_CURRENCY_RE.search(cand):
                        valid_ok, valid_txt = validate_manual_comment_edit(cand, max_length=600)
                        if valid_ok:
                            return valid_txt
    except Exception:
        pass
    return deterministic


def _extract_quoted_laptop_prices_vnd(text: str) -> list[tuple[int, int]]:
    """
    Extract explicit laptop price assertions (>= 1,000,000 VND) from natural AI reply text,
    returning `(amount_vnd, tolerance_vnd)` pairs. Excludes shipping fees (< 1M) & hardware specs.
    """
    out: list[tuple[int, int]] = []
    src = str(text or "")

    # 1. Full VND with thousand separators: e.g. `28.160.000đ`, `28,160,000 vnd`
    for m in re.finditer(r"(?<!\d)(\d{1,3}(?:[.,]\d{3}){2,})\s*(?:vnđ|vnd|đ)(?![A-Za-zÀ-Ỹà-ỹ0-9])", src, re.IGNORECASE):
        digits = re.sub(r"[^\d]", "", m.group(1))
        if digits:
            val = int(digits)
            if val >= 1_000_000:
                out.append((val, 1000))

    # 2. Unformatted VND >= 7 digits with currency unit: e.g. `28160000đ`
    for m in re.finditer(r"(?<![.\d])([1-9]\d{6,8})\s*(?:vnđ|vnd|đ)(?![A-Za-zÀ-Ỹà-ỹ0-9])", src, re.IGNORECASE):
        val = int(m.group(1))
        if val >= 1_000_000:
            out.append((val, 1000))

    # 3. Million shorthand: e.g. `28,16tr`, `28.2 triệu`, `28tr`, `28tr2`
    for m in re.finditer(
        r"(?<!\d)(\d{1,3})(?:[.,](\d{1,3}))?\s*(?:triệu|trieu|tr|củ)(?:\s*(\d{1,2}))?(?![A-Za-zÀ-Ỹà-ỹ0-9])",
        src,
        re.IGNORECASE,
    ):
        major = int(m.group(1))
        dec_raw = m.group(2)
        tail_raw = m.group(3)
        if major <= 0:
            continue
        if dec_raw:
            scale = 10 ** len(dec_raw)
            val = major * 1_000_000 + int(dec_raw) * (1_000_000 // scale)
            tol = 150_000 if len(dec_raw) == 1 else 25_000
            out.append((val, tol))
        elif tail_raw:
            val = major * 1_000_000 + int(tail_raw) * (100_000 if len(tail_raw) == 1 else 10_000)
            out.append((val, 100_000))
        else:
            out.append((major * 1_000_000, 600_000))
    return out


_MONEY = re.compile(
    r"(?<!\d)(?:(\d{1,3}(?:[., ]\d{3})+|\d+)\s*(?:vnđ|vnd|đ|₫)(?!\w)"
    r"|(\d{1,4})(?:[.,](\d{1,3}))?\s*(triệu|trieu|tr|củ|(?<=\d\d\d)k)(\d{1,2})?(?!\w)"
    r"|(?<!\w)(\d{1,3}(?:[., ]\d{3}){2,}|\d{6,})(?!\w))",
    re.I,
)


def _amounts(text: str) -> list[int]:
    amounts = []
    for full, major, decimal, unit, tail, bare in _MONEY.findall(text):
        if full or bare:
            amounts.append(int(re.sub(r"\D", "", full or bare)))
        else:
            scale = 1000 if unit.lower() == "k" else 1_000_000
            amounts.append(int(major) * scale + int((decimal or tail).ljust(3, "0")) * (scale // 1000))
    return amounts


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.,]\d+)?", text.replace(",", ".")))


_STOCK_WORDS = re.compile(
    r"\b(?:(?P<HET_HANG>hết hàng|hết máy|không còn hàng|đã bán hết)"
    r"|(?P<SAP_VE>sắp về|đang về|dự kiến về|chưa có sẵn|chưa về kho)"
    r"|(?P<CON_HANG>còn hàng|có sẵn|sẵn hàng|đang sẵn|còn sẵn|sẵn máy|lấy ngay|giao ngay))\b", re.I,
)
_SALE_LABEL = re.compile(
    r"\b(?:giá(?: bán| máy| hiện tại| ưu đãi)?|bán|chốt giá)\s*(?:(?:là|chỉ|còn)\s*){0,2}[:=]?\s*$", re.I,
)


def latest_customer_money_turn(turns: list[str]) -> str:
    """Only the latest monetary turn after a reset may support a budget reference."""
    for turn in reversed(turns):
        if _amounts(turn):
            return turn
        if re.search(r"\b(?:bo|xoa|quen) (?:muc )?ngan sach\b", _fold_vi_simple(turn)):
            break
    return ""


def check_chat_evidence(
    reply: str, claims: Any, refs: list[str], seen: dict[str, CatalogItem], adapter: CatalogAdapter,
    installments: dict[str, dict[str, Any]], customer: str, old_quote: dict[str, Any],
) -> str | None:
    """Check model-declared spans against the exact rows shown to it. Never select a SKU or edit text."""
    if not isinstance(claims, list) or len(claims) > 24:
        return "BLOCKED_EVIDENCE:claims"
    current = adapter.prepare_snapshot() if refs else None
    if refs and (not current or adapter.is_stale()):
        return "BLOCKED_CATALOG_STALE"
    for code in refs:
        row = current.items_by_sku.get(code) if current else None
        if not row or code not in seen or row.version != seen[code].version:
            return f"BLOCKED_CATALOG_CHANGED:{code}.version"

    cursor = 0
    cited: set[str] = set()
    covered_amounts: list[int] = []
    stock_spans: list[tuple[int, int, str]] = []
    spans: list[tuple[int, int]] = []
    for claim in claims:
        if not isinstance(claim, dict):
            return "BLOCKED_EVIDENCE:claim"
        text = claim.get("text")
        if not isinstance(text, str) or not text.strip() or (start := reply.find(text, cursor)) < 0:
            return "BLOCKED_EVIDENCE:text"
        if _numbers(reply[cursor:start]):
            return "BLOCKED_EVIDENCE:uncovered_number"
        cursor = start + len(text)
        spans.append((start, cursor))
        prices = _amounts(text)
        sale_prices = [int_price for match, int_price in zip(_MONEY.finditer(text), prices)
                       if _SALE_LABEL.search(reply[:start + match.start()])]
        covered_amounts.extend(prices)
        if "kind" in claim:
            kind = claim["kind"]
            if set(claim) != {"kind", "text"}:
                return "BLOCKED_EVIDENCE:kind"
            if sale_prices:
                return "BLOCKED_EVIDENCE:context"
            if hardware({"specs": _MONEY.sub(" ", text)}) and not text.rstrip().endswith("?"):
                return "BLOCKED_EVIDENCE:specs"
            if kind == "non_claim" and not prices:
                continue
            if kind == "customer" and prices and set(prices) <= set(_amounts(customer)):
                continue
            if kind == "historical_quote" and prices == [old_quote.get("price_vnd")]:
                continue
            return "BLOCKED_EVIDENCE:context"

        sku = claim.get("sku")
        if not isinstance(sku, str) or sku not in refs:
            return "BLOCKED_UNKNOWN_SKU"
        item = seen[sku]
        if claim.get("version") != item.version:
            return f"BLOCKED_EVIDENCE:{sku}.version"
        fields = claim.get("fields")
        sources = {"model": item.model_name, "specs": item.specs_summary, "battery": item.battery_test,
                   "warranty": item.warranty_note, "status": item.status,
                   "price_vnd": item.price_vnd, "installment": installments.get(sku)}
        if (not isinstance(fields, list) or not fields or len(fields) > len(sources)
                or any(not isinstance(k, str) or not sources.get(k) for k in fields)):
            return f"BLOCKED_EVIDENCE:{sku}.fields"
        if "status" in fields and claim.get("status") != item.status:
            return f"BLOCKED_EVIDENCE:{sku}.status"
        if "status" in fields:
            stock_spans.append((start, cursor, item.status))
        if sale_prices and ("price_vnd" not in fields or set(sale_prices) != {item.price_vnd}):
            return f"BLOCKED_HALLUCINATED_PRICE:{sku}.price_vnd"
        # A single cited SKU can still be paired with another model in the visible catalog.
        for other in seen.values():
            name = other.model_name.casefold()
            if name and name not in item.model_name.casefold() and re.search(
                r"(?<!\w)" + re.escape(name) + r"(?!\w)", text.casefold()
            ):
                return f"BLOCKED_EVIDENCE:{sku}.model"
        if len(refs) > 1:
            # Two configurations can share the same name and price. Require an unambiguous anchor.
            unique_name = sum(seen[s].model_name.casefold() == item.model_name.casefold() for s in refs) == 1
            anchors = [sku, item.model_name] if unique_name else [sku]
            if not any(re.search(r"(?<!\w)" + re.escape(a) + r"(?!\w)", text, re.I) for a in anchors):
                return f"BLOCKED_EVIDENCE:{sku}.model"
        amounts: set[int] = set()
        numbers: set[str] = set()
        for key in fields:
            if key == "price_vnd":
                if item.status != "CON_HANG" or item.price_vnd not in prices:
                    return f"BLOCKED_HALLUCINATED_PRICE:{sku}.price_vnd"
                amounts.add(item.price_vnd)
            elif key == "installment":
                ref = installments[sku]
                plan = next((p for p in ref["plans"] if p["months"] == claim.get("months")), None)
                if not plan or item.status != "CON_HANG":
                    return f"BLOCKED_EVIDENCE:{sku}.installment"
                numbers.update((str(plan["months"]), str(ref["down_payment_pct"])))
                amounts.update((ref["down_payment_vnd"], plan["monthly_vnd"], plan["total_payable_vnd"]))
            elif key != "model":
                numbers.update(_numbers(str(sources[key])))
        if not set(prices) <= amounts:
            return f"BLOCKED_HALLUCINATED_PRICE:{sku}.price_vnd"
        # Digits in a SKU or a model name are not evidence of a capacity or clock speed.
        detail = _MONEY.sub(" ", text)
        # Match each component, not just a bag of digits shared by RAM, storage and display.
        actual = hardware({"specs": detail})
        expected = hardware({"specs": item.specs_summary if "specs" in fields else "",
                             "model": item.model_name if "model" in fields else ""})
        if any(expected.get(key) != value for key, value in actual.items()):
            return f"BLOCKED_EVIDENCE:{sku}.specs"
        # hardware() omits conflicting values. Ambiguity must not pass as an absent claim.
        if any(key not in actual and re.search(pattern, detail, re.I) for key, pattern in PATTERNS.items()):
            return f"BLOCKED_EVIDENCE:{sku}.specs"
        if not _numbers(detail) <= numbers | _numbers(sku) | (_numbers(item.model_name) if "model" in fields else set()):
            return f"BLOCKED_EVIDENCE:{sku}.specs"
        units = r"(\d+(?:[.,]\d+)?)\s*([gmt]b|[mg]?hz|wh|mah)\b"
        source = " ".join(str(sources[k]) for k in fields if k in ("specs", "battery"))
        verified = set(re.findall(units, source.lower().replace(",", ".")))
        for key in ("ram", "ssd", "hz", "vram"):
            verified.update(re.findall(units, expected.get(key, "").lower()))
        if not set(re.findall(units, detail.lower().replace(",", "."))) <= verified:
            return f"BLOCKED_EVIDENCE:{sku}.specs"
        cited.add(sku)
    if set(refs) != cited or _numbers(reply[cursor:]) or covered_amounts != _amounts(reply):
        return "BLOCKED_EVIDENCE:missing_claim"
    # A claim containing only "512" must not validate the surrounding "RAM 512 GB".
    for pattern in PATTERNS.values():
        for match in re.finditer(pattern, reply, re.I):
            if not any(a <= match.start() and match.end() <= b for a, b in spans):
                return "BLOCKED_EVIDENCE:split_specs"
    for match in _STOCK_WORDS.finditer(reply):
        required = match.lastgroup
        if any(a <= match.start() and match.end() <= b and status == required for a, b, status in stock_spans):
            continue
        if len(refs) == 1 and stock_spans and seen[refs[0]].status == required:
            continue
        return "BLOCKED_EVIDENCE:status"
    return None


def validate_autonomous_chat_reply(
    *,
    reply_text: str,
    referenced_skus: list[str] | Any,
    catalog_adapter: CatalogAdapter,
    customer_context_text: str = "",
    now: Any = None,
    max_length: int = 1500,
) -> GuardrailRenderResult:
    """
    Legacy check for Group proposals. Inbox checks versioned spans with check_chat_evidence.
    - Rejects empty replies or forbidden marketing claims (`validate_manual_comment_edit`).
    - Allows verified `CON_HANG` laptop prices, customer-stated budget amounts from
      `customer_context_text`, exact arithmetic differences (e.g. `28.16tr - 25tr = 3.16tr`),
      and small auxiliary figures (< `min_laptop_threshold`, e.g. installment/deposit amounts).
    - Strictly blocks any unverified/hallucinated laptop selling price (`BLOCKED_HALLUCINATED_PRICE`).
    """
    clean_ok, clean_or_err = validate_manual_comment_edit(reply_text, max_length=max_length)
    if not clean_ok:
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason=clean_or_err,
            referenced_skus=[],
            catalog_snapshot_map={},
        )

    if not isinstance(referenced_skus, list):
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason="BLOCKED_INVALID_REFERENCED_SKUS_TYPE",
            referenced_skus=[],
            catalog_snapshot_map={},
        )

    clean_skus = list(dict.fromkeys(str(s).strip() for s in referenced_skus if str(s).strip()))
    quoted_prices = _extract_quoted_laptop_prices_vnd(clean_or_err)

    context_prices: list[int] = [p for p, _ in _extract_quoted_laptop_prices_vnd(customer_context_text)]
    ctx_budget = extract_verified_customer_budget_vnd(customer_context_text)
    if ctx_budget and ctx_budget >= 1_000_000 and ctx_budget not in context_prices:
        context_prices.append(ctx_budget)

    # A labelled selling price must belong to a referenced item, even if the
    # amount also looks like a customer budget, deposit or arithmetic difference.
    sale_prices = [
        price
        for label in re.finditer(
            r"\b(?:giá(?: bán| máy| ưu đãi| hiện tại| chuẩn)?|bán)\s*(?:chỉ |là |còn )?[:=]?\s*(?=\d)",
            clean_or_err,
            re.IGNORECASE,
        )
        for price in _extract_quoted_laptop_prices_vnd(clean_or_err[label.end():])[:1]
    ]
    if not clean_skus:
        for q_price, tol in quoted_prices:
            if (q_price, tol) in sale_prices or not any(
                abs(q_price - cp) <= max(tol, 150_000) for cp in context_prices
            ):
                return GuardrailRenderResult(
                    passed=False,
                    rendered_text=None,
                    failure_reason=f"BLOCKED_HALLUCINATED_PRICE:no_sku_for_{q_price}",
                    referenced_skus=[],
                    catalog_snapshot_map={},
                )
        return GuardrailRenderResult(
            passed=True,
            rendered_text=clean_or_err,
            failure_reason=None,
            referenced_skus=[],
            catalog_snapshot_map={},
        )

    snap = catalog_adapter.prepare_snapshot(now=now)
    if snap is None or catalog_adapter.is_stale(now=now):
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason="BLOCKED_CATALOG_STALE",
            referenced_skus=clean_skus,
            catalog_snapshot_map={},
        )

    verified_items: list[CatalogItem] = []
    snapshot_map: dict[str, dict[str, Any]] = {}
    for sku in clean_skus:
        item = snap.items_by_sku.get(sku)
        if item is None:
            return GuardrailRenderResult(
                passed=False,
                rendered_text=None,
                failure_reason=f"BLOCKED_UNKNOWN_SKU:{sku}",
                referenced_skus=clean_skus,
                catalog_snapshot_map={},
            )
        if item.status != CatalogStatus.CON_HANG.value:
            return GuardrailRenderResult(
                passed=False,
                rendered_text=None,
                failure_reason=f"BLOCKED_SKU_NOT_CON_HANG:{sku}={item.status}",
                referenced_skus=clean_skus,
                catalog_snapshot_map={},
            )
        verified_items.append(item)
        snapshot_map[item.sku] = item.commercial_fingerprint()

    sellable_all = [
        it for it in snap.items_by_sku.values() if it.status == CatalogStatus.CON_HANG.value
    ]
    min_sellable_price = min((int(it.price_vnd) for it in sellable_all), default=10_000_000)
    min_laptop_threshold = min(5_000_000, int(min_sellable_price * 0.6))

    verified_prices = [int(it.price_vnd) for it in verified_items]
    base_amounts = verified_prices + context_prices
    diff_amounts = [
        abs(a - b)
        for i, a in enumerate(base_amounts)
        for b in base_amounts[i + 1 :]
        if a != b
    ]
    aux_allowed = context_prices + diff_amounts

    for q_price, tol in quoted_prices:
        if any(abs(q_price - vp) <= tol for vp in verified_prices):
            continue
        if (q_price, tol) not in sale_prices and q_price < min_laptop_threshold:
            continue
        if (q_price, tol) not in sale_prices and any(
            abs(q_price - aux) <= max(tol, 150_000) for aux in aux_allowed
        ):
            continue
        return GuardrailRenderResult(
            passed=False,
            rendered_text=None,
            failure_reason=f"BLOCKED_HALLUCINATED_PRICE:{q_price}",
            referenced_skus=clean_skus,
            catalog_snapshot_map=snapshot_map,
        )

    return GuardrailRenderResult(
        passed=True,
        rendered_text=clean_or_err,
        failure_reason=None,
        referenced_skus=[it.sku for it in verified_items],
        catalog_snapshot_map=snapshot_map,
    )
