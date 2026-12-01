FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TZ=Europe/Vienna
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY kopfbot ./kopfbot
COPY tests ./tests
COPY kopf.py healthcheck.py pytest.ini ./

# gleiche uid wie aurena-bot (10001), damit beide in die SQLite-Dateien im Volume aurena-data schreiben dürfen
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin kopf && mkdir -p /data && chown 10001 /data
USER 10001
VOLUME /data
EXPOSE 8090

CMD ["python", "kopf.py", "run"]
