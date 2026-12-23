#!/usr/bin/env python3
"""Lance sur TON iPhone/iSH : active le mouse reporting SGR puis affiche
en hex ce que le terminal envoie quand tu TAPOTES l'ecran / tapes ESC.
Usage : python3 probe_touch.py   (Ctrl+C ou touche q pour quitter)
Tapote 3-4 fois sur les lignes, puis colle-moi la sortie ici.
Si rien ne sort au touch : iSH ne transmet pas les tapes au programme
(limite iSH) -> on restera au clavier/flèches.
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
    print("PROBE TOUCH — tapote l'ecran, ESC, fleches. Ctrl+C ou q pour quitter.")
    print("chaque frappe/clic -> horodatage + octets hex + repr")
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
            print(f"+{time.time()-t0:6.2f}s len={len(data):2d} hex={data.hex(' ')} repr={data!r}")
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
