# Задание ветки H

Прочитай `board/brief-common.md`, `board/brief-h.md`, `board/methods.md`,
`board/finding-public-zero.md` и findings `board/findings/agent-e.md`, `agent-f.md`,
`agent-g.md`.

Твоя цель: слить S20 и S22 в лучшую корректную версию, потратив ровно 3 места в лимите
(сейчас 22 из 30 израсходовано, осталось 8).

Родители:
- S20: `cases/ar02/ways/f-cpu`, digest `00dc601ee065869a02590137b319d562dd1b4588d9847721285ba996a98dd91f`, train 8.9991, public 10.5702
- S22: `cases/ar02/ways/g-abs`, digest `c4a0229b71b761db1b08410c48a7d80cb2c2cb1fa4b14409a7a317682d4711e8`, train 9.1536, public 9.0501

Пиши только в `cases/ar02/ways/h-*` и `board/findings/agent-h.md`.

Порядок для каждой версии: check_candidate.py, devcheck.py, probe.py (30 деревьев,
p1 p80 p200), probe-invalidate.py, probe-big.py, потом регистрация с двумя родителями,
потом полный train, потом NOTES.md.

Public и private не запускай. Git-коммитов не делай.
