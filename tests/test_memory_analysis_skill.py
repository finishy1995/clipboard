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


def doc(index, *, analyzed=False, image=False):
    content = b'picture'
    files = [{'id': 'file-1', 'name': 'sample.jpg', 'mimeType': 'image/jpeg',
              'size': len(content), 'sha256': hashlib.sha256(content).hexdigest()}] if image else []
    return {'id': f'doc-{index}', 'versionId': f'v-{index}', 'analyzed': analyzed,
            'content': '一条示例记录', 'capturedAt': '2026-12-03T12:00:00Z', 'files': files}


class FakeMemory(skill.Memory):
    def __init__(self, pages):
        self.pages = pages
        self.analyses = {}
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
         'note': '待确认' if record['versionId'] == 'v-2' else None, 'question': None}
        for record in records]}


class MemorySkillTest(unittest.TestCase):
    def test_processes_thirty_pending_versions_in_three_batches(self):
        docs = [doc(i, analyzed=i in {0, 9, 32}, image=i == 2) for i in range(33)]
        api = FakeMemory({None: (docs[:7], 'a'), 'a': (docs[7:23], 'b'), 'b': (docs[23:], None)})
        calls = []

        def run_model(command, **kwargs):
            self.assertNotIn('ASSISTANT_API_TOKENS', kwargs['env'])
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
        self.assertEqual(list(api.runs.values()), [True])

    def test_reports_success_when_there_is_nothing_to_analyze(self):
        api = FakeMemory({None: ([], None)})
        self.assertEqual(skill.run(api, dry_run=False, codex_bin='unused'), 0)
        self.assertEqual(list(api.runs.values()), [True])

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
            api.pages[None] = ([dict(row, analyzed=i in api.analyses)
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
