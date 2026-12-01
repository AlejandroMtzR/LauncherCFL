# -*- coding: utf-8 -*-
"""
mods_manager.py — Lista REAL de mods instalados y activar/desactivar.

Convención estándar (CurseForge, Prism, MultiMC): un mod desactivado es el
mismo .jar renombrado a ``.jar.disabled``. Forge ignora esos archivos, así que
no hay que mover nada fuera de la carpeta ni descargar otra vez al reactivar.

Puntos clave:
  * Los metadatos (nombre visible, versión, dependencias, logo) se leen de
    META-INF/mods.toml dentro de cada .jar y se cachean por
    (nombre base, tamaño, fecha). Renombrar a .disabled no invalida la caché.
  * La elección del usuario se guarda en disabled_mods.json para volver a
    aplicarla después de instalar, actualizar o reparar el modpack (el overlay
    trae el .jar "activo" y sin esto el mod volvería a activarse solo).
  * Sin Qt: este módulo es lógica pura y se prueba con unittest.
"""
import json
import os
import re
import threading
import zipfile

try:                       # Python 3.11+
    import tomllib
except Exception:          # pragma: no cover - entorno sin tomllib
    tomllib = None

from core.paths import APP_DIR, get_minecraft_dir

DISABLED_SUFFIX = ".disabled"
CACHE_FILE = os.path.join(APP_DIR, "mods_meta_cache.json")
REGISTRY_FILE = os.path.join(APP_DIR, "disabled_mods.json")
CACHE_VERSION = 2

# Dependencias que nunca son "otro mod" del pack.
_PLATFORM_IDS = {"forge", "minecraft", "neoforge", "java", "fml", "javafml",
                 "lowcodefml", "fabricloader", "fabric", "fabric-api-base"}

_lock = threading.RLock()


class ModToggleError(Exception):
    """Error pensado para mostrarse tal cual al usuario."""


# =========================================================================
# RUTAS
# =========================================================================
def mods_dir(mc_dir=None):
    return os.path.join(mc_dir or get_minecraft_dir(), "mods")


def base_name(filename):
    """'create.jar.disabled' -> 'create.jar'."""
    if filename.lower().endswith(DISABLED_SUFFIX):
        return filename[: -len(DISABLED_SUFFIX)]
    return filename


def is_mod_file(filename):
    low = filename.lower()
    return low.endswith(".jar") or low.endswith(".jar" + DISABLED_SUFFIX)


def is_disabled_file(filename):
    return filename.lower().endswith(".jar" + DISABLED_SUFFIX)


def dir_signature(path):
    """Firma barata para saber si la carpeta cambió (alta/baja/renombre)."""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


# =========================================================================
# METADATOS DEL .JAR
# =========================================================================
def _read_member(z, name):
    try:
        return z.read(name)
    except KeyError:
        return None


def _decode(raw):
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def _manifest_version(z):
    raw = _read_member(z, "META-INF/MANIFEST.MF")
    if not raw:
        return ""
    m = re.search(r"^Implementation-Version:\s*(.+)$", _decode(raw), re.M)
    return m.group(1).strip() if m else ""


def _toml_fallback(text):
    """Lectura mínima cuando mods.toml no es TOML válido (pasa en varios mods)."""
    def grab(key):
        m = re.search(r'^\s*%s\s*=\s*["\']([^"\']*)["\']' % key, text, re.M)
        return m.group(1).strip() if m else ""

    mods = []
    mod_id = grab("modId")
    if mod_id:
        mods.append({
            "modId": mod_id,
            "displayName": grab("displayName"),
            "version": grab("version"),
            "logoFile": grab("logoFile"),
        })
    return {"mods": mods, "dependencies": {}}


def _parse_mods_toml(text):
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except Exception:
            pass
    return _toml_fallback(text)


def _required(dep):
    if not isinstance(dep, dict):
        return False
    if "mandatory" in dep:
        return bool(dep.get("mandatory"))
    return str(dep.get("type", "")).lower() == "required"


def _clean_text(value, limit=240):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[: limit - 1] + "…" if len(text) > limit else text


def read_jar_metadata(path):
    """
    Devuelve dict con: ids, name, version, description, deps, logo.
    Nunca lanza: un .jar raro solo pierde los metadatos (se usa el nombre).
    """
    meta = {"ids": [], "name": "", "version": "", "description": "",
            "deps": [], "logo": ""}
    try:
        with zipfile.ZipFile(path) as z:
            raw = (_read_member(z, "META-INF/mods.toml")
                   or _read_member(z, "META-INF/neoforge.mods.toml"))
            if raw:
                data = _parse_mods_toml(_decode(raw))
                entries = data.get("mods") or []
                if isinstance(entries, dict):
                    entries = [entries]
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    mod_id = str(entry.get("modId", "")).strip()
                    if mod_id and mod_id not in meta["ids"]:
                        meta["ids"].append(mod_id)
                first = next((e for e in entries if isinstance(e, dict)), {})
                meta["name"] = _clean_text(first.get("displayName", ""), 80)
                version = str(first.get("version", "")).strip()
                if "${" in version:
                    version = _manifest_version(z)
                meta["version"] = _clean_text(version, 40)
                meta["description"] = _clean_text(first.get("description", ""))
                meta["logo"] = str(first.get("logoFile", "") or data.get("logoFile", "") or "")
                deps = data.get("dependencies") or {}
                if isinstance(deps, dict):
                    for _owner, items in deps.items():
                        if isinstance(items, dict):
                            items = [items]
                        for dep in items or []:
                            dep_id = str((dep or {}).get("modId", "")).strip()
                            if (dep_id and _required(dep)
                                    and dep_id.lower() not in _PLATFORM_IDS
                                    and dep_id not in meta["ids"]
                                    and dep_id not in meta["deps"]):
                                meta["deps"].append(dep_id)
            else:
                raw = _read_member(z, "fabric.mod.json")
                if raw:
                    data = json.loads(_decode(raw))
                    mod_id = str(data.get("id", "")).strip()
                    if mod_id:
                        meta["ids"].append(mod_id)
                    meta["name"] = _clean_text(data.get("name", ""), 80)
                    meta["version"] = _clean_text(data.get("version", ""), 40)
                    meta["description"] = _clean_text(data.get("description", ""))
                    icon = data.get("icon", "")
                    meta["logo"] = icon if isinstance(icon, str) else ""
                    for dep_id in (data.get("depends") or {}):
                        if dep_id.lower() not in _PLATFORM_IDS:
                            meta["deps"].append(dep_id)
    except Exception:
        pass
    return meta


def read_logo_bytes(path, logo_name):
    """Bytes del logo declarado en mods.toml (o None)."""
    if not logo_name:
        return None
    logo_name = logo_name.lstrip("/").replace("\\", "/")
    try:
        with zipfile.ZipFile(path) as z:
            data = _read_member(z, logo_name)
            if data is None:
                # Algunos mods ponen solo el nombre y el archivo vive en una subcarpeta.
                low = logo_name.lower()
                for name in z.namelist():
                    if name.lower().endswith("/" + low):
                        data = z.read(name)
                        break
            if data and len(data) <= 4 * 1024 * 1024:
                return data
    except Exception:
        pass
    return None


# =========================================================================
# CACHÉ
# =========================================================================
def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def _save_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _cache_key(entry_name, st):
    return "%s|%d|%d" % (base_name(entry_name).lower(), st.st_size, st.st_mtime_ns)


def pretty_name(filename):
    """'jei-1.20.1-forge-15.2.0.27.jar' -> 'jei' (para mods sin metadatos)."""
    stem = base_name(filename)
    stem = re.sub(r"\.jar$", "", stem, flags=re.I)
    stem = re.split(r"[-_+ ](?=(?:mc|forge|neoforge|fabric)?\d)", stem, maxsplit=1)[0]
    stem = stem.replace("_", " ").replace("-", " ").strip()
    return stem[:1].upper() + stem[1:] if stem else filename


# =========================================================================
# ESCANEO
# =========================================================================
def scan_mods(mc_dir=None, use_cache=True):
    """
    Lista de dicts ordenada por nombre:
      file, base, enabled, size, ids, name, version, description, deps, logo,
      path, key (identificador estable para caché de íconos).
    """
    folder = mods_dir(mc_dir)
    if not os.path.isdir(folder):
        return []
    with _lock:
        cache = _load_json(CACHE_FILE, {}) if use_cache else {}
        if cache.get("_v") != CACHE_VERSION:
            cache = {"_v": CACHE_VERSION}
        fresh = {"_v": CACHE_VERSION}
        mods = []
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return []
        for entry in entries:
            if not is_mod_file(entry.name):
                continue
            try:
                if not entry.is_file():
                    continue
                st = entry.stat()
            except OSError:
                continue
            key = _cache_key(entry.name, st)
            meta = cache.get(key)
            if not isinstance(meta, dict):
                meta = read_jar_metadata(entry.path)
            fresh[key] = meta
            mods.append({
                "file": entry.name,
                "base": base_name(entry.name),
                "enabled": not is_disabled_file(entry.name),
                "size": st.st_size,
                "ids": list(meta.get("ids") or []),
                "name": meta.get("name") or pretty_name(entry.name),
                "version": meta.get("version") or "",
                "description": meta.get("description") or "",
                "deps": list(meta.get("deps") or []),
                "logo": meta.get("logo") or "",
                "path": entry.path,
                "key": key,
            })
        if fresh != cache:
            _save_json(CACHE_FILE, fresh)
    mods.sort(key=lambda m: (m["name"].lower(), m["file"].lower()))
    return mods


# =========================================================================
# REGISTRO DE DESACTIVADOS (persiste entre actualizaciones)
# =========================================================================
def _registry_key(folder):
    return os.path.normcase(os.path.abspath(folder))


def _load_registry():
    data = _load_json(REGISTRY_FILE, {})
    data.setdefault("dirs", {})
    return data


def disabled_registry(mc_dir=None):
    entry = _load_registry()["dirs"].get(_registry_key(mods_dir(mc_dir)), {})
    return {
        "ids": set(entry.get("ids") or []),
        "files": {f.lower() for f in entry.get("files") or []},
    }


def _update_registry(folder, add_ids=(), add_files=(), remove_ids=(), remove_files=()):
    with _lock:
        data = _load_registry()
        key = _registry_key(folder)
        entry = data["dirs"].get(key, {})
        ids = set(entry.get("ids") or [])
        files = {f.lower() for f in entry.get("files") or []}
        ids |= set(add_ids)
        files |= {f.lower() for f in add_files}
        ids -= set(remove_ids)
        files -= {f.lower() for f in remove_files}
        if ids or files:
            data["dirs"][key] = {"ids": sorted(ids), "files": sorted(files)}
        else:
            data["dirs"].pop(key, None)
        _save_json(REGISTRY_FILE, data)


# =========================================================================
# ACTIVAR / DESACTIVAR
# =========================================================================
def _friendly_os_error(exc, action):
    winerror = getattr(exc, "winerror", None)
    if isinstance(exc, PermissionError) or winerror in (5, 32, 33):
        return ModToggleError(
            "No se pudo %s el mod porque el archivo está en uso.\n"
            "Cierra Minecraft (y el antivirus si lo está analizando) e inténtalo de nuevo."
            % action
        )
    return ModToggleError("No se pudo %s el mod: %s" % (action, exc))


def set_enabled(filename, enabled, mc_dir=None, ids=None):
    """
    Activa/desactiva un mod renombrando el archivo. Devuelve el nombre nuevo.
    Lanza ModToggleError con un mensaje listo para mostrar.
    """
    folder = mods_dir(mc_dir)
    src = os.path.join(folder, filename)
    base = base_name(filename)
    target_name = base if enabled else base + DISABLED_SUFFIX
    if filename == target_name:
        return filename
    dst = os.path.join(folder, target_name)
    action = "activar" if enabled else "desactivar"
    if not os.path.isfile(src):
        raise ModToggleError(
            "El archivo %s ya no existe. Actualiza la lista de mods." % filename)
    with _lock:
        if os.path.exists(dst):
            if enabled:
                raise ModToggleError(
                    "Ya hay una copia activa de %s en la carpeta mods.\n"
                    "Actualiza la lista; si sigue repetido, usa Ajustes → Reparar." % base)
            # Copia .disabled vieja de una versión anterior del mismo archivo.
            try:
                os.remove(dst)
            except OSError as exc:
                raise _friendly_os_error(exc, action)
        try:
            os.rename(src, dst)
        except OSError as exc:
            raise _friendly_os_error(exc, action)
    ids = list(ids or [])
    if enabled:
        _update_registry(folder, remove_ids=ids, remove_files=[base])
    else:
        _update_registry(folder, add_ids=ids, add_files=[base])
    return target_name


def set_many(changes, mc_dir=None):
    """
    changes: lista de (filename, enabled, ids). Aplica todo lo posible y
    devuelve (renombrados {viejo: nuevo}, errores [str]).
    """
    renamed, errors = {}, []
    for filename, enabled, ids in changes:
        try:
            renamed[filename] = set_enabled(filename, enabled, mc_dir=mc_dir, ids=ids)
        except ModToggleError as exc:
            errors.append(str(exc))
    return renamed, errors


# =========================================================================
# DEPENDENCIAS
# =========================================================================
def _providers(mods):
    out = {}
    for m in mods:
        for mod_id in m["ids"]:
            out.setdefault(mod_id, []).append(m)
    return out


def dependents(mods, target):
    """Mods ACTIVOS que necesitan obligatoriamente algún id de ``target``."""
    target_ids = set(target["ids"])
    if not target_ids:
        return []
    providers = _providers(m for m in mods if m["enabled"] and m is not target)
    out = []
    for m in mods:
        if not m["enabled"] or m is target:
            continue
        for dep in m["deps"]:
            # Si otro mod activo también lo provee, desactivar este no rompe nada.
            if dep in target_ids and not providers.get(dep):
                out.append(m)
                break
    return out


def missing_requirements(mods, target):
    """Mods DESACTIVADOS que ``target`` necesita para funcionar."""
    enabled_ids = {i for m in mods if m["enabled"] for i in m["ids"]}
    providers = _providers(m for m in mods if not m["enabled"])
    out = []
    for dep in target["deps"]:
        if dep in enabled_ids:
            continue
        for m in providers.get(dep, []):
            if m is not target and m not in out:
                out.append(m)
                break
    return out


# =========================================================================
# MANTENER LA ELECCIÓN DEL USUARIO TRAS INSTALAR / ACTUALIZAR / REPARAR
# =========================================================================
def reapply_disabled(mc_dir=None, log=None):
    """
    Vuelve a desactivar los mods que el usuario había desactivado, aunque la
    actualización haya traído el .jar de nuevo (o con otro nombre de archivo
    pero el mismo modId). Devuelve cuántos archivos se renombraron.
    """
    folder = mods_dir(mc_dir)
    reg = disabled_registry(mc_dir)
    if not (reg["ids"] or reg["files"]) or not os.path.isdir(folder):
        return 0
    changed = 0
    for mod in scan_mods(mc_dir):
        if not mod["enabled"]:
            continue
        hit = mod["base"].lower() in reg["files"] or any(i in reg["ids"] for i in mod["ids"])
        if not hit:
            continue
        try:
            set_enabled(mod["file"], False, mc_dir=mc_dir, ids=mod["ids"])
            changed += 1
        except ModToggleError as exc:
            if log:
                log("⚠️ " + str(exc).splitlines()[0])
    if changed and log:
        log(f"🔕 {changed} mod(s) que desactivaste siguen desactivados")
    return changed


def forget_disabled(mc_dir=None):
    """Olvida las elecciones (p. ej. al activar todos)."""
    with _lock:
        data = _load_registry()
        data["dirs"].pop(_registry_key(mods_dir(mc_dir)), None)
        _save_json(REGISTRY_FILE, data)
