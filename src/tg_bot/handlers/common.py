"""Обработчики общих команд."""

import re

from aiogram import Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext

from ..config import (
    get_admin_ids,
    get_client_names_for_user,
    add_client_mapping,
    upsert_pending_access_request,
)
from ..admin import update_admin_info, is_admin_request_notification_enabled
from ..keyboards import (
    create_main_menu,
    create_client_menu,
    create_client_select_menu,
    create_request_access_keyboard,
    create_request_actions_keyboard,
)
from ..states import VPNSetup
from ..utils import (
    get_external_ip,
    resolve_client_callback_ref_from_names,
)

router = Router()


def _access_request_display_name(user: types.User) -> str:
    return " ".join([p for p in [user.first_name, user.last_name] if p]).strip() or "—"


async def _send_access_request_to_admins(user: types.User) -> int:
    label = _access_request_display_name(user)
    username_part = f" @{user.username}" if user.username else ""
    suggested = _suggest_client_name(user)
    upsert_pending_access_request(
        user.id,
        display_name=label,
        username=(user.username or "").strip(),
        suggested_name=suggested,
    )
    text = (
        f"Клиент: {label}{username_part}\n"
        f"ID: <code>{user.id}</code>\n\n"
        "Выберите клиента, введите имя клиента или отклоните запрос."
    )
    keyboard = create_request_actions_keyboard(user.id, suggested)
    from ..bot import get_bot

    bot = get_bot()
    sent = 0
    for admin_id in get_admin_ids():
        if not is_admin_request_notification_enabled(admin_id):
            continue
        try:
            await bot.send_message(admin_id, text, reply_markup=keyboard)
            sent += 1
        except Exception:
            pass
    return sent


def _suggest_client_name(user: types.User) -> str:
    """Предложить имя клиента по данным пользователя Telegram (username / first_name / user_id)."""
    name = (user.username or "").strip()
    if name and re.match(r"^[a-zA-Z0-9_-]{1,32}$", name):
        return name
    name = " ".join([p for p in [user.first_name, user.last_name] if p]).strip()
    if name:
        sanitized = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:32]
        if sanitized:
            return sanitized
    return f"user_{user.id}"


def _get_server_ip():
    return get_external_ip()


async def show_client_menu(message: types.Message, user_id: int):
    """Показать меню клиента для пользователей не-администраторов."""
    client_names = get_client_names_for_user(user_id)
    if not client_names:
        await message.answer(
            "У вас ещё нет доступа к боту.\n\n"
            f"Ваш ID: <code>{user_id}</code>\n\n"
            "Нажмите кнопку ниже — администратор получит запрос и сможет "
            "подтвердить или отклонить доступ.",
            reply_markup=create_request_access_keyboard(),
        )
        return
    if len(client_names) > 1:
        await message.answer(
            "У вас несколько клиентов. Выберите нужный:",
            reply_markup=create_client_select_menu(client_names),
        )
        return
    client_name = client_names[0]
    await message.answer(
        f'Ваш клиент: "{client_name}". Выберите протокол:',
        reply_markup=create_client_menu(client_name, user_id),
    )


@router.message(Command("start"))
async def start(message: types.Message, state: FSMContext):
    """Обработка команды /start."""
    update_admin_info(message.from_user)
    admin_ids = get_admin_ids()
    
    if not admin_ids:
        await message.answer(
            "Администраторы еще не настроены.\n"
            "Ваш ID для настройки: "
            f"<code>{message.from_user.id}</code>\n"
            "Добавьте его в переменную <b>ADMIN_ID</b> в .env."
        )
        await state.clear()
        return

    # Неадмин без привязки — показываем кнопку «Запросить доступ»
    if message.from_user.id not in admin_ids:
        client_names = get_client_names_for_user(message.from_user.id)
        if not client_names:
            await message.answer(
                "У вас ещё нет доступа к боту.\n\n"
                f"Ваш ID: <code>{message.from_user.id}</code>\n\n"
                "Нажмите кнопку ниже — администратор получит запрос и сможет "
                "подтвердить или отклонить доступ.",
                reply_markup=create_request_access_keyboard(),
            )
            await state.clear()
            return
        await show_client_menu(message, message.from_user.id)
        await state.clear()
        return
    
    # Админ
    server_ip = _get_server_ip()
    await message.answer("Главное меню:", reply_markup=create_main_menu(server_ip))
    await state.set_state(VPNSetup.choosing_option)


@router.message(Command("id"))
async def show_user_id(message: types.Message):
    """Обработка команды /id."""
    update_admin_info(message.from_user)
    await message.answer(f"Ваш ID: <code>{message.from_user.id}</code>")


@router.message(Command("request"))
async def request_access_command(message: types.Message):
    """Обработка /request — запрос доступа (то же, что кнопка «Запросить доступ»)."""
    update_admin_info(message.from_user)
    admin_ids = get_admin_ids()
    if not admin_ids:
        await message.answer("Администраторы не настроены.")
        return
    if message.from_user.id in admin_ids:
        await message.answer("Вы уже администратор.")
        return
    if get_client_names_for_user(message.from_user.id):
        await message.answer("У вас уже есть доступ. Используйте /start.")
        return
    sent = await _send_access_request_to_admins(message.from_user)
    if sent:
        await message.answer("Запрос отправлен администраторам.")
    else:
        await message.answer(
            "Запрос сохранён. Обработайте его в разделе «Клиенты бота» → «Запросы»."
        )


@router.message(Command("client"))
async def handle_client_mapping_command(message: types.Message, state: FSMContext):
    """Обработка команды /client для привязки клиентов."""
    update_admin_info(message.from_user)
    admin_ids = get_admin_ids()
    
    if message.from_user.id not in admin_ids:
        await message.answer("Доступ запрещен")
        return
    
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Отправьте привязку в формате:\n"
            "<code>telegram_id:имя_клиента (AntiZapret)</code>\n"
            "Например: <code>123456789:vpn-user</code>"
        )
        await state.set_state(VPNSetup.entering_client_mapping)
        return
    
    await process_client_mapping(message, parts[1], state)


@router.message(VPNSetup.entering_client_mapping)
async def handle_client_mapping_state(message: types.Message, state: FSMContext):
    """Обработка ввода привязки клиента (состояние FSM)."""
    update_admin_info(message.from_user)
    admin_ids = get_admin_ids()
    
    if message.from_user.id not in admin_ids:
        await message.answer("Доступ запрещен")
        await state.clear()
        return
    
    from ..config import get_client_mapping
    from ..keyboards import (
        create_clients_menu,
        clients_menu_page_for_telegram_id,
        get_clients_menu_text,
    )

    match_preview = re.match(
        r"^(\d+)\s*:\s*([a-zA-Z0-9_-]{1,32})$", (message.text or "").strip()
    )
    success = await process_client_mapping(message, message.text, state)
    if success:
        telegram_id = match_preview.group(1) if match_preview else ""
        page = clients_menu_page_for_telegram_id(telegram_id, match_preview.group(2)) if match_preview else 1
        client_mapping = get_client_mapping()
        total_users = len(client_mapping)
        total_bindings = sum(len(names) for names in client_mapping.values())
        await message.answer(
            get_clients_menu_text(total_users, page, total_bindings)
            + "\n\nЧтобы удалить привязку — выберите пользователя, затем клиента и подтвердите удаление.",
            reply_markup=create_clients_menu(admin_ids, page),
        )


async def process_client_mapping(message: types.Message, raw_text: str, state: FSMContext):
    """Обработать введённую привязку клиента."""
    payload = raw_text.strip()
    match = re.match(r"^(\d+)\s*:\s*([a-zA-Z0-9_-]{1,32})$", payload)
    if not match:
        await message.answer(
            "❌ Некорректный формат. Используйте:\n"
            "<code>telegram_id:имя_клиента (AntiZapret)</code>"
        )
        return False
    
    telegram_id, client_name = match.groups()
    add_client_mapping(telegram_id, client_name)
    # Уведомляем клиента о привязке
    try:
        from ..bot import get_bot
        bot = get_bot()
        await bot.send_message(
            int(telegram_id),
            f"✅ Вам предоставлен доступ к боту. Ваш клиент: <b>{client_name}</b>. Нажмите /start для входа.",
        )
    except Exception:
        pass
    await message.answer(
        f"✅ Привязка сохранена: <code>{telegram_id}</code> → <b>{client_name}</b>"
    )
    await state.clear()
    return True


@router.callback_query(lambda c: c.data == "request_access")
async def handle_request_access(callback: types.CallbackQuery):
    """При нажатии неавторизованным пользователем «Запросить доступ» — уведомить всех админов."""
    user = callback.from_user
    admin_ids = get_admin_ids()
    if not admin_ids:
        await callback.answer("Администраторы не настроены.", show_alert=True)
        return
    if user.id in admin_ids:
        await callback.answer("Вы уже администратор.", show_alert=True)
        return
    if get_client_names_for_user(user.id):
        await callback.answer("У вас уже есть доступ.", show_alert=True)
        return

    sent = await _send_access_request_to_admins(user)
    if sent:
        await callback.answer("Запрос отправлен администраторам.")
    else:
        await callback.answer(
            "Запрос сохранён. Админ обработает его в «Клиенты бота» → «Запросы».",
            show_alert=True,
        )


@router.callback_query(lambda c: c.data.startswith("pick_client_"))
async def handle_pick_client(callback: types.CallbackQuery):
    """Выбор клиента пользователем при множественных привязках."""
    if callback.from_user.id in get_admin_ids():
        await callback.answer()
        return
    client_ref = callback.data.split("_", 2)[2]
    allowed_clients = get_client_names_for_user(callback.from_user.id)
    client_name = resolve_client_callback_ref_from_names(
        client_ref, allowed_clients
    )
    if not client_name:
        await callback.answer("Доступ запрещен!", show_alert=True)
        return
    await callback.message.edit_text(
        f'Ваш клиент: "{client_name}". Выберите протокол:',
        reply_markup=create_client_menu(client_name, callback.from_user.id),
    )
    await callback.answer()
