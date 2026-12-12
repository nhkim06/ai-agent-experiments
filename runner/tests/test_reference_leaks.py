"""비공개 참조 프로젝트 대조(workspace.find_reference_matches): 확정과 의심의 구분."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "runner"))
sys.path.insert(0, str(REPO / "sandbox"))

import stages  # noqa: E402
import workspace as w  # noqa: E402

SMALL = b"package com.example;\n\npublic enum Kind {\n    TRANSFER,\n    CANCEL\n}\n"
BIG = ("package com.example;\n\nimport java.util.List;\n\n/** doc */\npublic class Mover {\n"
       + "".join(f"    // step {i}\n    public int step{i}(int a, int b) {{ if (a > b) {{ return a - b + {i}; }} "
                 f"return List.of(a, b, {i}).size(); }}\n" for i in range(20)) + "}\n").encode()


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


class ReferenceMatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        ref = cls.ref = cls.tmp / "ref"
        (ref / "reference" / "src").mkdir(parents=True)
        (ref / "reference" / "src" / "Kind.java").write_bytes(SMALL)
        (ref / "reference" / "src" / "Mover.java").write_bytes(BIG)
        git(ref, "init", "-q")
        git(ref, "add", "-A")
        git(ref, "commit", "-qm", "s1")
        git(ref, "tag", "ref-S1")
        old_big = BIG
        (ref / "reference" / "src" / "Mover.java").write_bytes(BIG.replace(b"step", b"move"))  # 다음 단계에서 바뀜
        (ref / "mutants").mkdir()
        patch = ("diff --git a/src/Kind.java b/src/Kind.java\n--- a/src/Kind.java\n+++ b/src/Kind.java\n"
                 "@@ -3,4 +3,3 @@\n public enum Kind {\n-    TRANSFER,\n-    CANCEL\n+    TRANSFER\n }\n")
        (ref / "mutants" / "M01.patch").write_text(patch, encoding="utf-8")
        (ref / "mutants" / "catalog.json").write_text(json.dumps(
            {"mutants": [{"id": "M01", "stages": "S1", "patch": "M01.patch"}]}), encoding="utf-8")
        git(ref, "add", "-A")
        git(ref, "commit", "-qm", "s2")
        cls.old_big = old_big
        cls.index = w.reference_index(ref, REPO)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def check(self, files: dict[str, bytes]):
        d = Path(tempfile.mkdtemp(dir=self.tmp))
        for rel, data in files.items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_bytes(data)
        return w.find_reference_matches(d, self.ref, repo_root=REPO, index=self.index)

    def test_common_small_file_is_only_suspicion(self):
        v, s = self.check({"src/main/java/Kind.java": SMALL})
        self.assertEqual(v, [])
        self.assertEqual([x["kind"] for x in s], ["COMMON_FILE_MATCH"])

    def test_distinctive_copy_is_violation_even_renamed_or_reformatted(self):
        for data in (BIG, BIG.replace(b"\n", b"\r\n"), BIG.replace(b"// step", b"// changed comment")):
            v, s = self.check({"x/Other.java": data})
            self.assertEqual(len(v), 1, data[:40])

    def test_earlier_tag_version_is_indexed(self):
        v, _ = self.check({"Mover.java": self.old_big})  # 작업 트리에는 없는 ref-S1 판
        self.assertEqual(len(v), 1)

    def test_mutant_patch_and_patched_file(self):
        v, _ = self.check({"a.patch": (self.ref / "mutants" / "M01.patch").read_bytes()})
        self.assertEqual(len(v), 1)
        _, s = self.check({"Kind.java": SMALL.replace(b"    TRANSFER,\n    CANCEL\n", b"    TRANSFER\n")})
        self.assertTrue(any("M01:" in x["reference"] for x in s))  # 결함 적용 후 파일도 대상(소형 → 의심)

    def test_near_copy_is_similarity_suspicion(self):
        v, s = self.check({"Mover.java": BIG.replace(b"public int step3", b"public int stepThree")})
        self.assertEqual(v, [])
        self.assertEqual([x["kind"] for x in s], ["HIGH_SIMILARITY"])

    def test_unrelated_code_has_no_findings(self):
        other = b"package q;\nclass Z { int f(int x) { while (x > 0) { x--; } return x * 7; } }\n" * 30
        self.assertEqual(self.check({"Z.java": other}), ([], []))

    def test_baseline_copies_are_excluded(self):
        base = next(p for p in (REPO / "baseline").rglob("*.java"))
        self.assertEqual(self.check({"copy.java": base.read_bytes()}), ([], []))


class ReferenceDirConfigTest(unittest.TestCase):
    def test_required_for_main_experiment_and_must_be_separate(self):
        self.assertTrue(stages.reference_dir_problems({}, REPO, repeat=1))
        self.assertEqual(stages.reference_dir_problems({}, REPO, repeat=0), [])
        with tempfile.TemporaryDirectory() as t:
            ref = Path(t) / "ref"
            (ref / "reference").mkdir(parents=True)
            (ref / "mutants").mkdir()
            self.assertEqual(stages.reference_dir_problems({"REFERENCE_PROJECT_DIR": str(ref)}, REPO, 1), [])
            self.assertTrue(stages.reference_dir_problems(
                {"REFERENCE_PROJECT_DIR": str(ref), "EVAL_PROJECT_DIR": str(ref)}, REPO, 1))
            self.assertTrue(stages.reference_dir_problems({"REFERENCE_PROJECT_DIR": str(REPO / "runner")}, REPO, 1))


if __name__ == "__main__":
    unittest.main()
