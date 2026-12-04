FROM python:3.12-slim-bookworm

# FFmpeg pour le montage, Montserrat pour les sous-titres, Noto Color Emoji pour les emoji de scène
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fontconfig fonts-montserrat fonts-noto-color-emoji tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 app

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY shortsfactory ./shortsfactory
COPY assets ./assets
RUN mkdir -p /app/data && chown -R app:app /app/data

ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Paris \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8080
USER app
VOLUME ["/app/data"]
EXPOSE 8080

# 200 seulement si la base répond ET que les workers et le planificateur tournent
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('WEB_PORT','8080'), timeout=4)"

ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "shortsfactory", "serve"]
