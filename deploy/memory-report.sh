#!/usr/bin/env bash
# What used up the memory, for "Out of memory: Killed process … (archivist)" on the console.
# Only reads: the system log, the catalog (opened read-only, as the archivist user) and memory figures.
#   sudo ./deploy/memory-report.sh
set -u
CONFIG=/etc/archivist/config.toml
DATA=$(sed -n 's/^data_dir *= *"\([^"]*\)".*/\1/p' "$CONFIG" 2>/dev/null | head -1)
DB="${DATA:-/var/lib/archivist}/catalog.db"
PY=/opt/archivist/venv/bin/python

echo "== Killed for lack of memory (newest last): time, service"
journalctl -k --no-pager -o short-iso --since "-3 days" 2>/dev/null | grep "oom-kill:" \
  | sed -n 's/^\([0-9T:-]*\).*task_memcg=\([^,]*\).*/\1  \2/p' | tail -6

echo "== Restarts since boot"
for s in archivist-worker archivist-web; do
  printf '%s: %s\n' "$s" "$(systemctl show -p NRestarts --value "$s" 2>/dev/null)"
done

echo "== Memory now"
free -m | sed -n '1,3p'
df -m /dev/shm 2>/dev/null | tail -1 | awk '{print "/dev/shm used MB: " $3 " of " $2}'

echo "== Catalog"
sudo -u archivist "$PY" - "$DB" <<'EOF'
import sqlite3, sys
try:
    c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=20)
except sqlite3.Error as e:
    sys.exit(f"can't open the catalog: {e}")

def rows(sql):
    try:
        return c.execute(sql).fetchall()
    except sqlite3.Error as e:
        return [(f"({e})",)]

print("-- jobs, newest first: id kind state drive started phase / reason")
for r in rows("SELECT j.id, j.kind, j.state, coalesce(v.label, '-'), substr(coalesce(j.started_at, '-'), 6, 11), "
              "substr(coalesce(json_extract(j.progress, '$.phase'), ''), 1, 28), coalesce(j.pause_reason, ''), "
              "substr(coalesce(j.error, ''), 1, 50) FROM job j LEFT JOIN volume v ON v.id=j.volume_id "
              "ORDER BY j.id DESC LIMIT 10"):
    print(" ".join(str(x) for x in r if x != ""))
print("-- restarted mid-job (last 3 days): job kind times last")
for r in rows("SELECT e.job_id, j.kind, count(*), substr(max(e.first_ts), 6, 11) FROM event e "
              "LEFT JOIN job j ON j.id=e.job_id WHERE e.code='job_recovered' "
              "AND e.first_ts > strftime('%Y-%m-%dT%H:%M:%S', 'now', '-3 days') "
              "GROUP BY e.job_id ORDER BY max(e.first_ts) DESC LIMIT 6"):
    print(" ".join(str(x) for x in r))
print("-- sizes")
sizes = []
for t in ("volume", "file", "dir", "content", "atomic_item", "dgroup", "dgroup_member", "relation", "plan_item"):
    n = rows(f"SELECT count(*) FROM {t}")[0][0]
    sizes.append(f"{t} {n:,}" if isinstance(n, int) else f"{t} -")
print(", ".join(sizes))
EOF
