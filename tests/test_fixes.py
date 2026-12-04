"""The known fixes for Fusion's messages, and how a round of them is judged and reported."""

import unittest

from tp_import import fixes

COLLISION = "A contour was not machined because the given lead parameters would cause a collision!\nNo passes to link.\n"
DROPPED = "Lead-out is dropped due to linking constraint.\n"


def row(name, strategy="contour2d", warning=None, toolpath=True, **more):
    r = {"setup": "1 -Z", "name": name, "strategy": strategy, "hasToolpath": toolpath, "hasWarning": bool(warning),
         "hasError": False, "isGenerating": False, "isSuppressed": False, **more}
    if warning:
        r["warning"] = warning
    return r


class Fixes(unittest.TestCase):
    def test_each_known_message_has_its_fix(self):
        self.assertEqual(fixes.fixes_for(row("a", warning=COLLISION, toolpath=False)),
                         {"entry_distance": "0 mm", "entry_radius": "0.1 mm", "entry_verticalRadius": "0 mm",
                          "exit_sameAsEntry": "true"})
        self.assertEqual(fixes.fixes_for(row("b", warning=DROPPED)), {"exit_sameAsEntry": "false", "doLeadOut": "false"})
        both = fixes.fixes_for(row("c", warning=COLLISION + DROPPED))
        self.assertEqual((both["entry_radius"], both["exit_sameAsEntry"], both["doLeadOut"]), ("0.1 mm", "false", "false"))
        self.assertEqual(fixes.fixes_for(row("d", "scallop", "Boundary Overlap is not allowed to use with shaft/holder")),
                         {"boundaryOverlap": "0 mm"})

    def test_what_has_no_known_fix_is_left_alone(self):
        for r in (row("ok"), row("e", warning="Some contours were not machined."),
                  row("f", "adaptive", "Top height is below the stock in the cutting area."),
                  row("g", "adaptive", COLLISION), row("never generated", toolpath=False)):
            with self.subTest(r["name"]):
                self.assertEqual(fixes.fixes_for(r), {})

    def test_fusion_generates_every_operation_but_a_note_a_suppressed_and_a_protected_one(self):
        self.assertTrue(fixes.generates(row("1 Face", "face")))
        self.assertTrue(fixes.generates({"strategy": "face"}))  # an import summary's row states only what it is
        for r in (row("2 (note)", "manual"), row("3", isSuppressed=True), row("4 (MW)", isProtected=True)):
            with self.subTest(r["name"]):
                self.assertFalse(fixes.generates(r))

    def test_the_kit_counts_a_protected_operation_but_not_a_note_or_a_suppressed_one(self):
        for r in (row("1 Face", "face"), {"strategy": "face"}, row("4 (MW)", isProtected=True)):
            with self.subTest(r.get("name")):
                self.assertTrue(fixes.counted(r))
        for r in (row("2 (note)", "manual"), row("3", isSuppressed=True)):
            with self.subTest(r["name"]):
                self.assertFalse(fixes.counted(r))
        self.assertTrue(fixes.flagged(row("p", toolpath=False, isProtected=True), fixes.counted))

    def test_a_note_a_suppressed_and_a_protected_operation_are_not_flagged(self):
        self.assertFalse(fixes.flagged(row("12 Rough (note)", "manual", toolpath=False)))
        self.assertFalse(fixes.flagged(row("x", toolpath=False, isSuppressed=True)))
        self.assertFalse(fixes.flagged(row("p", toolpath=False, isProtected=True)))
        self.assertTrue(fixes.flagged(row("y", toolpath=False)))
        self.assertTrue(fixes.flagged(row("z", warning=DROPPED)))
        self.assertFalse(fixes.flagged(row("clean")))

    def test_a_fix_is_kept_only_where_its_message_went_and_a_toolpath_came(self):
        before = row("a", warning=COLLISION, toolpath=False)
        self.assertTrue(fixes.helped(before, row("a")))
        self.assertTrue(fixes.helped(before, row("a", warning="Ramp Clearance Height: something milder")))
        self.assertFalse(fixes.helped(before, row("a", warning=COLLISION, toolpath=False)))
        self.assertFalse(fixes.helped(before, row("a", toolpath=False)))
        self.assertFalse(fixes.helped(before, row("a", hasError=True)))
        self.assertFalse(fixes.helped(row("b", warning=DROPPED), row("b", warning=DROPPED)))

    def test_the_report_counts_and_groups(self):
        rows = [row("1 ok"), row("2 fixed"), row("3 stuck", warning="Some contours were not\n machined."),
                row("4 stuck", warning="Some contours were not\n machined."), row("5 (note)", "manual", toolpath=False),
                row("6 busy", isGenerating=True, toolpath=False), row("7 (MW)", "cld", toolpath=False, isProtected=True)]
        self.assertEqual(fixes.report(rows, ["1 -Z / 2 fixed"], [], ["1 -Z / 6 busy"]), {
            "operations": 6, "clean": 2, "fixed": ["1 -Z / 2 fixed"],
            "remaining": {"Some contours were not machined.": ["1 -Z / 3 stuck", "1 -Z / 4 stuck"],
                          "no toolpath, and no message": ["1 -Z / 6 busy", "1 -Z / 7 (MW)"]},
            "toolpathRefused": ["1 -Z / 5 (note)"], "stillGenerating": ["1 -Z / 6 busy"],
        })
        self.assertEqual(fixes.report([row("1 ok")], [], []), {"operations": 1, "clean": 1})


if __name__ == "__main__":
    unittest.main()
