import asyncio
import re
import unicodedata
from urllib.parse import urlparse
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

if not BOT_TOKEN:
    raise RuntimeError("Укажите BOT_TOKEN в локальном файле .env перед запуском бота.")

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

READING_UNITS = {
    "cold": "м³",
    "hot": "м³",
    "hot_heat": "Гкал",
    "electricity": "кВт·ч",
    "gas": "м³",
}

TARIFF_UNITS = {
    "cold": "руб./м³",
    "hot": "руб./м³",
    "hot_heat": "руб./Гкал",
    "electricity": "руб./кВт·ч",
    "gas": "руб./м³",
}

# Найденные значения хранятся до решения пользователя и не меняют базу автоматически.
PENDING_TARIFFS = {}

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
        f"Единица измерения: {READING_UNITS[service]}.\n"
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
    calculated_count = 0
    skipped_count = 0
    lines = []
    missing_tariffs = []

    for service, title in SERVICES.items():
        readings = await get_readings(apartment["id"], service, limit=2)
        if len(readings) < 2:
            lines.append(f"{title}: недостаточно показаний")
            skipped_count += 1
            continue

        consumption = readings[0]["value"] - readings[1]["value"]
        price = float(tariffs.get(service, 0) or 0)
        if price <= 0:
            lines.append(f"{title}: расход {consumption:.3f} {READING_UNITS[service]}, тариф не задан")
            missing_tariffs.append(title)
            skipped_count += 1
            continue

        cost = consumption * price
        total += cost
        calculated_count += 1
        lines.append(
            f"{title}: {consumption:.3f} {READING_UNITS[service]} × "
            f"{price:.2f} {TARIFF_UNITS[service]} = {cost:.2f} руб."
        )

    if calculated_count == 0:
        text = "Пока нечего рассчитывать: проверьте наличие двух показаний и задайте тарифы для услуг.\n\n"
        text += "\n".join(lines)
        if missing_tariffs:
            text += "\n\nНулевые тарифы не используются в расчёте. Откройте раздел \"Тарифы\" и введите цену."
    else:
        await save_calculation(apartment["id"], total)
        text = "Расчёт по последним двум показаниям.\n\n" + "\n".join(lines)
        if skipped_count:
            text += f"\n\nИтого: {total:.2f} руб. (частичный расчёт)"
            text += "\nНе все услуги включены: для части услуг не хватает показаний или тарифа."
        else:
            text += f"\n\nИтого: {total:.2f} руб."
        if missing_tariffs:
            text += "\n\nНе заданы тарифы: " + ", ".join(missing_tariffs) + ". Введите их в разделе \"Тарифы\"."

    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


TARIFF_SEARCHES = {
    "cold": {
        "title": "Холодная вода", "unit": "руб./м³",
        "query": "тариф на холодное водоснабжение питьевая вода для населения {city} {region} 2026 официальный приказ регулируемый тариф руб за кубометр поставщик",
        "unit_pattern": r"(?:руб\.?\s*/\s*(?:м\s*[³3]|куб\.?\s*м)|руб(?:лей|ля)?\s+за\s+(?:1\s*)?(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?))",
        "include": ("холодн", "питьев", "водоснабж"),
        "exclude": ("горяч", "отоплен", "гкал", "теплов", "электроэнерг", "газоснабж", "бутилирован", "доставка воды", "розничная продажа", "интернет-магазин", "магазин воды", "питьевая вода в бутылках", "скважинная вода", "оптовая цена"),
    },
    "hot": {
        "title": "Горячая вода (компонент воды)", "unit": "руб./м³",
        "query": "официальный тариф горячая вода компонент теплоноситель население {city} {region} 2026 приказ руб куб м",
        "unit_pattern": r"(?:руб\.?\s*/\s*(?:м\s*[³3]|куб\.?\s*м)|руб(?:лей|ля)?\s+за\s+(?:1\s*)?(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?))",
        "include": ("горяч", "компонент на холодную воду", "теплоносител"),
        "exclude": ("холодная вода", "отоплен", "электроэнерг", "газоснабж"),
    },
    "hot_heat": {
        "title": "Подогрев горячей воды (тепловая энергия)", "unit": "руб./Гкал",
        "query": "официальный тариф тепловая энергия нагрев горячей воды население {city} {region} 2026 приказ руб Гкал",
        "unit_pattern": r"(?:руб\.?\s*/\s*Гкал|руб(?:лей|ля)?\s+за\s+(?:1\s*)?Гкал)",
        "include": ("горяч", "нагрев", "теплов", "гкал"),
        "exclude": ("электроэнерг", "газоснабж", "холодная вода"),
    },
    "electricity": {
        "title": "Электроэнергия", "unit": "руб./кВт·ч",
        "query": "тарифы электроэнергия население Краснодар Краснодарский край 2026 одноставочный тариф цена руб кВтч дневной ночной тариф приказ департамент тарифов",
        "unit_pattern": r"(?:руб\.?\s*/\s*кВт\s*[·⋅*]?\s*ч|руб\.?\s*/?\s*кВтч|руб(?:лей|ля)?\s+за\s+(?:1\s*)?кВт\s*[·⋅*]?\s*ч|руб(?:лей|ля)?\s+за\s+киловатт[- ]?час|руб\.?\s*\(?(?:кВт\s*[·⋅*]?\s*ч|кВтч)\)?)",
        "include": ("электроэнерг", "электрическ", "электроснабж", "киловатт"),
        "exclude": ("газ", "водоснабж", "водоотвед", "гкал", "отоплен"),
    },
    "gas": {
        "title": "Газ", "unit": "руб./м³",
        "query": "официальная розничная цена природный газ население {city} {region} 2026 приказ руб кубометр",
        "unit_pattern": r"(?:руб\.?\s*/\s*(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?)|руб(?:лей|ля)?\s+за\s+(?:1\s*)?(?:м\s*[³3]|куб\.?\s*м|кубометр(?:а|ов)?))",
        "include": ("газ", "газоснабж", "природн"),
        "exclude": ("горяч", "холодная вода", "водоснабж", "электроэнерг", "гкал", "отоплен"),
    },
}


def extract_tariff_price(text: str, unit_pattern: str, service: str = ""):
    """Извлекает цену только из локального фрагмента, где рядом есть нужная услуга и единица."""
    if not text:
        return None
    text = re.sub(r"\s+", " ", text.replace("\u00a0", " "))
    number = r"(\d{1,3}(?:[ ]\d{3})*(?:[,.]\d{1,4})?|\d+(?:[,.]\d{1,4})?)"
    pattern = re.compile(number + r"\s*" + unit_pattern, re.IGNORECASE)

    service_terms = {
        "cold": ("холодное водоснабжение", "холодная вода", "тариф на питьевую воду", "питьевая вода для населения"),
        "hot": ("горячая вода", "компонент на холодную воду", "компонент холодной воды", "теплоноситель"),
        "hot_heat": ("тепловая энергия", "нагрев горячей воды", "горячее водоснабжение"),
        "electricity": ("электроэнергия", "электрическая энергия", "электроснабжение"),
        "gas": ("природный газ", "розничная цена газа", "газоснабжение населения"),
    }
    forbidden_terms = {
        "cold": ("горячая вода", "тепловая энергия", "отопление", "гкал"),
        "hot": ("отопление", "тепловая энергия", "гкал"),
        "hot_heat": ("холодное водоснабжение", "электроэнергия", "газоснабжение"),
        "electricity": ("газоснабжение", "водоснабжение", "гкал"),
        "gas": ("водоснабжение", "электроэнергия", "гкал"),
    }

    for match in pattern.finditer(text):
        # Проверяем контекст непосредственно вокруг цены, а не всю страницу целиком.
        context = text[max(0, match.start() - 180):min(len(text), match.end() + 180)].casefold()
        if service:
            if service == "electricity":
                # В таблицах тарифов строки разных коммунальных услуг часто стоят рядом.
                # Для электричества проверяем более широкий фрагмент и не отбрасываем цену
                # только из-за упоминания воды или газа в соседней строке.
                context = text[max(0, match.start() - 450):min(len(text), match.end() + 450)].casefold()
                if not any(term in context for term in ("электроэнерг", "электрическая энергия", "электроснабжение", "киловатт")):
                    continue
            else:
                if not any(term in context for term in service_terms.get(service, ())):
                    continue
                if any(term in context for term in forbidden_terms.get(service, ())):
                    continue
        raw = match.group(1).replace(" ", "").replace(",", ".")
        try:
            value = float(raw)
        except ValueError:
            continue
        if 0.01 <= value <= 100000:
            return value

    # В тарифных таблицах единица измерения часто стоит перед ценой:
    # "руб./кВт·ч | 7,12" или "кВт*ч, руб. 7,12".
    if service == "electricity":
        reverse_pattern = re.compile(
            unit_pattern + r"\s*[:=|]?\s*" + number,
            re.IGNORECASE,
        )
        for match in reverse_pattern.finditer(text):
            context = text[max(0, match.start() - 300):min(len(text), match.end() + 180)].casefold()
            if not any(term in context for term in (
                "электроэнерг", "электрическая энергия", "электроснабжение",
                "одноставочный", "однотариф", "дневной", "ночной", "населения"
            )):
                continue
            raw = match.group(1).replace(" ", "").replace(",", ".")
            try:
                value = float(raw)
            except ValueError:
                continue
            if 0.01 <= value <= 100:
                return value

        # Дополнительный вариант для таблиц, где Tavily разделил заголовок
        # столбца и значение: ищем цену после обозначения единицы в той же строке.
        for line in re.split(r"[\n;|]", text):
            line_norm = line.casefold()
            if not any(term in line_norm for term in (
                "электроэнерг", "электрическая энергия", "электроснабжение",
                "одноставочный", "кВт·ч", "квт*ч", "квт ч"
            )):
                continue
            if any(term in line_norm for term in ("газоснабжение", "водоснабжение", "отопление", "гкал")):
                continue
            values = re.findall(r"(?<![\d])\d{1,2}[,.]\d{1,4}(?![\d])", line)
            for raw in values:
                try:
                    value = float(raw.replace(",", "."))
                except ValueError:
                    continue
                if 0.01 <= value <= 100:
                    return value
    return None


def contains_exact_city(text: str, city: str) -> bool:
    """Проверяет упоминание именно заданного города, а не только региона."""
    normalized_text = unicodedata.normalize("NFKC", text or "").casefold()
    normalized_city = normalize_city_name(city)
    if not normalized_city:
        return False
    variants = {normalized_city}
    # Учитываем обычные падежные формы названий городов: Краснодар, Краснодара, Краснодаре.
    if normalized_city.endswith("а"):
        variants.update({normalized_city[:-1] + ending for ending in ("ы", "е", "у", "ой")})
    elif normalized_city.endswith("я"):
        variants.update({normalized_city[:-1] + ending for ending in ("и", "е", "ю", "ей")})
    elif normalized_city.endswith("ь"):
        variants.update({normalized_city[:-1] + ending for ending in ("и", "ю", "я", "е")})
    elif normalized_city.endswith("й"):
        variants.update({normalized_city[:-1] + ending for ending in ("я", "е", "ю", "ем")})
    elif normalized_city[-1].isalpha():
        variants.update({normalized_city + ending for ending in ("а", "е", "у", "ом")})
    # Для коротких названий используем границы слова, чтобы не ловить совпадения внутри слов.
    return any(
        re.search(r"(?<![а-яёa-z0-9])" + re.escape(variant) + r"(?![а-яёa-z0-9])", normalized_text)
        for variant in variants
    )


def tariff_candidate_score(title: str, content: str, service_config: dict, city: str, region: str):
    """Оценивает только страницы, где явно указан нужный город и нужная услуга."""
    title_norm = (title or "").casefold()
    text_norm = (content or "").casefold()
    combined = f"{title_norm} {text_norm}"

    # Для большинства услуг требуем точное упоминание города.
    # Для электроэнергии допускаем страницу регионального тарифного органа,
    # если на ней указан нужный край: городские тарифы часто публикуют на уровне региона.
    city_match = contains_exact_city(combined, city)
    region_match = bool(region and region.casefold() in combined)
    if not city_match and not (service_config.get("title") == "Электроэнергия" and region_match):
        return -100

    matched_service_terms = 0
    score = 0
    for word in service_config["include"]:
        if word in title_norm:
            score += 5
            matched_service_terms += 1
        elif word in text_norm:
            score += 2
            matched_service_terms += 1
    if matched_service_terms == 0:
        return -100

    for word in service_config["exclude"]:
        if word in title_norm:
            score -= 8
        elif word in text_norm:
            score -= 3

    if city_match:
        score += 8
    elif region_match:
        score += 5
    if region_match:
        score += 2
    if any(word in combined for word in ("приказ", "постановление", "департамент", "региональная энергетическая комиссия")):
        score += 3
    if any(word in combined for word in ("2026", "с 1 января", "с 01.01.2026", "с 1 октября")):
        score += 2
    return score


def tariff_is_confirmable(item: dict, service: str, city: str) -> bool:
    """Строгая проверка перед показом кнопки сохранения тарифа."""
    if not item or item.get("price") is None:
        return False

    url = item.get("url") or ""
    if not url.startswith("https://"):
        return False
    host = (urlparse(url).hostname or "").casefold()
    # Для автоматического подтверждения допускаются только официальные государственные сайты.
    if not (host.endswith(".gov.ru") or host.endswith(".gov")):
        return False

    evidence = f"{item.get('source', '')} {item.get('snippet', '')} {item.get('evidence_text', '')}".casefold()
    if not contains_exact_city(evidence, city):
        return False

    # Нужен официальный документ и явно названная ресурсоснабжающая организация.
    if not any(term in evidence for term in ("приказ", "постановление", "тарифное решение", "региональная энергетическая комиссия", "департамент цен")):
        return False
    provider = item.get("provider") or ""
    if not re.search(r"\b(?:ООО|ПАО|АО|МУП|ГУП|ГБУ|МКП)\b", provider, re.IGNORECASE):
        return False

    # Требуем полный период действия: две даты в одном интервале.
    period = item.get("period") or ""
    date_pattern = r"(?:(?:0?[1-9]|[12][0-9]|3[01])\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+20\d{2}|\d{2}\.\d{2}\.20\d{2})"
    if not re.search(date_pattern + r"\s*(?:по|до|[-–])\s*" + date_pattern, period, re.IGNORECASE):
        return False

    if service == "cold":
        if not any(term in evidence for term in ("холодное водоснабжение", "питьевая вода для населения", "тариф на питьевую воду")):
            return False
        if any(term in evidence for term in ("бутилированная", "доставка воды", "интернет-магазин", "розничная продажа")):
            return False
    return True


async def search_city_tariffs(city: str, region: str):
    """Ищет несколько результатов по каждой услуге и ранжирует их по тематическому соответствию."""
    if not TAVILY_API_KEY:
        return None, "Не указан TAVILY_API_KEY в файле .env."

    timeout = aiohttp.ClientTimeout(total=100)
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
                "max_results": 15 if service == "electricity" else 10,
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

            candidates = []
            for item in data.get("results", []):
                title = item.get("title") or ""
                content = " ".join([item.get("content") or "", item.get("raw_content") or ""])
                price = extract_tariff_price(content, config["unit_pattern"], service)
                if price is None:
                    continue
                score = tariff_candidate_score(title, content, config, city, region)
                # Не принимаем страницу без точного упоминания города или нужной услуги.
                if score < 2:
                    continue

                combined_lower = f"{title} {content}".casefold()
                if service == "cold":
                    # Для холодной воды требуется именно коммунальное холодное водоснабжение.
                    # Одного упоминания питьевой воды недостаточно: отсекаем розницу и доставку.
                    cold_service_context = any(term in combined_lower for term in (
                        "холодное водоснабжение", "тариф на питьевую воду", "тарифы на питьевую воду",
                        "питьевая вода для населения", "водоснабжение населения"
                    ))
                    retail_context = any(term in combined_lower for term in (
                        "бутилированная", "бутылках", "доставка воды", "заказать воду",
                        "магазин воды", "розничная продажа", "интернет-магазин",
                        "оптовая цена", "скважинная вода", "питьевая вода 19 л"
                    ))
                    if not cold_service_context or retail_context:
                        continue

                combined_text = re.sub(r"\s+", " ", content)
                date_pattern = r"(?:0?[1-9]|[12][0-9]|3[01])\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+20\d{2}"
                # Поддерживаем запись вида "с 1 января по 30 сентября 2026 года",
                # где год указан только после конечной даты.
                date_without_year = r"(?:0?[1-9]|[12][0-9]|3[01])\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)"
                period_match = re.search(
                    r"(?:с\s*)?" + date_without_year + r"\s*(?:по|до|[-–])\s*" + date_without_year + r"\s+20\d{2}",
                    combined_text, re.IGNORECASE
                ) or re.search(
                    r"(?:с\s*)?" + date_pattern + r"\s*(?:по|до|[-–])\s*" + date_pattern,
                    combined_text, re.IGNORECASE
                ) or re.search(
                    r"(?:с\s+)" + date_pattern + r"(?:\s*(?:года|г\.?)?)?",
                    combined_text, re.IGNORECASE
                )
                provider_match = re.search(
                    r"\b(ООО|ПАО|АО|МУП|ГУП|ГБУ|МКП)\s*[«\"]?([^»\".;,\n]{3,90})",
                    combined_text, re.IGNORECASE
                )
                provider_name = (provider_match.group(1) + " " + provider_match.group(2).strip()).strip() if provider_match else None
                candidates.append({
                    "price": price,
                    "source": title or item.get("url") or "Источник не указан",
                    "url": item.get("url"),
                    "snippet": re.sub(r"\s+", " ", item.get("content") or "")[:260],
                    "period": period_match.group(0) if period_match else None,
                    "provider": provider_name,
                    "evidence_text": combined_text[:5000],
                    "score": score,
                })

            if candidates:
                # Лучший тематический результат, а не первый попавшийся фрагмент.
                selected = max(candidates, key=lambda x: (x["score"], bool(x["period"]), bool(x["provider"])))
                selected.pop("score", None)
                found[service] = selected
            else:
                found[service] = {"price": None, "source": None}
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

        user_id = callback.from_user.id
        PENDING_TARIFFS[user_id] = {"apartment_id": apartment["id"], "items": {}}
        lines = [
            f"Предварительные результаты поиска: {city_info['city']}",
            f"Регион: {city_info['region']}",
            "\nЭто ориентировочные цены из найденных источников. Их можно сохранить без дополнительной проверки или заменить вручную.",
        ]
        kb = InlineKeyboardBuilder()
        for service, config in TARIFF_SEARCHES.items():
            item = data.get(service) or {}
            price = item.get("price")
            lines.append("\n" + config["title"] + ":")
            if price is None:
                lines.append(f"Цена не найдена ({config['unit']}).")
                continue

            lines.append(f"Найденная цена: {price:.4f} {config['unit']}")
            lines.append(f"Источник: {item.get('source') or 'не указан'}")
            lines.append(f"Период действия: {item.get('period') or 'не удалось определить по найденному фрагменту'}")
            lines.append(f"Поставщик: {item.get('provider') or 'не удалось надёжно определить'}")
            if item.get("snippet"):
                lines.append(f"Фрагмент: {item['snippet'][:180]}")
            # Пользователь сам решает, подходит ли ориентировочная цена.
            # Не блокируем сохранение из-за отсутствия официального документа или периода.
            PENDING_TARIFFS[user_id]["items"][service] = item
            lines.append("Можно сохранить эту ориентировочную цену или ввести точную вручную.")
            kb.button(text=f"Сохранить: {config['title'][:18]}", callback_data=f"tariffconfirm:{service}")
            kb.button(text=f"Пропустить: {config['title'][:18]}", callback_data=f"tariffreject:{service}")
            source_url = item.get("url")
            if isinstance(source_url, str) and source_url.startswith("https://"):
                kb.button(text=f"Открыть источник: {config['title'][:18]}", url=source_url)

        if PENDING_TARIFFS[user_id]["items"]:
            kb.button(text="Сохранить все найденные тарифы", callback_data="tariffconfirmall")
        else:
            PENDING_TARIFFS.pop(user_id, None)
            lines.append("\nПодходящие цены не найдены. Сохранённые тарифы не изменены. Чтобы сохранить тарифы, введите их вручную.")
        kb.button(text="Ввести тарифы вручную", callback_data="tariffmanual")
        kb.button(text="Посмотреть сохранённые тарифы", callback_data="tariffs")
        kb.button(text="Назад", callback_data="tariffs")
        kb.adjust(1)
        await callback.message.answer("\n".join(lines)[:3900], reply_markup=kb.as_markup())
    except Exception as error:
        await callback.message.answer(
            "Не удалось выполнить поиск тарифов. Проверьте интернет и API-ключ Tavily.\n"
            f"Подробности: {str(error)[:250]}"
        )


@dp.callback_query(F.data == "tariffconfirmall")
async def tariff_confirm_all_callback(callback: CallbackQuery):
    pending = PENDING_TARIFFS.get(callback.from_user.id)
    apartment = await get_active_apartment(callback.from_user.id)
    if not pending or not apartment or apartment["id"] != pending["apartment_id"]:
        await callback.answer("Результат поиска устарел. Выполните поиск заново.", show_alert=True)
        return

    items = list(pending.get("items", {}).items())
    if not items:
        await callback.answer("Нет тарифов, доступных для сохранения.", show_alert=True)
        return

    from database.db import set_tariff
    saved = []
    for service, item in items:
        price = item.get("price")
        if price is None:
            continue
        await set_tariff(apartment["id"], service, float(price))
        saved.append((service, float(price)))

    PENDING_TARIFFS.pop(callback.from_user.id, None)
    await callback.answer(f"Сохранено тарифов: {len(saved)}")
    if saved:
        details = "\n".join(
            f"{TARIFF_SEARCHES[service]['title']}: {price:.4f} {TARIFF_UNITS[service]}"
            for service, price in saved
        )
        await callback.message.answer("Сохранены все выбранные ориентировочные тарифы для текущего объекта:\n" + details)
    else:
        await callback.message.answer("Не удалось сохранить тарифы. Сохранённые ранее значения не изменены.")


@dp.callback_query(F.data.startswith("tariffconfirm:"))
async def tariff_confirm_callback(callback: CallbackQuery):
    service = callback.data.split(":", 1)[1]
    pending = PENDING_TARIFFS.get(callback.from_user.id)
    apartment = await get_active_apartment(callback.from_user.id)
    if not pending or not apartment or apartment["id"] != pending["apartment_id"]:
        await callback.answer("Результат поиска устарел. Выполните поиск заново.", show_alert=True)
        return
    item = pending["items"].get(service)
    if not item or item.get("price") is None:
        await callback.answer("Для этой услуги нет найденной цены.", show_alert=True)
        return
    from database.db import set_tariff
    await set_tariff(apartment["id"], service, float(item["price"]))
    pending["items"].pop(service, None)
    await callback.answer("Тариф подтверждён и сохранён.")
    await callback.message.answer(
        f"Сохранён тариф: {TARIFF_SEARCHES[service]['title']} = "
        f"{float(item['price']):.4f} {TARIFF_UNITS[service]}"
    )
    if not pending["items"]:
        PENDING_TARIFFS.pop(callback.from_user.id, None)


@dp.callback_query(F.data.startswith("tariffreject:"))
async def tariff_reject_callback(callback: CallbackQuery):
    service = callback.data.split(":", 1)[1]
    pending = PENDING_TARIFFS.get(callback.from_user.id)
    if not pending or service not in pending["items"]:
        await callback.answer("Результат поиска уже недоступен.", show_alert=True)
        return
    pending["items"].pop(service, None)
    await callback.answer("Предложение отклонено. Прежний тариф не изменён.")
    await callback.message.answer(
        f"Предложение по услуге \"{TARIFF_SEARCHES[service]['title']}\" отклонено. "
        "Сохранённый ранее тариф оставлен без изменений."
    )
    if not pending["items"]:
        PENDING_TARIFFS.pop(callback.from_user.id, None)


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
        f"Введите тариф для услуги \"{SERVICES[service]}\" в {TARIFF_UNITS[service]}.\n"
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
        f"{price:.4f} {TARIFF_UNITS[data['tariff_service']]}",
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
        lines.append(f"{title}: {tariffs.get(service, 0):.2f} {TARIFF_UNITS[service]}")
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
        lines.append(f"{title}: {tariffs.get(key, 0):.2f} {TARIFF_UNITS[key]}")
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
