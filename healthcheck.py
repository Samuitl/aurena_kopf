"""Docker-Healthcheck: Heartbeat-Datei jünger als N Sekunden?   python healthcheck.py /data/kopf.heartbeat 180"""
import os
import sys
import time

pfad = sys.argv[1] if len(sys.argv) > 1 else "/data/kopf.heartbeat"
max_alter = float(sys.argv[2]) if len(sys.argv) > 2 else 180
try:
    sys.exit(0 if time.time() - os.path.getmtime(pfad) < max_alter else 1)
except OSError:
    sys.exit(1)
