FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Run without root privileges. Existing externally mounted volumes must be
# writable by UID/GID 10001 (Docker named volumes inherit this ownership).
RUN groupadd --gid 10001 nilive \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/nilive nilive \
    && mkdir -p /app/data \
    && chown -R nilive:nilive /app/data \
    && chmod +x start.sh

USER 10001:10001

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.getenv('PORT','5000')+'/healthz',timeout=3).read()" || exit 1

CMD ["bash", "start.sh"]
