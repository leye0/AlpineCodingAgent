#!/usr/bin/env python3
"""Lance sur TON iPhone/iSH : affiche en hex ce que le terminal envoie
quand tu tapes ESC (et les fleches). Ctrl+C ou 'q' pour quitter.
Usage : python3 probe_esc.py
Ensuite : tape ESC 3-4 fois, fleche haut, puis colle-moi la sortie ici.
"""
import os, sys, time, select
def main():
    try:
        import termios
        fd = sys.stdin.fileno(); old = termios.tcgetattr(fd)
    except Exception as e:
        print("pas de tty:", e); return
    new = termios.tcgetattr(fd)
    new[3] = new[3] & ~(termios.ECHO | termios.ICANON)  # cbreak, OPOST garde
    new[6][termios.VMIN] = 1; new[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, new)
    print("PROBE ESC — tape ESC plusieurs fois, fleches, puis Ctrl+C")
    print("chaque frappe -> octets hex + nombre d'octets, horodates")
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
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
if __name__ == '__main__':
    main()
