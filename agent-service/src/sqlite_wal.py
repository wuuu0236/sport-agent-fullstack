"""SQLite WAL 的「看门连接」——让 -wal 文件不会被并发打开/关闭竞态 unlink 掉。

**要解决的问题**（2026-12-06 实测定案）：WAL 模式下「最后一个连接关闭」时，SQLite 会把
`<db>-wal` 文件删掉。多个线程高频开/关短连接时，某个连接可能恰好在这个 unlink 窗口里
打开库——文件句柄还在（指向已删除的 inode），却拿不到可写的 WAL，于是建表或 INSERT 抛
`attempt to write a readonly database`（SQLITE_READONLY）。

它**不是锁冲突**，所以 `busy_timeout` 管不着；「出错重开连接」也只是碰运气（实测重试
3 次后，8 线程 × 10 条 × 8 轮里仍有约 1/3 的轮次失败）。

只要该库**始终有一条连接开着**，-wal 就不会被 unlink，这个窗口根本不存在。
对照实验（同负载）：无看门连接 2/8 轮报错，有看门连接 0/8 轮。

代价：每个库一个常驻文件句柄。本项目的库就两个（记忆库 + 暂存库），可以接受；
连接在进程退出时统一关闭，测试里换目录会各自建各自的。
"""
import atexit
import sqlite3
import threading

_KEEPERS = {}
_LOCK = threading.Lock()


def keeper(path):
    """取该库路径的常开连接（首次调用时建立并切到 WAL）。

    同时兼任「探活」：连接若被外部关掉（测试 monkeypatch 目录后重开新库），
    下次取用时重建，不会拿一条死连接占着位置。
    """
    key = str(path)
    with _LOCK:
        conn = _KEEPERS.get(key)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                _KEEPERS.pop(key, None)
        conn = sqlite3.connect(path, timeout=5.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass  # 别人正在切：切得成与否都不影响它「别让 -wal 被删」这个用途
        _KEEPERS[key] = conn
        return conn


def is_transient(e: BaseException) -> bool:
    """是否是**瞬时**的 SQLite 错误：WAL 被并发回收（readonly）/ 别人正持锁（locked）。

    这两种重开连接就可能好；权限不足、磁盘满之类重开多少次都一样，不该重试。
    """
    msg = str(e).lower()
    return "readonly" in msg or "locked" in msg


@atexit.register
def close_all():
    """退出时收掉看门连接（解释器关停阶段出错不该影响退出）。"""
    for conn in list(_KEEPERS.values()):
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    _KEEPERS.clear()
