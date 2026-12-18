#!/usr/bin/env bash
# 带"抢不到锁就跳过"语义的锁包装器。
#
# 为什么不用裸 flock：
#   `flock --wait 900 <lock> <cmd>` 在"等锁超时"和"命令自身失败"两种情况
#   都返回 1，systemd 无法区分，于是"本班因为流水线在跑而合理跳过"会被记成
#   FAILURE，污染 systemctl --failed 与值班判断。
#
# 用法:
#   run_with_lock.sh <lockfile> <wait-seconds> <command> [args...]
#
# 退出码：
#   0 = 命令成功，或等待超时后按"跳过本班"处理（会打印 [skip] 行）
#   其他 = 命令自身的退出码（照常失败）
set -uo pipefail

if [[ $# -lt 3 ]]; then
    echo "用法: $0 <lockfile> <wait-seconds> <command> [args...]" >&2
    exit 2
fi

lock_file="$1"
wait_seconds="$2"
shift 2

mkdir -p "$(dirname "$lock_file")"
exec 9>"$lock_file"
if ! flock --exclusive --wait "$wait_seconds" 9; then
    echo "[skip] 锁 $lock_file 被占用超过 ${wait_seconds}s，本班跳过（由下一班或手工补跑）"
    exit 0
fi

"$@"
exit_code=$?
exit "$exit_code"
