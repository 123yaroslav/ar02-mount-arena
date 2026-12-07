#!/usr/bin/env python3
"""Запись работы команды в терминале в файл asciicast v2.

scripts/record_cast.py docs/demo-remote.cast -- skill/tests/remote/demo.py

Команда идет в псевдотерминале, поэтому цвета и строки прогресса те же, что на экране.
Файл это текст, по строке JSON на каждый вывод с временем от старта. Его проигрывает
asciinema play, а scripts/cast_to_video.py делает из него видео.
"""
import codecs
import fcntl
import json
import os
import pty
import struct
import sys
import termios
import time

out = sys.argv[1]
cmd = sys.argv[sys.argv.index("--") + 1:]
cols, rows = int(os.environ.get("COLS", 150)), int(os.environ.get("ROWS", 40))
pid, fd = pty.fork()
if pid == 0:
    os.environ.update(TERM="xterm-256color", COLUMNS=str(cols), LINES=str(rows))
    os.execvp(cmd[0], cmd)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
decode = codecs.getincrementaldecoder("utf-8")("replace")
t0 = time.time()
with open(out, "w") as f:
    f.write(json.dumps({"version": 2, "width": cols, "height": rows, "timestamp": int(t0),
                        "env": {"TERM": "xterm-256color"}, "command": " ".join(cmd)}, ensure_ascii=False) + "\n")
    while True:
        try:
            data = os.read(fd, 65536)
        except OSError:
            break
        if not data:
            break
        text = decode.decode(data)
        f.write(json.dumps([round(time.time() - t0, 3), "o", text], ensure_ascii=False) + "\n")
        f.flush()
        sys.stdout.write(text)
        sys.stdout.flush()
_, status = os.waitpid(pid, 0)
sys.exit(os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else status >> 8)
