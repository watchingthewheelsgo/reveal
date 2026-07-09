"""Longbridge OAuth HTTP client for market data."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from config.settings import get_settings

_REFRESH_GRACE_SECONDS = 300


class LongbridgeAuthError(RuntimeError):
    """Raised when Longbridge OAuth credentials are missing or invalid."""


async def fetch_top_movers(
    market: str = "US",
    count: int = 50,
) -> dict[str, Any]:
    """Fetch top movers with correlated news from Longbridge."""
    body: dict[str, Any] = {
        "date": "",
        "limit": count,
        "markets": [market.upper()],
        "next_params": {},
        "sort": 2,
    }
    return await longbridge_post("/v1/quote/market/stock-events", json_body=body)


async def fetch_candlesticks(
    symbol: str,
    period: str = "day",
    count: int = 260,
    market: str = "US",
) -> dict[str, Any]:
    """Fetch historical candlesticks from Longbridge when quote permission is available."""
    settings = get_settings()
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    last_error: Exception | None = None
    if settings.longbridge_cli_enabled:
        try:
            return await fetch_candlesticks_cli(
                normalized_symbol,
                period=period,
                count=count,
            )
        except Exception as exc:
            last_error = exc
            logger.debug("Longbridge CLI candlestick fetch failed: {}", exc)

    if not settings.is_longbridge_configured():
        if last_error is not None:
            raise last_error
        raise LongbridgeAuthError("Longbridge OAuth token path is not configured")

    params = {
        "symbol": normalized_symbol,
        "period": period,
        "count": count,
    }
    for path in (
        "/v1/quote/candlestick",
        "/v1/quote/candlesticks",
        "/v1/quote/stock/candlestick",
    ):
        try:
            return await longbridge_get(path, params)
        except Exception as exc:
            last_error = exc
            logger.debug("Longbridge candlestick attempt failed: path={} error={}", path, exc)
    assert last_error is not None
    raise last_error


async def fetch_candlesticks_cli(
    symbol: str,
    period: str = "day",
    count: int = 260,
) -> dict[str, Any]:
    """Fetch historical candlesticks via the official Longbridge CLI."""
    settings = get_settings()
    command_parts = _longbridge_cli_command_parts(settings.longbridge_cli_command)
    candle_count = max(1, min(int(count), 1000))
    args = [
        *command_parts,
        "kline",
        symbol,
        "--period",
        _normalize_cli_period(period),
        "--count",
        str(candle_count),
        "--format",
        "json",
    ]
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
    stdout_text = stdout.decode("utf-8", "replace").strip()
    stderr_text = stderr.decode("utf-8", "replace").strip()
    if process.returncode != 0:
        detail = stderr_text or stdout_text or f"exit code {process.returncode}"
        raise LongbridgeAuthError(f"Longbridge CLI kline failed: {detail}")
    try:
        payload = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Longbridge CLI kline returned invalid JSON") from exc
    if not isinstance(payload, list):
        raise RuntimeError("Longbridge CLI kline response must be a JSON list")
    return {"candlesticks": payload}


async def longbridge_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return await _longbridge_request("GET", path, params=params)


async def longbridge_post(path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
    return await _longbridge_request("POST", path, json_body=json_body)


async def _longbridge_request(
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    token = await get_access_token()
    url = f"{settings.longbridge_api_base.rstrip('/')}/{path.lstrip('/')}"
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.request(
            method,
            url,
            params=params,
            json=json_body,
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.status_code == 401:
        token = await refresh_access_token(force=True)
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.request(
                method,
                url,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {token}"},
            )
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and payload.get("code") not in {None, 0}:
        code = payload.get("code")
        message = payload.get("message")
        raise RuntimeError(f"Longbridge API error: code={code} {message}")
    data = payload.get("data") if isinstance(payload, dict) else payload
    return data if isinstance(data, dict) else {"items": data}


async def get_access_token() -> str:
    token_data = _read_token_file()
    if _should_refresh(token_data):
        token_data = await refresh_access_token()
    access_token = str(token_data.get("access_token") or "")
    if not access_token:
        raise LongbridgeAuthError("Longbridge access_token is missing")
    return access_token


async def refresh_access_token(force: bool = False) -> dict[str, Any]:
    settings = get_settings()
    token_data = _read_token_file()
    if not force and not _should_refresh(token_data):
        return token_data

    client_id = str(token_data.get("client_id") or "")
    refresh_token = str(token_data.get("refresh_token") or "")
    if not client_id or not refresh_token:
        raise LongbridgeAuthError("Longbridge client_id or refresh_token is missing")

    token_url = f"{settings.longbridge_api_base.rstrip('/')}/oauth2/token"
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            token_url,
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    response.raise_for_status()
    refreshed = response.json()
    if not isinstance(refreshed, dict) or not refreshed.get("access_token"):
        raise LongbridgeAuthError("Longbridge refresh response did not include access_token")

    merged = {**token_data, **refreshed, "client_id": client_id, "saved_at": int(time.time())}
    _write_token_file(merged)
    logger.info("Longbridge OAuth token refreshed")
    return merged


def normalize_longbridge_symbol(symbol: str, market: str = "US") -> str:
    normalized = symbol.strip().upper().lstrip("$")
    if "/" in normalized:
        parts = normalized.split("/")
        normalized = parts[-1]
    if "." in normalized:
        return normalized
    return f"{normalized}.{market.upper()}"


def longbridge_ticker_from_symbol(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if "/" in normalized:
        normalized = normalized.split("/")[-1]
    return normalized.split(".", 1)[0]


def _longbridge_cli_command_parts(command: str) -> list[str]:
    parts = shlex.split(command.strip())
    if not parts:
        raise LongbridgeAuthError("LONGBRIDGE_CLI_COMMAND is empty")
    executable = parts[0]
    if os.path.sep not in executable and shutil.which(executable) is None:
        raise LongbridgeAuthError(f"Longbridge CLI command not found: {executable}")
    return parts


def _normalize_cli_period(period: str) -> str:
    normalized = period.strip().lower()
    return {
        "d": "day",
        "1d": "day",
        "daily": "day",
        "day": "day",
        "w": "week",
        "1w": "week",
        "weekly": "week",
        "week": "week",
        "m": "month",
        "1mo": "month",
        "monthly": "month",
        "month": "month",
        "y": "year",
        "1y": "year",
        "yearly": "year",
        "year": "year",
    }.get(normalized, normalized)


def _read_token_file() -> dict[str, Any]:
    settings = get_settings()
    path = settings.longbridge_oauth_token_path
    if not settings.longbridge_enabled:
        raise LongbridgeAuthError("LONGBRIDGE_ENABLED is false")
    if not path:
        raise LongbridgeAuthError("LONGBRIDGE_OAUTH_TOKEN_PATH is not configured")
    token_path = Path(path)
    if not token_path.exists():
        raise LongbridgeAuthError(f"Longbridge token file not found: {token_path}")
    try:
        with token_path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except Exception as exc:
        raise LongbridgeAuthError(f"Failed to read Longbridge token file: {token_path}") from exc
    if not isinstance(data, dict):
        raise LongbridgeAuthError("Longbridge token file must contain a JSON object")
    return data


def _write_token_file(data: dict[str, Any]) -> None:
    path = Path(get_settings().longbridge_oauth_token_path)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(path)


def _should_refresh(token_data: dict[str, Any]) -> bool:
    expires_in = _to_int(token_data.get("expires_in"))
    saved_at = _to_int(token_data.get("saved_at"))
    if not expires_in or not saved_at:
        return False
    return int(time.time()) >= saved_at + expires_in - _REFRESH_GRACE_SECONDS


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
