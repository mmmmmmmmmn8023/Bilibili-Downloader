# ---- 阶段 1：构建依赖 ----
FROM python:3.13-slim AS builder

WORKDIR /app

# 仅先拷贝依赖清单，利用层缓存；安装到独立前缀便于整体拷贝
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt


# ---- 阶段 2：运行镜像 ----
FROM python:3.13-slim AS runtime

# Linux 下由 bilibili.py 自动回退到 PATH 中的 ffmpeg（明确来源为系统 apt）
# tzdata 必需：TZ=Asia/Shanghai 命名时区依赖 /usr/share/zoneinfo，
# slim 镜像默认没有，缺它则 time.localtime() 静默回退 UTC。
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# 兜底：即使 compose 未注入 TZ，容器内也用北京时间
ENV TZ=Asia/Shanghai

# 把 builder 阶段装好的依赖合并进系统路径
COPY --from=builder /install /usr/local

WORKDIR /app

# 仅拷贝运行时必需的代码，其余由 .dockerignore 排除
COPY server.py bilibili.py db.py cloudsync.py ./
COPY static/ ./static/

# 以非 root 用户运行：容器一旦被攻破，攻击者无法直接取得宿主挂载目录的 root 权限。
# 挂载目录（downloads/logs/bypy 及 config.json/bili_history.db）由部署脚本 pre-chown 给 UID 10001。
RUN useradd -m -u 10001 -s /bin/bash appuser && \
    mkdir -p /app/downloads /app/logs /app/.bypy && \
    chown -R appuser:appuser /app
USER appuser

EXPOSE 8000
CMD ["python", "server.py"]
