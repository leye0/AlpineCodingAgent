"""Registre unique des slash-commandes — factorisation commande <-> tool.

Principe (demandé) : déclarer chaque commande UNE fois ici, et son interface
implique toujours son exposition aux deux surfaces :
  1. la commande tapée (/usage, /model X, /session list…) dans agent.py ;
  2. l'outil équivalent pour le modèle chat (tool-calling) dans loop.py.

Ainsi l'utilisateur peut dire en langage naturel « affiche l'usage »,
« change le modèle pour … », « liste les sessions », « charge la session
… » sans taper la slash-commande — le modèle appelle le même handler.

Un handler reçoit (ctx, args: dict) et renvoie (texte_pour_le_modele, render).
  - texte_pour_le_modele : ce que le modèle lira comme résultat d'outil
    (ou ce qui est affiché / renvoyé par la commande tapée, borné côté UI).
  - render : callable (console du handler) OU chaîne prête à afficher.
    En mode tapé, agent.py logge le texte et appelle render ; en mode tool,
    le panneau Live est déjà fermé au moment du dispatch (loop.py), le
    handler peut donc imprimer directement via ctx.print / ctx.console.

ctx fournit : console, store, get_session(), set_session(meta), model
get/set (cfg.MODEL), make_session(), load_session(), persist(),
current_count(), show_last(), usage_mod, capabilities_report().
Tout reste en streaming : aucun historique chargé en mémoire ici.
"""
import json


class Command:
    """Une commande = un handler + sa description + son schéma d'outil."""

    def __init__(self, name, handler, description, tool_name=None,
                 parameters=None, aliases=(), dangerous=False):
        self.name = name.lstrip("/")
        self.handler = handler
        self.description = description
        self.tool_name = tool_name or self.name
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.aliases = tuple(a.lstrip("/") for a in aliases)
        self.dangerous = dangerous

    def tool_schema(self):
        return {
            "type": "function",
            "function": {
                "name": self.tool_name,
                "description": (
                    "%s (commande /%s ; le modele peut l'appeler directement "
                    "quand l'utilisateur le demande en langage naturel)"
                    % (self.description, self.name)
                ),
                "parameters": self.parameters,
            },
        }

    def run(self, ctx, args):
        """Exécute le handler ; renvoie toujours une chaîne (résultat modèle/UI)."""
        try:
            out = self.handler(ctx, args or {})
        except Exception as e:  # jamais faire planter la boucle sur une commande
            return "[%s error] %s" % (self.name, e)
        if isinstance(out, tuple):
            text = out[0]
            return text if isinstance(text, str) else str(text)
        return out if isinstance(out, str) else str(out or "")


class Registry:
    """COMMANDS : nom slash -> Command. TOOLS : schémas prêts pour l'API."""

    def __init__(self):
        self._by_name = {}
        self._order = []

    def register(self, cmd):
        for key in (cmd.name,) + cmd.aliases:
            if key in self._by_name:
                raise ValueError("commande dupliquee : /%s" % key)
            self._by_name[key] = cmd
        self._order.append(cmd)
        return cmd

    def get(self, name):
        return self._by_name.get((name or "").lstrip("/").lower())

    def names(self):
        return [c.name for c in self._order]

    def all(self):
        return list(self._order)

    def tool_schemas(self):
        return [c.tool_schema() for c in self._order]

    def dispatch_typed(self, ctx, line):
        """Commande tapée '/cmd a b c' -> (Commande|None, texte).

        None si la ligne n'est pas une commande du registre.
        Les arguments positionnels tapés sont convertis par le handler
        via ctx.args_typed (liste de mots).
        """
        text = (line or "").strip()
        if not text.startswith("/"):
            return None, ""
        parts = text[1:].split()
        if not parts:
            return None, ""
        cmd = self.get(parts[0])
        if cmd is None:
            return None, ""
        return cmd, text


COMMANDS = Registry()


def command(name, description, tool_name=None, parameters=None, aliases=(), dangerous=False):
    """Décorateur d'enregistrement dans COMMANDS."""
    def deco(fn):
        COMMANDS.register(Command(name, fn, description, tool_name=tool_name,
                                  parameters=parameters, aliases=aliases,
                                  dangerous=dangerous))
        return fn
    return deco


def _str_prop(desc):
    return {"type": "string", "description": desc}


def _bool_prop(desc):
    return {"type": "boolean", "description": desc}


# ---------------------------------------------------------------------------
# Handlers des commandes. ctx est construit par agent.py (voir AgentContext).
# Chaque handler renvoie le texte destiné au modèle (borné) ; l'affichage
# riche déjà existant (tableaux, panneaux) reste en place côté agent.
# ---------------------------------------------------------------------------

@command("usage", "Affiche les tokens et couts detailles (tableau /usage: totaux, cached, fenetre)",
         parameters={"type": "object", "properties": {}})
def _cmd_usage(ctx, args):
    d = ctx.usage_mod.detail()
    last = d.get("last") or {}
    lines = [
        "Usage OpenRouter: %d calls, total tokens %d (in %d / out %d, cached %d), cost %.4f USD."
        % (d["calls"], d["tokens"], d["prompt"], d["completion"], d["cached"], d["cost"]),
        "Last call: in %d / out %d / cached %d, cost %.4g USD at %s on %s."
        % (int(last.get("prompt_tokens") or 0), int(last.get("completion_tokens") or 0),
           int(last.get("cached_tokens") or 0), float(last.get("cost") or 0),
           last.get("ts") or "?", last.get("model") or "?"),
    ]
    win = ctx.usage_mod.context_window(last.get("model") or ctx.model)
    if win:
        used = int(last.get("prompt_tokens") or 0) + int(last.get("completion_tokens") or 0)
        lines.append("Context window: %s/%s." % (ctx.usage_mod.fmt_k(used), ctx.usage_mod.fmt_k(win)))
    for title, bucket in (("By model", d["by_model"]), ("By kind", d["by_kind"])):
        if bucket:
            lines.append(title + ":")
            for key in sorted(bucket, key=lambda k: bucket[k]["tokens"], reverse=True):
                b = bucket[key]
                lines.append("  %s: %d calls, in %d / out %d, cached %d, %.4f USD."
                             % (key, b["calls"], b["prompt"], b["completion"], b["cached"], b["cost"]))
    return "\n".join(lines)


@command("model", "Change le modele courant (ou l'affiche sans argument)",
         parameters={"type": "object",
                     "properties": {"id": _str_prop("Identifiant du modele, ex. openai/gpt-4o-mini (optionnel)")}})
def _cmd_model(ctx, args):
    mid = (args.get("id") or "").strip()
    if not mid:
        return "Current model: %s" % ctx.model
    ctx.model = mid
    try:
        ctx.persist()
    except Exception:
        pass
    return "Model changed to: %s" % mid


@command("capabilities", "Affiche le routage automatique des capacites (image/voix/ecoute)",
         parameters={"type": "object", "properties": {}})
def _cmd_capabilities(ctx, args):
    return ctx.capabilities_report()


@command("session", "Gere les sessions: lister, creer, charger, sauvegarder, supprimer, afficher la courante",
         parameters={"type": "object", "properties": {
             "action": _str_prop("current (defaut) | list | new | load | save | delete"),
             "name": _str_prop("Nom de session (pour new/load/save/delete)"),
         }})
def _cmd_session(ctx, args):
    action = (args.get("action") or "current").strip().lower()
    name = (args.get("name") or "").strip()
    session = ctx.get_session()
    if action in ("", "current", "show"):
        if session is None:
            return "No current session. Create one with /session new."
        return ("Session: %s | %d message(s) | model: %s | created: %s | updated: %s"
                % (session["name"], ctx.current_count(), ctx.model,
                   session.get("created_at", "?"), session.get("updated_at", "?")))
    if action == "list":
        items = ctx.store.list_sessions()
        if not items:
            return "No saved sessions yet."
        cur = session["name"] if session else None
        out = ["Saved sessions:"]
        for s in items:
            mark = " (current)" if s["name"] == cur else ""
            out.append("  %s%s -- %d msg -- %s -- %s"
                       % (s["name"], mark, s["count"], s.get("model") or "", s.get("updated_at") or ""))
        return "\n".join(out)
    if action == "new":
        meta = ctx.make_session(name or None)
        return "New session created: %s (empty, messages are appended as you go)." % meta["name"]
    if action == "load":
        if not name:
            # Sans nom : en tool, on renvoie la liste (le modele redemandera
            # avec le nom choisi) ; en tape /load ouvre la modale (agent.py).
            items = ctx.store.list_sessions()
            if not items:
                return "No saved sessions to load."
            out = ["Sessions available (call load again with a name):"]
            for s in items:
                out.append("  %s -- %d msg" % (s["name"], s["count"]))
            return "\n".join(out)
        meta = ctx.load_session(name)
        return ("Session loaded: %s -- %d message(s), model: %s."
                % (meta["name"], ctx.current_count(), ctx.model))
    if action == "save":
        if session is None:
            return "No current session to save."
        target = ctx.validate_name(name) if name else session["name"]
        if target != session["name"]:
            if ctx.store.exists(target):
                return "Session '%s' already exists." % target
            ctx.store.copy(session["name"], target)
            ctx.set_session(ctx.store.load_meta(target))
            ctx.set_current(target)
        else:
            ctx.persist()
        return "Session saved: %s" % ctx.get_session()["name"]
    if action == "delete":
        if not name:
            return "Usage: delete requires a session name."
        deleted = ctx.validate_name(name)
        ctx.store.delete(name)
        if session is not None and session["name"] == deleted:
            meta = ctx.make_session(None)
            return "Session deleted: %s. New current session: %s" % (deleted, meta["name"])
        return "Session deleted: %s" % deleted
    return "Unknown session action '%s'. Use: current, list, new, load, save, delete." % action


@command("new", "Nouvelle session vide (raccourci de /session new)",
         parameters={"type": "object", "properties": {"name": _str_prop("Nom optionnel (auto si absent)")}},
         aliases=("newsession",))
def _cmd_new(ctx, args):
    meta = ctx.make_session((args.get("name") or "").strip() or None)
    return "New session: %s (saved, messages appended as you go)." % meta["name"]


@command("sessions", "Liste les sessions sauvegardees (raccourci de /session list)",
         parameters={"type": "object", "properties": {}})
def _cmd_sessions(ctx, args):
    return _cmd_session(ctx, {"action": "list"})


@command("load", "Charge une session sauvegardee (sans nom : selecteur interactif en tape, erreur claire en tool)",
         parameters={"type": "object", "properties": {"name": _str_prop("Nom de la session a charger")}} )
def _cmd_load(ctx, args):
    return _cmd_session(ctx, {"action": "load", "name": args.get("name") or ""})


@command("help", "Affiche l'aide des commandes disponibles",
         parameters={"type": "object", "properties": {}})
def _cmd_help(ctx, args):
    return ctx.help_text()


@command("clear", "Reinitialise la conversation (nouvelle session vide)",
         parameters={"type": "object", "properties": {}})
def _cmd_clear(ctx, args):
    meta = ctx.make_session(None)
    return "Conversation reset -- new session: %s" % meta["name"]


def tools_for_model():
    """Schémas d'outils exposés au modèle chat (importés par loop.py)."""
    return COMMANDS.tool_schemas()


def run_tool(name, ctx, args):
    """Dispatch tool-calling : nom d'outil -> résultat texte pour le modèle."""
    cmd = None
    for c in COMMANDS.all():
        if c.tool_name == name:
            cmd = c
            break
    if cmd is None:
        return json.dumps({"error": "unknown tool"})
    return cmd.run(ctx, args or {})
