# -*- coding: utf-8 -*-
"""
Pestaña "Mis mods": lista REAL de la carpeta mods con un interruptor por mod.

Rendimiento: modelo/vista con un delegate que PINTA cada fila (no hay un
widget por mod), así que 300+ mods se desplazan fluidos. La lectura de los
.jar (nombre, versión, logo, dependencias) va en un hilo y se cachea.
"""
import hashlib
import os

from PySide6.QtCore import (
    Qt, QAbstractListModel, QModelIndex, QSortFilterProxyModel, QThread,
    Signal, QTimer, QRect, QRectF, QSize, QEvent, QElapsedTimer, QUrl,
    QFileSystemWatcher,
)
from PySide6.QtGui import (
    QColor, QFont, QPainter, QPainterPath, QPen, QPixmap, QImage,
    QDesktopServices, QFontMetrics,
)
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QListView, QStyledItemDelegate, QStyle, QAbstractItemView, QMessageBox,
    QStackedWidget, QButtonGroup, QFrame,
)

from . import theme as T
from core import mods_manager
from core.paths import APP_DIR

ROLE_MOD = Qt.UserRole + 1
ICON_DIR = os.path.join(APP_DIR, "mod_icons")
ICON_PX = 80          # se guarda a 2x para pantallas HiDPI


def _blend(hex_color, alpha):
    c = QColor(hex_color)
    c.setAlphaF(alpha)
    return c


# ═════════════════════════════════════════════════════════════════════════
# HILO: escaneo + íconos
# ═════════════════════════════════════════════════════════════════════════
class ModScanWorker(QThread):
    mods_ready = Signal(int, object)     # token, lista de mods
    icons_ready = Signal(int, object)    # token, {key: QImage}

    def __init__(self, token, parent=None):
        super().__init__(parent)
        self._token = token

    def run(self):
        try:
            mods = mods_manager.scan_mods()
        except Exception:
            mods = []
        for m in mods:
            m["_search"] = " ".join([m["name"], m["file"], " ".join(m["ids"])]).lower()
        self.mods_ready.emit(self._token, mods)

        icons = {}
        try:
            os.makedirs(ICON_DIR, exist_ok=True)
        except OSError:
            pass
        for m in mods:
            if self.isInterruptionRequested():
                return
            if not m.get("logo"):
                continue
            name = hashlib.sha1(m["key"].encode("utf-8")).hexdigest()[:24]
            png = os.path.join(ICON_DIR, name + ".png")
            none = os.path.join(ICON_DIR, name + ".none")
            img = QImage()
            if os.path.exists(png):
                img.load(png)
            elif not os.path.exists(none):
                data = mods_manager.read_logo_bytes(m["path"], m["logo"])
                src = QImage.fromData(data) if data else QImage()
                if not src.isNull():
                    img = src.scaled(ICON_PX, ICON_PX, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    img.save(png, "PNG")
                else:
                    try:
                        open(none, "w").close()   # no volver a buscarlo
                    except OSError:
                        pass
            if not img.isNull():
                icons[m["key"]] = img
        self.icons_ready.emit(self._token, icons)


# ═════════════════════════════════════════════════════════════════════════
# MODELO + FILTRO
# ═════════════════════════════════════════════════════════════════════════
class ModListModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._mods = []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._mods)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or index.row() >= len(self._mods):
            return None
        m = self._mods[index.row()]
        if role == ROLE_MOD:
            return m
        if role == Qt.DisplayRole:
            return m["name"]
        if role == Qt.ToolTipRole:
            return self._tooltip(m)
        return None

    @staticmethod
    def _tooltip(m):
        size = m["size"] / 1048576
        lines = [f"<b>{m['name']}</b>" + (f" &nbsp;v{m['version']}" if m["version"] else "")]
        lines.append(f"<span style='color:{T.MUTED}'>{m['file']} · {size:.1f} MB</span>")
        if m["description"]:
            lines.append(m["description"])
        if m["deps"]:
            lines.append(f"<span style='color:{T.MUTED}'>Necesita: {', '.join(m['deps'][:8])}</span>")
        if not m["enabled"]:
            lines.append(f"<span style='color:{T.WARN}'>Desactivado — Minecraft no lo carga</span>")
        return "<br>".join(lines)

    def set_mods(self, mods):
        self.beginResetModel()
        self._mods = list(mods)
        self.endResetModel()

    def mods(self):
        return self._mods

    def mod_at(self, row):
        return self._mods[row]

    def row_of(self, mod):
        for i, m in enumerate(self._mods):
            if m is mod:
                return i
        return -1

    def update_mod(self, mod, new_file, enabled, folder):
        mod["file"] = new_file
        mod["enabled"] = enabled
        mod["path"] = os.path.join(folder, new_file)
        row = self.row_of(mod)
        if row >= 0:
            idx = self.index(row)
            self.dataChanged.emit(idx, idx)

    def counts(self):
        on = sum(1 for m in self._mods if m["enabled"])
        return len(self._mods), on, len(self._mods) - on


class ModFilterProxy(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._text = ""
        self._state = "all"

    def _refilter(self, setter):
        # Qt 6.10+: begin/endFilterChange; antes, invalidateFilter.
        if hasattr(self, "beginFilterChange"):
            self.beginFilterChange()
            setter()
            self.endFilterChange()
        else:
            setter()
            self.invalidateFilter()

    def set_text(self, text):
        text = (text or "").strip().lower()
        if text != self._text:
            self._refilter(lambda: setattr(self, "_text", text))

    def set_state(self, state):
        if state != self._state:
            self._refilter(lambda: setattr(self, "_state", state))

    def refresh(self):
        self._refilter(lambda: None)

    def filterAcceptsRow(self, row, parent):
        m = self.sourceModel().mod_at(row)
        if self._state == "on" and not m["enabled"]:
            return False
        if self._state == "off" and m["enabled"]:
            return False
        if self._text:
            return all(word in m.get("_search", "") for word in self._text.split())
        return True


# ═════════════════════════════════════════════════════════════════════════
# DELEGATE: pinta la fila y el interruptor
# ═════════════════════════════════════════════════════════════════════════
class ModDelegate(QStyledItemDelegate):
    toggle_clicked = Signal(QModelIndex)

    ROW_H = 64
    TOGGLE_W, TOGGLE_H = 44, 24
    ANIM_MS = 170

    def __init__(self, view):
        super().__init__(view)
        self._view = view
        self._images = {}       # key -> QImage (del hilo)
        self._pixmaps = {}      # key -> QPixmap (convertido una vez, en la UI)
        self._anim = {}         # key -> (inicio_ms, desde, hasta)
        self._locked = False
        self._clock = QElapsedTimer()
        self._clock.start()
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self._tick)
        self._f_name = QFont(T.FONT, 10)
        self._f_name.setWeight(QFont.DemiBold)
        self._f_sub = QFont(T.FONT, 8)
        self._f_pill = QFont(T.FONT, 7)
        self._f_pill.setWeight(QFont.Bold)
        self._f_avatar = QFont(T.FONT, 14)
        self._f_avatar.setWeight(QFont.Black)
        self._fm_name = QFontMetrics(self._f_name)
        self._fm_sub = QFontMetrics(self._f_sub)
        self._fm_pill = QFontMetrics(self._f_pill)

    # ── estado ────────────────────────────────────────────────────
    def set_icons(self, images):
        self._images.update(images)
        self._view.viewport().update()

    def set_locked(self, locked):
        if locked != self._locked:
            self._locked = locked
            self._view.viewport().update()

    def animate(self, key, enabled):
        start = self._knob(key, not enabled)
        self._anim[key] = (self._clock.elapsed(), start, 1.0 if enabled else 0.0)
        if not self._timer.isActive():
            self._timer.start()

    def _tick(self):
        now = self._clock.elapsed()
        done = [k for k, (t0, _a, _b) in self._anim.items() if now - t0 >= self.ANIM_MS]
        for k in done:
            self._anim.pop(k, None)
        if not self._anim:
            self._timer.stop()
        self._view.viewport().update()

    def _knob(self, key, enabled):
        a = self._anim.get(key)
        if not a:
            return 1.0 if enabled else 0.0
        t0, start, end = a
        t = min(1.0, (self._clock.elapsed() - t0) / self.ANIM_MS)
        t = 1 - (1 - t) ** 3                      # ease-out cubic
        return start + (end - start) * t

    # ── geometría ─────────────────────────────────────────────────
    def sizeHint(self, option, index):
        # Ancho mínimo: en modo lista cada fila ocupa todo el ancho visible;
        # devolver el ancho de option.rect provocaba scroll horizontal.
        return QSize(1, self.ROW_H)

    def _card_rect(self, rect):
        return rect.adjusted(2, 3, -8, -3)

    def toggle_rect(self, rect):
        r = self._card_rect(rect)
        return QRect(r.right() - 16 - self.TOGGLE_W, r.center().y() - self.TOGGLE_H // 2 + 1,
                     self.TOGGLE_W, self.TOGGLE_H)

    def _pixmap(self, key):
        pm = self._pixmaps.get(key)
        if pm is None and key in self._images:
            pm = QPixmap.fromImage(self._images.pop(key))
            self._pixmaps[key] = pm
        return pm

    @staticmethod
    def _mod_for(index):
        """El dict del mod SIN pasar por QVariant (data() lo copiaría en cada
        repintado y perdería la identidad del objeto)."""
        model = index.model()
        if isinstance(model, QSortFilterProxyModel):
            index = model.mapToSource(index)
            model = model.sourceModel()
        try:
            return model.mod_at(index.row())
        except (AttributeError, IndexError):
            return None

    # ── pintura ───────────────────────────────────────────────────
    def paint(self, p, option, index):
        m = self._mod_for(index)
        if m is None:
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = self._card_rect(option.rect)
        hover = bool(option.state & QStyle.State_MouseOver)
        enabled = m["enabled"]

        # Tarjeta
        p.setPen(QPen(QColor(255, 255, 255, 30 if hover else 16), 1))
        p.setBrush(_blend(T.CARD_HI, 0.95) if hover else _blend(T.CARD, 0.62))
        p.drawRoundedRect(QRectF(r).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)
        if not enabled:
            # Franja lateral para distinguir los desactivados de un vistazo.
            p.setPen(Qt.NoPen)
            p.setBrush(_blend(T.WARN, 0.55))
            p.drawRoundedRect(QRectF(r.x() + 1, r.y() + 12, 3, r.height() - 24), 1.5, 1.5)

        dim = 1.0 if enabled else 0.42
        # Ícono
        ir = QRect(r.x() + 14, r.y() + (r.height() - 40) // 2, 40, 40)
        p.setOpacity(dim)
        pm = self._pixmap(m["key"])
        path = QPainterPath()
        path.addRoundedRect(QRectF(ir), 9, 9)
        if pm is not None and not pm.isNull():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 10))
            p.drawPath(path)
            p.save()
            p.setClipPath(path)
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            target = QSize(pm.width(), pm.height()).scaled(ir.size(), Qt.KeepAspectRatio)
            dst = QRect(0, 0, target.width(), target.height())
            dst.moveCenter(ir.center())
            p.drawPixmap(dst, pm)
            p.restore()
        else:
            hue = int(hashlib.md5((m["ids"][0] if m["ids"] else m["name"]).encode("utf-8")).hexdigest()[:4], 16) % 360
            base = QColor.fromHsl(hue, 120, 120)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(base.red(), base.green(), base.blue(), 60))
            p.drawPath(path)
            p.setPen(base.lighter(150))
            p.setFont(self._f_avatar)
            p.drawText(ir, Qt.AlignCenter, (m["name"][:1] or "?").upper())

        # Textos
        tr = self.toggle_rect(option.rect)
        tx = ir.right() + 14
        tw = max(40, tr.left() - 18 - tx)
        p.setFont(self._f_name)
        p.setPen(QColor(T.TEXT))
        name = self._fm_name.elidedText(m["name"], Qt.ElideRight, tw)
        p.drawText(QRect(tx, r.y() + 12, tw, 20), Qt.AlignLeft | Qt.AlignVCenter, name)

        sub_x = tx
        if not enabled:
            pill = "DESACTIVADO"
            pw = self._fm_pill.horizontalAdvance(pill) + 12
            pr = QRect(tx, r.y() + 35, pw, 16)
            p.setOpacity(1.0)
            p.setPen(Qt.NoPen)
            p.setBrush(_blend(T.WARN, 0.14))
            p.drawRoundedRect(QRectF(pr), 4, 4)
            p.setPen(QColor(T.WARN))
            p.setFont(self._f_pill)
            p.drawText(pr, Qt.AlignCenter, pill)
            p.setOpacity(dim)
            sub_x = pr.right() + 8
        sub = " · ".join(x for x in (("v" + m["version"]) if m["version"] else "", m["base"]) if x)
        p.setFont(self._f_sub)
        p.setPen(QColor(T.MUTED))
        sub = self._fm_sub.elidedText(sub, Qt.ElideMiddle, max(20, tx + tw - sub_x))
        p.drawText(QRect(sub_x, r.y() + 34, max(20, tx + tw - sub_x), 18), Qt.AlignLeft | Qt.AlignVCenter, sub)

        # Interruptor
        p.setOpacity(0.45 if self._locked else 1.0)
        pos = self._knob(m["key"], enabled)
        off_c, on_c = QColor(255, 255, 255, 34), QColor(T.ACCENT)
        track = QColor(
            int(off_c.red() + (on_c.red() - off_c.red()) * pos),
            int(off_c.green() + (on_c.green() - off_c.green()) * pos),
            int(off_c.blue() + (on_c.blue() - off_c.blue()) * pos),
            int(off_c.alpha() + (on_c.alpha() - off_c.alpha()) * pos),
        )
        p.setPen(Qt.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(tr), tr.height() / 2, tr.height() / 2)
        d = tr.height() - 6
        kx = tr.x() + 3 + (tr.width() - 6 - d) * pos
        p.setBrush(QColor(0, 0, 0, 50))
        p.drawEllipse(QRectF(kx, tr.y() + 4, d, d))          # sombra
        p.setBrush(QColor("#ffffff") if pos > 0.5 else QColor("#c9d1d9"))
        p.drawEllipse(QRectF(kx, tr.y() + 3, d, d))
        p.restore()

    # ── clics en el interruptor ───────────────────────────────────
    def editorEvent(self, event, model, option, index):
        et = event.type()
        if et in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick):
            if event.button() != Qt.LeftButton:
                return False
            hit = self.toggle_rect(option.rect).adjusted(-6, -8, 6, 8)
            if hit.contains(event.position().toPoint()):
                if et == QEvent.MouseButtonRelease:
                    self.toggle_clicked.emit(index)
                return True
        return super().editorEvent(event, model, option, index)


class _ModListView(QListView):
    toggle_current = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.viewport().setAttribute(Qt.WA_Hover, True)
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(18)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setFrameShape(QFrame.NoFrame)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter) and self.currentIndex().isValid():
            self.toggle_current.emit()
            return
        super().keyPressEvent(e)

    def mouseMoveEvent(self, e):
        super().mouseMoveEvent(e)
        idx = self.indexAt(e.position().toPoint())
        delegate = self.itemDelegate()
        over = idx.isValid() and isinstance(delegate, ModDelegate) and \
            delegate.toggle_rect(self.visualRect(idx)).adjusted(-6, -8, 6, 8).contains(e.position().toPoint())
        self.viewport().setCursor(Qt.PointingHandCursor if over else Qt.ArrowCursor)


# ═════════════════════════════════════════════════════════════════════════
# PANEL
# ═════════════════════════════════════════════════════════════════════════
class InstalledModsPanel(QWidget):
    changed = Signal()            # se activó/desactivó algo (contadores de Inicio)
    count_changed = Signal(int)   # total de mods instalados

    def __init__(self, parent=None):
        super().__init__(parent)
        self._token = 0
        self._workers = set()
        self._dirty = True
        self._sig = None
        self._game_running = False
        self._busy = False
        self._watched = ""
        self._build()

        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._on_dir_changed)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(700)
        self._debounce.timeout.connect(self._refresh_if_visible)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(lambda: self._apply_filter())
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self._refresh_notice)

    # ── construcción ──────────────────────────────────────────────
    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        # Fila 1: búsqueda + acciones de carpeta
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._search = QLineEdit()
        self._search.setPlaceholderText("Buscar mod por nombre, id o archivo…")
        self._search.setClearButtonEnabled(True)
        self._search.setFixedHeight(34)
        self._search.setMinimumWidth(220)
        self._search.setStyleSheet(f"""
            QLineEdit {{
                background:{T.rgba(T.CARD, 0.85)}; color:{T.TEXT};
                border:1px solid {T.BORDER_HI}; border-radius:9px;
                padding:0 12px; font-family:'{T.FONT}'; font-size:12px;
                selection-background-color:{T.ACCENT};
            }}
            QLineEdit:focus {{ border-color:{T.rgba(T.ACCENT, 0.6)}; }}
        """)
        self._search.textChanged.connect(lambda _t: self._search_timer.start())
        bar.addWidget(self._search, 1)
        folder_btn = self._tool_btn("Abrir carpeta", "Abrir la carpeta mods en el Explorador")
        folder_btn.clicked.connect(self._open_folder)
        bar.addWidget(folder_btn)
        refresh_btn = self._tool_btn("Actualizar lista", "Volver a leer la carpeta mods")
        refresh_btn.clicked.connect(lambda: self.refresh(force=True))
        bar.addWidget(refresh_btn)
        lay.addLayout(bar)

        # Fila 2: filtros + acción masiva
        chips = QHBoxLayout()
        chips.setSpacing(6)
        self._chips = QButtonGroup(self)
        self._chips.setExclusive(True)
        self._chip_all = self._chip("Todos")
        self._chip_on = self._chip("Activos")
        self._chip_off = self._chip("Desactivados")
        self._chip_all.setChecked(True)
        for i, c in enumerate((self._chip_all, self._chip_on, self._chip_off)):
            self._chips.addButton(c, i)
            chips.addWidget(c)
        self._chips.idClicked.connect(lambda _i: self._apply_filter())
        chips.addStretch()
        self._enable_all_btn = self._tool_btn("Activar todos", "Volver a activar todos los mods desactivados")
        self._enable_all_btn.setFixedHeight(30)
        self._enable_all_btn.clicked.connect(self._enable_all)
        self._enable_all_btn.hide()
        chips.addWidget(self._enable_all_btn)
        lay.addLayout(chips)

        self._notice = QLabel()
        self._notice.setWordWrap(True)
        self._notice.hide()
        lay.addWidget(self._notice)

        self._stack = QStackedWidget()
        self._stack.setStyleSheet("background:transparent;")
        self._model = ModListModel(self)
        self._proxy = ModFilterProxy(self)
        self._proxy.setSourceModel(self._model)
        self._view = _ModListView()
        self._view.setModel(self._proxy)
        self._delegate = ModDelegate(self._view)
        self._view.setItemDelegate(self._delegate)
        self._view.setStyleSheet(f"""
            QListView {{ background:transparent; border:none; outline:none; }}
            QScrollBar:vertical {{ background:transparent; width:10px; margin:2px 0; }}
            QScrollBar::handle:vertical {{ background:{T.rgba(T.MUTED, 0.4)}; border-radius:4px; min-height:30px; }}
            QScrollBar::handle:vertical:hover {{ background:{T.rgba(T.MUTED, 0.6)}; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
            QToolTip {{ background:{T.CARD_HI}; color:{T.TEXT}; border:1px solid {T.BORDER_HI};
                        padding:6px; font-family:'{T.FONT}'; font-size:11px; }}
        """)
        self._delegate.toggle_clicked.connect(self._on_toggle_index)
        self._view.toggle_current.connect(lambda: self._on_toggle_index(self._view.currentIndex()))
        self._stack.addWidget(self._view)

        self._empty = QLabel()
        self._empty.setAlignment(Qt.AlignCenter)
        self._empty.setWordWrap(True)
        self._empty.setStyleSheet(f"color:{T.MUTED}; font-family:'{T.FONT}'; font-size:13px;"
                                  " background:transparent; padding:30px;")
        self._stack.addWidget(self._empty)
        lay.addWidget(self._stack, 1)

        self._footer = QLabel()
        self._footer.setWordWrap(True)
        self._footer.setStyleSheet(f"color:{T.DIM}; font-family:'{T.FONT}'; font-size:10px; background:transparent;")
        lay.addWidget(self._footer)
        self._set_empty("Leyendo mods…")

    def _chip(self, text):
        b = QPushButton(text)
        b.setCheckable(True)
        b.setCursor(Qt.PointingHandCursor)
        b.setFixedHeight(30)
        b.setStyleSheet(f"""
            QPushButton {{
                background:{T.rgba(T.CARD, 0.85)}; color:{T.MUTED};
                border:1px solid {T.BORDER_HI}; border-radius:9px; padding:0 12px;
                font-family:'{T.FONT}'; font-size:11px; font-weight:700;
            }}
            QPushButton:hover {{ color:{T.TEXT}; }}
            QPushButton:checked {{
                color:{T.ACCENT_HI}; background:{T.rgba(T.ACCENT, 0.12)};
                border-color:{T.rgba(T.ACCENT, 0.55)};
            }}
        """)
        return b

    def _tool_btn(self, text, tip):
        b = QPushButton(text)
        b.setToolTip(tip)
        b.setCursor(Qt.PointingHandCursor)
        b.setFixedHeight(34)
        b.setStyleSheet(f"""
            QPushButton {{
                background:{T.rgba(T.CARD_HI, 0.86)}; color:{T.TEXT2};
                border:1px solid {T.BORDER_HI}; border-radius:9px; padding:0 12px;
                font-family:'{T.FONT}'; font-size:12px; font-weight:700;
            }}
            QPushButton:hover {{ color:{T.TEXT}; border-color:{T.rgba(T.ACCENT, 0.45)}; }}
            QPushButton:disabled {{ color:{T.DIM}; }}
        """)
        return b

    # ── visibilidad / refresco ────────────────────────────────────
    def showEvent(self, e):
        super().showEvent(e)
        folder = mods_manager.mods_dir()
        if self._dirty or mods_manager.dir_signature(folder) != self._sig:
            self.refresh()

    def mark_dirty(self):
        self._dirty = True
        if self.isVisible():
            self._debounce.start()

    def _refresh_if_visible(self):
        if self.isVisible():
            self.refresh()
        else:
            self._dirty = True

    def _on_dir_changed(self, _path):
        # Nuestros propios renombres no cuentan (la firma ya se actualizó).
        if mods_manager.dir_signature(mods_manager.mods_dir()) == self._sig:
            return
        self._dirty = True
        self._debounce.start()

    def _watch(self, folder):
        target = folder if os.path.isdir(folder) else os.path.dirname(folder)
        if target == self._watched or not os.path.isdir(target):
            return
        if self._watched:
            self._watcher.removePath(self._watched)
        self._watcher.addPath(target)
        self._watched = target

    def refresh(self, force=False):
        folder = mods_manager.mods_dir()
        self._watch(folder)
        self._dirty = False
        if not os.path.isdir(folder):
            self._sig = None
            self._model.set_mods([])
            self._update_counts()
            self._set_empty("El modpack aún no está instalado.\n"
                            "Instálalo desde Inicio para ver y administrar sus mods aquí.")
            return
        self._sig = mods_manager.dir_signature(folder)
        self._token += 1
        if not self._model.rowCount():
            self._set_empty("Leyendo mods…")
        worker = ModScanWorker(self._token, self)
        worker.mods_ready.connect(self._on_mods_ready)
        worker.icons_ready.connect(self._on_icons_ready)
        worker.finished.connect(lambda w=worker: self._workers.discard(w))
        self._workers.add(worker)
        worker.start()

    def _on_mods_ready(self, token, mods):
        if token != self._token:
            return
        # Conservar la posición de la lista al refrescar.
        bar = self._view.verticalScrollBar()
        pos = bar.value()
        self._model.set_mods(mods)
        bar.setValue(pos)
        self._update_counts()
        self.count_changed.emit(len(mods))
        self._apply_filter()

    def _on_icons_ready(self, token, icons):
        if token == self._token:
            self._delegate.set_icons(icons)

    # ── filtro / contadores / avisos ──────────────────────────────
    def _apply_filter(self):
        state = {0: "all", 1: "on", 2: "off"}.get(self._chips.checkedId(), "all")
        self._proxy.set_state(state)
        self._proxy.set_text(self._search.text())
        if not self._model.rowCount():
            return
        if self._proxy.rowCount() == 0:
            msg = ("No tienes mods desactivados." if state == "off" and not self._search.text()
                   else "Ningún mod coincide con la búsqueda.")
            self._set_empty(msg)
        else:
            self._stack.setCurrentWidget(self._view)

    def _set_empty(self, text):
        self._empty.setText(text)
        self._stack.setCurrentWidget(self._empty)

    def _update_counts(self):
        total, on, off = self._model.counts()
        self._chip_all.setText(f"Todos  {total}")
        self._chip_on.setText(f"Activos  {on}")
        self._chip_off.setText(f"Desactivados  {off}")
        self._enable_all_btn.setVisible(off > 0)
        self._footer.setText(
            "Los cambios se aplican al abrir Minecraft · Tus mods desactivados "
            "se mantienen aunque se actualice el modpack."
            if total else "")

    def _lock_reason(self):
        if self._game_running:
            return "Minecraft está abierto: ciérralo para activar o desactivar mods."
        if self._busy:
            return "Espera a que termine la instalación o actualización en curso."
        return ""

    def _refresh_notice(self, text="", color=None):
        reason = self._lock_reason()
        if reason:
            text, color = reason, T.WARN
        if not text:
            self._notice.hide()
            return
        color = color or T.INFO
        self._notice.setText(text)
        self._notice.setStyleSheet(
            f"color:{color}; background:{T.rgba(color, 0.08)}; border:1px solid {T.rgba(color, 0.25)};"
            f" border-radius:8px; padding:8px 12px; font-family:'{T.FONT}'; font-size:11px;")
        self._notice.show()

    def _flash(self, text, color, ms=4000):
        self._refresh_notice(text, color)
        self._notice_timer.start(ms)

    def set_game_running(self, running):
        if running != self._game_running:
            self._game_running = running
            self._apply_lock()

    def set_busy(self, busy):
        if busy != self._busy:
            self._busy = busy
            self._apply_lock()
            if not busy:
                self.mark_dirty()   # la instalación pudo cambiar la carpeta

    def _apply_lock(self):
        locked = bool(self._lock_reason())
        self._delegate.set_locked(locked)
        self._enable_all_btn.setEnabled(not locked)
        self._refresh_notice()

    # ── acciones ──────────────────────────────────────────────────
    def _open_folder(self):
        folder = mods_manager.mods_dir()
        if not os.path.isdir(folder):
            folder = os.path.dirname(folder)
        if os.path.isdir(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _check_unlocked(self):
        if not self._game_running:
            try:
                from core import game_launcher
                if game_launcher.is_tracked_game_running():
                    self._game_running = True
                    self._apply_lock()
            except Exception:
                pass
        reason = self._lock_reason()
        if reason:
            self._flash(reason, T.WARN)
            return False
        return True

    @staticmethod
    def _names(mods, limit=10):
        names = [f"• {m['name']}" for m in mods[:limit]]
        if len(mods) > limit:
            names.append(f"• … y {len(mods) - limit} más")
        return "\n".join(names)

    def _closure(self, mod, enable):
        mods = self._model.mods()
        fn = mods_manager.missing_requirements if enable else mods_manager.dependents
        out, queue, seen = [], [mod], {id(mod)}
        while queue:
            for m in fn(mods, queue.pop()):
                if id(m) not in seen:
                    seen.add(id(m))
                    out.append(m)
                    queue.append(m)
        return out

    def _ask(self, title, text, all_label, only_label):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setText(text)
        b_all = box.addButton(all_label, QMessageBox.ButtonRole.AcceptRole)
        b_only = box.addButton(only_label, QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("Cancelar", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(b_all)
        box.exec()
        clicked = box.clickedButton()
        return "all" if clicked is b_all else "only" if clicked is b_only else None

    def _on_toggle_index(self, proxy_index):
        if not proxy_index.isValid() or not self._check_unlocked():
            return
        mod = self._model.mod_at(self._proxy.mapToSource(proxy_index).row())
        enable = not mod["enabled"]
        extra = self._closure(mod, enable)
        changes = [mod]
        if extra and not enable:
            choice = self._ask(
                "Otros mods dependen de este",
                f"Si desactivas «{mod['name']}», estos mods dejarán de funcionar "
                f"y Minecraft podría no abrir:\n\n{self._names(extra)}\n\n"
                "¿Desactivarlos también?",
                f"Desactivar los {len(extra) + 1}", f"Solo «{mod['name'][:24]}»")
            if choice is None:
                return
            if choice == "all":
                changes += extra
        elif extra and enable:
            choice = self._ask(
                "Este mod necesita otros",
                f"«{mod['name']}» necesita estos mods que están desactivados:\n\n"
                f"{self._names(extra)}\n\n¿Activarlos también?",
                f"Activar los {len(extra) + 1}", f"Solo «{mod['name'][:24]}»")
            if choice is None:
                return
            if choice == "all":
                changes += extra
        self._apply([(m, enable) for m in changes])

    def _enable_all(self):
        if not self._check_unlocked():
            return
        disabled = [m for m in self._model.mods() if not m["enabled"]]
        if not disabled:
            return
        ans = QMessageBox.question(
            self, "Activar todos los mods",
            f"¿Volver a activar los {len(disabled)} mods desactivados?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._apply([(m, True) for m in disabled])
        if not any(not m["enabled"] for m in self._model.mods()):
            mods_manager.forget_disabled()

    def _apply(self, changes):
        folder = mods_manager.mods_dir()
        pairs = [(m["file"], enabled, m["ids"]) for m, enabled in changes if m["enabled"] != enabled]
        by_file = {m["file"]: (m, enabled) for m, enabled in changes}
        renamed, errors = mods_manager.set_many(pairs)
        for old, new in renamed.items():
            m, enabled = by_file[old]
            self._model.update_mod(m, new, enabled, folder)
            self._delegate.animate(m["key"], enabled)
        self._sig = mods_manager.dir_signature(folder)
        self._update_counts()
        if self._proxy._state != "all":
            QTimer.singleShot(ModDelegate.ANIM_MS + 60, self._apply_filter)
        if renamed:
            n_on = sum(1 for o in renamed if by_file[o][1])
            n_off = len(renamed) - n_on
            parts = []
            if n_on:
                parts.append(f"{n_on} activado{'s' if n_on != 1 else ''}")
            if n_off:
                parts.append(f"{n_off} desactivado{'s' if n_off != 1 else ''}")
            self._flash("✓ " + " y ".join(parts) + ". Se aplicará al abrir Minecraft.", T.OK)
            self.changed.emit()
        if errors:
            unique = list(dict.fromkeys(errors))
            QMessageBox.warning(self, "No se pudieron aplicar todos los cambios",
                                "\n\n".join(unique[:4]))
            self.refresh(force=True)
