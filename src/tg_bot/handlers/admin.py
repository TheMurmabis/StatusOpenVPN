"""Обработчики колбэков администратора для управления VPN."""

import asyncio
import os
import re
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone

from aiogram import Router, types
from aiogram.types import FSInputFile
from aiogram.fsm.context import FSMContext
from tzlocal import get_localzone

from ..config import (
    get_admin_ids,
    ITEMS_PER_PAGE,
    SETTINGS_PATH,
    add_client_mapping,
    ban_user,
    remove_client_mapping,
    remove_pending_access_request,
)
from ..keyboards import (
    create_main_menu,
    create_backups_menu,
    create_client_list_keyboard,
    create_client_actions_keyboard,
    create_client_block_schedule_keyboard,
    create_block_calendar_keyboard,
    create_block_time_input_keyboard,
    create_block_hour_keyboard,
    create_block_minute_keyboard,
    create_confirmation_keyboard,
    create_back_keyboard,
    create_openvpn_menu,
    create_openvpn_config_menu,
    create_openvpn_create_days_keyboard,
    create_openvpn_renew_clients_keyboard,
    create_openvpn_renew_days_keyboard,
    create_request_actions_keyboard,
    create_request_client_list_keyboard,
    create_wireguard_config_menu,
)
from ..states import VPNSetup
from ..utils import (
    execute_script,
    get_clients,
    get_all_clients_unique,
    cleanup_openvpn_files,
    get_external_ip,
    get_client_callback_ref,
    resolve_client_callback_ref,
)
from ..audit import log_action, notify_admins
from ..client_status_service import (
    get_client_statuses,
    get_client_brief,
    set_client_block,
    get_client_scheduled_block,
    schedule_client_block,
    cancel_client_scheduled_block,
)
from src.ui.services.backup_service import find_vpn_clients_backup_path


router = Router()


def _openvpn_renew_expiry_labels(clients: list[str]) -> dict[str, str]:
    from src.ui.services.openvpn_service import get_openvpn_client_cert_expiry

    labels = {}
    now = datetime.utcnow()
    for client_name in clients:
        expiry_dt, expiry_label = get_openvpn_client_cert_expiry(client_name)
        if expiry_dt is None:
            labels[client_name] = "срок неизвестен"
        elif expiry_dt <= now:
            labels[client_name] = f"истёк {expiry_label}"
        else:
            labels[client_name] = f"до {expiry_label}"
    return labels


def _scheduled_block_label(item: dict | None) -> str:
    if not item:
        return ""
    local_dt = datetime.fromtimestamp(
        item["scheduled_at_timestamp"], tz=timezone.utc
    ).astimezone(get_localzone())
    return local_dt.strftime("%d.%m.%Y %H:%M")


def _client_card(vpn_type: str, client_name: str, list_page: int):
    brief = get_client_brief(vpn_type, client_name)
    status = brief.get("status", {})
    stats = brief.get("stats", {})
    scheduled = get_client_scheduled_block(vpn_type, client_name)
    state_label = {
        "online": "🟢 онлайн",
        "offline": "🔴 оффлайн",
        "blocked": "🔴🚫 заблокирован",
    }.get(status.get("state", "offline"), "🔴 оффлайн")
    schedule_line = ""
    if scheduled:
        action = "Блокировка" if vpn_type == "openvpn" else "Отключение"
        schedule_line = f"\n🕒 {action}: <b>{_scheduled_block_label(scheduled)}</b>"
    text = (
        f"<b>{client_name}</b>\n"
        f"Статус: {state_label}{schedule_line}\n\n"
        f"<b>Краткая статистика:</b>\n"
        f"⬇️ Сегодня: {stats.get('today_received', '—')}\n"
        f"⬆️ Сегодня: {stats.get('today_sent', '—')}\n"
        f"🕒 Активность: {stats.get('last_activity', '—')}"
    )
    keyboard = create_client_actions_keyboard(
        vpn_type=vpn_type,
        client_name=client_name,
        is_blocked=bool(status.get("blocked", False)),
        list_page=list_page,
        has_scheduled_block=bool(scheduled),
    )
    return text, keyboard


def _parse_block_schedule(value: str):
    try:
        local_dt = datetime.strptime(value.strip(), "%d.%m.%Y %H:%M")
    except ValueError:
        return None, "Используйте формат ДД.ММ.ГГГГ ЧЧ:ММ."
    scheduled_at = local_dt.replace(tzinfo=get_localzone()).astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    if scheduled_at <= now + timedelta(seconds=30):
        return None, "Дата блокировки должна быть в будущем."
    if scheduled_at > now + timedelta(days=3650):
        return None, "Дата не может быть позже чем через 10 лет."
    return scheduled_at, ""


def _parse_block_time_for_date(day_value: str, time_value: str):
    try:
        day = datetime.strptime(day_value, "%Y-%m-%d")
    except ValueError:
        return None, "Выбранная дата устарела. Откройте календарь снова."
    return _parse_block_schedule(
        f"{day.strftime('%d.%m.%Y')} {time_value.strip()}"
    )


def _calendar_month_allowed(year: int, month: int) -> bool:
    if not 1 <= month <= 12:
        return False
    today = datetime.now(get_localzone()).date()
    current = today.year * 12 + today.month
    requested = year * 12 + month
    return current <= requested <= current + 120


def _calendar_prompt(client_name: str) -> str:
    return (
        f"<b>{client_name}</b>\n\n"
        "Выберите дату в календаре, затем введите время. "
        "Или сразу отправьте дату и время вручную в формате "
        "<code>ДД.ММ.ГГГГ ЧЧ:ММ</code>."
    )


async def _show_openvpn_renew_clients(
    callback: types.CallbackQuery,
    state: FSMContext,
    page: int = 1,
):
    clients = sorted(await get_clients("openvpn"), key=str.lower)
    if not clients:
        await state.clear()
        await callback.message.edit_text(
            "❌ Нет OpenVPN-клиентов для продления.",
            reply_markup=create_openvpn_menu(),
        )
        return

    total_pages = max(1, (len(clients) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(1, min(page, total_pages))
    await state.clear()
    await callback.message.edit_text(
        "🔄 <b>Продление OpenVPN</b>\n\n"
        "Выберите клиента. В списке указан текущий срок сертификата:",
        reply_markup=create_openvpn_renew_clients_keyboard(
            clients,
            page,
            total_pages,
            _openvpn_renew_expiry_labels(clients),
        ),
    )


async def _renew_openvpn_from_callback(
    callback: types.CallbackQuery,
    state: FSMContext,
    client_name: str,
    days: int,
):
    from src.ui.services.openvpn_service import run_openvpn_renew_client

    await callback.answer("⏳ Продлеваю сертификат…")
    await callback.message.edit_text(
        f"⏳ Продлеваю сертификат <b>{client_name}</b> на {days} дн.…"
    )
    result = await asyncio.to_thread(run_openvpn_renew_client, client_name, days)
    if not result.get("success"):
        await callback.message.edit_text(
            f"❌ {result.get('message', 'Не удалось продлить сертификат.')}",
            reply_markup=create_openvpn_renew_days_keyboard(),
        )
        return

    await state.clear()
    await callback.message.edit_text(
        f"✅ {result['message']}",
        reply_markup=create_openvpn_menu(),
    )
    log_action(
        "bot",
        callback.from_user.id,
        callback.from_user.full_name,
        "client_cert_renew",
        f"{client_name} (openvpn, {days} дн.)",
    )
    await notify_admins(
        callback.from_user.id,
        callback.from_user.full_name,
        f"продлил сертификат <b>{client_name}</b> на {days} дн.",
    )


def _get_server_ip():
    return get_external_ip()


async def _get_bot():
    """Получить экземпляр бота (ленивая инициализация)."""
    from ..bot import get_bot

    return get_bot()


@router.callback_query(lambda c: c.from_user.id in get_admin_ids())
async def handle_callback_query(callback: types.CallbackQuery, state: FSMContext):
    """Обработка колбэк-запросов администратора."""
    data = callback.data
    admin_ids = get_admin_ids()

    try:
        if data == "ovpn_create_cancel":
            await state.clear()
            await callback.message.edit_text(
                "Меню OpenVPN:", reply_markup=create_openvpn_menu()
            )
            await callback.answer()
            return

        if data == "ovpn_create_days_custom":
            state_data = await state.get_data()
            if state_data.get("action") != "1" or not state_data.get("client_name"):
                await callback.answer("Сначала укажите имя клиента.", show_alert=True)
                return
            await state.set_state(VPNSetup.entering_days)
            await callback.message.edit_text(
                f"🆕 <b>{state_data['client_name']}</b>\n\n"
                "Введите срок действия от 1 до 3650 дней:",
                reply_markup=create_openvpn_create_days_keyboard(),
            )
            await callback.answer()
            return

        if data.startswith("ovpn_create_days_"):
            days_raw = data.removeprefix("ovpn_create_days_")
            allowed_days = {30, 90, 180, 365, 3650}
            days = int(days_raw) if days_raw.isdigit() else 0
            state_data = await state.get_data()
            client_name = state_data.get("client_name")
            if (
                state_data.get("action") != "1"
                or not client_name
                or days not in allowed_days
            ):
                await callback.answer("Некорректный запрос.", show_alert=True)
                return

            await callback.answer("⏳ Создаю клиента…")
            await callback.message.edit_text(
                f"⏳ Создаю OpenVPN-клиента <b>{client_name}</b> на {days} дн.…"
            )
            result = await execute_script("1", client_name, str(days))
            if result["returncode"] != 0:
                await callback.message.edit_text(
                    f"❌ Ошибка: {result['stderr']}",
                    reply_markup=create_openvpn_create_days_keyboard(),
                )
                return

            from .vpn import _send_config

            await _send_config(callback.from_user.id, client_name, "1")
            await state.clear()
            await callback.message.edit_text(
                f"✅ OpenVPN-клиент <b>{client_name}</b> создан на {days} дн.!",
                reply_markup=create_openvpn_menu(),
            )
            log_action(
                "bot",
                callback.from_user.id,
                callback.from_user.full_name,
                "client_create",
                f"{client_name} (openvpn, {days} дн.)",
            )
            await notify_admins(
                callback.from_user.id,
                callback.from_user.full_name,
                f"создал клиента <b>{client_name}</b> (openvpn, {days} дн.)",
            )
            return

        if data == "ovpn_renew":
            await _show_openvpn_renew_clients(callback, state)
            await callback.answer()
            return

        if data.startswith("ovpn_renew_page_"):
            page_raw = data.removeprefix("ovpn_renew_page_")
            page = int(page_raw) if page_raw.isdigit() else 1
            await _show_openvpn_renew_clients(callback, state, page)
            await callback.answer()
            return

        if data.startswith("ovpn_renew_client_"):
            client_name = data.removeprefix("ovpn_renew_client_")
            clients = await get_clients("openvpn")
            if client_name not in clients:
                await callback.answer(
                    "OpenVPN-клиент не найден. Обновите список.",
                    show_alert=True,
                )
                return
            labels = _openvpn_renew_expiry_labels([client_name])
            await state.set_state(None)
            await state.update_data(renew_client_name=client_name)
            await callback.message.edit_text(
                f"🔄 <b>{client_name}</b>\n"
                f"Текущий срок: <b>{labels[client_name]}</b>.\n\n"
                "Выберите новый срок действия сертификата:",
                reply_markup=create_openvpn_renew_days_keyboard(),
            )
            await callback.answer()
            return

        if data == "ovpn_renew_days_custom":
            state_data = await state.get_data()
            client_name = state_data.get("renew_client_name")
            if not client_name:
                await callback.answer("Сначала выберите клиента.", show_alert=True)
                return
            await state.set_state(VPNSetup.entering_renew_days)
            await callback.message.edit_text(
                f"🔄 <b>{client_name}</b>\n\n"
                "Введите новый срок действия от 1 до 3650 дней:",
                reply_markup=create_back_keyboard(f"ovpn_renew_client_{client_name}"),
            )
            await callback.answer()
            return

        if data.startswith("ovpn_renew_days_"):
            days_raw = data.removeprefix("ovpn_renew_days_")
            allowed_days = {30, 90, 180, 365, 3650}
            days = int(days_raw) if days_raw.isdigit() else 0
            state_data = await state.get_data()
            client_name = state_data.get("renew_client_name")
            if not client_name or days not in allowed_days:
                await callback.answer("Некорректный запрос.", show_alert=True)
                return
            await _renew_openvpn_from_callback(
                callback,
                state,
                client_name,
                days,
            )
            return

        # Запрос доступа: Заблокировать (req_ban_<uid>)
        if data.startswith("req_ban_"):
            parts = data.split("_", 2)
            uid = parts[2] if len(parts) > 2 else ""
            if uid.isdigit():
                uid_int = int(uid)
                if uid_int == callback.from_user.id:
                    await callback.answer("Нельзя заблокировать себя.", show_alert=True)
                    return
                if uid_int in admin_ids:
                    await callback.answer(
                        "Нельзя заблокировать администратора.", show_alert=True
                    )
                    return
                remove_client_mapping(uid)
                ban_user(uid_int)
                await callback.message.edit_text(
                    f"🚫 Пользователь <code>{uid}</code> заблокирован. "
                    "Бот не будет отвечать ему на сообщения и нажатия."
                )
                log_action(
                    "bot",
                    callback.from_user.id,
                    callback.from_user.full_name,
                    "user_ban",
                    uid,
                )
            await callback.answer()
            return

        # Запрос доступа: Отклонить (req_no_<uid>)
        if data.startswith("req_no_"):
            parts = data.split("_", 2)
            uid = parts[2] if len(parts) > 2 else ""
            if uid.isdigit():
                bot = await _get_bot()
                try:
                    await bot.send_message(
                        int(uid),
                        "❌ Ваш запрос доступа отклонён администратором.",
                    )
                except Exception:
                    pass
                remove_pending_access_request(uid)
                await callback.message.edit_text(
                    f"❌ Запрос от <code>{uid}</code> отклонён."
                )
                log_action(
                    "bot",
                    callback.from_user.id,
                    callback.from_user.full_name,
                    "request_reject",
                    f"{uid}(отклонён)",
                )
            await callback.answer()
            return

        # Запрос доступа: Подтвердить с именем — переходим в FSM ввода имени (req_custom_<uid>)
        if data.startswith("req_custom_"):
            uid = data.split("_", 2)[2]
            if uid.isdigit():
                await state.update_data(request_user_id=int(uid))
                await state.set_state(VPNSetup.entering_request_client_name)
                await callback.message.edit_text(
                    f"Введите имя клиента для ID <code>{uid}</code>:"
                )
            await callback.answer()
            return

        # Запрос доступа: Выбрать клиента из списка (req_pick_<uid>_<suggested>)
        if data.startswith("req_pick_"):
            parts = data.split("_", 3)
            uid = parts[2] if len(parts) > 2 else ""
            suggested = parts[3] if len(parts) > 3 else f"user_{uid}"
            if uid.isdigit():
                clients = await get_all_clients_unique()
                if not clients:
                    await callback.message.edit_text(
                        f"❌ Нет ни одного клиента (OpenVPN/WireGuard). "
                        f"Используйте «Ввести имя» для ID <code>{uid}</code>."
                    )
                    await callback.answer()
                    return
                total_pages = max(
                    1, (len(clients) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
                )
                await callback.message.edit_text(
                    f"📋 Запрос от <code>{uid}</code>. Выберите клиента для привязки:",
                    reply_markup=create_request_client_list_keyboard(
                        uid, clients, 1, total_pages, suggested
                    ),
                )
            await callback.answer()
            return

        # Запрос доступа: пагинация списка клиентов (req_list_<uid>_<page>)
        if data.startswith("req_list_"):
            parts = data.split("_", 3)
            uid = parts[2] if len(parts) > 2 else ""
            try:
                page = int(parts[3]) if len(parts) > 3 else 1
            except ValueError:
                page = 1
            if uid.isdigit():
                clients = await get_all_clients_unique()
                total_pages = max(
                    1, (len(clients) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
                )
                page = max(1, min(page, total_pages))
                suggested = f"user_{uid}"
                await callback.message.edit_text(
                    f"📋 Запрос от <code>{uid}</code>. Выберите клиента для привязки:",
                    reply_markup=create_request_client_list_keyboard(
                        uid, clients, page, total_pages, suggested
                    ),
                )
            await callback.answer()
            return

        # Запрос доступа: привязать выбранного клиента (req_bind_<uid>_<client_name>)
        if data.startswith("req_bind_"):
            parts = data.split("_", 3)
            uid = parts[2] if len(parts) > 2 else ""
            client_name = parts[3] if len(parts) > 3 else ""
            if uid.isdigit() and client_name:
                add_client_mapping(uid, client_name)
                bot = await _get_bot()
                try:
                    await bot.send_message(
                        int(uid),
                        "✅ Ваш запрос доступа одобрен. Нажмите /start для входа.",
                    )
                except Exception:
                    pass
                await callback.message.edit_text(
                    f"✅ Запрос от <code>{uid}</code> одобрен. Привязан к клиенту: <b>{client_name}</b>"
                )
                log_action(
                    "bot",
                    callback.from_user.id,
                    callback.from_user.full_name,
                    "request_approve",
                    f"{uid}→{client_name}",
                )
            await callback.answer()
            return

        # Запрос доступа: назад к кнопкам запроса (req_back_<uid>_<suggested>)
        if data.startswith("req_back_"):
            parts = data.split("_", 3)
            uid = parts[2] if len(parts) > 2 else ""
            suggested = parts[3] if len(parts) > 3 else f"user_{uid}"
            if uid.isdigit():
                from ..keyboards import format_pending_request_admin_text

                text, suggested = format_pending_request_admin_text(uid, suggested)
                await callback.message.edit_text(
                    text,
                    reply_markup=create_request_actions_keyboard(int(uid), suggested),
                )
            await callback.answer()
            return

        if data.startswith("page_"):
            _, action, vpn_type, page = data.split("_", 3)
            page = int(page)
            clients = await get_clients(vpn_type)
            total_pages = (len(clients) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
            statuses = (
                get_client_statuses(vpn_type, clients) if action == "list" else None
            )
            await callback.message.edit_text(
                "Список клиентов:",
                reply_markup=create_client_list_keyboard(
                    clients,
                    page,
                    total_pages,
                    vpn_type,
                    action,
                    statuses,
                ),
            )
            await callback.answer()
            return

        if data.startswith("clist_"):
            _, vpn_type, page, client_ref = data.split("_", 3)
            client_name = await resolve_client_callback_ref(vpn_type, client_ref)
            if not client_name:
                await callback.answer(
                    "Список клиентов изменился. Откройте его снова.", show_alert=True
                )
                return
            await state.clear()
            page_num = int(page)
            text, keyboard = _client_card(vpn_type, client_name, page_num)
            await callback.message.edit_text(text, reply_markup=keyboard)
            await callback.answer()
            return

        if data.startswith("ctg_"):
            _, vpn_type, page, client_ref = data.split("_", 3)
            client_name = await resolve_client_callback_ref(vpn_type, client_ref)
            if not client_name:
                await callback.answer(
                    "Клиент не найден. Обновите список.", show_alert=True
                )
                return
            page_num = int(page)
            await state.clear()
            brief = get_client_brief(vpn_type, client_name)
            status = brief.get("status", {})
            if not status.get("blocked", False):
                scheduled = get_client_scheduled_block(vpn_type, client_name)
                action = "блокировки" if vpn_type == "openvpn" else "отключения"
                current = (
                    f"\nСейчас запланировано: <b>{_scheduled_block_label(scheduled)}</b>."
                    if scheduled
                    else ""
                )
                await callback.message.edit_text(
                    f"<b>{client_name}</b>\n\nВыберите время {action}.{current}",
                    reply_markup=create_client_block_schedule_keyboard(
                        vpn_type, client_name, page_num, bool(scheduled)
                    ),
                )
                await callback.answer()
                return

            ok, message = set_client_block(vpn_type, client_name, False)
            if not ok:
                await callback.answer(f"❌ {message}", show_alert=True)
                return
            log_action(
                "bot",
                callback.from_user.id,
                callback.from_user.full_name,
                "user_unban",
                f"{client_name} ({vpn_type})",
            )
            text, keyboard = _client_card(vpn_type, client_name, page_num)
            await callback.message.edit_text(text, reply_markup=keyboard)
            await callback.answer(message)
            return

        if data.startswith("bcal_"):
            state_data = await state.get_data()
            vpn_type = state_data.get("block_vpn_type")
            client_name = state_data.get("block_client_name")
            page_num = int(state_data.get("block_list_page") or 1)
            if vpn_type not in {"openvpn", "wireguard"} or not client_name:
                await callback.answer(
                    "Календарь устарел. Откройте выбор времени снова.",
                    show_alert=True,
                )
                return

            if data == "bcal_noop":
                await callback.answer()
                return

            if data == "bcal_back":
                await state.clear()
                scheduled = get_client_scheduled_block(vpn_type, client_name)
                action = "блокировки" if vpn_type == "openvpn" else "отключения"
                await callback.message.edit_text(
                    f"<b>{client_name}</b>\n\nВыберите время {action}.",
                    reply_markup=create_client_block_schedule_keyboard(
                        vpn_type, client_name, page_num, bool(scheduled)
                    ),
                )
                await callback.answer()
                return

            today = datetime.now(get_localzone()).date()
            if data == "bcal_manual":
                await state.update_data(block_selected_date=None)
                await state.set_state(VPNSetup.entering_block_schedule)
                await callback.message.edit_text(
                    f"<b>{client_name}</b>\n\n"
                    "Введите дату и время по часовому поясу сервера: "
                    "<code>ДД.ММ.ГГГГ ЧЧ:ММ</code>.",
                    reply_markup=create_block_time_input_keyboard(
                        today.year, today.month
                    ),
                )
                await callback.answer()
                return

            if data.startswith("bcal_nav_"):
                parts = data.split("_")
                if len(parts) != 4:
                    await callback.answer("Некорректный месяц.", show_alert=True)
                    return
                try:
                    year, month = int(parts[2]), int(parts[3])
                except ValueError:
                    await callback.answer("Некорректный месяц.", show_alert=True)
                    return
                if not _calendar_month_allowed(year, month):
                    await callback.answer(
                        "Можно выбрать дату в пределах ближайших 10 лет.",
                        show_alert=True,
                    )
                    return
                await state.update_data(block_selected_date=None)
                await state.set_state(VPNSetup.entering_block_schedule)
                await callback.message.edit_text(
                    _calendar_prompt(client_name),
                    reply_markup=create_block_calendar_keyboard(
                        year, month, today
                    ),
                )
                await callback.answer()
                return

            if data.startswith("bcal_day_"):
                parts = data.split("_")
                if len(parts) != 5:
                    await callback.answer("Некорректная дата.", show_alert=True)
                    return
                try:
                    year, month, day_number = map(int, parts[2:5])
                    selected = datetime(year, month, day_number).date()
                except ValueError:
                    await callback.answer("Некорректная дата.", show_alert=True)
                    return
                if selected < today or selected > today + timedelta(days=3650):
                    await callback.answer(
                        "Эта дата недоступна.", show_alert=True
                    )
                    return
                await state.update_data(block_selected_date=selected.isoformat())
                await state.set_state(VPNSetup.entering_block_schedule)
                await callback.message.edit_text(
                    f"<b>{client_name}</b>\n\n"
                    f"Выбрана дата: <b>{selected.strftime('%d.%m.%Y')}</b>.\n"
                    "Выберите час или введите точное время вручную "
                    "в формате <code>ЧЧ:ММ</code>.",
                    reply_markup=create_block_hour_keyboard(year, month),
                )
                await callback.answer()
                return

            await callback.answer("Некорректное действие.", show_alert=True)
            return

        if data.startswith("btime_"):
            state_data = await state.get_data()
            vpn_type = state_data.get("block_vpn_type")
            client_name = state_data.get("block_client_name")
            selected_date = state_data.get("block_selected_date")
            page_num = int(state_data.get("block_list_page") or 1)
            if (
                vpn_type not in {"openvpn", "wireguard"}
                or not client_name
                or not selected_date
            ):
                await callback.answer(
                    "Выбор времени устарел. Выберите дату снова.",
                    show_alert=True,
                )
                return
            try:
                selected_day = datetime.strptime(
                    selected_date, "%Y-%m-%d"
                )
            except ValueError:
                await callback.answer(
                    "Некорректная дата. Выберите её снова.",
                    show_alert=True,
                )
                return
            year, month = selected_day.year, selected_day.month

            if data == "btime_manual":
                await state.set_state(VPNSetup.entering_block_schedule)
                await callback.message.edit_text(
                    f"<b>{client_name}</b>\n\n"
                    f"Выбрана дата: <b>{selected_day.strftime('%d.%m.%Y')}</b>.\n"
                    "Введите точное время: <code>ЧЧ:ММ</code>.",
                    reply_markup=create_block_time_input_keyboard(year, month),
                )
                await callback.answer()
                return

            if data.startswith("btime_hours_"):
                parts = data.split("_")
                if len(parts) != 4:
                    await callback.answer("Некорректный запрос.", show_alert=True)
                    return
                await callback.message.edit_text(
                    f"<b>{client_name}</b>\n\n"
                    f"Дата: <b>{selected_day.strftime('%d.%m.%Y')}</b>. "
                    "Выберите час:",
                    reply_markup=create_block_hour_keyboard(year, month),
                )
                await callback.answer()
                return

            if data.startswith("btime_hour_"):
                try:
                    hour = int(data.removeprefix("btime_hour_"))
                except ValueError:
                    hour = -1
                if not 0 <= hour <= 23:
                    await callback.answer("Некорректный час.", show_alert=True)
                    return
                await callback.message.edit_text(
                    f"<b>{client_name}</b>\n\n"
                    f"Дата: <b>{selected_day.strftime('%d.%m.%Y')}</b>. "
                    f"Час: <b>{hour:02d}</b>. Выберите минуты:",
                    reply_markup=create_block_minute_keyboard(
                        hour, year, month
                    ),
                )
                await callback.answer()
                return

            if data.startswith("btime_minute_"):
                parts = data.split("_")
                if len(parts) != 4:
                    await callback.answer("Некорректное время.", show_alert=True)
                    return
                try:
                    hour, minute = int(parts[2]), int(parts[3])
                except ValueError:
                    hour, minute = -1, -1
                if not 0 <= hour <= 23 or minute not in {0, 15, 30, 45}:
                    await callback.answer("Некорректное время.", show_alert=True)
                    return
                scheduled_at, error = _parse_block_time_for_date(
                    selected_date, f"{hour:02d}:{minute:02d}"
                )
                if error:
                    await callback.answer(f"❌ {error}", show_alert=True)
                    return
                ok, result_message = schedule_client_block(
                    vpn_type,
                    client_name,
                    scheduled_at,
                    str(callback.from_user.id),
                )
                if not ok:
                    await callback.answer(
                        f"❌ {result_message}", show_alert=True
                    )
                    return
                log_action(
                    "bot",
                    callback.from_user.id,
                    callback.from_user.full_name,
                    "user_ban_scheduled",
                    f"{client_name} ({vpn_type}): {scheduled_at.isoformat()}",
                )
                await state.clear()
                text, keyboard = _client_card(vpn_type, client_name, page_num)
                await callback.message.edit_text(
                    f"✅ {result_message}\n\n{text}",
                    reply_markup=keyboard,
                )
                await callback.answer()
                return

            await callback.answer("Некорректное действие.", show_alert=True)
            return

        if data.startswith("cblk_"):
            parts = data.split("_", 4)
            if len(parts) != 5 or parts[2] not in {"openvpn", "wireguard"}:
                await callback.answer("Некорректный запрос.", show_alert=True)
                return
            _, action, vpn_type, page, client_ref = parts
            client_name = await resolve_client_callback_ref(vpn_type, client_ref)
            if not client_name:
                await callback.answer(
                    "Клиент не найден. Обновите список.", show_alert=True
                )
                return
            page_num = int(page)
            if action not in {"now", "1h", "24h", "at", "cancel"}:
                await callback.answer("Некорректное действие.", show_alert=True)
                return

            if action == "at":
                await state.update_data(
                    block_vpn_type=vpn_type,
                    block_client_name=client_name,
                    block_list_page=page_num,
                    block_selected_date=None,
                )
                await state.set_state(VPNSetup.entering_block_schedule)
                today = datetime.now(get_localzone()).date()
                await callback.message.edit_text(
                    _calendar_prompt(client_name),
                    reply_markup=create_block_calendar_keyboard(
                        today.year,
                        today.month,
                        today,
                    ),
                )
                await callback.answer()
                return

            await state.clear()
            if action == "cancel":
                cancelled = cancel_client_scheduled_block(vpn_type, client_name)
                if cancelled:
                    log_action(
                        "bot",
                        callback.from_user.id,
                        callback.from_user.full_name,
                        "user_ban_schedule_cancelled",
                        f"{client_name} ({vpn_type})",
                    )
                text, keyboard = _client_card(vpn_type, client_name, page_num)
                await callback.message.edit_text(text, reply_markup=keyboard)
                await callback.answer(
                    "Отложенная блокировка отменена."
                    if cancelled
                    else "Расписание уже отсутствует."
                )
                return

            if action == "now":
                ok, message = set_client_block(vpn_type, client_name, True)
                scheduled_at = None
            else:
                hours = 1 if action == "1h" else 24
                scheduled_at = datetime.now(timezone.utc) + timedelta(hours=hours)
                ok, message = schedule_client_block(
                    vpn_type,
                    client_name,
                    scheduled_at,
                    str(callback.from_user.id),
                )
            if not ok:
                await callback.answer(f"❌ {message}", show_alert=True)
                return
            log_action(
                "bot",
                callback.from_user.id,
                callback.from_user.full_name,
                "user_ban" if scheduled_at is None else "user_ban_scheduled",
                f"{client_name} ({vpn_type})"
                + (
                    ""
                    if scheduled_at is None
                    else f": {scheduled_at.isoformat()}"
                ),
            )
            text, keyboard = _client_card(vpn_type, client_name, page_num)
            await callback.message.edit_text(text, reply_markup=keyboard)
            await callback.answer(message)
            return

        if data.startswith("ccfg_"):
            _, vpn_type, page, client_ref = data.split("_", 3)
            client_name = await resolve_client_callback_ref(vpn_type, client_ref)
            if not client_name:
                await callback.answer(
                    "Клиент не найден. Обновите список.", show_alert=True
                )
                return
            page_num = int(page)
            await state.update_data(
                client_name=client_name,
                vpn_type=vpn_type,
                selected_list_page=page_num,
            )
            if vpn_type == "openvpn":
                await callback.message.edit_text(
                    "Выберите тип конфигурации OpenVPN:",
                    reply_markup=create_openvpn_config_menu(
                        client_name,
                        back_callback=f"clist_{vpn_type}_{page_num}_{get_client_callback_ref(client_name)}",
                    ),
                )
            else:
                await callback.message.edit_text(
                    "Выберите тип конфигурации WireGuard:",
                    reply_markup=create_wireguard_config_menu(
                        client_name,
                        back_callback=f"clist_{vpn_type}_{page_num}_{get_client_callback_ref(client_name)}",
                    ),
                )
            await state.set_state(VPNSetup.choosing_config_type)
            await callback.answer()
            return

        if data.startswith("delete_"):
            _, vpn_type, client_ref = data.split("_", 2)
            client_name = await resolve_client_callback_ref(vpn_type, client_ref)
            if not client_name:
                await callback.answer(
                    "Клиент не найден. Обновите список.", show_alert=True
                )
                return
            await callback.message.edit_text(
                f"❓ Удалить клиента {client_name} ({vpn_type})?",
                reply_markup=create_confirmation_keyboard(client_name, vpn_type),
            )
            await callback.answer()
            return

        if data in ["2", "5"]:
            vpn_type = "openvpn" if data == "2" else "wireguard"
            clients = await get_clients(vpn_type)

            if not clients:
                await callback.message.edit_text("❌ Нет клиентов для удаления")
                return

            total_pages = (len(clients) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
            await callback.message.edit_text(
                "Выберите клиента для удаления:",
                reply_markup=create_client_list_keyboard(
                    clients, 1, total_pages, vpn_type, "delete"
                ),
            )
            await state.set_state(VPNSetup.list_for_delete)
            await callback.answer()
            return

        if data.startswith("confirm_"):
            _, vpn_type, client_ref = data.split("_", 2)
            client_name = await resolve_client_callback_ref(vpn_type, client_ref)
            if not client_name:
                await callback.answer(
                    "Клиент уже удалён или список изменился.", show_alert=True
                )
                await state.clear()
                return
            option = "2" if vpn_type == "openvpn" else "5"

            try:
                result = await execute_script(option, client_name)

                if vpn_type == "openvpn" and result["returncode"] == 0:
                    deleted_files = await cleanup_openvpn_files(client_name)
                    if deleted_files:
                        result["additional_deleted"] = deleted_files

                if result["returncode"] == 0:
                    cancel_client_scheduled_block(vpn_type, client_name)
                    msg = f"✅ Клиент {client_name} удален!"
                    if vpn_type == "openvpn" and result.get("additional_deleted"):
                        msg += f"\nДополнительно удалено файлов: {len(result['additional_deleted'])}"

                    await callback.message.edit_text(msg)
                    server_ip = _get_server_ip()
                    await callback.message.answer(
                        "Главное меню:", reply_markup=create_main_menu(server_ip)
                    )
                    log_action(
                        "bot",
                        callback.from_user.id,
                        callback.from_user.full_name,
                        "client_delete",
                        f"{client_name} ({vpn_type})",
                    )
                    await notify_admins(
                        callback.from_user.id,
                        callback.from_user.full_name,
                        f"удалил клиента <b>{client_name}</b> ({vpn_type})",
                    )
                else:
                    await callback.message.edit_text(f"❌ Ошибка: {result['stderr']}")

            except Exception as e:
                print(f"Ошибка при удалении клиента: {e}")

            finally:
                await callback.answer()
                await state.clear()
            return

        if data == "cancel_delete":
            server_ip = _get_server_ip()
            await callback.message.edit_text(
                "❌ Удаление отменено", reply_markup=create_main_menu(server_ip)
            )
            await callback.answer()
            return

        if data in ["3", "6"]:
            vpn_type = "openvpn" if data == "3" else "wireguard"
            clients = await get_clients(vpn_type)
            total_pages = (len(clients) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
            statuses = get_client_statuses(vpn_type, clients)
            await callback.message.edit_text(
                "Список клиентов:",
                reply_markup=create_client_list_keyboard(
                    clients,
                    1,
                    total_pages,
                    vpn_type,
                    "list",
                    statuses,
                ),
            )
            await callback.answer()
            return

        if data in ["1", "4"]:
            await state.update_data(action=data)
            await callback.message.edit_text("Введите имя нового клиента:")
            await state.set_state(VPNSetup.entering_client_name)
            await callback.answer()
            return

        if data == "7":
            await callback.message.edit_text("⏳ Идет пересоздание файлов...")
            result = await execute_script("7")
            if result["returncode"] == 0:
                await callback.message.edit_text("✅ Файлы успешно пересозданы!")
                server_ip = _get_server_ip()
                await callback.message.answer(
                    "Главное меню:", reply_markup=create_main_menu(server_ip)
                )
                log_action(
                    "bot",
                    callback.from_user.id,
                    callback.from_user.full_name,
                    "files_recreate",
                    "",
                )
                await notify_admins(
                    callback.from_user.id,
                    callback.from_user.full_name,
                    "пересоздал файлы клиентов",
                )
            else:
                await callback.message.edit_text(f"❌ Ошибка: {result['stderr']}")
            await callback.answer()
            return

        if data in ["8", "backup_vpn"]:
            await callback.message.edit_text("⏳ Создаю бэкап...")
            result = await execute_script("8")

            if result["returncode"] == 0:
                if await _send_backup(callback.from_user.id):
                    await callback.message.delete()
                    server_ip = _get_server_ip()
                    await callback.message.answer(
                        "Главное меню:", reply_markup=create_main_menu(server_ip)
                    )
                else:
                    await callback.message.edit_text("❌ Не удалось отправить бэкап")
            else:
                await callback.message.edit_text(
                    f"❌ Ошибка при создании бэкапа: {result['stderr']}"
                )

            await callback.answer()
            return

        if data == "backup_statusopenvpn":
            if await _send_statusopenvpn_backup(callback.from_user.id):
                await callback.answer("Бэкап отправлен")
            else:
                await callback.answer("Бэкап StatusOpenVPN не найден", show_alert=True)
            return

        if data == "backup_settings":
            if await _send_settings_backup(callback.from_user.id):
                await callback.answer("settings.json отправлен")
            else:
                await callback.answer("settings.json не найден", show_alert=True)
            return

    except Exception as e:
        print(f"Error: {e}")
        await callback.answer("⚠️ Произошла ошибка!")


@router.message(VPNSetup.entering_block_schedule)
async def handle_block_schedule_input(message: types.Message, state: FSMContext):
    if message.from_user.id not in get_admin_ids():
        await state.clear()
        return

    data = await state.get_data()
    vpn_type = data.get("block_vpn_type")
    client_name = data.get("block_client_name")
    page_num = int(data.get("block_list_page") or 1)
    if vpn_type not in {"openvpn", "wireguard"} or not client_name:
        await state.clear()
        await message.answer("❌ Не удалось определить клиента.")
        return

    selected_date = data.get("block_selected_date")
    if selected_date:
        scheduled_at, error = _parse_block_time_for_date(
            selected_date, message.text or ""
        )
        expected_format = "<code>ЧЧ:ММ</code>"
    else:
        scheduled_at, error = _parse_block_schedule(message.text or "")
        expected_format = "<code>ДД.ММ.ГГГГ ЧЧ:ММ</code>"
    if error:
        await message.answer(
            f"❌ {error}\n\n"
            f"Введите значение в формате {expected_format}."
        )
        return

    ok, result_message = schedule_client_block(
        vpn_type,
        client_name,
        scheduled_at,
        str(message.from_user.id),
    )
    if not ok:
        await message.answer(f"❌ {result_message}")
        return

    log_action(
        "bot",
        message.from_user.id,
        message.from_user.full_name,
        "user_ban_scheduled",
        f"{client_name} ({vpn_type}): {scheduled_at.isoformat()}",
    )
    await state.clear()
    text, keyboard = _client_card(vpn_type, client_name, page_num)
    await message.answer(
        f"✅ {result_message}\n\n{text}",
        reply_markup=keyboard,
    )


@router.message(VPNSetup.entering_request_client_name)
async def handle_request_client_name_input(message: types.Message, state: FSMContext):
    """Обработка ввода имени клиента при одобрении запроса доступа."""
    if message.from_user.id not in get_admin_ids():
        await state.clear()
        return
    payload = (message.text or "").strip()
    match = re.match(r"^([a-zA-Z0-9_-]{1,32})$", payload)
    if not match:
        await message.answer(
            "❌ Некорректное имя. Используйте только латиницу, цифры, _ и - (до 32 символов)."
        )
        return
    client_name = match.group(1)
    data = await state.get_data()
    uid = data.get("request_user_id")
    await state.clear()
    if not uid:
        await message.answer(
            "Сессия истекла. Попросите пользователя отправить запрос снова."
        )
        return
    uid_str = str(uid)
    add_client_mapping(uid_str, client_name)
    bot = await _get_bot()
    try:
        await bot.send_message(
            uid,
            "✅ Ваш запрос доступа одобрен. Нажмите /start для входа.",
        )
    except Exception:
        pass
    server_ip = _get_server_ip()
    await message.answer(
        f"✅ Запрос от <code>{uid_str}</code> одобрен. Имя клиента: <b>{client_name}</b>",
        reply_markup=create_main_menu(server_ip),
    )
    log_action(
        "bot",
        message.from_user.id,
        message.from_user.full_name,
        "request_approve",
        f"{uid}→{client_name}",
    )


async def _send_backup(chat_id: int) -> bool:
    """Отправить файл бэкапа пользователю."""
    bot = await _get_bot()
    backup_path = find_vpn_clients_backup_path()
    if not backup_path:
        return False

    try:
        await bot.send_document(
            chat_id=chat_id,
            document=FSInputFile(backup_path),
            caption="📦 Бэкап клиентов",
        )
        return True
    except Exception as e:
        print(f"Ошибка отправки бэкапа ({backup_path}): {e}")
        return False


async def _send_settings_backup(chat_id: int) -> bool:
    if not os.path.isfile(SETTINGS_PATH):
        return False

    bot = await _get_bot()
    try:
        await bot.send_document(
            chat_id=chat_id,
            document=FSInputFile(SETTINGS_PATH, filename="settings.json"),
            caption="⚙️ settings.json",
        )
        return True
    except Exception as e:
        print(f"Ошибка отправки settings.json ({SETTINGS_PATH}): {e}")
        return False


async def _send_statusopenvpn_backup(chat_id: int) -> bool:
    sources = _get_statusopenvpn_backup_sources()
    if not sources:
        return False

    bot = await _get_bot()
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = os.path.join(tmpdir, "StatusOpenVPN-backup.tar.gz")
            with tarfile.open(archive_path, "w:gz") as archive:
                for source_path, archive_name in sources:
                    archive.add(source_path, arcname=archive_name)
            await bot.send_document(
                chat_id=chat_id,
                document=FSInputFile(
                    archive_path,
                    filename="StatusOpenVPN-backup.tar.gz",
                ),
                caption="📊 Бэкап StatusOpenVPN",
            )
        return True
    except Exception as e:
        print(f"Ошибка отправки бэкапа StatusOpenVPN: {e}")
        return False


def _get_statusopenvpn_backup_sources() -> list[tuple[str, str]]:
    base_dir = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    candidates = [
        os.path.join(base_dir, "databases"),
        base_dir,
        "/root/StatusOpenVPN-backup",
    ]
    sources: list[tuple[str, str]] = []
    seen = set()

    for candidate in candidates:
        if os.path.isdir(candidate):
            for root, _, files in os.walk(candidate):
                for name in files:
                    path = os.path.join(root, name)
                    if candidate.endswith(os.path.join("src", "databases")):
                        archive_name = os.path.join(
                            "src",
                            "databases",
                            os.path.relpath(path, candidate),
                        )
                    elif candidate.endswith("src"):
                        if not name.endswith(".db"):
                            continue
                        archive_name = os.path.join(
                            "src", os.path.relpath(path, candidate)
                        )
                    else:
                        archive_name = os.path.join(
                            os.path.basename(candidate),
                            os.path.relpath(path, candidate),
                        )
                    real_path = os.path.realpath(path)
                    if real_path not in seen:
                        seen.add(real_path)
                        sources.append((path, archive_name))
        elif os.path.isfile(candidate):
            real_path = os.path.realpath(candidate)
            if real_path not in seen:
                seen.add(real_path)
                sources.append((candidate, os.path.basename(candidate)))

    return sources
