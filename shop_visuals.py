"""Free, accessible store pictograms and offline catalog artwork."""
from pathlib import Path
from zipfile import ZipFile
from hashlib import sha256
from shop_catalog import STATIC_SHOPS, resolve_shop

SHOP_ICONS = {
    "Ozon": "📦", "Wildberries": "🛍", "Яндекс Маркет": "🛒", "Мегамаркет": "🎁", "AliExpress": "📦",
    "Лента": "🛒", "Магнит": "🧲", "Пятёрочка": "🛒", "Перекрёсток": "🥑", "ВкусВилл": "🥗",
    "Ашан": "🛒", "METRO": "🛒", "Самокат": "🛵", "Купер": "🛍", "Яндекс Еда": "🍴",
    "Яндекс Лавка": "🥑", "Додо Пицца": "🍕", "Бургер Кинг": "🍔", "Вкусно — и точка": "🍟",
    "Pizza Mia": "🍕", "Суши Wok": "🍣", "Суши Мастер": "🍱", "Тануки": "🍣", "Якитория": "🍱",
    "М.Видео": "📺", "Эльдорадо": "🔌", "DNS": "💻", "Ситилинк": "🖥",
    "Lamoda": "👗", "Gloria Jeans": "👖", "O'STIN": "👕", "Kari": "👟", "Zarina": "👗", "Befree": "👚",
    "Золотое Яблоко": "🍏", "ЛЭТУАЛЬ": "💄", "РИВ ГОШ": "🌸", "Подружка": "🧴",
    "Детский мир": "🧸", "Мир Кубиков": "🧩", "ВсеИнструменты.ру": "🛠", "Лемана ПРО": "🏡",
    "Петрович": "🔨", "Hoff": "🛋", "Диван.ру": "🛋", "Спортмастер": "⚽",
    "Яндекс Go": "🚕", "Максим": "🚕", "Ситимобил": "🚕", "Яндекс Драйв": "🚙",
    "Делимобиль": "🚗", "Ситидрайв": "🚙", "BelkaCar": "🚗",
    "Whoosh": "🛴", "МТС Юрент": "🛴", "Яндекс Go Самокаты": "🛴",
    "Читай-город": "📚", "ЛитРес": "📖", "МИФ.Курсы": "🎓",
    "Островок": "🏨", "Туту": "🚆", "OneTwoTrip": "✈️", "Яндекс Путешествия": "🧳",
    "Aviasales": "✈️", "Яндекс Афиша": "🎭", "КАРО": "🍿", "Киномакс": "🎬",
    "Синема Парк и Формула Кино": "🎞", "Яндекс Плюс": "🎵", "Кинопоиск": "🎬", "Иви": "📺", "VK Музыка": "🎧", "Яндекс Музыка": "🎵",
}
CATEGORIES = {s.name: s.category for s in STATIC_SHOPS}
ARCHIVE = Path(__file__).with_name("shop_cards.zip")

def icon(name):
    return SHOP_ICONS.get(resolve_shop(name), "🏪")

def asset_name(name):
    return sha256(name.encode()).hexdigest()[:20] + ".jpg"

def header_image(name):
    canonical = resolve_shop(name)
    if not canonical:
        return None
    with ZipFile(ARCHIVE) as archive:
        return archive.read(asset_name(canonical))
