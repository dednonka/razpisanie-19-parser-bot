# Инструкция для ИИ-агента (OpenCode): собрать EXE и APK (Python внутри, Chaquopy) «Бот расписания»

Ты собираешь оболочки вокруг готового проекта. **Логику бота не меняй** (`schedule_bot.py`,
`schedule_bot_mtproto.py`, `sources.py`, `launcher.py`, `launcher_ui.html`) — только добавляй файлы сборки.
Если что-то не собирается, чини сборку, а не бота. Если чего-то не хватает (SDK, интернет, Windows) —
**так и напиши в отчёте, ничего не имитируй** и не называй непроверенное «работающим».

## 0. Что это за проект

Telegram-бот расписания школы + лаунчер: маленький локальный сервер (`launcher.py`, только стандартная
библиотека) отдаёт страницу `launcher_ui.html` на `http://127.0.0.1:8765` — настройки, кнопка
запуска/остановки бота, консоль. Бот запускается отдельным процессом.

| Файл | Роль |
|---|---|
| `launcher.py` | сервер лаунчера, хранит `settings.json`, запускает бота |
| `launcher_ui.html` | весь интерфейс (его же показывают оболочки) |
| `desktop_app.py` | окно для Windows (pywebview) — точка входа для .exe |
| `schedule_bot.py` / `schedule_bot_mtproto.py` | бот (прямой режим / через MTProto-прокси) |
| `sources.py`, `school_calendar.py` | источники .xlsx и каникулы |
| `android_entry.py` | вход для Android-приложения (Chaquopy): поднимает лаунчер внутри APK |
| `termux_start.sh` | устаревший запуск в Termux (запасной путь) |
| `build_windows.bat` | готовая команда сборки EXE |

Зависимости бота: `requests`, `openpyxl`, `telethon`. Для окна Windows: `pywebview`.

## 1. Сначала проверь проект как есть (любая ОС, Python 3.10+)

```
pip install requests openpyxl telethon
python launcher.py --no-browser &
curl -s http://127.0.0.1:8765/api/settings        # должен вернуть JSON с полями настроек
curl -s http://127.0.0.1:8765/ | head -c 200       # должен вернуть HTML
```
Если это не работает — остановись и сообщи, дальше не иди.

## 2. EXE для Windows (собирать только на Windows 10/11 x64, Python 3.10–3.12)

Из папки проекта выполни `build_windows.bat` (создаёт `.venv`, ставит зависимости, запускает PyInstaller).
Результат: `dist\ScheduleBot.exe`.

Важное, из-за чего сборки обычно ломаются:
- В .exe нет отдельного python. Поэтому `launcher.py` в собранном виде запускает бота так:
  `ScheduleBot.exe --run-bot schedule_bot.py` (то же приложение исполняет скрипт через `runpy`). Это уже
  реализовано, не «исправляй».
- Скрипты бота лежат в сборке как **данные** (`--add-data`), поэтому PyInstaller не видит их импортов.
  Все сторонние библиотеки перечислены через `--hidden-import` / `--collect-submodules`. Если при запуске
  в консоли лаунчера появляется `ModuleNotFoundError: X` — добавь `--hidden-import X` в `build_windows.bat`.
- Настройки и сессии Telegram пишутся в `%APPDATA%\ScheduleBot\`, не рядом с exe.
- Для окна нужен WebView2 Runtime (на Windows 11 и свежей 10 уже есть). Если его нет, pywebview падает —
  тогда приложение само открывает браузер. Это нормально, но отметь в отчёте.

Проверка (обязательна, руками на Windows):
1. Запусти `dist\ScheduleBot.exe` — открывается окно с интерфейсом, вкладка «Настройки».
2. Введи токен-заглушку `7421000000:AAHabcdefghijklmnopqrstuvwxyz123` и в «Где лежит расписание» любую
   ссылку `https://cloud.mail.ru/public/AB12/xyz_9`, нажми «Сохранить», затем «Запустить бота».
3. На вкладке «Консоль» должны появиться строки `=== запуск: schedule_bot.py ===` и ошибки сети
   (токен ненастоящий — это ожидаемо). Не должно быть `ModuleNotFoundError`.
4. Проверь, что создан `%APPDATA%\ScheduleBot\settings.json`.
5. Закрой окно: в диспетчере задач не должно остаться процессов `ScheduleBot.exe`
   (`tasklist | findstr ScheduleBot`).

Если антивирус или SmartScreen ругается на `--onefile` — это типичное ложное срабатывание PyInstaller.
Запасной вариант: заменить `--onefile` на `--onedir`, упаковать папку `dist\ScheduleBot` в zip.

## 3. APK для Android: Python внутри приложения (Chaquopy), без Termux

Идея: APK сам содержит Python (плагин Chaquopy). Foreground-сервис запускает `launcher.py` внутри
приложения, а `WebView` показывает его страницу — функционал такой же, как в Windows-версии:
настройки, запуск/остановка бота, консоль. Termux не нужен (`termux_start.sh` — устаревший запасной путь).

Бот внутри APK работает **потоком в том же процессе** (отдельный python на Android запустить нельзя).
Это уже реализовано в Python-части и проверено на Linux — **не переписывай**:
- `SCHEDULEBOT_INPROC=1` включает этот режим, `LAUNCHER_DATA_DIR` — куда писать настройки и сессии
  Telegram (нужна `filesDir` приложения), `LAUNCHER_UI_FILE` — необязательный явный путь к странице;
- `android_entry.start(data_dir, port=8765)` поднимает лаунчер в фоновом потоке и сразу возвращается,
  `android_entry.stop()` останавливает бота и сервер;
- остановка бота мягкая (до ~25 с), перезапуск без перезапуска приложения работает.

Нужны: JDK 17, Android SDK (platform 34, build-tools 34.0.0), Gradle ≥ 8.7 (лучше wrapper). Если SDK нет и
поставить его нельзя — сообщи об этом, APK не имитируй. Если в соседней папке уже есть рабочий
Android-проект (например, Termux-вариант) — **не ломай его**: сделай отдельную копию/модуль для варианта
с Chaquopy.

**Gradle (Kotlin DSL; версии подбери по актуальной таблице совместимости Chaquopy с AGP/Gradle и
по документации https://chaquo.com/chaquopy/ — не угадывай)**
- Подключи плагин `com.chaquo.python` (актуальная версия), `minSdk 24`, `targetSdk 34`, `compileSdk 34`.
- `ndk { abiFilters += listOf("arm64-v8a", "x86_64") }` (для старых телефонов можно добавить `armeabi-v7a`).
- `chaquopy { defaultConfig { version = "3.11"` (любая версия Python, которую поддерживает выбранный
  плагин), `pip { install("requests"); install("openpyxl"); install("telethon") } } }`.
  Ничего нативного (`cryptg`, `python-socks`) ставить не нужно — бот работает без них.
- Python-исходники положи в `app/src/main/python/`: `launcher.py`, `launcher_ui.html`, `android_entry.py`,
  `schedule_bot.py`, `schedule_bot_mtproto.py`, `sources.py`, `school_calendar.py`.
  **Не кладите** `desktop_app.py`, `vk_bot.py`, `test_change_detection.py`.
- Страницу `launcher_ui.html` лаунчер читает через `pkgutil.get_data` (это работает с загрузчиком
  Chaquopy). Если на устройстве главная страница отдаёт ошибку «launcher_ui.html не найден» — запасной
  вариант: положи файл в `assets/`, при старте копируй его в `filesDir` и передай путь в `LAUNCHER_UI_FILE`
  (выставь переменную окружения до вызова `android_entry.start`).

**AndroidManifest.xml**
- Разрешения: `INTERNET`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_SPECIAL_USE`, `POST_NOTIFICATIONS`,
  `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`.
- `android:networkSecurityConfig="@xml/network_security_config"`: cleartext разрешён **только** для
  `127.0.0.1` и `localhost`.
- Сервис `BotService` с `android:foregroundServiceType="specialUse"` (и `<property
  android:name="android.app.PROPERTY_SPECIAL_USE_FGS_SUBTYPE" android:value="Telegram-бот расписания работает в фоне"/>`).
  Не используй тип `dataSync`: на Android 15 он ограничен по времени.

**Kotlin**
- `BotService` (foreground, постоянное уведомление «Бот расписания работает»): в `onStartCommand`
  один раз запусти Python (`if (!Python.isStarted()) Python.start(AndroidPlatform(this))`) и вызови
  `Python.getInstance().getModule("android_entry").callAttr("start", filesDir.absolutePath)` **в фоновом
  потоке**, не в главном. `onDestroy` — `callAttr("stop")`. `START_STICKY`.
- `MainActivity`: запроси `POST_NOTIFICATIONS` (API 33+), запусти `BotService`, в фоновом потоке опрашивай
  `GET http://127.0.0.1:8765/api/status` (таймаут 1,5 с, до 30 с), затем покажи `WebView` с
  `http://127.0.0.1:8765/` (включены JavaScript и DOM storage). В `WebViewClient.shouldOverrideUrlLoading` все
  адреса, кроме `127.0.0.1`, открывай через `Intent.ACTION_VIEW` (ссылки на @BotFather и my.telegram.org
  должны открываться в Telegram/браузере, а не внутри WebView). Пока сервер не ответил — родной экран
  «Запускаю…»; если не ответил за 30 с — экран с ошибкой и кнопкой «Повторить».
- При первом запуске один раз предложи отключить оптимизацию батареи для приложения
  (`Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`), иначе система усыпит бота.
- Кнопка «назад» не должна убивать сервис: сворачивай приложение, бот продолжает работать.

**Сборка и подпись**
- Отладочная: `./gradlew assembleDebug` → `app/build/outputs/apk/debug/app-debug.apk`.
- Релизная: keystore через `keytool -genkeypair -v -keystore release.jks -alias schedulebot -keyalg RSA
  -keysize 2048 -validity 10000`, пароли только в `keystore.properties` (в `.gitignore`, **не публикуй**),
  `signingConfigs.release` читает его; `./gradlew assembleRelease` →
  `app/build/outputs/apk/release/app-release.apk`. Проверь подпись: `apksigner verify --print-certs`.
- Ожидаемый размер — порядка 20–40 МБ (внутри Python). Типичные поломки: не принятые лицензии
  (`yes | sdkmanager --licenses`), нет `ANDROID_HOME`/`local.properties`, JDK не 17, версия Python не
  поддерживается плагином, несовместимые AGP/Gradle/Kotlin, pip внутри Gradle не может скачать пакет
  (проверь доступ в интернет у Gradle).

**Проверка APK** (на устройстве или эмуляторе arm64/x86_64; если их нет — так и напиши):
1. Установи (`adb install -r <apk>`), открой: за несколько секунд появляется интерфейс с вкладкой
   «Настройки» (токена ещё нет).
2. Ссылка «Получить токен у @BotFather» открывается в Telegram/браузере, не в WebView.
3. Введи токен-заглушку `7421000000:AAHabcdefghijklmnopqrstuvwxyz123` и, например, ссылку на любую публичную
   папку Mail.ru, нажми «Сохранить», «Запустить бота». В «Консоли» есть строки `=== запуск: … ===`, без
   `ModuleNotFoundError` и без ошибок SSL. Ошибка токена/сети — ожидаема.
4. «Остановить бота» срабатывает за ≤ 30 с, повторный «Запустить» работает.
5. Сверни приложение, заблокируй экран на 10 минут — уведомление остаётся, интерфейс при возврате живой.
6. Убедись, что настройки сохраняются после полного закрытия и повторного открытия приложения.

## 4. Отчёт

В конце выведи: список собранных файлов с путями и `sha256`, что именно проверено и чем, что **не**
проверено (и почему), версии инструментов, значения, которые должен задать владелец (`REPO_URL`,
пароли keystore). Никаких токенов и паролей в отчёте и в репозитории.
