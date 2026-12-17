# New in Fi.Net 1.4.x (Module 3)

**Русский** · [English](#english)

Публичный релиз **1.4.0** вышел **17 декабря 2026 года** — ниже собраны ключевые изменения и исправления линейки **1.4.x**.

**Лицензия Fi.Net Source-Available 1.0:** [Русский (оригинал)](LICENSE.md) · [English](LICENSE.en.md) · [Español](LICENSE.es.md)

---

## Русский

### Сеть, Fi.Drop и ретрансляция
- **Fi.Drop за пределами локальной сети:**
  - В код передачи добавлены обратно совместимые relay-подсказки (`rn` / `ra`), позволяющие получателю за жёстким NAT установить связь через активный relay отправителя без предварительного прогрева DHT.
  - Исправлена 2-хоповая ретрансляция (`Клиент A → Relay 1 → Relay 2 → Клиент B`, `hops <= MAX_RELAY_HOPS`).
  - Добавлен плавный rate-pacing при потоковой передаче больших файлов, исключающий срабатывание лимитов пакетов.
  - Улучшен проброс портов для WAN WebShare (`IGDv1` / `IGDv2` / `WANIPConnection`), привязка SSDP к реальному LAN-интерфейсу в обход виртуальных адаптеров (WSL/Docker/VPN) и отсев непубличных/CGNAT-адресов (`100.64.0.0/10`).
  - В интерфейсе Fi.Drop отображается канал доставки (`Локально`, `LAN`, `P2P`, `Relay`, `WebShare`), текущая скорость передачи и отдельный QR-код публичного адреса Mainline DHT / Fi.Net.
- **Диагностика сети:** в `Настройки → Сеть` рядом с кнопкой «Обновить» добавлено окно живого отчёта по портам, Windows Firewall, NAT, Mainline DHT, релею и активным пирам с копированием в буфер в 1 клик.
- **Пользовательские TURN/ICE ретрансляторы:** в `Настройки → Сеть` добавлена настройка собственных `turn:` / `turns:` серверов, которые сразу применяются для звонков и голосовых каналов WebRTC.

### Чаты Fi.t2t, звонки и комнаты
- **Файлы и видео:** исправлена потоковая передача файлов и добавлена отправка и воспроизведение видеосообщений (`your_video` / `peer_video`, встроенный плеер).
- **Предпоказ передачи файлов:** в Fi.t2t и комнатах (Fi.Servers / Fi.Fields) собеседники заранее видят имя файла, размер и живой прогресс ещё во время загрузки.
- **Открепляемый мини-виджет звонка и панель активной сессии:** виджет звонка встроен в Fi.t2t с векторными SVG-иконками, открепляется в плавающее окно и закрепляется поверх всех окон; при активном звонке, голосовой комнате или демонстрации экрана вверху главного окна доступна панель быстрого управления (`ActiveSessionBar`).
- **Очередь отправки (`OutboxDialog`):** добавлена сортировка (сначала новые, сначала старые, по чатам) и фильтр по периоду (`За всё время`, `1`, `7`, `14`, `30`, `365` дней).

### Fi.Fields, BayEvery и синхронизация устройств
- **Синхронизация устройств аккаунта (`/finet/sync/1.0.0`):** отметки прочтения, контакты и переписка Fi.t2t синхронизируются в реальном времени между подключёнными устройствами одного `Fi.nID`.
- **Устройства и безопасность:** живой статус устройств (`в сети` / `не в сети` / `отозвано`) и работающий отзыв устройства локально, в DHT и по живой ссылке.
- **Fi.Fields и BayEvery:** исправлено обновление статуса смотрителя и мгновенный перевыбор, добавлена дельта-синхронизация истории (`field_sync_req` / `field_sync_resp`) при входе и смене смотрителя; вышедшие и отключившиеся участники сразу удаляются из BayEvery.

### Демонстрация экрана, уведомления и трей
- **Адаптивное качество демонстрации экрана:** автоматическое снижение частоты кадров и разрешения при ухудшении канала с уведомлением зрителей («Качество связи ухудшилось») и автоматическим восстановлением при стабилизации связи.
- **Раздельные уведомления:** общий тумблер уведомлений и отдельные переключатели для `Fi.t2t`, `Звонков`, `Fi.Servers` и `Fi.Fields` (уведомления Fi.Drop убраны).
- **Фоновый режим и расширенный трей:** опция сворачивания в системный трей при закрытии окна (`minimize_to_tray`), а в ПКМ-меню трея — живой статус, «Открыть» / «Скрыть», быстрый переход по вкладкам, копирование `Fi.nID`, переключатель уведомлений и «Выход».
- **Качество связи, PiP, тихие/отложенные сообщения и своя тема:** живой индикатор (`P2P` / `Relay`, пинг, потери) + переподключение ICE в звонках и ГЧ, мини-окно «Картинка в картинке» (PiP) при просмотре экрана, тихая отправка и отложенные сообщения в Fi.t2t, а также конструктор собственных тем в Настройках после входа в аккаунт: тема получает название, сохраняется в зашифрованном аккаунте, появляется в общем списке тем и может быть загружена или удалена.
- **ГС, аудиоплеер, закрепы и отдельные окна Fi.t2t:** запись голосовых сообщений зажатием кнопки или клавиши `V` (> 1 с, настраивается), мини-плеер для аудиофайлов с длительностью и названием, взаимное закрепление сообщений у обоих собеседников, вкладки статусов `Все / В сети / Оффлайн` (отключаемо в Настройках) и открытие чатов в отдельном окне по ПКМ.
- **Media History, Drops History, локальный мут, режим `Compacted` и админка Fi.Fields:** кнопка `Media History` (таблицы отправленных/полученных файлов с очисткой и скачиванием < 1 ГБ, скрывается в Настройках), `Drops History` во вкладке Fi.Drop, локальный мут участника ГЧ по ПКМ, режим `Compacted`, а также приветствие/антифлуд/автообъявления, общие правила комнат в админке Fi.Fields и кружочки-индикаторы ролей рядом с никами.

### Новые функции Fi.t2t, медиа и оформления
- **Копирование сообщения по ПКМ:** в Fi.t2t (включая откреплённые окна), Fi.Servers, Fi.Fields и Fi.BayEvery появился пункт «Скопировать сообщение»; в Fi.t2t копируется точный текст сообщения без ника и служебных пометок.
- **Реакции в Fi.t2t:** ПКМ по сообщению → «Реагировать» → `👍` / `❤️` / `👎`. Реакция хранится рядом с сообщением, передаётся зашифрованным пакетом `reaction`, синхронизируется между устройствами и обновляется у обоих собеседников без потери позиции прокрутки.
- **Поиск по истории Fi.t2t:** поиск по содержимому сразу по всем чатам и фильтр по дате (верхняя граница включается); пустой текстовый запрос допустим при выбранном диапазоне. Двойной клик по результату открывает чат и прокручивает к найденному сообщению, при необходимости догружая историю.
- **Эмодзи-паки:** в `Настройки → Эмодзи` можно импортировать ZIP с картинками, названными Unicode-кодами (`1f600.png`, `2764-fe0f.png`), выбрать активный набор и удалить его. Лимиты: 64 МБ на архив, 8 МБ на файл, 4000 файлов; распаковка идёт только в сгенерированные плоские имена. Набор применяется после «Сохранить» и заменяет эмодзи в Fi.t2t, Fi.Servers, Fi.Fields, Fi.BayEvery, реакциях и выборе эмодзи; исходный текст сообщений не меняется.
- **ГС и подсказка об оффлайне:** голосовая заметка в Modern-like и Dark10's — иконка микрофона рядом с остальными действиями composer, в остальных классических темах — текстовая кнопка «ГС»; подсказка «собеседник не в сети» показывается один раз за период оффлайна и сбрасывается, когда собеседник возвращается.
- **Надёжные уведомления и presence:** уведомления Fi.t2t, звонков, Fi.Servers и Fi.Fields показываются во встроенном toast поверх окон даже без системного трея и при свёрнутом окне; звук не дублируется. Присутствие Fi.t2t читает живые подключения и LAN-пиры, учитывает `PeerConnection`, ограничивает кэш 120 секундами и сразу очищает запись по `peer_lost`.
- **Счётчик непрочитанных в трее:** число на иконке, подсказка и пункт меню; считаются только чаты с включёнными уведомлениями соответствующего источника (`Fi.t2t`, `Fi.Servers`, `Fi.Fields`). Сохранённые непрочитанные восстанавливаются после перезапуска, прочтение или удаление чата сразу убирает его из счётчика.
- **Тема `Dark10's`:** высококонтрастная тёмная тема в эстетике Fusion/Breeze середины 2010-х — полностью графитовое полотно (`#1B1A19` / `#232220` / `#32312F` / `#3E3D3A`), акцент `#6BC260`, плоские скругления 3–4 px, hairline-обводки `#3A3937`, тонкие прогресс-бары и ползунки. Тёмные боковые списки, квадратные аватары с мягкими углами, тёмный composer с зелёной кнопкой отправки, заливные иконки вкладок в духе qTox (сплошные силуэты вместо тонких контуров), заливные иконки действий composer без текстовых подписей (файл, фото, видео, GIF, эмодзи, микрофон, звонок), переработанная шестерёнка настроек и тёмный эмодзи-пикер.
- **Тема `Chinatown`:** тёмная тема лакированной чайной — тёплое бордово-чёрное полотно (`#140D0E` / `#1A1011`), панели `#231618` / `#2B1B1D`, янтарный свет (`#E89B3C` / `#F5B041`), акценты сакуры (`#F2A6B3` / `#E57A8D`), текст `#F5EBE1` и вторичный `#A68E80`; лаковые блики, янтарное свечение поля ввода, угловые акценты и мягкая виньетка. Отдельная линия иконок — тонкий line-art с каплями янтаря и бутонами в узлах, собственный composer с янтарной кнопкой отправки, тёмные списки с янтарной полосой выбора, аватары-плакетки и тёплый эмодзи-пикер. Индикатор связи — тёплый нефритовый `#52B788` для активного соединения и янтарный для поиска.

### Расширенные возможности общения, поиска и безопасности (1.4.0)
- **Чаты, редактирование, ответы и оффлайн-очередь:**
  - В Fi.t2t добавлены редактирование (`edit_msg`), удаление текстовых сообщений и отмена загрузки файла в полёте (`file_cancel`), **Избранное**, пересылка сообщений из комнат и BayEvery в Fi.t2t, очистка чата и блокировка контакта, а также оффлайн-доставка через mailbox и возобновляемая передача файлов с сохранением прогресса.
  - Появились ответы на сообщения во всех чатах (по ПКМ), форматирование текста (`***жирный***`, `///курсив///` и контекстное меню при выделении), автоподсказка `@упоминаний` с `#snpid`, разделители дат, `/команды` автоматизации, собственные папки чатов (`Настройки → Параметры Fi.t2t`) и экспорт переписки Fi.t2t в `.json`.
  - Встроен предпросмотр вложений перед отправкой (`Ctrl+V` и Drag-and-Drop) с возможностью сжатия фото и видео, лайтбокс изображений, просмотрщик текстовых/кодовых файлов (`FilePreviewDialog`), исправленный `VideoPlayerDialog`, проверка `SHA-256`, а также режим множественной отправки (`multisend`) в `Fi.Drop`.
- **Опросы, режим Призрака, звонки и аудит:**
  - Опросы в чатах (с настройкой «опросы только для админов»), медленный режим и журнал действий админа (`Audit Log`) в комнатах.
  - Режим `Ghost` (просмотр чатов без раскрытия присутствия), запись звонков Fi.t2t, шумоподавление микрофона (`Noise Gate`) и окно проверки ключей `Check out E2EE Safety Num.`.
- **Поиск, горячие клавиши, резервные копии и приватность:**
  - Глобальный поиск `Ctrl+K` по сообщениям и файлам всех чатов, буфер обмена Fi.Net (`Ctrl+Shift+V`), переключение вкладок `Ctrl+Alt+1..8`, вкладка настроек **Горячие клавиши** и живая карта сети (`Network Map`).
  - Вкладка `Настройки` разделена по тематическим вкладкам; добавлены быстрая блокировка окна (`Ctrl+L`), автоблокировка по бездействию, `Panic PIN` и парольные резервные копии `.fibackup`.
  - Усилена сетевая безопасность: убран откат на открытый TCP/UDP-трафик, сигнализация звонков WebRTC всегда шифруется E2EE (с автоожиданием обмена ключами при первом звонке).
  - Улучшена совместимость с NAT и `Fi.Drop WebShare`: корректный `announced_port` в DHT, стабилизация BEP 42 при CGNAT, автооткрытие UDP 9400 в Windows Firewall, приоритет узлов 9400/relay, точный учёт `ROLE_DIRECT`, а также обход локального HTTP(S)-прокси в `WebShare` и UPnP.

### Приватность и подпись сборок
- **Локальная приватность медиа:** каталоги `users`, `data`, `temp`, штатная папка `files`, каталог БД и вложения ограничиваются правами владельца: `icacls` на Windows (владелец, SYSTEM, Administrators) и `chmod 700/600` на macOS/Linux. Это ограничение доступа, а не шифрование содержимого. Внешняя папка загрузок, выбранная пользователем, намеренно не меняется; приложение продолжает читать и показывать вложения.
- **Подпись релизов:** `build_wss.bat` подписывает Windows-сборку через Authenticode (`signtool`, SHA-256, timestamp) до создания manifest; `build_unix.sh` подписывает вложенные framework/dylib и `.app` сертификатом Developer ID, отправляет в `notarytool` и выполняет `stapler staple`; GitHub Actions прокидывает сертификаты и нотариальные данные из секретов. Переменные и секреты описаны в `SIGNING.md`. Без доверенных сертификатов предупреждения SmartScreen/Gatekeeper сохраняются — это ограничение ОС, а не самой сборки.

---

## English

Release **1.4.0** was published on **December 17, 2026**. Below is a summary of key features and fixes in the **1.4.x** series.

**License (Fi.Net Source-Available 1.0):** [Russian (authoritative)](LICENSE.md) · [English](LICENSE.en.md) · [Español](LICENSE.es.md)

### Networking, Fi.Drop & Relays
- **Fi.Drop beyond LAN:**
  - Backward-compatible relay hints (`rn` / `ra`) inside Fi.Drop codes let receivers behind strict NAT connect via the sender's active relay without waiting for DHT warmup.
  - Fixed 2-hop relaying (`Client A → Relay 1 → Relay 2 → Client B`, `hops <= MAX_RELAY_HOPS`).
  - Added smooth chunk rate-pacing for large P2P/Relay transfers so high-volume sends stay below packet rate caps.
  - Improved WAN WebShare port mapping (`IGDv1` / `IGDv2` / `WANIPConnection`), active LAN SSDP binding bypassing virtual adapters (WSL/Docker/VPN), and non-public/CGNAT address filtering (`100.64.0.0/10`).
  - Fi.Drop UI displays the active transport (`Local`, `LAN`, `P2P`, `Relay`, `WebShare`), live transfer speed, and a dedicated Mainline DHT / Fi.Net QR code.
- **Network Diagnostics:** `Settings → Network` includes a live diagnostics dialog next to “Refresh” covering ports, Windows Firewall rules, NAT state, Mainline DHT, relays, and peers with one-click copy.
- **Custom TURN/ICE Relays:** configure your own `turn:` / `turns:` endpoints in `Settings → Network`; applied immediately for WebRTC calls and voice channels.

### Fi.t2t Chats, Calls & Rooms
- **Files & Video:** fixed streaming file delivery and added video message sending and playback (`your_video` / `peer_video`, built-in `VideoPlayerDialog`).
- **Live File Pre-Announcement:** in Fi.t2t and rooms (Fi.Servers / Fi.Fields), peers immediately see sender, filename, human-readable size, and live progress while the upload is still in flight.
- **Dockable Call Mini-Widget & Active Session Bar:** embedded SVG-styled call widget that detaches into a floating window and pins on top (`WindowStaysOnTopHint`), paired with a top-level `ActiveSessionBar` for active calls, voice rooms, or screen shares.
- **Outbox Sorting & Period Filter:** sort queued/sent messages (newest first, oldest first, by chat) and filter by time window (`All time`, `1`, `7`, `14`, `30`, `365` days).

### Fi.Fields, BayEvery & Multi-Device Sync
- **Multi-Device Sync (`/finet/sync/1.0.0`):** real-time sync of read states, saved contacts, and Fi.t2t history across connected devices sharing the same `Fi.nID`.
- **Devices & Revocation:** live online/offline/revoked status across account devices with working local, DHT, and live-link revocation.
- **Fi.Fields & BayEvery:** live caretaker status updates and failover, delta history catch-up (`field_sync_req` / `field_sync_resp`) on join or caretaker handoff, and instant BayEvery roster cleanup when peers leave or disconnect.

### Screen Share, Notifications & System Tray
- **Adaptive Screen-Share Quality:** automatic FPS and resolution step-down under sustained lag with a viewer notification banner (“Connection quality degraded” / «Качество связи ухудшилось») and automatic recovery.
- **Granular Notifications:** master notification toggle plus per-source switches for `Fi.t2t`, `Calls`, `Fi.Servers`, and `Fi.Fields` (with Fi.Drop notifications removed).
- **Background Tray Mode & Rich Context Menu:** optional minimize-to-tray on close (`minimize_to_tray`), plus live status, Show/Hide, quick tab jumps, `Copy Fi.nID`, Notifications toggle, and Quit in the tray right-click menu.
- **Link Quality, PiP, Silent/Scheduled Fi.t2t & Custom Theme Builder:** live `P2P`/`Relay` route + RTT + packet loss telemetry and ICE reconnect in calls & voice rooms, Picture-in-Picture (PiP) mini-window for screen share, silent/scheduled delivery in Fi.t2t, and a post-login custom theme builder with JSON export/import. Custom themes can be named, are stored inside the encrypted account, join the theme picker, and can be loaded or deleted later.
- **Fi.t2t Voice Notes, Audio Player, Mutual Pins & Detached Windows:** record voice notes by holding the mic button or a configurable key (default `V` > 1s), compact audio player with custom titles & duration, mutual pinned messages synced between both peers, All/Online/Offline contact tabs (toggleable), and right-click detached chat windows.
- **Media History, Drops History, Local Voice Mute, `Compacted` & Room Admin:** top-bar `Media History` dialog (Sent/Received tables, clear, `< 1 GB` download, hideable in Settings), `Drops History` in Fi.Drop, right-click local participant mute in VoiceDialog, `Compacted` density mode, and welcome DM / anti-flood / periodic announcements + Server rule parity in `FieldAdminPanel` with glowing role dot indicators.

### New Fi.t2t, Media & Look Features
- **Right-click message copy:** Fi.t2t (including detached windows), Fi.Servers, Fi.Fields, and Fi.BayEvery gained a “Copy message” action; Fi.t2t copies the exact message text without the nickname or service decorations.
- **Fi.t2t reactions:** right-click a message → “React” → `👍` / `❤️` / `👎`. The reaction is stored beside the message, sent as an encrypted `reaction` packet, synced across devices, and updated for both peers without losing the scroll position.
- **Fi.t2t history search:** content search across all chats plus a date filter (upper bound inclusive); an empty text query is allowed when a range is selected. Double-clicking a result opens the chat and scrolls to the match, loading older history when needed.
- **Emoji packs:** `Settings → Emoji` imports a ZIP of images named by Unicode code points (`1f600.png`, `2764-fe0f.png`), selects the active set, and deletes it. Limits: 64 MB per archive, 8 MB per file, 4000 files; extraction uses only generated flat names. The set applies after “Save” and replaces emoji in Fi.t2t, Fi.Servers, Fi.Fields, Fi.BayEvery, reactions, and the picker; the original message text is never rewritten.
- **Voice notes & offline hint:** in Modern-like and Dark10's the voice note is a microphone glyph beside the other composer actions, while the other classic themes keep the “ГС” word button; the “peer is offline” hint is shown once per offline period and resets when the peer returns.
- **Reliable notifications & presence:** Fi.t2t, call, Fi.Servers, and Fi.Fields notifications appear as an in-app toast over the windows even without a system tray or while minimized, and sounds are not duplicated. Fi.t2t presence reads live connections and LAN peers, accounts for `PeerConnection`, caps its cache at 120 seconds, and clears the entry immediately on `peer_lost`.
- **Tray unread counter:** a number on the tray icon, its tooltip, and a menu item; only chats with notifications enabled for the matching source (`Fi.t2t`, `Fi.Servers`, `Fi.Fields`) are counted. Persisted unread counts are restored after a restart, and reading or deleting a chat removes it from the counter immediately.
- **`Dark10's` theme:** a high-contrast dark theme in the mid-2010s Fusion/Breeze spirit — an all-graphite canvas (`#1B1A19` / `#232220` / `#32312F` / `#3E3D3A`), accent `#6BC260`, flat 3–4 px corners, `#3A3937` hairline outlines, slim progress bars and sliders. Dark side lists, square avatars with softened corners, a dark composer with a solid green send button, solid qTox-style tab silhouettes instead of thin outlines, icon-only solid composer actions (file, photo, video, GIF, emoji, microphone, call), a reworked settings gear, and a dark emoji picker.
- **`Chinatown` theme:** a dark lacquered teahouse — a warm burgundy-black canvas (`#140D0E` / `#1A1011`), panels in `#231618` / `#2B1B1D`, amber light (`#E89B3C` / `#F5B041`), sakura accents (`#F2A6B3` / `#E57A8D`), rice-paper text `#F5EBE1` with muted `#A68E80`; lacquer highlights, an amber halo around the focused composer, corner accents, and a soft vignette. Its own icon family is thin line-art whose nodes are amber dew-drops and closed buds, with a matching composer and amber send bead, dark lists with an amber selection edge, plaque-shaped avatars, and a warm emoji picker. The link indicator is warm jade `#52B788` while connected and amber while searching.

### Messaging, Search, Tools & Security (1.4.0 Final)
- **Fi.t2t Editing, Replies, Forwarding & Resumable Offline Delivery:**
  - Added `edit_msg`, text message deletion and in-flight file cancel (`file_cancel`), **Saved Messages**, forwarding from rooms & BayEvery into Fi.t2t, per-chat clear, contact blocking, offline mailbox delivery, and resumable large transfers preserved across restarts.
  - Added message replies everywhere (via right-click), rich formatting (`***bold***`, `///italic///`, and selection context menu), `@mention` autocomplete with `#snpid`, date dividers, automation `/commands`, custom chat folders (`Settings → Fi.t2t`), and Fi.t2t JSON export.
  - Added pre-send attachment preview bar (`Ctrl+V` and Drag-and-Drop) with optional photo/video compression, image lightbox, inline code/text viewer (`FilePreviewDialog`), fixed `VideoPlayerDialog`, optional `SHA-256` file verification, and `Fi.Drop` `multisend` mode.
- **Polls, Ghost Mode, Call Recording & Room Moderation:**
  - Interactive polls (with an admin-only poll rule), room slow mode, and an admin `Audit Log` dialog.
  - `Ghost` read-only mode, Fi.t2t call recording, microphone `Noise Gate`, and an E2EE `Safety Numbers` inspection window.
- **Global Search, Hotkeys, Backups & Lock Protection:**
  - `Ctrl+K` global search across all chats and files, Fi.Net clipboard history (`Ctrl+Shift+V`), `Ctrl+Alt+1..8` tab switching, a dedicated **Hotkeys** settings tab, and a live `Network Map`.
  - Organized **Settings** into tabs; added `Ctrl+L` lock, inactivity auto-lock, `Panic PIN`, and password-protected `.fibackup` export/restore.
  - Hardened transport & calls: removed plaintext TCP/UDP fallback and required end-to-end encrypted WebRTC signaling for every call (auto-queuing first-contact call offers until key exchange completes).
  - Improved WAN NAT/DHT reliability and `Fi.Drop WebShare`: proper DHT `announced_port`, CGNAT BEP 42 stabilization, UDP 9400 firewall rule, priority for port `9400` / relay hints, accurate `ROLE_DIRECT` tracking, and direct localhost/LAN HTTP opener bypassing OS HTTP proxies in `WebShare` and UPnP.

### Privacy & Build Signing
- **Local media privacy:** the `users`, `data`, `temp`, stock `files` folder, database directory, and attachments are restricted to the owner: `icacls` on Windows (owner, SYSTEM, Administrators) and `chmod 700/600` on macOS/Linux. This limits access rather than encrypting content. A user-chosen external downloads folder is deliberately left untouched; the app keeps reading and showing attachments.
- **Release signing:** `build_wss.bat` signs the Windows build with Authenticode (`signtool`, SHA-256, timestamp) before the manifest is produced; `build_unix.sh` signs embedded frameworks/dylibs and the `.app` with a Developer ID certificate, submits to `notarytool`, and runs `stapler staple`; GitHub Actions forwards the certificates and notarization credentials from secrets. The variables and secrets are documented in `SIGNING.md`. Without trusted certificates, SmartScreen/Gatekeeper warnings remain — an OS constraint, not a build defect.
