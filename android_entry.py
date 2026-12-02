"""Точка входа для Android-приложения с Python внутри (Chaquopy).

Kotlin вызывает один раз (из сервиса, который живёт всё время работы бота):

    val py = Python.getInstance()
    py.getModule("android_entry").callAttr("start", filesDir.absolutePath)

Дальше интерфейс доступен в WebView по адресу http://127.0.0.1:8765, а бот запускается и
останавливается кнопками на этой странице — так же, как в Windows-версии.
"""
import os
import threading

_server = None


def start(data_dir, port=8765):
    """Запускает лаунчер в фоновом потоке и сразу возвращается. Повторный вызов ничего не делает."""
    global _server
    if _server is not None:
        return port
    os.environ["SCHEDULEBOT_INPROC"] = "1"          # до импорта launcher!
    os.environ["LAUNCHER_DATA_DIR"] = data_dir
    import launcher
    _server = launcher.make_server(port)
    threading.Thread(target=_server.serve_forever, daemon=True).start()
    return port


def stop():
    """Остановить бота и сервер (например, когда пользователь закрыл сервис)."""
    global _server
    if _server is None:
        return
    import launcher
    launcher.BOT.stop()
    _server.shutdown()
    _server = None
