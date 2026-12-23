"""Persistance locale des sessions de l'agent.

Un fichier JSON par session, dans ``cfg.SESSIONS_DIR`` (dossier ``sessions/``
par défaut, surchargeable via ``AGENT_SESSIONS_DIR``) :

    {
      "version": 1,
      "id": "<uuid>",
      "name": "default",
      "created_at": "2026-01-01T12:00:00+00:00",
      "updated_at": "2026-01-01T12:05:00+00:00",
      "model": "meta/muse-ember-1.1",
      "messages": [{"role": "system", "content": "..."}, ...]
    }

Garanties :
- écriture atomique (fichier temporaire dans le même dossier + ``os.replace``) :
  jamais de JSON tronqué si le processus meurt pendant la sauvegarde ;
- noms validés (ni séparateur de chemin, ni ``..`` : pas de sortie du dossier) ;
- la session courante est mémorisée dans ``sessions/.current`` pour être
  reprise automatiquement au prochain lancement.
"""

import copy
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CURRENT_FILE = ".current"


def _now():
    return datetime.now(timezone.utc).isoformat()


def validate_name(name):
    """Nettoie et valide un nom de session, lève ValueError si invalide."""
    if not isinstance(name, str):
        raise ValueError("Nom de session invalide.")
    cleaned = name.strip()
    if cleaned.lower().endswith(".json"):
        cleaned = cleaned[:-5]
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
            "(64 caractères max, sans espace ni séparateur de chemin)."
        )
    return cleaned


class SessionStore:
    def __init__(self, directory):
        self.dir = Path(directory).expanduser()
        self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def _current_path(self):
        return self.dir / _CURRENT_FILE

    def path_for(self, name):
        return self.dir / f"{validate_name(name)}.json"

    def exists(self, name):
        return self.path_for(name).is_file()

    def _auto_name(self):
        base = datetime.now().strftime("session-%Y%m%d-%H%M%S")
        name, n = base, 2
        while self.path_for(name).exists():
            name = f"{base}-{n}"
            n += 1
        return name

    def create(self, name=None, model="", messages=None):
        """Crée (et sauvegarde) une nouvelle session. FileExistsError si déjà là."""
        clean = validate_name(name) if name else self._auto_name()
        if self.path_for(clean).exists():
            raise FileExistsError(f"La session '{clean}' existe déjà.")
        now = _now()
        session = {
            "version": 1,
            "id": uuid.uuid4().hex,
            "name": clean,
            "created_at": now,
            "updated_at": now,
            "model": model or "",
            "messages": copy.deepcopy(messages) if messages is not None else [],
        }
        return self.save(session)

    def load(self, name):
        path = self.path_for(name)
        if not path.is_file():
            raise FileNotFoundError(f"Session introuvable : {path.name}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"Session corrompue ({path.name}) : {e}") from e
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise ValueError(f"Session corrompue ({path.name}) : format inattendu.")
        data["name"] = path.stem
        data.setdefault("id", "")
        data.setdefault("created_at", "")
        data.setdefault("updated_at", "")
        data.setdefault("model", "")
        return data

    def save(self, session):
        """Sauvegarde atomique : tmp dans le même dossier, fsync, puis replace."""
        if not isinstance(session, dict):
            raise TypeError("session doit être un dict")
        name = validate_name(str(session.get("name") or ""))
        session["name"] = name
        session.setdefault("version", 1)
        session.setdefault("id", uuid.uuid4().hex)
        session.setdefault("created_at", _now())
        if not isinstance(session.get("messages"), list):
            session["messages"] = []
        session["updated_at"] = _now()
        path = self.path_for(name)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.dir), prefix=f".{name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(session, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return session

    def list_sessions(self):
        """Résumés (sans les messages), triés par dernière modification décroissante."""
        out = []
        for path in sorted(self.dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            out.append(
                {
                    "name": path.stem,
                    "id": data.get("id", ""),
                    "created_at": data.get("created_at", ""),
                    "updated_at": data.get("updated_at", ""),
                    "model": data.get("model", ""),
                    "count": len(data.get("messages") or []),
                }
            )
        out.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
        return out

    def delete(self, name):
        clean = validate_name(name)
        path = self.path_for(clean)
        if not path.is_file():
            raise FileNotFoundError(f"Session introuvable : {path.name}")
        path.unlink()
        if self.get_current() == clean:
            try:
                self._current_path.unlink()
            except OSError:
                pass

    def get_current(self):
        try:
            name = self._current_path.read_text(encoding="utf-8").strip()
            return name if name and self.exists(name) else None
        except (OSError, ValueError):
            return None

    def set_current(self, name):
        clean = validate_name(name)
        self._current_path.write_text(clean + "\n", encoding="utf-8")
        return clean
