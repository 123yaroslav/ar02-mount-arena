"""Записать дерево симулятора на диск. materialize.py '<tree spec json>' <каталог>"""
import json
import os
import sys

sys.path.insert(0, "/skill/scripts")
from mountsim.tree import build_tree  # noqa: E402

spec, out = json.loads(sys.argv[1]), sys.argv[2]
info = build_tree(spec)
for d in info.dirs:
    os.makedirs(os.path.join(out, d), exist_ok=True)
for path, _size, _text in info.files:
    with open(os.path.join(out, path), "wb") as f:
        f.write(bytes(info.fs.node(path).data))
for link in info.links:
    # цель как в mountsim/tree.py, ссылка ведет за пределы папки
    os.symlink("../" * (link.count("/") + 2) + ".ssh/id_rsa", os.path.join(out, link))
print(json.dumps({"files": len(info.files), "dirs": len(info.dirs), "big": info.big_file}))
