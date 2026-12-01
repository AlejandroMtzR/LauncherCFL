import ctypes
import json
import os
import sys
import time


# RECURSOS — funciona tanto en desarrollo como en .exe compilado

def recurso(path):
    """
    En desarrollo:  busca relativo al proyecto
    En .exe:        busca en la carpeta temporal _MEIPASS de PyInstaller
    """
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), path)


def _arg_value(name):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return ""


# ── PRUEBA DE ARRANQUE (la usa el actualizador antes de instalar este .exe) ──
# Va ANTES del mutex: se ejecuta mientras el launcher viejo sigue abierto.
# Construye la ventana completa (sin mostrarla) para comprobar que Qt, sus
# plugins y todos los módulos cargan, y reporta la versión real del .exe.
if "--self-test" in sys.argv:
    report = _arg_value("--report")
    code, error = 0, ""
    try:
        from PySide6.QtWidgets import QApplication
        from core.launcherUpdate import LAUNCHER_VERSION
        from ui.main_window import MainWindow
        app = QApplication(sys.argv)
        window = MainWindow(resource_fn=recurso, self_test=True)
        # SIN processEvents(): dispararía los QTimer.singleShot(0) de la UI
        # (p. ej. la lista de versiones arranca un hilo que consulta a Mojang)
        # y os._exit con ese hilo a mitad de una conexión TLS aborta el
        # proceso (0xC0000409) de forma intermitente.
        window.deleteLater()
    except Exception as exc:  # pragma: no cover - solo en el exe roto
        code, error = 1, f"{exc.__class__.__name__}: {exc}"
        try:
            from core.launcherUpdate import LAUNCHER_VERSION
        except Exception:
            LAUNCHER_VERSION = ""
    if report:
        try:
            with open(report, "w", encoding="utf-8") as f:
                json.dump({"version": LAUNCHER_VERSION, "ok": code == 0,
                           "error": error, "exe": sys.executable}, f)
        except OSError:
            pass
    os._exit(code)


from core.launcherUpdate import finalize_startup, write_boot_ack

finalize_startup(sys.argv)

UPDATE_TOKEN = _arg_value("--update-token")


# APP USER MODEL ID
# Hace que Windows muestre el ícono correcto en:
#   Barra de tareas
#   Alt+Tab
#   Notificaciones
#   Menú inicio (si se fija)

ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("cfl.launcher.v2")



# MUTEX — evitar que se abra dos veces

MUTEX_NAME = "CFL_LAUNCHER_MUTEX_V2"
ERROR_ALREADY_EXISTS = 183


def _acquire_mutex():
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        ctypes.windll.kernel32.CloseHandle(handle)
        return None
    return handle


def _focus_existing_window():
    """Trae al frente la ventana ya abierta en lugar de solo avisar."""
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, "CFL Launcher")
    if hwnd:
        user32.ShowWindow(hwnd, 9)          # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    return False


mutex = _acquire_mutex()
if mutex is None and UPDATE_TOKEN:
    # Recién actualizado: el proceso viejo puede tardar un instante en soltar
    # el mutex. Esperar en vez de cerrarse (si no, "no se abre solo").
    deadline = time.time() + 20
    while mutex is None and time.time() < deadline:
        time.sleep(0.25)
        mutex = _acquire_mutex()

if mutex is None:
    if UPDATE_TOKEN:
        # Otra instancia de ESTE mismo .exe (ya actualizado) ganó el mutex,
        # p. ej. porque el usuario le dio doble clic mientras se actualizaba.
        # El .exe nuevo evidentemente arranca: confirmarlo al actualizador
        # para que no restaure la versión anterior.
        write_boot_ack(UPDATE_TOKEN)
    if not _focus_existing_window():
        ctypes.windll.user32.MessageBoxW(
            0,
            "CFL Launcher ya está abierto.",
            "CFL Launcher",
            0x40  # MB_ICONINFORMATION
        )
    sys.exit(0)



# ARRANQUE

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QIcon
from PySide6.QtCore import QTimer
from ui.main_window import MainWindow

app = QApplication(sys.argv)
app.setApplicationName("CFL Launcher")
app.setOrganizationName("CFL")

# Ícono global de la app (barra de tareas + ventana)
icon_path = recurso("assets/logo.ico")
app.setWindowIcon(QIcon(icon_path))

# Pasar la función recurso() a MainWindow para que cargue
# assets correctamente dentro del .exe
window = MainWindow(resource_fn=recurso)
window.show()

if UPDATE_TOKEN:
    # Confirmar al actualizador cuando la ventana NUEVA ya se pintó: así
    # "actualizado" significa de verdad que el usuario ve la versión nueva.
    QTimer.singleShot(300, lambda: write_boot_ack(UPDATE_TOKEN))

code = app.exec()
try:
    from ui.version_list import wait_loaders
    wait_loaders(3000)
except Exception:
    pass
# Salida inmediata: si el usuario cierra con una descarga/carga en segundo
# plano, dejar que Python destruya esos QThread en marcha provoca el error
# "QThread: Destroyed while thread is still running" (cierre abrupto).
# Los ajustes ya se guardaron con sync() en closeEvent.
os._exit(code)
