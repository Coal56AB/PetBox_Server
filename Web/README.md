# Веб-портал PetBox

Единая страница владельца и администратора. Использует существующую очередь удалённых настроек, код привязки с дисплея, голосовые шлюзы, сервер сообщений и музыкальные порталы. Владелец общается с питомцем текстом или голосом, отправляет сообщение партнёру и настраивает устройство. Веб-процесс слушает только loopback. Установка HTTPS, маршрутизация Nginx и действующие устройства описаны в документации основного проекта.

Для поиска города в настройках погоды веб-процесс обращается по HTTPS к photon.komoot.io. В браузере отображается список подходящих мест с фильтром по стране.

## Запуск

Python 3.10+ без дополнительных пакетов. Создайте за пределами репозитория конфигурацию, например /etc/petbox/web.json. Укажите зарегистрированные идентификаторы из существующей конфигурации удалённых настроек и тот же каталог SQLite.

```json
{
  "origin": "https://mypetbox.ru",
  "port": 9462,
  "data_dir": "/var/lib/petbox-settings",
  "devices": ["first", "second"],
  "profiles": {
    "first": {
      "label": "Луна",
      "voice_monitor": "http://127.0.0.1:8765",
      "voice_status": "/var/lib/petbox-web/voice-luna.json",
      "voice_presets": [
        {"id": "default", "label": "Groq + локальный резерв"},
        {"id": "local", "label": "Локальный GigaAM"}
      ],
      "music_origin": "https://127.0.0.1:9445",
      "music_ca": "/etc/petbox/music-ca.pem",
      "music_token_env": "PETBOX_WEB_MUSIC_FIRST",
      "voice_origin": "https://petbox-voice.internal:8443",
      "voice_ca": "/etc/petbox/web-first-voice-ca.pem",
      "voice_token_env": "PETBOX_WEB_VOICE_FIRST",
      "messages_origin": "https://petbox-messages.internal:9443",
      "messages_ca": "/etc/petbox/messages-ca.pem",
      "messages_token_env": "PETBOX_WEB_MESSAGES_FIRST"
    },
    "second": {
      "label": "Муся",
      "voice_monitor": "http://127.0.0.1:8766",
      "voice_status": "/var/lib/petbox-web/voice-musya.json",
      "voice_presets": [
        {"id": "default", "label": "Groq + локальный резерв"},
        {"id": "local", "label": "Локальный GigaAM"}
      ],
      "music_origin": "https://127.0.0.1:9455",
      "music_ca": "/etc/petbox/web-musya-music-ca.pem",
      "music_token_env": "PETBOX_WEB_MUSIC_SECOND",
      "voice_origin": "https://petbox-musya.internal:8453",
      "voice_ca": "/etc/petbox/web-second-voice-ca.pem",
      "voice_token_env": "PETBOX_WEB_VOICE_SECOND",
      "messages_origin": "https://petbox-messages.internal:9443",
      "messages_ca": "/etc/petbox/messages-ca.pem",
      "messages_token_env": "PETBOX_WEB_MESSAGES_SECOND"
    }
  },
  "settings_notify": {
    "host": "194-87-1-82.sslip.io",
    "port": 8883,
    "ca": "/etc/ssl/certs/ca-certificates.crt",
    "username": "web-settings",
    "password_env": "PETBOX_WEB_MQTT_KEY",
    "topics": {"first": "petbox/first/inbox", "second": "petbox/second/inbox"}
  }
}
```

Исправьте пути сертификатов в соответствии с фактическими локальными HTTPS-сессиями. Сертификат подтверждает имя в origin. В переменные окружения PETBOX_WEB_MUSIC_*, PETBOX_WEB_VOICE_* и PETBOX_WEB_MESSAGES_* передайте соответствующие ключи устройств из действующих служб. Для голосового шлюза используется ключ device_auth и публичный сертификат данного профиля. При несовпадении идентификатора в сервере сообщений задайте `messages_id` в профиле. Уведомления настроек опциональны: задайте адрес и сертификат действующего MQTT-брокера, отдельную учётную запись с правом публикации только в inbox зарегистрированных колонок и её пароль в указанной переменной окружения. Для MQTT требуется установленная libmosquitto из существующего сервера сообщений.

Альтернативно вместо data_dir, devices и origin можно передать settings_config с путём действующей конфигурации удалённых настроек. При отдельном непривилегированном процессе предпочтителен первый вариант, при котором ему не нужны токены устройств.

Создайте администратора интерактивно:

```sh
sudo -u petbox-settings python Server/Web/main.py /etc/petbox/web.json --create-admin admin
python Server/Web/main.py /etc/petbox/web.json
```

Сервис работает от пользователя, имеющего доступ на чтение и запись существующей базы /var/lib/petbox-settings/remote_settings.sqlite3 и на чтение выделенного конфигурационного файла, публичных сертификатов и опубликованных статусов. Владелец регистрирует отдельный аккаунт с паролем от 8 символов и привязывает одну колонку через QR из меню «Подключение → Удалённый доступ». Пароль можно сменить в веб-портале. Если текущий пароль утерян, оператор сервера использует команду sudo -u petbox-settings python Server/Web/main.py /etc/petbox/web.json --reset-password LOGIN, которая завершает все сеансы аккаунта.

Nginx передаёт /, /settings и /web/* новому приложению HTTP на 127.0.0.1:9462. Для /web/ обязательно задайте proxy_set_header X-Real-IP $remote_addr; сохраняя исходный Origin. Оставьте существующие /api/device/settings и /api/device/pair на сервисе удалённых настроек. Закройте публикацию старых браузерных маршрутов /api/settings и /api/pair на обоих публичных именах. Служба устройства продолжает регистрировать одноразовый код в существующей таблице, а портал атомарно погашает его при привязке аккаунта. Старые cookie удаляются при привязке. Музыкальные маршруты /device/* и /api/yandex/*, /api/vk/* остаются на существующих порталах.

Вкладка «Прошивка» доступна администратору. Выберите колонку и загрузите подписанный бинарный образ `.bin` соответствующего варианта. Колонка с поддержкой удалённого обновления сама установит его во время простоя. Для маршрутов `/api/device/firmware`, `/api/device/firmware/image/*` и `/api/device/emoji` (`/api/device/emoji-v2` для обновлённого набора) используется служба удалённых настроек, для `/web/` нужен допустимый размер тела запроса 8 МиБ и `proxy_read_timeout 130s` для голосового диалога. Голосовые маршруты `/text` и `/text-voice` доступны веб-сервису внутри локального шлюза.

## Голосовые профили

Для чтения текущих настроек и переключения администратором создайте отдельную конфигурацию исполнителя, доступную на запись только root. Пример /etc/petbox/web-voice-profiles.json:

```json
{
  "database": "/var/lib/petbox-settings/remote_settings.sqlite3",
  "devices": {
    "first": {
      "voice_config": "/etc/petbox/voice/config.json",
      "voice_status": "/var/lib/petbox-web/voice-luna.json",
      "voice_monitor": "http://127.0.0.1:8765",
      "unit": "petbox-voice.service",
      "presets": {
        "default": {"changes": {
          "stt_backend": "groq",
          "cloud_stt_fallback": "gigaam",
          "cloud_stt_corroboration": "vosk",
          "cloud_stt_streaming": true,
          "gigaam_threads": 2
        }},
        "local": {"changes": {
          "stt_backend": "gigaam",
          "cloud_stt_fallback": null,
          "cloud_stt_corroboration": null,
          "cloud_stt_streaming": false,
          "gigaam_threads": 2
        }}
      }
    },
    "second": {
      "voice_config": "/etc/petbox/profiles/musya/voice.json",
      "voice_status": "/var/lib/petbox-web/voice-musya.json",
      "voice_monitor": "http://127.0.0.1:8766",
      "unit": "petbox-profile\u0040musya.service",
      "presets": {
        "default": {"changes": {
          "stt_backend": "groq",
          "cloud_stt_fallback": "gigaam",
          "cloud_stt_corroboration": "vosk",
          "cloud_stt_streaming": true,
          "gigaam_threads": 1
        }},
        "local": {"changes": {
          "stt_backend": "gigaam",
          "cloud_stt_fallback": null,
          "cloud_stt_corroboration": null,
          "cloud_stt_streaming": false,
          "gigaam_threads": 2
        }}
      }
    }
  }
}
```

Убедитесь, что оба профиля имеют действующие пути моделей GigaAM, Vosk и данные доступа Groq. Для cloud_stt_corroboration=vosk в штатной голосовой конфигурации задаётся vosk_model, например /srv/petbox/models/vosk-model-small-ru-0.22. Список llm_order может менять порядок уже настроенных поставщиков в пуле, в формате provider/model. piper_rate меняет темп в пределах 0,75–1,5. Допустимые значения backend определены в voice_profiles.py. Параметры, модели и пути, нужные конкретному варианту, должны быть настроены заранее в штатной конфигурации. При переходе на локальный ASR поля fallback и corroboration удаляются.

Создайте каталог /var/lib/petbox-web с владельцем root и правами 0755, затем выполните:

```sh
python Server/Web/voice_profiles.py /etc/petbox/web-voice-profiles.json
```

Установите petbox-web.service, petbox-web-voice.service, petbox-web-voice.path и petbox-web-voice.timer из этого каталога в /etc/systemd/system, затем systemctl daemon-reload и systemctl enable --now petbox-web.service petbox-web-voice.path petbox-web-voice.timer. Секреты музыки задаются в /etc/petbox/web.env с правами 0600. Исполнитель запускается по событию постановки задания, таймер проверяет очередь каждые 10 с. Веб-процесс публикует только идентификатор устройства и предустановленного профиля в SQLite. Исполнитель проверяет их по собственному защищённому списку и ограниченным полям изменений, перезапускает только соответствующий голосовой сервис, проверяет его локальный монитор. При ошибке восстанавливает прежнюю конфигурацию, при прерванном выполнении использует временную резервную копию. Опубликованные JSON содержат только названия текущих моделей, backend и параметры без ключей. Веб-процесс не должен иметь права чтения оригинальных voice.json или право выполнять systemctl через sudo.

Журнал голосового шлюза отображает запросы и ответы в виде переписки. При `monitor_audio: true` в конфигурации голосового шлюза под репликами доступны для воспроизведения последние восемь принятых записей из оперативной памяти.

Новые владельцы получают роль owner. Администратор создаётся только CLI. Токены сессий и коды привязки хранятся хешированными; пароль — PBKDF2-SHA256. Закрытые API требуют сессии, изменение — точный Origin и CSRF. Для ограничения попыток входа необходим корректный X-Real-IP от Nginx. Анонимные /api/pair и /api/settings не должны быть доступны извне после переключения маршрутизации.

## Проверки

```text
python Server/Web/test_web.py
node --check Server/Web/app.js
```

В тесте используются временная SQLite и локальный HTTP-сервер. Проверяется погашение истёкших и использованных кодов, исключительность привязки, изоляция владельцев, CSRF, администратор, совместимость очереди и ограничения выбора голосового профиля. Проверка штатных upstream и TLS выполняется на сервере после запуска.
