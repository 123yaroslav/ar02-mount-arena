"""Правки пользователя на стороне сервера. Пишет версию в fresh.txt через rename.

Версия это время, когда редактор ее начал. После rename редактор дописывает в
fresh-log.txt пару «версия, время замены». По журналу клиент считает устаревание от
момента, когда версия на деле появилась на диске, даже если редактор задержался.
"""
import os
import sys
import time

root, n, gap = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
for _ in range(n):
    time.sleep(gap)
    start = time.time()
    tmp = os.path.join(root, ".fresh.tmp")
    with open(tmp, "w") as f:
        f.write(repr(start))
    os.replace(tmp, os.path.join(root, "fresh.txt"))
    with open(os.path.join(root, "fresh-log.txt"), "a") as f:
        f.write(f"{start!r} {time.time()!r}\n")
