#!/bin/bash
# Read-only v2 sampler, daily-rotated output, auto-restart.
cd /root/lighter-io || exit 1
echo $$ > sampler.pid
while true; do
  day=$(date +%Y%m%d)
  # seconds until midnight + 60
  now=$(date +%s)
  midnight=$(date -d "tomorrow 00:00" +%s)
  dur=$((midnight - now + 60))
  python3 sample_v2.py "$dur" "v2_samples_${day}.jsonl" >> sampler.log 2>&1
  sleep 5
done
