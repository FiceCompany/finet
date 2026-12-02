# Fi.Net Kennet (Module 3) 1.3.0

Децентрализованный мессенджер на Python 3.11+ / PyQt6.

## Возможности

- **Идентичность:** Fi.nID (87-HEX), Fi.linklocal, аккаунты `.fdbt` (AES-256-GCM)
- **Fi.t2t:** личные чаты Fi.e-net (nID/DHT) и Fi.Locals (mDNS/LAN), файлы, звонки
- **Fi.BayEvery:** глобальный gossip-чат, slow mode 5с, 250 символов, банворды (17 языков)
- **Fi.Servers:** групповые серверы, админ-панель, модераторы, kick/ban, лимиты файлов
- **Fi.Connections:** оверлей-сети (аналог Hamachi/Radmin VPN) — вкладка включается в Настройках
- **Способы подключения:** Mainline DHT, bootstrap-узлы, Fi.Connections или собственный сервер (Your Server)
- **Звонки t2t:** WebRTC/Opus через aiortc (опциональный extra)
- **ГЧ:** WebRTC peer-mesh с Opus media, отдельным signaling, VAD-индикатором речи, mute/deafen и одним захватом микрофона на комнату; PCM/base64 relay не используется
- **Fi.Boards:** совместные доски (карандаш, фигуры, стрелки, заливка, стикеры, картинки)

## Установка

```bash
cd "Fi.Net Kennet (Module 3) 1.3.0"
python -m venv .venv
# Windows:
.venv\Scripts\activate
pip install -r requirements.txt
```

При первом запуске лаунчер сам установит voice stack. Если среда запрещает
доступ к сети, установите его вручную:

```bash
pip install ".[voice]"
```

Для гарантированной связи через symmetric NAT/корпоративные firewall нужен
ваш TURN relay. Укажите его перед запуском: `FINET_TURN_URL`,
`FINET_TURN_USERNAME`, `FINET_TURN_PASSWORD`. STUN сам по себе не гарантирует
глобальную связь.

Опционально (когда доступен py-libp2p):

```bash
pip install "libp2p[webrtc]>=0.6"
```

## Запуск

```bash
python main.py
```

Для двух инстансов на одной машине (разные порты):

```bash
# Терминал 1
set FINET_PORT=9400
python main.py

# Терминал 2
set FINET_PORT=9401
python main.py
```

В **Настройки → Сеть** выберите способ подключения (Mainline DHT,
bootstrap-узлы, Fi.Connections или свой сервер). Для двух инстансов на одной
машине во втором выберите «Свой bootstrap-узел» и укажите
`tcp://127.0.0.1:9400`.

Собственный сервер на VPS запускается отдельной командой:

```bash
python server.py --port 9400 --name "My Server" --max-clients 64
# после установки пакета: finet-server --port 9400 --name "My Server"
```

Идентичность сервера хранится в `~/.finet-server/server-identity.json`
(создаётся один раз с правами владельца, переживает перезапуски). В клиенте
его адрес указывается в **Настройки → Сеть → Your Server**, например
`tcp://203.0.113.10:9400`.

## Структура

См. `src/finet/` — модульная архитектура (core, network, services, ui, storage, moderation).

Legacy-референс: `examples/Fi.Net-1.4.c.py` (не используется в runtime).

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
Протоколы: `/finet/t2t/1.0.0`, `/finet/server/1.0.0`, `/finet/board/1.0.0`,
`/finet/signaling/1.0.0`.

## Тесты

Каждый файл — самостоятельный сценарий; запускайте последовательно:

```bash
set PYTHONIOENCODING=utf-8
set QT_QPA_PLATFORM=offscreen
python tests/test_worldwide_network.py
python tests/test_your_server.py
python tests/test_ui_smoke.py
```

## Примечание по TURN

Публичный STUN уже включён для direct WebRTC. Для гарантированной связи через
сложный NAT или корпоративный firewall требуется доступный TURN relay и его
учётные данные в `FINET_TURN_URL`, `FINET_TURN_USERNAME`,
`FINET_TURN_PASSWORD`; без такой инфраструктуры ни одно P2P-приложение не
может честно гарантировать глобальное соединение.
