"""Лише для збірки «Пульт ПК.exe». Python виконує цей файл на початку кожного запуску.

Пульт запускається як «Пульт ПК.exe» app\\server.py — такий запуск файл не змінює.
Подвійне клацання на «Пульт ПК.exe» — це запуск без скрипта: тоді встановлюємо пульт
(або, якщо вже встановлено, показуємо QR-код) і завершуємось. Будь-який інший файл,
перетягнутий на «Пульт ПК.exe», теж не виконується, а просто відкриває пульт.
"""
import os
import sys


def _runs_our_script() -> bool:
    if not sys.argv or not sys.argv[0] or sys.argv[0].startswith("-"):
        return False
    try:
        script_dir = os.path.dirname(os.path.realpath(sys.argv[0]))
        here = os.path.dirname(os.path.realpath(__file__))
        return os.path.normcase(script_dir) == os.path.normcase(here) and os.path.isfile(sys.argv[0])
    except (OSError, ValueError):
        return False


if not _runs_our_script():
    code = 1
    try:
        import winsetup

        code = winsetup.main()
    except BaseException as e:  # noqa: BLE001
        try:
            import winsetup

            winsetup.fatal(e)
        except BaseException:  # noqa: BLE001
            pass
    os._exit(code or 0)
