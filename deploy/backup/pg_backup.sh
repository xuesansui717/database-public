#!/bin/bash
# 每日 RDS PostgreSQL 备份脚本(company_data)
#
# 保留策略：备份成功后按文件名排序只保留最新 KEEP_COUNT 份，更旧的立即删除。
# 为什么不用 `find -mmin +1440`：旧实现依赖"文件年龄超过 24 小时"，
# 而清理发生在每天 03:30，前一天备份恰好约 23h59m~24h00m，
# 处于边界值时删不掉，于是经常同时留两份 6GB+ dump，
# 2026-11-22 曾把 ECS 系统盘顶到 97%（仅剩 1.4GB）。
# 改成"按份数保留"后，磁盘占用恒定，不受运行时刻与耗时影响。
set -u
PGHOST="your-rds-host.example.com"
PGUSER="yzyw"
PGDB="company_data"
BACKUP_DIR="/opt/backups/pg"
LOG_FILE="/opt/backups/pg_backup.log"
KEEP_COUNT="${PG_BACKUP_KEEP_COUNT:-1}"
TS=$(date +%Y%m%d_%H%M)
OUT="${BACKUP_DIR}/company_data_${TS}.dump"

mkdir -p "$BACKUP_DIR"

prune_old_backups() {
  # 按文件名倒序（=时间倒序），保留最新 KEEP_COUNT 份，其余删除。
  # 只处理本脚本自己的命名规则，不碰目录里其它文件。
  local keep="${1:-1}"
  local index=0
  while IFS= read -r file; do
    index=$((index + 1))
    if [ "$index" -gt "$keep" ]; then
      rm -f -- "$file" && echo "$(date "+%F %T") PRUNE ${file}" >> "$LOG_FILE"
    fi
  done < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'company_data_*.dump' | sort -r)
}

# 写新备份前若剩余空间不足约一个 dump 大小，先按份数策略预清理，
# 避免"先写后删"在磁盘紧张时连续备份失败（2026-10-26 起曾连续 4 天失败）。
FREE_KB=$(df -k --output=avail "$BACKUP_DIR" | tail -n 1 | tr -d ' ')
if [ "$FREE_KB" -lt 10240000 ]; then
  prune_old_backups "$KEEP_COUNT"
fi

if pg_dump -h "$PGHOST" -U "$PGUSER" -d "$PGDB" -Fc -f "$OUT" 2>>"$LOG_FILE"; then
  SIZE=$(stat -c %s "$OUT" 2>/dev/null || echo 0)
  if [ "$SIZE" -gt 0 ]; then
    echo "$(date "+%F %T") OK ${OUT} size=${SIZE}" >> "$LOG_FILE"
    prune_old_backups "$KEEP_COUNT"
  else
    echo "$(date "+%F %T") FAIL empty dump ${OUT}" >> "$LOG_FILE"
    rm -f "$OUT"
    exit 1
  fi
else
  echo "$(date "+%F %T") FAIL pg_dump exited non-zero for ${OUT}" >> "$LOG_FILE"
  rm -f "$OUT"
  exit 1
fi
