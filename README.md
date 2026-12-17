# Fi.Net Kennet (Module 3) 1.4.0

**Русский** · [English](README.en.md)

[![Версия](https://img.shields.io/badge/version-1.4.0-blue.svg)](../../releases/latest)
[![Лицензия](https://img.shields.io/badge/license-Source--Available-orange.svg)](LICENSE.md)
[![Платформы](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey.svg)](#скачать-и-запустить)

> **Что нового в 1.4.x:** [NEW_IN_1.4.x.md](NEW_IN_1.4.x.md) · **Лицензия:** [Русский](LICENSE.md) · [English](LICENSE.en.md) · [Español](LICENSE.es.md)

Децентрализованный P2P-мессенджер: личные и групповые чаты, файлы, звонки,
голосовые комнаты и демонстрация экрана. Центрального сервера нет — участники
находят друг друга через Mainline DHT, локальную сеть или ваш собственный узел.

## Скачать и запустить

Готовые сборки лежат в [Releases](../../releases/latest). Python и библиотеки
устанавливать не нужно — всё уже внутри архива.

### Windows

1. Скачайте `FiNet-1.4.0-WSS-win64.zip` и распакуйте **всю папку** `FiNet.dist`.
2. Запустите `FiNet-1.4.0-WSS.exe` из этой папки.
3. Если появится SmartScreen — «Подробнее» → «Выполнить в любом случае».

### Linux (x86_64)

1. Скачайте `FiNet-1.4.0-linux-x86_64.tar.gz`.
2. Распакуйте и запустите:

   ```bash
   tar -xzf FiNet-1.4.0-linux-x86_64.tar.gz
   ./FiNet.dist/FiNet
   ```

3. Нужны glibc 2.38+ и системные библиотеки Qt/PortAudio. Проверено на
   Ubuntu 24.04 LTS; подойдут Fedora 40+ и Debian 13+.

<details>
<summary>Если не хватает системных библиотек (Ubuntu/Debian)</summary>

```bash
sudo apt update
sudo apt install -y libportaudio2 libpulse0 libasound2t64 libegl1 libgl1 \
  libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
  libxcb-keysyms1 libxcb-render-util0 libxcb-shape0 libxcb-xkb1 \
  libdbus-1-3 libfontconfig1 libfreetype6 libharfbuzz0b libsm6 libice6 \
  libxext6 libxrender1 libxi6 libxtst6 libnss3 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-libav
```

</details>

### macOS

1. Скачайте архив для своей архитектуры:
   - `FiNet-1.4.0-macos-arm64.app.zip` — Apple Silicon (M1–M4), macOS 11+;
   - `FiNet-1.4.0-macos-x86_64.app.zip` — Intel, macOS 10.13+.
2. Распакуйте и переместите `FiNet.app` в «Программы» (или запускайте прямо
   из папки).
3. Первый запуск: правый клик по `FiNet.app` → «Открыть» → «Открыть».
   Сборка подписана ad-hoc и не нотаризована Apple, поэтому Gatekeeper может
   её заблокировать.
4. Если macOS сообщает, что приложение повреждено:

   ```bash
   xattr -dr com.apple.quarantine /Applications/FiNet.app
   ```

> Сборки не подписаны платными сертификатами Microsoft/Apple. Предупреждения
> SmartScreen и Gatekeeper — ожидаемое поведение для сборок без платной
> подписи; целостность файлов защищает подписанный `FiNet.manifest`.

## Первый запуск

1. Разрешите приложению доступ к сети (в Windows — для частных сетей), иначе
   не будут работать ни чаты, ни голос.
2. Создайте аккаунт: имя и пароль.
3. Разрешите доступ к микрофону и камере, если планируете звонки и ГЧ.

**Пароль нигде не хранится и не восстанавливается.** Забыли пароль — потеряли
аккаунт.

## Возможности

- **Идентичность и безопасность:** Fi.nID (87-HEX), Fi.linklocal, аккаунты `.fdbt` (AES-256-GCM), резервные копии `.fibackup`, автоблокировка + Panic PIN, обязательное шифрование транспорта и E2EE-сигнализации
- **Fi.t2t:** личные чаты с E2EE по Fi.nID, файлы (с докачкой и очередью для оффлайна), фото, видео, голосовые заметки, ответы/пересылка/редактирование/удаление, опросы, отложенная и тихая отправка, звонки и проверка Safety Numbers
- **Fi.BayEvery:** глобальный gossip-чат, slow mode 5 с, 250 символов, банворды (17 языков)
- **Fi.Servers:** групповые серверы, админ-панель, модераторы, slow mode, аудит-лог, опросы, kick/ban, лимиты файлов, голосовая комната и демонстрация экрана; экспорт истории в `.json` и парольный `.fijson`
- **Fi.Fields:** комнаты без постоянного хоста: создатель задаёт чаты и голосовые каналы, комнату ведёт избранный смотритель; канал `#Actions` — история действий и доставки, только для чтения
- **Fi.Drop:** одноразовая передача файла, папки или текста по ссылке и QR-кодам (локальному, WAN и публичному DHT), режим `multisend`
- **Fi.Connections:** приватные оверлей-сети поверх DHT — вкладка включается в Настройках
- **Способы подключения:** Mainline DHT, bootstrap-узлы, Fi.Connections или собственный сервер (Your Server), а также живая карта сети (`Network Map`)
- **Звонки t2t:** WebRTC/Opus через aiortc, шумоподавление (Noise Gate), запись звонков и открепляемый мини-виджет
- **ГЧ:** WebRTC peer-mesh с Opus media, отдельным signaling, VAD-индикатором речи, mute/deafen и одним захватом микрофона на комнату
- **Fi.Boards:** совместные доски (карандаш, фигуры, стрелки, заливка, стикеры, картинки)
- **Навигация и оформление:** глобальный поиск (`Ctrl+K`), буфер обмена (`Ctrl+Shift+V`), вкладки настроек, настраиваемые горячие клавиши, режим `Ghost`, темы `Dark10's`, `Chinatown` и конструктор собственных тем

### Ограничения платформ

- **Windows:** доступны все функции.
- **Linux:** системный звук захватывается через PulseAudio monitor; выбор
  отдельного окна для демонстрации недоступен — только весь экран.
- **macOS:** демонстрация только всего экрана; захват системного звука
  недоступен. Микрофон и камера требуют разрешения в «Настройках» macOS.

## Сеть

Способ подключения выбирается в отдельной вкладке **Сеть** и применяется сразу;
сменить его можно в любой момент кнопкой «Сменить тип подключения…».

- **Mainline DHT** — по умолчанию: глобальный mesh, узлы Fi.Net ищут друг
  друга по infohash в публичной DHT (Kademlia). Настройки: своя DHT-сеть и
  список роутеров.
- **Bootstrap-узлы** — изолированный круг: связь только между пользователями
  одного bootstrap-адреса.
- **Fi.Connections** — оверлей-сети поверх DHT; вкладка включается в
  Настройках или автоматически при выборе этого способа.
- **Your Server** — клиент работает через ваш собственный узел на VPS:
  регистрируется на нём как на relay и получает записи других клиентов.

TCP-порт по умолчанию 9400, UDP 9401 — обнаружение в локальной сети.
Протоколы: `/finet/t2t/1.0.0`, `/finet/server/1.0.0`,
`/finet/board/1.0.0`, `/finet/signaling/1.0.0`.

Для гарантированной связи через symmetric NAT и корпоративные firewall нужен
ваш TURN relay: `FINET_TURN_URL`, `FINET_TURN_USERNAME`,
`FINET_TURN_PASSWORD`. STUN сам по себе не гарантирует глобальную связь.

## Где хранятся данные

По умолчанию — рядом с программой:

- **Windows:** папка `FiNet.dist` рядом с `FiNet-1.4.0-WSS.exe`;
- **Linux:** папка `FiNet.dist`;
- **macOS:** `FiNet.app/Contents/MacOS`.

Если эта папка недоступна для записи (например, установка в `/opt` или
`/Applications`), данные автоматически переносятся в профиль пользователя:

- **Windows:** `%APPDATA%\Fi.Net`;
- **macOS:** `~/Library/Application Support/Fi.Net`;
- **Linux:** `$XDG_DATA_HOME/finet` или `~/.local/share/finet`.

Внутри: `users` (аккаунты), `files` (принятые файлы), `data` (база и история),
`temp`, `sounds`, `banwords`, а также `finet.log` и `finet-crash.log`.
Чтобы перенести всё на другой компьютер, скопируйте папку данных целиком.

Запускать несколько окон Fi.Net на одной машине можно. Второй запуск без
аргументов сам получает отдельный профиль `profiles/devN` рядом с программой
(или в папке данных пользователя, если программа установлена в защищённую
папку): у него свои аккаунты, база и загрузки. Имя профиля можно задать явно:
`FiNet-1.4.0-WSS.exe --profile work`; переменная `FINET_PROFILE=work` делает то же для
ярлыка. Профили не мешают друг другу и видят соседние окна как отдельные
компьютеры в локальной сети.

## Экспорт чатов

Историю комнаты можно сохранить из админ-панели Fi.Servers или Fi.Fields:

- `.json` — обычный читаемый файл;
- `.fijson` — тот же документ, зашифрованный паролем (scrypt + AES-256-GCM).

Пароль задаётся при сохранении и нигде не хранится. Открыть `.fijson` можно
кнопкой «Открыть .fijson» на вкладках Серверы или Fields — приложение попросит
пароль и покажет расшифрованную переписку; открытый экспорт можно сохранить
обратно в `.json`. Тот же файл открывается без запуска Fi.Net:

```bash
python tools/fijson_open.py "path/to/chats.fijson"
```

## Из исходного кода

Для разработки и запуска без сборки нужен Python 3.11+.

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

Для голоса, звонков и захвата системного звука:

```bash
pip install ".[voice]"
```

Несколько окон на одной машине запускаются без аргументов: второе само
получит профиль `profiles/dev2` и свободный TCP-порт. Явные профили и порты:

```bash
# Терминал 1
set FINET_PROFILE=main     # Linux/macOS: export FINET_PROFILE=main
set FINET_PORT=9400        # Linux/macOS: export FINET_PORT=9400
python main.py

# Терминал 2
set FINET_PROFILE=second   # Linux/macOS: export FINET_PROFILE=second
set FINET_PORT=9401        # Linux/macOS: export FINET_PORT=9401
python main.py
```

Во втором окне выберите «Свой bootstrap-узел» и укажите
`tcp://127.0.0.1:9400`.

Собственный сервер на VPS:

```bash
python server.py --port 9400 --name "My Server" --max-clients 64
# после установки пакета: finet-server --port 9400 --name "My Server"
```

Идентичность сервера хранится в `~/.finet-server/server-identity.json`
(создаётся один раз с правами владельца, переживает перезапуски). В клиенте
его адрес указывается в **Настройки → Сеть → Your Server**, например
`tcp://203.0.113.10:9400`.

## Структура

См. `src/finet/` — модульная архитектура: `core` (аккаунт, криптография,
конфигурация), `network` (TCP-mesh, DHT, relay, WebRTC), `services`
(Fi.t2t, Fi.Servers, Fi.Fields, Fi.BayEvery, Fi.Drop), `ui` (PyQt6),
`storage` (SQLite) и `moderation`.

## Тесты

Каждый файл в `tests/` — самостоятельный сценарий. Весь набор (80 файлов)
запускается одной командой:

```bash
set PYTHONIOENCODING=utf-8
set QT_QPA_PLATFORM=offscreen
python tests/run_all.py
```

На Linux/macOS используйте `export` вместо `set`. Отдельный сценарий можно
запустить напрямую, например `python tests/test_fields.py`.

## Лицензия

Fi.Net распространяется по **Fi.Net Source-Available License 1.0**. Полный
текст — в [`LICENSE.md`](LICENSE.md) (русский, авторитетная редакция);
[`LICENSE.en.md`](LICENSE.en.md) и [`LICENSE.es.md`](LICENSE.es.md) —
переводы для удобства.

Исходный код доступен для чтения и изучения; программа бесплатна для личного
некоммерческого использования. Коммерческое использование допускается только
по отдельному письменному договору; публикация сборок и изменённых версий вне
официальных каналов запрещена.

Официальные каналы: сайт https://ficenet.netlify.app/ и Telegram-канал
t.me/ficenet. Сборки из других источников могут быть изменены и не
поддерживаются. Программа предоставляется «как есть», без гарантий.
