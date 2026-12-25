from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import resume as r


class BatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "input.txt"
        self.source.write_bytes(b"raw")
        self.dest = self.root / "final.txt"
        self.manifest = self.root / "batch.json"
        self.job = dict(id="A", inputs=["input.txt"], params={"width": 40}, output="final.txt")
        self.save(self.job)

    def save(self, *items):
        self.manifest.write_bytes(r.encode(dict(jobs=list(items))))

    def plan(self):
        with redirect_stdout(StringIO()) as result:
            status = r.main(["plan", str(self.manifest)])
        return status, result.getvalue()

    def accepted(self):
        status, text = self.plan()
        self.assertEqual(status, 1)
        code = text.splitlines()[0].split()[-1]
        self.assertFalse((self.root / r.STATE).exists())
        self.dest.write_bytes(b"ok")
        with redirect_stdout(StringIO()):
            self.assertEqual(r.main(["accept", str(self.manifest), "A", code, "--checked"]), 0)
        self.assertEqual(self.plan()[0], 0)
        return code

    def test_missing_item_only(self):
        self.accepted()
        self.save(self.job, dict(self.job, id="B", output="second.txt"))
        code, text = self.plan()
        self.assertEqual(code, 1)
        self.assertIn("A  可跳过", text)
        self.assertIn("B  待生成", text)

    def test_equal_size_dependency_changed(self):
        code = self.accepted()
        self.source.write_bytes(b"new")
        self.assertIn("需复核 1", self.plan()[1])
        with self.assertRaises(r.Invalid):
            r.accept(self.root, self.job, code)

    def test_params_changed(self):
        self.accepted()
        self.job["params"]["width"] = 42
        self.save(self.job)
        self.assertIn("需复核 1", self.plan()[1])

    def test_precise_param_change(self):
        template = self.manifest.read_bytes()
        prefix = b'1.' + b'0' * 16
        self.manifest.write_bytes(template.replace(b'40', prefix + b'1'))
        old = self.accepted()
        self.manifest.write_bytes(template.replace(b'40', prefix + b'2'))
        self.assertIn("需复核 1", self.plan()[1])
        with self.assertRaises(r.Invalid):
            r.accept(self.root, r.load(self.manifest)["A"], old)

    def test_nested_numbers_and_strings(self):
        template = self.manifest.read_bytes()
        values = [b'1', b'1.0', b'1e0', b'"1"', b'0.1', b'"0.1"']
        results = set()
        for value in values:
            self.manifest.write_bytes(template.replace(b'40', b'[' + value + b']'))
            results.add(r.ticket(self.root, r.load(self.manifest)["A"]))
        self.assertEqual(len(results), len(values))
        self.manifest.write_bytes(template.replace(b'40', b'0.1'))
        self.accepted()

    def test_no_abbreviated_flags(self):
        code = r.ticket(self.root, self.job)
        self.dest.write_bytes(b"ready")
        for args in [["--d"], ["accept", str(self.manifest), "A", code, "--c"]]:
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                r.main(args)
            self.assertEqual(exc.exception.code, 2)
        self.assertFalse((self.root / r.STATE).exists())

    def test_output_changed_or_missing(self):
        self.accepted()
        self.dest.write_bytes(b"no")
        self.assertIn("需复核 1", self.plan()[1])
        self.dest.unlink()
        self.assertIn("待生成 1", self.plan()[1])

    def test_unverified_and_empty_products(self):
        code = r.ticket(self.root, self.job)
        self.dest.write_bytes(b"not checked")
        _, text = self.plan()
        self.assertIn("需复核 1", text)
        self.assertNotIn(code, text)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            r.main(["accept", str(self.manifest), "A", code])
        self.dest.write_bytes(b"")
        with self.assertRaises(r.Invalid):
            r.accept(self.root, self.job, code)
        self.assertIn("受阻 1", self.plan()[1])

    def test_missing_source(self):
        self.accepted()
        self.source.unlink()
        self.assertIn("受阻 1", self.plan()[1])

    def test_corrupt_receipt_not_overwritten(self):
        code = self.accepted()
        receipt = next((self.root / r.STATE).iterdir())
        old = receipt.read_bytes()
        r.accept(self.root, self.job, code)
        self.assertEqual(old, receipt.read_bytes())
        receipt.write_bytes(b"broken")
        self.assertIn("受阻 1", self.plan()[1])
        with self.assertRaises(r.Invalid):
            r.accept(self.root, self.job, code)
        self.assertEqual(receipt.read_bytes(), b"broken")

    def test_overlapping_paths(self):
        for change in [dict(id="B", output="FINAL.TXT"), dict(output="two.txt"),
                       dict(id="B", output="input.txt"), dict(id="B", output="batch.json")]:
            self.save(self.job, dict(self.job, **change))
            with self.assertRaises(r.Invalid):
                r.load(self.manifest)

    def test_escape_and_reserved_paths(self):
        for name in ("../a", "/a", "a//b", r"..\a", "x:ads", r.STATE + "/x", "ok./a"):
            self.save(dict(self.job, output=name))
            with self.assertRaises(r.Invalid):
                r.load(self.manifest)

    def test_reparse_points(self):
        status = type("Entry", (), {"st_mode": 0o040755, "st_file_attributes": 0x400})
        with self.assertRaises(r.Invalid):
            r.check_type(status, True)

    def test_changed_while_reviewing(self):
        code = r.ticket(self.root, self.job)
        self.dest.write_bytes(b"ok")
        with patch.object(r, "ticket", side_effect=[code, "changed"]):
            with self.assertRaises(r.Invalid):
                r.accept(self.root, self.job, code)
        self.assertFalse((self.root / r.STATE).exists())

    def test_demo(self):
        with redirect_stdout(StringIO()) as result:
            self.assertEqual(r.main(["--demo"]), 0)
        self.assertIn("可跳过 3", result.getvalue())
        self.assertIn("需复核 3", result.getvalue())


if __name__ == "__main__":
    unittest.main()
