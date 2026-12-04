import logging
from typing import Dict

import requests

from utils.currency_rates_fallback import fetch_currency_data as fetch_fallback_currency_data

logger = logging.getLogger(__name__)


def fetch_halyk_rates(markup: float = 0.01) -> Dict[str, float]:
    """
    Fetch currency sell rates from Halyk Bank API (for business).
    Returns dict like {'RUB': 6.43, 'USD': 490.15, 'EUR': 564.50}
    with markup applied (default +1%).
    """
    URL = "https://back.halykbank.kz/common/currency-history"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
        "Referer": "https://halykbank.kz/exchange-rates"
    }

    try:
        response = requests.get(URL, headers=headers, timeout=15)
        response.raise_for_status()
        data = response.json()
        if not data.get("result") or not data.get("data"):
            raise ValueError("Неверный формат ответа от API Halyk Bank")
    except Exception as e:  # noqa: BLE001
        # Основной адрес банка не ответил — те же данные через запасной
        # (utils/currency_rates_fallback.py). Если и он упадёт — ошибка выше.
        logger.warning('Основной адрес курсов Halyk недоступен (%s); беру с запасного', e)
        data = fetch_fallback_currency_data()

    currency_history = data["data"].get("currencyHistory", [])
    if not currency_history:
        raise ValueError("Не найдены данные о курсах валют")

    # Handle both list and dict formats
    if isinstance(currency_history, list):
        if not currency_history:
            raise ValueError("Список currency_history пуст")
        latest_data = currency_history[0]
    elif isinstance(currency_history, dict):
        if '0' in currency_history:
            latest_data = currency_history['0']
        else:
            keys = sorted(currency_history.keys(),
                          key=lambda x: int(x) if x.isdigit() else 0, reverse=True)
            if not keys:
                raise ValueError("Словарь currency_history пуст")
            latest_data = currency_history[keys[0]]
    else:
        raise ValueError(f"Неожиданный тип currency_history: {type(currency_history)}")

    currency_source = latest_data.get("legalPersons") or latest_data.get("cards") or {}

    rates = {}
    for pair_key, pair_data in currency_source.items():
        if not pair_key.endswith('/KZT'):
            continue
        code = pair_key.split('/')[0]
        sell_rate = pair_data.get("sell")
        if sell_rate is not None:
            rates[code] = round(sell_rate * (1 + markup), 2)

    return rates
