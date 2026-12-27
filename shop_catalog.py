"""Static shop directory and read-only reconciliation with published promo names.

The directory contains names, not offers. Only the database can mark a shop
as having a currently active published promo.
"""
from collections import OrderedDict
from dataclasses import dataclass

# Names and alternative spellings; no URLs, affiliate links, or assumed offers.
CATEGORY_DEFINITIONS = (
    ("market", "🛍 Маркетплейсы", (
        "Ozon|Озон", "Wildberries|Вайлдберриз|Вайлдберрис|WB|ВБ",
        "Яндекс Маркет|Yandex Market|Яндекс.Маркет", "Мегамаркет|Megamarket|СберМегаМаркет",
        "AliExpress|Алиэкспресс|Али", "Магнит Маркет|Magnit Market|KazanExpress",
        "Авито|Avito",
    )),
    ("food", "🛒 Продукты и доставка", (
        "Лента|Lenta|Гипер Лента", "Магнит|Magnit", "Пятёрочка|Пятерочка|5ka",
        "Перекрёсток|Перекресток|Perekrestok", "ВкусВилл|VkusVill",
        "Ашан|Auchan", "О’КЕЙ|О'КЕЙ|Окей|OKAY", "METRO|Метро", "Дикси|Dixy",
        "Самокат|Samokat", "Купер|Kuper|СберМаркет", "Яндекс Лавка|Yandex Lavka",
        "Яндекс Еда|Yandex Eda", "Деливери|Delivery Club|Delivery", "Додо Пицца|Dodo Pizza",
        "Вкусно — и точка|Вкусно и точка", "Бургер Кинг|Burger King", "Rostic’s|Ростикс|Rostics",
    )),
    ("electronics", "📱 Электроника и техника", (
        "М.Видео|MVideo|МВидео", "Эльдорадо|Eldorado", "DNS|ДНС",
        "Ситилинк|Citilink", "Холодильник.ру|Holodilnik|Холодильник",
        "re:Store|Restore|Рестор", "Технопарк|Technopark", "МТС|MTS",
        "МегаФон|Megafon", "Билайн|Beeline", "t2|Tele2|Теле2",
        "Braun|Браун", "REDMOND|Редмонд", "Kitfort|Китфорт",
    )),
    ("fashion", "👕 Одежда и обувь", (
        "Lamoda|Ламода", "Gloria Jeans|Глория Джинс|GJ", "O'STIN|OSTIN|Остин",
        "Befree|Бифри", "Zarina|Зарина", "Love Republic|Лав Репаблик",
        "Sela|Села", "ТВОЕ|TVOE|Твоё", "Kari|Кари", "Zenden|Зенден",
        "Respect|Респект", "Ralf Ringer|Ральф Рингер", "ECCO|Экко",
        "12 STOREEZ|12 Сторис", "Lime|LIMÉ|Лайм", "Finn Flare|Фин Флаер",
        "Baon|Баон", "Henderson|Хендерсон",
    )),
    ("beauty", "💄 Красота и уход", (
        "Золотое Яблоко|Gold Apple|Goldapple", "ЛЭТУАЛЬ|Л'Этуаль|Летуаль|Letual",
        "РИВ ГОШ|Ривгош|Rive Gauche", "Подружка|Podrygka", "Магнит Косметик|Magnit Cosmetic",
        "Улыбка радуги|R-ulybka", "Ив Роше|Yves Rocher", "Mixit|Миксит",
        "Natura Siberica|Натура Сиберика", "Organic Shop|Органик Шоп",
        "COSMIX|Космикс", "MESOFORIA|Мезофория",
    )),
    ("kids", "🧸 Детские товары", (
        "Детский мир|Detmir|Детмир", "Мир Кубиков|Mir Kubikov", "Акушерство|Akusherstvo",
        "Happy Baby|Хэппи Беби", "Kari Kids|Кари Кидс", "PlayToday|Плейтудэй",
        "Gulliver|Гулливер", "Kapika|Капика", "Котофей|Kotofey",
        "Leokid|Леокид", "Motherbear|Мазербеар", "ВотОнЯ|Вот он я",
    )),
    ("home", "🏡 Дом, ремонт, мебель", (
        "ВсеИнструменты.ру|ВсеИнструменты|Все инструменты|Vseinstrumenti",
        "Лемана ПРО|Лемана Про|Lemanapro|Леруа Мерлен", "Петрович|Petrovich",
        "Стройландия|Stroylandiya", "Максидом|Maxidom", "Хофф|Hoff",
        "Диван.ру|Divan.ru|Диван ру", "Аскона|Askona", "Орматек|Ormatek",
        "Столплит|Stolplit", "Шатура|Shatura", "INMYROOM|Инмайрум",
        "Домовой|Domovoy", "Галамарт|Galamart", "Fix Price|Фикс Прайс",
        "Сима-ленд|Sima-land", "ТекстильТорг|TextilTorg", "MOS-OAK|Мос-Оак",
    )),
    ("sport", "⚽ Спорт и отдых", (
        "Спортмастер|Sportmaster", "Кант|Kant", "Триал-Спорт|Trial Sport",
        "Спорт-Марафон|Sport Marathon", "АльпИндустрия|Alpindustria",
        "Баскетшоп|Basketshop", "Сплав|Splav", "Demix|Демикс",
    )),
    ("auto", "🚗 Авто и запчасти", (
        "Exist|Экзист", "Emex|Эмекс", "Autodoc|Автодок", "АвтоЕвро|AutoEuro",
        "Колёса Даром|Колеса Даром|Kolesa Darom", "Шинсервис|Shinservice",
        "Мосавтошина|Mosautoshina", "АвтоРусь|Avtorus", "Би-Би|BiBi",
        "Автомаг|Automag", "Fit Service|Фит Сервис", "LM SHOP|LMShop",
    )),
    ("books", "📚 Книги и образование", (
        "Читай-город|Chitai Gorod|Читай город", "Буквоед|Bukvoed", "Лабиринт|Labirint",
        "Литрес|LitRes", "МИФ|Манн Иванов Фербер", "Эксмо|Eksmo",
        "МИФ.Курсы|МИФ Курсы|Mif Courses", "Фоксфорд|Foxford",
        "Учи.ру|Uchi.ru", "Skillbox|Скиллбокс", "Нетология|Netology",
        "Яндекс Практикум|Yandex Practicum", "Skyeng|Скайэнг",
    )),
    ("travel", "✈️ Путешествия и билеты", (
        "Островок|Ostrovok", "Туту|Tutu|Туту.ру", "OneTwoTrip|Вантутрип",
        "Яндекс Путешествия|Yandex Travel", "Суточно.ру|Sutochno",
        "Aviasales|Авиасейлс|Авиа сейлс", "Яндекс Афиша|Yandex Afisha",
        "Kassir.ru|Кассир.ру|Кассир", "Bileter|Билетер",
        "Trip.com|Трип.ком", "Аэрофлот|Aeroflot", "S7 Airlines|С7",
        "Победа|Pobeda", "Уральские авиалинии|Ural Airlines",
    )),
    ("digital", "💻 Онлайн-сервисы", (
        "Яндекс Плюс|Yandex Plus", "Кинопоиск|Kinopoisk", "Иви|Ivi",
        "Okko|Окко", "Wink|Винк", "KION|Кион", "START|Старт",
        "VK Музыка|VK Music|ВК Музыка", "VK Видео|ВК Видео",
        "Яндекс 360|Yandex 360", "Selectel|Селектел", "REG.RU|Рег.ру",
        "Мастерхост|Masterhost", "Timeweb|Таймвеб", "Beget|Бегет",
    )),
    ("gifts", "🎁 Подарки и творчество", (
        "Мультифото|Multifoto", "Flowwow|Флаувау|Флоувау", "Красный куб|Red Cube",
        "Леонардо|Leonardo", "Hobby Games|Хобби Игры", "Мосигра|Mosigra",
    )),
    ("other", "📦 Другие магазины", ()),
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

class ShopCatalog:
    """One current snapshot: active_names comes from PromoDB.shop_names()."""
    def __init__(self, active_names):
        self.shops = OrderedDict((s.name, s) for s in STATIC_SHOPS)
        self.aliases = {}
        for shop in self.shops.values():
            for alias in shop.aliases:
                self.aliases.setdefault(normalize(alias), shop.name)
        self.active_names = {}
        # The old placeholder was a selectable button, so preserve direct lookup.
        self.aliases.setdefault(normalize("Другие"), "Другие")
        for db_name in active_names:
            name = self.aliases.get(normalize(db_name))
            if name is None or name not in self.shops:
                name = db_name
                self.shops[name] = Shop(name, "other", (name,))
                self.aliases[normalize(db_name)] = name
            self.active_names.setdefault(name, []).append(db_name)

    def resolve(self, name):
        return self.aliases.get(normalize(name))

    def names(self, scope="all"):
        if scope == "all":
            return list(self.shops)
        if scope == "active":
            return [n for n in self.shops if n in self.active_names]
        return [s.name for s in self.shops.values() if s.category == scope]

    def count_active(self):
        return len(self.active_names)

    def records(self, name):
        canonical = self.resolve(name) or name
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
