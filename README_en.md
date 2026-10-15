[Русский](/README.md) 

# AudiobooksGreenProxy

This is a self-hosted proxy to work in conjunction with the audiobook player [AudiobooksGreen](https://github.com/fabrikant/AudiobooksGreen).

# Installation and Launch Methods

## Docker compose - from a pre-built image (recommended)
Create a directory on your server. In it, create a **docker-compose.yml** file with content from the [docker-compose.yml.example](https://github.com/fabrikant/AudiobooksGreenProxy/blob/main/docker-compose.yml.example) file. Following the recommendations in the comments, set your own values.

Next to the **docker-compose.yml** file, create a **data** directory.

### Launch
```
docker compose up -d
```

### Stop
```
docker compose down
```

### Update
```
docker compose pull
docker compose down
docker compose up -d
docker image prune
```

# Building a Docker image from source

```
docker build -t audiobooks_green_proxy .
```

Launch it the same way as in the previous section. Only in the **docker-compose.yml** file, you need to replace the image name with the one you have in your system.
You can view image names using the command:
```
docker image ls -a
```

# Running Python Code

### Virtual environment setup and configuration
```
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install --upgrade -r requirements.txt
mkdir data
deactivate
```

### Launch
Activate the virtual environment
```
source .venv/bin/activate
```

Set environment variables (if required)
```
export SSL_CERT_FILE=./data/fullchain.pem
export SSL_PRIVATE_KEY_FILE=./data/privkey.pem
```

Launch proxy
```
python3 books_proxy.py
```

# Splitting large files into chapters (optional)

Books that consist of one huge file (typically a single `.m4b`) are slow to seek on the watch and fragile to download. The proxy can serve such files to the watch as **one file per chapter**:

- files are cut without re-encoding (`ffmpeg -c copy`), so quality is untouched;
- the cut files cover the original timeline exactly, so playback progress keeps syncing with Audiobookshelf;
- next / previous track on the watch jumps between chapters;
- files without chapters are cut into parts of `SPLIT_FALLBACK_SEGMENT_MIN` minutes.

The feature is **off by default** and is meant for people who run **their own** proxy: cutting books costs CPU and disk on the proxy host. To use it:

1. Set `SPLIT_ENABLED=true` in `docker-compose.yml` (see the other `SPLIT_*` options in [docker-compose.yml.example](docker-compose.yml.example)). The Docker image already contains ffmpeg; when running the Python code directly, install ffmpeg yourself.
2. In the watch app, enter the address of your proxy and enable **Split large files**.
3. Books that already have a file list on the watch are not affected. Remove such a book from the playlist, sync, add it back and sync again.

The proxy keeps the cut files in `/app/data/split_cache` and deletes them `SPLIT_CACHE_WINDOW_MIN` minutes (60 by default) after a sync started. If the proxy runs next to Audiobookshelf, `ABS_LIBRARY_PATH_MAP` lets it read the library directly instead of downloading every source file.

## Using the watch app from the Connect IQ store (passthrough)

The **Split large files** option exists only in builds of the watch app that include it. With the store version you can still get chapters by letting the proxy stand in for Audiobookshelf:

1. In `docker-compose.yml` set `SPLIT_ENABLED=true`, `ABS_PASSTHROUGH=true` and `SERVER_ENDPOINT` (the address of Audiobookshelf as seen from the proxy container, e.g. `http://audiobookshelf:80`).
2. In the watch app settings set **Server** to the address of the proxy (the same value as **Your proxy**).

The proxy forwards only the requests the watch app makes (login, playlists, covers, file downloads, progress) and answers 404 to everything else, so other Audiobookshelf clients can't use the proxy address.

### Tests
```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests
```
