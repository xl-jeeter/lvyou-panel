FROM python:3.12-slim

WORKDIR /app

# 数据目录必须与 docker-compose 挂载的 /data 一致，否则数据写在容器内会丢失
ENV DATA_DIR=/data

RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    fastapi==0.115.6 uvicorn[standard]==0.34.0 aiohttp==3.11.11 cryptography==44.0.0 \
    aiosqlite==0.20.0 jinja2==3.1.5 python-multipart==0.0.18

COPY app/ ./app/

VOLUME ["/data"]

EXPOSE 34567

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "34567"]
