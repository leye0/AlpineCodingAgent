"""Stockage de session en streaming strict — le fichier n'est JAMAIS charge en memoire.

Format .jsonl (append-only), une ligne = un objet JSON :
  {"_meta":1,"version":2,"id":...,"name":...,"created_at":...,"updated_at":...,"model":...}
  {"_meta_update":1,"updated_at":...,"model":...}          (maj de meta, ajoutee en fin de fichier)
  {"role":...,"content":...,"tool_calls":...}              (un message par ligne)

- Lecture  : iter_messages() genere un message a la fois (ligne par ligne).
- Ecriture : append_message() ajoute UNE ligne (+flush/fsync), jamais de reecriture complete.
- Meta/list/count : streaming ligne par ligne ; seuls les lignes _meta sont parsees.
- Ancien format .json (un seul objet) : converti en .jsonl en streaming (par blocs
  de _CHUNK octets, un seul message en memoire a la fois) a la premiere lecture.
"""
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CURRENT_FILE = ".current"
EXT = ".jsonl"
LEGACY_EXT = ".json"
_CHUNK = 8192


def _now():
    return datetime.now(timezone.utc).isoformat()


def validate_name(name):
    """Nettoie et valide un nom de session, leve ValueError si invalide."""
    if not isinstance(name, str):
        raise ValueError("Nom de session invalide.")
    cleaned = name.strip()
    if cleaned.lower().endswith(EXT):
        cleaned = cleaned[: -len(EXT)]
    elif cleaned.lower().endswith(LEGACY_EXT):
        cleaned = cleaned[: -len(LEGACY_EXT)]
    if (
        not cleaned
        or cleaned in (".", "..")
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not _NAME_RE.match(cleaned)
    ):
        raise ValueError(
            "Nom de session invalide : lettres, chiffres, '.', '_' ou '-' "
            "(64 caracteres max, sans espace ni separateur de chemin)."
        )
    return cleaned


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def _scalar(prefix, key):
    m = re.search(r'"%s"\s*:\s*"([^"]*)"' % re.escape(key), prefix)
    return m.group(1) if m else ""


def _iter_legacy_events(path):
    """Parse un ancien .json EN STREAMING (blocs de _CHUNK).

    Yield ("prefix", texte_avant_messages) puis ("message", dict) message par message.
    Un seul message en memoire a la fois ; les chaines JSON (accolades/echappements) sont gerees.
    """
    target = '"messages"'
    matched = 0
    stage = "seek_key"  # seek_key -> seek_bracket -> in_array <-> in_object -> done
    prefix_parts = []
    buf = None
    depth = 0
    in_str = False
    esc = False
    with open(path, encoding="utf-8") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            for ch in chunk:
                if stage == "seek_key":
                    prefix_parts.append(ch)
                    if ch == target[matched]:
                        matched += 1
                        if matched == len(target):
                            stage = "seek_bracket"
                    elif ch == '"':
                        matched = 1
                    else:
                        matched = 0
                elif stage == "seek_bracket":
                    prefix_parts.append(ch)
                    if ch == "[":
                        stage = "in_array"
                        yield ("prefix", "".join(prefix_parts))
                        prefix_parts = []
                    elif ch not in " \t\r\n:":
                        # faux positif ("messages" dans une valeur) : on reprend la recherche
                        stage = "seek_key"
                        matched = 1 if ch == '"' else 0
                elif stage == "in_array":
                    if ch == "{":
                        buf = ["{"]
                        depth = 1
                        in_str = False
                        esc = False
                        stage = "in_object"
                    elif ch == "]":
                        stage = "done"
                elif stage == "in_object":
                    buf.append(ch)
                    if in_str:
                        if esc:
                            esc = False
                        elif ch == "\\":
                            esc = True
                        elif ch == '"':
                            in_str = False
                    else:
                        if ch == '"':
                            in_str = True
                        elif ch in "{[":
                            depth += 1
                        elif ch in "}]":
                            depth -= 1
                            if depth == 0:
                                text = "".join(buf)
                                buf = None
                                yield ("message", json.loads(text))
                                stage = "in_array"
                # stage == "done" : reste du fichier ignore
    if stage in ("seek_key", "seek_bracket"):
        raise ValueError("format inattendu : aucun tableau 'messages'")


class SessionStore:
    def __init__(self, directory):
        self.dir = Path(directory).expanduser()
        self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def _current_path(self):
        return self.dir / _CURRENT_FILE

    def path_for(self, name):
        return self.dir / f"{validate_name(name)}{EXT}"

    def _legacy_path(self, name):
        return self.dir / f"{validate_name(name)}{LEGACY_EXT}"

    def exists(self, name):
        clean = validate_name(name)
        return (self.dir / f"{clean}{EXT}").is_file() or (
            self.dir / f"{clean}{LEGACY_EXT}"
        ).is_file()

    def _auto_name(self):
        base = datetime.now().strftime("session-%Y%m%d-%H%M%S")
        name, n = base, 2
        while self.exists(name):
            name = f"{base}-{n}"
            n += 1
        return name

    # --- conversion streaming des anciens .json ---------------------------------
    def _convert_legacy(self, legacy_path, target_path):
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.dir), prefix=f".{target_path.stem}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as out:
                meta_written = False
                for kind, obj in _iter_legacy_events(legacy_path):
                    if kind == "prefix":
                        now = _now()
                        meta = {
                            "_meta": 1,
                            "version": 2,
                            "id": _scalar(obj, "id") or uuid.uuid4().hex,
                            "name": target_path.stem,
                            "created_at": _scalar(obj, "created_at") or now,
                            "updated_at": _scalar(obj, "updated_at") or now,
                            "model": _scalar(obj, "model"),
                        }
                        out.write(_dump(meta))
                        meta_written = True
                    else:  # un message a la fois
                        out.write(_dump(obj))
                if not meta_written:
                    raise ValueError("format inattendu : aucun tableau 'messages'")
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_name, target_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        try:
            legacy_path.unlink()
        except OSError:
            pass
        return target_path

    def _ensure_jsonl(self, name):
        """Chemin .jsonl de la session ; convertit en streaming si seule une .json legacy existe."""
        clean = validate_name(name)
        jsonl = self.dir / f"{clean}{EXT}"
        if jsonl.is_file():
            return jsonl
        legacy = self.dir / f"{clean}{LEGACY_EXT}"
        if legacy.is_file():
            return self._convert_legacy(legacy, jsonl)
        raise FileNotFoundError(f"Session introuvable : {clean}{EXT}")

    # --- lecture streamée ---------------------------------------------------------
    def _scan_jsonl(self, path):
        """(meta, count) en une passe ligne par ligne ; seuls les lignes _meta sont parsees."""
        meta = None
        count = 0
        with open(path, "rb") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                if raw.startswith(b'{"_meta'):
                    try:
                        obj = json.loads(raw)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if meta is None:
                        meta = {
                            "id": obj.get("id", ""),
                            "name": path.stem,
                            "created_at": obj.get("created_at", ""),
                            "updated_at": obj.get("updated_at", ""),
                            "model": obj.get("model", ""),
                            "version": obj.get("version", 2),
                        }
                    else:
                        for k in ("updated_at", "model"):
                            if obj.get(k):
                                meta[k] = obj[k]
                else:
                    count += 1  # message : compte, jamais parse ici
        return meta, count

    def _summary(self, path):
        if path.suffix == EXT:
            return self._scan_jsonl(path)
        # legacy .json : compte/parse les messages un par un, sans conversion ni tout charger
        meta = None
        count = 0
        for kind, obj in _iter_legacy_events(path):
            if kind == "prefix":
                meta = {
                    "id": _scalar(obj, "id"),
                    "name": path.stem,
                    "created_at": _scalar(obj, "created_at"),
                    "updated_at": _scalar(obj, "updated_at"),
                    "model": _scalar(obj, "model"),
                    "version": 1,
                }
            else:
                count += 1
        return meta, count

    def load_meta(self, name):
        """Meta seule (id/dates/model), lue en streaming. Les messages ne sont pas lus."""
        meta, _ = self._scan_jsonl(self._ensure_jsonl(name))
        if meta is None:
            raise ValueError(f"Session corrompue ({validate_name(name)}{EXT}) : meta absente.")
        return meta

    # charge "meta seule" ; utiliser iter_messages() pour les messages (streaming)
    load = load_meta

    def count_messages(self, name):
        _, count = self._scan_jsonl(self._ensure_jsonl(name))
        return count

    def iter_messages(self, name):
        """Generateur : yield UN message a la fois, lu ligne par ligne depuis le disque."""
        path = self._ensure_jsonl(name)
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith('{"_meta'):
                    continue
                yield json.loads(line)

    def last_messages(self, name, n=2):
        """Les n derniers messages reels, lus depuis la FIN du fichier par blocs.

        Ne charge jamais tout le fichier : on remonte de _CHUNK en _CHUNK depuis
        la fin jusqu'a avoir n lignes de messages (_meta ignorees). Renvoie une
        liste de <= n messages (ordre chronologique). O(taille des derniers msgs).
        """
        if n <= 0:
            return []
        path = self._ensure_jsonl(name)
        chunks = []
        found = 0
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            while pos > 0 and found < n:
                step = min(pos, _CHUNK)
                pos -= step
                fh.seek(pos)
                data = fh.read(step)
                chunks.append(data)
                blob = b"\n".join(reversed(chunks))
                found = sum(1 for ln in blob.split(b"\n")
                            if ln.strip() and not ln.lstrip().startswith(b'{"_meta'))
        if not chunks:
            return []
        blob = b"\n".join(reversed(chunks))
        lines = [ln for ln in blob.split(b"\n") if ln.strip()]
        msgs = []
        for ln in reversed(lines):  # depuis la fin, les plus recents d'abord
            if ln.lstrip().startswith(b'{"_meta'):
                continue
            try:
                msgs.append(json.loads(ln))
            except (ValueError, UnicodeDecodeError):
                continue
            if len(msgs) >= n:
                break
        msgs.reverse()
        return msgs

    def list_sessions(self):
        """Resumes (sans charger les messages), tries par derniere modification decroissante."""
        paths = sorted(self.dir.glob(f"*{EXT}"))
        seen = {p.stem for p in paths}
        paths += [p for p in sorted(self.dir.glob(f"*{LEGACY_EXT}")) if p.stem not in seen]
        out = []
        for path in paths:
            try:
                meta, count = self._summary(path)
            except (OSError, ValueError):
                continue
            if meta is None:
                continue
            out.append(
                {
                    "name": path.stem,
                    "id": meta.get("id", ""),
                    "created_at": meta.get("created_at", ""),
                    "updated_at": meta.get("updated_at", ""),
                    "model": meta.get("model", ""),
                    "count": count,
                }
            )
        out.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
        return out

    # --- ecriture streamée ---------------------------------------------------------
    def _append_objects(self, path, objects, fsync_each=False):
        with open(path, "ab+") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() > 0:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":  # ecriture precedente tronquee : on repart sur une ligne propre
                    fh.write(b"\n")
            fh.seek(0, os.SEEK_END)
            for obj in objects:
                fh.write(_dump(obj))
                if fsync_each:
                    fh.flush()
                    os.fsync(fh.fileno())
            fh.flush()
            os.fsync(fh.fileno())

    def append_message(self, name, message):
        """Ajoute UN message (une ligne) a la fin du fichier. C'est l'ecriture normale."""
        self._append_objects(self._ensure_jsonl(name), [message], fsync_each=True)

    def append_messages(self, name, messages):
        """Ajoute plusieurs messages (iterable consomme un par un), un seul fsync final."""
        self._append_objects(self._ensure_jsonl(name), messages)

    def touch(self, name, model=None):
        """Ajoute une ligne _meta_update (updated_at/model) sans toucher aux messages."""
        upd = {"_meta_update": 1, "updated_at": _now()}
        if model is not None:
            upd["model"] = model
        self._append_objects(self._ensure_jsonl(name), [upd], fsync_each=True)
        return upd

    def create(self, name=None, model="", messages=None):
        """Cree une session .jsonl (meta + messages eventuels, ecrits un par un)."""
        clean = validate_name(name) if name else self._auto_name()
        if self.exists(clean):
            raise FileExistsError(f"La session '{clean}' existe deja.")
        now = _now()
        meta = {
            "_meta": 1,
            "version": 2,
            "id": uuid.uuid4().hex,
            "name": clean,
            "created_at": now,
            "updated_at": now,
            "model": model or "",
        }
        path = self.path_for(clean)
        with open(path, "xb") as fh:
            fh.write(_dump(meta))
            if messages is not None:
                for m in messages:  # iterable consomme un par un
                    fh.write(_dump(m))
            fh.flush()
            os.fsync(fh.fileno())
        return {k: meta[k] for k in ("id", "name", "created_at", "updated_at", "model", "version")}

    def save(self, session):
        """Compat : reecrit meta (+ messages si la cle 'messages' est presente).

        Les messages sont ecrits un par un dans un tmp puis replace atomique.
        Sans cle 'messages' : simple touch (append d'une ligne meta), rien n'est ecrase.
        Le chemin chaud de l'agent est append_message(), pas celui-ci.
        """
        if not isinstance(session, dict):
            raise TypeError("session doit etre un dict")
        name = validate_name(str(session.get("name") or ""))
        if "messages" not in session:
            upd = self.touch(name, model=session.get("model"))
            m = self.load_meta(name)
            m["updated_at"] = upd["updated_at"]
            return m
        now = _now()
        meta = {
            "_meta": 1,
            "version": 2,
            "id": session.get("id") or uuid.uuid4().hex,
            "name": name,
            "created_at": session.get("created_at") or now,
            "updated_at": now,
            "model": session.get("model", ""),
        }
        path = self.path_for(name)
        fd, tmp_name = tempfile.mkstemp(dir=str(self.dir), prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(_dump(meta))
                for m in session["messages"] or []:
                    fh.write(_dump(m))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return {k: meta[k] for k in ("id", "name", "created_at", "updated_at", "model", "version")}

    def copy(self, src, dst):
        """Copie streamée (blocs de _CHUNK) src -> dst. FileExistsError si dst existe."""
        dst_clean = validate_name(dst)
        if self.exists(dst_clean):
            raise FileExistsError(f"La session '{dst_clean}' existe deja.")
        src_path = self._ensure_jsonl(src)
        dst_path = self.path_for(dst_clean)
        with open(src_path, "rb") as fin, open(dst_path, "xb") as fout:
            while True:
                chunk = fin.read(_CHUNK)
                if not chunk:
                    break
                fout.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        return self.load_meta(dst_clean)

    def truncate_last_if_user(self, name):
        """Retire le dernier message s'il est 'user' (annulation d'un tour en erreur).

        Balaye le fichier en gardant seulement le decalage de la derniere ligne,
        puis truncate() : O(1) memoire, aucune reecriture.
        """
        path = self._ensure_jsonl(name)
        last_offset = None
        last_line = None
        with open(path, "rb") as fh:
            while True:
                pos = fh.tell()
                line = fh.readline()
                if not line:
                    break
                if line.strip() and not line.startswith(b'{"_meta'):
                    last_offset = pos
                    last_line = line
        if last_line is None:
            return False
        try:
            role = json.loads(last_line).get("role")
        except (ValueError, UnicodeDecodeError):
            return False
        if role != "user":
            return False
        with open(path, "r+b") as fh:
            fh.truncate(last_offset)
            fh.flush()
            os.fsync(fh.fileno())
        return True

    def delete(self, name):
        clean = validate_name(name)
        removed = False
        for p in (self.dir / f"{clean}{EXT}", self.dir / f"{clean}{LEGACY_EXT}"):
            try:
                p.unlink()
                removed = True
            except FileNotFoundError:
                pass
        if not removed:
            raise FileNotFoundError(f"Session introuvable : {clean}{EXT}")
        if self.get_current() == clean:
            try:
                self._current_path.unlink()
            except OSError:
                pass

    def get_current(self):
        try:
            with open(self._current_path, encoding="utf-8") as fh:
                name = fh.read(256).strip().split()[0]
            return name if name and self.exists(name) else None
        except Exception:
            return None

    def set_current(self, name):
        clean = validate_name(name)
        with open(self._current_path, "w", encoding="utf-8") as fh:
            fh.write(clean + "\n")
        return clean
