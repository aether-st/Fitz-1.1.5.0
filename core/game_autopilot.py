"""
core/game_autopilot.py — Универсальный игровой автопилот (версия 1.0.0).

1. autopilot_step() — скриншот → Vision API → действие → исполнение.
2. start(interval) / stop() — фоновый цикл в отдельном потоке.
3. Безопасность: действия только если API определил игру (не STOP).
"""
import os
import json
import base64
import threading
import subprocess
import time as _time

from core.logger import get_logger
from core import tools

_log = get_logger("game_autopilot", file="autonomy.log")

# Состояние автопилота
_running = False
_thread: threading.Thread | None = None
_lock = threading.Lock()
_current_description: str = ""
_last_screenshot: str = ""


def _get_active_window_title() -> str:
    """Возвращает заголовок активного окна (Linux)."""
    try:
        # gdbus — основной способ на GNOME/Wayland
        r = subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.gnome.Shell",
             "--object-path", "/org/gnome/Shell", "--method",
             "org.gnome.Shell.Eval",
             "global.get_window_actors().find(a=>a.meta_window.has_focus())"
             "?.meta_window?.get_title() || ''"],
            capture_output=True, text=True, timeout=5)
        out = r.stdout.strip()
        # Парсим ответ gdbus: "(true, 'название окна',)"
        if out.startswith("(true,"):
            title = out.split("'")[1] if "'" in out else ""
            return title.strip()
    except Exception:
        pass
    # fallback: xdotool
    try:
        r = subprocess.run(["xdotool", "getactivewindow", "getwindowname"],
                          capture_output=True, text=True, timeout=3)
        return r.stdout.strip()
    except Exception:
        pass
    return ""


def _screenshot_base64() -> str:
    """Делает скриншот, возвращает путь к файлу + base64-строку (2048px)."""
    from PIL import Image
    import io

    result = tools.take_screenshot()
    if result.startswith("⚠️"):
        raise RuntimeError(result)

    # Извлекаем путь из результата
    path = result.replace("📸 Скриншот сохранён: ", "").strip()

    # Сжимаем до 2048px по большей стороне
    img = Image.open(path)
    w, h = img.size
    if max(w, h) > 2048:
        scale = 2048 / max(w, h)
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    global _last_screenshot
    _last_screenshot = path
    return b64


def _ask_vision(b64_image: str) -> dict:
    """Отправляет скриншот в Vision API, парсит JSON-ответ."""
    api_key = os.getenv("API_KEY", "").strip()
    api_url = os.getenv("API_URL", "https://api.provod.ai/v1").rstrip("/")

    if not api_key:
        return {"game": "none", "action": "STOP",
                "description": "Нет API-ключа"}

    from openai import OpenAI
    client = OpenAI(api_key=api_key, base_url=api_url)

    # Принудительно Vision-модель — игнорируем code_model (может быть текстовой)
    VISION_MODEL = "deepseek/deepseek-v4.1-flash"

    prompt = (
        "Ты — ИИ-игрок. Вот скриншот экрана. Определи, что перед тобой.\n\n"
        "Если это игра — реши, какое действие выполнить ПРЯМО СЕЙЧАС, "
        "чтобы продвинуться к победе. Выбери ОДНО из:\n"
        "- W / A / S / D — движение\n"
        "- SPACE — прыжок\n"
        "- LMB — левый клик (атака/взаимодействие)\n"
        "- RMB — правый клик\n"
        "- MOUSE_MOVE:dx,dy — движение мыши (например MOUSE_MOVE:100,0)\n"
        "- STOP — если это не игра (рабочий стол, браузер, редактор)\n\n"
        "Верни ТОЛЬКО JSON, без комментариев и markdown:\n"
        '{"game": "название игры или none", '
        '"action": "W|A|S|D|SPACE|LMB|RMB|MOUSE_MOVE:dx,dy|STOP", '
        '"description": "кратко что делаешь и зачем"}'
    )

    try:
        resp = client.chat.completions.create(
            model=VISION_MODEL,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/png;base64,{b64_image}"}},
                ],
            }],
            max_tokens=300,
            temperature=0.1,
        )
        answer = resp.choices[0].message.content or ""
    except Exception as e:
        _log.error("Vision API ошибка: %r", e)
        return {"game": "none", "action": "STOP",
                "description": f"Ошибка API: {e}"}

    if not answer or not answer.strip():
        _log.warning("Vision API вернул пустой ответ (модель не видит картинку)")
        return {"game": "none", "action": "STOP",
                "description": "Vision API вернул пустой ответ (модель не видит картинку)"}

    # Парсим JSON
    import re
    m = re.search(r"\{.*\}", answer, re.S)
    if m:
        try:
            parsed = json.loads(m.group(0))
            if not parsed.get("game") or not parsed.get("action"):
                _log.warning("Vision API JSON без game/action: %s", answer[:150])
                return {"game": "none", "action": "STOP",
                        "description": f"Неполный JSON: {answer[:100]}"}
            return parsed
        except json.JSONDecodeError:
            _log.warning("Vision API вернул не-JSON: %s", answer[:150])
    else:
        _log.warning("Vision API ответ без JSON-объекта: %s", answer[:150])
    return {"game": "none", "action": "STOP",
            "description": f"Не-JSON ответ: {answer[:100]}"}


def _execute_action(action: str) -> str:
    """Выполняет игровое действие через tools. Возвращает результат."""
    action = action.strip()
    au = action.upper()

    # MOUSE_MOVE:dx,dy
    if au.startswith("MOUSE_MOVE:"):
        parts = action.split(":", 1)[1].split(",")
        if len(parts) == 2:
            return tools.move_mouse(parts[0].strip(), parts[1].strip())
        return "⚠️ Неверный формат MOUSE_MOVE:dx,dy"

    # Одиночные клавиши
    simple_keys = {"W", "A", "S", "D", "SPACE", "ESCAPE", "ENTER",
                   "E", "R", "F", "Q", "SHIFT", "CTRL", "ALT",
                   "UP", "DOWN", "LEFT", "RIGHT",
                   "1", "2", "3", "4", "5"}
    if au in simple_keys:
        return tools.press_key(au.lower())

    if au == "LMB":
        return tools.click_mouse("LMB")
    if au == "RMB":
        return tools.click_mouse("RMB")

    return f"⚠️ Неизвестное действие: {action}"


def autopilot_step() -> str:
    """Один шаг автопилота: скриншот → API → действие. Возвращает описание."""
    global _current_description

    try:
        b64 = _screenshot_base64()
    except RuntimeError as e:
        _current_description = str(e)
        return _current_description

    resp = _ask_vision(b64)
    game = resp.get("game", "none")
    action = resp.get("action", "STOP")
    desc = resp.get("description", "нет описания")
    _current_description = desc

    if action == "STOP" or game == "none":
        _log.info("автопилот: не игра — %s", desc)
        title = _get_active_window_title()
        if title:
            return f"🛑 Не игра. Активное окно: «{title}». {desc}"
        return f"🛑 Не игра. {desc}"

    _log.info("автопилот: игра=%s, действие=%s, %s", game, action, desc)
    result = _execute_action(action)
    return f"🎮 {game}: {desc} → {result}"


def _autopilot_loop(interval: float):
    """Фоновый цикл автопилота."""
    global _running
    _log.info("автопилот: старт цикла (интервал %.1fс)", interval)
    while True:
        with _lock:
            if not _running:
                break
        try:
            r = autopilot_step()
            _log.info("автопилот: %s", r[:120])
        except Exception as e:
            _log.error("автопилот: ошибка шага: %r", e)
        _time.sleep(interval)
    _log.info("автопилот: остановлен")


def start(interval: float = 1.5) -> str:
    """Запускает автопилот в фоновом потоке."""
    global _running, _thread
    with _lock:
        if _running:
            return "⚠️ Автопилот уже запущен."
        _running = True
        _thread = threading.Thread(target=_autopilot_loop, args=(interval,),
                                   daemon=True, name="game_autopilot")
        _thread.start()
    return f"🎮 Автопилот запущен (интервал {interval}с)."


def stop() -> str:
    """Останавливает автопилот."""
    global _running, _thread
    with _lock:
        if not _running:
            return "⚠️ Автопилот не запущен."
        _running = False
        t = _thread
        _thread = None
    if t:
        t.join(timeout=2)
    return "🛑 Автопилот остановлен."


def is_running() -> bool:
    with _lock:
        return _running


def status() -> str:
    if not is_running():
        return "⏸ Автопилот не активен."
    return f"🎮 Автопилот активен. Последнее: {_current_description or '...'}"


def last_screenshot_path() -> str:
    return _last_screenshot