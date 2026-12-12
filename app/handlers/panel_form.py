import secrets
from dataclasses import dataclass, field

from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from pydantic import SecretStr

from app.database.repositories.panels import PanelCredentials, TARIFF_NAMES
from app.handlers.panel_ui import answer_callback, delete_secret_message, render
from app.keyboards.panels import FormAction, action, menu
from app.panels.base import PanelHealth
from app.panels.factory import sanaei_major
from app.panels.urls import validate_panel_base_url
from app.services.group_reports import GroupReports
from app.services.panel_tags import PanelTags
from app.services.panel_manager import (
    PANEL_KINDS, STATUS_TEXT, Connection, ConnectionCheck, EditSnapshot, PanelChanged, PanelInput, PanelManager,
)
from app.services.pricing import parse_tariff_price

_FIELDS = {
    "kind": "نوع و نسخه",
    "base_url": "آدرس کامل پنل",
    "username": "نام کاربری پنل",
    "password": "رمز پنل",
    "name": "نام دلخواه سرور",
    **{f"price{i}": name for i, name in enumerate(TARIFF_NAMES, start=1)},
    "tag": "تگ سرور",
}
_STEPS = tuple(_FIELDS)
_PRICES = ("price1", "price2", "price3")
_TAGS_PER_PAGE = 8
_MANUAL = "manual_code"
_OTP = "code"


class PanelFormState(StatesGroup):
    active = State()


@dataclass
class PanelForm:
    screen: int
    original: EditSnapshot | None = None
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    values: dict = field(default_factory=dict)
    step: str = "kind"
    sequential: bool = True
    check: ConnectionCheck | None = None
    manual_id: int | None = None
    tags: tuple[tuple[int, str], ...] = ()
    tag_page: int = 0

    @classmethod
    def from_edit(cls, screen: int, original: EditSnapshot) -> "PanelForm":
        data = original.data
        connection = data.connection
        values = {
            "kind": (connection.panel_type, connection.panel_version),
            "base_url": connection.base_url,
            "username": connection.credentials.username,
            "password": connection.credentials.password,
            "name": data.name,
            "tag": data.tag_id,
            **dict(zip(_PRICES, data.tariffs, strict=True)),
        }
        return cls(screen, original=original, values=values, step="fields", sequential=False)

    @property
    def has_panel_tag(self) -> bool:
        return self.values.get("kind", ("sanaei",))[0] == "sanaei"

    def draft(self) -> PanelInput:
        return PanelInput(
            self.values["name"],
            Connection(
                *self.values["kind"], self.values["base_url"],
                PanelCredentials(self.values["username"], self.values["password"]),
            ),
            tuple(self.values[key] for key in _PRICES),
            self.values.get("tag") if self.has_panel_tag else None,
        )

    def button(self, text: str, command: str, value: str = "") -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=FormAction(nonce=self.nonce, action=command, value=value).pack()
        )

    def parent(self):
        if self.original is not None:
            return action("✖️ لغو", "detail", self.original.panel.id)
        if self.manual_id is not None:
            return action("✖️ لغو", "detail", self.manual_id)
        return action("✖️ لغو", "home")


def panel_label(panel_type: str, version: str) -> str:
    if panel_type == "pasarguard":
        return PANEL_KINDS["pg"][2]
    major = sanaei_major(version) if panel_type == "sanaei" else None
    if major in {"2", "3"}:
        return PANEL_KINDS[f"s{major}"][2]
    return f"{panel_type} {version}"


def parse_value(step: str, text: str) -> object:
    if step in _PRICES:
        return parse_tariff_price(text)
    if step == "base_url":
        try:
            if len(text.strip()) > 1800:
                raise ValueError
            return validate_panel_base_url(text.strip())
        except ValueError:
            raise ValueError("آدرس کامل HTTP یا HTTPS پنل را بدون اطلاعات ورود وارد کنید.") from None
    if step == "password":
        if not text.strip():
            raise ValueError("رمز پنل نمی‌تواند خالی باشد.")
        return SecretStr(text)
    if step == "username":
        if not text.strip():
            raise ValueError("نام کاربری پنل نمی‌تواند خالی باشد.")
        return SecretStr(text.strip())
    if not text.strip() or len(text.strip()) > 80 or "\n" in text:
        raise ValueError("نام سرور باید در یک خط و حداکثر ۸۰ نویسه باشد.")
    return text.strip()


async def _show(message: Message, state: FSMContext, form: PanelForm, text: str, *rows) -> None:
    form.screen = await render(message, text, menu(*rows), screen=form.screen)
    await state.set_state(PanelFormState.active)
    await state.set_data({"panel_form": form})


async def show_step(message: Message, state: FSMContext, form: PanelForm, *, notice: str = "") -> None:
    back = form.button("↩️ بازگشت", "back")
    rows = []
    step = form.step
    if step == "kind":
        text = "نوع پنل را انتخاب کنید. برای ثنایی، شمارهٔ اصلی نسخه را انتخاب کنید."
        rows = [[form.button(label, "kind", key)] for key, (_, _, label) in PANEL_KINDS.items()]
    elif step == "fields":
        text = "فیلد موردنظر را انتخاب کنید."
        rows = [[form.button(label, "field", key)] for key, label in _FIELDS.items() if key != "tag" or form.has_panel_tag]
        rows.append([form.button("بررسی و ادامه", "review")])
    elif step == "tag":
        text = "یک تگ برای این سرور انتخاب کنید (اختیاری)."
        start = form.tag_page * _TAGS_PER_PAGE
        for tag_id, label in form.tags[start:start + _TAGS_PER_PAGE]:
            mark = "✓ " if form.values.get("tag") == tag_id else ""
            rows.append([form.button(mark + label, "tag", str(tag_id))])
        nav = []
        if form.tag_page:
            nav.append(form.button("◀️ قبلی", "tag_page", str(form.tag_page - 1)))
        if start + _TAGS_PER_PAGE < len(form.tags):
            nav.append(form.button("بعدی ▶️", "tag_page", str(form.tag_page + 1)))
        if nav:
            rows.append(nav)
        rows.append([form.button("بدون تگ", "tag", "0")])
    elif step in {_OTP, _MANUAL}:
        text = "کد شش‌رقمی فعلی ورود دومرحله‌ای پنل را ارسال کنید."
    else:
        text = f"{_FIELDS[step]} را وارد کنید."
        if step in _PRICES:
            text += "\nقیمت به تومان است. صفر یا رد کردن، این تعرفه را غیرفعال می‌کند."
            rows.append([form.button("رد کردن", "skip", step)])
    if step != _MANUAL and not (form.sequential and step == "kind"):
        rows.append([back, form.parent()])
    else:
        rows.append([form.parent()])
    await _show(message, state, form, f"{notice}\n\n{text}" if notice else text, *rows)


async def _review(
    message: Message, state: FSMContext, form: PanelForm, manager: PanelManager, *, code: SecretStr | None = None
) -> None:
    missing = next((name for name in _STEPS if name != "tag" and name not in form.values), None)
    if missing is not None:
        form.step = missing
        await show_step(message, state, form, notice="اطلاعات هنوز کامل نیست.")
        return
    draft = form.draft()
    changed = form.original is None or form.original.data.connection != draft.connection
    if changed:
        form.screen = await render(message, "در حال بررسی اتصال پنل…", screen=form.screen)
        check = await manager.check(
            draft.connection, sources=form.original.sources if form.original else frozenset(), code=code
        )
        form.check = check
        if check.needs_2fa:
            form.step = _OTP
            await show_step(message, state, form, notice=check.error or "")
            return
        if check.status is not PanelHealth.ONLINE:
            form.step = "failed"
            await _show(
                message, state, form, f"{STATUS_TEXT[check.status]}\n{check.error or ''}",
                [form.button("اصلاح اطلاعات", "fields"), form.button("تست دوباره", "review")], [form.parent()],
            )
            return
    else:
        form.check = None

    form.step = "confirm"
    tag = await PanelTags(manager.sessions).get(draft.tag_id) if draft.tag_id is not None else None
    text = (
        f"خلاصهٔ پنل\n\nنام سرور: {draft.name}\n"
        f"نوع پنل: {panel_label(draft.connection.panel_type, draft.connection.panel_version)}\n"
        f"آدرس: {draft.connection.base_url}\n"
        + (f"تگ: {tag.name if tag else 'بدون تگ'}\n" if form.has_panel_tag else "")
        + "\n".join(f"{name}: {price:,} تومان" if price else f"{name}: غیرفعال"
                    for name, price in zip(TARIFF_NAMES, draft.tariffs, strict=True))
    )
    if changed:
        text += "\n\n🟢 اتصال تأیید شد."
        if form.original and form.original.sources - form.check.valid_sources:
            discarded = len(form.original.sources - form.check.valid_sources)
            text += f"\n{discarded} منبع پیش‌فرض به‌دلیل ناسازگاری یا در دسترس نبودن حذف می‌شود."
    await _show(
        message, state, form, text,
        [form.button("✅ تأیید و ذخیره", "save"), form.button("✏️ اصلاح اطلاعات", "fields")],
        [form.parent()],
    )


async def _advance(message: Message, state: FSMContext, form: PanelForm, manager: PanelManager) -> None:
    form.check = None
    if form.sequential:
        index = _STEPS.index(form.step)
        if index + 1 == len(_STEPS):
            await _review(message, state, form, manager)
            return
        form.step = _STEPS[index + 1]
        if form.step == "tag":
            if not form.has_panel_tag:
                await _review(message, state, form, manager)
                return
            await _load_tags(form, manager)
            if not form.tags:
                await _review(message, state, form, manager)
                return
    else:
        form.step = "fields"
    await show_step(message, state, form)


async def _load_tags(form: PanelForm, manager: PanelManager) -> None:
    form.tags = tuple((tag.id, tag.name) for tag in await PanelTags(manager.sessions).list())
    form.tag_page = 0


async def start_manual_code(message: Message, state: FSMContext, panel_id: int, check: ConnectionCheck) -> None:
    form = PanelForm(message.message_id, step=_MANUAL, manual_id=panel_id, check=check)
    await show_step(message, state, form)


def make_form_router() -> Router:
    router = Router(name="panel-form")

    @router.callback_query(FormAction.filter())
    async def form_callback(
        callback: CallbackQuery, callback_data: FormAction, state: FSMContext, panel_manager: PanelManager,
        group_reports: GroupReports,
    ) -> None:
        form = (await state.get_data()).get("panel_form")
        if not isinstance(form, PanelForm) or callback_data.nonce != form.nonce:
            await callback.answer("این فرم دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        if message.message_id != form.screen:
            return
        command, value = callback_data.action, callback_data.value
        if command == "save" and form.step == "confirm":
            try:
                draft = form.draft()
                panel_id = await panel_manager.save(draft, form.check, original=form.original)
            except PanelChanged:
                await state.clear()
                await render(message, "تنظیمات پنل تغییر کرده است. دوباره از فهرست انتخاب کنید.",
                             menu([action("↩️ مدیریت پنل‌ها", "list")]), screen=form.screen)
                return
            operation = "پنل را افزود"
            if form.original is not None:
                before = form.original.data
                fields = [label for label, field in (
                    ("نام", "name"), ("تنظیمات اتصال", "connection"), ("تعرفه‌ها", "tariffs"), ("تگ", "tag_id"),
                ) if getattr(before, field) != getattr(draft, field)]
                operation = "پنل را ویرایش کرد" + (f" ({'، '.join(fields)})" if fields else "")
            await group_reports.audit(callback.from_user.id, operation, panel_id)
            await state.clear()
            await render(message, "✅ پنل ذخیره شد.", menu([action("📋 جزئیات پنل", "detail", panel_id)],
                                                          [action("↩️ مدیریت پنل‌ها", "list")]), screen=form.screen)
        elif command == "kind" and form.step == "kind" and value in PANEL_KINDS:
            form.values["kind"] = PANEL_KINDS[value][:2]
            await _advance(message, state, form, panel_manager)
        elif command == "skip" and form.step == value and value in _PRICES:
            form.values[value] = 0
            await _advance(message, state, form, panel_manager)
        elif command == "fields" and form.step in {"confirm", "failed"}:
            form.step, form.sequential = "fields", False
            await show_step(message, state, form)
        elif command == "field" and form.step == "fields" and value in _FIELDS and (value != "tag" or form.has_panel_tag):
            form.step = value
            if value == "tag":
                await _load_tags(form, panel_manager)
            await show_step(message, state, form)
        elif command == "tag" and form.step == "tag":
            available = {str(tag_id): tag_id for tag_id, _ in form.tags}
            if value == "0" or value in available:
                form.values["tag"] = available.get(value)
                await _advance(message, state, form, panel_manager)
        elif command == "tag_page" and form.step == "tag" and value.isascii() and value.isdecimal():
            form.tag_page = min(int(value), max(0, (len(form.tags) - 1) // _TAGS_PER_PAGE))
            await show_step(message, state, form)
        elif command == "review" and form.step in {"fields", "failed"}:
            await _review(message, state, form, panel_manager)
        elif command == "back":
            if form.step == "fields":
                item = form.original.panel.id if form.original else 0
                await state.clear()
                await render(message, "عملیات لغو شد.", menu([action("↩️ بازگشت", "detail" if item else "home", item)]),
                             screen=form.screen)
                return
            if form.sequential and form.step in _STEPS[1:]:
                form.step = _STEPS[_STEPS.index(form.step) - 1]
            else:
                form.step, form.sequential = "fields", False
            await show_step(message, state, form)

    @router.message(PanelFormState.active)
    async def form_message(message: Message, state: FSMContext, panel_manager: PanelManager) -> None:
        form = (await state.get_data()).get("panel_form")
        if not isinstance(form, PanelForm):
            return
        step = form.step
        if step in {"username", "password", _OTP, _MANUAL}:
            await delete_secret_message(message)
        if step == "tag" or step not in {*_STEPS[1:], _OTP, _MANUAL}:
            return
        if message.text is None:
            await show_step(message, state, form, notice="لطفاً مقدار را به صورت متن ارسال کنید.")
            return
        if step in {_OTP, _MANUAL}:
            code = message.text.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
            if len(code) != 6 or not code.isascii() or not code.isdecimal():
                await show_step(message, state, form, notice="کد باید شش رقم داشته باشد.")
                return
            if step == _OTP:
                await _review(message, state, form, panel_manager, code=SecretStr(code))
                return
            assert form.manual_id is not None and form.check is not None
            try:
                result = await panel_manager.check_saved(
                    form.manual_id, code=SecretStr(code), expected_connection=form.check.connection
                )
            except PanelChanged:
                await state.clear()
                await render(message, "پنل تغییر کرده است. تست اتصال را دوباره از جزئیات آغاز کنید.",
                             menu([action("↩️ مدیریت پنل‌ها", "list")]), screen=form.screen)
                return
            await state.clear()
            await render(message, f"{STATUS_TEXT[result.status]}\n{result.error or ''}",
                         menu([action("↩️ جزئیات پنل", "detail", form.manual_id)]), screen=form.screen)
            return
        try:
            form.values[step] = parse_value(step, message.text)
        except ValueError as exc:
            await show_step(message, state, form, notice=str(exc))
            return
        await _advance(message, state, form, panel_manager)

    return router
