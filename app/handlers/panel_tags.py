from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

from app.handlers.panel_ui import render
from app.handlers.traffic_ui import page_buttons, source_page_index, source_page_slice
from app.keyboards.panels import action, menu
from app.services.group_reports import GroupReports
from app.services.panel_manager import PanelManager
from app.services.panel_tags import PanelTags


class TagState(StatesGroup):
    name = State()


async def show_tags(
    message: Message, manager: PanelManager, page: int, *, for_cost: bool = False, screen: int | None = None,
) -> None:
    tags = await PanelTags(manager.sessions).list()
    page = source_page_index(page, len(tags))
    shown = tags[source_page_slice(page)]
    rows = []
    title = "مدیریت تگ‌ها"
    if for_cost:
        title = "تگ موردنظر را برای محاسبهٔ پنل‌های ثنایی و ادمین‌های پاسارگارد انتخاب کنید."
        rows.extend([action(tag.name, "cost_tag", tag.id)] for tag in shown)
    elif shown:
        title += "\n\n" + "\n".join(f"• {tag.name}" for tag in shown)
    if not tags:
        title += "\n\nهنوز تگی ثبت نشده است."
    nav = page_buttons(action, "cost_tags" if for_cost else "tags", page, len(tags))
    if nav:
        rows.append(nav)
    if not for_cost:
        rows.append([action("افزودن تگ", "tag_add")])
    rows.append([action("↩️ بازگشت", "cost" if for_cost else "home")])
    await render(message, title, menu(*rows), screen=screen if screen is not None else message.message_id)


async def prompt_for_tag(message: Message, state: FSMContext) -> None:
    screen = await render(
        message, "نام تگ را بفرستید.", menu([action("↩️ مدیریت تگ‌ها", "tags")]), screen=message.message_id,
    )
    await state.set_state(TagState.name)
    await state.set_data({"tag_screen": screen})


def make_tags_router() -> Router:
    router = Router(name="panel-tags")

    @router.message(TagState.name)
    async def tag_name(
        message: Message, state: FSMContext, panel_manager: PanelManager, group_reports: GroupReports,
    ) -> None:
        try:
            tag = await PanelTags(panel_manager.sessions).add(message.text or "")
        except ValueError as exc:
            await message.answer(str(exc))
            return
        screen = (await state.get_data()).get("tag_screen")
        await group_reports.audit(message.from_user.id, f"تگ «{tag.name}» را ساخت")
        await state.clear()
        await show_tags(message, panel_manager, 0, screen=screen)

    return router
