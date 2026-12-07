FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC

WORKDIR /srv

# 先装依赖（利用层缓存）；psycopg[binary] 自带 libpq，无需系统 PostgreSQL 客户端
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用代码
COPY . .

EXPOSE 8000

# 单进程：后台复制/切换线程与进程内状态在同一进程内协调；
# 数据库任务表 + 事务保证多实例下的正确性，这里演示场景使用单 worker。
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
