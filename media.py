"""Capacites multimedia natives, selection AUTOMATIQUE du modele.

Principe : l'utilisateur parle en langage naturel (« genere une image de... »,
« lis ce texte a voix haute », « qu'est-ce qu'on entend dans ce fichier ? »).
Le modele chat choisit l'outil ; CE module choisit tout seul le bon modele
dans le catalogue OpenRouter (GET /models, telecharge en streaming vers un
cache disque, jamais charge en entier en RAM), trie par cout croissant.

- generate_image(prompt)          -> modele dont output_modalities contient "image"
- speak(text, voice?)             -> modele dont output_modalities contient "audio"
                                     (voix si le texte est de la parole, musique sinon)
- describe_audio(path, question?) -> modele dont input_modalities contient "audio"
                                     (a defaut, le modele chat courant s'il accepte l'audio)

Contrainte API reelle (verifiee) : la sortie audio EXIGE stream=true et
format="pcm16" ; les chunks arrivent en delta.audio.data (base64) et sont
ecrits par blocs dans un .wav. L'image arrive en message.images[].image_url.url
(data:image/...;base64,) decodée elle aussi par blocs. Les fichiers audio
envoyes au modele sont lus par chunks et encodes en base64 en flux.
Override manuel possible : AGENT_IMAGE_MODEL / AGENT_AUDIO_MODEL / AGENT_LISTEN_MODEL.
"""
import base64
import json
import os
import time
import wave
from pathlib import Path

import requests

import usage as usage_mod

from cfg import API_KEY, BASE_DIR, HEADERS, URL

MEDIA_DIR = Path(os.getenv("AGENT_MEDIA_DIR", str(BASE_DIR / "media")))
CATALOG_CACHE = MEDIA_DIR / ".catalog.json"
_CATALOG_TTL = 3600  # 1 h
_CHUNK = 8192
_SESSION = requests.Session()

# Ordre de preference quand les prix sont egaux/illisibles (familles connues fiables).
_PREF_IMAGE = ("gemini-2.5-flash-image", "gemini-3.1-flash-image", "gemini-2.5-flash-image-preview")
_PREF_TTS = ("gpt-audio-mini", "gpt-audio")
_PREF_MUSIC = ("lyria-3-clip-preview", "lyria-3-pro-preview", "lyria-4")
_PREF_LISTEN = ("meta/muse-ember", "muse-ember", "voxtral", "gemini-2.5-flash-lite", "gemini-2.5-flash")


# --- catalogue : telecharge en streaming, parse par blocs -------------------------
def _classify(text, cand, seen=None):
    """Extrait (id, input_modalities, output_modalities, pricing) d'un fragment catalogue."""
    import re

    for m in re.finditer(
        r'"id"\s*:\s*"([^"]+)"[^}]*?"architecture"\s*:\s*\{[^}]*?'
        r'"input_modalities"\s*:\s*\[([^\]]*)\][^}]*?'
        r'"output_modalities"\s*:\s*\[([^\]]*)\][^}]*?\}[^}]*?'
        r'"pricing"\s*:\s*\{([^}]*)\}',
        text,
    ):
        mid, ins, outs, pricing = m.group(1), m.group(2), m.group(3), m.group(4)
        if seen is not None:
            if mid in seen:
                continue
            seen.add(mid)
        inp = [s.strip().strip('"') for s in ins.split(",") if s.strip()]
        out = [s.strip().strip('"') for s in outs.split(",") if s.strip()]

        def p(k, pricing=pricing):
            mm = re.search(r'"%s"\s*:\s*"([^"]*)"' % k, pricing)
            try:
                return float(mm.group(1)) if mm else 0.0
            except ValueError:
                return 0.0

        price = p("prompt") + p("completion")
        low = mid.lower()
        if "image" in out and "text" in out:
            cand["image_gen"].append((price + p("image"), mid))
        if "audio" in out and "text" in out:
            # gpt-audio* font voix ET musique selon la demande : candidats des deux capacites,
            # classes apres les dedies (prix + preference font le reste).
            if any(k in low for k in ("lyria", "music", "suno")):
                cand["music"].append((price, mid))
            elif "gpt-audio" in low:
                cand["tts"].append((price, mid))
                cand["music"].append((price + 1e-9, mid))
            else:
                cand["tts"].append((price, mid))
        if "audio" in inp and out == ["text"]:
            cand["listen"].append((price, mid))


def _load_catalog_streamed():
    """Candidates tries par prix. Le catalogue est lu par blocs de _CHUNK depuis
    le cache disque (telecharge en streaming) ; une regex balaye chaque bloc
    (avec recouvrement pour ne pas couper un objet au bord). Seuls les candidats
    utiles sont conserves en RAM."""
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    stale = True
    if CATALOG_CACHE.is_file():
        stale = (time.time() - CATALOG_CACHE.stat().st_mtime) > _CATALOG_TTL
    if stale:
        r = _SESSION.get("https://openrouter.ai/api/v1/models", headers=HEADERS,
                         stream=True, timeout=60)
        try:
            r.raise_for_status()
            with open(CATALOG_CACHE, "wb") as fh:
                for chunk in r.iter_content(_CHUNK):
                    if chunk:
                        fh.write(chunk)
        finally:
            r.close()
    cand = {"image_gen": [], "tts": [], "music": [], "listen": []}
    seen = set()
    OVERLAP = 16384
    prev_tail = ""
    with open(CATALOG_CACHE, encoding="utf-8") as fh:
        while True:
            block = fh.read(_CHUNK * 8)
            if not block:
                break
            _classify(prev_tail + block, cand, seen)
            prev_tail = (prev_tail + block)[-OVERLAP:]
    def key(row, pref):
        price, mid = row
        rank = next((i for i, p in enumerate(pref) if p in mid), len(pref))
        bad = 1 if price < 0 or ":batch" in mid or mid.endswith(":free") else 0  # routers auto et variantes batch : en dernier
        return (bad, price if price >= 0 else 0.0, rank, mid)
    return {
        "image_gen": [m for _, m in sorted(cand["image_gen"], key=lambda r: key(r, _PREF_IMAGE))],
        "tts": [m for _, m in sorted(cand["tts"], key=lambda r: key(r, _PREF_TTS))],
        "music": [m for _, m in sorted(cand["music"], key=lambda r: key(r, _PREF_MUSIC))],
        "listen": [m for _, m in sorted(cand["listen"], key=lambda r: key(r, _PREF_LISTEN))],
    }


def pick_models():
    """{image_gen, tts, music, listen} -> meilleur modele auto pour chaque capacite (ou None)."""
    env_img = os.getenv("AGENT_IMAGE_MODEL", "")
    env_aud = os.getenv("AGENT_AUDIO_MODEL", "")
    env_lis = os.getenv("AGENT_LISTEN_MODEL", "")
    try:
        cat = _load_catalog_streamed()
    except Exception:
        cat = {"image_gen": [], "tts": [], "music": [], "listen": []}
    return {
        "image_gen": env_img or (cat["image_gen"][0] if cat["image_gen"] else None),
        "tts": env_aud or (cat["tts"][0] if cat["tts"] else None),
        "music": env_aud or (cat["music"][0] if cat["music"] else None),
        "listen": env_lis or (cat["listen"][0] if cat["listen"] else None),
    }


def capabilities_report():
    """Texte lisible du routage automatique (commande /capabilities)."""
    p = pick_models()
    env = {k: os.getenv(k, "") for k in ("AGENT_IMAGE_MODEL", "AGENT_AUDIO_MODEL", "AGENT_LISTEN_MODEL")}
    lines = ["Capacites natives (modele choisi automatiquement, catalogue /models trie par prix) :"]
    spec = [
        ("generate_image", p["image_gen"], "AGENT_IMAGE_MODEL"),
        ("speak (voix)", p["tts"], "AGENT_AUDIO_MODEL"),
        ("speak (musique)", p["music"], "AGENT_AUDIO_MODEL"),
        ("describe_audio", p["listen"], "AGENT_LISTEN_MODEL"),
    ]
    for name, mid, var in spec:
        override = " (force: %s)" % env[var] if env[var] else ""
        lines.append("  %-18s -> %-45s%s" % (name, mid or "INDISPONIBLE", override))
    lines.append("Surcharge manuelle : AGENT_IMAGE_MODEL / AGENT_AUDIO_MODEL / AGENT_LISTEN_MODEL.")
    return "\n".join(lines)


# --- ecriture flux des binaires ---------------------------------------------------
def _b64_to_file_streamed(b64_text, out_path):
    """Decode du base64 par blocs (multiples de 4) et ecrit au fil de l'eau."""
    n = 0
    with open(out_path, "wb") as fh:
        pending = ""
        for i in range(0, len(b64_text), _CHUNK * 4):
            pending += b64_text[i:i + _CHUNK * 4]
            whole = pending[: len(pending) // 4 * 4]
            if whole:
                fh.write(base64.b64decode(whole))
                n += len(whole) // 4 * 3
            pending = pending[len(whole):]
        if pending.strip():
            fh.write(base64.b64decode(pending + "=" * (-len(pending) % 4)))
            n += len(pending) // 4 * 3
    return n


def _file_to_b64_streamed(path):
    """Encode un fichier en base64 en lisant par chunks (jamais charge en entier)."""
    with open(path, "rb") as fh:
        leftover = b""
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            data = leftover + chunk
            whole = data[: len(data) // 3 * 3]
            leftover = data[len(whole):]
            if whole:
                yield base64.b64encode(whole).decode("ascii")
        if leftover:
            yield base64.b64encode(leftover).decode("ascii")


def _mime_of(path):
    ext = Path(path).suffix.lower()
    return {
        ".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg",
        ".m4a": "audio/mp4", ".flac": "audio/flac", ".png": "image/png",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    }.get(ext, "application/octet-stream")


def _unique_path(stem, ext):
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    base = MEDIA_DIR / ("%s.%s" % (stem, ext))
    if not base.exists():
        return base
    i = 2
    while True:
        cand = MEDIA_DIR / ("%s-%d.%s" % (stem, i, ext))
        if not cand.exists():
            return cand
        i += 1


# --- capacite 1 : generation d'image ----------------------------------------------
def generate_image(prompt, model=None):
    """Genere une image avec le meilleur modele image du catalogue. Retourne le resultat (dict JSON)."""
    if not prompt or not str(prompt).strip():
        return json.dumps({"error": "prompt vide"})
    mid = model or pick_models()["image_gen"]
    if not mid:
        return json.dumps({"error": "aucun modele image disponible dans le catalogue"})
    body = {
        "model": mid,
        "messages": [{"role": "user", "content": str(prompt)}],
        "stream": False,
        "modalities": ["image", "text"],
    }
    r = _SESSION.post(URL, headers={**HEADERS, "Content-Type": "application/json"},
                      json=body, stream=True, timeout=180)
    try:
        r.raise_for_status()
        buf = bytearray()
        for chunk in r.iter_content(_CHUNK):
            if chunk:
                buf.extend(chunk)
        data = json.loads(bytes(buf))
    finally:
        r.close()
    if "error" in data:
        return json.dumps({"error": str(data["error"])[:400], "model": mid})
    msg = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
    usage_mod.record(mid, "image", usage=(data.get("usage") or None),
                     completion_text=(msg.get("content") if isinstance(msg.get("content"), str) else ""))
    images = msg.get("images") or []
    saved = []
    for img in images:
        url = (((img.get("image_url") or {}).get("url")) or "")
        if url.startswith("data:") and ";base64," in url:
            head, b64 = url.split(",", 1)
            ctype = head.split(";", 1)[0].replace("data:image/", "") or "png"
            ext = "jpg" if ctype == "jpeg" else ctype
            out = _unique_path("image-%s" % time.strftime("%Y%m%d-%H%M%S"), ext)
            _b64_to_file_streamed(b64, out)
            saved.append({"path": str(out), "bytes": out.stat().st_size, "mime": "image/" + ctype})
        elif url.startswith("http"):
            out = _unique_path("image-%s" % time.strftime("%Y%m%d-%H%M%S"), "png")
            rr = _SESSION.get(url, stream=True, timeout=120)
            try:
                with open(out, "wb") as fh:
                    for chunk in rr.iter_content(_CHUNK):
                        if chunk:
                            fh.write(chunk)
            finally:
                rr.close()
            saved.append({"path": str(out), "bytes": out.stat().st_size})
    caption = msg.get("content") if isinstance(msg.get("content"), str) else None
    return json.dumps({
        "ok": bool(saved), "model": mid, "files": saved,
        "caption": (caption or "")[:300] or None,
        "error": None if saved else "aucune image dans la reponse : %s" % str(list(msg.keys())),
    }, ensure_ascii=False)


# --- capacite 2 : generation de voix / son ----------------------------------------
def speak(text, voice=None, kind="speech"):
    """Genere de l'audio (voix ou musique) en streaming SSE -> .wav ecrit par chunks.

    kind="speech" : voix lue (modele TTS auto). kind="music" : boucle musicale.
    """
    if not text or not str(text).strip():
        return json.dumps({"error": "texte vide"})
    picks = pick_models()
    mid = picks["music"] if kind == "music" else picks["tts"]
    if not mid:
        return json.dumps({"error": "aucun modele audio disponible dans le catalogue"})
    audio_cfg = {"format": "pcm16"}
    if voice:
        audio_cfg["voice"] = voice
    elif kind == "speech":
        audio_cfg["voice"] = "alloy"
    body = {
        "model": mid,
        "messages": [{"role": "user", "content": str(text)}],
        "modalities": ["text", "audio"],
        "audio": audio_cfg,
        "stream": True,
    }
    r = _SESSION.post(URL, headers={**HEADERS, "Content-Type": "application/json"},
                      json=body, stream=True, timeout=180)
    try:
        r.raise_for_status()
        tmp_pcm = _unique_path("son-%s" % time.strftime("%Y%m%d-%H%M%S"), "pcm")
        transcript_parts = []
        n_b64 = 0
        with open(tmp_pcm, "wb") as fh:
            for raw in r.iter_lines():
                if not raw:
                    continue
                line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    ev = json.loads(payload)
                except ValueError:
                    continue
                if "error" in ev:
                    return json.dumps({"error": str(ev["error"])[:400], "model": mid})
                for choice in ev.get("choices") or []:
                    delta = choice.get("delta") or choice.get("message") or {}
                    au = delta.get("audio") or {}
                    b64 = au.get("data")
                    if b64:
                        fh.write(base64.b64decode(b64))
                        n_b64 += len(b64)
                    tr = au.get("transcript")
                    if tr:
                        transcript_parts.append(tr)
    finally:
        r.close()
    usage_mod.record(mid, kind if kind in ("speech", "music") else "speech",
                     usage=None, completion_text="".join(transcript_parts))
    if n_b64 == 0:
        try:
            tmp_pcm.unlink()
        except OSError:
            pass
        return json.dumps({"error": "aucun audio recu du modele %s" % mid, "model": mid})
    # pcm16 brut -> wav (24 kHz mono standard des modeles audio)
    out = _unique_path(tmp_pcm.stem, "wav")
    with wave.open(str(out), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        with open(tmp_pcm, "rb") as fh:
            while True:
                chunk = fh.read(_CHUNK)
                if not chunk:
                    break
                wf.writeframes(chunk)
    try:
        tmp_pcm.unlink()
    except OSError:
        pass
    return json.dumps({
        "ok": True, "model": mid, "kind": kind,
        "path": str(out), "bytes": out.stat().st_size, "format": "wav pcm16 24kHz",
        "transcript": ("".join(transcript_parts) or None),
    }, ensure_ascii=False)


# --- capacite 3 : reflexion sur un son ---------------------------------------------
def describe_audio(path, question=None, model=None):
    """Envoie un fichier audio (lu/encode en flux) a un modele qui accepte l'audio.

    Le resume (transcription + description) revient en texte, streamé ligne par ligne.
    """
    p = Path(path).expanduser()
    if not p.is_file():
        return json.dumps({"error": "fichier introuvable : %s" % p})
    if p.stat().st_size > 20 * 1024 * 1024:
        return json.dumps({"error": "fichier trop gros (>20 Mo) : %s" % p})
    mid = model or pick_models()["listen"]
    if not mid:
        return json.dumps({"error": "aucun modele d'ecoute audio disponible dans le catalogue"})
    prompt = question or "Decris ce fichier audio en detail, puis transcris fidelement ce qui est dit."
    mime = _mime_of(p)

    def gen_body():
        head = ('{"model":%s,"messages":[{"role":"user","content":['
                '{"type":"text","text":%s},'
                '{"type":"input_audio","input_audio":{"data":"') % (json.dumps(mid), json.dumps(prompt))
        yield head.encode("utf-8")
        for piece in _file_to_b64_streamed(p):
            yield piece.encode("ascii")
        tail = '","format":"%s"}}]}],"stream":true}' % mime.split("/", 1)[-1]
        yield tail.encode("utf-8")

    r = _SESSION.post(URL, headers={**HEADERS, "Content-Type": "application/json"},
                      data=gen_body(), stream=True, timeout=180)
    try:
        r.raise_for_status()
        parts = []
        _listen_usage = None
        for raw in r.iter_lines():
            if not raw:
                continue
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                ev = json.loads(payload)
            except ValueError:
                continue
            if "error" in ev:
                return json.dumps({"error": str(ev["error"])[:400], "model": mid})
            if ev.get("usage"):
                _listen_usage = ev["usage"]
            for choice in ev.get("choices") or []:
                delta = choice.get("delta") or choice.get("message") or {}
                if delta.get("content"):
                    parts.append(str(delta["content"]))
    finally:
        r.close()
    text = "".join(parts).strip()
    usage_mod.record(mid, "listen", usage=_listen_usage, completion_text=text)
    return json.dumps({
        "ok": bool(text), "model": mid, "path": str(p),
        "analysis": text[:8000] if text else "aucune reponse texte recue",
    }, ensure_ascii=False)


# --- description des outils exposes au modele chat ----------------------------------
MEDIA_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": (
                "Genere une image a partir d'une description (prompt). "
                "Le bon modele image est choisi automatiquement. "
                "Utiliser des que l'utilisateur demande une image, un dessin, une illustration."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Description detaillee de l'image a generer"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "speak",
            "description": (
                "Genere un fichier audio : soit une voix qui lit un texte (speech), "
                "soit une courte boucle musicale (music). Le bon modele audio est choisi "
                "automatiquement. Utiliser des que l'utilisateur demande de lire a voix haute, "
                "de generer une voix, un son, une musique ou une boucle sonore."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Texte a prononcer, ou description du son/musique a generer"},
                    "kind": {"type": "string", "enum": ["speech", "music"], "description": "speech = voix lue, music = boucle musicale"},
                    "voice": {"type": "string", "description": "Nom de voix si besoin (optionnel)"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_audio",
            "description": (
                "Ecoute un fichier audio existant (transcription + description). "
                "Donner le chemin du fichier demande par l'utilisateur. "
                "Utiliser des que l'utilisateur demande d'ecouter, transcrire, analyser un son/enregistrement."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Chemin du fichier audio a ecouter"},
                    "question": {"type": "string", "description": "Question precise sur le contenu (optionnel)"},
                },
                "required": ["path"],
            },
        },
    },
]
