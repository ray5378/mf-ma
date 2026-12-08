# MF-MA：官方 Music Assistant 镜像 + MusicFlow 兼容 shim
#
# 与官方镜像的差别：
#   1. ENTRYPOINT 换成 mf-entrypoint.sh，在 MA 进程内、MA 启动前注入 ma_host.py
#      的兼容补丁（流直通 / DIDL MIME / 关闭 MA 广告 / 关闭 Sendspin 广告 /
#      Sendspin 强制 FLAC / 组成员命令过滤 / AirPlay 提前量 / 版本信息页）；
#   2. 多阶段构建从仓库 .git 读出版本号与 commit，写入 /etc/mf-ma-version.env，
#      供 shim 的 `/mf/version` 页面展示（不需要 CI 传 build-arg）。
#
# 构建：
#   docker build -t mf-ma:latest .                    # 跟随上游 latest
#   docker build --build-arg MA_IMAGE_TAG=2.10.15 -t mf-ma:2.10.15 .  # 需要钉版本时
# 发布由 .github/workflows/build.yml 推到 ghcr.io/<owner>/mf-ma（默认 latest）。

# 全局 build-arg：默认跟随官方 MA latest；钉版本时 --build-arg MA_IMAGE_TAG=2.10.15
ARG MA_IMAGE_TAG=latest

# ---------------- 版本提取阶段 ----------------
# 从构建上下文的 .git 读 tag/commit，生成 KEY=VALUE 环境文件；最终镜像只 COPY
# 这一个文件，不把 .git 带进运行镜像。
FROM alpine:3.20 AS version
ARG MA_IMAGE_TAG
RUN apk add --no-cache git >/dev/null 2>&1
WORKDIR /src
# 整个上下文很小（几个脚本 + .git），全 COPY 以容忍「无 .git」的 tarball 构建。
COPY . /src
RUN set -eu; \
    if [ -d /src/.git ]; then \
      git config --global --add safe.directory /src; \
      COMMIT="$(git rev-parse HEAD)"; \
      SHORT="$(git rev-parse --short HEAD)"; \
      VERSION="$(git describe --tags --always 2>/dev/null || echo "$SHORT")"; \
      if [ "$VERSION" = "$SHORT" ]; then \
        git fetch --unshallow --tags --force --quiet 2>/dev/null || git fetch --tags --force --quiet 2>/dev/null || true; \
        VERSION="$(git describe --tags --always 2>/dev/null || echo "$SHORT")"; \
      fi; \
    else \
      COMMIT="unknown"; SHORT="unknown"; VERSION="dev"; \
    fi; \
    DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"; \
    { \
      echo "MF_MA_VERSION=$VERSION"; \
      echo "MF_MA_COMMIT=$COMMIT"; \
      echo "MF_MA_COMMIT_SHORT=$SHORT"; \
      echo "MF_MA_BUILD_DATE=$DATE"; \
      echo "MF_MA_MA_TAG=${MA_IMAGE_TAG}"; \
    } > /mf-ma-version.env; \
    cat /mf-ma-version.env

# ---------------- 运行镜像 ----------------
FROM ghcr.io/music-assistant/server:${MA_IMAGE_TAG}

LABEL org.opencontainers.image.title="mf-ma" \
      org.opencontainers.image.description="Music Assistant server with MusicFlow pre-start compatibility shim" \
      org.opencontainers.image.source="https://github.com/ray5378/mf-ma" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    MF_SHIM_LOG_LEVEL=INFO

USER root
COPY --from=version /mf-ma-version.env /etc/mf-ma-version.env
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
