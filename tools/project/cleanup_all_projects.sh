#!/usr/bin/env bash
# 老项目清理：只留资产与成品（用户 2026-12-12 规则）。
# 每个项目的"终稿"按文件名逐个指定——不靠启发式猜，避免删错成品。
set -uo pipefail
cd "$(dirname "$0")/../.."
PY=python
CLEAN="tools/project/cleanup_project.py"

declare -A KEEP
KEEP[huang-renxun-second-ouster]="huang_renxun_final.mp4 huang_renxun_final_bg.mp4 huang_renxun_final_timeline.mp4 act1.mp4 act2.mp4 act3.mp4 act4.mp4 act5.mp4"
KEEP[buffett-last-project]="buffett_last_project_final.mp4 buffett_last_project_v2_final.mp4 buffett_last_project_en_final.mp4 buffett_last_project_share.mp4 buffett_last_project_v2_share.mp4 buffett_last_project_en_share.mp4"
KEEP[btc-ai-crack-panic]="final.mp4 final_en.mp4 final_loudnorm.mp4 final_en_norm.mp4 vertical_final.mp4 AI破解比特币_横版_4分51秒.mp4 AI_Cracked_Bitcoin_EN_1080p.mp4 AI破解比特币_竖版_53秒.mp4"
KEEP[buffett-handover]="buffett_handover_final.mp4"
KEEP[cold-snap-flu-rumors]="coldflu-review-540.mp4"
KEEP[the-voicemail-m1]="m1_base.mp4 m1_sample_final.mp4"
KEEP[parents-1988]="liangdai-ep1-v8.mp4 parents-1988-v7.mp4"

total_before=0
total_after=0
for proj in projects/*/; do
  name=$(basename "$proj")
  [ -d "$proj" ] || continue
  before=$(du -sm "$proj" 2>/dev/null | cut -f1)
  total_before=$((total_before + ${before:-0}))
  args=()
  if [ -n "${KEEP[$name]:-}" ]; then
    for f in ${KEEP[$name]}; do args+=(--keep-render "$f"); done
  fi
  out=$($PY "$CLEAN" "$proj" "${args[@]}" 2>&1 | tail -2 | head -1)
  after=$(du -sm "$proj" 2>/dev/null | cut -f1)
  total_after=$((total_after + ${after:-0}))
  printf "%-34s %6sMB → %6sMB   %s\n" "$name" "$before" "$after" "$out"
done
echo "-----"
printf "合计 %sMB → %sMB（释放约 %sMB）\n" "$total_before" "$total_after" "$((total_before - total_after))"
