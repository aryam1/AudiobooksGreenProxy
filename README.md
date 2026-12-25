# AudiobooksGreenProxy

A self-hosted proxy between a Garmin watch running [Audiobooks Green](https://github.com/fabrikant/AudiobooksGreen) and an [Audiobookshelf](https://www.audiobookshelf.org/) server.

This is a fork of [fabrikant/AudiobooksGreenProxy](https://github.com/fabrikant/AudiobooksGreenProxy). It adds:

- **Chapter splitting**: large single-file books are sent to the watch as one file per chapter.
- **Audiobookshelf passthrough**: splitting works with the unmodified watch app from the Connect IQ store.
- **`SERVER_ENDPOINT`**: the proxy can reach Audiobookshelf over the local Docker network.

All of this is meant for a proxy you host for yourself, and is off by default. **`PERSONAL_HOST=true` turns it all on.** Without it the proxy only handles small requests, as the original does, and can be shared by many users.

# Quick start: splitting with the store app

You need Docker, an Audiobookshelf server, and a domain name with a valid HTTPS certificate for the proxy (Garmin devices refuse plain HTTP).

## 1. Create `docker-compose.yml`

This example assumes that Audiobookshelf runs in a container named `audiobookshelf` on a shared Docker network named `proxy`, and that a reverse proxy on that network handles HTTPS and forwards to port 8081.

```yaml
networks:
  proxy:
    external: true

services:
  audiobooks_green_proxy:
    image: ghcr.io/aryam1/audiobooks_green_proxy:latest
    container_name: audiobooks_green_proxy
    init: true
    networks:
      - proxy
    volumes:
      - ./data:/app/data
      # Your library on the host, read-only
      - /path/to/audiobooks:/abs-library:ro
    environment:
      - LOG_LEVEL=info
      # Turns on splitting, passthrough and the readable log
      - PERSONAL_HOST=true
      # Audiobookshelf as seen from this container
      - SERVER_ENDPOINT=http://audiobookshelf:80
      # <library path inside the Audiobookshelf container>:<path inside this container>
      - ABS_LIBRARY_PATH_MAP=/audiobooks:/abs-library
      # Keep the cut files long enough for a slow sync
      - SPLIT_CACHE_WINDOW_MIN=240
    restart: unless-stopped
```

`/abs-library` must start with `/` in both places. The library volume and `ABS_LIBRARY_PATH_MAP` are optional, but without them the proxy downloads each book from Audiobookshelf before cutting it.

See [docker-compose.yml.example](docker-compose.yml.example) for every option, including running without a reverse proxy.

## 2. Start it and check the setup

```
docker compose up -d
docker exec audiobooks_green_proxy ls /abs-library
docker logs audiobooks_green_proxy
```

The second command should list your books. The log should contain:

```
Audiobookshelf passthrough enabled. Upstream: http://audiobookshelf:80
Splitting of large files is enabled. Cache: ./data/split_cache, kept for 240 min after the last use
```

## 3. Set up the watch app

In the app settings in Garmin Connect, set both **Server** and **Your proxy** to the public address of the proxy, for example `https://absproxy.example.com`. The login and password are still those of your Audiobookshelf user, who needs permission to download.

Use this address only for the watch app. The proxy answers 404 to everything the watch doesn't need, so other Audiobookshelf clients must keep using the real server address.

## 4. Sync

New books are split automatically. Books already on the watch keep their files: sync to save your progress, remove the book from the playlist, sync, add it back and sync again.

# How splitting works

- A file with chapters, from Audiobookshelf or embedded, is split into them, whatever its size.
- A file without chapters is cut into parts of about 25 MB if it is at least 100 MB **or** 90 minutes long. The cuts can fall in the middle of a sentence. To avoid that, add chapters to the book in Audiobookshelf, whose chapter editor can look them up.
- MP3 files and AAC files (`.m4b`, `.m4a`, `.mp4`) are supported; anything else is sent whole.
- Files are cut without re-encoding (`ffmpeg -c copy`), so the audio quality doesn't change. Your library is never modified.
- The chapters cover the original timeline exactly, so progress keeps syncing with Audiobookshelf.
- Next / previous track on the watch jumps between chapters.
- The cut files are temporary. They take about as much disk space as the book and are deleted when the book hasn't been used for a while.

| Variable | Default | Meaning |
|---|---|---|
| `PERSONAL_HOST` | `false` | Turns on splitting, passthrough and the watch log; requires `SERVER_ENDPOINT` unless `ABS_PASSTHROUGH=false`. Each can still be set on its own |
| `SPLIT_ENABLED` | same as `PERSONAL_HOST` | Turns splitting on |
| `WATCH_LOG` | on if splitting or passthrough is | One readable line for everything the watch does, with user names, titles and positions. If off, the plain requests are logged instead |
| `ABS_PASSTHROUGH` | same as `PERSONAL_HOST` | Lets the store app use splitting; requires `SERVER_ENDPOINT` |
| `SPLIT_ALWAYS` | same as `ABS_PASSTHROUGH` | Split even if the watch app didn't ask for it |
| `SPLIT_MIN_FILE_MB` | `100` | Files without chapters: split from this size |
| `SPLIT_MIN_DURATION_MIN` | `90` | Files without chapters: split from this length |
| `SPLIT_CHUNK_MB` | `25` | Files without chapters: size of the parts (`0`: leave whole) |
| `SPLIT_MIN_SEGMENT_SEC` | `60` | Shorter chapters are merged into a neighbour |
| `SPLIT_MAX_SEGMENT_MIN` | `0` | Cut longer chapters into parts (`0`: never) |
| `SPLIT_MAX_SEGMENTS` | `0` | Maximum files per book; extra chapters are merged (`0`: no limit). The watch may be unable to store a list of more than about 200 files |
| `SPLIT_CACHE_WINDOW_MIN` | `60` | How long the cut files of a book are kept after they were last used |
| `SPLIT_CACHE_MAX_GB` | `20` | Cache size above which the oldest books are removed |
| `SPLIT_CACHE_DIR` | `./data/split_cache` | Where the cut files are kept |
| `SPLIT_FFMPEG_CONCURRENCY` | `2` | How many files are cut at the same time |
| `ABS_LIBRARY_PATH_MAP` | not set | Read the library directly; requires `SERVER_ENDPOINT`; separate several mappings with `;` |

# Troubleshooting

Everything the watch does is logged: logins, playlists, file lists, downloads and progress. Follow it with:

```
docker logs -f audiobooks_green_proxy
```

A progress sync looks like this. If nothing appears, the watch didn't reach the proxy.

```
Progress checked for 3 books
"Some Book" progress saved: 1:02:05 (45%)
```

- **`Mapped source ... not found, downloading instead`**: check the library volume and `ABS_LIBRARY_PATH_MAP`. If the path in the message starts with `/app/`, the leading `/` is missing in the mapping.
- **`aborted after ...` or `requested again`**: the connection dropped during a file. Keep the watch on its charger and close to the router.
- **`401 Unauthorized` when pausing**: the login of the watch has expired. The app only logs in again during a sync, and Audiobookshelf logins last an hour. Create an API key in Audiobookshelf for the user of the watch, put it in **API token** in the app settings, and clear the login and password.
- **The watch says the sync is complete, but the book isn't**: the app skips chapters that fail to download. Sync again; only the missing ones are downloaded.
- **Error `-101` on the watch**: too many requests are queued on the watch itself. Restart the watch and sync again.
- **Updating the container interrupts downloads**: wait until the watch has finished syncing.

# Updating

```
docker compose pull
docker compose up -d
docker image prune
```

# Using it without splitting

Leave `SPLIT_ENABLED` and `ABS_PASSTHROUGH` unset. In the watch app, set **Server** to your Audiobookshelf address and **Your proxy** to the address of this proxy.

If `SERVER_ENDPOINT` is set, the proxy sends every request to that server, whatever address the watch app gives.

# Building the image from source

```
docker build -t audiobooks_green_proxy .
```

Then use `audiobooks_green_proxy` as the image name in `docker-compose.yml`.

# Running the Python code

Splitting also requires `ffmpeg` on the `PATH` (the Docker image already contains it).

```
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install --upgrade -r requirements.txt
mkdir data
```

Set the environment variables you need, for example a certificate if there is no reverse proxy:

```
export SSL_CERT_FILE=./data/fullchain.pem
export SSL_PRIVATE_KEY_FILE=./data/privkey.pem
```

Start the proxy:

```
python3 books_proxy.py
```

## Tests

The tests also need `ffmpeg` and `ffprobe`; without them, most are skipped.

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests
```
