# ⚡ MarTgDonwloader

<p align="center">
  <b>Быстрый десктопный загрузчик для Telegram на базе Multi-Bot MTProto Swarm, встроенного 7-Zip и современного тёмного интерфейса</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/Platform-Windows%20x64-0078D6?style=for-the-badge&logo=windows&logoColor=white" alt="Windows" />
  <img src="https://img.shields.io/badge/UI-PyWebView-1E1E2E?style=for-the-badge" alt="PyWebView" />
  <img src="https://img.shields.io/badge/Archiver-7--Zip%2026.06-2EA043?style=for-the-badge" alt="7-Zip" />
  <img src="https://img.shields.io/badge/License-GPLv3-blue?style=for-the-badge" alt="License" />
</p>

---

## ✨ Основные возможности

- 🤖 **Multi-Bot MTProto Swarm** — параллельная загрузка крупных файлов через рой ваших Telegram-ботов и общую буферную группу.
  - Строгая блокировка «1 бот = 1 файл» без скачков между файлами.
  - Два режима распределения: **равномерно (`spread`)** и **фокус на первом файле (`focus`)**.
  - Автоматический перевод завершённых ботов на помощь оставшимся файлам.
- 🚀 **Реальный замер канала и подбор ботов**
  - Длительный (~8.5 с) замер скорости с расчётом **P90 (почти пиковой)** скорости, скорости записи на диск, CPU и RAM.
  - Кнопка **«Сколько ботов выбрать?»** с рекомендацией и безопасным максимумом, плюс предупреждение при перегрузке канала.
- 📦 **Быстрая авто-распаковка (7-Zip 26.06 x64)**
  - Проверка комплектности многотомных архивов (`.zip` / `.z01`, `.part1.rar`, `.7z.001`) до начала загрузки.
  - Многопоточная распаковка, поддержка паролей (и перераспаковка из истории с выбором папки и удалением исходников).
- 🎨 **Кастомизируемый интерфейс**
  - 10 цветовых тем, масштабирование, поддержка пользовательских шрифтов, 90-секундный график скорости с истинным пиком сессии.
  - Палитра команд (`Ctrl + K`) с переназначением горячих клавиш по ПКМ или иконке карандаша.
  - Независимая QR-сессия, импорт из Telegram Desktop, автодетект прокси (`SOCKS5` / `HTTP` / `TG-WS` / `MTProto`).
- 🔄 **Автообновления через GitHub Releases**
  - Проверка новых версий в фоне и из настроек, автоматическое скачивание нового `.exe` и перезапуск.

---

## 🗂️ Структура проекта

```text
MarTgDonwloader/
├── app.py                  # Точка входа PyWebView
├── tdl_backend.py          # Основной backend API, загрузка, история, сессии
├── swarm_downloader.py     # Координатор Multi-Bot Swarm (Telethon MTProto)
├── network_probe.py        # Замер скорости канала (P90), расчёт ботов, поиск прокси
├── archive_helper.py       # Инспекция и распаковка архивов (7-Zip / WinRAR / tar)
├── mtproto_bridge.py       # Локальный MTProto-прокси мост
├── conpty_runner.py        # ConPTY обёртка для потокового вывода tdl
├── storage.py              # Конфигурация и история (AppSettings / HistoryItem)
├── updater.py              # Проверка и установка обновлений из GitHub Releases
├── ui/                     # Веб-интерфейс (index.html, styles.css, app.js)
├── tests/                  # Автотесты (unittest)
└── MarTgDonwloader.spec    # Конфигурация сборки PyInstaller
```

---

## 🛠️ Запуск и сборка из исходников

### 1. Установка зависимостей
```bash
pip install -r requirements.txt
```

> Также для полной работы рядом с проектом (или в `PATH`) должны находиться `tdl.exe` и `7z.exe` + `7z.dll`.

### 2. Запуск в режиме разработки
```bash
python app.py
```

### 3. Запуск автотестов
```bash
python tests/test_suite.py
```

### 4. Сборка в один `.exe`
```bash
pyinstaller --clean -y --distpath . MarTgDonwloader.spec
```

---

## 📄 Лицензия

Проект распространяется под лицензией [GNU GPL v3](LICENSE).
