"""Derive event hints from active versions, separately from recording time and original content."""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date, timedelta

from pymongo import DESCENDING
from pymongo.database import Database

from ..core import require, text_field

PAGE_SIZE = 80
EVIDENCE_FIELDS = {'description': 1, 'images': {'$slice': 2}}
DIARY = re.compile(r'^\s*#[ \t]*日记(?:[｜|][ \t]*|[ \t]+)(\d{4}-\d{2}-\d{2})(?!\d)')
PLAN = re.compile(r'^##[ \t]+(?:4[.、][ \t]*)?明日计划[ \t：:]*\r?$', re.MULTILINE)
TRAIN = re.compile(r'(?<![A-Za-z0-9])[GCDKZTSY][0-9]{1,5}(?![A-Za-z0-9])', re.IGNORECASE)
DAY = re.compile(r'(?<!\d)(\d{4})[年./-](\d{1,2})[月./-](\d{1,2})(?!\d)')
CLOCK = re.compile(r'(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)')
STATION = r'([\u4e00-\u9fff]{1,10}?)站?'
DEPARTURE = re.compile(r'(?:从|由)' + STATION + r'(?:发车|出发|开出|开往|前往|到|至)')
ARRIVAL = re.compile(r'(?:抵达|到达|到|至|开往|前往)' + STATION + r'(?=[，。；,;、\d（(]|$)')
ROUTE = re.compile(STATION + r'(?:→|—+|->|-|至)' + STATION + r'(?=[，。；,;、\d（(]|$)')
CHANGED = re.compile(r'已(?:成功)?改签|改签(?:成功|完成)')
UNCERTAIN = re.compile(r'(?:拟|待|计划|希望|准备|取消|未|能否|想|尝试)改签|改签(?:失败|中|取消)|已退票|退票(?:成功|中)|候补|已取消'
                       r'|(?:未|无|是否|如果|可能|假如|还没|不确定|没有|疑似).{0,6}改签|改签.{0,6}[?？]')


def plan_excerpt(content: str) -> str:
    """Exclude untouched placeholders and checked-off lines in the diary template."""
    heading = PLAN.search(content)
    if not heading:
        return ''
    items = []
    for line in content[heading.end():].splitlines():
        line = line.strip()
        if line.startswith('## '):
            break
        if re.match(r'^[-*]?\s*\[[xX✓]\]', line):
            continue
        item = re.sub(r'^[-*]?\s*(?:\[ *\]\s*)?', '', line).strip()
        if item and item not in {'无', '暂无', '待定', '无。', '暂无。'}:
            items.append(item)
    text = '\n'.join(items)
    return text if len(text) <= 300 else text[:300] + '…'


def _diary(content: str, day: str, target: dict | None, automatic: bool) -> dict | None:
    try:
        tomorrow = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    except (ValueError, OverflowError):
        return None
    when = {'precision': 'day', 'value': day}
    fields = {'event': {'kind': 'diary'}, 'targetTime': when}
    if plan_excerpt(content):
        fields['planTime'] = {'precision': 'day', 'value': tomorrow}
    if target is not None and 'planTime' in fields and target['value'][:10] == tomorrow:
        # Some older analyses picked the plan instead of the diary as the primary event.
        fields['planTime'] = target
    elif not automatic and target != when:
        # Old targets do not have an owner-postponement flag. Do not move them.
        return None
    return fields


def _compact(text: str) -> str:
    # Keep a separator between adjacent numbers such as “G1234 10:42”.
    text = re.sub(r'(?<=\d)\s+(?=[A-Za-z0-9])', '，', text)
    return re.sub(r'\s+', '', text)


def _ticket(content: str, target: dict, evidence: dict) -> dict | None:
    """Require one train, one explicit travel date and an unambiguous departure in the stored hour."""
    images = evidence.get('images', [])
    if len(images) > 1:
        return None
    ocr = _compact(images[0].get('ocrText', '')) if images else ''
    source = _compact(content) + '。' + ocr
    text = source + '。' + _compact(evidence.get('description', ''))
    trains = {m.upper() for m in TRAIN.findall(text)}
    if len(trains) != 1 or UNCERTAIN.search(text):
        return None
    dates = {f'{year}-{int(month):02d}-{int(day):02d}' for year, month, day in DAY.findall(text)}
    if dates != {target['value'][:10]}:
        return None
    departures = set()
    for match in CLOCK.finditer(text):
        before = text[max(0, match.start() - 8):match.start()]
        after = text[match.end():match.end() + 20]
        if (re.search(r'(?:出发|开车|发车)(?:时间|时刻)?[：:]?$', before) and not after.startswith(('到', '抵达'))
                or DEPARTURE.match(after) or re.match(r'(?:开车|出发|发车|开(?:[，,。；;]|$))', after)):
            departures.add(f'{int(match[1]):02d}:{match[2]}')
    if len(departures) != 1:
        return None
    departure = departures.pop()
    # If the image supplies clock times, a summary alone must not contradict them.
    clocks = {f'{int(hour):02d}:{minute}' for hour, minute in CLOCK.findall(ocr)}
    if clocks and departure not in clocks:
        return None
    value = target['value'][:10] + 'T' + departure
    if not value.startswith(target['value']):
        return None
    # Never collapse a prior ticket based solely on generated wording.
    event = {'kind': 'ticket', 'train': trains.pop(), 'changed': bool(CHANGED.search(source))}
    starts, ends = set(DEPARTURE.findall(text)), set(ARRIVAL.findall(text))
    pairs = set(ROUTE.findall(text))
    if len(starts) == len(ends) == 1:
        origin, destination = starts.pop(), ends.pop()
    elif len(pairs) == 1:
        origin, destination = pairs.pop()
    else:
        origin = destination = None
    if origin and origin != destination:
        event['route'] = f'{origin} → {destination}'
    return {'event': event, 'targetTime': {'precision': 'minute', 'value': value}}


def derived_event(doc: dict, target: dict | None, evidence: dict, *, automatic: bool = False) -> dict | None:
    if doc.get('source', {}).get('kind') == 'google_calendar':
        return None
    content = doc.get('content', '')
    if heading := DIARY.match(content):
        return _diary(content, heading[1], target, automatic)
    if not target or target['precision'] not in ('hour', 'minute') or len(content) > 2000:
        return None
    return _ticket(content, target, evidence)


def _ticket_text(event: dict) -> str:
    return event['train'] + ('　' + event['route'] if event.get('route') else '')


def _proposals(db: Database, rows: list[dict]) -> dict[str, tuple[dict, dict]]:
    eligible = {row['_id']: row['targetTime'] for row in rows
                if row.get('targetTime') and not row.get('postponed') and 'event' not in row
                and row['targetTime']['precision'] in ('day', 'hour', 'minute')}
    if not eligible:
        return {}
    # Limit source text and image evidence to one page. Never fetch attachment bytes.
    sources = list(db.documents.find({'_id': {'$in': list(eligible)}, 'status': 'active',
                                      'source.kind': {'$ne': 'google_calendar'}},
                                     {'rootId': 1, 'content': 1}))
    timed = [d['_id'] for d in sources if eligible[d['_id']]['precision'] in ('hour', 'minute')]
    summaries = {a['_id']: a for a in db.document_analysis.find({'_id': {'$in': timed}}, EVIDENCE_FIELDS)}
    proposals = {}
    for doc in sources:
        version = doc['_id']
        base = eligible[version]
        fields = derived_event(doc, base, summaries.get(version, {}))
        if not fields:
            continue
        event = fields['event']
        if event['kind'] == 'diary':
            label = '日记与明日计划' if 'planTime' in fields else '日记日期'
        else:
            label = ('已改签车票 ' if event['changed'] else '车票 ') + _ticket_text(event)
        signature = json.dumps([version, base, fields], sort_keys=True).encode()
        change = {'documentId': doc['rootId'], 'versionId': version, 'label': label,
                  'baseTargetTime': base, 'targetTime': fields['targetTime'], 'planTime': fields.get('planTime'),
                  'fingerprint': hashlib.sha256(signature).hexdigest()}
        proposals[version] = change, fields
    return proposals


def event_preview(db: Database, before: str | None) -> dict:
    query = {}
    if before is not None:
        query['_id'] = {'$lt': text_field(before, '翻页参数', 200, required=True)}
    rows = list(db.document_target_times.find(query).sort('_id', DESCENDING).limit(PAGE_SIZE + 1))
    page = rows[:PAGE_SIZE]
    proposals = _proposals(db, page)
    return {'changes': [proposals[r['_id']][0] for r in page if r['_id'] in proposals],
            'nextCursor': page[-1]['_id'] if len(rows) > PAGE_SIZE else None, 'scanned': len(page)}


def apply_events(db: Database, payload: dict) -> dict:
    changes = payload.get('changes')
    require(isinstance(changes, list) and 0 < len(changes) <= PAGE_SIZE, f'请选择 1 至 {PAGE_SIZE} 条时间调整')
    selected = {}
    for item in changes:
        require(isinstance(item, dict), '时间调整格式错误')
        version = text_field(item.get('versionId'), '版本 ID', 200, required=True)
        require(version not in selected, '同一版本只能选择一次')
        selected[version] = item
    rows = list(db.document_target_times.find({'_id': {'$in': list(selected)}}))
    applied = 0
    for version, (current, fields) in _proposals(db, rows).items():
        if current != selected[version]:
            continue
        # Compare the original target atomically. A later owner action always wins.
        result = db.document_target_times.update_one(
            {'_id': version, 'targetTime': current['baseTargetTime'],
             'postponed': {'$ne': True}, 'event': {'$exists': False}},
            {'$set': fields})
        applied += result.modified_count
    return {'applied': applied, 'skipped': len(changes) - applied}


def event_details(rows: list[dict]) -> dict[str, dict]:
    """Resolve links only among active records on the same travel day, never by route alone."""
    details = {}
    routes = defaultdict(list)
    for row in rows:
        if not (event := row.get('event')):
            continue
        kind, target = event['kind'], row['targetTime']
        info = {'eventKind': kind, 'targetTime': target}
        if kind == 'diary':
            info['eventText'] = '日记'
            if row.get('planTime'):
                info['planTime'] = row['planTime']
        else:
            info['eventText'] = ('已改签 ' if event['changed'] else '') + _ticket_text(event)
            if event.get('route'):
                routes[(target['value'][:10], event['route'])].append(row)
        details[row['_id']] = info
    for tickets in routes.values():
        if len(tickets) != 2:
            continue
        old, new = sorted(tickets, key=lambda t: t['document']['capturedAt'])
        if (old['event']['changed'] or not new['event']['changed']
                or new['document']['capturedAt'] == old['document']['capturedAt']
                or old['event']['train'] == new['event']['train'] or old['targetTime'] == new['targetTime']):
            continue
        details[old['_id']].update(eventKind='original', eventRelatedId=new['document']['rootId'],
                                  eventText=f"原票 {old['event']['train']} · 已改签至 {new['event']['train']}")
        details[new['_id']].update(eventKind='rebooked', eventRelatedId=old['document']['rootId'])
    return details


def events_for_versions(db: Database, version_ids: list[str]) -> dict[str, dict]:
    """Include tickets outside the reporting capture window when resolving same-day trips."""
    base = list(db.document_target_times.find({'_id': {'$in': version_ids}, 'event': {'$exists': True}}))
    if not base:
        return {}
    days = {r['targetTime']['value'][:10] for r in base if r['event']['kind'] == 'ticket'}
    rows = {r['_id']: r for r in base}
    if days:
        ranges = [{'targetTime.value': {'$gte': d, '$lte': d + 'T23:59'}} for d in sorted(days)]
        for r in db.document_target_times.find({'$or': ranges, 'event.kind': 'ticket'}):
            rows[r['_id']] = r
    docs = db.documents.find({'_id': {'$in': list(rows)}, 'status': 'active'}, {'rootId': 1, 'capturedAt': 1})
    details = event_details([rows[d['_id']] | {'document': d} for d in docs])
    return {v: details[v] for v in version_ids if v in details}
