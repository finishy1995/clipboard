from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/memory-analysis/scripts/run.py'
SPEC = importlib.util.spec_from_file_location('memory_analysis', SCRIPT)
skill = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(skill)


def doc(index, *, analyzed=False, image=False, target_analyzed=None):
    content = b'picture'
    files = [{'id': 'file-1', 'name': 'sample.jpg', 'mimeType': 'image/jpeg',
              'size': len(content), 'sha256': hashlib.sha256(content).hexdigest()}] if image else []
    return {'id': f'doc-{index}', 'versionId': f'v-{index}', 'analyzed': analyzed,
            'targetTimeAnalyzed': analyzed if target_analyzed is None else target_analyzed,
            'content': '一条示例记录', 'capturedLocalAt': '2026-12-03T20:00:00+08:00', 'files': files}


class FakeMemory(skill.Memory):
    def __init__(self, pages):
        self.pages = pages
        self.analyses = {}
        self.targets = {}
        self.notes = {}
        self.runs = {}
        self.rejected = set()
        self.changed = set()

    def request(self, path, method='GET', payload=None, *, key=None, image=False):
        url = urlsplit(path)
        if url.path == '/api/assistant/profile':
            return {'evidence': [], 'nextCursor': None}
        if url.path == '/api/assistant/answers':
            return {'answers': [], 'nextCursor': None}
        if url.path == '/api/assistant/analysis-runs':
            self.runs[key] = payload['ok']
            return {'ok': payload['ok']}
        if url.path == '/api/documents':
            cursor = parse_qs(url.query).get('before', [None])[0]
            docs, next_cursor = self.pages[cursor]
            return {'documents': docs, 'nextCursor': next_cursor}
        if image:
            return b'picture'
        number = int(url.path.split('/')[3].removeprefix('doc-'))
        if url.path.endswith('/target-time'):
            assert payload['onlyIfPending'] is True
            return {'versionId': payload['versionId'], 'targetTimeAnalyzed': True,
                    'targetTime': self.targets.setdefault(number, payload['targetTime'])}
        if method == 'POST':
            self.notes.setdefault(key, payload)
        if method == 'PUT':
            if number in self.rejected:
                raise HTTPError(path, 503, '', None, None)
            self.analyses[number] = payload
        return {'versionId': f'new-v-{number}' if number in self.changed else f'v-{number}',
                'analysis': self.analyses.get(number)}


def model_response(records):
    return {'results': [
        {'versionId': record['versionId'], 'tags': ['测试'], 'aliases': [], 'description': '示例',
         'images': [{'fileId': file['fileId'], 'ocrText': '样例', 'description': '样例图'}
                    for file in record['files'] if 'imageNumber' in file],
         'targetTime': None,
         'note': '待确认' if record['versionId'] == 'v-2' else None, 'question': None}
        for record in records]}


class MemorySkillTest(unittest.TestCase):
    def test_processes_thirty_pending_versions_in_three_batches(self):
        docs = [doc(i, analyzed=i in {0, 9, 32}, image=i == 2) for i in range(33)]
        api = FakeMemory({None: (docs[:7], 'a'), 'a': (docs[7:23], 'b'), 'b': (docs[23:], None)})
        calls = []

        def run_model(command, **kwargs):
            self.assertNotIn('ASSISTANT_API_TOKENS', kwargs['env'])
            self.assertIn('--ignore-user-config', command)
            self.assertEqual(command[command.index('--model') + 1], 'gpt-6.3-astra')
            self.assertEqual(command[command.index('-c') + 1], 'model_reasoning_effort="medium"')
            output = Path(command[command.index('--output-last-message') + 1])
            records = json.loads(kwargs['input'].split('Memory 输入资料（JSON）\n')[1])
            calls.append(len(records))
            if len(calls) == 1:
                image = records[1]['files'][0]
                self.assertEqual(image['imageNumber'], 1)
                self.assertEqual(Path(command[command.index('--image') + 1]).read_bytes(), b'picture')
            output.write_text(json.dumps(model_response(records)))
            return subprocess_result

        subprocess_result = type('Result', (), {'returncode': 0})()
        with patch.object(skill.shutil, 'which', return_value='/bin/codex'), \
                patch.object(skill.subprocess, 'run', side_effect=run_model):
            self.assertEqual(skill.run(api, dry_run=True, codex_bin='unused'), 0)
            self.assertEqual(calls, [])
            self.assertEqual(api.runs, {})
            self.assertEqual(skill.run(api, dry_run=False, codex_bin='codex'), 0)

        self.assertEqual(calls, [10, 10, 10])
        self.assertEqual(set(api.analyses), set(range(33)) - {0, 9, 32})
        self.assertEqual(api.analyses[2]['images'][0]['ocrText'], '样例')
        self.assertEqual(len(api.notes), 1)
        self.assertEqual(set(api.targets), set(api.analyses))
        self.assertEqual(list(api.runs.values()), [True])

    def test_reports_success_when_there_is_nothing_to_analyze(self):
        api = FakeMemory({None: ([], None)})
        self.assertEqual(skill.run(api, dry_run=False, codex_bin='unused'), 0)
        self.assertEqual(list(api.runs.values()), [True])

    def test_marks_oss_only_records_and_excludes_remote_files_from_model(self):
        remote = [
            {'id': 'remote-pdf', 'name': 'remote.pdf', 'mimeType': 'application/pdf', 'sha256': None},
            {'id': 'remote-image', 'name': 'remote.jpg', 'mimeType': 'image/jpeg', 'sha256': None},
        ]
        mixed = doc(1, image=True)
        mixed['files'].extend(remote)
        oss_only = dict(doc(2), content=' ', files=remote)
        oss_with_text = dict(doc(3), files=remote)
        api = FakeMemory({None: ([mixed, oss_only, oss_with_text], None)})

        def analyze(codex, directory, records, attachments, profile):
            self.assertEqual([row['versionId'] for row in records], ['v-1', 'v-3'])
            self.assertEqual([file['name'] for file in records[0]['files']], ['sample.jpg'])
            self.assertEqual(records[1]['files'], [])
            self.assertEqual([Path(path).read_bytes() for path in attachments], [b'picture'])
            return {row['versionId']: row for row in model_response(records)['results']}

        with patch.object(api, 'request', wraps=api.request) as request, \
                patch.object(skill, 'analyze', side_effect=analyze), \
                patch.object(skill.shutil, 'which', return_value='/bin/codex'):
            self.assertEqual(skill.run(api, dry_run=False, codex_bin='codex'), 0)
            paths = [call.args[0] for call in request.call_args_list if call.kwargs.get('image')]

        self.assertEqual(paths, ['/api/files/file-1/content'])
        self.assertEqual(set(api.analyses), {1, 2, 3})
        self.assertEqual(api.analyses[2], {'versionId': 'v-2', 'tags': [], 'aliases': [],
                                           'description': '', 'images': []})
        self.assertEqual(list(api.runs.values()), [True])

    def test_oss_only_run_does_not_require_codex(self):
        oss_only = dict(doc(1), content='', files=[
            {'id': 'remote-pdf', 'name': 'remote.pdf', 'mimeType': 'application/pdf', 'sha256': None}])
        api = FakeMemory({None: ([oss_only], None)})
        with patch.object(skill.shutil, 'which') as which:
            self.assertEqual(skill.run(api, dry_run=True, codex_bin='unused'), 0)
            self.assertEqual(api.analyses, {})
            self.assertEqual(skill.run(api, dry_run=False, codex_bin='unused'), 0)
            which.assert_not_called()
        self.assertEqual(api.analyses[1]['description'], '')
        self.assertEqual(api.targets, {1: None})

    def test_backfills_target_using_local_capture_without_replacing_existing_analysis(self):
        item = dict(doc(2, analyzed=True, target_analyzed=False), content='下周三住酒店')
        api = FakeMemory({None: ([item], None)})
        original = {'versionId': 'v-2', 'tags': ['已核实'], 'description': '手工整理', 'images': []}
        api.analyses[2] = original
        target = {'precision': 'day', 'value': '2026-12-09'}

        def analyze(codex, directory, records, attachments, profile):
            self.assertEqual(records[0]['capturedLocalAt'], '2026-12-03T20:00:00+08:00')
            return {'v-2': dict(model_response(records)['results'][0], targetTime=target)}

        with patch.object(skill, 'analyze', side_effect=analyze), \
                patch.object(skill.shutil, 'which', return_value='/bin/codex'):
            self.assertEqual(skill.run(api, dry_run=False, codex_bin='codex'), 0)
        self.assertEqual(api.analyses, {2: original})
        self.assertEqual(api.targets, {2: target})
        self.assertEqual(api.notes, {})

    def test_keeps_processing_after_failed_write_and_retries_without_duplicate_note(self):
        docs = [doc(i) for i in range(1, 13)]
        api = FakeMemory({None: (docs, None)})
        api.rejected.add(2)
        api.changed.add(3)

        def analyze(codex, directory, records, attachments, profile):
            return {record['versionId']: record for record in model_response(records)['results']}

        with patch.object(skill, 'analyze', side_effect=analyze), \
                patch.object(skill.shutil, 'which', return_value='/bin/codex'):
            self.assertEqual(skill.run(api, dry_run=False, codex_bin='codex'), 1)
            self.assertEqual(set(api.analyses), set(range(1, 13)) - {2, 3})
            self.assertEqual(len(api.notes), 1)
            self.assertEqual(list(api.runs.values()), [False])
            api.rejected.clear()
            api.changed.clear()
            api.pages[None] = ([dict(row, analyzed=i in api.analyses, targetTimeAnalyzed=i in api.targets)
                                for i, row in enumerate(docs, 1)], None)
            self.assertEqual(skill.run(api, dry_run=False, codex_bin='codex'), 0)
        self.assertEqual(set(api.analyses), set(range(1, 13)))
        self.assertEqual(len(api.notes), 1)
        self.assertEqual(list(api.runs.values()), [False, True])

    def test_refuses_write_if_model_leaves_an_image_out(self):
        with self.assertRaises(skill.RunError):
            skill.checked_result(doc(1, image=True),
                                 {'tags': ['a'], 'aliases': [], 'description': '', 'images': []})


if __name__ == '__main__':
    unittest.main()


def test_scheduled_launch_waits_for_server(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    monkeypatch.setenv('ASSISTANT_API_TOKENS', 'test-only')
    with patch('sys.argv', ['run.py', '--scheduled']), patch.object(skill.Memory, 'request') as request, \
            patch.object(skill, 'run', return_value=0) as run:
        request.return_value = {'due': False}
        assert skill.main() == 0
        request.assert_called_once_with('/api/assistant/analysis-schedule')
        run.assert_not_called()
        request.return_value = {'due': True}
        assert skill.main() == 0
        run.assert_called_once()


def test_model_keeps_exact_departure_minute_without_overriding_existing_targets():
    assert 'minute' in skill.TARGET_TIME['anyOf'][0]['properties']['precision']['enum']
    ticket = doc(1)
    api = FakeMemory({None: ([ticket], None)})
    result = model_response([ticket])['results'][0]
    result['targetTime'] = {'precision': 'minute', 'value': '2026-12-10T11:43'}
    api.save(ticket, skill.checked_result(ticket, result))
    assert api.targets[1] == result['targetTime']
