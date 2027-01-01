"""Per-question admission control across every local model and failover attempt."""
from __future__ import annotations

import json

from ..core import require

# (default, minimum, maximum)
ASK_LIMITS = {'askMaxCalls': (5, 1, 10), 'askTokenBudget': (64000, 16000, 256000)}
PLAN_OUTPUT = 1024
ANSWER_OUTPUT = 3072


def ask_limits(row: dict) -> dict:
    return {key: row.get(key, default) for key, (default, _, _) in ASK_LIMITS.items()}


def validate_limits(payload: dict) -> None:
    for key, (_, low, high) in ASK_LIMITS.items():
        if key in payload:
            label = '单次提问的模型调用上限' if key == 'askMaxCalls' else '单次提问的 Token 预算'
            require(type(payload[key]) is int and low <= payload[key] <= high,
                    f'{label}须为 {low} 至 {high} 的整数')


def encoded_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


class AskLimit(Exception):
    """A local stop, never a provider failure or reason to cool down a provider."""


class AskBudget:
    def __init__(self, row: dict):
        limits = ask_limits(row)
        self.max_calls = limits['askMaxCalls']
        self.tokens = limits['askTokenBudget']
        self.calls = 0
        self.preferred = ''
        self.reserve = 0  # Held back while asking for tools, released on the final step.

    def start(self, body: dict, api: str, planning: bool) -> int:
        if self.calls >= self.max_calls or (self.reserve and self.calls + 1 == self.max_calls):
            raise AskLimit('本次提问已达到模型调用上限，请调整设置后再试')
        # Count the actual translated body, including the prompt and JSON schema.
        # One unit per UTF-8 byte plus framing is conservative across tokenizers.
        cost = encoded_size(body) + 128
        output = min(PLAN_OUTPUT if planning else ANSWER_OUTPUT, self.tokens - cost - self.reserve)
        if output < (512 if planning else 1024):
            raise AskLimit('本次提问的 Token 预算不足，请缩短问题或调高预算')
        field = {'responses': 'max_output_tokens', 'chat': 'max_completion_tokens', 'chat_json': 'max_tokens'}
        body[field[api]] = output
        self.calls += 1
        self.tokens -= cost + output
        return cost + output

    def settle(self, reserved: int, response: dict) -> None:
        # An unreported or interrupted request keeps its entire reservation.
        usage = response.get('usage')
        if not isinstance(usage, dict):
            return
        counts = []
        if type(total := usage.get('total_tokens')) is int:
            counts.append(total)
        for a, b in [('input_tokens', 'output_tokens'), ('prompt_tokens', 'completion_tokens')]:
            if all(type(usage.get(k)) is int and usage[k] >= 0 for k in (a, b)):
                counts.append(usage[a] + usage[b])
        if (used := max(counts, default=0)) > 0:
            self.tokens += reserved - used
            if self.tokens < 0:
                raise AskLimit('模型报告的用量超过本次 Token 预算，已停止调用')
