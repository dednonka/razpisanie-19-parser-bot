"""Окно для Windows (.exe): тот же лаунчер, но не в браузере, а в своём окне.

    python desktop_app.py            # запуск из исходников (нужен pip install pywebview)
    build_windows.bat                # сборка ScheduleBot.exe (см. BUILD_INSTRUCTIONS.md)

Если pywebview не установлен или недоступен, откроется обычный браузер.
При закрытии окна бот останавливается.
"""
import socket
import sys
import threading
import time
import webbrowser

import launcher


def pick_port():
    for port in (launcher.PORT, 0):                       # сначала обычный, иначе любой свободный
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("нет свободного порта")


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--run-bot":   # внутренний режим .exe: запустить бота
        return launcher.run_bot_script(sys.argv[2])
    port = pick_port()
    srv = launcher.make_server(port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    try:
        import webview
        webview.create_window("Бот расписания", url, width=460, height=820, min_size=(380, 600))
        webview.start()
    except Exception:
        webbrowser.open(url)
        print(f"Открыто в браузере: {url}. Закрой это окно, чтобы остановить бота.")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    finally:
        launcher.BOT.stop()
        srv.shutdown()


if __name__ == "__main__":
    main()
