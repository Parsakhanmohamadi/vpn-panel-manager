import secrets
from dataclasses import dataclass, field
from datetime import datetime

from aiogram import Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message

from app.handlers.panel_ui import answer_callback, render
from app.handlers.traffic_ui import page_buttons, source_page_index, source_page_slice
from app.keyboards.panels import action, menu
from app.panels.base import PanelError
from app.services.group_reports import GroupReports
from app.services.panel_manager import PanelManager
from app.services.panel_tags import PanelTags
from app.services.traffic_service import TrafficService


class AdminTagAction(CallbackData, prefix="atag"):
    command: str
    item: int = 0
    nonce: str


@dataclass
class AdminTagFlow:
    panel_id: int
    screen: int
    admins: dict[int, str]
    base_url: str
    created_at: datetime
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    admin_id: int | None = None

    def button(self, label: str, command: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=label, callback_data=AdminTagAction(command=command, item=item, nonce=self.nonce).pack(),
        )


async def _show(
    message: Message, state: FSMContext, flow: AdminTagFlow, tags: PanelTags, page: int, *, notice: str = "",
) -> None:
    assignments = await tags.admin_tags(flow.panel_id)
    rows = []
    if flow.admin_id is None:
        admins = sorted(flow.admins.items(), key=lambda row: row[1].casefold())
        page = source_page_index(page, len(admins))
        for admin_id, name in admins[source_page_slice(page)]:
            label = assignments[admin_id].name if admin_id in assignments else "بدون تگ"
            rows.append([flow.button(f"{name[:70]} · {label}", "admin", admin_id)])
        nav = page_buttons(flow.button, "page", page, len(admins))
        title = "تگ ادمین‌های پاسارگارد" if admins else "ادمینی برای انتخاب در دسترس نیست."
    else:
        all_tags = await tags.list()
        page = source_page_index(page, len(all_tags))
        assigned = assignments.get(flow.admin_id)
        for tag in all_tags[source_page_slice(page)]:
            mark = "✓ " if assigned is not None and tag.id == assigned.id else ""
            rows.append([flow.button(f"{mark}{tag.name}", "assign", tag.id)])
        nav = page_buttons(flow.button, "page", page, len(all_tags))
        title = f"برای «{flow.admins[flow.admin_id]}» یک تگ انتخاب کن."
        if not all_tags:
            title += "\nبرای ساخت تگ جدید، «مدیریت تگ‌ها» را باز کن."
    if nav:
        rows.append(nav)
    if flow.admin_id is not None:
        rows.extend(([flow.button("بدون تگ", "assign")], [flow.button("↩️ ادمین‌ها", "back")]))
    rows.extend(([action("مدیریت تگ‌ها", "tags")], [action("↩️ جزئیات پنل", "detail", flow.panel_id)]))
    text = f"{title}\n\n{notice}" if notice else title
    flow.screen = await render(message, text, menu(*rows), screen=flow.screen)
    await state.set_data({"admin_tag_flow": flow})


async def start_admin_tags(message: Message, state: FSMContext, manager: PanelManager, panel_id: int) -> None:
    panel, _ = await manager.panel(panel_id)
    if panel.panel_type != "pasarguard":
        return
    try:
        snapshot = await TrafficService(manager).read_admins(panel)
    except PanelError:
        await render(message, "خواندن فهرست ادمین‌ها ممکن نشد.",
                     menu([action("↩️ جزئیات پنل", "detail", panel_id)]), screen=message.message_id)
        return
    flow = AdminTagFlow(
        panel_id, message.message_id, {admin.id: admin.username for admin in snapshot.directory.admins},
        snapshot.panel.base_url, snapshot.panel.created_at,
    )
    await _show(message, state, flow, PanelTags(manager.sessions), 0)


def make_admin_tag_router() -> Router:
    router = Router(name="pasarguard-admin-tags")

    @router.callback_query(AdminTagAction.filter())
    async def tag_action(
        callback: CallbackQuery, callback_data: AdminTagAction, state: FSMContext,
        panel_manager: PanelManager, group_reports: GroupReports,
    ) -> None:
        flow = (await state.get_data()).get("admin_tag_flow")
        if (not isinstance(flow, AdminTagFlow) or flow.nonce != callback_data.nonce
                or callback.message.message_id != flow.screen):
            await callback.answer("این منوی تگ دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        tags = PanelTags(panel_manager.sessions)
        command, item = callback_data.command, callback_data.item
        flow.nonce = secrets.token_hex(5)
        if command == "page":
            await _show(message, state, flow, tags, item)
        elif command == "admin" and item in flow.admins:
            flow.admin_id = item
            await _show(message, state, flow, tags, 0)
        elif command == "back":
            flow.admin_id = None
            await _show(message, state, flow, tags, 0)
        elif command == "assign" and flow.admin_id is not None:
            panel, _ = await panel_manager.panel(flow.panel_id)
            if (panel.panel_type, panel.base_url, panel.created_at) != ("pasarguard", flow.base_url, flow.created_at):
                await state.clear()
                await render(message, "مقصد پنل تغییر کرده است. فهرست ادمین‌ها را دوباره باز کنید.", menu([action("↩️ جزئیات پنل", "detail", panel.id)]))
                return
            try:
                snapshot = await TrafficService(panel_manager).read_admins(panel)
            except PanelError:
                await _show(message, state, flow, tags, 0, notice="خواندن فهرست ادمین‌ها ممکن نشد.")
                return
            admin_id = flow.admin_id
            previous_name = flow.admins[admin_id]
            flow.admins = {admin.id: admin.username for admin in snapshot.directory.admins}
            if flow.admins.get(admin_id) != previous_name:
                flow.admin_id = None
                await _show(message, state, flow, tags, 0, notice="ادمین انتخاب‌شده تغییر کرده یا دیگر قابل مشاهده نیست.")
                return
            try:
                await tags.set_admin_tag(snapshot.panel, admin_id, item or None)
            except ValueError as exc:
                await _show(message, state, flow, tags, 0, notice=str(exc))
                return
            await group_reports.audit(callback.from_user.id, f"تگ ادمین {admin_id} را تغییر داد", panel.id)
            await _show(message, state, flow, tags, 0, notice="تگ ادمین ذخیره شد.")

    return router
