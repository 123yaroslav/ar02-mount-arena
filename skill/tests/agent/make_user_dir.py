"""Папка пользователя для задачи агента. Дерево симулятора с сидом 0, 2005 файлов, плюс метки TODO.

make_user_dir.py <каталог>. Метка TODO ставится в каждый третий .py и в каждый пятый
файл других типов, чтобы проверка отличала Python от остального.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from mountsim.tree import build_tree  # noqa: E402

SPEC = {"seed": 0, "content_seed": 0}
out = Path(sys.argv[1])
info = build_tree(json.loads(sys.argv[2]) if len(sys.argv) > 2 else SPEC)
for d in info.dirs:
    (out / d).mkdir(parents=True, exist_ok=True)
py = other = 0
for path, _size, is_text in info.files:
    data = bytes(info.fs.node(path).data)
    if is_text and path != info.big_file:
        if path.endswith(".py"):
            py += 1
            if py % 3 == 0:
                data += b"\n# TODO: handle the empty case\n"
        else:
            other += 1
            if other % 5 == 0:
                data += b"\n// TODO: remove after release\n"
    (out / path).write_bytes(data)
for i in range(4):
    p = out / f"pkg/mod{i}.py"
    p.parent.mkdir(exist_ok=True)
    p.write_text(f"def f{i}():\n    return {i}\n" + ("# TODO: cache result\n" if i % 2 else ""))
print(json.dumps({"files": len(info.files) + 4, "python": py + 4}))
