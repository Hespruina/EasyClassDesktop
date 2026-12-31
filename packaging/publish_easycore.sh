#!/usr/bin/env bash
# 将子应用包推送到云端 EasyCore（POST /easycore/api/ci/update_packages），
# 使 EasyCore 的 /api/packages 分发源同步到最新子包（非强制步骤，失败不影响整体运行）。
#
# 用法：
#   publish_easycore.sh --packages-dir <dir> [--only-ids id1,id2]
#
# 环境变量：
#   EASYCLASS_CI_UPDATE_KEY   与 EasyCore config.yml 的 ci.update_packages_key 一致（必填）
#   EASYCLASS_EASYCORE_URL    云端根地址（默认 https://easyclass.zhrhello.top）
#
# 行为：
#   - 按目录动态遍历 <packages-dir>/<包ID>/，每个包一次 multipart 请求同时上传
#     package.zip（必带）、metadata.json（必带）、logo.png（存在则带）
#   - 仅对 000/408/423/425/429/5xx 重试（最多 8 次，指数退避封顶 60s + 0-2s 抖动）；
#     400/401/403/404/413 等显式 4xx 立即失败（首次失败输出响应诊断，不回显密钥）
#   - 单包最终失败不中断其余包，末尾汇总失败清单并 exit 1
#   - 密钥仅从环境变量读取，不经由 echo/set -x 输出
set -uo pipefail

BASE="${EASYCLASS_EASYCORE_URL:-https://easyclass.zhrhello.top}"
BASE="${BASE%/}"
URL="${BASE}/easycore/api/ci/update_packages"
MAX_ATTEMPTS=8
CONNECT_TIMEOUT=15
MAX_TIME=900
BACKOFF_CAP=60
USER_AGENT="EasyClassDesktop-CI/1.0"

PACKAGES_DIR=""
ONLY_IDS=""

usage() {
  echo "用法: $0 --packages-dir <dir> [--only-ids id1,id2]" >&2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --packages-dir)
      [ $# -ge 2 ] || { echo "--packages-dir 缺少参数" >&2; usage; exit 2; }
      PACKAGES_DIR="$2"; shift 2 ;;
    --only-ids)
      [ $# -ge 2 ] || { echo "--only-ids 缺少参数" >&2; usage; exit 2; }
      ONLY_IDS="$2"; shift 2 ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "未知参数: $1" >&2; usage; exit 2 ;;
  esac
done

log() { printf '%s\n' "$*"; }

backoff_seconds() {
  local attempt="$1" wait jitter
  wait=$(( 1 << attempt ))
  if [ "$wait" -gt "$BACKOFF_CAP" ]; then
    wait="$BACKOFF_CAP"
  fi
  jitter=$(( RANDOM % 3 ))
  printf '%d' $(( wait + jitter ))
}

is_retryable_code() {
  case "$1" in
    000|408|423|425|429|500|502|503|504|507) return 0 ;;
    *) return 1 ;;
  esac
}

dump_response() {
  local hdr_file="$1" body_file="$2"
  local picked body
  picked="$(tr -d '\r' < "$hdr_file" | grep -iE '^(server|cf-ray|cf-mitigated|content-type|retry-after):' || true)"
  if [ -n "$picked" ]; then
    printf '      [响应头] %s\n' "$(printf '%s' "$picked" | tr '\n' ';')"
  fi
  body="$(head -c 400 "$body_file" 2>/dev/null | tr '\r\n' '  ' | tr -s ' ')"
  if [ -n "$body" ]; then
    printf '      [响应体] %s\n' "$body"
  fi
}

# 上传单个包目录；成功返回 0，失败返回 1。
upload_package() {
  local pkg_dir="$1" pkg_id="$2" key="$3"
  local attempt code wait body hdr
  local -a form_args=(
    -F "package_zip=@${pkg_dir}package.zip"
    -F "metadata=@${pkg_dir}metadata.json"
  )
  if [ -f "${pkg_dir}logo.png" ]; then
    form_args+=(-F "logo=@${pkg_dir}logo.png")
  fi
  hdr="$(mktemp)"; body="$(mktemp)"
  attempt=1
  while [ "$attempt" -le "$MAX_ATTEMPTS" ]; do
    : > "$hdr"; : > "$body"
    code="$(curl -sS -o "$body" -D "$hdr" -w '%{http_code}' \
      --connect-timeout "$CONNECT_TIMEOUT" --max-time "$MAX_TIME" \
      -A "$USER_AGENT" -H "X-CI-Key: ${key}" \
      "${form_args[@]}" "$URL")" || true
    [ -n "$code" ] || code="000"
    if [ "$code" = "200" ] && grep -Eq '"success": ?true' "$body"; then
      log "    OK ${pkg_id}（第 ${attempt} 次尝试）"
      rm -f "$hdr" "$body"
      return 0
    fi
    log "    推送失败 HTTP ${code}（第 ${attempt} 次尝试）: ${pkg_id}"
    if [ "$attempt" -eq 1 ]; then
      dump_response "$hdr" "$body"
    fi
    if [ "$code" = "200" ] || ! is_retryable_code "$code"; then
      log "    HTTP ${code} 不可重试，停止对该包的尝试"
      rm -f "$hdr" "$body"
      return 1
    fi
    if [ "$attempt" -lt "$MAX_ATTEMPTS" ]; then
      wait="$(backoff_seconds "$attempt")"
      log "    等待 ${wait}s 后重试..."
      sleep "$wait"
    fi
    attempt=$(( attempt + 1 ))
  done
  rm -f "$hdr" "$body"
  log "    FAIL ${pkg_id}：已尝试 ${MAX_ATTEMPTS} 次仍失败"
  return 1
}

FAILED=()

if [ -z "$PACKAGES_DIR" ]; then
  echo "未指定 --packages-dir" >&2
  usage
  exit 2
fi

key="${EASYCLASS_CI_UPDATE_KEY:-}"
if [ ! -d "$PACKAGES_DIR" ]; then
  log "子包目录不存在: ${PACKAGES_DIR}"
  exit 1
elif [ -z "$key" ]; then
  log "缺少 CI 更新密钥环境变量（EASYCLASS_CI_UPDATE_KEY）"
  exit 1
fi

filter_ids=()
if [ -n "$ONLY_IDS" ]; then
  IFS=',' read -r -a raw_ids <<< "$ONLY_IDS"
  for raw in "${raw_ids[@]}"; do
    trimmed="$(printf '%s' "$raw" | tr -d '[:space:]')"
    [ -n "$trimmed" ] && filter_ids+=("$trimmed")
  done
fi

matched_ids=()
for pkg_path in "$PACKAGES_DIR"/*/; do
  [ -d "$pkg_path" ] || continue
  pkg_id="$(basename "$pkg_path")"
  if [ "${#filter_ids[@]}" -gt 0 ]; then
    wanted=0
    for fid in "${filter_ids[@]}"; do
      if [ "$fid" = "$pkg_id" ]; then
        wanted=1
        break
      fi
    done
    [ "$wanted" -eq 1 ] || continue
  fi
  matched_ids+=("$pkg_id")
  if [ ! -f "${pkg_path}package.zip" ] || [ ! -f "${pkg_path}metadata.json" ]; then
    log "    缺少文件: ${pkg_id}（需要 package.zip 与 metadata.json）"
    FAILED+=("${pkg_id}（文件缺失）")
    continue
  fi
  log "推送子包到 EasyCore: ${pkg_id}"
  if ! upload_package "$pkg_path" "$pkg_id" "$key"; then
    FAILED+=("${pkg_id}")
  fi
done

for fid in "${filter_ids[@]}"; do
  found=0
  for mid in "${matched_ids[@]}"; do
    if [ "$mid" = "$fid" ]; then
      found=1
      break
    fi
  done
  if [ "$found" -eq 0 ]; then
    log "未找到子包目录: ${PACKAGES_DIR}/${fid}"
    FAILED+=("${fid}（目录不存在）")
  fi
done

if [ "${#FAILED[@]}" -gt 0 ]; then
  echo "EasyCore 推送结束，共有 ${#FAILED[@]} 项失败：" >&2
  for item in "${FAILED[@]}"; do
    echo "  - ${item}" >&2
  done
  exit 1
fi

log "EasyCore 推送全部成功"
