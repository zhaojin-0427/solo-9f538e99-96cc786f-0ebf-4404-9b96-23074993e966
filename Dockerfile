FROM python:3.11-slim

# 运行时环境：不写字节码、不缓存 pip；数据目录挂载到 /data
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    APNG_DATA_DIR=/data \
    MALLOC_ARENA_MAX=2 \
    PORT=8000

WORKDIR /app

# 先装依赖（利用 Docker 层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码与随附样片脚本/自测
COPY app ./app
COPY scripts ./scripts
COPY tests ./tests
COPY README.md ./README.md

RUN mkdir -p /data

EXPOSE 8000

# 单 worker + gthread 多线程：帧处理是 CPU/内存型顺序任务，单进程即可把 RSS 压在预算内；
# 每帧还原结果落盘，进程内不缓存全部帧。
CMD ["gunicorn", "-k", "gthread", "-w", "1", "--threads", "4", "-b", "0.0.0.0:8000", \
     "--timeout", "600", "--graceful-timeout", "30", "app.server:app"]
