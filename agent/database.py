"""每个请求线程持有自己的 SQLite 连接，不在线程之间共享连接对象。"""
import threading


class ThreadLocalDatabase:
    @property
    def _conn(self):
        local = getattr(self, "_connection_local", None)
        return getattr(local, "connection", None) if local else None

    @_conn.setter
    def _conn(self, connection):
        if not hasattr(self, "_connection_local"):
            self._connection_local = threading.local()
        self._connection_local.connection = connection

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
