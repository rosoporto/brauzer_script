"""Проверка прокси профилей: выходной IP, задержка, доступность Pinterest.

Вызывается:
  * из launcher.py перед запуском браузера (недоступный прокси = стоп);
  * как отдельный CLI: один профиль или все профили из profiles/.

Пароли никогда не печатаются: используется utils.mask_proxy.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
from contextlib import closing
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import utils  # noqa: E402

IP_URL = "https://api.ipify.org"
PINTEREST_URL = "https://pinterest.com"
DEFAULT_TIMEOUT = 7


def _requests_proxies(proxy: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
    if not proxy:
        return None
    server = proxy.get("server", "")
    username = proxy.get("username") or ""
    password = proxy.get("password") or ""
    parsed = urlparse(server)
    scheme = parsed.scheme
    if scheme == "socks5":
        # socks5h: резолвинг доменов — на стороне прокси (нет утечки DNS).
        # Авторизацию SOCKS5 (RFC 1929) requests/PySocks выполняет напрямую,
        # локальный мост для проверки не нужен.
        scheme = "socks5h"
    if username:
        auth = quote(username, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        server = f"{scheme}://{auth}@{parsed.netloc}{parsed.path}"
    elif scheme != parsed.scheme:
        server = f"{scheme}://{parsed.netloc}{parsed.path}"
    return {"http": server, "https": server}


AUTH_MESSAGE = "Прокси отклонил авторизацию (407). Проверьте реквизиты в proxy.json."


def _auth_rejected(exc):
    response = getattr(exc, "response", None)
    if response is not None and response.status_code == 407:
        return True
    return bool(re.search(r"Tunnel connection failed:\s*407\b", str(exc), re.IGNORECASE))


def _describe_error(exc):
    return AUTH_MESSAGE if _auth_rejected(exc) else type(exc).__name__


def check_proxy(
    proxy: Optional[Dict[str, str]],
    *,
    timeout: float = DEFAULT_TIMEOUT,
    logger=None,
) -> Dict[str, Any]:
    """Проверяет прокси (или прямое соединение, если proxy is None).

    Возвращает: {"ok", "exit_ip", "latency_ms", "pinterest_status", "pinterest_ok",
    "warning", "error", "proxy"}.
    ok=True означает: сетевая цепочка работает — выходной IP получен и Pinterest
    ответил любым HTTP-статусом, кроме 407. pinterest_ok=True только при статусе
    < 400; при >= 400 дополнительно выставляется warning (страница отвечает
    ошибкой/блоком/рейтлимитом), но ok остаётся True: сеть не виновата.
    HEAD-запрос до Pinterest повторяется до 3 раз при ошибках подключения; если все
    попытки упали (транзиентный таймаут/отказ upstream именно к pinterest.com),
    это тоже PARTIAL с warning, а не FAIL: выходной IP уже доказывает, что
    прокси работает, а единичный сбой маршрута к Pinterest не должен
    блокировать запуск (браузер покажет недоступность страницы сам).
    latency_ms — время запроса к сервису определения IP (ipify), не к Pinterest.
    """
    import requests

    result: Dict[str, Any] = {
        "ok": False,
        "exit_ip": None,
        "latency_ms": None,
        "pinterest_status": None,
        "pinterest_ok": False,
        "warning": None,
        "error": None,
        "proxy": utils.mask_proxy(proxy),
        "direct": proxy is None,
    }

    with closing(requests.Session()) as session:
        session.trust_env = False  # окружение хоста не должно подмешивать свои прокси
        proxies = _requests_proxies(proxy)

        try:
            started = time.monotonic()
            resp = session.get(IP_URL, proxies=proxies, timeout=timeout)
            result["latency_ms"] = round((time.monotonic() - started) * 1000)
            if resp.status_code == 407:
                result["error"] = AUTH_MESSAGE
                return result
            resp.raise_for_status()
            result["exit_ip"] = str(ipaddress.ip_address(resp.text.strip()))
        except Exception as exc:  # requests.RequestException и др.
            result["error"] = _describe_error(exc)
            if logger:
                logger.warning("Проверка прокси: не получен выходной IP (%s)", result["error"])
            return result

        # Pinterest HEAD: повторы при транзиентных отказах подключения.
        # Выходной IP выше уже доказывает, что цепочка прокси работает; единичный
        # таймаут/отказ upstream именно к pinterest.com:443 (на практике у
        # SOCKS-провайдеров случается) — не доказательство мёртвого прокси.
        head = None
        last_error: Optional[Exception] = None
        for attempt in range(3):
            try:
                head = session.head(
                    PINTEREST_URL,
                    proxies=proxies,
                    timeout=timeout,
                    allow_redirects=False,
                )
                break
            except Exception as exc:
                if _auth_rejected(exc):
                    result["error"] = AUTH_MESSAGE
                    return result
                if not isinstance(exc, (requests.ConnectionError, requests.Timeout, ConnectionError, TimeoutError)):
                    result["error"] = _describe_error(exc)
                    return result
                last_error = exc
                if attempt < 2:
                    time.sleep(1 + attempt)  # 1с, затем 2с между попытками
        if head is None:
            detail = _describe_error(last_error) if last_error is not None else "нет ответа"
            result["warning"] = (
                f"Pinterest недоступен после 3 попыток ({detail}), "
                "но выходной IP получен — прокси работает (PARTIAL, не FAIL)"
            )
            if logger:
                logger.warning("Проверка прокси: %s", result["warning"])
        else:
            result["pinterest_status"] = head.status_code
            if head.status_code == 407:
                result["error"] = AUTH_MESSAGE
                return result
            result["pinterest_ok"] = head.status_code < 400
            if not result["pinterest_ok"]:
                result["warning"] = (
                    f"Pinterest ответил HTTP {head.status_code} "
                    f"(страница недоступна/блок/рейтлимит), но сетевая цепочка работает"
                )
                if logger:
                    logger.warning("Проверка прокси: %s", result["warning"])

        result["ok"] = True
        if logger:
            mode = "прямое соединение" if proxy is None else f"прокси {utils.mask_proxy(proxy)}"
            logger.info(
                "Проверка сети OK (%s): IP %s, %s мс, Pinterest HTTP %s",
                mode,
                result["exit_ip"],
                result["latency_ms"],
                result["pinterest_status"] if result["pinterest_status"] is not None else "нет ответа",
            )
        return result


def check_profile(profile_dir: Path, timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    try:
        proxy = utils.load_proxy(profile_dir)
    except utils.PortableError as exc:
        return {
            "profile": profile_dir.name,
            "proxy": "ошибка proxy.json",
            "ok": False,
            "exit_ip": None,
            "latency_ms": None,
            "pinterest_status": None,
            "error": str(exc),
            "direct": False,
        }
    result = check_proxy(proxy, timeout=timeout)
    result["profile"] = profile_dir.name
    return result


def _status_label(result: Dict[str, Any]) -> str:
    if not result.get("ok"):
        return "FAIL"
    return "OK" if result.get("pinterest_ok") else "PARTIAL"


def format_result(result: Dict[str, Any]) -> str:
    status = _status_label(result)
    latency = f"{result['latency_ms']} мс" if result.get("latency_ms") is not None else "—"
    return (
        f"{result.get('profile', '-')}: {status} | прокси {result.get('proxy', '—')} | "
        f"IP {result.get('exit_ip') or '—'} | задержка ipify {latency} | "
        f"Pinterest HTTP {result.get('pinterest_status') or '—'}"
        + (f" | ВНИМАНИЕ: {result['warning']}" if result.get("warning") else "")
        + (f" | ОШИБКА: {result['error']}" if result.get("error") else "")
    )


def iter_profiles() -> List[Path]:
    if not utils.PROFILES_DIR.exists():
        return []
    return sorted(p for p in utils.PROFILES_DIR.iterdir() if p.is_dir())


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Проверка прокси профилей: выходной IP и доступность Pinterest."
    )
    parser.add_argument("profile", nargs="?", help="Папка профиля или имя из profiles/")
    parser.add_argument("--all", action="store_true", help="Проверить все профили в profiles/")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Таймаут, сек (по умолчанию 7)")
    args = parser.parse_args(argv)

    if args.all:
        profiles = iter_profiles()
        if not profiles:
            print("Профили не найдены в profiles/")
            return 1
        print(f"{'Профиль':<16} {'Статус':<7} {'Прокси':<38} {'Выходной IP':<16} {'Задержка':<10} Pinterest")
        print("-" * 104)
        failures = 0
        for profile_dir in profiles:
            result = check_profile(profile_dir, timeout=args.timeout)
            if not result["ok"]:
                failures += 1
            print(
                f"{result['profile']:<16} {_status_label(result):<7} "
                f"{str(result.get('proxy', '—'))[:37]:<38} "
                f"{str(result.get('exit_ip') or '—'):<16} "
                f"{(str(result['latency_ms']) + ' мс') if result.get('latency_ms') is not None else '—':<10} "
                f"{result.get('pinterest_status') or '—'}"
            )
            if result.get("warning"):
                print(f"                   внимание: {result['warning']}")
            if result.get("error"):
                print(f"                   ошибка: {result['error']}")
        print()
        print(f"Итого: проверено {len(profiles)}, недоступно {failures}.")
        return 1 if failures else 0

    if not args.profile:
        parser.print_help()
        return 2

    candidate = Path(args.profile)
    profile_dir = candidate if candidate.exists() else utils.PROFILES_DIR / args.profile
    if not profile_dir.is_dir():
        print(f"[ОШИБКА] Профиль не найден: {args.profile}")
        return 2

    result = check_profile(profile_dir, timeout=args.timeout)
    print(format_result(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
