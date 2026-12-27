"""Коммит, из которого собран работающий сервер."""

# Хеш вписывает git archive при сборке в deploy/update.sh, см. .gitattributes. В рабочей копии остаётся шаблон.
_ARCHIVED = "$Format:%H$"

COMMIT = None if _ARCHIVED.startswith("$") else _ARCHIVED
