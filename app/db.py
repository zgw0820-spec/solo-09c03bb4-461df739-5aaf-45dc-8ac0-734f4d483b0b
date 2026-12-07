"""数据库连接辅助。

每个请求 / 每个后台工作线程使用独立的 psycopg 连接，不跨线程共享。
"""
import os
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://hb:hbpass_demo@db:5432/heartbeat_demo",
)


def open_conn():
    """打开一个字典行、UTC 时区的连接（事务由调用方控制）。"""
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
    conn.execute("SET TIME ZONE 'UTC'")
    return conn


@contextmanager
def get_conn():
    """短事务上下文：正常退出提交，异常回滚并关闭。"""
    conn = open_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
