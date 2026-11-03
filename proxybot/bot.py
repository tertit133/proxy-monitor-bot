#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import configparser
import html
import ipaddress
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, Message
from aiogram.utils.token import TokenValidationError
from aiohttp_socks import ProxyConnectionError, ProxyConnector, ProxyError, ProxyType

log = logging.getLogger("proxybot")

DEFAULT_CONFIG = Path(__file__).resolve().parent / "config.ini"
CHECK_URLS = ("https://api.ipify.org", "https://checkip.amazonaws.com", "https://icanhazip.com")
PROXY_TYPES = {
    "http": ProxyType.HTTP,
    "https": ProxyType.HTTP,
    "socks4": ProxyType.SOCKS4,
    "socks4a": ProxyType.SOCKS4,
    "socks5": ProxyType.SOCKS5,
    "socks5h": ProxyType.SOCKS5,
    "socks": ProxyType.SOCKS5,
}
URL_SCHEMES = {ProxyType.HTTP: "http", ProxyType.SOCKS4: "socks4", ProxyType.SOCKS5: "socks5"}


class ConfigError(Exception):
    pass


@dataclass
class Proxy:
    name: str
    scheme: str
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def type(self) -> ProxyType:
        return PROXY_TYPES[self.scheme]

    def connector(self) -> ProxyConnector:
        return ProxyConnector(
            host=self.host,
            port=self.port,
            proxy_type=self.type,
            username=self.username,
            password=self.password,
            rdns=True if self.scheme == "socks4a" else None,
        )

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def label(self) -> str:
        return f"{self.name} ({self.address})" if self.name else self.address

    def describe(self) -> str:
        auth = " (с логином)" if self.username else ""
        return f"{self.scheme}://{self.address}{auth}"


@dataclass
class Config:
    token: str
    chat_ids: list[int]
    bot_proxy: Proxy | None
    tz: ZoneInfo
    times: list[dtime]
    timeout: float
    attempts: int
    proxies: list[Proxy]


@dataclass
class CheckResult:
    proxy: Proxy
    ok: bool
    latency: float = 0.0
    error: str = ""


HOSTPORT_RE = re.compile(r"[^\s:@/]+:\d{1,5}")


def _looks_like_host(value: str) -> bool:
    return "." in value or value == "localhost"


def _split_credentials(value: str) -> tuple[str, str]:
    creds, hostport = value.rsplit("@", 1)
    candidates = [(hostport, creds), tuple(value.split("@", 1))]
    for hp, cr in candidates:
        if HOSTPORT_RE.fullmatch(hp) and _looks_like_host(hp.rsplit(":", 1)[0]):
            return hp, cr
    for hp, cr in candidates:
        if HOSTPORT_RE.fullmatch(hp):
            return hp, cr
    raise ValueError


def parse_proxy(name: str, raw: str) -> Proxy:
    value = raw.strip()
    where = f"прокси «{name}» ({value})" if name else f"прокси «{value}»"
    scheme = "http"
    if m := re.match(r"([a-zA-Z0-9]+)://", value):
        scheme, value = m.group(1).lower(), value[m.end():]
    if scheme not in PROXY_TYPES:
        raise ConfigError(f"{where}: неизвестный тип «{scheme}» (бывают http, https, socks4, socks5)")
    value = value.rstrip("/")
    host = port = user = password = None
    try:
        if "@" in value:
            try:
                hostport, creds = _split_credentials(value)
                user, _, password = creds.partition(":")
                host, port = hostport.rsplit(":", 1)
            except ValueError:
                pass
        if host is None:
            parts = value.split(":")
            if len(parts) == 2:
                host, port = parts
            elif len(parts) >= 4 and parts[1].isdigit() and _looks_like_host(parts[0]):
                host, port, user, password = parts[0], parts[1], parts[2], ":".join(parts[3:])
            elif len(parts) >= 4 and parts[-1].isdigit() and _looks_like_host(parts[-2]):
                user, password, host, port = parts[0], ":".join(parts[1:-2]), parts[-2], parts[-1]
            elif len(parts) >= 4 and parts[1].isdigit():
                host, port, user, password = parts[0], parts[1], parts[2], ":".join(parts[3:])
            else:
                raise ValueError
        if not host or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError
    except ValueError:
        raise ConfigError(
            f"{where}: не удалось разобрать адрес. Пример правильной записи: http://логин:пароль@1.2.3.4:8000"
        ) from None
    return Proxy(name, scheme, host, int(port), user or None, password or None)


def load_config(path: Path) -> Config:
    if not path.is_file():
        raise ConfigError(f"не найден файл {path}")
    parser = configparser.ConfigParser(delimiters=("=",), interpolation=None, allow_no_value=True)
    parser.optionxform = str
    try:
        parser.read(path, encoding="utf-8-sig")
    except configparser.DuplicateOptionError as e:
        raise ConfigError(f"в разделе [{e.section}] дважды встречается «{e.option}» — уберите повтор") from None
    except configparser.Error as e:
        raise ConfigError(str(e)) from None
    for section in parser.sections():
        for key, value in parser.items(section):
            if value is None and section != "proxies":
                raise ConfigError(f"в разделе [{section}] строка «{key}» без знака «=»")

    def get(section: str, key: str, default: str = "") -> str:
        return (parser.get(section, key, fallback=default) or "").strip()

    try:
        chat_ids = [int(x) for x in re.split(r"[,;\s]+", get("telegram", "chat_ids")) if x]
    except ValueError:
        raise ConfigError("chat_ids: укажите ID чатов числами через запятую, например: 123456789, -1001234567890") from None

    bot_proxy = parse_proxy("proxy в [telegram]", get("telegram", "proxy")) if get("telegram", "proxy") else None

    tz_name = get("schedule", "timezone") or "Europe/Moscow"
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(
            f"неизвестный часовой пояс «{tz_name}». Примеры: Europe/Moscow, Europe/Samara, Asia/Yekaterinburg, Asia/Novosibirsk"
        ) from None

    times = set()
    for item in re.split(r"[,;\s]+", get("schedule", "times", "08:00, 14:00, 18:00, 20:00")):
        if not item:
            continue
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})(?::(\d{2}))?", item)
        try:
            times.add(dtime(int(m[1]), int(m[2]), int(m[3] or 0)))
        except (TypeError, ValueError):
            raise ConfigError(f"times: не понял время «{item}». Пишите так: 08:00, 14:00, 18:00, 20:00") from None

    try:
        timeout = float(get("check", "timeout", "10"))
        attempts = int(get("check", "attempts", "3"))
    except ValueError:
        raise ConfigError("timeout и attempts в разделе [check] должны быть числами") from None
    if timeout <= 0 or attempts < 1:
        raise ConfigError("timeout должен быть больше 0, attempts — не меньше 1")

    proxies = []
    if parser.has_section("proxies"):
        for key, value in parser.items("proxies"):
            if value is None:
                proxies.append(parse_proxy("", key))
            elif not value.strip():
                raise ConfigError(f"прокси «{key}»: не указан адрес")
            else:
                proxies.append(parse_proxy(key, value))

    return Config(
        token=get("telegram", "token"),
        chat_ids=chat_ids,
        bot_proxy=bot_proxy,
        tz=tz,
        times=sorted(times),
        timeout=timeout,
        attempts=attempts,
        proxies=proxies,
    )


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def describe_error(exc: BaseException) -> str:
    chain, e = [], exc
    while e is not None and len(chain) < 6:
        chain.append(e)
        e = e.__cause__ or e.__context__
    for e in chain:
        if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
            return "таймаут"
        if isinstance(e, ProxyError):
            if getattr(e, "error_code", None) == 407 or "authentication" in str(e).lower():
                return "неверный логин/пароль"
            return "ошибка прокси: " + re.sub(r"[^\x20-\x7e]", "?", str(e))[:60]
        if isinstance(e, ProxyConnectionError):
            return "прокси недоступен"
    if isinstance(exc, (aiohttp.ClientError, OSError, EOFError)):
        return "обрыв соединения"
    return type(exc).__name__


async def check_proxy(proxy: Proxy, timeout: float, attempts: int) -> CheckResult:
    error = "нет ответа"
    for attempt in range(attempts):
        url = CHECK_URLS[attempt % len(CHECK_URLS)]
        started = time.perf_counter()
        try:
            async with aiohttp.ClientSession(
                connector=proxy.connector(), timeout=aiohttp.ClientTimeout(total=timeout)
            ) as session:
                async with session.get(url, headers={"User-Agent": "curl/8.5.0"}) as resp:
                    body = (await resp.text(errors="replace")).strip()
                    if resp.status == 200 and _is_ip(body):
                        return CheckResult(proxy, True, latency=time.perf_counter() - started)
                    error = "некорректный ответ" if resp.status == 200 else f"ответ HTTP {resp.status}"
        except Exception as e:
            error = describe_error(e)
            log.debug("%s: попытка %d — %r", proxy.name, attempt + 1, e)
    return CheckResult(proxy, False, error=error)


async def check_all(cfg: Config) -> list[CheckResult]:
    results = list(await asyncio.gather(*(check_proxy(p, cfg.timeout, cfg.attempts) for p in cfg.proxies)))
    failed = "".join(f"; OFF {r.proxy.label}: {r.error}" for r in results if not r.ok)
    log.info("Проверка: работают %d из %d%s", sum(r.ok for r in results), len(results), failed)
    return results


def format_times(times: list[dtime]) -> str:
    return ", ".join(t.strftime("%H:%M:%S" if t.second else "%H:%M") for t in times) or "—"


def format_latency(seconds: float) -> str:
    return f"{seconds * 1000:.0f} мс" if seconds < 1 else f"{seconds:.1f} с"


def format_report(results: list[CheckResult], cfg: Config) -> str:
    lines = [f"<b>📊 Статус прокси</b> · {datetime.now(cfg.tz):%d.%m.%Y %H:%M}", ""]
    if not results:
        return "\n".join(lines + ["Список прокси пуст — добавьте прокси в config.ini"])
    for r in results:
        name = f"{html.escape(r.proxy.name)}: " if r.proxy.name else ""
        status = f"<b>ON</b> ({format_latency(r.latency)})" if r.ok else f"<b>OFF</b> ({html.escape(r.error)})"
        lines.append(f"{'🟢' if r.ok else '🔴'} {name}<code>{html.escape(r.proxy.address)}</code> — {status}")
    ok = sum(r.ok for r in results)
    if ok == len(results):
        summary = "✅ Все прокси работают"
    elif ok == 0:
        summary = "🚨 Не работает ни один прокси"
    else:
        summary = f"⚠️ Работают {ok} из {len(results)}"
    return "\n".join(lines + ["", summary])


def to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def make_session(proxy: Proxy | None) -> AiohttpSession | None:
    if proxy is None:
        return None
    url = f"{URL_SCHEMES[proxy.type]}://{proxy.host}:{proxy.port}"
    if proxy.username:
        return AiohttpSession(proxy=(url, aiohttp.BasicAuth(proxy.username, proxy.password or "")))
    return AiohttpSession(proxy=url)


async def broadcast(bot: Bot, chat_ids: list[int], text: str) -> None:
    for chat_id in chat_ids:
        for attempt in range(1, 4):
            try:
                await bot.send_message(chat_id, text)
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
            except TelegramNetworkError as e:
                log.warning("Нет связи с Telegram (чат %s, попытка %d): %s", chat_id, attempt, e)
                await asyncio.sleep(10)
            except TelegramAPIError as e:
                log.error(
                    "Не удалось отправить сообщение в чат %s: %s. Проверьте chat_ids и что вы написали боту /start",
                    chat_id, e,
                )
                break


def next_run(now: datetime, times: list[dtime]) -> datetime:
    for day in (0, 1):
        date = (now + timedelta(days=day)).date()
        for t in times:
            candidate = datetime.combine(date, t, tzinfo=now.tzinfo)
            if candidate > now:
                return candidate
    raise ValueError("расписание пустое")


async def schedule_loop(bot: Bot, cfg: Config) -> None:
    while True:
        target = next_run(datetime.now(cfg.tz), cfg.times)
        log.info("Следующий отчёт: %s", target.strftime("%d.%m.%Y %H:%M:%S %Z"))
        while (left := target.timestamp() - time.time()) > 0:
            await asyncio.sleep(min(left, 30))
        try:
            await broadcast(bot, cfg.chat_ids, format_report(await check_all(cfg), cfg))
        except Exception:
            log.exception("Ошибка при отправке отчёта")


def build_dispatcher(cfg: Config) -> Dispatcher:
    dp = Dispatcher()
    allowed = set(cfg.chat_ids)

    async def deny(message: Message) -> None:
        await message.answer(
            f"⛔ Нет доступа.\nID этого чата: <code>{message.chat.id}</code>\n"
            "Впишите его в config.ini (параметр chat_ids) и перезапустите бота."
        )

    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        lines = ["👋 Бот мониторинга прокси", "", f"ID этого чата: <code>{message.chat.id}</code>", ""]
        if message.chat.id in allowed:
            lines += [
                f"Отчёты приходят в {format_times(cfg.times)} ({cfg.tz.key}).",
                "",
                "/check — проверить прокси прямо сейчас",
                "/proxies — список прокси",
            ]
        else:
            lines.append("Чтобы получать отчёты, впишите этот ID в config.ini (параметр chat_ids) и перезапустите бота.")
        await message.answer("\n".join(lines))

    @dp.message(Command("check"))
    async def cmd_check(message: Message) -> None:
        if message.chat.id not in allowed:
            return await deny(message)
        wait = await message.answer(f"⏳ Проверяю прокси (до {cfg.timeout * cfg.attempts:.0f} с)…")
        await wait.edit_text(format_report(await check_all(cfg), cfg))

    @dp.message(Command("proxies"))
    async def cmd_proxies(message: Message) -> None:
        if message.chat.id not in allowed:
            return await deny(message)
        lines = [f"<b>📋 Прокси в мониторинге: {len(cfg.proxies)}</b>", ""]
        lines += [
            f"{i}. " + (f"<b>{html.escape(p.name)}</b> — " if p.name else "") + f"<code>{html.escape(p.describe())}</code>"
            for i, p in enumerate(cfg.proxies, 1)
        ]
        lines += ["", f"Отчёты: {format_times(cfg.times)} ({cfg.tz.key})"]
        await message.answer("\n".join(lines))

    return dp


async def run_bot(cfg: Config, session: AiohttpSession | None = None) -> None:
    bot = Bot(
        cfg.token,
        session=session or make_session(cfg.bot_proxy),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    scheduler = None
    try:
        me = await bot.get_me()
        log.info(
            "Бот @%s запущен. Прокси: %d, отчёты: %s (%s), получатели: %s",
            me.username, len(cfg.proxies), format_times(cfg.times), cfg.tz.key, cfg.chat_ids or "не указаны",
        )
        try:
            await bot.set_my_commands([
                BotCommand(command="check", description="Проверить прокси сейчас"),
                BotCommand(command="proxies", description="Список прокси"),
                BotCommand(command="start", description="Информация и ID чата"),
            ])
        except TelegramAPIError as e:
            log.warning("Не удалось установить меню команд: %s", e)

        if not cfg.chat_ids:
            log.warning("chat_ids не заполнен — отчёты отправлять некому. Напишите боту /start, чтобы узнать свой ID")
        else:
            await broadcast(
                bot, cfg.chat_ids,
                f"🤖 Бот запущен\nОтчёты: {format_times(cfg.times)} ({cfg.tz.key})\n"
                f"Прокси в мониторинге: {len(cfg.proxies)}\n\n/check — проверить прямо сейчас",
            )
            if cfg.times:
                scheduler = asyncio.create_task(schedule_loop(bot, cfg))
            else:
                log.warning("times пуст — плановых отчётов не будет")

        await build_dispatcher(cfg).start_polling(bot)
    finally:
        if scheduler:
            scheduler.cancel()
        await bot.session.close()


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Telegram-бот мониторинга прокси")
    ap.add_argument("--check", action="store_true", help="один раз проверить прокси и вывести результат в консоль")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="путь к файлу настроек (по умолчанию config.ini)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        log.error("Ошибка в настройках: %s", e)
        sys.exit(1)

    if args.check:
        print(to_plain(format_report(asyncio.run(check_all(cfg)), cfg)))
        return

    if not cfg.token:
        log.error("Не указан token в разделе [telegram] файла %s", args.config)
        sys.exit(1)
    try:
        asyncio.run(run_bot(cfg))
    except (TokenValidationError, TelegramUnauthorizedError):
        log.error("Неверный token бота — скопируйте его заново из @BotFather")
        sys.exit(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
