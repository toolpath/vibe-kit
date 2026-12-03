"""A Fusion tool library found by name, counted, and matched to a plan's tools by GUID, without
Fusion.

    python3 -m unittest discover tests
"""

import unittest

from tp_import import library

ENTRIES = [
    ("local://Kennametal Standard Drills (Metric).json", "Kennametal Standard Drills (Metric).json"),
    ("local://Kennametal Standard Milling Tools (Metric).json", "Kennametal Standard Milling Tools (Metric).json"),
    ("cloud://Shop/Brother Alu", "Brother Alu"),
    ("cloud://Shop/Brother Alu old", "Brother Alu old"),
]

# As `ToolLibrary.toJson()` writes it.
LIBRARY = {"version": 23, "data": [
    {"guid": "B84381D5-BFC6-4D1A-94CD-39C621C5D9E2", "type": "bull nose end mill", "description": "6mm bull",
     "post-process": {"number": 7}},
    {"guid": "e673af23-809d-4a0f-a6d1-3a45ac92932a", "type": "drill", "description": "3.3 drill",
     "post-process": {"number": 3}},
    {"guid": "11111111-0000-0000-0000-000000000000", "type": "drill", "description": "unused"},
]}

# As plan.json states its tools: by the key the CAM export uses, each with its source.
PLAN_TOOLS = {
    "0750693e68251455": {"key": "0750693e68251455",
                         "source": {"kind": "fusion", "toolLibraryId": "c5", "entry": 5,
                                    "guid": "b84381d5-bfc6-4d1a-94cd-39c621c5d9e2"},
                         "assembly": {"tool": {"name": "Kennametal GOmill PRO 6mm 4F Bull R1.5"}}},
    "17fee28b1d2afae8": {"key": "17fee28b1d2afae8", "source": {"kind": "synthesized"},
                         "assembly": {"tool": {"name": "DrillSynth 4.5 mm l9.5250 118.0deg"}}},
    "375f99162eb7c23a": {"key": "375f99162eb7c23a",
                         "source": {"kind": "fusion", "guid": "99999999-0000-0000-0000-000000000000"},
                         "assembly": {"tool": {"name": "A tool of another library"}}},
}


class FindLibraries(unittest.TestCase):
    def test_an_exact_name_wins_over_names_holding_it(self):
        self.assertEqual(library.find_libraries("brother alu", ENTRIES), ["cloud://Shop/Brother Alu"])
        self.assertEqual(library.find_libraries("Kennametal Standard Drills (Metric).json", ENTRIES),
                         ["local://Kennametal Standard Drills (Metric).json"])

    def test_a_part_of_a_name_finds_every_library_holding_it(self):
        self.assertEqual(len(library.find_libraries("kennametal", ENTRIES)), 2)
        self.assertEqual(library.find_libraries("milling  tools", ENTRIES),
                         ["local://Kennametal Standard Milling Tools (Metric).json"])
        self.assertEqual(library.find_libraries("Haas", ENTRIES), [])

    def test_a_library_shown_under_several_locations_is_one_choice(self):
        entries = ENTRIES + [("cloud://Shop/Brother Alu", "Brother Alu"), ("cloud://Shop/Brother Alu old", "Brother Alu old")]
        self.assertEqual(library.find_libraries("brother alu", entries), ["cloud://Shop/Brother Alu"])
        self.assertEqual(library.find_libraries("brother", entries), ["cloud://Shop/Brother Alu", "cloud://Shop/Brother Alu old"])


class LibraryTools(unittest.TestCase):
    def test_a_library_is_counted_by_tool_type(self):
        self.assertEqual(library.library_summary(LIBRARY), {"tools": 3, "kinds": {"drill": 2, "bull nose end mill": 1}})
        self.assertEqual(library.library_summary({}), {"tools": 0, "kinds": {}})

    def test_plan_tools_match_library_tools_by_guid_whatever_its_case(self):
        tools, report = library.library_tools(PLAN_TOOLS, LIBRARY)
        self.assertEqual(list(tools), ["0750693e68251455"])
        self.assertIs(tools["0750693e68251455"], LIBRARY["data"][0])
        self.assertEqual(report, {"matched": 1, "rebuilt": ["DrillSynth 4.5 mm l9.5250 118.0deg",
                                                            "A tool of another library"]})

    def test_a_plan_tool_without_a_name_is_named_by_its_key(self):
        _, report = library.library_tools({"ab": {}}, LIBRARY)
        self.assertEqual(report, {"matched": 0, "rebuilt": ["ab"]})


if __name__ == "__main__":
    unittest.main()
