"""Ground proposed profile edits in the current turn, never in recalled text."""
from __future__ import annotations

import re

from ..core import ApiError, require, text_field, text_terms

TOPICS = ('identity', 'goal', 'work', 'life', 'preference', 'focus', 'term', 'other')


def profile_clues(rows: object, version: str, text: str) -> list[dict]:
    """Only the current note's own text can establish a private lead."""
    clues = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get('topic') not in TOPICS or row.get('sourceIds') != [version]:
            continue
        try:
            quote = text_field(row.get('quote'), '线索原话', 200, required=True)
            observation = text_field(row.get('observation'), '画像线索', 160, required=True)
        except ApiError:
            continue
        if quote in text:
            clues.setdefault(quote, {'topic': row['topic'], 'observation': observation,
                                     'quote': quote, 'sourceIds': [version]})
        if len(clues) == 3:
            break
    return list(clues.values())


def _direct_statement(question: str, quote: str, disabling: bool) -> bool:
    # A quoted command in a document, hypothetical, or a request to find an
    # earlier statement is not a request to change the owner's understanding.
    if not quote or quote not in question or len(quote) < 3:
        return False
    if re.search(r'假如|假设|如果我|[找查搜].{0,10}(?:那[条篇段]|笔记|记录|原文)|'
                 r'(?:原文|笔记|记录|他|她|同事|客户)(?:里|中)?(?:说|写|提到)|'
                 r'\b(?:if I|suppose|imagine|quoted|search for|look up)\b', question, re.I):
        return False
    if re.search(r'这一次|这次|本次|这回|仅限今天|\b(?:just this once|this time)\b', quote, re.I):
        return False
    if re.search(r'[?？]|[吗么呢][。！!]?$', question.strip()) and not re.search(
            r'请(?:你)?(?:记住|纠正|更正|改成|改为|忘掉|停用)', question):
        return False
    if disabling:
        return bool(re.search(r'忘[记掉了]|删除|去掉|取消|别再|不再|不要再|停用|撤销|移除|作废|'
                              r'\b(?:forget|remove|stop|disable)\b', quote, re.I))
    return bool(re.search(r'我|本人|以后|今后|记[住下]|恢复|重新启用|纠正|更正|改成|改为|更新.{0,5}画像|从现在开始|'
                          r'\b(?:I|my|remember|restore|from now on|update my)\b', quote, re.I))


def proposals(rows: object, packet: dict) -> list[dict]:
    """Only accept identities, source ids and revisions from this exact model input."""
    kind = packet['kind']
    chat = kind == 'ask'
    if not isinstance(rows, list) or len(rows) > (4 if chat else 12) or kind == 'project':
        return []
    known = {row['id']: row for row in packet.get('profileItems', [])}
    keys = {row['key'] for row in known.values()}
    available = {row['id'] for row in packet['notes'] + packet['schedule']}
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            item_id = text_field(row.get('id', ''), '画像 ID', 200)
            current = known.get(item_id)
            key = text_field(row.get('key'), '画像主题', 80, required=True)
            require(re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', key) and key not in seen, '画像主题无效')
            require((current and current['key'] == key) if item_id else key not in keys, '画像身份不符')
            topic = row.get('topic', 'other')
            require(topic in TOPICS, '画像分类无效')
            action = row.get('action') if chat else 'set'
            require(action == 'set' or (action == 'disable' and current), '画像操作无效')
            disabling = action == 'disable'
            context = text_field(row.get('context'), '适用范围', 400, required=not disabling)
            value = text_field(row.get('value'), '理解内容', 400, required=not disabling)
            proposal = {'id': item_id, 'key': key, 'context': context, 'value': value, 'topic': topic,
                        'revision': current['revision'] if current else None, 'action': action}
            if chat:
                quote = text_field(row.get('quote'), '本轮原话', 2000, required=True)
                require(_direct_statement(packet['question'], quote, disabling), '没有本轮直接陈述')
                if disabling:
                    require(not value and not current['disabled'], '无效停用请求')
            else:
                require(not current or not (current['protected'] or current['disabled']), '保留用户纠正')
                ids = text_terms(row.get('sourceIds', []), '学习依据')
                require(set(ids) <= available and (ids or kind == 'answer'), '缺少本轮依据')
                proposal['sourceIds'] = ids[:12]
            result.append(proposal)
            seen.add(key)
        except ApiError:
            # A malformed optional suggestion must not lose a valid answer/note.
            continue
    return result
