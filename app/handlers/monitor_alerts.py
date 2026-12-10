import asyncio
import logging
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from app.handlers.panel_form import panel_label
from app.handlers.panel_ui import PREVIEW, time_text
from app.services.monitoring import MonitorTransition

logger = logging.getLogger(__name__)


async def send_monitor_alert(
    bot: Bot, authorized_user_ids: frozenset[int], timezone: ZoneInfo, transition: MonitorTransition,
) -> None:
    panel = transition.panel
    panel_type = panel_label(panel.panel_type, panel.panel_version)
    if transition.recovered:
        seconds = max(0, int((transition.checked_at - transition.outage_since).total_seconds()))
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        text = (
            f"🟢 اتصال مجدد برقرار شد\n\nسرور: {panel.name}\nنوع پنل: {panel_type}\n"
            f"مدت زمان قطعی مشاهده‌شده: {hours:02}:{minutes:02}:{seconds:02}"
        )
    else:
        text = (
            f"🔴 هشدار قطع ارتباط\n\nسرور: {panel.name}\nنوع پنل: {panel_type}\n"
            f"زمان قطعی مشاهده‌شده: {time_text(transition.outage_since, timezone)}"
        )

    async def send(user_id: int) -> None:
        try:
            await bot.send_message(user_id, text, link_preview_options=PREVIEW)
        except TelegramAPIError:
            logger.warning("Unable to deliver a panel status alert")

    await asyncio.gather(*(send(user_id) for user_id in authorized_user_ids))
