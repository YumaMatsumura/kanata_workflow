"""Check local Skill metadata and Kickoff references without running an AI or setup."""

from pathlib import Path
import posixpath
import re
import runpy
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
SKILL_DIRECTORIES = sorted(path for path in SKILLS.iterdir() if path.is_dir())

KICKOFF_TABLE = """| Type | Skill |
| --- | --- |
| `fix` | `skills/kanata-fix/SKILL.md` |
| `refactor` | `skills/kanata-refactor/SKILL.md` |
| Add (`feat`) | `skills/kanata-feat/SKILL.md` |"""


class SkillLoader(yaml.SafeLoader):
    """Reject duplicate keys instead of silently overriding a policy or name."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError(f"Duplicate YAML key in mapping at {node.start_mark}")
        return mapping


def kickoff_rows(markdown):
    """Read the first two cells of pipe-prefixed rows outside examples and comments."""
    fence = None
    in_comment = False
    for line in markdown.expandtabs(4).splitlines():
        if in_comment:
            _, end, line = line.partition("-->")
            in_comment = not end
        if line.startswith("    ") or not line.strip():
            continue
        line = line.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = None
            continue
        marker = re.match(r"`{3,}|~{3,}", line)
        if marker:
            fence = marker.group()
            continue
        line = re.sub(r"<!--.*?-->", "", line)
        line, start, _ = line.partition("<!--")
        in_comment = bool(start)
        cells = line.strip().split("|")
        if len(cells) >= 3 and not cells[0]:
            yield cells[1], cells[2].strip()


def reference_target(cell):
    """Accept a workflow path or a simple inline link, checking its destination."""
    link = re.fullmatch(r"\[[^]]*\]\(([^()\s]+)\)", cell)
    if not link:
        return cell[1:-1] if cell.startswith("`") and cell.endswith("`") else cell
    target = link.group(1)
    if target.startswith("."):
        return posixpath.normpath(f"skills/kanata-kickoff/{target}")
    return target


class SkillContractTests(unittest.TestCase):
    def test_setup_matches_skill_directories(self):
        registered = runpy.run_path(str(ROOT / "scripts/setup.py"))["SKILL_NAMES"]
        self.assertCountEqual(registered, [path.name for path in SKILL_DIRECTORIES])

    def test_skill_frontmatter(self):
        for directory in SKILL_DIRECTORIES:
            with self.subTest(skill=directory.name):
                path = directory / "SKILL.md"
                self.assertTrue(path.is_file(), path)
                lines = path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines[:1], ["---"], "Missing frontmatter start")
                self.assertIn("---", lines[1:], "Missing frontmatter end")
                end = lines.index("---", 1)
                metadata = yaml.load("\n".join(lines[1:end]), Loader=SkillLoader)
                self.assertIsInstance(metadata, dict)
                self.assertEqual(metadata.get("name"), directory.name)
                description = metadata.get("description")
                self.assertIsInstance(description, str)
                self.assertTrue(description.strip(), "Empty description")
                self.assertTrue(any(line.strip() for line in lines[end + 1 :]), "Empty skill body")

    def assert_interface(self, interface):
        self.assertIsInstance(interface, dict)
        display_name = interface.get("display_name")
        self.assertIsInstance(display_name, str)
        self.assertTrue(display_name.strip(), "Empty display_name")
        for key in ("short_description", "default_prompt"):
            if key in interface:
                self.assertIsInstance(interface[key], str, key)

    def test_openai_configuration(self):
        for directory in SKILL_DIRECTORIES:
            with self.subTest(skill=directory.name):
                path = directory / "agents/openai.yaml"
                self.assertTrue(path.is_file(), path)
                config = yaml.load(path.read_text(encoding="utf-8"), Loader=SkillLoader)
                self.assertIsInstance(config, dict)
                self.assert_interface(config.get("interface"))
                self.assertIsInstance(config.get("policy"), dict)
                self.assertIs(config["policy"].get("allow_implicit_invocation"), False)

    def test_optional_interface_strings(self):
        base = {"display_name": "Example"}
        self.assert_interface(base)
        for key in ("short_description", "default_prompt"):
            self.assert_interface({**base, key: "Any text"})
            for value in ([], {}, None, False, 1):
                with self.subTest(key=key, value=value), self.assertRaises(AssertionError):
                    self.assert_interface({**base, key: value})

    def assert_kickoff_references(self, kickoff):
        # 作業種別と参照先の対応だけを検査し、日本語の説明や行順には依存しない。
        rows = list(kickoff_rows(kickoff))
        for task in ("feat", "fix", "refactor"):
            paths = [reference_target(cell) for kind, cell in rows if f"`{task}`" in kind]
            expected = f"skills/kanata-{task}/SKILL.md"
            self.assertEqual(paths, [expected], task)
            self.assertTrue((ROOT / expected).is_file(), expected)

    def test_kickoff_references(self):
        kickoff = (SKILLS / "kanata-kickoff/SKILL.md").read_text(encoding="utf-8")
        self.assert_kickoff_references(kickoff)

    def test_kickoff_table_formats(self):
        indented = "\n".join(f"  {row}  " for row in KICKOFF_TABLE.splitlines())
        self.assert_kickoff_references(indented)
        self.assert_kickoff_references(f"```md\n{KICKOFF_TABLE}\n```\n\n{KICKOFF_TABLE}")
        for target in ("../kanata-feat/SKILL.md", "skills/kanata-feat/SKILL.md"):
            linked = KICKOFF_TABLE.replace("`skills/kanata-feat/SKILL.md`", f"[Feature]({target})")
            self.assert_kickoff_references(linked)

    def test_invalid_kickoff_references(self):
        rest, feat = KICKOFF_TABLE.rsplit("\n", 1)
        wrong_link = "[skills/kanata-feat/SKILL.md](../kanata-fix/SKILL.md)"
        cases = {
            "missing": rest,
            "duplicate": f"{KICKOFF_TABLE}\n{feat}",
            "swapped": rest.replace("`fix`", "`feat`") + "\n" + feat.replace("`feat`", "`fix`"),
            "wrong link": KICKOFF_TABLE.replace("`skills/kanata-feat/SKILL.md`", wrong_link),
            "code": f"{rest}\n\n```md\n{feat}\n```",
            "tilde": f"{rest}\n\n~~~\n{feat}\n~~~",
            "indented code": f"{rest}\n\n    {feat}",
            "comment": f"<!--\n{KICKOFF_TABLE}\n-->",
        }
        for case, markdown in cases.items():
            with self.subTest(case=case), self.assertRaises(AssertionError):
                self.assert_kickoff_references(markdown)


if __name__ == "__main__":
    unittest.main()
