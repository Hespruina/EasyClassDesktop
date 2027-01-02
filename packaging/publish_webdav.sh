#!/usr/bin/env bash
# 将发布产物推送至 WebDAV 分发源（非强制步骤；是否影响整体运行由调用方决定）。
#
# 用法：
#   publish_webdav.sh --installer <file>
#   publish_webdav.sh --packages-dir <dir> [--only-ids id1,id2]
#   （两类参数可同时给出）
#
# 环境变量：
#   EASYCLASS_WEBDAV_BASE                    分发源根地址（默认 https://drive.zhrhello.top/dav）
#   EASYCLASS_WEBDAV_INSTALLER_USER/PASSWORD 安装包上传账号
#   EASYCLASS_WEBDAV_PACKAGES_USER/PASSWORD  子包上传账号
#
# 行为：
#   - 安装包上传到 <base>/<文件名>（保持 EasyClassDesktop-Setup-<version>.exe 原名）
#   - 子包按目录动态遍历 <packages-dir>/<包ID>/，上传 package.zip、metadata.json、logo.png；
#     指定 --only-ids 时仅上传对应包 ID 的目录
#   - 上传前 MKCOL 目标目录（405 视为已存在）
#   - 每个文件最多尝试 8 次，指数退避封顶 60s 并附加 0-2s 抖动；整文件重传，不做 Range 续传
#   - 仅对 000/408/423/425/429/5xx 重试；401/403/404 等显式 4xx 立即失败（首次失败输出响应头与响应体前 400 字符便于定位）
#   - PUT 接受 200/201/204，成功后 HEAD 校验 Content-Length 与本地字节数一致，不一致重传
#   - 所有请求强制 HTTP/1.1（curl --http1.1），规避大文件 PUT 在 HTTP/2 下被服务端/中间设备
#     异常断流（curl: (92) HTTP/2 stream was not closed cleanly: PROTOCOL_ERROR）
#   - 单文件最终失败不中断其余文件，末尾汇总失败清单并 exit 1
#   - 凭据仅从环境变量读取，不经由 echo/set -x 输出
set -uo pipefail

BASE="${EASYCLASS_WEBDAV_BASE:-https://drive.zhrhello.top/dav}"
BASE="${BASE%/}"
MAX_ATTEMPTS=8
CONNECT_TIMEOUT=15
MAX_TIME=1800
BACKOFF_CAP=60
PACKAGE_FILES=(package.zip metadata.json logo.png)
# 自定义 UA：便于在服务端/WAF 侧按客户端识别并放行 CI 流量
USER_AGENT="${EASYCLASS_WEBDAV_USER_AGENT:-EasyClassDesktop-CI/1.0}"

INSTALLER=""
PACKAGES_DIR=""
ONLY_IDS=""

usage() {
  echo "用法: $0 [--installer <file>] [--packages-dir <dir>] [--only-ids id1,id2]" >&2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --installer)
      [ $# -ge 2 ] || { echo "--installer 缺少参数" >&2; usage; exit 2; }
      INSTALLER="$2"; shift 2 ;;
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

# 第 attempt 次尝试失败后的退避秒数：2,4,8,16,32,60,60（封顶 60），另加 0-2s 抖动。
backoff_seconds() {
  local attempt="$1" wait jitter
  wait=$(( 1 << attempt ))
  if [ "$wait" -gt "$BACKOFF_CAP" ]; then
    wait="$BACKOFF_CAP"
  fi
  jitter=$(( RANDOM % 3 ))
  printf '%d' $(( wait + jitter ))
}

# 仅对可能瞬时恢复的状态重试；显式 4xx（如 401/403/404）重试无意义且浪费时间。
is_retryable_code() {
  case "$1" in
    000|408|423|425|429|500|502|503|504|507) return 0 ;;
    *) return 1 ;;
  esac
}

# 输出响应诊断信息（不回显请求凭据）：选定的响应头 + 响应体前 400 字符。
dump_response() {
  local hdr_file="$1" body_file="$2"
  local picked body
  picked="$(tr -d '\r' < "$hdr_file" | grep -iE '^(server|cf-ray|cf-mitigated|cf-cache-status|content-type|retry-after|x-ratelimit[^:]*):' || true)"
  if [ -n "$picked" ]; then
    printf '      [响应头] %s\n' "$(printf '%s' "$picked" | tr '\n' ';' )"
  fi
  body="$(head -c 400 "$body_file" 2>/dev/null | tr '\r\n' '  ' | tr -s ' ')"
  if [ -n "$body" ]; then
    printf '      [响应体] %s\n' "$body"
  fi
}

# 判断 URL 对应 HEAD 响应是否为 200 且 Content-Length 等于期望大小。
verify_remote_size() {
  local url="$1" user="$2" pass="$3" expected="$4"
  local resp head_code remote_size
  resp="$(curl -sS -I --http1.1 --connect-timeout "$CONNECT_TIMEOUT" --max-time 120 \
    -A "$USER_AGENT" -u "${user}:${pass}" "$url")" || true
  head_code="$(printf '%s\n' "$resp" | tr -d '\r' | awk '/^HTTP\// { code = $2 } END { print code }')"
  remote_size="$(printf '%s\n' "$resp" | tr -d '\r' \
    | awk 'tolower($1) == "content-length:" { print $2 }' | tail -n 1)"
  if [ "$head_code" = "200" ] && [ -n "$remote_size" ] && [ "$remote_size" = "$expected" ]; then
    return 0
  fi
  log "    校验失败：HEAD=${head_code:-无} 远端 Content-Length=${remote_size:-无} 本地=${expected}"
  return 1
}

# 上传单个文件到指定 URL（覆盖写）。成功返回 0；重试耗尽返回 1。
upload_file() {
  local url="$1" file="$2" user="$3" pass="$4"
  local size attempt code wait hdr body
  size="$(wc -c < "$file" | tr -d '[:space:]')"
  hdr="$(mktemp)"; body="$(mktemp)"
  attempt=1
  while [ "$attempt" -le "$MAX_ATTEMPTS" ]; do
    : > "$hdr"; : > "$body"
    code="$(curl -sS -o "$body" -D "$hdr" -w '%{http_code}' \
      --http1.1 --connect-timeout "$CONNECT_TIMEOUT" --max-time "$MAX_TIME" \
      -A "$USER_AGENT" -H 'Expect:' -u "${user}:${pass}" -T "$file" "$url")" || true
    [ -n "$code" ] || code="000"
    case "$code" in
      200|201|204)
        if verify_remote_size "$url" "$user" "$pass" "$size"; then
          log "    OK ${url}（${size} bytes，第 ${attempt} 次尝试）"
          rm -f "$hdr" "$body"
          return 0
        fi
        ;;
      *)
        log "    PUT 失败 HTTP ${code}（第 ${attempt} 次尝试）: ${url}"
        if [ "$attempt" -eq 1 ]; then
          dump_response "$hdr" "$body"
        fi
        if ! is_retryable_code "$code"; then
          log "    HTTP ${code} 不可重试，停止对该文件的尝试"
          rm -f "$hdr" "$body"
          return 1
        fi
        ;;
    esac
    if [ "$attempt" -lt "$MAX_ATTEMPTS" ]; then
      wait="$(backoff_seconds "$attempt")"
      log "    等待 ${wait}s 后重试..."
      sleep "$wait"
    fi
    attempt=$(( attempt + 1 ))
  done
  rm -f "$hdr" "$body"
  log "    FAIL ${url}：已尝试 ${MAX_ATTEMPTS} 次仍失败"
  return 1
}

# 确保远程集合目录存在（MKCOL）；返回 0 表示目录可用（201 新建 / 204 / 405 已存在）。
ensure_collection() {
  local url="$1" user="$2" pass="$3"
  local attempt code wait hdr body
  hdr="$(mktemp)"; body="$(mktemp)"
  attempt=1
  while [ "$attempt" -le "$MAX_ATTEMPTS" ]; do
    : > "$hdr"; : > "$body"
    code="$(curl -sS -o "$body" -D "$hdr" -w '%{http_code}' \
      --http1.1 --connect-timeout "$CONNECT_TIMEOUT" --max-time 120 \
      -A "$USER_AGENT" -H 'Expect:' -u "${user}:${pass}" -X MKCOL "$url")" || true
    [ -n "$code" ] || code="000"
    case "$code" in
      201|204|405)
        rm -f "$hdr" "$body"
        return 0
        ;;
    esac
    log "    MKCOL 失败 HTTP ${code}（第 ${attempt} 次尝试）: ${url}"
    if [ "$attempt" -eq 1 ]; then
      dump_response "$hdr" "$body"
    fi
    if ! is_retryable_code "$code"; then
      log "    HTTP ${code} 不可重试，停止对该目录的尝试"
      rm -f "$hdr" "$body"
      return 1
    fi
    if [ "$attempt" -lt "$MAX_ATTEMPTS" ]; then
      wait="$(backoff_seconds "$attempt")"
      sleep "$wait"
    fi
    attempt=$(( attempt + 1 ))
  done
  rm -f "$hdr" "$body"
  log "    FAIL MKCOL ${url}：已尝试 ${MAX_ATTEMPTS} 次仍失败"
  return 1
}

FAILED=()

if [ -z "$INSTALLER" ] && [ -z "$PACKAGES_DIR" ]; then
  echo "未指定 --installer 或 --packages-dir" >&2
  usage
  exit 2
fi

# ---------- 安装包上传 ----------
if [ -n "$INSTALLER" ]; then
  inst_user="${EASYCLASS_WEBDAV_INSTALLER_USER:-}"
  inst_pass="${EASYCLASS_WEBDAV_INSTALLER_PASSWORD:-}"
  if [ ! -f "$INSTALLER" ]; then
    log "安装包不存在: ${INSTALLER}"
    FAILED+=("installer:${INSTALLER}")
  elif [ -z "$inst_user" ] || [ -z "$inst_pass" ]; then
    log "缺少安装包上传凭据环境变量（EASYCLASS_WEBDAV_INSTALLER_USER/PASSWORD）"
    FAILED+=("installer:${INSTALLER}")
  else
    inst_name="$(basename "$INSTALLER")"
    log "上传安装包: ${BASE}/${inst_name}"
    if ! upload_file "${BASE}/${inst_name}" "$INSTALLER" "$inst_user" "$inst_pass"; then
      FAILED+=("${inst_name}")
    fi
  fi
fi

# ---------- 子包上传 ----------
if [ -n "$PACKAGES_DIR" ]; then
  pkg_user="${EASYCLASS_WEBDAV_PACKAGES_USER:-}"
  pkg_pass="${EASYCLASS_WEBDAV_PACKAGES_PASSWORD:-}"
  if [ ! -d "$PACKAGES_DIR" ]; then
    log "子包目录不存在: ${PACKAGES_DIR}"
    FAILED+=("packages-dir:${PACKAGES_DIR}")
  elif [ -z "$pkg_user" ] || [ -z "$pkg_pass" ]; then
    log "缺少子包上传凭据环境变量（EASYCLASS_WEBDAV_PACKAGES_USER/PASSWORD）"
    FAILED+=("packages-dir:${PACKAGES_DIR}")
  else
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
      log "上传子包: ${pkg_id}"
      if ! ensure_collection "${BASE}/${pkg_id}/" "$pkg_user" "$pkg_pass"; then
        FAILED+=("${pkg_id}/")
        continue
      fi
      for fname in "${PACKAGE_FILES[@]}"; do
        src_file="${pkg_path}${fname}"
        if [ ! -f "$src_file" ]; then
          log "    缺少文件: ${pkg_id}/${fname}"
          FAILED+=("${pkg_id}/${fname}")
          continue
        fi
        if ! upload_file "${BASE}/${pkg_id}/${fname}" "$src_file" "$pkg_user" "$pkg_pass"; then
          FAILED+=("${pkg_id}/${fname}")
        fi
      done
    done

    # 指定的过滤 ID 在本地解压目录中不存在时记为失败，避免静默漏推。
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
  fi
fi

if [ "${#FAILED[@]}" -gt 0 ]; then
  echo "WebDAV 推送结束，共有 ${#FAILED[@]} 项失败：" >&2
  for item in "${FAILED[@]}"; do
    echo "  - ${item}" >&2
  done
  exit 1
fi

log "WebDAV 推送全部成功"
