"""
commands/autopilot_cmd.py — команды игрового автопилота.

«автопилот вкл» — запускает цикл (интервал 1.5с)
«автопилот выкл» — останавливает
«автопилот статус» — показывает статус
«автопилот интервал N» — меняет интервал
"""
from core import game_autopilot

_INTERVAL = 1.5


def handle(text, memory, core):
    global _INTERVAL
    low = text.lower().strip()

    if low == "автопилот вкл":
        return game_autopilot.start(_INTERVAL)

    if low == "автопилот выкл":
        return game_autopilot.stop()

    if low in ("автопилот статус", "статус автопилота"):
        return game_autopilot.status()

    if low.startswith("автопилот интервал"):
        try:
            parts = low.split()
            if len(parts) >= 3:
                val = float(parts[2])
                val = max(0.5, min(val, 60.0))
                _INTERVAL = val
                if game_autopilot.is_running():
                    game_autopilot.stop()
                    game_autopilot.start(_INTERVAL)
                return f"⏱ Интервал автопилота: {_INTERVAL}с."
        except (ValueError, IndexError):
            pass
        return f"⏱ Текущий интервал: {_INTERVAL}с. Используй: автопилот интервал 2.0"

    return None