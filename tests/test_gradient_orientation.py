"""The gradient table follows the DWI when the prepare step rewrites it in RAS order.

A diffusion file stored in any order other than LAS or RAS used to get wrong gradient
directions without a message (the fibre direction off by 31 to 86 degrees). These tests build
the table a correct converter writes for each of the 48 storage orders, apply the prepare
step's handling, and require the directions along the RAS image's axes to come out exactly.
No image data and no tools: headers and text only.
"""

from __future__ import annotations

import gzip
import itertools
import json
import math
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from workflow.gradient_orientation import (  # noqa: E402
    Orientation,
    OrientationError,
    manifest_line,
    ras_table,
    read_orientation,
    read_table,
)
from workflow.preprocessing_executor import build_prepare_actions, validate_prepare_outputs  # noqa: E402
from workflow.restart import plan_restart  # noqa: E402
from workflow.workflow_executor import stale_stages  # noqa: E402

LETTERS = {"R": (0, 1), "L": (0, -1), "A": (1, 1), "P": (1, -1), "S": (2, 1), "I": (2, -1)}
ALL_ORDERS = ["".join(letters) for axes in itertools.permutations(("RL", "AP", "SI"))
              for letters in itertools.product(*axes)]
COMMANDS = {name: f"/mock/bin/{name}" for name in ("mrconvert", "scil_gradients_convert", "scil_gradients_modify_axes")}


def matrix(codes: str, voxel: float = 2.0) -> list[list[float]]:
    """The 3 x 3 part of an affine whose voxel axes run along `codes` (e.g. "LPS")."""
    m = [[0.0] * 3 for _ in range(3)]
    for k, letter in enumerate(codes):
        axis, sign = LETTERS[letter]
        m[axis][k] = sign * voxel
    return m


def rotate_about_z(m: list[list[float]], degrees: float) -> list[list[float]]:
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    r = [[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]]
    return [[sum(r[i][j] * m[j][k] for j in range(3)) for k in range(3)] for i in range(3)]


def quaternion(m: list[list[float]]) -> tuple[tuple[float, float, float], float]:
    """(b, c, d) and qfac of a qform with the directions of `m`, as the NIfTI-1 standard has it."""
    columns = [[m[r][k] for r in range(3)] for k in range(3)]
    unit = [[value / math.sqrt(sum(v * v for v in column)) for value in column] for column in columns]
    r = [[unit[k][i] for k in range(3)] for i in range(3)]
    det = (r[0][0] * (r[1][1] * r[2][2] - r[1][2] * r[2][1]) - r[0][1] * (r[1][0] * r[2][2] - r[1][2] * r[2][0])
           + r[0][2] * (r[1][0] * r[2][1] - r[1][1] * r[2][0]))
    qfac = 1.0
    if det < 0:
        qfac = -1.0
        for i in range(3):
            r[i][2] = -r[i][2]
    trace = r[0][0] + r[1][1] + r[2][2]
    if trace > 0:
        a = 0.5 * math.sqrt(1.0 + trace)
        b, c, d = (r[2][1] - r[1][2]) / (4 * a), (r[0][2] - r[2][0]) / (4 * a), (r[1][0] - r[0][1]) / (4 * a)
    elif r[0][0] > r[1][1] and r[0][0] > r[2][2]:
        b = 0.5 * math.sqrt(1.0 + r[0][0] - r[1][1] - r[2][2])
        a, c, d = (r[2][1] - r[1][2]) / (4 * b), (r[0][1] + r[1][0]) / (4 * b), (r[0][2] + r[2][0]) / (4 * b)
    elif r[1][1] > r[2][2]:
        c = 0.5 * math.sqrt(1.0 + r[1][1] - r[0][0] - r[2][2])
        a, b, d = (r[0][2] - r[2][0]) / (4 * c), (r[0][1] + r[1][0]) / (4 * c), (r[1][2] + r[2][1]) / (4 * c)
    else:
        d = 0.5 * math.sqrt(1.0 + r[2][2] - r[0][0] - r[1][1])
        a, b, c = (r[1][0] - r[0][1]) / (4 * d), (r[0][2] + r[2][0]) / (4 * d), (r[1][2] + r[2][1]) / (4 * d)
    if a < 0:
        b, c, d = -b, -c, -d
    return (b, c, d), qfac


def nifti_bytes(codes: str = "LAS", *, sform=True, qform=False, m=None, qform_codes=None, magic=348) -> bytes:
    """A NIfTI-1 header, no data. `codes` or `m` give the directions; sform, qform or both
    (the qform along `qform_codes` when given)."""
    m = m or matrix(codes)
    header = bytearray(352)
    struct.pack_into("<i", header, 0, magic)
    struct.pack_into("<8h", header, 40, 4, 4, 4, 4, 7, 1, 1, 1)
    (b, c, d), qfac = quaternion(matrix(qform_codes) if qform_codes else m)
    struct.pack_into("<8f", header, 76, qfac, 2, 2, 2, 1, 0, 0, 0)
    struct.pack_into("<2h", header, 252, 1 if qform else 0, 1 if sform else 0)
    struct.pack_into("<3f", header, 256, b, c, d)
    for r in range(3):
        struct.pack_into("<4f", header, 280 + 16 * r, *m[r], 0.0)
    header[344:348] = b"n+1\0"
    return bytes(header)


def nifti_gz(codes: str = "LAS", **options) -> bytes:
    return gzip.compress(nifti_bytes(codes, **options), mtime=0)


def stored_orientation(codes: str) -> Orientation:
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "dwi.nii.gz"
        path.write_bytes(nifti_gz(codes))
        return read_orientation(path)


def fsl_table(codes: str, gradients: list[tuple[float, float, float]]) -> list[list[str]]:
    """What a correct converter writes for a file stored `codes`: the world (RAS) gradients
    along the stored voxel axes, with x negated when the stored axes are right-handed."""
    m = matrix(codes, voxel=1.0)
    right_handed = (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1]) - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
                    + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0])) > 0
    rows: list[list[str]] = [[], [], []]
    for g in gradients:
        for k in range(3):
            value = sum(m[r][k] * g[r] for r in range(3))
            if right_handed and k == 0:
                value = -value
            rows[k].append(repr(value + 0.0))
    return rows


def ras_components(rows: list[list[str]]) -> list[tuple[float, float, float]]:
    """What the tensor, response and fODF steps read from flip_x.bvec: the prepare step
    negates x, and the result is taken along the RAS image's axes."""
    return [(-float(x), float(y), float(z)) for x, y, z in zip(*rows)]


def axial_angle(a, b) -> float:
    dot = abs(sum(p * q for p, q in zip(a, b))) / math.sqrt(sum(p * p for p in a) * sum(q * q for q in b))
    return math.degrees(math.acos(min(1.0, dot)))


def fitted_fibre(fibre, gradients, read) -> tuple[float, float, float]:
    """The fibre a model fits when each true gradient g is read as read[i]: the read
    directions differ from the true ones by one signed permutation T (read = T g), so the
    fibre that explains the signal in the read frame is T applied to the true fibre."""
    t = [[0.0] * 3 for _ in range(3)]
    for g, r in zip(gradients, read):
        for i in range(3):
            for j in range(3):
                t[i][j] += r[i] * g[j]
    return tuple(sum(t[i][j] * fibre[j] for j in range(3)) for i in range(3))


AXES = [(1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]


class GradientTableTests(unittest.TestCase):
    def test_every_storage_order_gives_the_true_directions_exactly(self) -> None:
        gradients = AXES + [(0.6, -0.48, 0.64), (-0.267261, 0.534522, 0.801784)]
        self.assertEqual(48, len(ALL_ORDERS))
        for codes in ALL_ORDERS:
            with self.subTest(stored=codes):
                orientation = stored_orientation(codes)
                self.assertEqual(codes, orientation.codes)
                read = ras_components(ras_table(fsl_table(codes, gradients), orientation))
                self.assertEqual([tuple(g) for g in gradients], read)  # exact: whole rows swapped or negated

    def test_las_and_ras_tables_pass_through_untouched(self) -> None:
        rows = [["0", "0.123456789012", "-1e-05"], ["0", "-0.5", "0.25"], ["-0", "0.75", "1"]]
        for codes in ("LAS", "RAS"):
            with self.subTest(stored=codes):
                orientation = stored_orientation(codes)
                self.assertFalse(orientation.needs_reorientation)
                self.assertEqual(rows, ras_table(rows, orientation))

    def test_numbers_are_moved_as_written(self) -> None:
        rows = [["0", "0.123456789012", "-1e-05"], ["-0", "-0.5", "+0.25"], ["0", "0.75", "1"]]
        self.assertEqual([["0", "-0.123456789012", "1e-05"], ["-0", "0.5", "-0.25"], ["0", "0.75", "1"]],
                         ras_table(rows, stored_orientation("RPS")))  # x and y negated, zeros kept

    def test_the_old_handling_gives_the_errors_reported_on_2026_12_04(self) -> None:
        """Negating x alone: the fitted fibre is off by these angles. The new handling: 0."""
        reported = {"RAS": (0, 0), "LAS": (0, 0), "LPI": (31, 0), "RPI": (31, 0), "LAI": (65, 0), "RAI": (65, 0),
                    "LPS": (73, 0), "RPS": (73, 0), "PSR": (38, 90), "ASL": (86, 90), "SLA": (86, 90)}
        for codes, (oblique, left_right) in reported.items():
            with self.subTest(stored=codes):
                table = fsl_table(codes, AXES)
                old = ras_components(table)
                new = ras_components(ras_table(table, stored_orientation(codes)))
                for fibre, expected in (((1.0, 2.0, 3.0), oblique), ((1.0, 0.0, 0.0), left_right)):
                    self.assertEqual(expected, round(axial_angle(fibre, fitted_fibre(fibre, AXES, old))))
                    self.assertEqual(0.0, axial_angle(fibre, fitted_fibre(fibre, AXES, new)))


class HeaderTests(unittest.TestCase):
    def read(self, data: bytes, name: str = "dwi.nii.gz") -> Orientation:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / name
            path.write_bytes(data)
            return read_orientation(path)

    def test_the_qform_gives_the_same_order_as_the_sform(self) -> None:
        for codes in ALL_ORDERS:
            with self.subTest(stored=codes):
                by_qform = self.read(nifti_gz(codes, sform=False, qform=True))
                self.assertEqual((codes, "qform"), (by_qform.codes, by_qform.source))
                self.assertEqual(self.read(nifti_gz(codes)).right_handed, by_qform.right_handed)
                self.assertEqual(codes, self.read(nifti_gz(codes, qform=True)).codes)

    def test_an_oblique_header_takes_the_nearest_axes(self) -> None:
        for degrees in (-30, 20, 40):
            with self.subTest(degrees=degrees):
                self.assertEqual("LPS", self.read(nifti_gz(m=rotate_about_z(matrix("LPS"), degrees))).codes)
        self.assertEqual("LAS", self.read(nifti_bytes("LAS"), "dwi.nii").codes)  # uncompressed

    def test_headers_that_give_no_trustworthy_order_are_refused(self) -> None:
        cases = {
            "neither an sform nor a qform": nifti_gz("LPS", sform=False),
            "the sform says LAS and the qform LPS": nifti_gz("LAS", qform=True, qform_codes="LPS"),
            "too\n oblique": nifti_gz(m=[[2.0, 2.0, 0.0], [0.1, 0.1, 0.0], [0.0, 0.0, 2.0]]),
            "NIfTI-2": nifti_gz(magic=540),
            "not a NIfTI-1": gzip.compress(b"x" * 400),
            "cannot be read": b"not gzip at all",
        }
        for needle, data in cases.items():
            with self.subTest(header=needle):
                with self.assertRaises(OrientationError) as caught:
                    self.read(data)
                self.assertIn(needle.split("\n")[0], str(caught.exception))


def corrected_subject(root: Path, codes: str, bvec: str) -> Path:
    subject = root / "sub-001"
    (subject / "anat").mkdir(parents=True)
    (subject / "dwi").mkdir()
    (subject / "anat" / "sub-001_T1w.nii.gz").write_bytes(nifti_gz("LAS"))
    (subject / "dwi" / "eddy_corrected_data.nii.gz").write_bytes(nifti_gz(codes))
    (subject / "dwi" / "ap_dwi.bval").write_text("0 1000 1000\n", encoding="ascii")
    (subject / "dwi" / "eddy_corrected_data.eddy_rotated_bvecs").write_text(bvec, encoding="ascii")
    return subject


class PrepareStepTests(unittest.TestCase):
    BVEC = "0 0.6 -0.267261\n0 -0.48 0.534522\n0 0.64 0.801784\n"

    def test_las_and_ras_keep_the_commands_and_files_they_had(self) -> None:
        for codes in ("LAS", "RAS"):
            with self.subTest(stored=codes), tempfile.TemporaryDirectory() as temp:
                subject = corrected_subject(Path(temp), codes, self.BVEC)
                actions = build_prepare_actions(subject, COMMANDS)
                self.assertEqual(["/mock/bin/scil_gradients_convert", "--input_fsl", "dwi_pipeline/grad.bval",
                                  "dwi_pipeline/grad.bvec", "dwi_pipeline/encoding", "-f"], actions[2])
                self.assertEqual(self.BVEC, (subject / "dwi_pipeline" / "grad.bvec").read_text(encoding="ascii"))
                self.assertFalse((subject / "dwi_pipeline" / "grad_ras.bvec").exists())

    def test_other_orders_give_the_table_of_the_ras_copy_under_another_name(self) -> None:
        for codes in ("LPS", "LPI", "PSR"):
            with self.subTest(stored=codes), tempfile.TemporaryDirectory() as temp:
                subject = corrected_subject(Path(temp), codes, self.BVEC)
                actions = build_prepare_actions(subject, COMMANDS)
                pipeline = subject / "dwi_pipeline"
                self.assertEqual(["dwi_pipeline/grad_ras.bval", "dwi_pipeline/grad_ras.bvec"], actions[2][2:4])
                self.assertEqual(ras_table([line.split() for line in self.BVEC.splitlines()], stored_orientation(codes)),
                                 read_table(pipeline / "grad_ras.bvec"))
                self.assertEqual("0 1000 1000\n", (pipeline / "grad_ras.bval").read_text(encoding="ascii"))
                # The image is still rewritten in RAS order and x still negated afterwards.
                self.assertEqual(["-stride", "1,2,3,4"], actions[1][2:4])
                self.assertEqual(["-1", "2", "3"], actions[3][3:6])

    def test_a_dwi_whose_header_gives_no_order_stops_the_step(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            subject = corrected_subject(Path(temp), "LPS", self.BVEC)
            (subject / "dwi" / "eddy_corrected_data.nii.gz").write_bytes(nifti_gz("LPS", sform=False))
            with self.assertRaisesRegex(RuntimeError, "cannot be matched to the DWI: .*neither an sform nor a qform"):
                build_prepare_actions(subject, COMMANDS)

    def test_a_prepare_step_run_before_the_fix_stops_the_next_start(self) -> None:
        """The planner takes prepare_data as done once its four files exist, so a table staged as
        grad.* for a DWI stored other than LAS or RAS would be kept on resume."""
        plan = {"stages": [{"id": "prepare_data", "state": "complete"}]}
        for codes, before_fix, stops in (
            ("LPS", True, True), ("PSR", True, True), ("LPS", False, False), ("LAS", True, False), ("RAS", False, False),
        ):
            with self.subTest(stored=codes, before_fix=before_fix), tempfile.TemporaryDirectory() as temp:
                output = Path(temp)
                work = corrected_subject(output / "files" / "preprocessing_work", codes, self.BVEC)
                commands = build_prepare_actions(work, COMMANDS)
                if before_fix:  # it staged grad.* whatever the order
                    commands = [[arg.replace("grad_ras.", "grad.") for arg in argv] for argv in commands]
                state = output / "files" / "preprocessing_work" / "state"
                state.mkdir()
                (state / "dwi_correction.json").write_text("{}", encoding="utf-8")  # no workTree, as before 20261204b
                (state / "prepare_data.json").write_text(
                    json.dumps({"workSubject": str(work), "commands": commands}), encoding="utf-8")
                found = stale_stages({}, {}, output, plan)
                self.assertEqual(["prepare_data"] if stops else [], [stage for stage, _ in found])
                if stops:
                    self.assertIn(f"eddy_corrected_data.nii.gz is stored {codes}", found[0][1])
                    # The stage it names is one restart_from takes: the first, which sets the whole tree aside.
                    self.assertIn("workflow.restart_from to dwi_correction", found[0][1])
                    self.assertIsNone(plan_restart("dwi_correction", ["prepare_data"], output, "sub-001")["problem"])
                    self.assertIsNotNone(plan_restart("prepare_data", ["prepare_data"], output, "sub-001")["problem"])
                    # A later stage stale in the same start names that stage too, not prepare_data.
                    (state / "fodf_tissue.json").write_text(json.dumps({"settings": {"SH_ORDER": "6"}}), encoding="utf-8")
                    both = stale_stages({}, {}, output, {"stages": [*plan["stages"], {"id": "fodf_tissue", "state": "complete"}]})
                    self.assertEqual(["prepare_data", "fodf_tissue"], [stage for stage, _ in both])
                    self.assertTrue(all("workflow.restart_from to dwi_correction " in message for _, message in both))

    def test_the_prepared_image_must_be_stored_ras(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            pipeline = Path(temp) / "dwi_pipeline"
            pipeline.mkdir()
            (pipeline / "t1.nii.gz").write_bytes(b"t1")
            (pipeline / "flip_x.bval").write_text("0 1000\n", encoding="ascii")
            (pipeline / "flip_x.bvec").write_text("0 1\n0 0\n0 0\n", encoding="ascii")
            passed = "Prepare-data outputs passed validation."
            for data, message in (
                (nifti_gz("RAS"), passed),
                (nifti_gz("LAS"), "data.nii.gz is stored LAS, not RAS: flip_x.bvec would not match it."),
                (b"a header this module cannot read is left to mrconvert, which wrote it", passed),
            ):
                with self.subTest(message=message):
                    (pipeline / "data.nii.gz").write_bytes(data)
                    result = validate_prepare_outputs(Path(temp))
                    self.assertEqual((message == passed, message), (result["ready"], result["message"]))


class LineTests(unittest.TestCase):
    def test_the_preflight_and_the_job_log_say_the_storage_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            dwi = Path(temp) / "sub-01_dwi.nii.gz"
            manifest = {"workflow": {"inventory": {"raw": {"dwi": str(dwi)}}}}
            self.assertIsNone(manifest_line(manifest))  # no file: other checks say so
            dwi.write_bytes(nifti_gz("LAS"))
            self.assertEqual("DWI sub-01_dwi.nii.gz: stored LAS (from its sform): the gradient table needs no "
                             "reorientation", manifest_line(manifest))
            dwi.write_bytes(nifti_gz("LPS", sform=False, qform=True))
            self.assertEqual("DWI sub-01_dwi.nii.gz: stored LPS (from its qform): the gradient table is reoriented "
                             "with the image to RAS", manifest_line(manifest))
            dwi.write_bytes(nifti_gz("LPS", sform=False))
            self.assertIn("cannot be used:", manifest_line(manifest))
            self.assertIsNone(manifest_line({}))


if __name__ == "__main__":
    unittest.main()
