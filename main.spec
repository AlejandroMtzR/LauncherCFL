# -*- mode: python ; coding: utf-8 -*-
#
# CFL-Launcher-real.exe (launcher completo, --onefile).
# Lo compila tools/build_release.ps1, que ANTES compila el actualizador C#
# (build/updater/CFL-Updater.exe) para meterlo dentro del bundle.
import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

UPDATER = os.path.join('build', 'updater', 'CFL-Updater.exe')
if not os.path.isfile(UPDATER):
    raise SystemExit(
        "Falta build/updater/CFL-Updater.exe. Usa tools\\build_release.ps1 "
        "(compila primero el actualizador C#).")

# --- DATAS ---
# Empaqueta assets/ manteniendo la ruta relativa "assets/..." que usa
# resource_path(). Los banners son JPG (antes PNG de 4.5 MB cada uno).
datas = [('assets', 'assets')]
# qtawesome trae sus propias fuentes .ttf/.otf con los glifos de los iconos.
datas += collect_data_files('qtawesome')
# Actualizador: el launcher lo usa para reemplazarse y verificar el reinicio.
datas += [(UPDATER, 'updater')]

# --- HIDDEN IMPORTS ---
# gdown y minecraft_launcher_lib se importan dentro de funciones.
hiddenimports = []
hiddenimports += collect_submodules('gdown')
hiddenimports += collect_submodules('minecraft_launcher_lib')
hiddenimports += ['qtawesome', 'qtawesome.iconic_font', 'qtawesome.animation']

# --- EXCLUDES ---
# El launcher solo usa QtCore / QtGui / QtWidgets. qtpy intenta importar
# QtOpenGL y similares de forma OPCIONAL (try/except), así que quitarlos es
# seguro. Cada MB menos es arranque más rápido: --onefile descomprime TODO en
# %TEMP% en cada apertura.
excludes = [
    'tkinter', 'lib2to3', 'setuptools', 'pkg_resources', '_distutils_hack', 'distutils',
    'PySide6.QtOpenGL', 'PySide6.QtOpenGLWidgets', 'PySide6.QtDataVisualization',
    'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuickWidgets', 'PySide6.QtPdf',
    'PySide6.QtPdfWidgets', 'PySide6.QtNetwork', 'PySide6.QtSvg', 'PySide6.QtSvgWidgets',
    'PySide6.QtWebEngineCore', 'PySide6.QtWebEngineWidgets', 'PySide6.QtMultimedia',
    'PySide6.QtCharts', 'PySide6.Qt3DCore', 'PySide6.QtSql', 'PySide6.QtTest',
    'PySide6.QtXml', 'PySide6.QtDBus', 'PySide6.QtBluetooth', 'PySide6.QtPositioning',
]

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# DLL/plugins de Qt que no se usan (OpenGL por software = 20 MB, QML, PDF...).
_DROP = (
    'opengl32sw', 'qt6quick', 'qt6qml', 'qt6pdf', 'qt6opengl', 'qt6datavisualization',
    'qt6virtualkeyboard', 'qt6network', 'qt6svg', 'qpdf', 'qsvg', 'qtiff', 'qicns',
    'qtga', 'qwbmp', 'qnetworklistmanager', 'qschannelbackend', 'qcertonlybackend',
    'qopensslbackend', 'qtuiotouchplugin', 'qdirect2d', 'qminimal',
)


def _keep(entry):
    dest = entry[0].replace('\\', '/').lower()
    name = dest.rsplit('/', 1)[-1]
    if '/translations/' in dest or dest.endswith('.qm'):
        return False
    return not any(name.startswith(d) for d in _DROP)


a.binaries = [b for b in a.binaries if _keep(b)]
a.datas = [d for d in a.datas if _keep(d)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='CFL-Launcher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX apagado: comprime/corrompe las DLL de Qt y hace que varios
    # antivirus pongan el .exe en cuarentena a medio extraer.
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/logo.ico'],
)
