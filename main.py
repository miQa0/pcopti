"""Точка входа PC Optimizer.

1. Проверяет права администратора (IsUserAnAdmin).
2. Если прав нет — перезапускает себя с запросом UAC.
3. Если пользователь отклонил UAC — открывает GUI в ограниченном режиме
   (только анализ и симуляция) с кнопкой повторного перезапуска.
"""

from __future__ import annotations

import sys


def main() -> int:
    from pcoptimizer.core.admin import IS_WINDOWS, NO_ELEVATE_FLAG, is_admin, relaunch_as_admin

    if IS_WINDOWS and not is_admin() and NO_ELEVATE_FLAG not in sys.argv:
        if relaunch_as_admin():
            return 0  # повышенный экземпляр запущен, этот завершаем

    try:
        import customtkinter as ctk

        ctk.deactivate_automatic_dpi_awareness()
    except Exception:
        pass

    from pcoptimizer.gui.app import run_app

    return run_app(admin=is_admin())


if __name__ == "__main__":
    sys.exit(main())
