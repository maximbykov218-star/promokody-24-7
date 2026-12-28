"""Static shop directory and read-only reconciliation with published promo names.

The directory contains names, not offers. Only the database can mark a shop
as having a currently active published promo.
"""
from collections import OrderedDict
from dataclasses import dataclass

# Names and alternative spellings; no URLs, affiliate links, or assumed offers.
CATEGORY_DEFINITIONS = (
    ("market", "🛍 Маркетплейсы", (
        "Ozon|Озон", "Wildberries|Вайлдберриз|Вайлдберрис|WB|ВБ|Валберис|Валберриз",
    )),
    ("food", "🛒 Продукты и доставка", (
        "Лента|Lenta|Гипер Лента", "Магнит|Magnit",
        "Пятёрочка|Пятерочка|5ka", "Перекрёсток|Перекресток|Perekrestok",
        "Ашан|Auchan", "METRO|Метро", "Самокат|Samokat",
        "Купер|Kuper|СберМаркет", "Яндекс Еда|Yandex Eda", "Яндекс Лавка|Yandex Lavka",
        "Додо Пицца|Dodo Pizza|Додо", "Бургер Кинг|Burger King|БК",
        "Pizza Mia|Пицца Миа|Пица Миа|Пиццамия",
        "Суши Wok|Суши Вок|Sushi Wok",
        "Суши Мастер|Sushi Master", "Тануки|Tanuki|TanukiFamily", "Якитория|Yakitoriya",
        "Ёбидоёби|Ебидоеби|Yobidoyobi|Еби до еби|Ебедоеби",
    )),
    ("electronics", "📱 Электроника и техника", (
        "М.Видео|MVideo|МВидео", "Эльдорадо|Eldorado", "DNS|ДНС", "Ситилинк|Citilink",
    )),
    ("kids", "🧸 Детские товары", ("Детский мир|Detmir|Детмир",)),
    ("sport", "⚽ Спорт и отдых", ("Спортмастер|Sportmaster",)),
    ("mobility", "🚗 Транспорт и АЗС", (
        "Яндекс Go|Яндекс Такси|Yandex Go|Yandex Taxi",
        "Делимобиль|Delimobil|Делемобиль",
        "Яндекс Go Самокаты|Яндекс Самокаты|Самокаты Яндекс Go|Самокаты в Яндекс Go|Yandex Go Scooters|Yandex Scooters",
        "ЛУКОЙЛ|Лукойл|Лукомо|Lukoil|АЗС Лукойл",
        "Газпромнефть|Газпром нефть|АЗС Газпромнефть|Gazprom Neft|GPN",
    )),
    ("cinema", "🎬 Кинотеатры", (
        "КАРО|Karo|Каро Фильм", "Киномакс|Kinomax",
        "Синема Парк и Формула Кино|Синема Парк|Формула Кино|Кинотеатр.Ру",
    )),
    ("digital", "💻 Онлайн-сервисы", ("VK Музыка|ВК Музыка|VK Music|ВКонтакте Музыка",)),
)

CATEGORY_LABELS = OrderedDict((key, label) for key, label, _ in CATEGORY_DEFINITIONS)

def normalize(value):
    """Case-fold and remove spacing/punctuation, including ё/е variants."""
    return "".join(ch for ch in value.casefold().replace("ё", "е") if ch.isalnum())

_TRANSLIT = dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя",
                      ("a","b","v","g","d","e","zh","z","i","i","k","l","m","n","o","p","r","s","t","u","f","kh","ts","ch","sh","shch","","y","","e","yu","ya")))
def transliterate(value):
    return "".join(_TRANSLIT.get(ch, ch) for ch in normalize(value))

@dataclass(frozen=True)
class Shop:
    name: str
    category: str
    aliases: tuple

def _static_shops():
    for key, _, names in CATEGORY_DEFINITIONS:
        for record in names:
            parts = tuple(record.split("|"))
            yield Shop(parts[0], key, parts)

STATIC_SHOPS = tuple(_static_shops())

ALLOWED_ALIASES = {}
for _shop in STATIC_SHOPS:
    for _alias in _shop.aliases:
        ALLOWED_ALIASES.setdefault(normalize(_alias), _shop.name)

def resolve_shop(name):
    return ALLOWED_ALIASES.get(normalize(name))

def allowed_shop(name):
    return resolve_shop(name) is not None

class ShopCatalog:
    """One current snapshot: active_names comes from PromoDB.shop_names()."""
    def __init__(self, active_names):
        self.shops = OrderedDict((s.name, s) for s in STATIC_SHOPS)
        self.aliases = ALLOWED_ALIASES
        self.active_names = {}
        for db_name in active_names:
            name = resolve_shop(db_name)
            if name is not None:
                self.active_names.setdefault(name, []).append(db_name)

    def resolve(self, name):
        return resolve_shop(name)

    def active_db_names(self):
        return [name for names in self.active_names.values() for name in names]

    def callback_names(self):
        # Keep hashes of earlier canonical spellings and allowed aliases working.
        return list(dict.fromkeys([a for s in self.shops.values() for a in s.aliases]
                                  + self.active_db_names()))

    def names(self, scope="all"):
        if scope == "all":
            return list(self.shops)
        if scope == "active":
            return [n for n in self.shops if n in self.active_names]
        return [s.name for s in self.shops.values() if s.category == scope]

    def count_active(self):
        return len(self.active_names)

    def records(self, name):
        canonical = self.resolve(name)
        return self.active_names.get(canonical, [])

    def is_active(self, name):
        return bool(self.records(name))

    def find(self, query):
        q = normalize(query)
        if not q:
            return []
        hits = []
        for i, shop in enumerate(self.shops.values()):
            aliases = (*shop.aliases, *self.active_names.get(shop.name, ()))
            keys = {normalize(a) for a in aliases} | {transliterate(a) for a in aliases}
            rank = 0 if q in keys else 1 if any(a.startswith(q) for a in keys) else 2 if any(q in a for a in keys) else None
            if rank is not None:
                hits.append((rank, i, shop.name))
        return [name for _, _, name in sorted(hits)]
