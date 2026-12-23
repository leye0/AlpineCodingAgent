#!/usr/bin/env python3
"""PROBE TOUCH #2 — lance sur TON iPhone/iSH.

Il active le mouse reporting SGR comme la modale, et pour chaque tap :
  - horodatage + octets hex (comme avant)
  - coords decodees (x, y, bouton, press/release)
  - largeur/hauteur reelles de la Console Rich
  - le dessin du Panel (8 lignes) pour comparer avec la ligne tapee

Usage : python3 probe_touch.py   (Ctrl+C ou touche q pour quitter)
Tapote une ligne precise du dessin, puis colle-moi la sortie ici.
"""
import os, sys, time, select
def main():
    try:
        import termios
        fd = sys.stdin.fileno(); old = termios.tcgetattr(fd)
    except Exception as e:
        print("pas de tty:", e); return
    new = termios.tcgetattr(fd)
    new[3] = new[3] & ~(termios.ECHO | termios.ICANON)
    new[6][termios.VMIN] = 1; new[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, new)
    sys.stdout.write("\x1b[?1000h\x1b[?1006h"); sys.stdout.flush()
    try:
        from rich.console import Console
        c = Console()
        print(f"Console Rich: width={c.width} height={c.height} is_terminal={c.is_terminal}")
    except Exception as e:
        print("Rich KO:", e)
    print("--- dessin de reference (lignes du Panel) ---")
    print(" 1|╭── Sessions ──[+ New] [Exit]──╮")
    print(" 2|│ [+ New]  [Exit]              │")
    print(" 3|│                              │")
    print(" 4|│ > [1] alpha      [OK][Delete]│")
    print(" 5|│   [2] beta       [OK][Delete]│")
    print(" 6|│                              │")
    print(" 7|│ up/down... q/Exit            │")
    print(" 8|╰──────────────────────────────╯")
    print("Tapote, par ex., la ligne [2] beta : dis-moi ce que le probe affiche.")
    t0 = time.time()
    try:
        while True:
            r, _, _ = select.select([fd], [], [], 0.2)
            if not r:
                continue
            data = os.read(fd, 64)
            if not data:
                break
            if data == b'q':
                print("quit (touche q)"); break
            line = f"+{time.time()-t0:6.2f}s len={len(data):2d} hex={data.hex(' ')} repr={data!r}"
            # decode SGR si present
            import re
            m = re.search(rb'\x1b\[<(\d+);(\d+);(\d+)([Mm])', data)
            if m:
                b, x, y, fin = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4).decode()
                kind = "press" if fin == "M" else "release"
                line += f"  => SGR bouton={b} x={x} y={y} {kind}"
            print(line)
    except KeyboardInterrupt:
        print("\ninterrompu.")
    finally:
        try:
            sys.stdout.write("\x1b[?1006l\x1b[?1000l"); sys.stdout.flush()
        except Exception:
            pass
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
if __name__ == '__main__':
    main()
