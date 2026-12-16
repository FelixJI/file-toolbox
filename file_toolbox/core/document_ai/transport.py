"""单次 HTTP 传输：标准库 http.client，仅在显式请求时导入；不跟随重定向、不使用环境代理。

只有调用线程本身发包：连接后发送前、分块发送与分块读取之间都检查取消和总超时。
看门狗线程只轮询取消/截止时间并关闭套接字，让阻塞的读写立即失败，结束时被 join，
不遗留后台任务。DNS 解析由标准库同步完成，无法中断；解析后仍先检查再决定是否发送。
"""

from __future__ import annotations

import contextlib
import errno
import select
import socket
import ssl
import time
from collections.abc import Callable, Mapping
from http.client import (
    HTTPConnection,
    HTTPException,
    HTTPResponse,
    HTTPSConnection,
    RemoteDisconnected,
)
from threading import Event, Thread
from urllib.parse import urlsplit

from .errors import (
    DocumentAIError,
    InvalidResponse,
    RequestCancelled,
    RequestTimeout,
    ServiceUnavailable,
)

Cancel = Callable[[], bool]
_POLL_SECONDS = 0.05
_CHUNK = 16384
_PENDING = {0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY}


class _Watchdog:
    """轮询取消与截止时间；触发后关闭套接字，令调用线程的阻塞读写立即失败。"""

    def __init__(self, cancel: Cancel | None, deadline: float) -> None:
        self._cancel, self._deadline = cancel, deadline
        self.done = Event()
        self.reason: DocumentAIError | None = None
        self._socket: socket.socket | None = None
        self._thread = Thread(target=self._run, name="document-ai-watchdog", daemon=True)

    def reason_now(self) -> DocumentAIError | None:
        try:
            if self._cancel is not None and self._cancel():
                return RequestCancelled()
        except Exception:
            return RequestCancelled()  # 取消回调本身出错按取消处理，不透出其异常
        if time.monotonic() >= self._deadline:
            return RequestTimeout()
        return None

    def start(self, sock: socket.socket) -> None:
        self._socket = sock
        self._thread.start()

    def stop(self) -> None:
        self.done.set()
        if self._thread.is_alive():
            self._thread.join(2.0)

    def _run(self) -> None:
        while not self.done.wait(_POLL_SECONDS):
            reason = self.reason_now()
            if reason is None:
                continue
            self.reason = reason
            self.done.set()
            sock = self._socket
            if sock is not None:
                _shutdown(sock)
            return


def _shutdown(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _classify(error: BaseException) -> DocumentAIError:
    if isinstance(error, TimeoutError):
        return RequestTimeout()
    if isinstance(error, RemoteDisconnected):
        return ServiceUnavailable()
    if isinstance(error, HTTPException):
        return InvalidResponse("服务返回了无法解析的响应")
    return ServiceUnavailable()


def _read(response: HTTPResponse, max_bytes: int, check: Callable[[], None]) -> bytes:
    length = response.length
    if length is not None and length > max_bytes:
        raise InvalidResponse("响应超过大小上限")
    chunks: list[bytes] = []
    total = 0
    while chunk := response.read1(_CHUNK):
        check()
        total += len(chunk)
        if total > max_bytes:
            raise InvalidResponse("响应超过大小上限")
        chunks.append(chunk)
    check()  # 断流可能是看门狗关闭了套接字：先报取消或超时
    if length is not None and total < length:
        raise InvalidResponse("响应在 Content-Length 之前中断")
    return b"".join(chunks)


def _connect(host: str, port: int, deadline: float, check: Callable[[], None]) -> socket.socket:
    """DNS（标准库同步，不可中断）后用非阻塞 TCP connect，按取消/截止时间轮询。"""
    last_error: OSError | None = None
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        check()  # DNS 等待之后：已取消或超时则不再建连
        sock = socket.socket(family, kind, proto)
        try:
            sock.setblocking(False)
            code = sock.connect_ex(address)
            if code not in _PENDING:
                raise OSError(code, "connect 失败")
            while code:
                check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RequestTimeout()
                # Windows 通过异常集合通知连接被拒，其他平台可能只报告可写。
                _, writable, exceptional = select.select(
                    [], [sock], [sock], min(remaining, _POLL_SECONDS)
                )
                if writable or exceptional:
                    break
            error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if error:
                raise OSError(error, "connect 失败")
            sock.setblocking(True)
            return sock
        except OSError as error:
            sock.close()
            last_error = error
        except BaseException:
            sock.close()
            raise
    raise last_error or ServiceUnavailable()


def _start_tls(
    sock: socket.socket,
    context: ssl.SSLContext,
    hostname: str,
    check: Callable[[], None],
) -> socket.socket:
    """非阻塞握手，避免 Windows 上 shutdown 不能及时中断阻塞的 TLS 握手。"""
    sock.setblocking(False)
    try:
        secure = context.wrap_socket(sock, server_hostname=hostname, do_handshake_on_connect=False)
    finally:
        sock.close()  # wrap_socket 成功时底层句柄已转交给 secure
    try:
        while True:
            check()
            try:
                secure.do_handshake()
                return secure
            except ssl.SSLWantReadError:
                select.select([secure], [], [], _POLL_SECONDS)
            except ssl.SSLWantWriteError:
                select.select([], [secure], [], _POLL_SECONDS)
    except BaseException:
        secure.close()
        raise


def exchange(
    url: str,
    *,
    method: str,
    body: bytes | None,
    headers: Mapping[str, str],
    timeout: float,
    cancel: Cancel | None,
    max_bytes: int,
) -> tuple[int, bytes]:
    """返回 (HTTP 状态码, 正文)；非 2xx 只返回状态码，不读取正文。"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    context = None
    connection: HTTPConnection
    if parts.scheme == "https":
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        connection = HTTPSConnection(host, parts.port, timeout=timeout, context=context)
    else:
        connection = HTTPConnection(host, parts.port, timeout=timeout)
    deadline = time.monotonic() + timeout
    watchdog = _Watchdog(cancel, deadline)

    def check() -> None:
        reason = watchdog.reason or watchdog.reason_now()
        if reason is not None:
            raise reason

    try:
        check()
        sock = _connect(host, connection.port, deadline, check)
        if context is not None:
            sock = _start_tls(sock, context, host, check)
        connection.sock = sock
        watchdog.start(sock)
        check()  # 连接/握手之后、发送之前：取消或超时则绝不发出文档
        sock.settimeout(max(deadline - time.monotonic(), 0.001))
        connection.putrequest(method, parts.path or "/")
        for name, value in headers.items():
            connection.putheader(name, value)
        if body is not None:
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders()
        for offset in range(0, len(body or b""), _CHUNK):
            check()
            connection.send((body or b"")[offset : offset + _CHUNK])
        check()
        response = connection.getresponse()
        with response:  # 非 2xx 与超限时也释放响应持有的套接字（Connection: close）
            status = response.status
            if not 200 <= status < 300:
                return status, b""
            data = _read(response, max_bytes, check)
        check()  # 响应已完整读取时仍再次核对取消与超时
        return status, data
    except DocumentAIError:
        raise
    except (OSError, HTTPException, ValueError) as error:
        if watchdog.reason is not None:
            raise watchdog.reason from None
        raise _classify(error) from None
    finally:
        watchdog.stop()
        connection.close()


__all__ = ["Cancel", "exchange"]
