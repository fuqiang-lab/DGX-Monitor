# dgx-monitor — DGX Spark 集群监控仪表盘
# 基于 slim Python，安装运行时依赖与 openssh-client（SSH 别名免密回退需要系统 ssh）
FROM python:3.11-slim

# ssh.py 的 _exec_system 走系统 ssh（alias 免密回退），必须安装客户端
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先拷贝依赖清单，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码（config.json 含敏感信息，不入镜像，见 .dockerignore + docker-compose 挂载）
COPY . .

# 容器入口：修正挂载 SSH 权限 + 合并 NVIDIA Sync 别名（见 docker-entrypoint.sh）
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

EXPOSE 5000

# 健康检查走静态页 /（/api/* 在配置 auth.token 后需 Bearer 认证，不适合做健康探测）
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/', timeout=3)" || exit 1

# 容器内必须监听 0.0.0.0 才能对外映射；端口取 config.json 的 listen.port（默认 5000）
CMD ["python", "app.py", "--host", "0.0.0.0"]
