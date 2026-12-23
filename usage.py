"""Journal des tokens / couts par appel OpenRouter (append-only, streaming).

Chaque appel reussi (chat streamme, image, voix, ecoute, ...) ajoute UNE ligne
JSON a usage.jsonl (fsync immediat). Les totaux sont relus en une passe ligne
par ligne depuis le disque, jamais tout le journal en memoire.

Quand l'API ne renvoie pas d'usage exploitable (provider sans stream_options,
ou usage absent en SSE), le cout est estime depuis le catalogue de prix
(lecture bloc par bloc du cache .catalog.json, cf. media.py) et les tokens
estimes au nombre de caracteres / 4 pour le texte manquant. L'estimation est
flaggee "estimated": true dans le journal.
"""
import json
import os
import re
import time
from pathlib import Path

from cfg import BASE_DIR

USAGE_DIR = Path(os.getenv("AGENT_USAGE_DIR", str(BASE_DIR / "media")))
USAGE_FILE = USAGE_DIR / "usage.jsonl"
_CHUNK = 8192
_PRICING_CACHE = {}  # memorise le resultat (petit : 1 prix par modele demande)


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def _f(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# --- extraction du catalogue (prix + fenetre), lecture par blocs, jamais en entier
def _catalog_entry(model_id):
    """(pricing_dict, context_length) du modele, lu par blocs dans le cache catalogue.

    Renvoie ({}, 0) si introuvable. Seul le fragment du modele demande est garde.
    """
    if model_id in _PRICING_CACHE:
        return _PRICING_CACHE[model_id]
    result = ({}, 0)
    cache = USAGE_DIR / ".catalog.json"
    if cache.is_file() and model_id:
        target = '"id":%s' % json.dumps(model_id)
        overlap = 65536
        tail = ""
        try:
            with open(cache, encoding="utf-8") as fh:
                while True:
                    block = fh.read(_CHUNK * 16)
                    if not block:
                        break
                    text = tail + block
                    i = text.find(target)
                    if i >= 0:
                        frag = text[i:i + overlap]
                        result = _parse_entry_frag(frag)
                        break
                    tail = text[-overlap // 2:]
        except OSError:
            pass
    _PRICING_CACHE[model_id] = result
    return result


def _parse_entry_frag(frag):
    """pricing + context_length depuis le fragment catalogue d'un modele."""
    pricing = {}
    m = re.search(r'"pricing"\s*:\s*\{([^}]*)\}', frag)
    if m:
        for k, v in re.findall(r'"([^"]+)"\s*:\s*"([^"]*)"', m.group(1)):
            pricing[k] = _f(v)
    m = re.search(r'"context_length"\s*:\s*(\d+)', frag)
    ctx = int(m.group(1)) if m else 0
    return pricing, ctx


def context_window(model_id):
    """Fenetre de contexte du modele (0 si inconnue), via le catalogue en cache."""
    _, ctx = _catalog_entry(model_id)
    return ctx


def estimate_cost(model_id, prompt_tokens, completion_tokens, cached_tokens=0):
    """Cout estime depuis le catalogue : prompt*cache + cached*input_cache_read."""
    pricing, _ = _catalog_entry(model_id)
    if not pricing:
        return 0.0
    p = _f(pricing.get("prompt"))
    c = _f(pricing.get("completion"))
    cr = _f(pricing.get("input_cache_read"), p)
    fresh = max(0, prompt_tokens - cached_tokens)
    return fresh * p + cached_tokens * cr + completion_tokens * c


def _est_tokens(text):
    """Estimation prudente pour un texte dont l'usage est absent : ~4 car./token."""
    if isinstance(text, str) and text:
        return max(1, len(text) // 4)
    return 0


# --- journal ---------------------------------------------------------------
def record(model, kind, usage=None, prompt_text="", completion_text="", cost_hint=None):
    """Ajoute une ligne au journal pour un appel termine. Retourne le dict enregistre.

    usage : dict renvoye par l'API (prompt_tokens/completion_tokens/total_tokens/cost...)
            ou None si absent. cost_hint : cout deja connu (images/audio API).
    kind  : "chat" | "image" | "speech" | "music" | "listen" | ...
    """
    u = usage or {}
    details = u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    prompt_tokens = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    completion_tokens = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    total_tokens = int(u.get("total_tokens") or (prompt_tokens + completion_tokens) or 0)
    estimated = False
    if not prompt_tokens and prompt_text:
        prompt_tokens = _est_tokens(prompt_text)
        estimated = True
    if not completion_tokens and completion_text:
        completion_tokens = _est_tokens(completion_text)
        estimated = True
    if not total_tokens:
        total_tokens = prompt_tokens + completion_tokens
    # cout : priorite au cout renvoye par l'API, sinon estimation catalogue
    cost = _f(u.get("cost")) if u.get("cost") is not None else None
    if cost is None and cost_hint is not None:
        cost = _f(cost_hint)
    if cost is None:
        cost = estimate_cost(model, prompt_tokens, completion_tokens, cached)
        estimated = True
    row = {
        "ts": _now_iso(),
        "model": model or "",
        "kind": kind or "chat",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cached_tokens": cached,
        "cost": round(float(cost), 10),
        "estimated": bool(estimated),
    }
    try:
        USAGE_DIR.mkdir(parents=True, exist_ok=True)
        with open(USAGE_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        pass  # le journal ne doit jamais faire echouer un appel
    return row


def totals(upto_ts=None):
    """Totaux (tokens, cout, cached) relus ligne par ligne.
    upto_ts: borne incluse optionnelle."""
    tot_tokens = 0
    tot_cost = 0.0
    tot_cached = 0
    tot_prompt = 0
    tot_completion = 0
    calls = 0
    if not USAGE_FILE.is_file():
        return {"calls": 0, "tokens": 0, "cost": 0.0, "cached": 0,
                "prompt": 0, "completion": 0}
    try:
        with open(USAGE_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if upto_ts is not None and str(row.get("ts", "")) > upto_ts:
                    continue
                tot_tokens += int(row.get("total_tokens") or 0)
                tot_cost += _f(row.get("cost"))
                tot_cached += int(row.get("cached_tokens") or 0)
                tot_prompt += int(row.get("prompt_tokens") or 0)
                tot_completion += int(row.get("completion_tokens") or 0)
                calls += 1
    except OSError:
        pass
    return {"calls": calls, "tokens": tot_tokens, "cost": tot_cost,
            "cached": tot_cached, "prompt": tot_prompt,
            "completion": tot_completion}


def last_row():
    """Derniere ligne du journal (lue depuis la fin du fichier), ou None."""
    if not USAGE_FILE.is_file():
        return None
    try:
        with open(USAGE_FILE, "rb") as fh:
            fh.seek(0, 2)
            pos = fh.tell()
            buf = b""
            while pos > 0 and b"\n" not in buf.strip(b"\n"):
                step = min(pos, _CHUNK)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
            lines = [ln for ln in buf.decode("utf-8", "replace").splitlines() if ln.strip()]
            if not lines:
                return None
            return json.loads(lines[-1])
    except (OSError, ValueError):
        return None


def fmt_k(n):
    """1048576 -> '1M' ; 233000 -> '233k' ; 200 -> '200'."""
    n = int(n or 0)
    if n >= 1_000_000:
        v = n / 1_000_000
        return ("%gM" % v) if v >= 10 or v == int(v) else ("%.1fM" % v)
    if n >= 1000:
        v = n / 1000
        return ("%gk" % v) if v >= 100 or v == int(v) else ("%.1fk" % v)
    return str(n)


def format_usage_line(row, tot, model_id=None, context_used=None):
    """Short line after each reply, arrows instead of "T":

        ↓228213 ↑180 (0.000537$) | Total ↓… ↑… (…$)

    - The FIRST number is the reply alone (completion/output tokens of THIS
      call), never a cumulative total.
    - ↑ (up)   = output  (completion_tokens)
    - ↓ (down) = input   (prompt_tokens)
    - Cost in parentheses is for THIS call.
    - After "|" : cumulative totals (input/output/cost) over the journal.
    - "Context: used/max" = current context over the SELECTED model's window
      (catalog context_length, e.g. 239K/1.0M). Cached tokens stay in /usage.
    """
    if not row:
        return ""
    tin = int(row.get("prompt_tokens") or 0)
    tout = int(row.get("completion_tokens") or 0)
    tot = tot or {}
    line = "\u2193%d \u2191%d (%.4g$) | Total \u2193%d \u2191%d (%.4g$)" % (
        tin, tout, _f(row.get("cost")),
        int(tot.get("prompt") or 0), int(tot.get("completion") or 0),
        _f(tot.get("cost")),
    )
    # Contexte courant / max du modele SELECTIONNE (catalogue, cf. context_window).
    # Inspiration OpenCode : toujours visible, ex. Context: 239K/1.0M.
    win = context_window(model_id or row.get("model") or "")
    if win:
        used = context_used if context_used is not None else (tin + tout)
        line += " | Context: %s/%s" % (fmt_k(used), fmt_k(win))
    return line


def iter_rows():
    """Emet les lignes du journal une par une (streaming, jamais tout en RAM)."""
    if not USAGE_FILE.is_file():
        return
    try:
        with open(USAGE_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def detail():
    """Agregats pour /usage : totaux + par modele + par type + dernier appel.

    Une seule passe ligne par ligne sur iter_rows() ; seuls les agregats
    (quelques lignes) restent en memoire.
    """
    agg = {
        "calls": 0, "tokens": 0, "prompt": 0, "completion": 0,
        "cached": 0, "cost": 0.0, "estimated": 0,
        "by_model": {}, "by_kind": {},
        "last": None, "first_ts": None, "last_ts": None,
    }
    def bump(bucket, key, row):
        b = bucket.setdefault(key, {"calls": 0, "tokens": 0, "prompt": 0,
                                     "completion": 0, "cached": 0, "cost": 0.0})
        b["calls"] += 1
        b["tokens"] += int(row.get("total_tokens") or 0)
        b["prompt"] += int(row.get("prompt_tokens") or 0)
        b["completion"] += int(row.get("completion_tokens") or 0)
        b["cached"] += int(row.get("cached_tokens") or 0)
        b["cost"] += _f(row.get("cost"))
    for row in iter_rows():
        agg["calls"] += 1
        agg["tokens"] += int(row.get("total_tokens") or 0)
        agg["prompt"] += int(row.get("prompt_tokens") or 0)
        agg["completion"] += int(row.get("completion_tokens") or 0)
        agg["cached"] += int(row.get("cached_tokens") or 0)
        agg["cost"] += _f(row.get("cost"))
        if row.get("estimated"):
            agg["estimated"] += 1
        bump(agg["by_model"], row.get("model") or "?", row)
        bump(agg["by_kind"], row.get("kind") or "?", row)
        agg["last"] = row
        if agg["first_ts"] is None:
            agg["first_ts"] = row.get("ts")
        agg["last_ts"] = row.get("ts")
    return agg


def format_cached(n):
    """1234567 -> '1.2M' (usage /usage uniquement)."""
    return fmt_k(n)
