# 云服务器选型 Agent
#
# 基础镜像用 slim：整包只在 CLI/HTTP 上运行，不需要编译工具链。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 先装依赖再拷代码：代码改动不会让依赖层缓存失效
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 浏览器抓取需要 Chromium 与系统库；截图能力依赖它。
# --with-deps 会一并装上 Chromium 需要的字体与 libnss 等。
RUN pip install --no-cache-dir playwright && \
    playwright install --with-deps chromium

COPY cloud_advisor ./cloud_advisor
COPY config ./config
COPY tests ./tests

# 证据库与导出报告写在这里；用 volume 挂载可持久化
ENV DATA_DIR=/app/data
RUN mkdir -p /app/data

# 默认起 HTTP 服务；跑一次性研究用：
#   docker run --rm cloud-advisor python -m cloud_advisor.cli research "..."
EXPOSE 8077

CMD ["python", "-m", "cloud_advisor.cli", "serve", "--host", "0.0.0.0", "--port", "8077"]
