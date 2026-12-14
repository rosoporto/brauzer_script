"""Локальный SOCKS5-мост: браузер -> 127.0.0.1:<порт> -> внешний SOCKS5 с авторизацией.

Firefox/Playwright не умеет socks5://login:password@host:port, поэтому launcher
для авторизованного SOCKS5 поднимает этот мост в фоновом потоке (daemon) и
передаёт браузеру socks5://127.0.0.1:<локальный_порт> без авторизации.

Протокол: RFC 1928 (SOCKS5) + RFC 1929 (Username/Password) со стороны внешнего
прокси. Поддерживаются ATYP 0x01 (IPv4), 0x03 (Domain Name — резолвинг на стороне
внешнего прокси, DNS не утекает локально) и 0x04 (IPv6), только CMD=CONNECT.

Безопасность: слушает строго 127.0.0.1, порт выделяет ОС (port=0) — параллельные
профили не конфликтуют. В лог пишется только факт запуска с маскировкой пароля:
SOCKS5 bridge started on 127.0.0.1:<port> -> socks5://user:***@ip:port.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import threading
from typing import Optional

HANDSHAKE_TIMEOUT = 20.0

logger = logging.getLogger("camoufox_portable.socks_bridge")


class LocalSocks5Bridge:
    """SOCKS5-прокси без авторизации на loopback, пробрасывающий трафик во
    внешний SOCKS5-прокси с логином и паролем."""

    def __init__(
        self,
        remote_host: str,
        remote_port: int,
        username: str,
        password: str,
        local_host: str = "127.0.0.1",
    ) -> None:
        self.remote_host = remote_host
        self.remote_port = int(remote_port)
        self.username = username
        self.password = password
        self.local_host = "127.0.0.1" if local_host == "localhost" else local_host

        u = username.encode("utf-8")
        p = password.encode("utf-8")
        if not (1 <= len(u) <= 255) or not (1 <= len(p) <= 255):
            raise ValueError("Логин и пароль SOCKS5 должны быть длиной 1–255 байт (RFC 1929).")
        if local_host not in ("127.0.0.1", "localhost"):
            raise ValueError(
                "Локальный SOCKS5-мост обязан слушать только loopback "
                f"(127.0.0.1/localhost), получено: {local_host!r}."
            )

        self.local_port: Optional[int] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._thread: Optional[threading.Thread] = None
        self._started_event = threading.Event()
        self._start_error: Optional[Exception] = None

    @property
    def local_url(self) -> str:
        return f"socks5://{self.local_host}:{self.local_port}"

    def start(self, timeout: float = 5.0) -> str:
        """Запускает мост в фоновом потоке и возвращает локальный URL прокси."""
        if self._thread and self._thread.is_alive():
            return self.local_url

        self._started_event.clear()
        self._start_error = None
        self._thread = threading.Thread(
            target=self._run_loop, name="LocalSocks5Bridge", daemon=True
        )
        self._thread.start()

        if not self._started_event.wait(timeout=timeout):
            raise TimeoutError("Не удалось запустить локальный SOCKS5-мост за отведённое время.")
        if self._start_error is not None:
            raise RuntimeError(
                f"Ошибка запуска локального SOCKS5-моста: {self._start_error}"
            ) from self._start_error

        logger.info(
            "SOCKS5 bridge started on %s:%s -> socks5://%s:***@%s:%s",
            self.local_host,
            self.local_port,
            self.username,
            self.remote_host,
            self.remote_port,
        )
        return self.local_url

    def stop(self) -> None:
        """Останавливает мост и освобождает порт. Безопасно вызывать повторно."""
        if self._loop is not None and self._loop.is_running():
            try:
                self._loop.call_soon_threadsafe(self._shutdown_async)
            except RuntimeError:
                pass  # loop уже закрыт
        if self._thread is not None:
            thread = self._thread
            thread.join(timeout=3.0)
            if thread.is_alive() and self._loop is not None and self._loop.is_running():
                # Второй шанс: loop мог не успеть обработать первый shutdown.
                try:
                    self._loop.call_soon_threadsafe(self._shutdown_async)
                except RuntimeError:
                    pass
                thread.join(timeout=2.0)
            if thread.is_alive():
                logger.error(
                    "SOCKS5 bridge thread did not finish (port %s may still be busy)",
                    self.local_port,
                )
                raise RuntimeError("SOCKS5-мост не завершился за отведённое время.")
            self._thread = None
        logger.info("SOCKS5 bridge stopped (port %s)", self.local_port)

    def __enter__(self) -> "LocalSocks5Bridge":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    # ------------------------------------------------------------------ loop

    def _shutdown_async(self) -> None:
        if self._loop is not None:
            self._loop.create_task(self._close_server())

    async def _close_server(self) -> None:
        if self._server is not None:
            self._server.close()
        # Сначала отменяем обработчиков: wait_closed() сервера может ждать
        # их завершения и без отмены не дождаться никогда.
        current = asyncio.current_task()
        for _pass in range(2):
            # Второй проход: задача соединения могла создаться уже во время
            # первой отмены (browser до последнего держит сокеты к мосту).
            tasks = [t for t in asyncio.all_tasks() if t is not current]
            if not tasks:
                break
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.0)
            except Exception:
                pass
        if self._loop is not None:
            self._loop.stop()

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._start_server())
            self._started_event.set()
            self._loop.run_forever()
        except Exception as exc:  # noqa: BLE001 — пробрасываем в start()
            self._start_error = exc
            self._started_event.set()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(self._loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    self._loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            except Exception:
                pass
            self._loop.close()

    async def _start_server(self) -> None:
        # port=0: ОС сама выделяет свободный порт на loopback.
        self._server = await asyncio.start_server(
            self._handle_client, host=self.local_host, port=0
        )
        self.local_port = self._server.sockets[0].getsockname()[1]

    # -------------------------------------------------------------- handler

    async def _handle_client(
        self, local_reader: asyncio.StreamReader, local_writer: asyncio.StreamWriter
    ) -> None:
        remote_reader: Optional[asyncio.StreamReader] = None
        remote_writer: Optional[asyncio.StreamWriter] = None
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                # 1. Рукопожатие с браузером: требуем метод «без авторизации» (0x00).
                header = await asyncio.wait_for(local_reader.readexactly(2), timeout=15)
                ver, nmethods = header[0], header[1]
                if ver != 0x05:
                    return
                methods = await local_reader.readexactly(nmethods)
                if 0x00 not in methods:
                    local_writer.write(b"\x05\xff")
                    await local_writer.drain()
                    return
                local_writer.write(b"\x05\x00")
                await local_writer.drain()

                # 2. Запрос CONNECT от браузера (VER, CMD, RSV, ATYP, DST.ADDR, DST.PORT).
                req_head = await asyncio.wait_for(local_reader.readexactly(4), timeout=15)
                ver, cmd, rsv, atyp = req_head
                failure_reply = b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00"
                if ver != 0x05 or cmd != 0x01 or rsv != 0:  # только TCP CONNECT
                    local_writer.write(failure_reply)
                    await local_writer.drain()
                    return

                raw_target = bytearray([atyp])
                if atyp == 0x01:  # IPv4
                    raw_target.extend(await local_reader.readexactly(4))
                elif atyp == 0x03:  # Domain Name — резолвит внешний прокси
                    len_b = await local_reader.readexactly(1)
                    raw_target.extend(len_b)
                    raw_target.extend(await local_reader.readexactly(len_b[0]))
                elif atyp == 0x04:  # IPv6
                    raw_target.extend(await local_reader.readexactly(16))
                else:
                    local_writer.write(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                    await local_writer.drain()
                    return
                raw_target.extend(await local_reader.readexactly(2))  # порт

                # 3. Соединение с внешним SOCKS5-прокси.
                remote_reader, remote_writer = await asyncio.wait_for(
                    asyncio.open_connection(self.remote_host, self.remote_port), timeout=10.0
                )
                remote_writer.write(b"\x05\x01\x02")  # предлагаем Username/Password
                await remote_writer.drain()
                srv_choice = await self._read_exact(remote_reader, 2)
                if srv_choice[0] != 0x05 or srv_choice[1] != 0x02:
                    # Предлагали только 0x02: любой иной выбор (включая непредложенный
                    # 0x00 «без авторизации») — отказ, а не молчаливая работа без пароля.
                    logger.error(
                        "Внешний SOCKS5-прокси не принял метод Username/Password "
                        "(выбран %s)",
                        srv_choice[1] if len(srv_choice) > 1 else "?",
                    )
                    local_writer.write(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
                    await local_writer.drain()
                    return
                # 4. RFC 1929 авторизация на внешнем прокси.
                u_bytes = self.username.encode("utf-8")
                p_bytes = self.password.encode("utf-8")
                remote_writer.write(
                    b"\x01"
                    + struct.pack("B", len(u_bytes))
                    + u_bytes
                    + struct.pack("B", len(p_bytes))
                    + p_bytes
                )
                await remote_writer.drain()
                auth_resp = await self._read_exact(remote_reader, 2)
                if auth_resp != b"\x01\x00":  # RFC 1929: версия 0x01, статус 0x00
                    logger.error(
                        "Ошибка авторизации на внешнем SOCKS5-прокси %s:%s",
                        self.remote_host,
                        self.remote_port,
                    )
                    local_writer.write(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
                    await local_writer.drain()
                    return
                # 5. CONNECT к цели на внешнем прокси; ответ пробрасываем браузеру как есть.
                remote_writer.write(b"\x05\x01\x00" + bytes(raw_target))
                await remote_writer.drain()
                srv_rep_head = await self._read_exact(remote_reader, 4)
                if srv_rep_head[0] != 0x05 or srv_rep_head[2] != 0 or srv_rep_head[3] not in (1, 3, 4):
                    local_writer.write(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
                    await local_writer.drain()
                    return
                rep_status, rep_atyp = srv_rep_head[1], srv_rep_head[3]
                rep_rest = bytearray()
                if rep_atyp == 0x01:
                    rep_rest.extend(await self._read_exact(remote_reader, 6))
                elif rep_atyp == 0x03:
                    len_b = await self._read_exact(remote_reader, 1)
                    rep_rest.extend(len_b)
                    rep_rest.extend(await self._read_exact(remote_reader, len_b[0] + 2))
                elif rep_atyp == 0x04:
                    rep_rest.extend(await self._read_exact(remote_reader, 18))
                local_writer.write(srv_rep_head + bytes(rep_rest))
                await local_writer.drain()
                if rep_status != 0x00:
                    return

            # 6. Прозрачный двунаправленный туннель. Завершение любого
            # направления (EOF/обрыв одной стороны) отменяет второе: иначе
            # задача обработчика висит до таймаута второй стороны.
            up = asyncio.ensure_future(self._pipe(local_reader, remote_writer))
            down = asyncio.ensure_future(self._pipe(remote_reader, local_writer))
            done, pending = await asyncio.wait(
                {up, down}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None and not isinstance(
                        exc, (ConnectionResetError, BrokenPipeError, OSError)
                    ):
                        logger.debug("pipe finished with %r", exc)
        except (
            asyncio.IncompleteReadError,
            ConnectionResetError,
            BrokenPipeError,
            asyncio.TimeoutError,
            OSError,
        ):
            pass
        finally:
            # Только синхронный close: await wait_closed() в отменяемой задаче
            # на Windows-proactor может не завершиться и держать поток моста
            # при остановке (pending task при выходе процесса).
            for writer in (local_writer, remote_writer):
                if writer is not None and not writer.is_closing():
                    try:
                        writer.close()
                    except (RuntimeError, OSError):
                        pass

    @staticmethod
    async def _read_exact(
        reader: asyncio.StreamReader, n: int, timeout: float = 10.0
    ) -> bytes:
        """readexactly с таймаутом: молчащий внешний прокси не должен держать
        обработчик бесконечно на любом этапе рукопожатия."""
        return await asyncio.wait_for(reader.readexactly(n), timeout=timeout)

    @staticmethod
    async def _pipe(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            if not writer.is_closing():
                try:
                    writer.write_eof()
                except (OSError, RuntimeError):
                    pass
