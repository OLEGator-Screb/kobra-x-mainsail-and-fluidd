# Протокол Anycubic Kobra (LAN mode) — конспект для Kobra X Mainsail and Fluidd

Материал собран по открытому проекту [NatHacks/Kobralink](https://github.com/nathacks/Kobralink)
(GPL-3.0) и проверен на его fake-printer. Ничего из этого не требует прошивки, Klipper или
Raspberry Pi: принтер сам публикует состояние в MQTT и принимает команды по HTTP/MQTT.

> В протоколе есть историческое написание топика `tempature` (без `r`) — так в прошивке,
> менять на `temperature` нельзя.

## 1. Обнаружение и получение учётных данных (HTTP :18910)

Включите на принтере **Settings → LAN mode**.

1. `GET http://<printer>:18910/info` → `{"token": "<строка >= 32 символов>"}`.
2. Сгенерировать `ts` (мс), `nonce` (6 случайных символов), подпись:
   ```
   sign = md5( md5(token[:16]) + decimal(ts) + nonce )
   ```
3. `POST http://<printer>:18910/ctrl?ts=<ts>&nonce=<nonce>&sign=<sign>&did=random`
   → `{"code": 200, "data": {"token": "<iv>", "info": "<base64>"}}`.
   - `code = 19002` — достигнут лимит подключений (закрыть Anycubic Slicer / мобильное приложение).
   - `data.token` — это IV (16 байт, ASCII-строка).
4. Расшифровать `data.info`:
   - AES-128-CBC, ключ = `token[16:32]` (16 ASCII-символов), IV = `data.token`,
     PKCS#7 padding, base64-декодирование.
   - JSON внутри: `ip`, `username`, `password`, `deviceId`, `modeId`, `modelName`.

`modeId` определяет модель: 20024 Kobra 3, 20025 S1, 20026 Kobra 3 Max, 20027 Kobra 3 V2,
20028 Kobra 4, 20029 S1 Max, 20030 Kobra X. Остальные модели используют тот же протокол
(не проверены).

## 2. MQTT поверх TLS (:9883)

- TLS c клиентским сертификатом Anycubic Slicer Next (`anycubic_slicer.crt/.key` в
  `src/kobra_x_mainsail_and_fluidd/certs/`) и `username`/`password` из `/ctrl`.
- `clientId` произвольный, keepalive 60, MQTT 3.1.1, QoS 0.
- Сертификат сервера принтера самоподписанный — проверка отключена.
- Подписка:
  ```
  anycubic/anycubicCloud/v1/printer/public/<modeId>/<deviceId>/#
  ```
- Команды (slicer/OrcaSlicer-подобный канал):
  ```
  anycubic/anycubicCloud/v1/slicer/printer/<modeId>/<deviceId>/<type>
  ```
- Команды «веб-канала» (часть настроек принимается только тут):
  ```
  anycubic/anycubicCloud/v1/web/printer/<modeId>/<deviceId>/<type>
  ```
- Формат запроса:
  ```json
  {"type": "<type>", "action": "<action>", "msgid": "<uuid>", "timestamp": 1690000000000, "data": {...}}
  ```
- Ответ приходит в топик `.../public/<modeId>/<deviceId>/<type>/report`:
  ```json
  {"type": "...", "action": "...", "msgid": "<тот же>", "timestamp": ...,
   "code": 200, "state": "done|failed|printing|paused|updated|free|finished|stoped|...",
   "msg": "...", "data": {...}}
  ```
  Ответ сопоставляется по `msgid` (или по паре `type/report` + `action`).

### Команды

| type / action | data | Назначение |
|---|---|---|
| `info/query` | — | полное состояние, температуры, URL-ы, проект печати, фичи |
| `status/query` | — | краткий статус |
| `print/query` | — | прогресс/слой/время/расход (ответ только во время печати/паузы) |
| `print/start` | `PrintStartPayload` | запуск печати |
| `print/pause`, `print/resume`, `print/stop` | `{"taskid": "<id>"}` | пауза/продолжить/отмена |
| `print/update` (web) | `{"taskid": ..., "settings": {"print_speed_mode": 1..4, "target_nozzle_temp": 215, "target_hotbed_temp": 60}}` | скорость и температуры во время печати |
| `tempature/set` (web) | `{"type": 0/1/2, "target_nozzle_temp": 220, "target_hotbed_temp": 60}` | нагрев в простое: 0 — сопло, 1 — стол, 2 — оба |
| `fan/setSpeed` | `{"fan_speed_pct": 0..100}` | вентилятор детали |
| `light/control` | `{"type": 3, "status": 0/1, "brightness": 0..100}` | лампа камеры |
| `light/query` (web) | — | состояние лампы |
| `peripherie/query` | — | `{camera, udisk, multiColorBox}` |
| `multiColorBox/getInfo` | — | слоты ACE / toolhead |
| `multiColorBox/setInfo` (web) | `{"multi_color_box":[{"id":0,"slots":[{"index":0,"type":"PLA","color":[r,g,b]}]}]}` | материал/цвет слота |
| `multiColorBox/feedFilament` | `{"multi_color_box":[{"id":0,"feed_status":{"slot_index":0,"type":1\|2}}]}` | подача/откат (1 — подать, 2 — откатить) |
| `multiColorBox/setAutoFeed` | `{"multi_color_box":[{"id":0,"auto_feed":0\|1}]}` | авто-подача |
| `multiColorBox/setDry` | `{"multi_color_box":[{"id":0,"drying_status":{"status":0\|1,"target_temp":45,"duration":240,"remain_time":240}}]}` | сушка ACE |
| `axis/query` | — | реальная позиция X/Y/Z (мм) |
| `axis/move` | `{"axis": 1\|2\|3, "move_type": 0\|1\|2, "distance": мм}` | 1/2/3 = X/Y/Z; 0 — минус, 1 — плюс, 2 — домой (3=Z, 4=XY, 5=все) |
| `axis/turnOff` | — | отключить моторы |
| `file/listLocal` | `{"page_num":1,"page_size":1000,"path":"/"}` | файлы на принтере |
| `file/fileDetails` | `{"root":"local","filename":"..."}` | миниатюра/объекты файла |
| `file/deleteBatch` | `{"root":"local","files":[{"path":"/","filename":"..."}]}` | удаление файлов |
| `skip/query_obj`, `skip/start` | `{"objects_skip_parts": ["ObjA"]}` | пропуск объектов |
| `video/startCapture`, `video/stopCapture` | — | запуск/остановка RTSP/FLV-камеры |

### Ключевые ответы

`info/query` (`data`): `printerName`, `model`, `version`, `state`, `temp{curr_nozzle_temp,
target_nozzle_temp, curr_hotbed_temp, target_hotbed_temp}`, `urls{fileUploadurl, rtspUrl}`,
`fan_speed_pct`, `print_speed_mode`, `features{auto_leveling_support, ...}`,
`project{state, filename, taskid, progress(%), print_time(мин), remain_time(мин),
curr_layer, total_layers}` (только при активной печати).

`print/query` / `print/pause` / `print/resume` / `print/start` (`data`):
`filename`, `progress`, `print_time`, `remain_time`, `curr_layer`, `total_layers`, `taskid`,
`supplies_usage` (мм филамента), `settings{print_speed_mode, fan_speed_pct,
target_nozzle_temp, target_hotbed_temp, z_comp}`.
При `print/stop` ответ имеет `state: "stoped"` (так в прошивке), при завершении —
`state: "finished"`.

Состояния (`state`): `free`, `busy`, `printing`, `preheating`, `auto_leveling`, `vibrating`,
`flow_calibrating`, `pausing`, `paused`, `pause`, `resuming`, `resumed`, `stopping`,
`stoped`, `finished`, `failed`, `canceled` и др. `print/pause` может вернуть `state:"paused"`
вместе с `code: 11842, msg: "filament jam"` — это причина паузы, а не отказ команды;
отказ — только `state:"failed"`.

## 3. Загрузка G-code (HTTP :18910)

`urls.fileUploadurl` из `info/query` содержит токен: `.../gcode_upload?s=<token>`.
Файл отправляется как `multipart/form-data` на `http://<printer>:18910/gcode_upload?s=<token>`:

- поле `filename` — имя файла;
- поле `gcode` — содержимое (filename в Content-Disposition);
- заголовки `User-Agent: AnycubicSlicerNext/...`, `X-BBL-*` (не обязательны, но повторяем);
- ответ `{"code": 200}` (успех — `0` или `200`).

После загрузки файл уже лежит на принтере, поэтому `print/start` запускает его по имени:
`url` и `md5` пустые, `filepath` — папка с файлом (`"/"` для корня, `"/<folder>"` для
подпапки), `filename` — только имя файла. Прошивка 2.0.2.8 склеивает `filepath` + `filename`,
поэтому форма `"/<filename>"` приводила к поиску `/<filename>/<filename>` и немедленному
завершению задачи с `stop/stoped code 10111 "abnormal end of task"`.

```json
{
  "taskid": "-1",
  "url": "",
  "filename": "<filename>",
  "md5": "",
  "filepath": "/",
  "filetype": 1,
  "project_type": 1,
  "filesize": 12345,
  "ams_settings": {
    "use_ams": true,
    "ams_box_mapping": [
      {"paint_index": 0, "ams_index": 3, "paint_color": [255,255,255,255],
       "ams_color": [r,g,b,255], "material_type": "PLA"}
    ]
  },
  "task_settings": {
    "auto_leveling": 1,
    "vibration_compensation": 0,
    "flow_calibration": 1,
    "dry_mode": 0,
    "ai_settings": {"status": 0, "count": 0, "type": 1},
    "timelapse": {"status": 0, "count": 0, "type": 64},
    "drying_settings": {"status": 0, "target_temp": 0, "duration": 0, "remain_time": 0},
    "model_objects_skip_parts": []
  }
}
```

`ams_box_mapping`: соответствие индекса «краски» в G-code (`paint_index`) индексу слота
принтера (`ams_index`). Для режима `ace_hub` слоты ACE нумеруются с 4 (`4 + box_id*4 + slot`),
toolhead — 0..2; для `ace_direct` — `box_id*4 + slot`; для `toolhead` — 0..3.

**Подтверждение старта.** Пустой ACK на `/response` не означает, что печать началась.
После `print/start` принтер шлёт `print/report action=start`: `checking`/`printing` ещё не
доказательство, а `hotbed_heating`/`nozzle_heating`/`auto_leveling` и т.п. — да. Мост ждёт
до 5 с подтверждения и отдельно ловит `stop/stoped` или `failed` (например, `10111`, если
файл не найден); в этом случае OrcaSlicer/Mainsail получают ошибку, а не ложный успех.

## 4. Камера

`info/query.data.urls.rtspUrl` — RTSP или HTTP-FLV поток. Перед чтением полезно отправить
`video/startCapture`. Мост конвертирует поток в MJPEG через `ffmpeg` и отдаёт
`/camera/stream` и `/camera/snapshot`; в `server.webcams.list` они прописаны как MJPEG-камера.
Эндпоинт камеры принтера допускает только одно подключение (на второе отвечает
`429 Too Many Requests`), поэтому все зрители и снапшоты делят один upstream-`ffmpeg`;
после ухода последнего зрителя поток останавливается через ~4 с, а после ошибки/429
включается пауза 5–15 с, чтобы не долбить камеру и не мешать загрузке G-code.

## 5. Эмуляция Moonraker (Kobra X Mainsail and Fluidd)

На каждый принтер поднимается отдельный HTTP+WebSocket сервер (порт 7125, 7126, …), который
отдаёт статический интерфейс Mainsail/Fluidd из оригинальных релизов и API Moonraker.

Основные объекты Klipper, которые формируются из состояния Kobra:
`extruder`, `heater_bed`, `print_stats`, `display_status`, `virtual_sdcard`, `toolhead`,
`gcode_move`, `motion_report`, `fan`, `pause_resume`, `idle_timeout`, `heaters`, `webhooks`,
`history`, `configfile`, `mmu` (слоты ACE/toolhead), `gcode_macro PAUSE/RESUME/CANCEL_PRINT`.

HTTP/WS API: `server.info`, `printer.info`, `printer.objects.*`, `server.files.*`,
`printer.print.*`, `printer.gcode.script`, `server.history.*`, `server.webcams.list`,
`server.database.*`, `server.job_queue.*`, `machine.system_info`, `machine.proc_stats`,
`machine.update.status`, `server.temperature_store`, `server.announcements.*`,
`access.api_key`/`access.info`/`access.oneshot_token`, `/websocket` JSON-RPC с
`notify_klippy_ready` и `notify_status_update`.

Поддерживаемый G-code в `printer.gcode.script`: `PAUSE`/`M25`/`M600`/`M601`,
`RESUME`/`M24`, `CANCEL_PRINT`/`M0`/`M1`/`M524`/`ABORT`, `M104`/`M109`/`M140`/`M190`/`M141`,
`M106`/`M107`, `M220`, `SET_HEATER_TEMPERATURE`, `SET_FAN_SPEED`, `SET_PIN`,
`TURN_OFF_HEATERS`, `G28`, `G90`/`G91`, `G0`/`G1` (X/Y/Z), `M84`, `EXCLUDE_OBJECT NAME=...`,
`EXCLUDE_OBJECT_RESET`, `M112` (аварийный стоп). Остальные строки игнорируются.

### Ответы-подтверждения и состояния печати

Прошивка 2.0.2.8 на каждый запрос присылает на топик `.../<deviceId>/response` пустое
подтверждение (`code: 0`, `state: ""`, наш `msgid`) — это только «получено», оно не
является отчётом и не меняет состояние. Ответы на `print/*` и `print/query` приходят
в `print/report`; у `print/report` бывают служебные действия вроде `getSliceParam`,
которые присылают `state: "done"` каждые ~10 с. Такие отчёты и ответы с `state`
`done`/`success`/`updated` не являются состоянием задания и не должны менять
`print_stats`/`kobra_state`; иначе опрос `print/query` прекращается и пауза/отмена
перестают обновлять UI. Мост обрабатывает только действия задания (`start`, `pause`,
`resume`, `stop`, `finish`, `query`). Для `print/pause|resume|stop` достаточно
подтверждения/`state: "failed"`; реальное состояние (`paused`, `stoping`, `stoped`)
приходит отдельным отчётом.

### Исключение объектов (`exclude_object`)

Объект Klipper `exclude_object` формируется из списка `EXCLUDE_OBJECT_DEFINE NAME=...`
текущего G-code (для файлов принтера — из `file/fileDetails.objects_skip_parts`):
`objects` (имя, центр, полигон), `current_object`, `excluded_objects` (из
`skip/report.objects_skip_parts`). Команда `EXCLUDE_OBJECT NAME=<имя>` (Mainsail и
Fluidd, причём Fluidd переводит имя в верхний регистр) сопоставляет имя с известными
без учёта регистра, добавляет его к списку и отправляет `skip/start` с
`{"objects_skip_parts": [...]}` (работает только во время печати). Пустые/частичные
`skip/report` во время печати не удаляют уже исключённые объекты. `EXCLUDE_OBJECT_RESET`
очищает локальный список.

### Аварийный стоп

RPC `printer.emergency_stop` и HTTP `POST /printer/emergency_stop` (кнопка EMERGENCY STOP
в Mainsail/Fluidd и `M112` в консоли) не являются заглушкой: при активной печати
отправляются `print/update` с целевыми температурами 0, `fan/setSpeed` 0 и
`print/stop`, затем `axis/turnOff`; в простое — `tempature/set` с нулевыми целями,
вентилятор 0 и `axis/turnOff`. Целевые температуры и вентилятор в состоянии моста
обнуляются сразу.

### Карта филаментов (`MMU_GATE_MAP`)

Mainsail при редактировании `Edit Filaments (Gate Map)` шлёт
`MMU_GATE_MAP GATE=n KEY=VALUE ... QUIET=1` по одному полю (`MATERIAL`, `COLOR`,
`NAME`, `TEMP`, `SPEED`, `SPOOLID`, `AVAILABLE`), Fluidd — одним словарём
`MMU_GATE_MAP MAP="{0: {'status': 1, ...}}" QUIET=1` (цвет `RRGGBBAA`) и
`RESET=1`. Мост разбирает оба варианта, хранит локальные правки в
`gate-map-<id>.json` поверх отчётов принтера (имя, температура, скорость, spool id,
доступность), а материал/цвет дополнительно отправляет на принтер через
`multiColorBox/setInfo` (web). `RESET=1` сбрасывает локальные overrides.

Подсветка: объект `output_pin kobra_light` (`value`: `0.0`/`1.0`, в `configfile` —
`pwm: false`) и команда `SET_PIN PIN=kobra_light VALUE=0|1`. Mainsail показывает его в
панели *Miscellaneous*, Fluidd — в *Вентиляторы и выходы*. На Kobra X прошивка принимает
`light/control` только как вкл/выкл и в отчёте всегда возвращает `brightness: 100`.

Камера: `server.webcams.list` отдаёт `mjpegstreamer` с абсолютными `stream_url` /
`snapshot_url` на origin, по которому браузер открыл UI (порт Moonraker сохраняется:
Mainsail некорректно обрабатывает относительные URL на порту 7125). В `server.info`
обязательно должен быть компонент `webcam` — иначе Fluidd не запрашивает список камер.
В `server.info` также заявлен компонент `machine` (`/machine/system_info`, `/machine/proc_stats`).

### Лимиты принтера (`printer.cfg`)

У каждого принтера есть Klipper-подобный файл лимитов
`~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/printer.cfg` (создаётся автоматически
по данным модели; например, для Kobra X — 260×260×260 мм, 300 °C сопло, 100 °C стол).
Поддерживаемые секции/ключи: `[printer] kinematics`, `max_velocity`, `max_accel`,
`max_z_velocity`, `max_z_accel`; `[stepper_x|y|z] position_min`, `position_max`;
`[extruder] min_temp`, `max_temp`, `nozzle_diameter`; `[heater_bed] min_temp`,
`max_temp`. Изменения подхватываются на лету (по mtime, без перезапуска моста).

Лимиты перемещений и температур жёстко проверяются до отправки команды на принтер
(скорости из `[printer]` отдаются в `configfile` и на дискретный режим скорости принтера
не влияют):
- `G0/G1` (в т.ч. `G91` относительные) — цель по каждой оси проверяется заранее;
  выход за `position_min..position_max` даёт ошибку `Move out of range: X700 — allowed
  0..260 mm (printer.cfg)`, ни одна ось команды при этом не двигается. До `G28`
  (пока позиция неизвестна) перемещения отклоняются с `Must home X axis first`.
- `M104/M109/M140/M190`, `SET_HEATER_TEMPERATURE` — цель выше `max_temp` даёт ошибку
  `... exceeds max_temp ... (printer.cfg)`; отрицательные значения приводятся к `min_temp`.
- `configfile` и `toolhead.axis_minimum/axis_maximum`, `homed_axes` отдают эти же значения,
  поэтому поля Mainsail/Fluidd сами ограничены настроенными максимумами. Файл доступен
  для чтения как `/server/files/config/printer.cfg` и в `server.files.get_directory`
  (`root: "config"`); `printer.info.config_file` указывает на его реальный путь.

### Компоненты Moonraker: `moonraker.conf` (Spoolman, Telegram)

У каждого принтера рядом с `printer.cfg` лежит `moonraker.conf`
(`~/.config/kobra-x-mainsail-and-fluidd/printers/<printer-id>/moonraker.conf`, права `0600`). Он
читается при запуске моста; шаблон с закомментированными секциями создаётся
автоматически. `#` и `;` — комментарии, синтаксис INI как у Klipper.

- **Spoolman.** Секция `[spoolman]` с `server: http://<host>:7912` (и опциональным
  `sync_rate`, по умолчанию 5 с). При наличии секции в `server.info.components`
  добавляется `spoolman`, и Mainsail/Fluidd показывают панель Spoolman. Реализованы
  RPC и HTTP-эндпоинты оригинала:
  - `server.spoolman.status` / `GET /server/spoolman/status` →
    `{spoolman_connected, pending_reports, spool_id}`;
  - `server.spoolman.spool_id` (GET) и `server.spoolman.post_spool_id` (POST; пустой
    объект очищает катушку) / `GET|POST /server/spoolman/spool_id`; активная катушка
    хранится в БД Moonraker (`moonraker` → `spoolman.spool_id`);
  - `server.spoolman.proxy` / `POST /server/spoolman/proxy`:
    `request_method`, `path` (`/v1/...`), `query`, `body`, `use_v2_response` —
    проксирование к `server` (`/api/v1/...`), ошибки в формате
    `{response: null, error: {status_code, message}}` при `use_v2_response: true`;
  - уведомления клиентам `notify_spoolman_status_changed`
    (`{spoolman_connected}`) и `notify_active_spool_set` (`{spool_id}`);
  - расход филамента: пока идёт печать (`printing`/`paused`) и выбрана катушка, мост
    отслеживает прирост `supplies_usage` (мм) из отчётов и раз в `sync_rate`
    отправляет `PUT /api/v1/spool/<id>/use {"use_length": ...}`; при смене катушки
    уже использованный в этой печати филамент не списывается на новую.
  Сам сервер Spoolman мост не заменяет — он должен работать отдельно.
- **Telegram-бот.** Секция `[telegram]` с `token` и `chat_id` (несколько ID через
  запятую); опционально `notify_start`, `notify_finish`, `notify_error`,
  `notify_pause` (`true`/`false`). Бот встроен в мост, работает через Telegram Bot API
  long polling (`getUpdates`) с `aiohttp`, обслуживает только перечисленные чаты.
  Команды: `/status`, `/pause`, `/resume`, `/cancel` (inline-кнопки подтверждения),
  `/photo` (снимок через общий camera hub, JPEG), `/help`. Уведомления: старт печати,
  пауза, продолжение, завершение, отмена, ошибка, потеря/восстановление связи с
  принтером. Токен не пишется в лог (маскируется).

### Калибровки печати, PA, файлы принтера и диалоги

- **Рычажки калибровок.** Хранятся в `print-options-<id>.json` (режим `auto`/`menu`,
  `toggles`, состояние PA). Значения `auto_leveling`, `vibration_compensation`,
  `flow_calibration`, `timelapse` и `ai_detection` передаются в `task_settings` запроса
  `print/start` и ограничиваются флагами `features` из `info/report`. Неподдерживаемые
  принтером опции принудительно равны `0`. HTTP: `GET/POST /kobra-x-mainsail-and-fluidd/print-options`.
- **Только встроенный UI.** Мост не внедряет свои скрипты/стили в Mainsail/Fluidd и
  не меняет их `index.html`: все элементы управления — стандартные объекты Klipper
  (`gcode_macro`, `output_pin`) и встроенные механизмы UI (панель *Macros*, панель
  *Pressure Advance*, нативные prompt-диалоги).
- **Menu-режим.** Для браузерных запросов (Mainsail/Fluidd) старт печати и
  upload-and-print не запускают печать сразу: мост сохраняет выбранный файл в ожидании и
  отправляет нативные Klipper/Moonraker-строки `// action:prompt_*` через
  `notify_gcode_response` (заголовок, строки, кнопки-переключатели опций и кнопки
  Start/Cancel). Это стандартный механизм Mainsail/Fluidd (как в ZMOD/Happy Hare);
  файлы UI не правятся. Кнопки вызывают `KOBRA_PRINT_OPTION OPTION=<id>`,
  `KOBRA_PRINT_CONFIRM`, `KOBRA_PRINT_CANCEL`; закрытие диалога крестиком присылает
  `RESPOND type="command" msg="action:prompt_end"`. Запросы не из браузера (OrcaSlicer и
  т.п.) применяют сохранённые рычажки автоматически.
- **Pressure Advance.** Протокол Kobra не отдаёт вычисленное значение. PA из G-code
  (`; pressure_advance = ...`, `SET_PRESSURE_ADVANCE`, `M900`) считается автоматическим и
  показывается как `Auto`; ручным считается только `SET_PRESSURE_ADVANCE`/`M900` от
  пользователя (встроенная панель *Pressure Advance* в Mainsail или консоль). Ручное
  значение попадает в `extruder.pressure_advance` и `configfile`. Вернуть `Auto` можно
  кнопкой-макросом `KOBRA_PA_AUTO` в панели *Macros* (или
  `POST /kobra-x-mainsail-and-fluidd/print-options {"pa":{"clear":true}}`). Если прошивка когда-нибудь
  пришлёт PA-подобное поле, оно также запоминается как автоматическое.
- **Мощность/PID.** В наблюдаемом протоколе Kobra нет скважности нагревателя, поэтому
  мощность не вычисляется эвристикой и не выводится: `power` и `temperature_store.powers`
  отсутствуют, пока принтер реально не пришлёт поле мощности. Это сделано намеренно,
  чтобы не показывать недостоверные проценты.
- **Файлы на принтере.** Содержимое `file/listLocal` зеркалируется в виртуальной папке
  `printer/` внутри корня `gcodes` (`server.files.get_directory`/`metadata`, удаление
  через `file/deleteBatch`). Запуск такого файла идёт без загрузки: `print/start` получает
  `filename` = имя файла, `filepath` = папка (`/` или `/<folder>`), `url` = `""`, `md5` = `""`.
- **Прелоад/MMU.** `MMU_PRELOAD`/`MMU_LOAD`/`MMU_UNLOAD`/`MMU_EJECT`/`MMU_CHANGE_TOOL`/
  `MMU_SELECT`/`MMU_RECOVER`/`MMU_CHECK_GATE`/`MMU_UNLOCK` маппятся на
  `multiColorBox/feedFilament` (`type` 1 — загрузка, 2 — выгрузка). После `feed_status`
  `current_status` 10/11 мост через ~2 с (вне активной печати) отправляет `type: 3`.
- **Управление опциями через макросы.** Опции калибровок и режим меню проброшены
  обычными `gcode_macro`-объектами: `KOBRA_BED_MESH`, `KOBRA_SHAPERS`,
  `KOBRA_CALIBRATE_PA`, `KOBRA_TIMELAPSE`, `KOBRA_AI_DETECT` (если поддерживается
  прошивкой), `KOBRA_MENU_MODE` и `KOBRA_PA_AUTO` (сброс ручного PA в `Auto`).
  Mainsail/Fluidd показывают их кнопками в панели *Macros*. У каждого макроса в `configfile.settings["gcode_macro <lower>"].gcode`
  задан шаблон вида `KOBRA_TIMELAPSE VALUE={ params.VALUE|default(0) }`: Mainsail и
  Fluidd показывают рядом с кнопкой стрелочку с полем `VALUE`, где задаётся `0` или
  `1` (для `KOBRA_MENU_MODE`: `0` = Auto, `1` = Menu). Клик по основной кнопке
  по-прежнему переключает сохранённую опцию; `KOBRA_... VALUE=0|1` задаёт значение
  явно. Описания макросов отдаются также в `printer.gcode.commands`. Единственный
  `output_pin`-переключатель — `kobra_light` (лампа) в панели *Miscellaneous*.
- **Превью файлов.** Для расширенных запросов `server.files.get_directory`
  (`extended: true`) метаданные каждого файла (включая `thumbnails`) встраиваются
  прямо в элементы `files`, как у Moonraker; иначе Mainsail/Fluidd не показывают
  превью. Для файлов принтера перед ответом запрашивается `file/fileDetails` (с
  ограничением параллельности и таймаутом), PNG кэшируется в `gcodes/.thumbs/`.
  Миниатюры отдаются по HTTP `/server/files/gcodes/<subdir>/.thumbs/<name>` (включая
  вложенные папки). Так как Kobra отдаёт одно превью 260×260, в список добавляется
  синтетическая запись 48×48 с той же `relative_path` — иначе список Mainsail
  (требует миниатюру 30–64 px) показывает значок файла вместо превью.
