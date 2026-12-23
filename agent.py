# --- Animation d'attente au lancement -------------------------------------
# Le demarrage est long (imports rich/requests, ouverture de session) :
# on affiche tout de suite un mini-spinner, AVANT les imports lourds,
# puis on le remplace par la confirmation quand tout est pret.
import sys as _sys_boot
_BOOT_TTY = _sys_boot.stdout.isatty()
if _BOOT_TTY:
    _sys_boot.stdout.write("\x1b[?25l[X]()/\\| Agent...\r")
    _sys_boot.stdout.flush()


def _boot_done(msg=None):
    """Termine l'animation de demarrage : efface la ligne, montre le curseur,
    et affiche la confirmation (si fournie) avant le Panel d'accueil."""
    if _BOOT_TTY:
        _sys_boot.stdout.write("\r\x1b[K\x1b[?25h")
        _sys_boot.stdout.flush()
    if msg:
        print(msg)


import select
import sys
import threading
import time
try:
    import readline  # active ↑/↓ (historique) dans input()
except ImportError:  # pragma: no cover
    readline = None
from rich.console import Console, RenderGroup
from rich.live import Live
from rich.markdown import Markdown
from rich.table import Table
from rich.panel import Panel
from rich.spinner import Spinner
from rich.text import Text
import cfg
from loop import TurnCancelled, run_turn
from media import capabilities_report
from commands import COMMANDS
from tui import Action, SelectionModal
import usage as usage_mod
from sessions import SessionStore, validate_name

console = Console()

# L'animation de demarrage tourne pendant le chargement (imports suivants) :
# une frise simple, toutes les 100 ms, tant que le demarrage n'est pas termine.
_boot_stop = threading.Event()
if _BOOT_TTY:
    def _boot_spin():
        frames = "|/-\\"
        i = 0
        while not _boot_stop.is_set():
            _sys_boot.stdout.write("\r[X] Agent... " + frames[i % len(frames)])
            _sys_boot.stdout.flush()
            i += 1
            _boot_stop.wait(0.12)
    threading.Thread(target=_boot_spin, daemon=True).start()

# --- Historique ↑/↓ du prompt de l'agent ---------------------------------
HISTFILE = cfg.BASE_DIR / ".agent_history"

def _readline_setup():
    if readline is None:
        return
    try:
        readline.set_history_length(1000)
        # Flèches haut/bas = recherche préfixe (comportement shell habituel) :
        #   taper "/load" puis ↑ → dernière commande commençant par /load
        #   ↑ à vide             → commande précédente tout court
        readline.parse_and_bind('"\\e[A": history-search-backward')
        readline.parse_and_bind('"\\e[B": history-search-forward')
        readline.parse_and_bind('"\\eOA": history-search-backward')
        readline.parse_and_bind('"\\eOB": history-search-forward')
        if HISTFILE.exists():
            readline.read_history_file(str(HISTFILE))
    except Exception:
        pass

def _history_add(line):
    if readline is None or not line:
        return
    try:
        readline.add_history(line)
    except Exception:
        pass

def _read_prompt_line(prompt):
    """Lit la ligne du prompt principal en traitant le collage comme du TEXTE.

    Pourquoi pas input() : readline voit chaque \n colle comme une validation
    (la 1ere ligne part seule, le reste devient des messages separes).
    Ici on lit les octets en cbreak (OPOST conserve) avec un tampon d'etat :
      - bracketed paste (ESC[200~ ... ESC[201~) : tout est du texte, \r/\n
        colles inseres tels quels, jamais de validation pendant le collage,
        MEME si les marqueurs arrivent octet par octet (tampon d'etat) ;
      - hors collage : Entree (CR/LF) valide, backspace, Ctrl+D vide = EOF,
        fleches haut/bas = historique si readline est la ;
      - sans tty : retombe sur input() (comportement historique).
    Le retour est strippé par l'appelant comme avant.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return input(prompt)
    try:
        import termios
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
    except Exception:
        return input(prompt)
    sys.stdout.write(prompt)
    sys.stdout.flush()
    cbreak = termios.tcgetattr(fd)
    cbreak[3] = cbreak[3] & ~(termios.ECHO | termios.ICANON)
    cbreak[6][termios.VMIN] = 1
    cbreak[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, cbreak)
    buf = bytearray()
    hist = []
    try:
        import readline as _rl
        hist = [_rl.get_history_item(i) for i in range(1, _rl.get_current_history_length() + 1)]
    except Exception:
        hist = []
    hist_pos = len(hist)  # position courante dans l'historique (len = ligne en cours)
    saved = b""           # ligne en cours sauvegardee pendant la navigation
    paste = False
    esc_state = b""       # accumulateur d'echappement en cours (ESC, ESC[, ...)
    try:
        while True:
            try:
                ch = os.read(fd, 1)
            except OSError:
                raise EOFError
            if not ch:
                raise EOFError
            b0 = ch[0]
            # --- accumulateur d'echappement (sequences fragmentees gerees) ---
            if esc_state or b0 == 0x1b:
                esc_state += ch
                # marqueurs de collage completes ?
                if esc_state.endswith(b"[200~"):
                    paste = True
                    esc_state = b""
                    continue
                if esc_state.endswith(b"[201~"):
                    paste = False
                    esc_state = b""
                    # fin du collage : PAS de validation automatique ;
                    # on reste en saisie (la vraie Entree validera).
                    continue
                # fuite possible ?
                if len(esc_state) > 16:
                    esc_state = b""
                    continue
                # lettre finale d'une sequence CSI/SS3 ?
                if len(esc_state) >= 2 and 0x40 <= b0 <= 0x7e and esc_state not in (b"\x1b", b"\x1b[", b"\x1bO"):
                    seq = esc_state
                    esc_state = b""
                    if not paste:
                        if seq in (b"\x1b[A", b"\x1bOA"):  # haut : historique
                            if hist and hist_pos > 0:
                                if hist_pos == len(hist):
                                    saved = bytes(buf)
                                hist_pos -= 1
                                buf = bytearray(hist[hist_pos].encode("utf-8", "replace"))
                                sys.stdout.write("\r\x1b[K" + prompt + bytes(buf).decode("utf-8", "replace")); sys.stdout.flush()
                        elif seq in (b"\x1b[B", b"\x1bOB"):  # bas
                            if hist and hist_pos < len(hist):
                                hist_pos += 1
                                buf = bytearray(saved) if hist_pos == len(hist) else bytearray(hist[hist_pos].encode("utf-8", "replace"))
                                sys.stdout.write("\r\x1b[K" + prompt + bytes(buf).decode("utf-8", "replace")); sys.stdout.flush()
                    continue
                if len(esc_state) == 1:
                    # ESC vient d'arriver : on attend la suite (prochain octet)
                    continue
                # suite intermediaire (ESC[ sans finale, parametres...) : continuer
                # sauf si c'est un ESC seul suivi d'un octet non-[ : traite plus bas
                if len(esc_state) == 2 and esc_state[1:2] not in (b"[", b"O"):
                    esc_state = b""
                    continue
                continue
            # --- hors echappement ---
            if paste:
                if b0 in (0x0d, 0x0a):
                    if buf and buf[-1] == 0x0a:
                        continue  # CRLF colle : un seul saut de ligne
                    buf.append(0x0a)
                    sys.stdout.write("\n"); sys.stdout.flush()
                    continue
                buf.append(b0)
                sys.stdout.write(ch.decode("utf-8", "replace")); sys.stdout.flush()
                continue
            # --- saisie normale ---
            if b0 in (0x0d, 0x0a):
                sys.stdout.write("\n"); sys.stdout.flush()
                return bytes(buf).decode("utf-8", "replace")
            if b0 in (0x7f, 0x08):
                if buf:
                    buf.pop()
                    sys.stdout.write("\b \b"); sys.stdout.flush()
                continue
            if b0 == 0x04:  # Ctrl+D sur ligne vide = EOF (comme input)
                if not buf:
                    raise EOFError
                continue
            if b0 >= 0xc0:  # caractere utf-8 multioctet
                need = 1 if b0 >= 0xf0 else 2 if b0 >= 0xe0 else 1
                extra = os.read(fd, need) if need else b""
                buf.extend(ch); buf.extend(extra)
                sys.stdout.write((ch + extra).decode("utf-8", "replace")); sys.stdout.flush()
                continue
            buf.append(b0)
            sys.stdout.write(ch.decode("utf-8", "replace")); sys.stdout.flush()
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except Exception:
            pass


def _history_save():
    if readline is None:
        return
    try:
        readline.write_history_file(str(HISTFILE))
    except Exception:
        pass

_readline_setup()

# Bracketed paste : le terminal entoure un collage de ESC[200~ ... ESC[201~,
# ce qui permet de ne pas traiter ses retours a la ligne comme des validations.
# Active avant la boucle principale, coupe a la sortie (voir _paste_off).
_PASTE_ON = False
if sys.stdin.isatty() and sys.stdout.isatty():
    try:
        sys.stdout.write("\x1b[?2004h"); sys.stdout.flush()
        _PASTE_ON = True
    except Exception:
        _PASTE_ON = False


def _paste_off():
    global _PASTE_ON
    if _PASTE_ON:
        try:
            sys.stdout.write("\x1b[?2004l"); sys.stdout.flush()
        except Exception:
            pass
        _PASTE_ON = False


if not cfg.API_KEY:
    console.print("[bold red]Missing OPENROUTER_API_KEY[/bold red]")
    sys.exit(1)

store = SessionStore(cfg.SESSIONS_DIR)

# --- Session : AUCUN historique en memoire. Tout vit dans le .jsonl sur disque. ---
# `session` ne contient que la meta (quelques Ko). Les messages ne sont jamais
# materialises en liste : on les append sur disque (append+fsync, ligne par ligne)
# et on les relit ligne par ligne pour les envoyer au modele.

session = None  # meta seule : {"name","id","created_at","updated_at","model",...}


def make_session(name):
    """Cree une session .jsonl vide (meta seule), la designe courante, renvoie sa meta."""
    global session
    session = store.create(name=name, model=cfg.MODEL)
    store.set_current(session["name"])
    return session


def persist(meta_only=True):
    """Flush de la meta (updated_at/model) : append d'UNE ligne _meta_update.

    Il n'y a plus rien a reecrire en entier : chaque message a deja ete
    appendu sur disque au fil du tour (voir loop.run_turn). Echec non bloquant.
    """
    global session
    if session is None:
        return
    try:
        upd = store.touch(session["name"], model=cfg.MODEL)
        session["updated_at"] = upd["updated_at"]
        session["model"] = cfg.MODEL
        store.set_current(session["name"])
    except Exception as e:  # ne jamais perdre le fil de la conversation
        console.print(f"[yellow]Meta non sauvegardee : {e}[/yellow]")


def load_session(name):
    """Designe `name` comme session courante. Ne lit QUE la meta (streaming).

    Les messages restent sur disque : ils seront relus ligne par ligne
    par loop.run_turn a chaque tour. Aucune liste `messages` n'est construite.
    """
    global session
    # Reparation avant usage : retire sur disque les lignes orphelines
    # (assistant sans reponse 'tool', 'tool' isoles, lignes tronquees) qui
    # feraient partir chaque tour en 400 OpenRouter. No-op si rien a retirer.
    try:
        _st = store.sanitize(name)
        if _st.get("removed"):
            print(f"[dim]Session reparee : {_st['removed']} ligne(s) orpheline(s) retiree(s).[/dim]")
    except Exception:
        pass  # le filtre d'envoi (loop.history) protegera de toute facon
    meta = store.load_meta(name)  # 1 passe ligne par ligne, messages non lus
    session = meta
    if meta.get("model"):
        cfg.MODEL = meta["model"]
    store.set_current(meta["name"])
    return session


def current_count():
    """Nombre de messages de la session courante (passe ligne par ligne, O(1) memoire)."""
    if session is None:
        return 0
    return store.count_messages(session["name"])


class AgentContext:
    """Contexte partage handler typed/tool (commands.py).

    Fournit l'acces a l'etat courant SANS charger d'historique :
    meta de session seule, store en streaming, modele courant.
    """

    def __init__(self):
        self.store = store
        self.usage_mod = usage_mod
        self.validate_name = validate_name
        self.capabilities_report = capabilities_report

    @property
    def model(self):
        return cfg.MODEL

    @model.setter
    def model(self, value):
        cfg.MODEL = value

    def get_session(self):
        return session

    def set_session(self, meta):
        global session
        session = meta

    def set_current(self, name):
        return store.set_current(name)

    def make_session(self, name):
        return make_session(name)

    def load_session(self, name):
        return load_session(name)

    def persist(self):
        persist()

    def current_count(self):
        return current_count()

    def help_text(self):
        return HELP_TEXT

    def show_last(self, n=2):
        show_last_messages(n)


CTX = AgentContext()


def run_slash(line):
    """Commande tapee -> dispatch registre ; affiche le resultat (thumb borne).

    Rend l'ancien comportement (tableaux/panneaux riches) : les handlers
    riches restent dans cmd_session/cmd_usage ; ici on degrade proprement
    vers le texte du handler quand il n'y a pas de rendu specifique.
    Retourne True si la ligne a ete traitee comme commande.
    """
    cmd, _ = COMMANDS.dispatch_typed(CTX, line)
    if cmd is None:
        return False
    low = line.strip().lower()
    parts = line.strip()[1:].split()
    # rendus riches preserves pour les commandes historiques
    if (cmd.name == "session" and parts and parts[0].lower() == "load" and len(parts) < 3) or \
       (cmd.name == "load" and len(parts) < 2):
        items = store.list_sessions()
        if not items:
            console.print("Aucune session sauvegardee. [bold]/session new[/bold] pour commencer.")
            return True
        picked = pick_session_interactive(items)
        if not picked:
            return True
        meta = load_session(picked)
        console.print(
            f"Session chargee : [bold]{meta['name']}[/bold] \u2014 "
            f"{current_count()} message(s) (lus en streaming), modele : {cfg.MODEL}"
        )
        show_last_messages(2)
        return True
    if cmd.name == "usage":
        cmd_usage()
        return True
    if cmd.name == "capabilities":
        console.print(capabilities_report())
        return True
    args = _typed_args(cmd.name, parts)
    text = cmd.run(CTX, args)
    if cmd.name in ("session", "new", "sessions", "load"):
        # cmd_session historique garde ses messages riches si dispo
        sub = (args.get("action") or "") if cmd.name == "session" else ""
        if cmd.name == "session" and sub in ("list", "current", "show", ""):
            cmd_session(parts[1:])
            return True
        if cmd.name == "sessions":
            cmd_session(["list"])
            return True
        if cmd.name == "new":
            cmd_session(["new", *parts[1:]])
            return True
        if cmd.name == "load" and len(parts) >= 2:
            cmd_session(["load", parts[1]])
            return True
    if cmd.name == "clear":
        make_session(None)
        console.print(f"Conversation reinitialisee \u2014 nouvelle session : [bold]{session['name']}[/bold]")
        return True
    if cmd.name == "help":
        console.print(HELP_TEXT)
        return True
    console.print(text)
    return True


def _typed_args(cmdname, parts):
    """parts[0] = nom de commande ; le reste = arguments tapes positionnels."""
    rest = parts[1:]
    if cmdname == "session":
        return {"action": rest[0] if rest else "current",
                "name": rest[1] if len(rest) > 1 else ""}
    if cmdname in ("new", "load"):
        return {"name": rest[0] if rest else ""}
    if cmdname == "model":
        return {"id": " ".join(rest)}
    return {}


class EscCanceller:
    """Double ESC pendant un appel agent = annulation propre du tour.

    - 1er ESC : state["warn"] passe a True (+ horodatage) ; le panneau Live
      l'affiche ("Appuyer encore pour annuler l'appel") via get_renderable,
      puis l'efface apres _WARN_TTL (le thread de refresh du Live s'en charge).
    - 2e ESC dans la fenetre (_WINDOW) : should_stop() devient vrai,
      stream_chat coupe la lecture SSE, run_turn leve TurnCancelled.
    - Exterieur de la fenetre : le compteur repart a zero (1er ESC a nouveau).

    IMPORTANT : ce thread ne touche JAMAIS a l'ecran (aucun live.update ici).
    Un update() depuis un thread etranger entre en collision avec le rendu
    Rich et reimprime la bordure du panneau a chaque ESC. Tout passe par
    state[] partage + get_renderable du Live.

    Parse des ESC : chaque ESC compte immediatement, sauf s'il est suivi de
    '[' ou 'O' (fleche). Un ESC seul en fin de lot attend _ESC_GAP l'octet
    suivant (fleches envoyees en morceaux par iSH) avant d'etre compte ;
    ESC ESC colles = deux appuis. Le litteral ^[ (iSH) compte aussi.

    Sans tty : thread inactif, Ctrl+C reste le moyen d'annuler.
    """

    _WINDOW = 1.5    # fenetre (s) entre les 2 ESC pour confirmer l'annulation
    _WARN_TTL = 1.5  # duree d'affichage de l'avertissement (s)
    _ESC_GAP = 0.25  # attente max (s) de la suite apres un ESC seul (iSH morcelle les sequences)

    def __init__(self, state):
        self.state = state
        self._esc_at = 0.0
        self.cancelled = False
        self._pending_esc = None
        self._seq_pending = False  # un ESC attend son octet suivant (fleche ou non)
        self._stop = None
        self._thread = None

    def should_stop(self):
        return self.cancelled

    def warn_active(self):
        return bool(self.state.get("warn") and (time.monotonic() - self.state["warn_at"] < self._WARN_TTL))

    def _press(self):
        now = time.monotonic()
        if self._esc_at and (now - self._esc_at) <= self._WINDOW:
            self.cancelled = True
            self.state["warn"] = False
        else:
            self._esc_at = now
            self.state["warn"] = True
            self.state["warn_at"] = now
        # AUCUN update() ici : le Live se rafraichit seul via get_renderable.

    def _reader(self):
        try:
            import termios
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
        except Exception:
            return  # pas de tty : inactif (Ctrl+C reste disponible)
        try:
            # cbreak (PAS setraw) : lecture instantanee + ECHO coupe, MAIS OPOST
            # conserve -> les \n de Rich restent traduits en \r\n par le terminal.
            # Avec setraw, OPOST tombe : chaque frame du Live decale d'une colonne
            # et le coin haut du Panel Agent finit hors ecran (corn perdue).
            # indices numeriques (3=lflag, 6=cc) : musl/Alpine n'expose pas LFLAG/CC.
            cbreak = termios.tcgetattr(fd)
            cbreak[3] = cbreak[3] & ~(termios.ECHO | termios.ICANON)
            cbreak[6][termios.VMIN] = 1
            cbreak[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, cbreak)
            buf = b""
            while not self._stop.is_set():
                _to = 0.08
                if self._seq_pending:
                    _to = max(0.005, min(0.08, self._ESC_GAP))
                r, _, _ = select.select([fd], [], [], _to)
                if not r:
                    if self._seq_pending:
                        # delai expire sans suite : c'etait un vrai ESC seul
                        self._seq_pending = False
                        self._press()
                        if self.cancelled:
                            break
                    continue
                try:
                    chunk = os.read(fd, 64)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                # --- parseur par lots ---
                # ESC en attente (_seq_pending) + lot commencant par '[' ou 'O'
                #   -> fleche (meme envoyee en morceaux) : avalee, NON comptee.
                # ESC en attente + lot commencant par ESC -> 1er appui confirme,
                #   le 2e ESC repart en attente (confirmation au timeout ou lot
                #   suivant) : ESC ESC colles = double appui.
                # ESC en attente + autre octet -> ESC isole confirme, lot traite.
                # Hors attente : ESC+[ / ESC+O dans le lot = fleche avalee ;
                #   ESC seul en fin de lot -> mise en attente ;
                #   ^[ litteral (iSH) = appui immediat ; Ctrl+C = annulation.
                while buf and not self.cancelled:
                    if self._seq_pending:
                        self._seq_pending = False
                        if buf[0] in (0x5b, 0x4f):
                            # fleche en morceaux : CSI/SS3 avale, ESC ignore
                            j = 1
                            while j < len(buf) and not (0x40 <= buf[j] <= 0x7e):
                                j += 1
                            buf = buf[j+1:] if j < len(buf) else b""
                            continue
                        # ESC isole (ou 1er d'une paire) : confirme
                        self._press()
                        if self.cancelled:
                            break
                        continue  # le lot est reexamine normalement
                    b0 = buf[0]
                    if b0 == 0x1b:
                        if len(buf) >= 2 and buf[1] in (0x5b, 0x4f):
                            j = 2
                            while j < len(buf) and not (0x40 <= buf[j] <= 0x7e):
                                j += 1
                            buf = buf[j+1:] if j < len(buf) else b""
                            continue
                        if len(buf) >= 2 and buf[1] == 0x1b:
                            # ESC ESC colles dans le lot : 1er compte tout de suite,
                            # 2e repart en attente (sera confirme au timeout)
                            self._press()
                            buf = buf[1:]
                            if self.cancelled:
                                break
                            self._seq_pending = True
                            continue
                        # ESC en fin de lot : attente de la suite (delai _ESC_GAP)
                        self._seq_pending = True
                        buf = buf[1:]
                        continue
                    if buf.startswith(b"^["):
                        self._press()
                        buf = buf[2:]
                        continue
                    if b0 == 0x03:  # Ctrl+C (ISIG coupe en cbreak)
                        self.cancelled = True
                        break
                    buf = buf[1:]  # toute autre touche : ignoree pendant l'appel
                if self.cancelled:
                    break
        except Exception:
            pass
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            except Exception:
                pass

    def __enter__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        if self._stop is not None:
            self._stop.set()
        return False


def _live_panel(state):
    """La boite Agent en Live : spinner + reasoning + texte recu, rafraichis en direct.

    state = dict mutable partage avec les callbacks de run_turn :
      {"reasoning": [morceaux], "content": [morceaux], "tools": [noms], "done": bool}
    Meme Panel qu'en reponse finale, mais redessine a chaque delta (Live.update).
    Compatible Rich sans Group : les lignes pendant le thinking sont un Text compose.
    """
    # state["reasoning"]/["content"] sont des snapshots REMPLACES a chaque delta
    # (cf. api.stream_chat) : le bloc Thinking est reecrit, jamais grossi en append.
    # Affichage borne aux dernieres lignes pour garder une boite de taille stable.
    if state["done"]:
        return Panel(Markdown(state["content"] or "(empty)"), title="Agent", border_style="blue")
    lines = Text()
    lines.append("Thinking...", style="bold")
    if state.get("warn") and (time.monotonic() - state.get("warn_at", 0.0) < 1.5):
        lines.append("\n")
        lines.append("Appuyer encore pour annuler l'appel", style="bold yellow")
    if state["reasoning"]:
        lines.append("\n")
        lines.append("\n".join(str(state["reasoning"]).splitlines()[-8:]), style="dim italic")
    if state["content"]:
        lines.append("\n")
        lines.append("\n".join(str(state["content"]).splitlines()[-12:]))
    if state["tools"]:
        lines.append("\n")
        lines.append(" ".join(f"[{n}]" for n in state["tools"]), style="cyan")
    # icone animee a gauche du Thinking... : vrai Spinner Rich (frames dots),
    # redessine par le Live a chaque refresh -> l'animation tourne pendant le tour.
    from rich.console import Console as _C
    spin = Spinner("dots", text=lines, style="bold")
    # hauteur bornee : le bloc Thinking est remplace en entier a chaque frame,
    # jamais appendu indéfiniment (sinon l'en-tete se reimprime en boucle).
    return Panel(spin, title="Agent", border_style="blue", height=14)


def show_last_messages(n=2):
    """Affiche les n derniers messages de la session courante (contexte au demarrage / au /load).

    Lu depuis la fin du .jsonl (par blocs) : jamais tout le fichier en memoire.
    Meme style que le reste : You pour l'utilisateur, Panel Agent pour l'assistant.
    """
    if session is None:
        return
    try:
        msgs = store.last_messages(session["name"], n)
    except Exception:
        return
    if not msgs:
        return
    for m in msgs:
        role = m.get("role", "?")
        content = m.get("content")
        if not isinstance(content, str):
            content = str(content or "")
        if role == "user":
            console.print(f"[bold green]You[/bold green] {content}")
        elif role == "assistant":
            console.print(Panel(Markdown(content or "(empty)"), title="Agent", border_style="blue"))
        elif role == "tool":
            console.print(f"[dim][tool] {content[:200]}[/dim]")
        else:
            console.print(f"[dim][{role}] {content[:200]}[/dim]")


HELP_TEXT = """[bold]Commandes disponibles :[/bold]
  /session                    Affiche la session courante
  /session list               Liste les sessions sauvegardées
  /session new [nom]          Nouvelle session (vide, ou auto-nommée)
  /session load <nom>         Charge une session sauvegardée
  /session save [nom]         Sauvegarde (sous un autre nom si précisé)
  /session delete <nom>       Supprime une session sauvegardée
  /new [nom]                  Raccourci : nouvelle session
  /sessions                   Raccourci : /session list
  /load [nom]                 Charge une session (↑/↓ si pas de nom)
  /session load [nom]         Charge une session (↑/↓ si pas de nom)
  ↑ / ↓                       Historique des commandes saisies
  /model <id>                 Change de modèle
  /capabilities               Modeles auto pour image / voix / ecoute
  /usage                      Tokens/couts detailles (cached inclus)
  clear                       Réinitialise la conversation (nouvelle session)
  exit | quit                 Quitter (la session est sauvegardée)
  /help                       Aide"""


def _read_raw_key():
    """Lit UNE touche en mode brut (termios). Retourne "up"/"down"/"enter"/"quit"/..."""
    try:
        import termios, tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            if ch == "\x1b":
                # séquence flèche : ESC [ A/B  ou  ESC O A/B (parfois lue en 3 coups)
                seq = ""
                for _ in range(2):
                    c = sys.stdin.read(1)
                    seq += c
                    if c and c.isalpha():
                        break
                if seq.endswith("A"):
                    return "up"
                if seq.endswith("B"):
                    return "down"
                return "esc"
            if ch in ("\r", "\n"):
                return "enter"
            if ch in ("\x03", "\x04"):
                return "quit"
            return ch
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        # Pas de tty brut possible : fallback ligne (readline)
        try:
            line = input()
        except (KeyboardInterrupt, EOFError):
            return "quit"
        low = line.strip()
        if low == "":
            return "enter"
        if low.lower() in ("q", "quit", "exit"):
            return "quit"
        return low


def pick_session_interactive(items):
    """Sélecteur /load sans argument, via la modale generique (tui.SelectionModal).

    ↑/↓ ou j/k naviguent, Tab passe aux boutons [OK][Delete], Entrée charge,
    q/ESC annule. "[+ Add]" cree une session vide et la charge.
    Retourne le nom choisi, ou None si annulé.
    """
    if not items:
        return None
    dic_items = []
    for it in items:
        dic_items.append({
            "label": it["name"],
            "count": ("%d msg" % it.get("count", 0)),
            "model": ((it.get("model") or "").split("/")[-1]),
            "updated_at": it.get("updated_at") or "",
            "name": it["name"],
        })

    def _on_add():
        meta = make_session(None)
        return {"label": meta["name"], "count": "0 msg",
                "model": meta.get("model") or "", "updated_at": meta.get("updated_at") or "",
                "name": meta["name"]}

    modal = SelectionModal(
        "Sessions",
        dic_items,
        actions=[Action("ok", "OK"), Action("delete", "Delete")],
        on_add=_on_add,
        show_exit=True,
        initial=0,
    )
    res = modal.run(console)
    if res is None:
        console.print("\nAnnulé.")
        return None
    act, item = res
    name = item.get("name") or item.get("label")
    if act == "delete":
        try:
            store.delete(name)
            console.print(f"Session supprimée : [bold]{name}[/bold]")
        except Exception as e:
            console.print(f"[red]{e}[/red]")
        return None
    # tout ajout via [+ Add] est deja la session courante : la retourner telle quelle
    return name

def cmd_session(args):
    """Gere `/session ...`. args = mots apres `/session`."""
    global session
    sub = args[0].lower() if args else ""
    rest = args[1] if len(args) > 1 else ""

    if sub in ("", "current", "show"):
        if session is None:
            console.print("Aucune session en cours. Cree-en une : [bold]/session new[/bold]")
            return
        console.print(
            f"Session : [bold]{session['name']}[/bold] | "
            f"{current_count()} message(s) | modele : {cfg.MODEL} | "
            f"creee : {session.get('created_at', '?')} | "
            f"mise a jour : {session.get('updated_at', '?')}"
        )
    elif sub == "list":
        items = store.list_sessions()
        if not items:
            console.print("Aucune session sauvegardee. [bold]/session new[/bold] pour commencer.")
            return
        current = session["name"] if session else None
        lines = ["[bold]Sessions sauvegardees :[/bold]"]
        for s in items:
            marker = " [green]\u25c0 courante[/green]" if s["name"] == current else ""
            lines.append(
                f"  [bold]{s['name']}[/bold]{marker} \u2014 {s['count']} msg"
                + (f" \u2014 {s['model']}" if s["model"] else "")
                + (f" \u2014 {s['updated_at']}" if s["updated_at"] else "")
            )
        console.print("\n".join(lines))
    elif sub == "new":
        try:
            meta = make_session(rest or None)
        except (ValueError, FileExistsError) as e:
            console.print(f"[red]{e}[/red]")
            return
        console.print(f"Nouvelle session : [bold]{meta['name']}[/bold] (creee, messages appends au fil de l'eau)")
    elif sub == "load":
        if not rest:
            # Sans nom : via fleches haut/bas on choisit la session a charger
            items = store.list_sessions()
            if not items:
                console.print("Aucune session sauvegardee. [bold]/session new[/bold] pour commencer.")
                return
            rest = pick_session_interactive(items)
            if not rest:
                return
        try:
            meta = load_session(rest)
        except (FileNotFoundError, ValueError) as e:
            console.print(f"[red]{e}[/red]")
            return
        console.print(
            f"Session chargee : [bold]{meta['name']}[/bold] \u2014 "
            f"{current_count()} message(s) (lus en streaming), modele : {cfg.MODEL}"
        )
        show_last_messages(2)
    elif sub == "save":
        if session is None:
            console.print("Aucune session en cours a sauvegarder.")
            return
        if rest:
            try:
                target = validate_name(rest)
            except ValueError as e:
                console.print(f"[red]{e}[/red]")
                return
            if target != session["name"]:
                if store.exists(target):
                    console.print(f"[red]La session '{target}' existe deja.[/red]")
                    return
                try:
                    store.copy(session["name"], target)
                except (FileNotFoundError, ValueError, FileExistsError) as e:
                    console.print(f"[red]{e}[/red]")
                    return
                session = store.load_meta(target)
                cfg.MODEL = session.get("model") or cfg.MODEL
                store.set_current(target)
        else:
            persist()
        console.print(f"Session sauvegardee : [bold]{session['name']}[/bold]")
    elif sub == "delete":
        if not rest:
            console.print("Usage : [bold]/session delete <nom>[/bold]")
            return
        try:
            store.delete(rest)
        except (FileNotFoundError, ValueError) as e:
            console.print(f"[red]{e}[/red]")
            return
        deleted = validate_name(rest)
        console.print(f"Session supprimee : [bold]{deleted}[/bold]")
        if session is not None and session["name"] == deleted:
            make_session(None)  # jamais de session courante a None : le prochain tour repart sur une neuve
            console.print(f"Nouvelle session courante : [bold]{session['name']}[/bold]")
    elif sub == "help":
        console.print(HELP_TEXT)
    else:
        console.print(f"Sous-commande inconnue : {sub}. Tape [bold]/help[/bold].")


def cmd_usage():
    """Detailed tokens / costs table (journal re-read line by line).

    Shows: totals, cached, prompt vs completion, by model, by kind,
    last call and context window. The journal is never loaded in full
    (usage.iter_rows() streaming).
    Styles are explicit (inherited foreground on the terminal background,
    visible cyan borders/headers) to avoid black-on-black on iSH.
    """
    d = usage_mod.detail()
    _TKW = dict(show_lines=True, header_style="bold cyan",
                border_style="cyan", title_style="bold cyan", style="none")
    table = Table(title="OpenRouter usage (journal)", **_TKW)
    table.add_column("Metric", style="none")
    table.add_column("Value", justify="right", style="none")
    if not d["calls"]:
        table.add_row("Calls", "0")
        table.add_row("Note", "no calls journaled yet")
        console.print(table)
        return
    table.add_row("Calls", f"{d['calls']}")
    table.add_row("Tokens processed (\u2193in + \u2191out)", f"{d['tokens']}")
    table.add_row("  \u2193 input (prompt)", f"{d['prompt']}")
    table.add_row("  \u2191 output (completion)", f"{d['completion']}")
    table.add_row("  of which cached", f"{d['cached']}")
    table.add_row("Total cost", f"{d['cost']:.4f}$")
    if d["estimated"]:
        table.add_row("Estimated calls", f"{d['estimated']}")
    last = d.get("last") or {}
    if last:
        table.add_row("Last reply (\u2191 output)", f"\u2193{int(last.get('prompt_tokens') or 0)} \u2191{int(last.get('completion_tokens') or 0)} ({float(last.get('cost') or 0):.4g}$)")
        table.add_row("  cached (last call)", f"{int(last.get('cached_tokens') or 0)}")
        win = usage_mod.context_window(last.get("model") or cfg.MODEL)
        used = int(last.get("prompt_tokens") or 0) + int(last.get("completion_tokens") or 0)
        if win:
            table.add_row("Context Window", f"{usage_mod.fmt_k(used)}/{usage_mod.fmt_k(win)}")
        table.add_row("  model", str(last.get("model") or ""))
        table.add_row("  at (UTC)", str(last.get("ts") or ""))
    console.print(table)

    def _breakdown(title, bucket):
        if not bucket:
            return
        t2 = Table(title=title, header_style="bold cyan",
                   border_style="cyan", title_style="bold cyan", style="none")
        t2.add_column("Key", style="none")
        t2.add_column("Calls", justify="right", style="none")
        t2.add_column("\u2193in / \u2191out", justify="right", style="none")
        t2.add_column("Cached", justify="right", style="none")
        t2.add_column("Cost", justify="right", style="none")
        for key in sorted(bucket, key=lambda k: bucket[k]["tokens"], reverse=True):
            b = bucket[key]
            t2.add_row(str(key), str(b["calls"]), f"{b['prompt']}/{b['completion']}",
                       f"{b['cached']}", f"{b['cost']:.4f}$")
        console.print(t2)

    _breakdown("By model", d["by_model"])
    _breakdown("By kind", d["by_kind"])


# --- Demarrage : reprendre la derniere session, sinon en creer une ---
# load_session ne lit que la meta ; les messages restent sur disque.
session = None
_last = store.get_current()
if _last:
    try:
        load_session(_last)
        console.print(f"Session reprise : [bold]{session['name']}[/bold] ({current_count()} message(s))")
        show_last_messages(2)
    except (FileNotFoundError, ValueError) as e:
        console.print(f"[yellow]Derniere session illisible ({e}), nouvelle session.[/yellow]")
        make_session(None)
else:
    make_session(None)

_boot_stop.set()
_boot_done()
console.print(
    Panel.fit(
        f"Model: {cfg.MODEL} | Session: {session['name']} | /new | /help | exit",
        border_style="cyan",
    )
)

while True:
    try:
        # Prompt : label DANS input(), avec marqueurs readline \001/\002 autour des
        # ANSI (sinon readline les compte comme visibles -> wrap casse). Imprimer le
        # label AVANT input() vide ne marche pas : readline se croit en colonne 0 et
        # efface le label des la 1ere frappe. Pas de \n non plus (meme raison).
        console.print()
        _prompt = "\001\x1b[1;32m\002You\001\x1b[0m\002 "
        try:
            q = _read_prompt_line(_prompt)
        except EOFError:
            raise
        _history_add(q)
        if not q:
            continue
        low = q.lower()
        if low in ("exit", "quit"):
            persist()
            _history_save()
            _paste_off()
            break
        if low in ("help", "/help"):
            console.print(HELP_TEXT)
            continue
        # Slash-commandes factorisees (commands.py) : tapees ET outils du modele.
        # exit/help/clear sont dans le registre ; exit doit quitter la boucle.
        if low in ("exit", "quit"):
            persist()
            _history_save()
            break
        if low == "clear":
            _ = COMMANDS.get("clear").run(CTX, {})
            console.print(f"Conversation reinitialisee \u2014 nouvelle session : [bold]{session['name']}[/bold]")
            continue
        if run_slash(q):
            continue
        if session is None:
            make_session(None)
        # 1) le message user part DIRECTEMENT sur disque (une ligne appendee).
        store.append_message(session["name"], {"role": "user", "content": q})
        # 2) tour en streaming (reseau + disque) : la MEME boite Agent, en Live,
        #    se rafraichit pendant le thinking (spinner + reasoning + deltas en direct).
        #    Le thinking n'est pas bloque : il s'affiche dans la boite au fil des deltas,
        #    et la reponse finale reste dans la meme boite (plus de Panel separe a la fin).
        # reasoning/content = SNAPSHOTS remplaces a chaque delta (pas appendus) :
        # le bloc Thinking se reecrit dans la meme boite, borne aux dernieres lignes.
        state = {"reasoning": "", "content": "", "tools": [], "done": False, "warn": False, "warn_at": 0.0}
        esc = EscCanceller(state)

        # Le Live se rafraichit SEUL (thread interne) en relisant state :
        # aucun update() depuis le thread clavier ni depuis les callbacks,
        # ce qui supprimait les reimpressions de bordure a chaque ESC.
        def _on_delta(txt):
            state["content"] = txt  # snapshot recu : on REMPLACE, on n'append pas

        def _on_reasoning(txt):
            state["reasoning"] = txt

        def _on_tool(nom):
            state["tools"].append(nom)

        _usage_rows = []

        def _on_usage(row):
            _usage_rows.append(row)

        cancelled = False
        try:
            with Live(console=console, refresh_per_second=8, transient=False,
                      get_renderable=lambda: _live_panel(state)) as live:
                with esc:
                    try:
                        reply = run_turn(
                            cfg.MODEL,
                            session["name"],
                            store=store,
                            on_delta=_on_delta,
                            on_reasoning=_on_reasoning,
                            on_tool=_on_tool,
                            should_stop=esc.should_stop,
                            on_usage=_on_usage,
                            ctx=CTX,
                        )
                    except TurnCancelled:
                        cancelled = True
                state["done"] = True
                live.refresh()
        except TurnCancelled:
            cancelled = True
        except Exception:
            # exception pendant un outil notamment : l'assistant deja appendu
            # peut etre orphelin -> sanitize (couvre user orphelin + queues
            # incomplete tool_call), puis truncate_last_if_user en filet.
            store.sanitize(session["name"])
            store.truncate_last_if_user(session["name"])
            raise
        if cancelled:
            # double ESC : sanitize retire le user orphelin ET tout assistant
            # a tool_calls incomplet laisse par l'annulation en boucle d'outils.
            store.sanitize(session["name"])
            store.truncate_last_if_user(session["name"])
            console.print("[yellow]Appel annule.[/yellow]")
            persist()
            continue
        # ligne couts/tokens de ce tour (journalisee par loop/media, cf. usage.py)
        if _usage_rows:
            _tot = usage_mod.totals()
            console.print("[dim]%s[/dim]" % usage_mod.format_usage_line(
                _usage_rows[-1], _tot, cfg.MODEL))
        # 3) seule la meta est flushsee (une ligne _meta_update ajoutee au .jsonl).
        persist()
    except (KeyboardInterrupt, EOFError):
        try:
            persist()
        except Exception:
            pass
        _history_save()
        _paste_off()
        break
    except Exception as e:
        console.print(f"[bold red]Error:[/bold red] {e}")
