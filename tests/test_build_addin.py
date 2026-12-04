"""The add-in's build (`packaging/build_addin.py`) and how the built add-in finds its kit and key.

    python3 -m unittest discover tests
"""

import importlib.util
import os
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "addin", "Toolpath"))
import chat_core  # noqa: E402

_spec = importlib.util.spec_from_file_location("build_addin", os.path.join(ROOT, "packaging", "build_addin.py"))
build_addin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_addin)


def touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()


class CopyList(unittest.TestCase):
    def test_the_add_in_and_the_kit_and_nothing_else(self):
        dests = [dest for _, dest in build_addin.copy_list(ROOT)]
        self.assertEqual(dests, sorted(dests))
        for name in ("Toolpath.py", "Toolpath.manifest", "chat_core.py", "palette/index.html",
                     "resources/16x16.png", "kit/loader.py", "kit/.claude-plugin/plugin.json",
                     "kit/skills/toolpath-plan/SKILL.md", "kit/engine/defaults.json", "kit/CHANGELOG.md"):
            self.assertIn(name, dests)
        for dest in dests:
            parts = dest.split("/")
            self.assertFalse(set(parts) & {"__pycache__", "tests", "fusion_tests", "devtools", "docs", "addin", ".git"},
                             dest)
            self.assertFalse(dest.endswith((".pyc", ".DS_Store")), dest)
        self.assertNotIn("kit/.mcp.json", dests)
        self.assertNotIn("kit/README.md", dests)

    def test_skipped_names(self):
        for name in ("__pycache__", "x.pyc", ".DS_Store", "tests", "fusion_tests", "devtools", "docs", "addin", ".git"):
            self.assertTrue(build_addin.skipped(name), name)
        for name in ("loader.py", "chat.css", "test_x.txt"):
            self.assertFalse(build_addin.skipped(name), name)


class Version(unittest.TestCase):
    def test_the_sha_is_appended_when_known(self):
        self.assertEqual(build_addin.version_string("0.1.0", "abc1234"), "0.1.0+abc1234")
        self.assertEqual(build_addin.version_string("0.1.0", None), "0.1.0")

    def test_the_add_in_reads_its_version_file(self):
        with tempfile.TemporaryDirectory() as addin:
            self.assertEqual(chat_core.addin_version(addin), "dev")
            with open(os.path.join(addin, "VERSION"), "w") as f:
                f.write("0.1.0+abc1234\n")
            self.assertEqual(chat_core.addin_version(addin), "0.1.0+abc1234")
        self.assertEqual(chat_core.build_line("dev", "/k"), "Toolpath add-in dev · kit at /k")


class Guard(unittest.TestCase):
    def test_refuses_a_folder_it_did_not_make(self):
        with tempfile.TemporaryDirectory() as out:
            touch(os.path.join(out, "mine.txt"))
            with self.assertRaises(build_addin.Refused):
                build_addin.build(out, "1")
            self.assertTrue(os.path.isfile(os.path.join(out, "mine.txt")))

    def test_refuses_a_file_a_folder_inside_the_sources_and_a_path_like_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            touch(os.path.join(tmp, "f"))
            for out in (os.path.join(tmp, "f"), os.path.join(ROOT, "engine", "out")):
                with self.assertRaises(build_addin.Refused):
                    build_addin.check_out(out, ROOT)
            with self.assertRaises(build_addin.Refused):
                build_addin.build(os.path.join(tmp, "new"), "../x")
            self.assertFalse(os.path.exists(os.path.join(tmp, "new")))

    def test_an_empty_folder_or_an_earlier_build_is_fine(self):
        with tempfile.TemporaryDirectory() as out:
            build_addin.check_out(out, ROOT)
            touch(os.path.join(out, "Toolpath", "x"))
            touch(os.path.join(out, build_addin.MARKER))
            build_addin.check_out(out, ROOT)


class Build(unittest.TestCase):
    def test_a_real_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "build")
            build_addin.build(out, "9.9.9")
            archive = build_addin.build(out, "9.9.9+abc")  # again over the first: an earlier build
            self.assertEqual(sorted(os.listdir(out)), sorted([build_addin.MARKER, "Toolpath", "Toolpath-9.9.9+abc.zip"]))
            addin = os.path.join(out, "Toolpath")
            self.assertTrue(chat_core.is_kit(os.path.join(addin, "kit")))
            self.assertEqual(chat_core.addin_version(addin), "9.9.9+abc")
            for folder, dirs, files in os.walk(addin):
                self.assertNotIn("__pycache__", dirs, folder)
                self.assertNotIn("tests", dirs, folder)
            with zipfile.ZipFile(archive) as zf:
                names = zf.namelist()
                self.assertEqual({n.split("/")[0] for n in names}, {"Toolpath"})
                for name in ("kit/loader.py", "Toolpath.py", "Toolpath.manifest", "VERSION"):
                    self.assertIn(f"Toolpath/{name}", names)
                self.assertFalse(any("__pycache__" in n or "/tests/" in n or n.startswith("/") for n in names))
                with open(os.path.join(ROOT, "addin", "Toolpath", "resources", "32x32.png"), "rb") as f:
                    self.assertEqual(zf.read("Toolpath/resources/32x32.png"), f.read())


class BundledKit(unittest.TestCase):
    def test_found_when_kit_root_is_unset_or_stale(self):
        with tempfile.TemporaryDirectory() as home:
            addin = os.path.join(home, "Add-ins", "Toolpath")
            for name in chat_core.KIT_FILES:
                touch(os.path.join(addin, "kit", name))
            bundled = os.path.join(addin, "kit")
            old_build = os.path.join(home, "Old", "Toolpath", "kit")
            os.makedirs(os.path.join(home, "not-a-kit"))
            for kit_root in (None, old_build, os.path.join(home, "not-a-kit")):
                found = chat_core.discover(chat_core.Settings(kit_root=kit_root), home, addin, "")
                self.assertEqual(found.kit_root, bundled, kit_root)


class KeyFile(unittest.TestCase):
    def test_the_default_key_file_is_used_when_none_is_set(self):
        with tempfile.TemporaryDirectory() as home:
            addin = os.path.join(home, "a", "b")
            self.assertIsNone(chat_core.discover(chat_core.Settings(), home, addin, "").toolpath_api_key_file)
            key = os.path.join(home, ".toolpath", "api-key")
            touch(key)
            self.assertEqual(chat_core.discover(chat_core.Settings(), home, addin, "").toolpath_api_key_file, key)
            mine = chat_core.Settings(toolpath_api_key_file=os.path.join(home, "mine"))
            self.assertEqual(chat_core.discover(mine, home, addin, "").toolpath_api_key_file, os.path.join(home, "mine"))
            self.assertIn("toolpath_api_key_file", chat_core.DISCOVERED)


if __name__ == "__main__":
    unittest.main()
