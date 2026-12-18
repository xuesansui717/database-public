#!/usr/bin/env bash
# 受控发布：把一份代码目录建成新 release，烟测通过后才切换 current 软链。
#
# 背景（2026-10-31 生产事故）：某次发布目录缺 lingxing_ads_web.py，
# data_platform.py 顶层 import 失败，整条流水线 20~21 个步骤连续 5 班全量
# ImportError（约 100 次步级失败）。因此发布必须"先烟测、后切换"。
#
# 用法（在生产 ECS 上以 root 执行）：
#   deploy_release.sh <release-name> [--source DIR] [--skip-smoke] [--allow-existing]
#
# 例：
#   rsync -a --exclude .venv --exclude .env ./ /tmp/release-src/
#   /opt/shujuku/current/scripts/deploy_release.sh 20261105-pipeline-hardening \
#       --source /tmp/release-src
#
# 失败时不会切换软链，current 保持原发布；新目录保留以便排查。
set -euo pipefail

RELEASES_DIR="${SHUJUKU_RELEASES_DIR:-/opt/shujuku/releases}"
CURRENT_LINK="${SHUJUKU_CURRENT_LINK:-/opt/shujuku/current}"
VENV_PYTHON="${SHUJUKU_VENV_PYTHON:-/opt/shujuku/venv/bin/python}"
ENV_FILE="${SHUJUKU_ENV_FILE:-/opt/shujuku/shared/.env}"

usage() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

release_name=""
source_dir=""
skip_smoke=false
allow_existing=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --source) source_dir="${2:?--source 需要目录参数}"; shift 2 ;;
        --skip-smoke) skip_smoke=true; shift ;;
        --allow-existing) allow_existing=true; shift ;;
        -h|--help) usage ;;
        -*) echo "未知参数: $1" >&2; usage ;;
        *) release_name="$1"; shift ;;
    esac
done

[[ -n "$release_name" ]] || usage
source_dir="${source_dir:-$(cd "$(dirname "$0")/.." && pwd)}"
source_dir="$(cd "$source_dir" && pwd)"
target="$RELEASES_DIR/$release_name"

echo "==> 发布来源: $source_dir"
echo "==> 目标目录: $target"
echo "==> 当前发布: $(readlink -f "$CURRENT_LINK" || echo '(未设置)')"

for required in scripts/data_platform.py lingxing_sdk.py requirements.txt; do
    [[ -f "$source_dir/$required" ]] || {
        echo "发布来源缺少 $required，拒绝发布" >&2
        exit 1
    }
done

if [[ -e "$target" && "$allow_existing" != true ]]; then
    echo "目标目录已存在: $target（如需覆盖请加 --allow-existing）" >&2
    exit 1
fi

mkdir -p "$target"
echo "==> 复制代码"
rsync -a \
    --exclude '.venv' \
    --exclude '.env' \
    --exclude '.git' \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    --exclude 'outputs' \
    "$source_dir"/ "$target"/

echo "==> 发布清单"
"$VENV_PYTHON" - "$target" "$source_dir" <<'PY'
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

target = Path(sys.argv[1])
source = sys.argv[2]
files = [p for p in target.rglob("*") if p.is_file()]
manifest = {
    "release": target.name,
    "source": source,
    "created_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
    "file_count": len(files),
    "data_platform_sha1": subprocess.run(
        ["sha1sum", str(target / "scripts" / "data_platform.py")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[0],
}
(target / ".release.json").write_text(
    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
)
print(f"  files={manifest['file_count']} sha1={manifest['data_platform_sha1'][:12]}")
PY

if [[ "$skip_smoke" == true ]]; then
    echo "==> 跳过烟测（--skip-smoke），注意风险"
else
    echo "==> 烟测：模块可导入 + 流水线命令齐全 + 数据库与关键表"
    # 烟测要连库，必须带生产环境变量；否则会把"没读 .env"误报成"数据库不可用"。
    if [[ ! -f "$ENV_FILE" ]]; then
        echo "缺少环境变量文件 $ENV_FILE，无法做数据库烟测" >&2
        exit 1
    fi
    if ! (cd "$target" && set -a && . "$ENV_FILE" && set +a \
            && "$VENV_PYTHON" scripts/data_platform.py selfcheck); then
        echo "!!! 烟测失败，不切换 current；新目录保留在 $target 供排查" >&2
        exit 1
    fi
fi

previous="$(readlink -f "$CURRENT_LINK" 2>/dev/null || true)"
echo "==> 切换 current: ${previous:-'(无)'} -> $target"
ln -sfn "$target" "$CURRENT_LINK.new"
mv -Tf "$CURRENT_LINK.new" "$CURRENT_LINK"

echo "==> 完成"
echo "    current = $(readlink -f "$CURRENT_LINK")"
echo "    回滚命令: ln -sfn ${previous:-<上一个 release>} $CURRENT_LINK.new && mv -Tf $CURRENT_LINK.new $CURRENT_LINK"
