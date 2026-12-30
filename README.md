# Kobra X Mainsail and Fluidd

**KIAUH-подобный TUI-скрипт + эмулятор Moonraker для принтеров Anycubic Kobra.**
Ставит **настоящие Mainsail или Fluidd** из их оригинальных GitHub-релизов на домашний
сервер (Linux/мини-ПК/Raspberry Pi) и управляет принтерами Anycubic Kobra (Kobra X,
Kobra 4 и др.) из этих веб-интерфейсов, OrcaSlicer и любого Moonraker-клиента — без
Klipper, без перепрошивки и без Raspberry Pi внутри принтера.

Протокол принтера реализован по исследованию проекта
[NatHacks/Kobralink](https://github.com/nathacks/Kobralink). Подробный конспект протокола:
[docs/PROTOCOL.md](docs/PROTOCOL.md).

## Скриншоты

Mainsail (оригинальный релиз) с живым Anycubic Kobra X, подключённым через мост: состояние
печати, температуры, веб-камера, консоль и файлы с принтера в папке `printer/`.

![Mainsail — панель управления и веб-камера](docs/screenshots/mainsail-dashboard.png)

![Mainsail — файлы G-code и папка printer с файлами принтера](docs/screenshots/mainsail-files.png)

Так же работает и Fluidd — оба UI устанавливаются из оригинальных релизов и могут
одновременно работать на разных портах.

## Что умеет

- **TUI в стиле KIAUH**: установка/обновление Mainsail и Fluidd, добавление принтеров по IP,
  управление сервисом, просмотр логов, systemd-юнит. Работает по SSH в любом терминале.
- **Установка Mainsail/Fluidd из оригинальных репозиториев**:
  - Mainsail — `https://github.com/mainsail-crew/mainsail/releases` (`mainsail.zip`)
  - Fluidd — `https://github.com/fluidd-core/fluidd/releases` (`fluidd.zip`)
  Скачивается последний релиз (или указанная версия), проверяется ZIP, распаковывается в
  `~/.local/share/kobra-x-mainsail-and-fluidd/ui/<ui>`.
- **Автоопределение принтера по IP**: запрашивает `/info` → `/ctrl`, расшифровывает
  AES-128-CBC учётные данные MQTT (нужно только включить LAN mode на принтере).
- **Эмуляция Moonraker** на каждый принтер (HTTP + WebSocket JSON-RPC, порты `7125`, `7126`, …):
  - температуры, целевые температуры, вентилятор, скорость, позиция, слои, прогресс;
  - pause / resume / cancel, старт печати, загрузка G-code, библиотека файлов с
    метаданными и миниатюрами из G-code;
  - история печати, база настроек Mainsail/Fluidd (`server.database.*`), job queue;
  - `configfile` с макросами `PAUSE`, `RESUME`, `CANCEL_PRINT`;
  - слоты ACE/toolhead в виде объекта `mmu` (видно в Mainsail/Fluidd);
  - подсветка камеры/камеры принтера как `output_pin kobra_light` — в Mainsail
    (раздел *Miscellaneous*) и Fluidd (*Вентиляторы и выходы*) появляется переключатель
    «Kobra Light», отправляющий `SET_PIN PIN=kobra_light VALUE=0|1`;
  - веб-камера: RTSP/FLV принтера → MJPEG (`/camera/stream`, `/camera/snapshot`) через `ffmpeg`
    (поддерживаются FFmpeg 4–9, включая удалённый в 9-й версии `-vsync`);
  - gcode-скрипты, которые шлют Mainsail/Fluidd: `M104/M109/M140/M190`, `M106/M107`,
    `M220`, `SET_HEATER_TEMPERATURE`, `SET_FAN_SPEED`, `G28`, `G90/G91`, `G0/G1`, `M84` и др.;
  - **лимиты в `printer.cfg`**: у каждого принтера есть Klipper-подобный файл
    `~/.config/kobra-x-mainsail-and-fluidd/printers/<id>/printer.cfg` с размерами стола (`[stepper_x|y|z]`
    `position_min/position_max`), максимальными температурами (`[extruder] max_temp`,
    `[heater_bed] max_temp`) и параметрами `[printer]` (`max_velocity/max_accel` для
    `configfile`). Мост отклоняет перемещения за пределы и нагрев выше максимума
    (например, `G1 X700` или `M140 S700`), а изменения файла подхватываются без
    перезапуска.
  - **эмуляция компонентов Moonraker** (`moonraker.conf` рядом с `printer.cfg`):
    - **Spoolman**: секция `[spoolman] server: http://127.0.0.1:7912` — мост отдаёт
      `server.spoolman.*` (`status`, `spool_id`/`post_spool_id`, `proxy`), уведомления
      `notify_spoolman_status_changed` / `notify_active_spool_set` и списывает расход
      филамента (`supplies_usage`) в выбранную катушку. В Mainsail/Fluidd появляется
      панель Spoolman; сам сервер Spoolman запускается отдельно (Docker/systemd).
    - **Telegram-бот**: секция `[telegram] token: ...`, `chat_id: ...` — встроенный бот
      на long polling через `aiohttp` (без новых зависимостей): уведомления о старте,
      паузе, завершении, отмене, ошибке и потере связи; команды `/status`, `/pause`,
      `/resume`, `/cancel` (с подтверждением), `/photo` (снимок камеры), `/help`.
- **Один интерфейс на все принтеры**: каждый принтер получает свой порт; на этом же порту
  отдаётся активный UI (Mainsail или Fluidd), поэтому веб-интерфейс и Moonraker API
  работают на одном origin без CORS и прокси.
- **OrcaSlicer**: тип подключения Moonraker, хост `http://<ip-сервера>:<порт-принтера>`.
- **Fake-принтер** для проверки без железа: `kobra-x-mainsail-and-fluidd fake-printer`.

Проверено в headless Chromium: реальные сборки Mainsail v2.20.0 и Fluidd v1.39.0
загружаются, показывают живое состояние печати, файлы с метаданными/миниатюрами, историю,
макросы, температуры и принимают загрузку файлов.

## Установка

Требования: Linux, Python 3.10+ с модулем `venv` (в Debian/Ubuntu ставится отдельным
пакетом `python3.X-venv`, например `sudo apt install python3.13-venv`), `ffmpeg`
(опционально, для камеры: `sudo apt install ffmpeg`), доступ к GitHub (для скачивания
Mainsail/Fluidd). Принтер и сервер в одной LAN. Если чего-то не хватает, `install.sh`
и `kobra-x-mainsail-and-fluidd status` подскажут нужный пакет; без `ffmpeg` мост работает, но
веб-камера (`/camera/*`) отключена.

```bash
git clone https://github.com/OLEGator-Screb/kobra-x-mainsail-and-fluidd.git
cd kobra-x-mainsail-and-fluidd
./install.sh
```

Скрипт создаёт venv в `~/.local/share/kobra-x-mainsail-and-fluidd/venv`, ставит пакет и кладёт
исполняемый файл `~/.local/bin/kobra-x-mainsail-and-fluidd` (добавьте `~/.local/bin` в `PATH`, если нужно).

При обновлении со старого имени `kobra-bridge` скрипт сам переносит конфиг и данные из
`~/.config/kobra-bridge` и `~/.local/share/kobra-bridge` (принтеры, `printer.cfg`,
`moonraker.conf`, UI, G-code, история, база) в новые каталоги; venv пересоздаётся, старый
лаунчер удаляется.

Запуск TUI:

```bash
kobra-x-mainsail-and-fluidd
```

Также можно запускать без установки (из venv):

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/kobra-x-mainsail-and-fluidd
```

## Быстрый старт (TUI)

1. На принтере: **Settings → LAN mode → Enable**.
2. `kobra-x-mainsail-and-fluidd` → **1) [UI]** → установить Mainsail или Fluidd (можно
   поставить оба; активный переключается там же, а для одновременной работы каждому UI
   можно задать свой порт — **Set a dedicated port for Mainsail / Fluidd**).
3. **2) [Printers] → Add printer** → ввести IP принтера. TUI сам восстановит учётные данные;
   порт моста и веб-интерфейса можно указать вручную или оставить пустым — тогда
   выделится первый свободный (`7125`, `7126`, …). Сменить порт позже: **Change bridge /
   web UI port**.
4. Сервис запустится автоматически. Открыть в браузере:
   `http://<ip-сервера>:<порт-принтера>/` — это Mainsail/Fluidd **и** Moonraker API.
5. OrcaSlicer: физический принтер → **Moonraker** → host `http://<ip-сервера>:<порт>`.

## CLI

```
kobra-x-mainsail-and-fluidd                          # TUI (по умолчанию)
kobra-x-mainsail-and-fluidd install-ui mainsail      # установить/обновить Mainsail (или fluidd)
kobra-x-mainsail-and-fluidd install-ui fluidd --version v1.39.0
kobra-x-mainsail-and-fluidd ui mainsail|fluidd       # переключить активный UI
kobra-x-mainsail-and-fluidd ui                       # показать установленные UI
kobra-x-mainsail-and-fluidd ui-port fluidd 7126      # отдельный порт для Fluidd (Mainsail остаётся на 7125)
kobra-x-mainsail-and-fluidd ui-port mainsail 7125    # закрепить Mainsail за основным портом
kobra-x-mainsail-and-fluidd ui-port fluidd off       # убрать отдельный порт
kobra-x-mainsail-and-fluidd port <id|name|ip> [порт] # показать/сменить основной порт Moonraker+UI
kobra-x-mainsail-and-fluidd probe 192.168.1.50       # проверить /info + /ctrl (без сохранения)
kobra-x-mainsail-and-fluidd add 192.168.1.50 [--name "Kobra X"] [--http-port 18910] [--mqtt-port 9883] [--port 7125]
kobra-x-mainsail-and-fluidd list                     # принтеры + живой статус
kobra-x-mainsail-and-fluidd remove <id|name|ip>
kobra-x-mainsail-and-fluidd rename <id|name|ip> "Новое имя"
kobra-x-mainsail-and-fluidd start|stop|restart|status
kobra-x-mainsail-and-fluidd logs -n 100
kobra-x-mainsail-and-fluidd urls                     # адреса Moonraker/UI и OrcaSlicer
kobra-x-mainsail-and-fluidd systemd-install          # systemd --user unit
kobra-x-mainsail-and-fluidd serve [--verbose]        # демон в переднем плане
kobra-x-mainsail-and-fluidd fake-printer             # тестовый принтер на 127.0.0.1:18910/9883
```

## Файлы и порты

| Что | Где |
|---|---|
| Конфиг (права `0600`, там хранятся MQTT-пароли) | `~/.config/kobra-x-mainsail-and-fluidd/config.json` |
| Лимиты принтера (`printer.cfg`, правится вручную) | `~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/printer.cfg` |
| Компоненты Moonraker: Spoolman, Telegram (`moonraker.conf`) | `~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/moonraker.conf` |
| Данные | `~/.local/share/kobra-x-mainsail-and-fluidd/` |
| Установленные UI | `~/.local/share/kobra-x-mainsail-and-fluidd/ui/{mainsail,fluidd}` |
| Библиотека G-code | `~/.local/share/kobra-x-mainsail-and-fluidd/gcodes/` |
| История печати | `~/.local/share/kobra-x-mainsail-and-fluidd/jobs-<printer-id>.json` |
| База Moonraker (настройки UI) | `~/.local/share/kobra-x-mainsail-and-fluidd/db-<printer-id>.json` |
| Лог демона | `~/.local/share/kobra-x-mainsail-and-fluidd/bridge.log` |
| PID | `~/.local/share/kobra-x-mainsail-and-fluidd/bridge.pid` |
| Moonraker/UI порты | по принтеру (`7125`, `7126`, … по умолчанию), меняются через `port`/`ui-port` или TUI |

Два UI одновременно: по умолчанию в корне порта принтера отдаётся активный Mainsail/Fluidd
(`ui mainsail|fluidd`). Если задать `ui-port` для второго UI (например, `fluidd` → `7126`),
он откроется на своём порту вместе с полным Moonraker API; порт, совпадающий с основным
портом принтера, наоборот, закрепляет UI за основным портом. Занятые порты (в том числе
другого принтера) не назначаются, а смена портов перезапускает мост — при активной печати
команда откажется это делать.

Переопределить пути можно переменными `KOBRA_CONFIG`, `KOBRA_DATA_DIR`, `KOBRA_CERTS_DIR`.
Каждый принтер слушает `0.0.0.0:<port>`. **Moonraker-порты без авторизации** (как у
обычного Moonraker в доверенной LAN). Не публикуйте их в интернет без reverse-proxy с
авторизацией.

## Systemd

```bash
kobra-x-mainsail-and-fluidd systemd-install
# или вручную создать ~/.config/systemd/user/kobra-x-mainsail-and-fluidd.service
loginctl enable-linger $USER   # чтобы сервис жил без открытой сессии
```

TUI также показывает и «хвостит» лог сервиса.

## Тестирование без принтера

```bash
kobra-x-mainsail-and-fluidd fake-printer --printing        # уже «печатает» (прогресс, слои, ACE)
# в другом терминале:
kobra-x-mainsail-and-fluidd add 127.0.0.1 --name "Fake Kobra"
kobra-x-mainsail-and-fluidd install-ui mainsail
kobra-x-mainsail-and-fluidd status
```

Fake-принтер реализует HTTP `/info`, `/ctrl`, `/gcode_upload` и MQTT/TLS на порту 9883 с
тем же клиентским сертификатом. Он также используется в автотестах:

```bash
pip install -e '.[dev]'
pytest -q
```

## Архитектура

```
Mainsail/Fluidd (оригинальные релизы) ──HTTP/WS──► MoonrakerServer (:7125, :7126, …)
                                                          │
                                                   PrinterBridge (asyncio)
                                                          │ MQTT/TLS :9883 + HTTP :18910
                                                          ▼
                                                Anycubic Kobra X / Kobra 4 / …
```

- `credentials.py` — `/info` + `/ctrl`, подпись, AES-128-CBC.
- `kobra_client.py` — MQTT/TLS клиент (paho-mqtt), запросы/ответы по `msgid`, загрузка G-code.
- `printer.py` — состояние принтера, опрос, AMS, G-code команды, объекты Klipper/Moonraker.
- `moonraker.py` — HTTP/WebSocket API Moonraker, статика UI, база данных, история, камера-роуты.
- `ui_install.py` — скачивание и установка Mainsail/Fluidd из оригинальных релизов.
- `service.py` — демон, PID/фон, systemd.
- `tui.py` / `cli.py` — TUI в стиле KIAUH и CLI.
- `fake_printer.py` — эмулятор принтера для тестов.
- `docs/PROTOCOL.md` — разобранный протокол Anycubic Kobra LAN.

## Ограничения и замечания

- Официально проверены Kobra X и Kobra 4; остальные модели (Kobra 3/3 V2/3 Max/S1/S1 Max)
  используют тот же протокол, но не тестировались на реальном железе.
- Нет API-ключей/авторизации на Moonraker-портах (Mainsail не умеет API-ключи; для Fluidd/Orca
  в LAN это обычно приемлемо).
- Нет прошивки/обновления Klipper, слайсинга и AI-детекции дефектов — это мост управления.
- Поддержан базовый G-code (нагрев, вентилятор, скорость, парковка, относительные перемещения).
  Произвольные макросы Klipper не исполняются. Ручные перемещения и нагрев ограничены
  файлом `printer.cfg` принтера (см. выше); сам G-code печати уходит на принтер целиком и
  проверяется только штатной прошивкой.
- Загружать произвольные Python-компоненты Moonraker/Klipper нельзя (это не настоящий
  Moonraker); эмулируются нужные API: встроенные компоненты, `spoolman`, встроенный
  Telegram-бот. Сторонние сервисы вроде `moonraker-telegram-bot` отдельно не тестировались.
- Камера требует `ffmpeg` и поток `rtspUrl` от принтера; при отсутствии потока эндпоинты
  возвращают 503. На Kobra X прошивка управляет подсветкой только вкл/выкл (яркость всегда
  100%), поэтому в UI это переключатель, а не слайдер.
- URL камеры строится по `Host` запроса браузера, чтобы поток был same-origin с UI (Mainsail
  загружает MJPEG через `fetch`); при работе за reverse-proxy учитывается `X-Forwarded-Proto`.
- Файлы G-code с подкаталогами поддерживаются в библиотеке, но имя для принтера лучше
  держать плоским (без `/`).

## Лицензия и благодарности

- Проект распространяется под **GPL-3.0** (см. `LICENSE`), поскольку использует
  сертификаты Anycubic Slicer Next и знания о протоколе из GPL-проекта Kobralink.
- Сертификаты `certs/anycubic_slicer.*` — сторонний материал Anycubic, включены для
  совместимости (срок действия до 2123 года). См. `THIRD_PARTY_NOTICES.md`.
- Mainsail и Fluidd не входят в репозиторий: они скачиваются во время установки из своих
  оригинальных релизов и сохраняют собственные лицензии.
- Огромная благодарность [NatHacks/Kobralink](https://github.com/nathacks/Kobralink) за
  обратную разработку протокола.
