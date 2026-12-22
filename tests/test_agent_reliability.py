"""
Детерминированные регрессионные тесты надёжности core/agent.py:
отмена задач, повторные и параллельные запуски process().

Все тесты используют фейковые brain/api и never-blocking execute_tool —
никакого доступа к сети, данным пользователя или GUI.
"""
import json
import threading
import unittest

from core.agent import FitzAgent


class _FakeAPI:
    """Минимальная замена brain.api: один и тот же JSON-план на запрос."""

    def __init__(self, response):
        self.enabled = True
        self.response = response

    def ask(self, prompt, max_tokens=500):
        return self.response


class _FakeBrain:
    """Минимальная замена Brain: планирование и локальный fallback."""

    def __init__(self, plan=None):
        self.api = _FakeAPI(json.dumps(plan)) if plan is not None else None

    def ask(self, prompt, max_tokens=200):
        return "короткий план"

    def _local_fallback(self, text):
        return f"fallback: {text}"


def _make_agent(plan, execute_tool, **kwargs):
    return FitzAgent(brain=_FakeBrain(plan=plan), execute_tool=execute_tool, **kwargs)


class AgentCancellationTests(unittest.TestCase):
    """Отмена должна работать и снаружи, и во время ретраев."""

    def test_stop_interrupts_retry_backoff(self):
        """request_stop() прерывает паузу между ретраями, не дожидаясь таймаута."""
        calls = []
        first_call = threading.Event()

        def execute_tool(step):
            calls.append(step.get("tool"))
            first_call.set()
            return "⚠️ временная ошибка"

        agent = _make_agent(
            [{"tool": "run_command", "args": {}}],
            execute_tool,
            max_retries=5,
            retry_delay=30.0,
        )
        out = {}
        worker = threading.Thread(
            target=lambda: out.__setitem__("value", agent.process("задача")),
            daemon=True,
        )
        worker.start()

        self.assertTrue(first_call.wait(2.0), "инструмент не был вызван")
        agent.request_stop()
        worker.join(2.0)

        self.assertFalse(worker.is_alive(), "process() завис на ретрай-паузе")
        self.assertEqual(calls, ["run_command"], "лишние повторы после отмены")
        self.assertIn("⛔", out["value"])

    def test_stop_during_tool_execution_marks_stopped(self):
        """Отмена во время работы инструмента не даёт выполнить следующие шаги."""
        calls = []
        first_call = threading.Event()
        release = threading.Event()

        def execute_tool(step):
            calls.append(step.get("tool"))
            if len(calls) == 1:
                first_call.set()
                release.wait(5.0)
            return "ok"

        agent = _make_agent(
            [{"tool": "a", "args": {}}, {"tool": "b", "args": {}}],
            execute_tool,
            max_retries=0,
            retry_delay=0,
        )
        out = {}
        worker = threading.Thread(
            target=lambda: out.__setitem__("value", agent.process("задача")),
            daemon=True,
        )
        worker.start()

        self.assertTrue(first_call.wait(2.0), "инструмент не был вызван")
        agent.request_stop()
        release.set()
        worker.join(3.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(calls, ["a"], "шаг после отмены всё же выполнился")
        self.assertIn("⛔", out["value"])

    def test_new_run_after_stop_runs_normally(self):
        """Новый process() после остановки не наследует старую отмену."""
        calls = []
        first_call = threading.Event()
        release = threading.Event()

        def execute_tool(step):
            calls.append(step.get("tool"))
            if len(calls) == 1:
                first_call.set()
                release.wait(5.0)
            return "ok"

        agent = _make_agent(
            [{"tool": "a", "args": {}}, {"tool": "b", "args": {}}],
            execute_tool,
            max_retries=0,
            retry_delay=0,
        )
        out = {}
        worker = threading.Thread(
            target=lambda: out.__setitem__("first", agent.process("задача-1")),
            daemon=True,
        )
        worker.start()

        self.assertTrue(first_call.wait(2.0))
        agent.request_stop()
        release.set()
        worker.join(3.0)
        self.assertIn("⛔", out["first"])

        calls.clear()
        out["second"] = agent.process("задача-2")
        self.assertNotIn("⛔", out["second"])
        self.assertEqual(calls, ["a", "b"])

    def test_request_stop_without_active_run_is_noop(self):
        """До запуска задачи request_stop() не влияет на следующий process()."""
        calls = []

        def execute_tool(step):
            calls.append(step.get("tool"))
            return "ok"

        agent = _make_agent(
            [{"tool": "a", "args": {}}],
            execute_tool,
            max_retries=0,
            retry_delay=0,
        )
        agent.request_stop()
        agent.request_stop()

        result = agent.process("задача")
        self.assertNotIn("⛔", result)
        self.assertEqual(calls, ["a"])

    def test_execute_with_retry_skips_tool_when_already_stopped(self):
        """Если отмена уже запрошена, инструмент не вызывается вовсе."""
        calls = []
        agent = _make_agent(
            None,
            lambda step: calls.append(step.get("tool")) or "ok",
            max_retries=3,
            retry_delay=0,
        )
        stop_event = threading.Event()
        stop_event.set()

        result = agent._execute_with_retry({"tool": "run_command", "args": {}}, stop_event)

        self.assertIn("⛔", result)
        self.assertEqual(calls, [])


class AgentConcurrencyTests(unittest.TestCase):
    """Параллельные запуски не должны гасить отмену друг друга."""

    def test_concurrent_run_does_not_clear_active_cancellation(self):
        """Запуск второй задачи не сбрасывает отмену уже идущей первой."""
        calls = []
        first_call = threading.Event()
        release = threading.Event()
        calls_lock = threading.Lock()

        def execute_tool(step):
            with calls_lock:
                calls.append(step.get("tool"))
                is_first_overall = len(calls) == 1
            if is_first_overall:
                first_call.set()
                release.wait(5.0)
            return "ok"

        agent = _make_agent(
            [{"tool": "a", "args": {}}, {"tool": "b", "args": {}}],
            execute_tool,
            max_retries=0,
            retry_delay=0,
        )
        results = {}

        first = threading.Thread(
            target=lambda: results.__setitem__("a", agent.process("задача-a")),
            daemon=True,
        )
        first.start()
        self.assertTrue(first_call.wait(2.0))

        agent.request_stop()  # отменяем первую задачу, пока она внутри инструмента

        second = threading.Thread(
            target=lambda: results.__setitem__("b", agent.process("задача-b")),
            daemon=True,
        )
        second.start()
        second.join(3.0)
        self.assertFalse(second.is_alive(), "вторая задача зависла")
        self.assertNotIn("⛔", results["b"])

        release.set()
        first.join(3.0)
        self.assertFalse(first.is_alive())
        self.assertIn("⛔", results["a"], "отмена первой задачи была потеряна")


class AgentHistoryTests(unittest.TestCase):
    """История не должна расти бесконечно при повторных запусках."""

    def test_history_is_bounded(self):
        plan = [{"tool": f"t{i}", "args": {}} for i in range(10)]
        agent = _make_agent(
            plan,
            lambda step: "ok",
            max_retries=0,
            retry_delay=0,
            history_limit=3,
            max_steps=10,
        )

        agent.process("задача")

        self.assertLessEqual(len(agent.history), 3)
        self.assertEqual(
            [entry["step"]["tool"] for entry in agent.history],
            ["t7", "t8", "t9"],
        )


if __name__ == "__main__":
    unittest.main()
