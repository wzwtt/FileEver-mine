set -euo pipefail
ledger=../fileever-data
# IDs are already durable. Recheck independently of the upload runner.
if [[ -f "$ledger/.git" ]]; then
  for pass in 1 2; do
    timeout --kill-after=30s 15m xvfb-run -a -s "-screen 0 1280x1024x24" \
      python -m fileever --data-dir "$ledger" recheck --host "${HOST:-}"
    git -C "$ledger" add -u -- files manifest.json
    if git -C "$ledger" diff --cached --quiet; then break; fi
    git -C "$ledger" -c user.name=fileever-bot -c user.email=fileever-bot@users.noreply.github.com \
      commit -m "sync: recheck existing links (pass $pass)"
    git -C "$ledger" push origin HEAD:data
    if [[ "$pass" == 1 ]]; then sleep 15; fi
  done
fi
python -m fileever --data-dir "$ledger" status --health
