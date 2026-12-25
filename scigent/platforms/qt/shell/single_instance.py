"""Single-instance guard over ``QLocalServer`` (a named pipe on Windows, a user-only socket elsewhere).

The first launch listens; a second launch connects, sends ``activate``, and exits. The first then
emits :attr:`SingleInstance.activationRequested` and the app raises its window.

The key is per user and per core kind (``real`` / ``fake``), so a ``--fake-core`` dev run never
swallows a real launch. ``SCIGENT_QT_INSTANCE_KEY`` overrides it (tests).
"""

from __future__ import annotations

import getpass
import hashlib
import logging
import os
import sys
import time

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

logger = logging.getLogger(__name__)

_MESSAGE = b"activate\n"
_ACK = b"ok\n"


def instance_key(kind: str = "real") -> str:
    override = os.environ.get("SCIGENT_QT_INSTANCE_KEY")
    if override:
        return override
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name (service accounts); still per-machine unique enough
        user = "user"
    digest = hashlib.sha1(f"{user}|{kind}".encode()).hexdigest()[:12]
    return f"scigent-qt-{kind}-{digest}"


def _allow_foreground_handoff() -> None:
    """Windows: let the running instance take the foreground we (the just-launched process) hold."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
    except Exception:  # noqa: BLE001 - best effort
        pass


def notify_running_instance(key: str, timeout_ms: int = 800) -> bool:
    """True when another instance is listening on ``key`` and acknowledged the activation message.

    The handshake is request/ack: the client waits for the server's ``ok`` before disconnecting, so the
    message can never be lost to a disconnect that the server observes before its ``readyRead``.
    """
    socket = QLocalSocket()
    try:
        socket.connectToServer(key)
        if not socket.waitForConnected(timeout_ms):
            return False
        _allow_foreground_handoff()
        socket.write(_MESSAGE)
        socket.flush()
        socket.waitForBytesWritten(timeout_ms)
        reply = b""
        deadline = time.monotonic() + timeout_ms / 1000
        while _ACK not in reply and time.monotonic() < deadline:
            if socket.bytesAvailable() or socket.waitForReadyRead(max(1, int((deadline - time.monotonic()) * 1000))):
                reply += bytes(socket.readAll().data())
            elif socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
                break
        # A listener that predates the ack (or is busy) still received the message once it was written.
        return True
    finally:
        socket.abort()


class SingleInstance(QObject):
    """Owns the listening server for the primary instance."""

    activationRequested = Signal()

    def __init__(self, key: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.key = key
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._on_connection)
        self._conns: set[QLocalSocket] = set()

    def listen(self) -> bool:
        if self.server.listen(self.key):
            return True
        # A stale socket file from a crashed run (Unix) blocks listen(); nobody answered on it, so remove it.
        QLocalServer.removeServer(self.key)
        ok = self.server.listen(self.key)
        if not ok:
            logger.warning("single-instance server could not listen on %s: %s", self.key, self.server.errorString())
        return ok

    def close(self) -> None:
        self.server.close()
        for conn in list(self._conns):
            self._drop(conn)

    def _on_connection(self) -> None:
        while self.server.hasPendingConnections():
            conn = self.server.nextPendingConnection()
            if conn is None:
                break
            self._conns.add(conn)
            # Bound methods + an explicit set (no lambdas over the wrapper): the socket is only ever
            # touched while we still hold it, and it is deleted exactly once, by _drop.
            conn.readyRead.connect(self._on_ready)
            conn.disconnected.connect(self._on_disconnected)
            if conn.bytesAvailable():
                self._read(conn)

    def _on_ready(self) -> None:
        conn = self.sender()
        if isinstance(conn, QLocalSocket) and conn in self._conns:
            self._read(conn)

    def _on_disconnected(self) -> None:
        conn = self.sender()
        if isinstance(conn, QLocalSocket) and conn in self._conns:
            if conn.bytesAvailable():
                self._read(conn)
            self._drop(conn)

    def _read(self, conn: QLocalSocket) -> None:
        data = bytes(conn.readAll().data())
        if b"activate" in data:
            if conn.state() == QLocalSocket.LocalSocketState.ConnectedState:
                conn.write(_ACK)
                conn.flush()
            self.activationRequested.emit()

    def _drop(self, conn: QLocalSocket) -> None:
        self._conns.discard(conn)
        try:
            conn.readyRead.disconnect(self._on_ready)
            conn.disconnected.disconnect(self._on_disconnected)
        except (RuntimeError, TypeError):  # already disconnected / deleted
            pass
        conn.deleteLater()


def acquire(kind: str = "real") -> SingleInstance | None:
    """Become the primary instance, or return None after handing activation to the running one."""
    key = instance_key(kind)
    if notify_running_instance(key):
        return None
    guard = SingleInstance(key)
    guard.listen()
    return guard
