FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFIG_DIR=/config \
    PORT=8095

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY quadrocontrol ./quadrocontrol

VOLUME /config
EXPOSE 8095
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/state',timeout=4)"
# exec so uvicorn gets SIGTERM directly and can run the software-curve exit policy
CMD ["sh", "-c", "exec uvicorn quadrocontrol.main:api --host 0.0.0.0 --port ${PORT} --no-access-log"]
