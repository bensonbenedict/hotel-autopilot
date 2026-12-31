#!/bin/sh
# usage: tools/rehearse.sh <seed> <notice kind> <port> [day seconds]
cd "$(dirname "$0")/.."
SEED=$1; KIND=$2; PORT=$3; SECS=${4:-200}; VAR=${5:-plain}
rm -f "logs/state-reh$PORT.json"
mkdir -p logs
python3 tools/fakehotel.py "$SECS" "$SEED" "$KIND" "$PORT" "$VAR" > "logs/fake-$SEED-$KIND.out" 2>&1 &
sleep 1
QUIET=1 TICK_SECONDS=0.5 RUN_TAG="-reh$PORT" HOTEL_API_BASE="http://127.0.0.1:$PORT" HOTEL_API_KEY=test \
  python3 run.py > "logs/reh-$SEED-$KIND.out" 2>&1
sleep 8
rm -f "overrides-reh$PORT.json" "NOTICE-reh$PORT.txt"
echo "=== seed $SEED notice $KIND ==="
grep -c "problem in" "logs/reh-$SEED-$KIND.out"
sed -n '/SCORE SHEET/,$p' "logs/fake-$SEED-$KIND.out"
