# Личные сообщения

Служба принимает текст, голосовые записи и пожелания от сопряжённых PetBox. Обе стороны подтверждают взаимное согласие на своих устройствах. Колонки подключаются к службе по HTTPS и получают сигналы об обновлениях через брокер MQTT с TLS.

Укажите путь к JSON-файлу настройки в `messages.config` общего файла Server/Main. Пути внутри вложенного файла отсчитываются от его каталога. Для отдельного запуска используется команда `python Server/Messages/message_server.py /путь/к/messages.json`.

```json
{
  "listen": {"host": "0.0.0.0", "port": 9444, "cert": "messages.pem", "key": "messages.key"},
  "data_dir": "state/messages",
  "devices": {
    "device-a": {"token": "<ключ A>", "peer": "device-b", "inbox": "petbox/a/inbox"},
    "device-b": {"token": "<ключ B>", "peer": "device-a", "inbox": "petbox/b/inbox"}
  },
  "mqtt": {
    "host": "mqtt.example.net",
    "port": 8883,
    "ca": "broker-ca.pem",
    "username": "petbox-server",
    "password": "<ключ брокера>"
  }
}
```

Для каждой колонки укажите её ID, ключ и входящую тему из конфигурации пары. Учётная запись службы на брокере должна иметь право записи в обе темы, а учётные записи колонок должны иметь право чтения своих входящих тем. Службе нужна библиотека Mosquitto. Путь к ней можно указать в `mqtt.library`.
