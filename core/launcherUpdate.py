# -*- coding: utf-8 -*-
"""
Actualización del launcher — versión verificable.

Hay DOS ejecutables por release (ambos en el release de GitHub con tag = versión):

  CFL-Launcher-real.exe  launcher completo (PyInstaller). Es lo que descargan
                         los launchers >= 5.3.6 para actualizarse.
  CFL-Launcher.exe       actualizador/puente en C# (tools/UpdateBridge.cs).
                         * Los launchers viejos (<= 5.3.5) descargan este
                           asset y lo copian sobre sí mismos; al abrirse, el
                           puente baja SIEMPRE el último CFL-Launcher-real.exe.
                         * Este launcher lo lleva DENTRO (updater/CFL-Updater.exe)
                           y lo usa para el reemplazo: muestra progreso, espera
                           a que el launcher viejo cierre, cambia el .exe,
                           comprueba el hash, abre el nuevo y espera su
                           confirmación de arranque. Si el nuevo no arranca,
                           restaura el anterior.

Fuente de verdad de la versión: LAUNCHER_VERSION (viaja dentro del .exe).
launcherVersion.txt ya NO se usa: los launchers viejos confiaban en ese
archivo y, si el reemplazo fallaba, creían estar actualizados aunque seguían
mostrando la interfaz vieja.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid

import requests

# ── Config (un solo lugar) ───────────────────────────────────────────────
GITHUB_USER = "AlejandroMtzR"
GITHUB_REPO = "LauncherCFL"
REAL_ASSET = "CFL-Launcher-real.exe"      # launcher completo
BRIDGE_ASSET = "CFL-Launcher.exe"         # puente / actualizador (C#)
UPDATER_EXE = "CFL-Updater.exe"           # copia del puente que va dentro del bundle

LAUNCHER_VERSION = "5.4.0"

# CFL_LAUNCHER_UPDATE_API: solo para pruebas de punta a punta (un servidor local
# que imita la API de GitHub). Los usuarios normales nunca la definen.
API_OVERRIDE = os.environ.get("CFL_LAUNCHER_UPDATE_API", "").strip()
API_URL = API_OVERRIDE or f"https://api.github.com/repos/{GITHUB_USER}/{GITHUB_REPO}/releases/latest"
LATEST_PAGE = f"https://github.com/{GITHUB_USER}/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_USER}/{GITHUB_REPO}/releases"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": f"CFL-Launcher/{LAUNCHER_VERSION}",
}

APP_DIR = os.path.join(os.getenv("APPDATA", os.path.expanduser("~")), "CFLLauncher")
UPDATES_DIR = os.path.join(APP_DIR, "updates")
LOGS_DIR = os.path.join(APP_DIR, "logs")
BOOT_ACK_FILE = os.path.join(UPDATES_DIR, "boot_ack.json")
STATE_FILE = os.path.join(UPDATES_DIR, "update_state.json")
LOG_FILE = os.path.join(LOGS_DIR, "launcher_update.log")
# Archivos de versiones anteriores (solo para compatibilidad/limpieza).
LEGACY_VERSION_FILE = os.path.join(APP_DIR, "launcherVersion.txt")
LEGACY_PENDING_FILE = os.path.join(APP_DIR, "launcherVersion.pending")

# Tras tantos intentos fallidos con la MISMA versión se deja de reintentar
# automáticamente (evita bajar 70 MB en cada arranque) y se ofrece descarga manual.
MAX_ATTEMPTS = 3
ATTEMPT_WINDOW_S = 6 * 3600
MIN_EXE_BYTES = 15 * 1024 * 1024

for _d in (APP_DIR, UPDATES_DIR, LOGS_DIR):
    try:
        os.makedirs(_d, exist_ok=True)
    except OSError:
        pass

# Información del arranque actual (la UI la muestra).
startup_info = {"updated_from": "", "updated_to": "", "failed_target": "", "note": ""}


# ═════════════════════════════════════════════════════════════════════════
# VERSIONES
# ═════════════════════════════════════════════════════════════════════════
def current_version():
    return LAUNCHER_VERSION


def get_local_version():
    """Compatibilidad: la versión real es la que viaja dentro del .exe."""
    return LAUNCHER_VERSION


def parse_version(v):
    """'v5.4.0' -> (5, 4, 0); '5.4' -> (5, 4, 0); basura -> (0, 0, 0)."""
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))[:4]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


_parse_version = parse_version  # nombre antiguo usado por tests/otros módulos


def is_newer(remote, local=None):
    return parse_version(remote) > parse_version(local or LAUNCHER_VERSION)


# ═════════════════════════════════════════════════════════════════════════
# REGISTRO
# ═════════════════════════════════════════════════════════════════════════
def _log_file(msg):
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 512 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"[v{LAUNCHER_VERSION} pid {os.getpid()}] {msg}\n")
    except OSError:
        pass


def _emit(log, msg):
    _log_file(msg)
    if log:
        try:
            log(msg)
        except Exception:
            pass


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _load_state():
    return _read_json(STATE_FILE)


def _save_state(state):
    try:
        _write_json(STATE_FILE, state)
    except OSError:
        pass


# ═════════════════════════════════════════════════════════════════════════
# ARRANQUE: confirmar / detectar actualizaciones fallidas y limpiar
# ═════════════════════════════════════════════════════════════════════════
def _cleanup_leftovers():
    """Restos de reemplazos anteriores junto al .exe (respaldo .old) y en updates/."""
    if getattr(sys, "frozen", False):
        exe = sys.executable
        folder, name = os.path.split(exe)
        try:
            for entry in os.listdir(folder):
                low = entry.lower()
                if low.startswith(name.lower() + ".old") or low.startswith(name.lower() + ".bak"):
                    try:
                        os.remove(os.path.join(folder, entry))
                    except OSError:
                        pass
        except OSError:
            pass
    try:
        for entry in os.listdir(UPDATES_DIR):
            low = entry.lower()
            if low.endswith((".part", ".download", ".tmp")) or low.startswith("cfl-launcher-new"):
                path = os.path.join(UPDATES_DIR, entry)
                if time.time() - os.path.getmtime(path) > 3600:
                    os.remove(path)
    except OSError:
        pass


def finalize_startup(argv=None):
    """
    Se llama al inicio de main.py (antes del mutex). Confirma si este arranque
    es el resultado de una actualización y deja constancia si no lo es.
    """
    argv = list(argv if argv is not None else sys.argv)
    state = _load_state()

    # 1) Flujo de 5.3.6: su .bat deja launcherVersion.pending con la versión
    #    que DEBERÍA haber arrancado.
    pending = ""
    try:
        with open(LEGACY_PENDING_FILE, encoding="utf-8") as f:
            pending = f.read().strip()
        os.remove(LEGACY_PENDING_FILE)
    except OSError:
        pass
    if pending and not state.get("target"):
        state = {"target": pending, "from": "", "attempts": 1, "ts": time.time()}

    target = state.get("target", "")
    if target:
        if parse_version(LAUNCHER_VERSION) >= parse_version(target):
            startup_info["updated_from"] = state.get("from", "")
            startup_info["updated_to"] = LAUNCHER_VERSION
            _emit(None, f"Actualización confirmada: ahora corre v{LAUNCHER_VERSION}")
            state = {}
        else:
            startup_info["failed_target"] = target
            state["last_error"] = state.get("last_error") or (
                f"Se esperaba v{target} pero arrancó v{LAUNCHER_VERSION}")
            _emit(None, f"⚠️ La actualización a v{target} no quedó aplicada "
                        f"(sigue v{LAUNCHER_VERSION}); intento {state.get('attempts', 1)}")
        if state:
            _save_state(state)
        else:
            try:
                os.remove(STATE_FILE)
            except OSError:
                pass

    # 2) launcherVersion.txt: los launchers viejos lo leían como su versión.
    #    Borrarlo hace que cualquier copia vieja que quede en el equipo se
    #    reconozca como vieja y se actualice sola.
    try:
        os.remove(LEGACY_VERSION_FILE)
    except OSError:
        pass

    _cleanup_leftovers()


# Nombre antiguo (main.py de 5.3.6 lo llamaba así).
def finalize_pending_launcher_update(log=None):
    finalize_startup()


def write_boot_ack(token):
    """
    El launcher NUEVO lo escribe cuando su ventana ya está visible. El
    actualizador espera este archivo (con su token) para dar por buena la
    actualización; si no llega y el proceso muere, restaura el anterior.
    """
    if not token:
        return
    data = {
        "token": token,
        "version": LAUNCHER_VERSION,
        "pid": os.getpid(),
        "exe": sys.executable,
        "time": time.time(),
    }
    try:
        _write_json(BOOT_ACK_FILE, data)
        _emit(None, f"Arranque confirmado al actualizador (token {token[:8]})")
    except OSError as e:
        _emit(None, f"No se pudo escribir boot_ack: {e}")


# ═════════════════════════════════════════════════════════════════════════
# RELEASE REMOTO
# ═════════════════════════════════════════════════════════════════════════
def _release_from_api(log):
    r = requests.get(API_URL, headers=HEADERS, timeout=10)
    if r.status_code in (403, 429):
        raise RuntimeError("límite de consultas de GitHub alcanzado")
    r.raise_for_status()
    data = r.json()
    tag = str(data.get("tag_name", "")).strip()
    for asset in data.get("assets", []):
        if str(asset.get("name", "")).lower() == REAL_ASSET.lower():
            digest = str(asset.get("digest") or "")
            return {
                "version": tag.lstrip("vV"),
                "url": asset.get("browser_download_url"),
                "size": int(asset.get("size") or 0),
                "sha256": digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else "",
                "page": data.get("html_url") or RELEASES_PAGE,
            }
    _emit(log, f"⚠️ El release v{tag} no tiene {REAL_ASSET}")
    return None


def _release_from_redirect(log):
    """Sin API (límite de 60 consultas/h): /releases/latest redirige al tag."""
    r = requests.head(LATEST_PAGE, allow_redirects=False, timeout=10,
                      headers={"User-Agent": HEADERS["User-Agent"]})
    loc = r.headers.get("Location", "")
    m = re.search(r"/releases/tag/([^/?#]+)", loc)
    if not m:
        return None
    tag = m.group(1)
    return {
        "version": tag.lstrip("vV"),
        "url": f"https://github.com/{GITHUB_USER}/{GITHUB_REPO}/releases/download/{tag}/{REAL_ASSET}",
        "size": 0,
        "sha256": "",
        "page": f"https://github.com/{GITHUB_USER}/{GITHUB_REPO}/releases/tag/{tag}",
    }


def get_remote_release(log=None):
    """dict(version, url, size, sha256, page) del último release, o None."""
    try:
        rel = _release_from_api(log)
        if rel:
            return rel
    except requests.ConnectionError:
        _emit(log, "⚠️ Sin conexión — no se pudo verificar actualizaciones del launcher")
        return None
    except Exception as e:
        _emit(log, f"⚠️ GitHub API: {e} — probando método alternativo")
    if API_OVERRIDE:
        return None
    try:
        return _release_from_redirect(log)
    except Exception as e:
        _emit(log, f"⚠️ No se pudo consultar GitHub: {e}")
        return None


def _attempts_exhausted(version):
    state = _load_state()
    if parse_version(state.get("target", "")) != parse_version(version):
        return False
    recent = time.time() - float(state.get("ts", 0) or 0) < ATTEMPT_WINDOW_S
    return recent and int(state.get("attempts", 0) or 0) >= MAX_ATTEMPTS


def check_launcher_update(log=None):
    """
    Retorna (needs_update, version, release_dict|None).
    """
    rel = get_remote_release(log)
    if not rel:
        return False, LAUNCHER_VERSION, None

    _emit(log, f"🖥️  Launcher local:  v{LAUNCHER_VERSION}")
    _emit(log, f"🌐 Launcher remoto: v{rel['version']}")

    if not is_newer(rel["version"]):
        return False, LAUNCHER_VERSION, None

    if _attempts_exhausted(rel["version"]):
        startup_info["note"] = (
            f"La actualización a v{rel['version']} falló {MAX_ATTEMPTS} veces. "
            f"Descárgala a mano desde {rel['page']}")
        _emit(log, "⚠️ " + startup_info["note"])
        return False, LAUNCHER_VERSION, None

    return True, rel["version"], rel


# ═════════════════════════════════════════════════════════════════════════
# DESCARGA + VERIFICACIÓN
# ═════════════════════════════════════════════════════════════════════════
def _clean_env():
    """
    Un .exe PyInstaller --onefile pasa variables _PYI*/_MEIPASS2 a sus hijos.
    Si el launcher nuevo las hereda, puede reutilizar la carpeta temporal del
    VIEJO y mostrar la interfaz vieja (o fallar con "Failed to load Python DLL").
    """
    env = os.environ.copy()
    for key in list(env):
        up = key.upper()
        if up.startswith("_PYI") or up.startswith("PYINSTALLER_") or up == "_MEIPASS2":
            env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_exe(path, expected_version, log=None, timeout=120):
    """
    Igual que _verify_once, con UN reintento: la primera ejecución de un .exe
    recién descargado puede fallar por algo pasajero (antivirus escaneándolo,
    reinicio del driver de video). Una versión equivocada no se reintenta.
    """
    try:
        return _verify_once(path, expected_version, log, timeout)
    except RuntimeError as e:
        if "equivocado" in str(e):
            raise
        _emit(log, f"⚠️ Prueba de arranque falló ({e}); reintentando...")
        time.sleep(3)
        return _verify_once(path, expected_version, log, timeout)


def _verify_once(path, expected_version, log=None, timeout=120):
    """
    Arranca el exe con --self-test --report: construye la ventana principal
    (sin mostrarla) y escribe su versión. Comprueba que coincide con la del
    release; así nunca se instala un .exe que no arranca o que es otra versión
    (p. ej. un asset subido por error con la versión anterior).
    """
    report = os.path.join(UPDATES_DIR, f"selftest-{uuid.uuid4().hex[:8]}.json")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [path, "--self-test", "--report", report],
            env=_clean_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("el launcher descargado tardó demasiado en arrancar (prueba)")
    except OSError as e:
        raise RuntimeError(f"Windows no permitió ejecutar el launcher descargado: {e}")
    try:
        data = _read_json(report)
    finally:
        try:
            os.remove(report)
        except OSError:
            pass
    if result.returncode != 0:
        raise RuntimeError(f"el launcher descargado no arrancó (código {result.returncode})")
    got = str(data.get("version", ""))
    if not got:
        raise RuntimeError("el launcher descargado no reportó su versión")
    if expected_version and parse_version(got) != parse_version(expected_version):
        raise RuntimeError(
            f"el archivo publicado es v{got}, no v{expected_version} "
            "(el release de GitHub tiene el .exe equivocado)")
    _emit(log, f"✅ Prueba de arranque correcta (v{got})")
    return got


def download_new_exe(release, log=None, progress=None):
    """
    Descarga, comprueba tamaño/SHA-256/cabecera MZ y prueba el arranque.
    Devuelve la ruta del .exe verificado.
    """
    if isinstance(release, str):            # firma antigua: solo la URL
        release = {"url": release, "version": "", "size": 0, "sha256": ""}
    version = release.get("version", "")
    dest = os.path.join(UPDATES_DIR, f"CFL-Launcher-{version or 'new'}.exe")
    part = dest + ".part"

    # Reutilizar una descarga anterior ya verificada (reintentos).
    if os.path.isfile(dest) and release.get("sha256"):
        try:
            if _sha256(dest) == release["sha256"]:
                _emit(log, "♻️  Usando la descarga anterior (hash verificado)")
                if progress:
                    progress(100)
                verify_exe(dest, version, log)
                return dest
        except Exception:
            pass

    _emit(log, f"⬇️  Descargando launcher v{version}...")
    if progress:
        progress(0)
    h = hashlib.sha256()
    downloaded = 0
    try:
        with requests.get(release["url"], stream=True, timeout=(15, 60),
                          headers={"User-Agent": HEADERS["User-Agent"]}) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length", 0)) or int(release.get("size") or 0)
            start, last_pct, last_log = time.time(), -1, 0.0
            with open(part, "wb") as f:
                for chunk in r.iter_content(1024 * 256):
                    if not chunk:
                        continue
                    f.write(chunk)
                    h.update(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = min(99, int(downloaded * 100 / total))
                        if pct != last_pct and progress:
                            progress(pct)
                            last_pct = pct
                        now = time.time()
                        if log and now - last_log >= 1.5:
                            last_log = now
                            speed = downloaded / max(0.001, now - start)
                            eta = int((total - downloaded) / speed) if speed else 0
                            log(f"  {pct}% · {downloaded / 1048576:.1f}/{total / 1048576:.1f} MB · "
                                f"{speed / 1048576:.1f} MB/s · {eta // 60}m {eta % 60}s")
        expected_size = int(release.get("size") or 0) or total
        if expected_size and downloaded != expected_size:
            raise RuntimeError(f"descarga incompleta ({downloaded}/{expected_size} bytes)")
        if downloaded < MIN_EXE_BYTES:
            raise RuntimeError("el archivo descargado es demasiado pequeño para ser el launcher")
        digest = h.hexdigest()
        if release.get("sha256") and digest != release["sha256"]:
            raise RuntimeError("el archivo descargado está dañado (SHA-256 no coincide)")
        with open(part, "rb") as f:
            if f.read(2) != b"MZ":
                raise RuntimeError("el archivo descargado no es un .exe válido")
        os.replace(part, dest)
    except Exception:
        try:
            os.remove(part)
        except OSError:
            pass
        raise

    _emit(log, f"✅ Descarga completa ({downloaded / 1048576:.1f} MB, SHA-256 {digest[:12]}…)")
    verify_exe(dest, version, log)
    if progress:
        progress(100)
    return dest


# ═════════════════════════════════════════════════════════════════════════
# APLICAR: entregar el reemplazo al actualizador (C#) o, si falta, a un .bat
# ═════════════════════════════════════════════════════════════════════════
def _bundled_updater():
    candidates = []
    if hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "updater", UPDATER_EXE))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(root, "build", "updater", UPDATER_EXE))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _prepare_updater(log):
    """Copia el actualizador fuera de _MEIPASS (esa carpeta se borra al salir)."""
    src = _bundled_updater()
    if not src:
        return None
    dst = os.path.join(UPDATES_DIR, UPDATER_EXE)
    try:
        if not (os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src)
                and _sha256(dst) == _sha256(src)):
            tmp = dst + ".tmp"
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        return dst
    except OSError as e:
        _emit(log, f"⚠️ No se pudo preparar el actualizador: {e}")
        return None


def _parent_pid_if_bootloader():
    """En --onefile el proceso padre es el bootloader (mismo .exe)."""
    try:
        import ctypes
        from ctypes import wintypes
        ppid = os.getppid()
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, ppid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                if os.path.normcase(buf.value) == os.path.normcase(sys.executable):
                    return ppid
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return None


def _register_attempt(version, error=""):
    state = _load_state()
    same = parse_version(state.get("target", "")) == parse_version(version)
    state = {
        "target": version,
        "from": LAUNCHER_VERSION,
        "attempts": (int(state.get("attempts", 0) or 0) + 1) if same else 1,
        "ts": time.time(),
        "last_error": error,
    }
    _save_state(state)


def _start_detached(args):
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS \
            | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(args, env=_clean_env(), creationflags=flags, close_fds=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def _apply_with_bat(new_exe, current_exe, version, token, log):
    """Respaldo si el actualizador C# no está disponible."""
    bat_path = os.path.join(UPDATES_DIR, "cfl_update.cmd")
    pids = [str(os.getpid())]
    ppid = _parent_pid_if_bootloader()
    if ppid:
        pids.append(str(ppid))
    waits = "\n".join(
        f':wait{p}\ntasklist /FI "PID eq {p}" 2>nul | find "{p}" >nul\n'
        f'if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait{p})'
        for p in pids)
    backup = current_exe + ".old"
    bat = f"""@echo off
chcp 65001 >nul
{waits}
timeout /t 1 /nobreak >nul
del /f /q "{backup}" >nul 2>&1
set _tries=0
:moveloop
move /y "{current_exe}" "{backup}" >nul 2>&1
if not errorlevel 1 goto copy
set /a _tries+=1
if %_tries% geq 20 goto relaunch
timeout /t 1 /nobreak >nul
goto moveloop
:copy
copy /y /b "{new_exe}" "{current_exe}" >nul
if errorlevel 1 (move /y "{backup}" "{current_exe}" >nul & goto relaunch)
fc /b "{new_exe}" "{current_exe}" >nul
if errorlevel 1 (del /f /q "{current_exe}" >nul & move /y "{backup}" "{current_exe}" >nul & goto relaunch)
set "PYINSTALLER_RESET_ENVIRONMENT=1"
start "" "{current_exe}" --updated-from {LAUNCHER_VERSION} --update-token {token}
goto end
:relaunch
set "PYINSTALLER_RESET_ENVIRONMENT=1"
start "" "{current_exe}"
:end
del "%~f0" >nul 2>&1
"""
    with open(bat_path, "w", encoding="utf-8") as f:
        f.write(bat)
    _start_detached(["cmd", "/c", bat_path])
    _emit(log, "🔄 Reemplazo delegado al script de respaldo")


def apply_update(new_exe_path, version="", log=None):
    """
    Entrega el reemplazo al actualizador y cierra este proceso. El actualizador
    reabre el launcher automáticamente y confirma que la versión nueva arrancó.
    """
    if not getattr(sys, "frozen", False):
        _emit(log, "⚠️ Modo desarrollo: el reemplazo automático solo funciona en el .exe compilado")
        _emit(log, f"   Nuevo launcher en: {new_exe_path}")
        return False

    current_exe = sys.executable
    token = uuid.uuid4().hex
    try:
        os.remove(BOOT_ACK_FILE)
    except OSError:
        pass
    _register_attempt(version)

    updater = _prepare_updater(log)
    started = False
    if updater:
        args = [updater, "--apply",
                "--target", current_exe,
                "--source", new_exe_path,
                "--version", version or "",
                "--from", LAUNCHER_VERSION,
                "--token", token,
                "--wait-pid", str(os.getpid())]
        ppid = _parent_pid_if_bootloader()
        if ppid:
            args += ["--wait-pid", str(ppid)]
        try:
            _start_detached(args)
            started = True
            _emit(log, f"🔄 Actualizador iniciado: v{LAUNCHER_VERSION} → v{version}")
        except OSError as e:
            _emit(log, f"⚠️ No se pudo abrir el actualizador ({e}); usando respaldo")
    if not started:
        _apply_with_bat(new_exe_path, current_exe, version, token, log)

    # Cierre del PROCESO completo (también el hilo de Qt).
    os._exit(0)


# ═════════════════════════════════════════════════════════════════════════
# Compatibilidad con el flujo antiguo (no lo usa la UI actual)
# ═════════════════════════════════════════════════════════════════════════
def run_launcher_update(log=None, progress=None, on_no_update=None):
    needs, version, release = check_launcher_update(log)
    if not needs:
        if on_no_update:
            on_no_update()
        return
    try:
        new_exe = download_new_exe(release, log=log, progress=progress)
        apply_update(new_exe, version, log=log)
    except Exception as e:
        _emit(log, f"❌ No se pudo actualizar el launcher: {e}")
        if on_no_update:
            on_no_update()
