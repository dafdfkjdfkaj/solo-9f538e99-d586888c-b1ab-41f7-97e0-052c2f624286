# 真空管签放台 —— 零第三方依赖镜像（仅 Python 标准库即可完整运行）。
# numpy 为可选加速后端：如需在镜像内启用，取消下面 pip 注释并在
# docker-compose.yml 把 STATION_BACKEND 改为 auto/numpy（见 requirements.txt）。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STATION_HOST=0.0.0.0 \
    STATION_PORTS=8000,8080 \
    STATION_STATE=/data/state.json \
    STATION_BACKEND=pure

WORKDIR /app

# 可选：numpy 向量化加速（默认纯标准库 PR-ADI 已满足 2s/64MiB 预算）
# COPY requirements.txt /app/requirements.txt
# RUN pip install --no-cache-dir -r /app/requirements.txt

# 应用代码（app/ 为 Python 包，web/ 为静态前端，scripts/ 为复现自测）
COPY app /app/app
COPY scripts /app/scripts

RUN mkdir -p /data

EXPOSE 8000 8080

HEALTHCHECK --interval=5s --timeout=3s --start-period=6s --retries=12 \
  CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "-m", "app.server"]
