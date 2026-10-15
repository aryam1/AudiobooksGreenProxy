FROM python:3.12-slim

WORKDIR /app

# ffmpeg режет большие файлы на главы (SPLIT_ENABLED).
# Статическая сборка: только сам ffmpeg, без библиотек Debian
# ffmpeg cuts large files into chapters (SPLIT_ENABLED).
# A static build: just the ffmpeg binary, none of Debian's libraries
COPY --from=docker.io/mwader/static-ffmpeg:9.0.2 /ffmpeg /usr/local/bin/ffmpeg

# Установка зависимостей (используем кэш BuildKit для pip)
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

RUN mkdir -p /app/data
COPY audiobookshelf ./audiobookshelf
COPY tg_bot ./tg_bot
COPY utils ./utils

COPY *.py ./

ENTRYPOINT ["python", "books_proxy.py"]
