FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PUBLIC_DEPLOYMENT=true \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# Pure Python stdlib GIS engine & standalone HTTP server (zero external C-extension deps)
COPY server_standalone.py /app/server_standalone.py
COPY app /app/app

RUN mkdir -p /app/data/raw /app/data/real_cache/pnu /app/data/real_cache/hub_bun /app/data/real_cache/hub_atch

EXPOSE 8000

CMD ["python", "-u", "server_standalone.py"]
