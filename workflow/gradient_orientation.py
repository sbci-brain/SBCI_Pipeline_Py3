"""The storage order of a diffusion image, and its FSL gradient table for the RAS copy.

The prepare step rewrites the corrected DWI in RAS order (`mrconvert -stride 1,2,3,4`) and then
negates the x component of the gradient table (`flip_x.bvec`), which the tensor, response and
fODF steps read as components along the axes of that RAS image. An FSL table is written for the
file as stored: along its voxel axes, with x negated when the stored axes are right-handed
(positive determinant). Negating x therefore gives components along the RAS axes only when the
file was stored LAS or RAS. For any other order (LPS, LPI, or the permuted axes of a sagittal
or coronal acquisition) the fibre directions came out wrong, without a message.

`ras_table` turns the FSL table of the file as stored into the FSL table of its RAS copy, so the
existing x negation then gives the right components for every order. Whole rows are swapped and
negated, and the numbers are copied as written: no value is rounded. For LAS and RAS it returns
the table unchanged, so the validated datasets get the same files as before.

Standard library only: the job script runs it with the machine's own Python.

    python3 workflow/gradient_orientation.py IMAGE.nii[.gz]     prints the storage order
"""

from __future__ import annotations

import gzip
import math
import struct
import sys
import zlib
from pathlib import Path
from typing import NamedTuple, Sequence

AXIS_LETTERS = (("L", "R"), ("P", "A"), ("I", "S"))


class OrientationError(RuntimeError):
    """The storage order cannot be read from the header, or cannot be trusted."""


class Orientation(NamedTuple):
    """For each stored voxel axis: the world axis it runs along (0 x, 1 y, 2 z) and its sign
    (+1 towards R, A or S). `right_handed` is the sign of the header's determinant, which
    decides whether FSL negates x."""

    axes: tuple[int, int, int]
    signs: tuple[int, int, int]
    right_handed: bool
    source: str

    @property
    def codes(self) -> str:
        return "".join(AXIS_LETTERS[axis][sign > 0] for axis, sign in zip(self.axes, self.signs))

    @property
    def needs_reorientation(self) -> bool:
        """False for LAS and RAS, the two orders the x negation alone handles."""
        return self.codes not in ("LAS", "RAS")


def _header(path: Path) -> tuple[str, bytes]:
    opener = gzip.open if path.name.endswith(".gz") else open
    try:
        with opener(path, "rb") as stream:
            header = stream.read(348)
    except (OSError, EOFError, zlib.error) as exc:
        raise OrientationError(f"{path.name}: the header cannot be read ({exc}).") from exc
    if len(header) < 348:
        raise OrientationError(f"{path.name}: not a NIfTI-1 file (short header).")
    endian = next((e for e in "<>" if struct.unpack(e + "i", header[:4])[0] == 348), None)
    if endian is None:
        if any(struct.unpack(e + "i", header[:4])[0] == 540 for e in "<>"):
            raise OrientationError(f"{path.name} is NIfTI-2; convert it to NIfTI-1 (for example with mrconvert).")
        raise OrientationError(f"{path.name}: not a NIfTI-1 file.")
    return endian, header


def _qform_matrix(endian: str, header: bytes) -> list[list[float]]:
    b, c, d = struct.unpack(endian + "3f", header[256:268])
    a = math.sqrt(max(0.0, 1.0 - (b * b + c * c + d * d)))
    pixdim = struct.unpack(endian + "8f", header[76:108])
    qfac = -1.0 if pixdim[0] < 0 else 1.0
    rotation = [
        [a * a + b * b - c * c - d * d, 2 * (b * c - a * d), 2 * (b * d + a * c)],
        [2 * (b * c + a * d), a * a + c * c - b * b - d * d, 2 * (c * d - a * b)],
        [2 * (b * d - a * c), 2 * (c * d + a * b), a * a + d * d - c * c - b * b],
    ]
    scale = (pixdim[1] or 1.0, pixdim[2] or 1.0, qfac * (pixdim[3] or 1.0))
    return [[rotation[r][k] * scale[k] for k in range(3)] for r in range(3)]


def _sform_matrix(endian: str, header: bytes) -> list[list[float]]:
    return [list(struct.unpack(endian + "4f", header[280 + 16 * r:296 + 16 * r]))[:3] for r in range(3)]


def _determinant(m: Sequence[Sequence[float]]) -> float:
    return (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
            - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
            + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]))


def _orientation(matrix: Sequence[Sequence[float]], name: str, source: str) -> Orientation:
    """Each voxel axis goes to the world axis its column points along most."""
    axes, signs = [], []
    for k in range(3):
        column = [matrix[r][k] for r in range(3)]
        axis = max(range(3), key=lambda r: abs(column[r]))
        if column[axis] == 0:
            raise OrientationError(f"{name}: the {source} has an empty column; the storage order is unknown.")
        axes.append(axis)
        signs.append(1 if column[axis] > 0 else -1)
    if sorted(axes) != [0, 1, 2]:
        raise OrientationError(
            f"{name}: two voxel axes of the {source} point along the same world axis; the image is too "
            "oblique to tell its storage order. Reslice it to the nearest axial orientation first.")
    determinant = _determinant(matrix)
    if determinant == 0:
        raise OrientationError(f"{name}: the {source} is singular; the storage order is unknown.")
    return Orientation(tuple(axes), tuple(signs), determinant > 0, source)


def read_orientation(path: Path | str) -> Orientation:
    """The storage order of a NIfTI-1 image, from its sform or qform.

    Refused: a header with neither (FSL and MRtrix would guess differently), and one whose
    sform and qform give two different orders (FSL reads the one, MRtrix may read the other)."""
    path = Path(path)
    endian, header = _header(path)
    qform_code, sform_code = struct.unpack(endian + "2h", header[252:256])
    found = []
    if sform_code > 0:
        found.append(_orientation(_sform_matrix(endian, header), path.name, "sform"))
    if qform_code > 0:
        found.append(_orientation(_qform_matrix(endian, header), path.name, "qform"))
    if not found:
        raise OrientationError(f"{path.name}: the header has neither an sform nor a qform, so its storage "
                               "order is unknown.")
    if len(found) == 2 and (found[0].axes, found[0].signs) != (found[1].axes, found[1].signs):
        raise OrientationError(f"{path.name}: the sform says {found[0].codes} and the qform {found[1].codes}; "
                               "set one of them, or make them agree.")
    return found[0]


def _negate(token: str) -> str:
    """A number as written, negated as written: no rounding."""
    body = token[1:] if token[:1] in "+-" else token
    if float(token) == 0:
        return token
    return body if token.startswith("-") else "-" + body


def ras_table(rows: Sequence[Sequence[str]], orientation: Orientation) -> list[list[str]]:
    """The FSL table (three rows of numbers as text) of the file as stored, turned into the FSL
    table of its RAS copy. Row w of the result is a stored row, negated or not:

    1. FSL table to components along the stored voxel axes: undo FSL's x negation when the
       stored axes are right-handed.
    2. Stored axes to RAS: voxel axis i runs along world axis axes[i], with signs[i].
    3. Components along RAS to the FSL table of a RAS image (right-handed): negate x.
    """
    if len(rows) != 3 or len({len(row) for row in rows}) != 1:
        raise ValueError("an FSL table has three rows of equal length")
    result: list[list[str]] = [[], [], []]
    for i, (axis, sign) in enumerate(zip(orientation.axes, orientation.signs)):
        factor = sign
        if orientation.right_handed and i == 0:
            factor = -factor      # 1. FSL negated the stored x
        if axis == 0:
            factor = -factor      # 3. FSL negates x of the RAS image
        result[axis] = list(rows[i]) if factor > 0 else [_negate(token) for token in rows[i]]
    return result


def read_table(path: Path) -> list[list[str]]:
    rows = [line.split() for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    if len(rows) != 3 or len({len(row) for row in rows}) != 1:
        raise ValueError(f"{path.name}: an FSL .bvec file has three rows of equal length")
    return rows


def write_table(path: Path, rows: Sequence[Sequence[str]]) -> None:
    path.write_text("".join(" ".join(row) + "\n" for row in rows), encoding="ascii")


def describe(orientation: Orientation) -> str:
    """One line for the preflight and the job log."""
    if orientation.needs_reorientation:
        return (f"stored {orientation.codes} (from its {orientation.source}): the gradient table is "
                "reoriented with the image to RAS")
    return f"stored {orientation.codes} (from its {orientation.source}): the gradient table needs no reorientation"


def manifest_line(manifest: dict) -> str | None:
    """The preflight's and the job log's line for the DWI a run's manifest names, or None."""
    raw = (((manifest.get("workflow") or {}).get("inventory") or {}).get("raw") or {}).get("dwi")
    if not raw or not Path(raw).is_file():
        return None
    try:
        return f"DWI {Path(raw).name}: {describe(read_orientation(raw))}"
    except OrientationError as exc:
        return f"DWI {Path(raw).name}: cannot be used: {exc}"


def main(argv: Sequence[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    try:
        print(describe(read_orientation(argv[0])))
    except OrientationError as exc:
        print(f"cannot be used: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
