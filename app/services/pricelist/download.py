"""Загрузка полного снимка каталога по HTTP. Адрес прайса содержит секрет."""

import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)


class PriceListError(Exception):
    """Прайс не удалось скачать или разобрать."""


@dataclass(slots=True)
class FetchResult:
    status: str  # ok | not_modified
    content: bytes | None
    etag: str | None
    last_modified: str | None
    file_name: str


def _verify_length(headers: httpx.Headers, size: int) -> None:
    length = headers.get("Content-Length")
    if length is None:
        return
    length = length.strip()
    if not length.isdecimal() or (length.lstrip("0") or "0") != str(size):
        raise PriceListError("Размер прайса не соответствует HTTP Content-Length")


async def download_price_list(
    url: str,
    *,
    etag: str | None,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
    max_bytes: int,
) -> FetchResult:
    host = urlsplit(url).hostname or "?"
    headers = {"Accept-Encoding": "identity"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        async with (
            httpx.AsyncClient(
                follow_redirects=True, timeout=timeout, transport=transport
            ) as client,
            client.stream("GET", url, headers=headers) as response,
        ):
            status = response.status_code
            log.info("Прайс %s: HTTP %s", host, status)
            if status == 304:
                return FetchResult("not_modified", None, etag, None, "pricelist.csv")
            # Обрыв на границе строки не виден парсеру CSV: отклоняем диапазон до чтения.
            if status != 200:
                raise PriceListError(f"Прайс с {host}: HTTP {status}")
            if "Content-Range" in response.headers:
                raise PriceListError(f"Прайс с {host}: HTTP 200 с Content-Range")
            # Декодер HTTP может принять оборванный gzip без завершающей контрольной суммы.
            # ZIP внутри самого файла остаётся без изменений.
            encoding = response.headers.get("Content-Encoding", "identity")
            if encoding.strip().lower() != "identity":
                raise PriceListError(f"Прайс с {host}: неожиданный HTTP Content-Encoding")
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > max_bytes:
                    raise PriceListError("Скачиваемый прайс превышает допустимый размер")
                content.extend(chunk)
            _verify_length(response.headers, len(content))
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        # Текст исключения httpx может содержать адрес с токеном.
        raise PriceListError(f"Не удалось скачать прайс с {host}: {type(exc).__name__}") from None
    return FetchResult(
        "ok",
        bytes(content),
        response.headers.get("ETag"),
        response.headers.get("Last-Modified"),
        "pricelist.csv",
    )
