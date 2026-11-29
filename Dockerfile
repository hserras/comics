FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/hserras/comics"

# aria2c é opcional: descarrega mais depressa, e sem ele a app usa o download em Python
RUN apt-get update \
    && apt-get install -y --no-install-recommends aria2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# O contentor corre com o UID/GID definido no compose, que pode não ter pasta pessoal
ENV HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8080 \
    LIBRARY_DIR=/comics \
    DATA_DIR=/data

EXPOSE 8080

CMD ["python", "webapp.py"]
