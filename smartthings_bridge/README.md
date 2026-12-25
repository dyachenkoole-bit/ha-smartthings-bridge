# SmartThings Bridge (аддон Home Assistant)

Мост Samsung SmartThings → MQTT для **духовки** (мониторинг) и **робота-пылесоса**
(мониторинг + управление). Работает через облачный API SmartThings v1 и токен
клиента SmartThings CLI (`controller:stCli`) — **без платного SmartThings API
плана**.

## Как это работает
- Вы один раз входите в аккаунт через SmartThings CLI на ПК → получаете
  `refreshToken`.
- Аддон этим токеном сам получает access-токен, обновляет его и сохраняет
  обновлённый refresh-токен в `/data` (переживает перезапуски).
- Раз в `poll_interval` секунд опрашивает устройства, публикует статусы в MQTT
  (HA подхватывает через MQTT Discovery). Пылесосом можно управлять.

## Установка
1. Скопируйте папку `smartthings_bridge` в `/addons` вашего Home Assistant
   (через Samba/SSH/File editor — так же, как ставите локальные аддоны).
2. Настройки → Дополнения → Магазин → (обновить) → в разделе **Local add-ons**
   появится **SmartThings Bridge**. Установите.

## Где взять refresh_token
На ПК, где вы входили через CLI, откройте файл:
```
C:\Users\<вы>\AppData\Local\@smartthings\cli\credentials.json
```
В нём найдите профиль `default` и значение поля **`refreshToken`** — это длинная
строка. Скопируйте её.

## Настройка аддона (вкладка Configuration)
- `refresh_token` — вставьте значение `refreshToken` из credentials.json.
- `oven_device_id` — ID духовки (по умолчанию уже вписан ваш).
- `vacuum_device_id` — ID пылесоса (по умолчанию уже вписан ваш).
  Любой из ID можно оставить пустым, чтобы отключить это устройство.
- `poll_interval` — период опроса, сек (минимум 10).
- `log_level` — `debug` на время настройки, потом `info`.

Запустите аддон, откройте **Log**. При успехе будет:
`Access token refreshed via seed ...` и `MQTT connected`.
Устройства появятся в Настройки → Устройства и службы → MQTT.

## Управление пылесосом
Команды HA (start / stop / pause / return_to_base) маппятся в команды
SmartThings в начале `bridge.py`, блок `VACUUM_COMMANDS`. Если какая-то команда
не срабатывает на вашей модели — поправьте там capability/command/arguments.

## Если перестало работать
- Лог показывает `Token refresh failed ... invalid_grant` — refresh-токен
  истёк или отозван (например, Green был выключен дольше суток, или вы заново
  вошли в CLI). Снова выполните `smartthings devices` на ПК, возьмите новый
  `refreshToken` и впишите в опцию `refresh_token`, перезапустите аддон.
- `401/403` на API-запросах при живом токене — Samsung мог изменить доступ
  клиента CLI. Это неофициальный путь, он может перестать работать.

## Важно
- `refresh_token` и файл `/data/token.json` — это доступ к вашему аккаунту.
  Держите аддон и его конфиг приватными.
- Дистанционный запуск нагрева духовки Samsung обычно блокирует из
  соображений безопасности — поэтому духовка здесь только для мониторинга.
