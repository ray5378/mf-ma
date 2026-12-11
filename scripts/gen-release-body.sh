#!/usr/bin/env bash
#
# 生成一个 tag 的 GitHub Release 正文（stdout），供 CI 在 v* tag 推送时
# `gh release create --notes-file` 直接使用；也可本地干跑核对口径。
#
# 用法:
#   scripts/gen-release-body.sh v0.4.0
#
# 环境变量:
#   OWNER      仓库 owner（必填，CI 传 github.repository_owner；本地传 ray5378）
#   MA_TAG     基底 MA 镜像 tag（默认 latest）
#   SHIM_HELP  smoke 步骤保存的 `--help` 输出（默认 /tmp/shim-help.txt，缺失时该节降级）
#
# 正文分节固定为:变更 / 涉及文件 / 镜像 / shim 补丁实测 / 升级步骤。
# 「变更」与「涉及文件」来自 git 历史（上一个 tag..本 tag），要求 fetch-depth: 0。
set -euo pipefail

TAG="${1:?用法: gen-release-body.sh <tag>}"
OWNER="${OWNER:?缺 OWNER（仓库 owner）}"
MA_TAG="${MA_TAG:-latest}"
SHIM_HELP="${SHIM_HELP:-/tmp/shim-help.txt}"
VERSION="${TAG#v}"

# 允许从子目录调用。
cd "$(dirname "$0")/.."

PREV="$(git describe --tags --abbrev=0 "${TAG}^" 2>/dev/null || true)"
SHIM_LINE="$(grep -m1 '\[MF_SHIM\]' "$SHIM_HELP" 2>/dev/null || true)"
# manifest digest 只作参考:main 与 tag 并行构建时同 commit 也会不同 digest，
# 版本一律以镜像内 /etc/mf-ma-version.env 为准（见 README「版本核对」）。
DIGEST=""
if command -v docker >/dev/null 2>&1; then
  DIGEST="$(docker buildx imagetools inspect "ghcr.io/${OWNER}/mf-ma:${VERSION}" \
    --format '{{.Manifest.Digest}}' 2>/dev/null || true)"
fi

echo "## ${VERSION} 发布说明"
echo
echo "### 变更"
echo "> 由提交历史按类型自动生成：新功能 / Bug 修复 / 优化·重构·依赖 / 文档 / 其他。"
echo
# gen-changelog 输出自带「# 变更日志」标题与「## 新功能」这类分类标题。前者删掉
# （已由上面的 ### 变更 承担），后者降一级到 ####，避免分类标题压过它自己的父节。
bash scripts/gen-changelog.sh "${TAG}" | sed '1d' | sed 's/^## /#### /' | sed '/./,$!d'
echo
echo "### 涉及文件"
if [ -n "${PREV}" ]; then
  git diff --stat "${PREV}" "${TAG}"
else
  git show --stat "${TAG}"
fi
echo
echo "### 镜像"
echo "- \`ghcr.io/${OWNER}/mf-ma:${VERSION}\` 与 \`ghcr.io/${OWNER}/mf-ma:v${VERSION}\`：本版（tag 构建）"
if [ -n "${DIGEST}" ]; then
  echo "  - manifest digest：\`${DIGEST}\`"
fi
echo "- \`ghcr.io/${OWNER}/mf-ma:latest\`：跟随 main，**不代表本版**（main 与 tag 并行构建时 digest 会不同）"
if [ "${MA_TAG}" = "latest" ]; then
  # 默认跟随上游 latest，构建时的真实 MA 版本只有镜像自己知道，写在下面 patch 行的 version= 里。
  echo "- 基底：\`ghcr.io/music-assistant/server:latest\`（浮标，本版实际构建到的 MA 版本见下面 \`version=\`）"
else
  echo "- 基底：\`ghcr.io/music-assistant/server:${MA_TAG}\`（钉版本）"
fi
echo "- 核对版本请读镜像内文件，而不是比 digest："
echo "  \`docker run --rm --entrypoint cat ghcr.io/${OWNER}/mf-ma:${VERSION} /etc/mf-ma-version.env\`"
echo
echo "### shim 补丁（本版镜像 \`--help\` 实测）"
if [ -n "${SHIM_LINE}" ]; then
  echo '```'
  echo "${SHIM_LINE}"
  echo '```'
else
  echo "（未捕获，见本次 CI 的 Smoke test shim targets 日志）"
fi
echo
echo "### 升级步骤"
echo "- compose 部署：\`docker compose pull <服务名> && docker compose up -d --force-recreate <服务名>\`"
echo "- 跟随 main 的部署继续用 \`:latest\`；要固定在本版用 \`:${VERSION}\`。"
echo "- 升级后打开 MA 的 \`/mf/version\` 核对 \`MF_MA_VERSION\` 与上面的补丁清单。"
echo "- 换 MA 基底版本时，shim 改动单独发一版，不要和基底升级混在同一版里。"
