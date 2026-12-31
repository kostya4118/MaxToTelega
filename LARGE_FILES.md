# Файлы больше 50 МБ

Облачный Bot API (`api.telegram.org`) разрешает боту отправлять файлы до 50 МБ
и скачивать до 20 МБ. Из-за второго лимита даже в MAX из Telegram уходит не
больше 20 МБ.

Оба лимита снимает свой Bot API server — официальный `telegram-bot-api` в
режиме `--local`. Через него бот отправляет до 2000 МБ и скачивает без
ограничений. Для пользователей ничего не меняется: файлы приходят обычными
вложениями.

Мост при этом гонит крупные файлы через диск, а не через память: всё, что
больше 20 МБ, пишется во временный файл в `data/tmp` и удаляется сразу после
отправки. Брошенные при аварийной остановке куски чистятся при старте.

## Временные ссылки через облачный Bot API

С `DOWNLOAD_PUBLIC_URL` мост вместо слишком крупного вложения из MAX
присылает в ту же тему ссылку на скачивание. Она действует 24 часа и доступна
любому, у кого есть её полный адрес. Размер одного файла ограничен 1 ГиБ,
общий объём кеша `data/downloads` — 4 ГиБ. Истёкшие файлы удаляются автоматически.
Для Telegram → MAX сохраняется лимит скачивания облачного Bot API.

В HTTPS-блоке Nginx добавь отдельный маршрут. Журнал запросов здесь отключён,
чтобы ссылки не попадали в него.

```nginx
location ^~ /maxtotelega-files/ {
    access_log off;
    error_log /dev/null crit;
    proxy_buffering off;
    proxy_cache off;
    proxy_pass http://127.0.0.1:8091/;
}
```

Проверь `nginx -t`, перезагрузи Nginx и задай в `.env`
`DOWNLOAD_PUBLIC_URL=https://публичный-домен/maxtotelega-files`. После
перезапуска моста проверь пересылку документа размером больше 50 МБ из MAX.
При запуске моста в Docker используй сеть хоста, чтобы Nginx мог обратиться
к слушателю на `127.0.0.1`.

## 1. Ключи API для локального Bot API

На [my.telegram.org](https://my.telegram.org) войди своим номером и открой
**API development tools**. Создай приложение (название любое) и сохрани
`api_id` и `api_hash`. Это не токен бота — ключи привязаны к твоему аккаунту
Telegram, никому их не отдавай.

## 2. Сервер

```bash
mkdir -p /var/lib/telegram-bot-api
docker run -d --name telegram-bot-api --restart unless-stopped \
  -p 127.0.0.1:8081:8081 \
  -e TELEGRAM_API_ID=<api_id> \
  -e TELEGRAM_API_HASH=<api_hash> \
  -e TELEGRAM_LOCAL=1 \
  -v /var/lib/telegram-bot-api:/var/lib/telegram-bot-api \
  aiogram/telegram-bot-api:latest
```

Порт открыт только на `127.0.0.1` — снаружи сервер недоступен, и так должно
остаться: через него можно управлять ботом.

Каталог смонтирован по **одинаковому** пути в контейнере и на хосте. В
локальном режиме сервер отдаёт боту не ссылку на файл, а путь на диске, и мост
читает файл по этому пути напрямую.

## 3. Доступ моста к файлам сервера

Мост работает под `maxbridge`, а файлы создаёт контейнер. Дай мосту право на
чтение — и для будущих файлов тоже:

```bash
apt install -y acl
setfacl -R -m u:maxbridge:rX /var/lib/telegram-bot-api
setfacl -R -d -m u:maxbridge:rX /var/lib/telegram-bot-api
sudo -u maxbridge ls /var/lib/telegram-bot-api && echo "доступ есть"
```

Без этого всё, что отправляют из Telegram в MAX, будет падать с
`Permission denied`.

## 4. Переключить бота

Пока бот зарегистрирован в облаке, свой сервер не получит его обновления.
Сначала выписываем бота из облака, затем указываем мосту новый адрес:

```bash
sudo systemctl stop maxtotelega
cd /opt/maxtotelega/app
TOKEN=$(sed -n 's/^TELEGRAM_BOT_TOKEN=//p' .env | tr -d '"'"'"' \r')
curl -s "https://api.telegram.org/bot${TOKEN}/logOut"
```

Ответ должен быть `{"ok":true,"result":true}`. **После этого 10 минут бота
нельзя вернуть в облако** — так устроен Telegram.

```bash
echo 'TELEGRAM_API_URL=http://127.0.0.1:8081' >> .env
sudo systemctl start maxtotelega
```

## 5. Проверить

```bash
curl -s "http://127.0.0.1:8081/bot${TOKEN}/getMe"
sudo journalctl -u maxtotelega -n 20 --no-pager | grep -E "Bot API|Поднято"
```

В логе моста ждём `Bot API: свой сервер http://127.0.0.1:8081` и
`Поднято аккаунтов: N`. Затем перешли файл крупнее 50 МБ в обе стороны.

Скрипт ротации прокси (`scripts/start-mtproxy.sh`) подхватит новый адрес из
`.env` сам: ссылки подписчикам пойдут через тот же сервер.

## 6. Чистка кеша сервера

Скачанные ботом файлы сервер хранит у себя бессрочно. Мосту они нужны минуты,
поэтому раз в сутки удаляем всё старше суток:

```bash
(crontab -l 2>/dev/null; echo '30 4 * * * find /var/lib/telegram-bot-api -mindepth 3 -type f -mmin +1440 -regextype posix-extended -regex ".*/(documents|videos|photos|voice|video_notes|music|animations|stickers|thumbnails|temp)/.*" -delete') | crontab -
```

Служебные файлы сервера (`td.binlog` и прочее) лежат уровнем выше и под
выражение не попадают.

## Потолок размера

Если места на диске мало, ограничь размер пересылаемых файлов:

```bash
echo 'MAX_FILE_MB=500' >> /opt/maxtotelega/app/.env
sudo systemctl restart maxtotelega
```

Крупнее потолка мост не пересылает и пишет об этом в тему. Поднять потолок
выше возможностей сервера нельзя — Telegram такой файл всё равно отклонит.

## Откат на облако

```bash
sudo systemctl stop maxtotelega
cd /opt/maxtotelega/app
TOKEN=$(sed -n 's/^TELEGRAM_BOT_TOKEN=//p' .env | tr -d '"'"'"' \r')
curl -s "http://127.0.0.1:8081/bot${TOKEN}/logOut"
sed -i '/^TELEGRAM_API_URL=/d' .env
sudo systemctl start maxtotelega
docker rm -f telegram-bot-api
```

Если облако какое-то время отвечает ошибкой — подожди: после `logOut` вернуть
бота можно не раньше чем через 10 минут.
