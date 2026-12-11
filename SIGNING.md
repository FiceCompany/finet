# Подпись релизов Fi.Net

Windows SmartScreen и macOS Gatekeeper предупреждают о любом файле, который
скачали из интернета и который не подписан доверенным сертификатом.  Сама
сборка Fi.Net этого сделать не может: нужен сертификат, выпущенный доверенным
удостоверяющим центром, и закрытый ключ.  Скрипты уже умеют применять такие
сертификаты; без них релиз остаётся рабочим, но предупреждения ОС сохранятся.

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
