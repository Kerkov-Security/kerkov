"""CVSS scores and vector rules, checked against published reference values."""

import itertools
import unittest

from kerkov.core.cvss.macrovectors import MACROVECTOR_SCORES
from kerkov.core.cvss.scoring import base_score, full_score, nomenclature
from kerkov.core.cvss.vector import CvssVectorError, parse_vector

# Vectors and scores from FIRST's v3.1 Examples document and v3.1 calculator.
V31_REFERENCE = {
    "AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H": (10.0, "Critical"),
    "AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H": (9.8, "Critical"),
    "AV:N/AC:L/PR:L/UI:N/S:C/C:H/I:H/A:H": (9.9, "Critical"),
    "AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N": (7.5, "High"),
    "AV:L/AC:L/PR:L/UI:N/S:U/C:H/I:H/A:H": (7.8, "High"),
    "AV:N/AC:L/PR:L/UI:N/S:C/C:L/I:L/A:N": (6.4, "Medium"),
    "AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N": (6.1, "Medium"),
    "AV:N/AC:H/PR:N/UI:R/S:U/C:L/I:N/A:N": (3.1, "Low"),
    "AV:P/AC:H/PR:H/UI:R/S:U/C:L/I:N/A:N": (1.6, "Low"),
    "AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:N": (0.0, "None"),
    "AV:N/AC:L/PR:N/UI:N/S:C/C:N/I:N/A:N": (0.0, "None"),
}

# From `vectorFiles/base-threat-scores` in github.com/FIRSTdotorg/cvss-resources.
V40_REFERENCE = {
    "AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N": (9.2, "Critical"),
    "AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:H/SI:H/SA:H": (10.0, "Critical"),
    "AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N": (9.3, "Critical"),
    "AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:N/VA:N/SC:N/SI:N/SA:N": (8.7, "High"),
    "AV:L/AC:L/AT:N/PR:L/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N": (8.5, "High"),
    "AV:N/AC:L/AT:N/PR:H/UI:N/VC:L/VI:L/VA:N/SC:N/SI:N/SA:N": (5.1, "Medium"),
    "AV:P/AC:H/AT:P/PR:H/UI:A/VC:L/VI:L/VA:L/SC:L/SI:L/SA:L": (1.0, "Low"),
    "AV:N/AC:L/AT:N/PR:N/UI:N/VC:N/VI:N/VA:N/SC:N/SI:N/SA:N": (0.0, "None"),
}

V40 = "CVSS:4.0/AV:N/AC:L/AT:P/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N"


class ReferenceScoreTest(unittest.TestCase):
    def test_v31_base_scores(self) -> None:
        for metrics, expected in V31_REFERENCE.items():
            with self.subTest(metrics=metrics):
                score = base_score(parse_vector(f"CVSS:3.1/{metrics}"))
                self.assertEqual((score.value, score.severity), expected)

    def test_v40_base_scores(self) -> None:
        for metrics, expected in V40_REFERENCE.items():
            with self.subTest(metrics=metrics):
                vector = parse_vector(f"CVSS:4.0/{metrics}")
                score = base_score(vector)
                self.assertEqual((score.value, score.severity), expected)
                self.assertEqual(full_score(vector), score)

    def test_v40_halves_round_up(self) -> None:
        """Plain floats give 8.5 here, a bug fixed upstream in November 2024."""
        vector = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:P/VC:H/VI:L/VA:N/SC:H/SI:H/SA:H"
        self.assertEqual(base_score(parse_vector(vector)).value, 8.6)

    def test_v40_threat_and_environment_change_only_the_full_score(self) -> None:
        # The last two are sample vectors from the specification, scored with Red
        # Hat's `cvss` 3.6.
        cases = {
            f"{V40}/E:A": (9.2, 9.2, "CVSS-BT"),
            f"{V40}/E:P": (9.2, 8.2, "CVSS-BT"),
            f"{V40}/E:U": (9.2, 7.2, "CVSS-BT"),
            f"{V40}/E:X/CR:X": (9.2, 9.2, "CVSS-B"),
            f"{V40}/S:P/AU:Y/U:Red": (9.2, 9.2, "CVSS-B"),
            "CVSS:4.0/AV:L/AC:H/AT:N/PR:N/UI:A/VC:N/VI:N/VA:L/SC:H/SI:H/SA:H/CR:H/"
            "IR:H/AR:M/MAV:N/MAC:L/MAT:P/MPR:L/MUI:A/MVC:N/MVI:H/MVA:L/MSC:L/MSI:S/"
            "MSA:H": (5.0, 8.5, "CVSS-BE"),
            "CVSS:4.0/AV:N/AC:L/AT:N/PR:H/UI:N/VC:L/VI:L/VA:N/SC:N/SI:N/SA:N/E:U/"
            "CR:L/IR:X/AR:L/MAV:A/MAC:H/MAT:N/MPR:N/MUI:P/MVC:X/MVI:N/MVA:H/MSC:N/"
            "MSI:L/MSA:S/S:N/AU:N/R:I/V:C/RE:H/U:Green": (5.1, 4.2, "CVSS-BTE"),
        }
        for text, (base, full, name) in cases.items():
            with self.subTest(vector=text):
                vector = parse_vector(text)
                self.assertEqual(base_score(vector).value, base)
                self.assertEqual(full_score(vector).value, full)
                self.assertEqual(nomenclature(vector), name)

    def test_v31_has_no_single_full_score(self) -> None:
        with self.assertRaises(ValueError):
            full_score(parse_vector("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"))

    def test_the_highest_vector_of_every_macrovector_has_its_table_score(self) -> None:
        eq1 = ("AV:N/PR:N/UI:N", "AV:A/PR:N/UI:N", "AV:P/PR:N/UI:N")
        eq2 = ("AC:L/AT:N", "AC:H/AT:N")
        eq3_eq6 = {
            "00": "VC:H/VI:H/VA:H/CR:H/IR:H/AR:H",
            "01": "VC:H/VI:H/VA:H/CR:M/IR:M/AR:M",
            "10": "VC:L/VI:H/VA:H/CR:H/IR:H/AR:H",
            "11": "VC:L/VI:H/VA:H/CR:H/IR:M/AR:M",
            "21": "VC:L/VI:L/VA:L/CR:H/IR:H/AR:H",
        }
        eq4 = ("SC:H/SI:H/SA:H/MSI:S/MSA:S", "SC:H/SI:H/SA:H", "SC:L/SI:L/SA:L")
        eq5 = ("E:A", "E:P", "E:U")
        order = "AV AC AT PR UI VC VI VA SC SI SA E CR IR AR MSI MSA".split()
        scores = {}
        for one, two, (three, six), four, five in itertools.product(
            range(3), range(2), eq3_eq6, range(3), range(3)
        ):
            chosen = (eq1[one], eq2[two], eq3_eq6[three + six], eq4[four], eq5[five])
            metrics = sorted(
                "/".join(chosen).split("/"),
                key=lambda metric: order.index(metric.split(":")[0]),
            )
            vector = parse_vector("CVSS:4.0/" + "/".join(metrics))
            key = f"{one}{two}{three}{four}{five}{six}"
            scores[key] = full_score(vector).value
        self.assertEqual(scores, MACROVECTOR_SCORES)


class VectorTest(unittest.TestCase):
    def _error(self, text: str, version=None) -> str:
        with self.assertRaises(CvssVectorError) as caught:
            parse_vector(text, version)
        return str(caught.exception)

    def test_invalid_vectors_say_what_is_wrong(self) -> None:
        cases = {
            "": "must start with",
            "AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H": "must start with",
            "CVSS:3.0/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H": "version '3.0'",
            "CVSS:3.1": "METRIC:VALUE",
            "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H/": "METRIC:VALUE",
            "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A": "METRIC:VALUE",
            "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/ZZ:H": "'ZZ' is not a CVSS v3.1",
            "CVSS:3.1/AV:N/AC:L/AT:P/PR:N/UI:N/S:U/C:H/I:H/A:H": "'AT' is not",
            "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:M": "use H, L, N",
            "CVSS:3.1/AV:N/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H": "more than once",
            "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U": "missing base metrics: C, I, A",
            "CVSS:4.0/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H": "'U' is not a value of S",
            V40.replace("AV:N", "AV:F"): "'F' is not a value of AV",
            V40.replace("UI:N", "ui:N"): "'ui' is not",
            V40.replace("/VA:H", ""): "missing base metrics: VA",
            V40.replace("SI:N", "SI:S"): "'S' is not a value of SI",
            f"{V40}/E:A/E:X": "E is given more than once",
        }
        for text, expected in cases.items():
            with self.subTest(vector=text):
                self.assertIn(expected, self._error(text))

    def test_v40_order_is_fixed_and_the_error_gives_the_right_one(self) -> None:
        swapped = V40.replace("AV:N/AC:L", "AC:L/AV:N")
        self.assertIn(V40, self._error(swapped))

    def test_v31_accepts_any_order_and_reports_the_standard_one(self) -> None:
        vector = parse_vector("CVSS:3.1/A:H/I:H/C:H/S:U/UI:N/PR:N/AC:L/AV:N")
        self.assertEqual(str(vector), "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H")

    def test_a_version_replaces_a_missing_prefix_but_never_overrides_one(self) -> None:
        bare = V40.removeprefix("CVSS:4.0/")
        self.assertEqual(str(parse_vector(f" {bare}\n", "4.0")), V40)
        self.assertEqual(str(parse_vector(V40, "4.0")), V40)
        self.assertIn("is CVSS 4.0, not 3.1", self._error(V40, "3.1"))


if __name__ == "__main__":
    unittest.main()
