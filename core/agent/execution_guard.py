"""Run-local limits for actions that keep producing the same outcome."""

import ast
import hashlib


class RepeatedActionGuard:
    """Bound unchanged outcomes without storing raw tool output.

    Changing observations count as progress. Comments and formatting do not
    distinguish otherwise identical Python actions. Repeated errors also count
    when rewriting the action does not fix the same failure.
    """

    def __init__(self, limit: int = 3):
        self.limit = limit
        self._previous = None
        self._count = 0

    def observe(self, step) -> bool:
        error = getattr(step, "error", None)
        if getattr(step, "is_final_answer", False) and not error:
            return False
        if error:
            signature = ("error", type(error).__name__, str(error))
        else:
            action_sig = getattr(step, "action_signature", None)
            if action_sig:
                signature = ("action", str(action_sig), str(getattr(step, "observations", "")))
            else:
                code = getattr(step, "code_action", None)
                if not code:
                    self._previous, self._count = None, 0
                    return False
                try:
                    code = ast.dump(ast.parse(code), include_attributes=False)
                except SyntaxError:
                    code = code.strip()
                signature = ("action", code, str(getattr(step, "observations", "")))
        digest = hashlib.sha256(repr(signature).encode()).digest()
        self._count = self._count + 1 if digest == self._previous else 1
        self._previous = digest
        return self._count >= self.limit
