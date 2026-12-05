import asyncio
import re
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import aiohttp

from config import BOT_TOKEN, TAVILY_API_KEY, TIMEZONE
from database.db import (
    init_db, add_user, add_apartment, get_apartments, get_active_apartment,
    set_active_apartment, delete_apartment, add_reading, get_readings,
    get_tariffs, change_tariff, save_calculation, get_history,
    get_reminder_settings, update_reminder
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
scheduler = AsyncIOScheduler(timezone=TIMEZONE)

SERVICES = {
    "cold": "Холодная вода",
    "hot": "Горячая вода (компонент воды)",
    "hot_heat": "Подогрев горячей воды (тепловая энергия)",
    "electricity": "Электроэнергия",
    "gas": "Газ"
}

SERVICE_UNITS = {
    "cold": "руб./м³",
    "hot": "руб./м³",
    "hot_heat": "руб./Гкал",
    "electricity": "руб./кВт·ч",
    "gas": "руб./м³"
}

TARIFF_PERIOD = "01.10.2026-31.12.2026"



def normalize_city_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold().strip()
    value = re.sub(r"^(г\.?\s*|город\s+)", "", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip(" ,.")


async def validate_russian_city(city: str):
    """Проверяет точное название населённого пункта в России через OpenStreetMap Nominatim."""
    query = (city or "").strip()
    if not query or len(query) > 80:
        return None

    url = "https://nominatim.openstreetmap.org/search"
    params = {
        "q": f"{query}, Россия",
        "format": "jsonv2",
        "addressdetails": 1,
        "limit": 8,
        "countrycodes": "ru",
        "accept-language": "ru",
    }
    headers = {"User-Agent": "UtilityTariffCourseworkBot/1.0 (educational project)"}
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url, params=params) as response:
                if response.status != 200:
                    return None
                results = await response.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None

    wanted = normalize_city_name(query)
    for item in results:
        address = item.get("address") or {}
        if address.get("country_code") != "ru":
            continue
        names = {
            normalize_city_name(item.get("name", "")),
            normalize_city_name(address.get("city", "")),
            normalize_city_name(address.get("town", "")),
            normalize_city_name(address.get("village", "")),
            normalize_city_name(address.get("municipality", "")),
            normalize_city_name(address.get("hamlet", "")),
        }
        names.discard("")
        if wanted not in names:
            continue

        canonical = (
            address.get("city") or address.get("town") or
            address.get("village") or address.get("municipality") or
            item.get("name") or query
        )
        region = (
            address.get("state") or address.get("region") or
            address.get("province") or address.get("county") or
            "Регион не определён"
        )
        return {"city": canonical, "region": region}
    return None


class AddApartment(StatesGroup):
    waiting_name = State()
    waiting_city = State()


class SetTariff(StatesGroup):
    waiting_price = State()


class AddReading(StatesGroup):
    waiting_value = State()


def main_menu():
    kb = InlineKeyboardBuilder()
    buttons = [
        ("Мои квартиры", "apartments"),
        ("Добавить показания", "readings"),
        ("Рассчитать оплату", "calculate"),
        ("История расчётов", "history"),
        ("Тарифы", "tariffs"),
        ("Напоминания", "reminders"),
    ]
    for title, data in buttons:
        kb.button(text=title, callback_data=data)
    kb.adjust(2)
    return kb.as_markup()


def back_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="В главное меню", callback_data="menu")
    return kb.as_markup()


async def show_menu(target, text="Главное меню"):
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=main_menu())
        await target.answer()
    else:
        await target.answer(text, reply_markup=main_menu())


async def active_apartment_or_message(user_id):
    apartment = await get_active_apartment(user_id)
    return apartment


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await add_user(message.from_user.id)
    await message.answer(
        "Бот для расчёта коммунальных платежей.\nВыберите нужный раздел:",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "menu")
async def menu_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_menu(callback)


@dp.callback_query(F.data == "apartments")
async def apartments_menu(callback: CallbackQuery):
    apartments = await get_apartments(callback.from_user.id)
    kb = InlineKeyboardBuilder()
    for apt in apartments:
        mark = "✓ " if apt["is_active"] else ""
        kb.button(text=f"{mark}{apt['name']} | {apt['city']}", callback_data=f"selectapt:{apt['id']}")
    kb.button(text="Добавить квартиру/дом", callback_data="addapt")
    kb.button(text="Удалить квартиру/дом", callback_data="delapt")
    kb.button(text="В главное меню", callback_data="menu")
    kb.adjust(1)
    text = "Ваши объекты:"
    if not apartments:
        text = "Пока нет квартир или домов. Добавьте первый объект."
    await callback.message.edit_text(text, reply_markup=kb.as_markup())
    await callback.answer()


@dp.callback_query(F.data == "addapt")
async def add_apartment_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AddApartment.waiting_name)
    await callback.message.edit_text("Введите название объекта, например: Квартира 25.")
    await callback.answer()


@dp.message(AddApartment.waiting_name)
async def add_apartment_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not name or len(name) > 40:
        await message.answer("Название должно содержать от 1 до 40 символов. Попробуйте ещё раз.")
        return
    await state.update_data(apartment_name=name)
    kb = InlineKeyboardBuilder()
    kb.button(text="Квартира", callback_data="aptkind:Квартира")
    kb.button(text="Дом", callback_data="aptkind:Дом")
    kb.adjust(2)
    await message.answer("Выберите тип объекта:", reply_markup=kb.as_markup())


@dp.callback_query(F.data.startswith("aptkind:"))
async def add_apartment_kind(callback: CallbackQuery, state: FSMContext):
    kind = callback.data.split(":", 1)[1]
    await state.update_data(apartment_kind=kind)
    await state.set_state(AddApartment.waiting_city)
    await callback.message.edit_text(
        "Введите город, в котором находится объект. Например: Краснодар, Казань или Москва."
    )
    await callback.answer()


@dp.message(AddApartment.waiting_city)
async def add_apartment_city(message: Message, state: FSMContext):
    city_input = (message.text or "").strip()
    if not city_input or len(city_input) > 80:
        await message.answer("Введите название города длиной от 1 до 80 символов.")
        return

    await message.answer("Проверяю, существует ли такой город в России...")
    city_info = await validate_russian_city(city_input)
    if not city_info:
        await message.answer(
            "Не удалось найти такой город в России. Проверьте написание и введите название ещё раз. "
            "Поиск тарифов для неизвестного города не выполняется."
        )
        return

    data = await state.get_data()
    apartment_id = await add_apartment(
        message.from_user.id,
        data["apartment_name"],
        data["apartment_kind"],
        city_info["city"]
    )
    await state.clear()
    await message.answer(
        f"Объект \"{data['apartment_name']}\" добавлен и выбран активным.\n"
        f"Город: {city_info['city']}.\n"
        f"Регион: {city_info['region']}.\n\n"
        "Откройте раздел \"Тарифы\" и нажмите \"Найти тарифы в интернете\".",
        reply_markup=main_menu()
    )

@dp.callback_query(F.data.startswith("selectapt:"))
async def select_apartment_callback(callback: CallbackQuery):
    apartment_id = int(callback.data.split(":")[1])
    await set_active_apartment(callback.from_user.id, apartment_id)
    await callback.message.edit_text("Активный объект изменён.", reply_markup=back_menu())
    await callback.answer()


@dp.callback_query(F.data == "delapt")
async def delete_apartment_menu(callback: CallbackQuery):
    apartments = await get_apartments(callback.from_user.id)
    kb = InlineKeyboardBuilder()
    for apt in apartments:
        kb.button(text=f"Удалить: {apt['name']}", callback_data=f"deleteapt:{apt['id']}")
    kb.button(text="Назад", callback_data="apartments")
    kb.adjust(1)
    await callback.message.edit_text("Выберите объект для удаления:", reply_markup=kb.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("deleteapt:"))
async def delete_apartment_callback(callback: CallbackQuery):
    apartment_id = int(callback.data.split(":")[1])
    await delete_apartment(callback.from_user.id, apartment_id)
    await callback.message.edit_text("Объект удалён.", reply_markup=back_menu())
    await callback.answer()


@dp.callback_query(F.data == "readings")
async def readings_menu(callback: CallbackQuery):
    apartment = await active_apartment_or_message(callback.from_user.id)
    if not apartment:
        await callback.message.edit_text("Сначала добавьте квартиру или дом.", reply_markup=back_menu())
        await callback.answer()
        return
    kb = InlineKeyboardBuilder()
    for key, title in SERVICES.items():
        kb.button(text=title, callback_data=f"read:{key}")
    kb.button(text="В главное меню", callback_data="menu")
    kb.adjust(2)
    await callback.message.edit_text(
        f"Объект: {apartment['name']}\nВыберите счётчик:",
        reply_markup=kb.as_markup()
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("read:"))
async def reading_start(callback: CallbackQuery, state: FSMContext):
    service = callback.data.split(":")[1]
    apartment = await get_active_apartment(callback.from_user.id)
    if not apartment:
        await callback.answer("Сначала добавьте объект.", show_alert=True)
        return
    await state.update_data(service=service, apartment_id=apartment["id"])
    await state.set_state(AddReading.waiting_value)
    await callback.message.edit_text(
        f"Введите текущее показание счётчика: {SERVICES[service]}.\n"
        f"Единица измерения: {SERVICE_UNITS[service]}.\n"
        "Используйте точку или запятую для дробной части."
    )
    await callback.answer()


@dp.message(AddReading.waiting_value)
async def reading_value(message: Message, state: FSMContext):
    data = await state.get_data()
    try:
        value = float(message.text.strip().replace(",", "."))
        if value < 0:
            raise ValueError
    except (ValueError, AttributeError):
        await message.answer("Введите неотрицательное число, например 125.5.")
        return

    previous = await get_readings(data["apartment_id"], data["service"], limit=1)
    if previous and value < previous[0]["value"]:
        await message.answer(
            f"Новое показание меньше предыдущего ({previous[0]['value']}). "
            "Проверьте число и отправьте ещё раз."
        )
        return

    await add_reading(data["apartment_id"], data["service"], value)
    await state.clear()
    await message.answer("Показание сохранено.", reply_markup=main_menu())


@dp.callback_query(F.data == "calculate")
async def calculate_callback(callback: CallbackQuery):
    apartment = await get_active_apartment(callback.from_user.id)
    if not apartment:
        await callback.message.edit_text("Сначала добавьте квартиру или дом.", reply_markup=back_menu())
        await callback.answer()
        return

    tariffs = await get_tariffs(apartment["id"])
    total = 0.0
    lines = []
    for service, title in SERVICES.items():
        readings = await get_readings(apartment["id"], service, limit=2)
        if len(readings) < 2:
            lines.append(f"{title}: недостаточно показаний")
            continue
        consumption = readings[0]["value"] - readings[1]["value"]
        price = tariffs.get(service, 0)
        cost = consumption * price
        total += cost
        lines.append(
            f"{title}: {consumption:.3f} × {price:.2f} {SERVICE_UNITS[service]} = {cost:.2f} руб."
        )

    if not any(" = " in line for line in lines):
        text = "Для расчёта нужны минимум два показания по одной или нескольким услугам."
    else:
        await save_calculation(apartment["id"], total)
        text = ("Расчёт по последним двум показаниям. Для горячей воды учитываются отдельно "
                "компонент воды (м³) и компонент тепловой энергии (Гкал):\n\n" + "\n".join(lines))
        text += f"\n\nИтого: {total:.2f} руб."
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


TARIFF_SEARCHES = {
    "cold": {
        "title": "Холодная вода",
        "unit": "руб./м³",
        "query": "тариф питьевая холодная вода население {city} {region} цена руб за кубометр тарифный приказ",
        "unit_pattern": r"(?:руб\.?\s*/\s*(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?)|руб(?:лей|ля)?\s+за\s+(?:1\s*)?(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?))",
    },
    "hot": {
        "title": "Горячая вода, компонент воды",
        "unit": "руб./м³",
        "query": "двухкомпонентный тариф горячая вода компонент холодной воды руб за кубометр {city} {region} тариф",
        "unit_pattern": r"(?:руб\.?\s*/\s*(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?)|руб(?:лей|ля)?\s+за\s+(?:1\s*)?(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?))",
    },
    "hot_heat": {
        "title": "Подогрев горячей воды, тепловая энергия",
        "unit": "руб./Гкал",
        "query": "тариф тепловая энергия для горячего водоснабжения руб за Гкал {city} {region} тарифный приказ",
        "unit_pattern": r"(?:руб\.?\s*/\s*Гкал|руб(?:лей|ля)?\s+за\s+(?:1\s*)?Гкал)",
    },
    "electricity": {
        "title": "Электроэнергия",
        "unit": "руб./кВт·ч",
        "query": "тариф электроэнергия население городские жители руб за кВт ч {city} {region} тарифы",
        "unit_pattern": r"(?:руб\.?\s*/\s*кВт\s*[·*]?\s*ч|руб(?:лей|ля)?\s+за\s+(?:1\s*)?кВт\s*[·*]?\s*ч)",
    },
    "gas": {
        "title": "Газ",
        "unit": "руб./м³",
        "query": "розничная цена природный газ население руб за кубометр {city} {region} тариф",
        "unit_pattern": r"(?:руб\.?\s*/\s*(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?)|руб(?:лей|ля)?\s+за\s+(?:1\s*)?(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?))",
    },
}


def extract_tariff_price(text: str, unit_pattern: str):
    """Извлекает число только если рядом явно указана нужная единица измерения."""
    if not text:
        return None
    text = re.sub(r"\s+", " ", text.replace("\u00a0", " "))
    number = r"(\d{1,3}(?:[ ]\d{3})*(?:[,.]\d{1,4})?|\d+(?:[,.]\d{1,4})?)"
    patterns = [re.compile(number + r"\s*" + unit_pattern, re.IGNORECASE)]
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            raw = match.group(1).replace(" ", "").replace(",", ".")
            try:
                value = float(raw)
            except ValueError:
                continue
            if 0.01 <= value <= 100000:
                return value
    return None


async def search_city_tariffs(city: str, region: str):
    """Ищет каждую коммунальную услугу отдельно и выбирает первый найденный тариф с нужной единицей."""
    if not TAVILY_API_KEY:
        return None, "Не указан TAVILY_API_KEY в файле .env."

    timeout = aiohttp.ClientTimeout(total=70)
    headers = {"Content-Type": "application/json"}
    found = {}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for service, config in TARIFF_SEARCHES.items():
            query = config["query"].format(city=city, region=region)
            payload = {
                "api_key": TAVILY_API_KEY,
                "query": query,
                "search_depth": "advanced",
                "topic": "general",
                "max_results": 6,
                "include_answer": False,
                "include_raw_content": "text",
            }
            try:
                async with session.post("https://api.tavily.com/search", json=payload) as response:
                    if response.status != 200:
                        found[service] = {"price": None, "source": None, "error": f"HTTP {response.status}"}
                        continue
                    data = await response.json()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                found[service] = {"price": None, "source": None, "error": "ошибка поиска"}
                continue

            selected = None
            for item in data.get("results", []):
                content = " ".join([
                    item.get("content") or "",
                    item.get("raw_content") or "",
                ])
                price = extract_tariff_price(content, config["unit_pattern"])
                if price is not None:
                    combined_text = re.sub(r"\s+", " ", content)
                    period_match = re.search(
                        r"(?:с\s+)?(?:0?[1-9]|[12][0-9]|3[01])\s+"
                        r"(?:января|февраля|марта|апреля|мая|июня|июля|августа|"
                        r"сентября|октября|ноября|декабря)\s+20\d{2}"
                        r"(?:\s*(?:года|г\.?)?)?",
                        combined_text,
                        re.IGNORECASE,
                    )
                    selected = {
                        "price": price,
                        "source": item.get("title") or item.get("url") or "Источник не указан",
                        "url": item.get("url"),
                        "snippet": re.sub(r"\s+", " ", item.get("content") or "")[:260],
                        "period": period_match.group(0) if period_match else None,
                    }
                    break
            found[service] = selected or {"price": None, "source": None}
    return found, None


@dp.callback_query(F.data == "tariffsearch")
async def tariff_search_callback(callback: CallbackQuery):
    apartment = await get_active_apartment(callback.from_user.id)
    if not apartment:
        await callback.answer("Сначала добавьте объект.", show_alert=True)
        return

    await callback.answer("Проверяю город и ищу тарифы...")
    city_info = await validate_russian_city(apartment["city"])
    if not city_info:
        await callback.message.answer(
            f"Город \"{apartment['city']}\" не удалось подтвердить. "
            "Измените название объекта или добавьте его заново с правильным городом."
        )
        return

    try:
        data, error = await search_city_tariffs(city_info["city"], city_info["region"])
        if error:
            await callback.message.answer(error)
            return

        from database.db import set_tariff
        lines = [
            f"Найденные тарифы: {city_info['city']}",
            f"Регион: {city_info['region']}",
            "",
            "Бот автоматически выбрал первый найденный тариф с подходящей единицей измерения.",
            "",
        ]
        source_buttons = InlineKeyboardBuilder()
        saved_count = 0
        for service, config in TARIFF_SEARCHES.items():
            item = data.get(service) or {}
            price = item.get("price")
            if price is None:
                lines.append(f"{config['title']}: не удалось надёжно найти цену ({config['unit']})")
                continue

            await set_tariff(apartment["id"], service, price)
            saved_count += 1
            lines.append(f"{config['title']}: {price:.4f} {config['unit']}")
            if item.get("source"):
                lines.append(f"Источник: {item['source']}")
            if item.get("period"):
                lines.append(f"Указанная дата в источнике: {item['period']}")
            if item.get("snippet"):
                lines.append(f"Фрагмент: {item['snippet']}")
            source_url = item.get("url")
            if isinstance(source_url, str) and source_url.startswith("https://"):
                source_buttons.button(text=f"Источник: {config['title'][:22]}", url=source_url)
            lines.append("")

        if saved_count:
            lines.append(f"Сохранено тарифов: {saved_count} из {len(TARIFF_SEARCHES)}.")
        else:
            lines.append("Подходящие цены не найдены. Существующие тарифы не изменены.")
        lines.extend([
            "",
            "Важно: поставщик выбирается автоматически по первому найденному подходящему источнику. "
            "Перед использованием для реальных платежей проверьте период действия и применимость тарифа.",
        ])
        source_buttons.button(text="Посмотреть сохранённые тарифы", callback_data="tariffs")
        source_buttons.button(text="Назад", callback_data="tariffs")
        source_buttons.adjust(1)
        await callback.message.answer("\n".join(lines)[:3900], reply_markup=source_buttons.as_markup())
    except Exception as error:
        await callback.message.answer(
            "Не удалось выполнить поиск тарифов. Проверьте интернет и API-ключ Tavily.\n"
            f"Подробности: {str(error)[:350]}"
        )


@dp.callback_query(F.data == "tariffmanual")
async def tariff_manual_callback(callback: CallbackQuery):
    apartment = await get_active_apartment(callback.from_user.id)
    if not apartment:
        await callback.answer("Сначала добавьте объект.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for service, title in SERVICES.items():
        kb.button(text=title, callback_data=f"tariffset:{service}")
    kb.button(text="Назад к тарифам", callback_data="tariffs")
    kb.adjust(1)
    await callback.message.edit_text(
        f"Выберите услугу, для которой хотите указать точный тариф.\nГород: {apartment['city']}",
        reply_markup=kb.as_markup()
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("tariffset:"))
async def tariff_set_start(callback: CallbackQuery, state: FSMContext):
    service = callback.data.split(":", 1)[1]
    await state.update_data(tariff_service=service)
    await state.set_state(SetTariff.waiting_price)
    await callback.message.edit_text(
        f"Введите тариф для услуги \"{SERVICES[service]}\" в {SERVICE_UNITS[service]}.\n"
        "Например: 15.03. Можно использовать точку или запятую."
    )
    await callback.answer()


@dp.message(SetTariff.waiting_price)
async def tariff_set_value(message: Message, state: FSMContext):
    try:
        price = float((message.text or "").strip().replace(",", "."))
        if price < 0 or price > 1000000:
            raise ValueError
    except ValueError:
        await message.answer("Введите корректное неотрицательное число, например 15.03.")
        return
    data = await state.get_data()
    apartment = await get_active_apartment(message.from_user.id)
    if not apartment:
        await state.clear()
        await message.answer("Активный объект не найден. Добавьте или выберите объект.")
        return
    from database.db import set_tariff
    await set_tariff(apartment["id"], data["tariff_service"], price)
    await state.clear()
    await message.answer(
        f"Тариф сохранён: {SERVICES[data['tariff_service']]} = "
        f"{price:.4f} {SERVICE_UNITS[data['tariff_service']]}",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "tariffs")
async def tariffs_menu(callback: CallbackQuery):
    apartment = await get_active_apartment(callback.from_user.id)
    if not apartment:
        await callback.message.edit_text("Сначала добавьте квартиру или дом.", reply_markup=back_menu())
        await callback.answer()
        return
    tariffs = await get_tariffs(apartment["id"])
    kb = InlineKeyboardBuilder()
    lines = [f"Тарифы объекта: {apartment['name']}\nГород: {apartment['city']}"]

    for service, title in SERVICES.items():
        lines.append(f"{title}: {tariffs.get(service, 0):.2f} {SERVICE_UNITS[service]}")
        kb.button(text=f"{title} -", callback_data=f"tariff:{service}:-")
        kb.button(text=f"{title} +", callback_data=f"tariff:{service}:+")
    kb.button(text="Найти тарифы в интернете", callback_data="tariffsearch")
    kb.button(text="Ввести точные тарифы", callback_data="tariffmanual")
    kb.button(text="В главное меню", callback_data="menu")
    kb.adjust(2)
    await callback.message.edit_text("\n".join(lines), reply_markup=kb.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("tariff:"))
async def tariff_change_callback(callback: CallbackQuery):
    _, service, direction = callback.data.split(":")
    apartment = await get_active_apartment(callback.from_user.id)
    if not apartment:
        await callback.answer("Сначала добавьте объект.", show_alert=True)
        return
    delta = 0.10 if direction == "+" else -0.10
    await change_tariff(apartment["id"], service, delta)
    tariffs = await get_tariffs(apartment["id"])
    kb = InlineKeyboardBuilder()
    lines = [f"Тарифы объекта: {apartment['name']}\nГород: {apartment['city']}"]

    for key, title in SERVICES.items():
        lines.append(f"{title}: {tariffs.get(key, 0):.2f} {SERVICE_UNITS[key]}")
        kb.button(text=f"{title} -", callback_data=f"tariff:{key}:-")
        kb.button(text=f"{title} +", callback_data=f"tariff:{key}:+")
    kb.button(text="Найти тарифы в интернете", callback_data="tariffsearch")
    kb.button(text="Ввести точные тарифы", callback_data="tariffmanual")
    kb.button(text="В главное меню", callback_data="menu")
    kb.adjust(2)
    await callback.message.edit_text("\n".join(lines), reply_markup=kb.as_markup())
    await callback.answer("Тариф обновлён")


@dp.callback_query(F.data == "history")
async def history_callback(callback: CallbackQuery):
    apartment = await get_active_apartment(callback.from_user.id)
    if not apartment:
        await callback.message.edit_text("Сначала добавьте квартиру или дом.", reply_markup=back_menu())
        await callback.answer()
        return
    records = await get_history(apartment["id"])
    if not records:
        text = "История расчётов пока пуста."
    else:
        text = "Последние расчёты:\n\n" + "\n".join(
            f"{row['date']}: {row['total']:.2f} руб." for row in records
        )
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


@dp.callback_query(F.data == "reminders")
async def reminders_callback(callback: CallbackQuery):
    settings = await get_reminder_settings(callback.from_user.id)
    kb = InlineKeyboardBuilder()
    status = "включены" if settings["reminder_enabled"] else "выключены"
    kb.button(text="Включить/выключить", callback_data="reminder:toggle")
    kb.button(text="День: уменьшить", callback_data="reminder:day:-")
    kb.button(text="День: увеличить", callback_data="reminder:day:+")
    kb.button(text="Час: уменьшить", callback_data="reminder:hour:-")
    kb.button(text="Час: увеличить", callback_data="reminder:hour:+")
    kb.button(text="В главное меню", callback_data="menu")
    kb.adjust(1)
    text = (
        f"Напоминания {status}.\n"
        f"День месяца: {settings['reminder_day']}.\n"
        f"Время: {settings['reminder_hour']:02d}:00.\n"
        "По умолчанию: 1-е число каждого месяца, 18:00."
    )
    await callback.message.edit_text(text, reply_markup=kb.as_markup())
    await callback.answer()


@dp.callback_query(F.data.startswith("reminder:"))
async def reminder_change_callback(callback: CallbackQuery):
    _, action, direction = (callback.data.split(":") + [""])[:3]
    settings = await get_reminder_settings(callback.from_user.id)
    if action == "toggle":
        await update_reminder(callback.from_user.id, enabled=0 if settings["reminder_enabled"] else 1)
    elif action == "day":
        value = settings["reminder_day"] + (1 if direction == "+" else -1)
        await update_reminder(callback.from_user.id, day=max(1, min(28, value)))
    elif action == "hour":
        value = settings["reminder_hour"] + (1 if direction == "+" else -1)
        await update_reminder(callback.from_user.id, hour=value % 24)
    await reminders_callback(callback)


async def check_reminders():
    now = datetime.now(ZoneInfo(TIMEZONE))
    if now.minute != 0:
        return
    from database.db import get_users_due_for_reminder, mark_reminder_sent
    users = await get_users_due_for_reminder(now.day, now.hour, now.strftime("%Y-%m"))
    for user_id in users:
        try:
            await bot.send_message(
                user_id,
                "Напоминание: пора передать показания счётчиков и проверить коммунальные платежи."
            )
            await mark_reminder_sent(user_id, now.strftime("%Y-%m"))
        except Exception as error:
            print(f"Не удалось отправить напоминание пользователю {user_id}: {error}")


async def main():
    if not BOT_TOKEN or BOT_TOKEN == "ВСТАВЬ_СЮДА_ТОКЕН":
        raise RuntimeError("Вставьте токен Telegram-бота в файл .env")
    await init_db()
    scheduler.add_job(check_reminders, "cron", minute="*", id="monthly_reminders")
    scheduler.start()
    print("База данных подключена.")
    print("Бот запущен.")
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
