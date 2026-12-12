# Подпись релизов Fi.Net

Windows SmartScreen и macOS Gatekeeper предупреждают о любом файле, который
скачали из интернета и который не подписан доверенным сертификатом.  Сама
сборка Fi.Net этого сделать не может: нужен сертификат, выпущенный доверенным
удостоверяющим центром, и закрытый ключ.  Скрипты уже умеют применять такие
сертификаты; без них релиз остаётся рабочим, но предупреждения ОС сохранятся.

## Манифест приложения и подпись — разные вещи

В `packaging/windows/FiNet.manifest` лежит манифест приложения Windows:
`asInvoker`, `PerMonitorV2`, `longPathAware` и Common Controls v6.  Он
встраивается в exe и влияет только на то, как Windows запускает окно (без UAC,
с корректным DPI и длинными путями).  **Манифест не является подписью и не
убирает SmartScreen.**  SmartScreen проверяет Authenticode-подпись, её
доверенную цепочку, метку времени и накопленную репутацию файла.

На macOS отдельного «манифеста» нет: Gatekeeper проверяет подпись Developer ID,
нотаризацию Apple и приклеенный тикет.  `Info.plist` (имя, версия, категория,
разрешения микрофона/камеры) на это не влияет.

Не путайте это с `FiNet.manifest` и `FiNet.manifest.sig`: это внутренний список
хешей сборки, подписанный ключом Ed25519.  Его проверяет сам Fi.Net при старте,
а Windows и macOS этот файл не читают.

Чтобы релиз не выпускался молча без доверия, задайте
`FINET_REQUIRE_SIGNING=1`.  Тогда `build_wss.bat` завершится ошибкой без
сертификата Authenticode, а `build_unix.sh --app` — без Developer ID и
нотариальных данных; после нотаризации macOS-сборка дополнительно проверяется
через `spctl --assess`.  `build.bat` не применяет Authenticode и при этом флаге
откажется собирать — для строгого релиза нужен `build_wss.bat`.  Без флага
сборка остаётся рабочей, но пишет предупреждение.

## Windows (SmartScreen)

Нужен сертификат Code Signing (OV или, лучше для SmartScreen, EV) и
`signtool.exe` из Windows SDK.

| Переменная | Назначение |
| --- | --- |
| `FINET_WINDOWS_PFX` | путь к `.pfx` с сертификатом и ключом |
| `FINET_WINDOWS_PFX_PASSWORD` | пароль `.pfx` |
| `FINET_WINDOWS_CERT_SHA1` | отпечаток сертификата в хранилище пользователя (альтернатива `.pfx`) |
| `FINET_TIMESTAMP_URL` | сервер метки времени, по умолчанию `http://timestamp.digicert.com` |

`build_wss.bat` подписывает `FiNet-1.4.0-WSS.exe` **до** создания manifest,
поэтому хэш в manifest остаётся верным, и проверяет подпись через
`signtool verify /pa`.

В GitHub Actions сертификат передаётся секретами:

* `FINET_WINDOWS_PFX_BASE64` — `.pfx` в base64;
* `FINET_WINDOWS_PFX_PASSWORD` — пароль;
* `FINET_WINDOWS_CERT_SHA1` — необязательный отпечаток сертификата из хранилища.

SmartScreen складывает репутацию постепенно: подписанный файл с меткой
времени перестаёт предупреждать после того, как Microsoft наберёт достаточно
данных о загрузках.  EV-сертификат даёт репутацию сразу.

## macOS (Gatekeeper)

Нужен `Developer ID Application` сертификат и учётные данные Apple для
нотаризации.

| Переменная | Назначение |
| --- | --- |
| `FINET_MACOS_IDENTITY` | например `Developer ID Application: Fice Company (TEAMID)` |
| `FINET_NOTARY_PROFILE` | профиль `xcrun notarytool store-credentials` |
| `FINET_NOTARY_APPLE_ID` | Apple ID (если профиль не используется) |
| `FINET_NOTARY_TEAM_ID` | Team ID |
| `FINET_NOTARY_PASSWORD` | app-specific password |

`build_unix.sh --app` подписывает вложенные framework/dylib с hardened runtime,
создаёт `.app`, отправляет его в `notarytool submit --wait`, затем
`stapler staple` приклеивает тикет к `.app`.  Без `FINET_MACOS_IDENTITY`
сборка использует ad-hoc подпись, и Gatekeeper предупреждает.

В GitHub Actions используются секреты:

* `FINET_MACOS_CERT_P12_BASE64`, `FINET_MACOS_CERT_PASSWORD`,
  `FINET_MACOS_KEYCHAIN_PASSWORD` — сертификат Developer ID;
* `FINET_NOTARY_PROFILE` **или** `FINET_NOTARY_APPLE_ID` +
  `FINET_NOTARY_TEAM_ID` + `FINET_NOTARY_PASSWORD`.

## Чего не делает подпись

* не заменяет `manifest`-подпись Fi.Net (проверка целостности при запуске);
* не отменяет предупреждение, если сертификат отозван или истёк;
* не помогает, если пользователь скачал файл из подозрительного источника —
  SmartScreen всё равно может показать предупреждение до накопления репутации.
