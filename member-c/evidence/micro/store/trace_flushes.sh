set -e
apt-get update -qq >/dev/null 2>&1; apt-get install -y -qq strace >/dev/null 2>&1
cat > /tmp/s.py <<'P'
import os, sys, tempfile
sys.path.insert(0, "/app")
import store
s = store.AnswerStore(tempfile.mkdtemp() + "/exam.db", "per_save")
s.create_session("t", "a")
# Changes only this connection; store.py itself always uses FULL.
s._write_conn.execute("PRAGMA synchronous = " + sys.argv[1])
os.write(2, b"BEGIN 100 SAVES\n")
for i in range(1, 101):
    s.save("t", i, "Q1", str(i), False)
os.write(2, b"END 100 SAVES\n")
s.close()
P
for m in FULL NORMAL; do
  strace -f -y -tt -e trace=fsync,fdatasync,write,pwrite64 -o /tmp/all python /tmp/s.py $m 2>/dev/null
  sed -n '/BEGIN 100 SAVES/,/END 100 SAVES/p' /tmp/all > /out/trace_$m.txt
  echo "synchronous=$m: $(grep -cE '(fsync|fdatasync)\(' /out/trace_$m.txt || true) flushes during 100 saves"
done | tee /out/trace_summary.txt
