"""Read-only Admitad CSV discovery. Candidates are never made public automatically."""
import asyncio
import csv
import io
import logging
from datetime import datetime, date, time, timezone
from urllib.parse import urlparse, urljoin, urlunparse
from zoneinfo import ZoneInfo
import aiohttp

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 10000
MSK = ZoneInfo("Europe/Moscow")
SCHEMA = {"id", "advcampaign_name", "species", "promocode", "description", "date_start", "date_end"}

class FeedError(Exception):
    """Contains only safe, actionable status, never a secret URL or response."""

def official_feed_url(url):
    p = urlparse(url)
    host = (p.hostname or "").lower().rstrip(".")
    return p.scheme == "https" and not p.username and not p.password and not p.fragment and (
        host in ("admitad.com", "admitad.ru") or host.endswith((".admitad.com", ".admitad.ru"))
    ) and p.port in (None, 443)

def parse_date(value, end=False):
    value = value.strip()
    if not value:
        raise ValueError("date missing")
    if len(value) == 10:
        for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
            try:
                dt = datetime.strptime(value, fmt).date()
                return datetime.combine(dt, time(23, 59, 59) if end else time.min, tzinfo=MSK)
            except ValueError:
                continue
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        dt = datetime.strptime(value, "%d.%m.%Y %H:%M:%S")
    return dt if dt.tzinfo else dt.replace(tzinfo=MSK)

def utc_string(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

def merchant_url(value):
    try:
        p = urlparse(value.strip())
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
            return ""
        if p.hostname.endswith((".admitad.com", ".admitad.ru")):
            return ""
        return urlunparse((p.scheme, p.netloc, p.path, "", "", ""))[:500]
    except ValueError:
        return ""

def parse_csv(raw, now=None):
    if len(raw) > MAX_BYTES:
        raise FeedError("Файл источника превышает допустимый размер.")
    now = now or datetime.now(timezone.utc)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1251")
    if not text.strip() or text.lstrip().startswith("<"):
        raise FeedError("Источник вернул не CSV. Проверьте ссылку выгрузки.")
    delimiter = None
    for sep in (",", ";", "\t"):
        reader = csv.reader(io.StringIO(text), delimiter=sep)
        try:
            head = {v.strip().lower() for v in next(reader)}
        except (StopIteration, csv.Error):
            continue
        if SCHEMA <= head:
            delimiter = sep
            break
    if delimiter is None:
        raise FeedError("Формат выгрузки не совпадает с документацией Admitad.")
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter, strict=True)
    by_id = {}
    try:
        for index, row in enumerate(reader):
            if index >= MAX_ROWS:
                raise FeedError("Выгрузка слишком большая; ограничьте фильтр магазинов.")
            if None in row or any(v is None for v in row.values()):
                raise FeedError("В выгрузке обнаружена неполная строка.")
            r = {str(k).strip().lower(): (v or "").strip() for k, v in row.items()}
            if r.get("species", "").lower() != "promocode":
                continue
            if r.get("status", "active").lower() != "active":
                continue
            ident, code, shop = r["id"], r["promocode"], r["advcampaign_name"]
            # Exact definite expiry is required for our review queue.
            if not ident.isdigit() or len(ident)>30 or not shop or len(shop)>100 or not code or len(code)>64 or any(c.isspace() or c=="|" or ord(c)<32 for c in code):
                continue
            try:
                start, end = parse_date(r["date_start"]), parse_date(r["date_end"], end=True)
                if start > now or end < now or end < start:
                    continue
            except (ValueError, OverflowError):
                continue
            by_id[ident] = (
                ident, shop, code, (r.get("discount") or "Условия в источнике")[:80],
                r["description"][:500], merchant_url(r.get("site", "")), utc_string(end),
            )
    except csv.Error:
        raise FeedError("Не удалось прочитать выгрузку CSV.") from None
    return list(by_id.values())

async def download_csv(url):
    try:
        if not official_feed_url(url):
            raise FeedError("Укажите защищённую CSV-ссылку официального Admitad.")
        timeout = aiohttp.ClientTimeout(total=25, connect=8)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Promokody24-RU/1.0", "Accept": "text/csv,application/octet-stream;q=0.9,*/*;q=0.1"}) as session:
            for _ in range(3):
                async with session.get(url, allow_redirects=False) as res:
                    if res.status in (301,302,303,307,308):
                        url = urljoin(url, res.headers.get("Location", ""))
                        if not official_feed_url(url):
                            raise FeedError("Выгрузка перенаправляет на неподтверждённый домен.")
                        continue
                    if res.status != 200:
                        raise FeedError(f"Источник ответил HTTP {res.status}. Проверьте доступ.")
                    data = bytearray()
                    async for part in res.content.iter_chunked(65536):
                        data.extend(part)
                        if len(data) > MAX_BYTES:
                            raise FeedError("Файл источника слишком большой.")
                    return bytes(data)
        raise FeedError("Слишком много перенаправлений от источника.")
    except FeedError:
        raise
    except (ValueError, aiohttp.ClientError, TimeoutError, UnicodeError):
        raise FeedError("Не удалось получить выгрузку. Повторите позже.") from None

class Discovery:
    def __init__(self, db, url=""):
        self.db = db
        self.url = url.strip()
        self.lock = asyncio.Lock()
        self.last_attempt = 0.0

    @property
    def configured(self):
        return bool(self.url)

    async def refresh(self, force=False):
        if not self.configured:
            return "Для поиска нужен источник: CSV-ссылка из личного кабинета Admitad."
        async with self.lock:
            now = datetime.now(timezone.utc)
            current = now.timestamp()
            if current - self.last_attempt < 60:
                return "Проверка уже запущена недавно. Повтори через минуту."
            if not force:
                previous = await asyncio.to_thread(self.db.candidates_last_sync)
                if previous and (now-datetime.fromisoformat(previous)).total_seconds() < 21600:
                    return "Источник обновлялся менее 6 часов назад."
            self.last_attempt = current
            try:
                body = await download_csv(self.url)
                rows = parse_csv(body, datetime.now(timezone.utc))
                await asyncio.to_thread(self.db.replace_candidates, rows, utc_string(datetime.now(timezone.utc)))
                return f"Найдено актуальных по данным источника кандидатов: {len(rows)}. Они ещё не опубликованы."
            except FeedError as exc:
                return str(exc)
            except Exception:
                logging.warning("Не удалось сохранить выгрузку промокодов.")
                return "Не удалось обновить список кандидатов. Старый список не заменён."

    async def run(self):
        while True:
            try:
                await self.refresh()
            except Exception:
                logging.warning("Фоновая проверка источника завершилась ошибкой.")
            await asyncio.sleep(21600)
