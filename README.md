[English](/README_en.md) 

# AudiobooksGreenProxy

Это self hosted прокси для работы в связке с плеером аудиокниг [AudiobooksGreen](https://github.com/fabrikant/AudiobooksGreen).

# Способы установки и запуска

## Docker compose - из готового образа (рекомендуется)
Создать на вашем сервере каталог. Создать в нем файл **docker-compose.yml** с содержимым из файла [docker-compose.yml.example](https://github.com/fabrikant/AudiobooksGreenProxy/blob/main/docker-compose.yml.example). Следуя рекомендациям из комментариев установить свои значения. 

Рядом с файлом **docker-compose.yml** создать каталог **data**

### Запуск
```
docker compose up -d
```

### Остановка
```
docker compose down
```

### Обновление
```
docker compose pull
docker compose down
docker compose up -d
docker image prune
```

# Сборка docker image из исходников

```
docker build -t audiobooks_green_proxy .
```

Запускать также как в предыдущем пункте. Только в файле **docker-compose.yml** нужно заменть имя image на то, которое у вас в системе.
Посмотреть имена image можно командой
```
docker image ls -a
```

# Запуск Python кода

### Установка и настройка виртуального окружения
```
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install --upgrade -r requirements.txt
mkdir data
deactivate
```

### Запуск
Активация виртуального окружения
```
source .venv/bin/activate
```

Установка переменных окружения (если это требуется)
```
export SSL_CERT_FILE=./data/fullchain.pem
export SSL_PRIVATE_KEY_FILE=./data/privkey.pem
```

Запуск прокси
```
python3 books_proxy.py 
```

# Разделение больших файлов на главы (опционально)

Книги, состоящие из одного огромного файла (обычно один `.m4b`), медленно перематываются на часах и ненадёжно загружаются. Прокси может отдавать такие файлы на часы **по одному файлу на главу**:

- файлы режутся без перекодирования (`ffmpeg -c copy`), качество не меняется;
- нарезанные файлы точно покрывают исходную шкалу времени, поэтому прогресс прослушивания по-прежнему синхронизируется с Audiobookshelf;
- следующий / предыдущий трек на часах переключает главы;
- файлы без глав режутся на части по `SPLIT_FALLBACK_SEGMENT_MIN` минут.

Функция **выключена по умолчанию** и предназначена для тех, кто запускает **собственный** прокси: нарезка книг нагружает процессор и диск сервера. Чтобы включить:

1. Установите `SPLIT_ENABLED=true` в `docker-compose.yml` (остальные параметры `SPLIT_*` описаны в [docker-compose.yml.example](docker-compose.yml.example)). В docker image ffmpeg уже есть; при запуске Python кода ffmpeg нужно установить самостоятельно.
2. В приложении на часах укажите адрес своего прокси и включите **Разделять большие файлы**.
3. Книги, список файлов которых уже есть на часах, не изменятся. Удалите такую книгу из плейлиста, синхронизируйте, добавьте обратно и синхронизируйте снова.

Нарезанные файлы хранятся в `/app/data/split_cache` и удаляются через `SPLIT_CACHE_WINDOW_MIN` минут (по умолчанию 60) после начала синхронизации. Если прокси работает рядом с Audiobookshelf, `ABS_LIBRARY_PATH_MAP` позволяет читать библиотеку напрямую, не скачивая каждый исходный файл.

## Приложение для часов из магазина Connect IQ (passthrough)

Параметр **Разделять большие файлы** есть только в сборках приложения, которые его поддерживают. С версией из магазина главы тоже можно получить, если прокси будет выступать вместо Audiobookshelf:

1. В `docker-compose.yml` установите `SPLIT_ENABLED=true`, `ABS_PASSTHROUGH=true` и `SERVER_ENDPOINT` (адрес Audiobookshelf, доступный из контейнера прокси, например `http://audiobookshelf:80`).
2. В настройках приложения на часах укажите в поле **Сервер** адрес прокси (то же значение, что и в поле **Ваш прокси**).

Прокси пересылает только те запросы, которые делает приложение на часах (вход, плейлисты, обложки, загрузка файлов, прогресс), а на всё остальное отвечает 404, поэтому другие клиенты Audiobookshelf не могут использовать адрес прокси.

### Тесты
```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests
```
