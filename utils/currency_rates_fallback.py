"""Запасной путь получения курсов Halyk Bank.

Основной адрес (back.halykbank.kz/common/currency-history) с декабря 2026
обрывает соединение. Те же данные банк отдаёт своей странице курсов через
основной домен — halykbank.kz/api/exchange-rates — в том же формате:
{"result": true, "data": {"currencyHistory": [{"legalPersons": {"RUB/KZT":
{"sell": ..., "buy": ...}, ...}, ...}]}}.

Вызывается из utils/currency_rates.py, только если основной адрес не ответил.
Такой же модуль есть в воркере BIO (BioApiNewShop/valute_fallback.py).
"""
import requests

FALLBACK_URL = "https://halykbank.kz/api/exchange-rates"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://halykbank.kz/exchange-rates",
}


def fetch_currency_data() -> dict:
    """Ответ банка в том же формате, что и у основного адреса.
    Бросает исключение, если запасной адрес тоже не дал корректных данных."""
    response = requests.get(FALLBACK_URL, headers=HEADERS, timeout=15)
    response.raise_for_status()
    data = response.json()
    if not data.get("result") or not (data.get("data") or {}).get("currencyHistory"):
        raise ValueError("Запасной адрес Halyk: неверный формат ответа")
    return data
