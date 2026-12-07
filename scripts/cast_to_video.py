#!/usr/bin/env python3
"""Видео из записи терминала asciicast v2, которую пишет scripts/record_cast.py.

uv run python scripts/cast_to_video.py docs/demo-remote.cast docs/demo-remote.mp4 \
    --title "Папка на ноутбуке, агент на сервере" --gif docs/demo-remote.gif

Нужны Pillow и ffmpeg. Экран рисуется шрифтом Menlo, кадры идут в ffmpeg по трубе.

Время сжато, иначе смотреть три минуты ожидания. Пауза без вывода длиннее --max-gap
секунд показывается как --max-gap. Строки, которые подходят под --fast, это счетчик
ожидания, они идут в --fast-factor раз быстрее. Перед каждым новым разделом кадр стоит
--section-pause секунд. Настоящее время от старта написано в шапке кадра, и сам вывод
тоже содержит настоящие секунды.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess

from PIL import Image, ImageDraw, ImageFont

BG, BAR = (15, 17, 21), (28, 32, 40)
FG, DIM, WHITE = (214, 218, 224), (128, 134, 146), (255, 255, 255)
COLORS = {30: (90, 96, 108), 31: (255, 107, 107), 32: (76, 195, 138), 33: (229, 192, 123),
          34: (97, 175, 239), 35: (198, 120, 221), 36: (92, 200, 232), 37: FG}
ESC = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z])")


class Screen:
    """Терминал в объеме, который нужен выводу демо. Строки, возврат каретки, цвета, стирание до конца строки."""

    def __init__(self, cols: int) -> None:
        self.cols = cols
        self.lines: list[list[tuple[str, tuple]]] = [[]]
        self.row = self.col = 0
        self.style = (FG, False)

    def _put(self, ch: str) -> None:
        if self.col >= self.cols:
            self._newline()
        line = self.lines[self.row]
        while len(line) < self.col:
            line.append((" ", (FG, False)))
        if self.col < len(line):
            line[self.col] = (ch, self.style)
        else:
            line.append((ch, self.style))
        self.col += 1

    def _newline(self) -> None:
        self.row += 1
        self.col = 0
        if self.row >= len(self.lines):
            self.lines.append([])

    def _sgr(self, params: str) -> None:
        color, bold = self.style
        dim = color == DIM
        for code in [int(p) if p else 0 for p in params.split(";")] or [0]:
            if code == 0:
                color, bold, dim = FG, False, False
            elif code == 1:
                bold = True
            elif code == 2:
                dim = True
            elif code == 22:
                bold, dim = False, False
            elif code in COLORS:
                color = COLORS[code]
            elif code == 39:
                color = FG
        if dim and color == FG:
            color = DIM
        self.style = (color, bold)

    def feed(self, text: str) -> None:
        pos = 0
        while pos < len(text):
            ch = text[pos]
            if ch == "\x1b":
                m = ESC.match(text, pos)
                if m:
                    if m.group(2) == "m":
                        self._sgr(m.group(1))
                    elif m.group(2) == "K":
                        del self.lines[self.row][self.col:]
                    pos = m.end()
                    continue
                pos += 1
            elif ch == "\n":
                self._newline()
                pos += 1
            elif ch == "\r":
                self.col = 0
                pos += 1
            elif ch == "\t":
                for _ in range(8 - self.col % 8):
                    self._put(" ")
                pos += 1
            elif ch < " ":
                pos += 1
            else:
                self._put(ch)
                pos += 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cast")
    ap.add_argument("out")
    ap.add_argument("--title", default="")
    ap.add_argument("--gif", help="еще и GIF для README")
    ap.add_argument("--max-gap", type=float, default=1.2)
    ap.add_argument("--fast", default="еще работает", help="вывод с этим текстом это счетчик ожидания")
    ap.add_argument("--fast-factor", type=float, default=8.0)
    ap.add_argument("--section", default="== ", help="перед строкой с этим текстом кадр задерживается, чтобы успеть прочитать")
    ap.add_argument("--section-pause", type=float, default=2.5)
    ap.add_argument("--fps", type=int, default=10)
    ap.add_argument("--font-size", type=int, default=20)
    ap.add_argument("--hold", type=float, default=4.0, help="сколько секунд держать последний кадр")
    a = ap.parse_args()

    rows_in = [json.loads(line) for line in open(a.cast)]
    head, events = rows_in[0], [e for e in rows_in[1:] if e[1] == "o"]
    cols, rows = head["width"], head["height"]
    regular = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", a.font_size, index=0)
    bold = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", a.font_size, index=1)
    small = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", a.font_size - 3, index=0)
    cw = regular.getlength("M")
    lh = int(a.font_size * 1.3)
    pad, bar = 24, 46
    width = int(cols * cw + 2 * pad + 1) // 2 * 2
    height = (bar + rows * lh + pad) // 2 * 2

    # время видео для каждого события
    timeline, vt, prev = [], 1.0, 0.0
    for t, _kind, text in events:
        gap = t - prev
        gap = gap / a.fast_factor if a.fast and a.fast in text else min(gap, a.max_gap)
        if a.section and a.section in text and timeline:
            gap = max(gap, a.section_pause)
        vt += gap
        timeline.append((vt, t, text))
        prev = t
    total = vt + a.hold
    saved = events[-1][0] - (vt - 1.0)

    screen = Screen(cols)
    screen.feed(f"\x1b[2m$ {head.get('command', '')}\x1b[0m\r\n")

    def render(real: float) -> bytes:
        img = Image.new("RGB", (width, height), BG)
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, width, bar], fill=BAR)
        d.text((pad, 11), a.title, font=bold, fill=WHITE)
        clock = f"настоящее время от старта {int(real) // 60}:{int(real) % 60:02d}   паузы сокращены"
        d.text((width - pad - small.getlength(clock), 14), clock, font=small, fill=DIM)
        first = max(0, screen.row - rows + 1)
        for i, line in enumerate(screen.lines[first:first + rows]):
            x, y, run, style = pad, bar + 8 + i * lh, "", None
            for col, (ch, st) in enumerate(line + [("", None)]):
                if st != style:
                    if run.strip() and style:
                        d.text((x, y), run, font=bold if style[1] else regular, fill=WHITE if style[1] and style[0] == FG else style[0])
                    x, run, style = pad + col * cw, "", st
                run += ch
        return img.tobytes()

    ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
                           "-r", str(a.fps), "-i", "-", "-c:v", "libx264", "-preset", "medium", "-crf", "22",
                           "-pix_fmt", "yuv420p", "-movflags", "+faststart", a.out], stdin=subprocess.PIPE)
    frame, i, real, dirty = render(0.0), 0, 0.0, False
    for n in range(int(total * a.fps)):
        now = n / a.fps
        while i < len(timeline) and timeline[i][0] <= now:
            screen.feed(timeline[i][2])
            real = timeline[i][1]
            i, dirty = i + 1, True
        if dirty:
            frame, dirty = render(real), False
        ff.stdin.write(frame)
    ff.stdin.close()
    ff.wait()
    print(f"{a.out}, {width}x{height}, {total:.0f} с видео из {events[-1][0]:.0f} с записи, сокращено {saved:.0f} с ожидания")
    if a.gif:
        vf = "fps=6,scale=1200:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=48[p];[b][p]paletteuse=dither=none"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", a.out, "-vf", vf, a.gif], check=True)
        print(a.gif)


if __name__ == "__main__":
    main()
