"""Modale de selection generique pour la TUI (Rich + termios, aucun framework).

C'est LE widget reutilisable demande : une liste ou l'on tape/clique un element,
avec des boutons optionnels a droite de chaque ligne (OK / Edit / Delete par
exemple) et des boutons en haut de liste ([+ Add] [Exit] par defaut).

Principes repris des bugs deja fixes dans l'agent :
- Rendu en REMPLACEMENT : get_renderable reconstruit un snapshot complet a
  chaque frame (Live Rich), hauteur FIXE bornee -> jamais d'append qui
  reimprime l'en-tete du panneau. Texte = premier plan herite du terminal
  (style "none"), bordures/en-tetes cyan explicites : pas de noir sur noir.
- Clavier en cbreak (indices numeriques termios pour musl/Alpine) qui garde
  OPOST : les LF de Rich restent traduits en CRLF, la boite ne derive pas.
  Parseur par lots : fleches CSI/SS3 (memes envoyees en morceaux par iSH)
  avalees, ESC seul confirme apres _ESC_GAP, ESC litteral /^[ compte aussi.
- Aucun update() depuis un thread etranger : seul le Live se rafraichit.

API usage :
    modal = SelectionModal(title="Sessions", items=[...], actions=[...],
                           on_add=..., show_add=True, show_exit=True)
    result = modal.run(console)   # -> (action, item) ou None (Exit/ESC/q)

Chaque item : dict avec "label" (+ champs libres) ou objet avec .session_name.
Chaque action : ("ok", "OK") / Action cle/label/callback dediee.
Navigation : up/down ou j/k, Tab ou fleches gauche/droite pour basculer
liste <-> boutons de la ligne, Entree = activer, a = Add (si affiche),
x/Echap/q = Exit. Chiffres = saut direct a la ligne.
"""
import select
import sys
import time

try:
    import termios
except Exception:  # pragma: no cover
    termios = None

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.text import Text


class Action:
    """Un bouton de ligne (a droite) ou d'en-tete."""

    def __init__(self, key, label, callback=None, style="bold cyan"):
        self.key = key
        self.label = label
        self.callback = callback
        self.style = style


def _item_label(item):
    if isinstance(item, dict):
        return str(item.get("label") or item.get("name") or item.get("title") or item)
    return str(getattr(item, "label", None) or getattr(item, "name", None) or item)


def _item_sub(item):
    if isinstance(item, dict):
        parts = []
        for k in ("count", "model", "updated_at", "meta", "detail"):
            if item.get(k):
                parts.append(str(item[k]))
        return " -- ".join(parts)
    return ""


def _read_keys(fd, stop_evt):
    """Generateur de touches normalisees depuis un fd en cbreak.

    Yield : "up"|"down"|"left"|"right"|"enter"|"esc"|"tab"|"backspace"|
    "ctrl_c"| un caractere (str) | "noop" (timeout).
    Parseur par lots (comme EscCanceller) : fleches en morceaux gerees.
    """
    ESC_GAP = 0.25
    seq_pending = False
    buf = b""
    while not stop_evt.is_set():
        timeout = 0.08
        r, _, _ = select.select([fd], [], [], timeout)
        if not r:
            if seq_pending:
                seq_pending = False
                yield "esc"
            continue
        try:
            import os
            chunk = os.read(fd, 64)
        except OSError:
            return
        if not chunk:
            return
        buf += chunk
        while buf:
            if seq_pending:
                seq_pending = False
                if buf[0] in (0x5b, 0x4f):  # '[' ou 'O' : fleche complete(e)
                    j = 1
                    while j < len(buf) and not (0x40 <= buf[j] <= 0x7e):
                        j += 1
                    seq = buf[1:j]
                    yield {b"A": "up", b"B": "down", b"C": "right", b"D": "left"}.get(seq[-1:], "noop") if seq else "noop"
                    buf = buf[j+1:] if j < len(buf) else b""
                    continue
                yield "esc"
                continue  # le lot est reexamine normalement
            b0 = buf[0]
            if b0 == 0x1b:
                if len(buf) >= 2 and buf[1] in (0x5b, 0x4f):
                    j = 2
                    while j < len(buf) and not (0x40 <= buf[j] <= 0x7e):
                        j += 1
                    seq = buf[2:j] if j > 2 else buf[1:2]
                    # CSI puis inacheve : on attend la suite (morceaux iSH)
                    if j >= len(buf):
                        seq_pending = True
                        buf = b""
                        break
                    yield {b"A": "up", b"B": "down", b"C": "right", b"D": "left"}.get(buf[j:j+1], "noop")
                    buf = buf[j+1:]
                    continue
                if len(buf) >= 2 and buf[1] == 0x1b:
                    yield "esc"
                    buf = buf[1:]
                    continue
                seq_pending = True
                buf = buf[1:]
                continue
            if buf.startswith(b"^["):
                yield "esc"
                buf = buf[2:]
                continue
            if b0 == 0x03:
                yield "ctrl_c"; buf = buf[1:]; continue
            if b0 in (0x0d, 0x0a):
                yield "enter"; buf = buf[1:]; continue
            if b0 == 0x09:
                yield "tab"; buf = buf[1:]; continue
            if b0 in (0x7f, 0x08):
                yield "backspace"; buf = buf[1:]; continue
            # caractere simple (utf-8 minimal : 1 a 4 octets)
            if b0 < 0x80:
                yield chr(b0); buf = buf[1:]; continue
            n = 2 if b0 >= 0xc0 else 3 if b0 >= 0xe0 else 4 if b0 >= 0xf0 else 1
            if len(buf) < n:
                break
            try:
                yield buf[:n].decode("utf-8")
            except Exception:
                yield "noop"
            buf = buf[n:]


class SelectionModal:
    """Liste + boutons a droite + [Add]/[Exit] en entete. Reutilisable partout.

    Parametres optionnels (chacun peut etre desactive) :
      actions       : liste d'Action ou de couples (key,label) a droite des lignes.
                      Defaut : [("ok","OK")]. Passer [] pour aucun bouton.
      show_add/add_label/on_add : bouton [+] en tete (defaut affiche si on_add).
      show_exit/on_exit         : bouton [Exit] en tete (defaut affiche).
      multi         : False (defaut) = un seul choix ; True = toggling entree (TODO futur).
      filterable    : True = frappe = filtre texte (defaut False : j/k naviguent).
    """

    def __init__(self, title, items, actions=None, on_add=None, on_exit=None,
                 show_add=None, show_exit=True, add_label="[+ Add]",
                 exit_label="[Exit]", initial=0, empty_text="(empty)",
                 filterable=False, height=None):
        self.title = title
        self.items = list(items or [])
        if actions is None:
            actions = [Action("ok", "OK")]
        self.actions = [a if isinstance(a, Action) else Action(a[0], a[1]) for a in actions]
        self.on_add = on_add
        self.on_exit = on_exit
        self.show_add = (on_add is not None) if show_add is None else show_add
        self.show_exit = show_exit
        self.add_label = add_label
        self.exit_label = exit_label
        self.initial = initial
        self.empty_text = empty_text
        self.filterable = filterable
        self.height = height
        # etat (snapshot remplace a chaque frame, jamais appendu)
        self.idx = max(0, min(initial, len(self.items) - 1)) if self.items else 0
        self.focus = "list"  # "list" | "actions" | "header-add" | "header-exit"
        self.act_idx = 0
        self.query = ""
        self.result = None  # (action_key, item) une fois choisi

    # -- vue des items filtrees --------------------------------------------
    def _visible(self):
        if not self.query:
            return list(enumerate(self.items))
        q = self.query.lower()
        return [(i, it) for i, it in enumerate(self.items) if q in _item_label(it).lower()]

    def _clamp(self):
        vis = self._visible()
        if not vis:
            self.idx = 0
            return
        pos = [i for i, _ in vis].index(self.idx) if self.idx in [i for i, _ in vis] else 0
        self.idx = vis[pos][0]

    # -- rendu (snapshot complet, bornee) -----------------------------------
    def render(self, width=None):
        vis = self._visible()
        lines = []
        # entete : boutons Add / Exit alignes a droite du titre sont dans le Panel title ;
        # ici on met une ligne d'actions visible au-dessus de la liste.
        head = Text()
        if self.show_add:
            st = "bold green" if self.focus == "header-add" else "green"
            head.append(self.add_label + "  ", style=st)
        if self.show_exit:
            st = "bold red" if self.focus == "header-exit" else "red"
            head.append(self.exit_label, style=st)
        if head.plain.strip():
            lines.append(head)
            lines.append(Text(""))
        if not vis:
            lines.append(Text(self.empty_text, style="dim"))
            if self.query:
                lines.append(Text("filter: %s" % self.query, style="dim"))
        else:
            for pos, (orig_i, item) in enumerate(vis):
                label = _item_label(item)
                sub = _item_sub(item)
                sel = (orig_i == self.idx)
                t = Text()
                t.append("\u25b6 " if sel else "  ", style="bold green" if sel else "none")
                t.append(("[%d] " % (pos + 1)), style="dim")
                t.append(label, style="bold" if sel else "none")
                if sub:
                    t.append("  --  " + sub, style="dim")
                if self.actions:
                    t.append("   ")
                    for ai, act in enumerate(self.actions):
                        active = sel and self.focus == "actions" and ai == self.act_idx
                        btn = "[%s]" % act.label
                        t.append(btn, style=("reverse bold" if active else act.style))
                        if ai < len(self.actions) - 1:
                            t.append(" ")
                lines.append(t)
        # pied d'aide (toujours la meme place : hauteur stable)
        help_t = Text("up/down ou j/k: ligne  Tab ou <-/->: boutons  Enter: valider  "
                      + ("a: Add  " if self.show_add else "") + "q/Echap: Exit", style="dim")
        lines.append(Text(""))
        lines.append(help_t)
        if self.filterable and self.query:
            lines.append(Text("filter: %s_" % self.query, style="cyan"))
        body = Text("\n".join(l.plain for l in lines)) if lines else Text("")
        panel_kwargs = dict(title=self.title, border_style="cyan", style="none")
        if self.height:
            panel_kwargs["height"] = self.height
        elif lines:
            panel_kwargs["height"] = min(max(len(lines) + 2, 6), 20)
        return Panel(body, **panel_kwargs)

    # -- boucle principale ---------------------------------------------------
    def run(self, console=None):
        """Affiche la modale et attend un choix. Rend (action, item) ou None."""
        console = console or Console()
        if termios is None or not sys.stdin.isatty():
            return self._fallback(console)
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        cbreak = termios.tcgetattr(fd)
        cbreak[3] = cbreak[3] & ~(termios.ECHO | termios.ICANON)
        cbreak[6][termios.VMIN] = 1
        cbreak[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, cbreak)
        import threading
        stop = threading.Event()
        try:
            with Live(console=console, refresh_per_second=12, transient=False,
                      get_renderable=lambda: self.render()) as live:
                self._clamp()
                for key in _read_keys(fd, stop):
                    if self._handle_key(key):
                        break
                    live.refresh()
                if self.result is not None:
                    act, item = self.result
                    # action dediee par bouton de ligne ?
                    for a in self.actions:
                        if a.key == act and a.callback is not None:
                            try:
                                a.callback(item)
                            except Exception:
                                pass
                            break
        finally:
            stop.set()
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        return self.result

    def _fallback(self, console):
        """Sans tty : liste numerotee + input() (comportement historique)."""
        vis = self._visible()
        console.print("[bold cyan]%s[/bold cyan]" % self.title)
        for pos, (orig_i, item) in enumerate(vis):
            console.print("  [%d] %s" % (pos + 1, _item_label(item)))
        try:
            ans = input("Choice (number, Enter=first, q=cancel): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if ans in ("", "q", "quit", "exit"):
            if ans == "":
                if vis:
                    return ("ok", vis[0][1])
                return None
            return None
        if ans.isdigit():
            n = int(ans)
            if 1 <= n <= len(vis):
                return ("ok", vis[n-1][1])
        return None

    # -- touches --------------------------------------------------------------
    def _handle_key(self, key):
        """Retourne True si la modale doit se fermer."""
        vis = self._visible()
        if key in ("ctrl_c",):
            self.result = None
            return True
        if key in ("esc", "q"):
            if self.focus == "actions":
                self.focus = "list"
                return False
            if self.query:
                self.query = ""
                self._clamp()
                return False
            self.result = None
            if self.on_exit:
                try:
                    self.on_exit()
                except Exception:
                    pass
            return True
        if key in ("up", "k") and not self.filterable:
            self._move(-1)
            return False
        if key in ("down", "j") and not self.filterable:
            self._move(1)
            return False
        if key == "tab":
            self._cycle_focus()
            return False
        if key in ("left", "right"):
            if self.focus == "actions" and self.actions:
                delta = 1 if key == "right" else -1
                self.act_idx = (self.act_idx + delta) % len(self.actions)
                return False
            self._cycle_focus()
            return False
        if key == "a" and self.show_add and self.focus in ("list", "header-add"):
            self.focus = "header-add"
            self._activate_header()
            return False
        if key == "enter":
            return self._activate(vis)
        if key == "backspace" and self.filterable:
            self.query = self.query[:-1]
            self._clamp()
            return False
        if self.filterable and len(key) == 1 and key.isprintable():
            self.query += key
            self._clamp()
            return False
        if len(key) == 1 and key.isdigit():
            vis2 = self._visible()
            n = int(key)
            if 1 <= n <= len(vis2):
                self.idx = vis2[n-1][0]
                self.focus = "list"
            return False
        if key in ("e",) and self.focus == "list":
            # raccourci clavier vers le bouton Edit s'il existe
            for ai, a in enumerate(self.actions):
                if a.key == "edit":
                    self.act_idx = ai
                    self.focus = "actions"
                    return self._activate(vis)
            return False
        if key in ("d",) and self.focus == "list":
            for ai, a in enumerate(self.actions):
                if a.key == "delete":
                    self.act_idx = ai
                    self.focus = "actions"
                    return self._activate(vis)
            return False
        if key in ("x",) and self.focus == "list":
            return self._activate(vis) if False else False
        return False

    def _move(self, delta):
        vis = self._visible()
        if not vis:
            return
        positions = [i for i, _ in vis]
        try:
            pos = positions.index(self.idx)
        except ValueError:
            pos = 0
        pos = (pos + delta) % len(positions)
        self.idx = positions[pos]

    def _cycle_focus(self):
        order = ["list"]
        if self.actions:
            order.append("actions")
        if self.show_add:
            order.append("header-add")
        if self.show_exit:
            order.append("header-exit")
        try:
            i = order.index(self.focus)
        except ValueError:
            i = 0
        self.focus = order[(i + 1) % len(order)]

    def _activate_header(self):
        if self.focus == "header-add" and self.on_add is not None:
            try:
                new_item = self.on_add()
            except Exception:
                new_item = None
            if new_item is not None:
                self.items.append(new_item)
                self.idx = len(self.items) - 1
        elif self.focus == "header-exit":
            self.result = None
            if self.on_exit:
                try:
                    self.on_exit()
                except Exception:
                    pass

    def _activate(self, vis):
        if self.focus == "header-add":
            self._activate_header()
            return False
        if self.focus == "header-exit":
            self.result = None
            if self.on_exit:
                try:
                    self.on_exit()
                except Exception:
                    pass
            return True
        if not vis:
            return False
        item = self.items[self.idx] if self.idx < len(self.items) else vis[0][1]
        if self.focus == "actions" and self.actions:
            act = self.actions[self.act_idx]
            self.result = (act.key, item)
            return True
        # defaut : bouton "ok" s'il existe, sinon le 1er bouton, sinon ok implicite
        key = "ok"
        for a in self.actions:
            if a.key == "ok":
                key = "ok"
                break
        else:
            if self.actions:
                key = self.actions[0].key
        self.result = (key, item)
        return True


def pick_modal(console, title, items, actions=None, on_add=None, **kw):
    """Raccourci : SelectionModal(...).run(console)."""
    return SelectionModal(title, items, actions=actions, on_add=on_add, **kw).run(console)
