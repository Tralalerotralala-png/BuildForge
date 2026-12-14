import json
import tempfile
import unittest
from pathlib import Path

from state_io import load_json


class StateIoTests(unittest.TestCase):
    def test_missing_file_returns_fallback_without_backup(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            fallback = {'fresh': True}
            self.assertEqual(load_json(path, fallback, label='test state'), fallback)
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_invalid_json_is_preserved_before_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            path.write_text('{not-json', encoding='utf-8')
            result = load_json(path, {'fresh': True}, label='test state')
            self.assertEqual(result, {'fresh': True})
            backups = list(Path(d).glob('state.json.corrupt-*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding='utf-8'), '{not-json')

    def test_invalid_shape_is_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.json'
            path.write_text(json.dumps([]), encoding='utf-8')
            self.assertEqual(
                load_json(path, {}, label='test state', validate=lambda value: isinstance(value, dict)),
                {},
            )
            self.assertEqual(len(list(Path(d).glob('state.json.corrupt-*'))), 1)


if __name__ == '__main__':
    unittest.main()
