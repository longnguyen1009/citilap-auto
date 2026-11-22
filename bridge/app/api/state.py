"""Shared runtime state and seed helpers for Bridge API & Web UI."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.catalog.adapter import CatalogAdapter
from app.config import settings
from app.content.guardrail import seed_default_templates
from app.core.engine import ensure_stop_all_flag_bootstrapped
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    FacebookGroup,
    GroupMode,
    MessengerMode,
)
from app.supervisor import supervisor

catalog_adapter = CatalogAdapter()


def seed_initial_demo_data(session: Session) -> None:
    """
    Seed initial 5 Sale Accounts, sample Groups, and Approved Templates.
    IMP-02: Never auto-escalate privileges on startup. Seed defaults to SHADOW
    (when `default_shadow_mode=True`) or OFF (when `default_shadow_mode=False`).
    """
    seed_default_templates(session)
    initial_group_mode = (
        GroupMode.SHADOW.value if settings.default_shadow_mode else GroupMode.OFF.value
    )

    personas = [
        ("acc_sale_1", "Sale 1 (Sinh viên — Thân thiện)", "sale_1", 101),
        ("acc_sale_2", "Sale 2 (Kỹ thuật — Chuyên sâu)", "sale_2", 102),
        ("acc_sale_3", "Sale 3 (Doanh nhân — Lịch sự)", "sale_3", 103),
        ("acc_sale_4", "Sale 4 (Săn kèo — Nhanh gọn)", "sale_4", 104),
        ("acc_sale_5", "Sale 5 (Chăm sóc — Kỹ lưỡng)", "sale_5", 105),
    ]
    for acc_id, name, p_id, inbox_id in personas:
        if session.get(Account, acc_id) is None:
            session.add(
                Account(
                    id=acc_id,
                    name=name,
                    persona_id=p_id,
                    channel_type=ChannelType.PERSONAL.value,
                    chatwoot_inbox_id=inbox_id,
                    group_mode=initial_group_mode,
                    messenger_mode=MessengerMode.HUMAN_ONLY.value,
                    stop_flag=False,
                    status=AccountStatus.ACTIVE.value,
                )
            )

    if session.get(Account, "acc_fanpage_main") is None:
        session.add(
            Account(
                id="acc_fanpage_main",
                name="CitiLap Fanpage Chính",
                persona_id="sale_3",
                channel_type=ChannelType.FANPAGE.value,
                chatwoot_inbox_id=100,
                group_mode=GroupMode.OFF.value,
                messenger_mode=MessengerMode.HUMAN_ONLY.value,
                stop_flag=False,
                status=AccountStatus.ACTIVE.value,
            )
        )

    sample_groups = [
        ("grp_sv", "fb_grp_1001", "Chợ Laptop Sinh Viên Hà Nội & TP.HCM", "acc_sale_1"),
        ("grp_vp", "fb_grp_1002", "Hội Mua Bán Laptop Văn Phòng & ThinkPad/Latitude", "acc_sale_2"),
        ("grp_gm", "fb_grp_1003", "Cộng Đồng Laptop Đồ Họa & Gaming Cũ Uy Tín", "acc_sale_4"),
    ]
    for g_id, fb_gid, g_name, assigned_acc in sample_groups:
        if session.get(FacebookGroup, g_id) is None:
            session.add(
                FacebookGroup(
                    id=g_id,
                    fb_group_id=fb_gid,
                    name=g_name,
                    allow_comment=True,
                    allow_post=True,
                    assigned_account_id=assigned_acc,
                )
            )

    # Initialize 5 isolated persistent Chrome profile directories on disk (profile_acc_sale_1..5)
    for acc_id, name, p_id, _inbox_id in personas:
        supervisor.ensure_account_profile_initialized(
            account_id=acc_id,
            account_name=name,
            persona_id=p_id,
            group_mode=initial_group_mode,
            messenger_mode=MessengerMode.HUMAN_ONLY.value,
        )

    ensure_stop_all_flag_bootstrapped(session, default_value="TRUE")
    session.commit()
