import sys
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
import cfg
from loop import run_turn
from sessions import SessionStore, validate_name

console = Console()
if not cfg.API_KEY:
    console.print("[bold red]Missing OPENROUTER_API_KEY[/bold red]")
    sys.exit(1)

store = SessionStore(cfg.SESSIONS_DIR)


def fresh_messages():
    return [cfg.SYSTEM_MSG.copy()]


def make_session(name, messages=None):
    """Crée une session, la désigne comme courante et renvoie (session, messages)."""
    session = store.create(
        name=name,
        model=cfg.MODEL,
        messages=messages if messages is not None else fresh_messages(),
    )
    store.set_current(session["name"])
    return session, copy_messages(session["messages"])


def copy_messages(messages):
    return [dict(m) for m in messages]


def persist():
    """Autosave de la session courante (échec non bloquant, juste affiché)."""
    global session
    if session is None:
        return
    session["messages"] = messages
    session["model"] = cfg.MODEL
    try:
        store.save(session)
        store.set_current(session["name"])
    except Exception as e:  # ne jamais perdre le fil de la conversation
        console.print(f"[yellow]Session non sauvegardée : {e}[/yellow]")


def load_session(name):
    """Charge une session depuis le disque ; met à jour modèle et messages."""
    global session, messages
    data = store.load(name)
    session = data
    messages = copy_messages(data.get("messages") or [])
    if messages and messages[0].get("role") == "system":
        messages[0] = cfg.SYSTEM_MSG.copy()
    else:
        messages = [cfg.SYSTEM_MSG.copy(), *messages]
    if data.get("model"):
        cfg.MODEL = data["model"]
    store.set_current(session["name"])
    return session


HELP_TEXT = """[bold]Commandes disponibles :[/bold]
  /session                    Affiche la session courante
  /session list               Liste les sessions sauvegardées
  /session new [nom]          Nouvelle session (vide, ou auto-nommée)
  /session load <nom>         Charge une session sauvegardée
  /session save [nom]         Sauvegarde (sous un autre nom si précisé)
  /session delete <nom>       Supprime une session sauvegardée
  /new [nom]                  Raccourci : nouvelle session
  /sessions                   Raccourci : /session list
  /load <nom>                 Raccourci : /session load <nom>
  /model <id>                 Change de modèle
  clear                       Réinitialise la conversation (nouvelle session)
  exit | quit                 Quitter (la session est sauvegardée)
  /help                       Aide"""


def cmd_session(args):
    """Gère `/session ...`. args = mots après `/session`."""
    global session, messages
    sub = args[0].lower() if args else ""
    rest = args[1] if len(args) > 1 else ""

    if sub in ("", "current", "show"):
        if session is None:
            console.print("Aucune session en cours. Crée-en une : [bold]/session new[/bold]")
            return
        console.print(
            f"Session : [bold]{session['name']}[/bold] | "
            f"{len(messages)} message(s) | modèle : {cfg.MODEL} | "
            f"créée : {session.get('created_at', '?')} | "
            f"mise à jour : {session.get('updated_at', '?')}"
        )
    elif sub == "list":
        items = store.list_sessions()
        if not items:
            console.print("Aucune session sauvegardée. [bold]/session new[/bold] pour commencer.")
            return
        current = session["name"] if session else None
        lines = ["[bold]Sessions sauvegardées :[/bold]"]
        for s in items:
            marker = " [green]◀ courante[/green]" if s["name"] == current else ""
            lines.append(
                f"  [bold]{s['name']}[/bold]{marker} — {s['count']} msg"
                + (f" — {s['model']}" if s["model"] else "")
                + (f" — {s['updated_at']}" if s["updated_at"] else "")
            )
        console.print("\n".join(lines))
    elif sub == "new":
        try:
            session, messages = make_session(rest or None)
        except (ValueError, FileExistsError) as e:
            console.print(f"[red]{e}[/red]")
            return
        console.print(f"Nouvelle session : [bold]{session['name']}[/bold] (sauvegardée)")
    elif sub == "load":
        if not rest:
            console.print("Usage : [bold]/session load <nom>[/bold]  (voir /session list)")
            return
        try:
            loaded = load_session(rest)
        except (FileNotFoundError, ValueError) as e:
            console.print(f"[red]{e}[/red]")
            return
        console.print(
            f"Session chargée : [bold]{loaded['name']}[/bold] — "
            f"{len(messages)} message(s), modèle : {cfg.MODEL}"
        )
    elif sub == "save":
        if session is None:
            console.print("Aucune session en cours à sauvegarder.")
            return
        if rest:
            try:
                target = validate_name(rest)
            except ValueError as e:
                console.print(f"[red]{e}[/red]")
                return
            if target != session["name"] and store.exists(target):
                console.print(f"[red]La session '{target}' existe déjà.[/red]")
                return
            session["name"] = target
        persist()
        console.print(f"Session sauvegardée : [bold]{session['name']}[/bold]")
    elif sub == "delete":
        if not rest:
            console.print("Usage : [bold]/session delete <nom>[/bold]")
            return
        try:
            store.delete(rest)
        except (FileNotFoundError, ValueError) as e:
            console.print(f"[red]{e}[/red]")
            return
        console.print(f"Session supprimée : [bold]{validate_name(rest)}[/bold]")
    elif sub == "help":
        console.print(HELP_TEXT)
    else:
        console.print(f"Sous-commande inconnue : {sub}. Tape [bold]/help[/bold].")


# --- Démarrage : reprendre la dernière session, sinon en créer une ---
session = None
messages = fresh_messages()
_last = store.get_current()
if _last:
    try:
        load_session(_last)
        console.print(f"Session reprise : [bold]{session['name']}[/bold] ({len(messages)} message(s))")
    except (FileNotFoundError, ValueError) as e:
        console.print(f"[yellow]Dernière session illisible ({e}), nouvelle session.[/yellow]")
        session, messages = make_session(None)
else:
    session, messages = make_session(None)

console.print(
    Panel.fit(
        f"Model: {cfg.MODEL} | Session: {session['name']} | /new | /help | exit",
        border_style="cyan",
    )
)

while True:
    try:
        q = Prompt.ask("\n[bold green]You[/bold green]").strip()
        if not q:
            continue
        low = q.lower()
        if low in ("exit", "quit"):
            persist()
            break
        if low in ("help", "/help"):
            console.print(HELP_TEXT)
            continue
        if low == "clear":
            session, messages = make_session(None)
            console.print(f"Conversation réinitialisée — nouvelle session : [bold]{session['name']}[/bold]")
            continue
        parts = q.split()
        if parts and parts[0].lower() == "/new":
            cmd_session(["new", *parts[1:]])
            continue
        if parts and parts[0].lower() == "/sessions":
            cmd_session(["list"])
            continue
        if parts and parts[0].lower() == "/load":
            cmd_session(["load", *parts[1:]])
            continue
        if parts and parts[0].lower() == "/session":
            cmd_session(parts[1:])
            continue
        if low.startswith("/model "):
            cfg.MODEL = q.split(" ", 1)[1].strip()
            console.print(f"Model: {cfg.MODEL}")
            persist()
            continue
        messages.append({"role": "user", "content": q})
        with console.status("Thinking...", spinner="dots"):
            reply = run_turn(cfg.MODEL, messages)
        console.print(Panel(Markdown(reply or "(empty)"), title="Agent", border_style="blue"))
        persist()
    except (KeyboardInterrupt, EOFError):
        persist()
        break
    except Exception as e:
        if messages and messages[-1]["role"] == "user":
            messages.pop()
        console.print(f"[bold red]Error:[/bold red] {e}")
