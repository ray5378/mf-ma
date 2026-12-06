# MF-MA：官方 Music Assistant 镜像 + MusicFlow 兼容 shim
#
# 与官方镜像的唯一差别：ENTRYPOINT 换成 mf-entrypoint.sh，在 MA 进程内、
# MA 启动前注入 ma_host.py 的 5 处补丁（流直通 / DIDL MIME / 关闭 MA 广告 /
# 关闭 Sendspin 广告 / Sendspin 强制 FLAC）。
#
# 构建：
#   docker build -t mf-ma:latest .                    # 跟随上游 latest
#   docker build --build-arg MA_IMAGE_TAG=2.10.15 -t mf-ma:2.10.15 .  # 需要钉版本时
# 发布由 .github/workflows/build.yml 推到 ghcr.io/<owner>/mf-ma（默认 latest）。
ARG MA_IMAGE_TAG=latest
FROM ghcr.io/music-assistant/server:${MA_IMAGE_TAG}

LABEL org.opencontainers.image.title="mf-ma" \
      org.opencontainers.image.description="Music Assistant server with MusicFlow pre-start compatibility shim" \
      org.opencontainers.image.source="https://github.com/ray5378/mf-ma" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    MF_SHIM_LOG_LEVEL=INFO

USER root
COPY mf-entrypoint.sh /usr/local/bin/mf-entrypoint.sh
COPY ma_host.py /ma_host.py
RUN chmod +x /usr/local/bin/mf-entrypoint.sh

# MA webserver 8095；aiosendspin 8927（MusicFlow 自己的 Sendspin 用 38927）。
EXPOSE 8095 8927
HEALTHCHECK --interval=15s --timeout=5s --retries=10 --start-period=45s \
  CMD python -c "import socket;socket.create_connection(('127.0.0.1',8095),3)"

# 官方 entrypoint.sh 由 CMD 传 --data-dir；这里给同样的默认值，保证 /data 持久化。
CMD ["--data-dir", "/data", "--cache-dir", "/data/.cache"]
ENTRYPOINT ["/usr/local/bin/mf-entrypoint.sh"]
