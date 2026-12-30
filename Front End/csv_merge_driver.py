#!/usr/bin/env python3
"""Git merge driver for Components.csv: a three-way merge by part and column instead of by line.

Git's normal merge compares lines, so one commit that rewrites every line (a column change,
a re-save with different quoting) turns any other edit into one file-sized conflict. This
driver instead matches rows by Part Name and merges each column on its own:

* rows added on either side are kept, placed after the row they followed on that side;
* a row deleted on one side and untouched on the other is deleted;
* a row edited on both sides merges cell by cell; only a cell both sides changed differently
  is a conflict, and the conflict markers then surround just that one row;
* if one side changed the columns (for example Judd's change from "Vendor 1" /
  "Vendor 1 Part Number" to one "<distributor> Part Number" column each), rows from the
  other side are converted to the new columns first.

Part names that appear more than once in the file (the library has some) cannot be matched
one to one, so those rows are merged as whole rows: added and deleted rows are applied.

If the driver cannot merge structurally (unreadable CSV, both sides changed the columns
differently, a value with no column to go to), it falls back to Git's normal line merge.

Set up once per clone, from the repository root:
    python "Front End/csv_merge_driver.py" --install
Git then runs it for every merge, rebase, cherry-pick and pull as:
    csv_merge_driver.py %O %A %B %L %P
(base, ours = output file, theirs, conflict marker size, path).
"""

from __future__ import annotations

import collections
import csv
import io
import subprocess
import sys
from pathlib import Path

DRIVER_NAME = "components-csv"
ATTRIBUTES_LINE = f"Components.csv merge={DRIVER_NAME}"
KEY_COLUMN = "Part Name"
ENCODING, ERRORS = "utf-8", "surrogateescape"  # keeps any byte sequence exactly as it was
RECORD_SEPARATOR = "\r\n"
# Old "Vendor N" values -> the distributor column prefix used by the new format.
VENDOR_ALIASES = {"digikey": "DigiKey", "digi-key": "DigiKey", "dk": "DigiKey", "mouser": "Mouser",
                  "lcsc": "LCSC", "newark": "Newark"}
EMPTY_VALUES = ("", "n/a")


class CannotMerge(Exception):
    """The structural merge does not apply; use Git's line merge instead."""


# --- CSV in/out (same quoting as csv_gui_app.format_csv_record: Commons CSV QuoteMode.MINIMAL) ---
def read_csv(path: str) -> tuple[list[str], list[list[str]]]:
    text = Path(path).read_bytes().decode(ENCODING, ERRORS)
    if "\n<<<<<<< " in "\n" + text:
        raise CannotMerge(f"{path} already contains conflict markers")
    try:
        records = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except csv.Error as error:
        raise CannotMerge(f"{path} is not valid CSV: {error}") from error
    if not records:
        raise CannotMerge(f"{path} is empty")
    header, rows = records[0], records[1:]
    if KEY_COLUMN not in header:
        raise CannotMerge(f"{path} has no '{KEY_COLUMN}' column")
    return header, [row + [""] * (len(header) - len(row)) for row in rows]


def _requires_quotes(value: str, first: bool) -> bool:
    if not value:
        return first
    if value[0] <= "#" or any(char in value for char in '\r\n",'):
        return True
    return value[-1] <= " "


def format_record(values: list[str]) -> str:
    return ",".join('"' + value.replace('"', '""') + '"' if _requires_quotes(value, index == 0) else value
                    for index, value in enumerate(values)) + RECORD_SEPARATOR


# --- column conversion -------------------------------------------------------------------------
UNKNOWN = None  # a cell the side's own columns cannot express: that side has no opinion on it


def converter(source: list[str], target: list[str]):
    """Return a function converting a row from the source columns to the target columns.

    Target cells the source format has no column for come back as UNKNOWN, so a side still on
    the old columns (for example after a stale save) does not look like it erased them."""
    if source == target:
        return lambda row: list(row)
    by_name = {name.lower(): index for index, name in enumerate(target)}
    vendor_pairs = [(index, source.index(name + " Part Number")) for index, name in enumerate(source)
                    if name.startswith("Vendor ") and name + " Part Number" in source]
    vendor_columns = {column for pair in vendor_pairs for column in pair}
    source_names = {name.lower() for name in source}

    def convert(row: list[str]) -> list[str | None]:
        out: list[str | None] = ["" if name.lower() in source_names else UNKNOWN for name in target]
        for index, name in enumerate(source):
            if index in vendor_columns or index >= len(row):
                continue
            if name.lower() in by_name:
                out[by_name[name.lower()]] = row[index]
            elif row[index]:
                raise CannotMerge(f"column '{name}' has no place in the new columns (row '{row[0]}')")
        for vendor_index, number_index in vendor_pairs:
            vendor, number = row[vendor_index].strip(), row[number_index]
            if vendor.lower() in EMPTY_VALUES and number.strip().lower() in EMPTY_VALUES:
                continue
            column = by_name.get(VENDOR_ALIASES.get(vendor.lower(), vendor).lower() + " part number")
            if column is None:
                raise CannotMerge(f"vendor '{vendor}' has no '<vendor> Part Number' column (row '{row[0]}')")
            if out[column] and out[column] != number:
                raise CannotMerge(f"two values for column '{target[column]}' (row '{row[0]}')")
            out[column] = number
        return out

    return convert


def convert_all(headers, row_sets, target):
    """Convert every version's rows to the target columns (CannotMerge if any value would be lost)."""
    return [list(map(converter(header, target), rows)) for header, rows in zip(headers, row_sets)]


def choose_columns(headers, row_sets):
    """Pick the output columns: the side that changed them, unless that would lose data (a side
    that went back to older columns, e.g. by saving a stale copy); then the other side's."""
    base, ours, theirs = headers
    if ours == theirs:
        candidates = [ours]
    elif ours == base:
        candidates = [theirs, ours]
    elif theirs == base:
        candidates = [ours, theirs]
    else:
        candidates = [ours, theirs]
    reasons = []
    for target in candidates:
        try:
            return target, convert_all(headers, row_sets, target)
        except CannotMerge as reason:
            reasons.append(str(reason))
    raise CannotMerge("; ".join(reasons))


# --- the merge -------------------------------------------------------------------------------
class Conflict:
    def __init__(self, ours: list[str] | None, theirs: list[str] | None) -> None:
        self.ours, self.theirs = ours, theirs


def known(row):
    return None if row is None else ["" if cell is UNKNOWN else cell for cell in row]


def merge_cell(b, o, t):
    """Three-way merge of one cell; UNKNOWN on a side means that side did not change it."""
    if o is UNKNOWN:
        o = t if b is UNKNOWN else b
    if t is UNKNOWN:
        t = o if b is UNKNOWN else b
    if b is UNKNOWN:
        b = ""
    if o == t or t == b:
        return o
    if o == b:
        return t
    raise CannotMerge("cell conflict")


def unchanged(side, base):
    return all(s is UNKNOWN or b is UNKNOWN or s == b for s, b in zip(side, base))


def merge_row(base, ours, theirs):
    """Three-way merge of one part's row (None = the row does not exist on that side)."""
    if ours is None and theirs is None:
        return None
    if ours is None or theirs is None:
        present = ours if ours is not None else theirs
        if base is None:
            return known(present)  # added on one side only
        if unchanged(present, base):
            return None  # deleted on one side, untouched on the other
        return Conflict(known(ours), known(theirs))  # deleted on one side, edited on the other
    reference = base if base is not None else [UNKNOWN] * len(ours)
    try:
        return [known([merge_cell(b, o, t)])[0] for b, o, t in zip(reference, ours, theirs)]
    except CannotMerge:
        return Conflict(known(ours), known(theirs))


def fill_unknown(rows, *references):
    """Rows of repeated part names are matched whole, so fill their UNKNOWN cells first from the
    first row (base, then theirs/ours) of the same part that agrees on every known cell."""
    out = []
    for row in rows:
        if UNKNOWN in row:
            for candidate in (r for refs in references for r in refs if r[0] == row[0]):
                if unchanged(row, candidate):
                    row = [c if c is not UNKNOWN else candidate[i] for i, c in enumerate(row)]
                    break
        out.append(known(row))
    return out


def merge(base_rows, our_rows, their_rows):
    """Return the merged entries (rows or Conflicts) in output order."""
    key = lambda rows: collections.Counter(row[0] for row in rows)  # noqa: E731
    counts = [key(base_rows), key(our_rows), key(their_rows)]
    repeated = {name for count in counts for name, n in count.items() if n > 1}

    def multi(rows):
        return [row for row in rows if row[0] in repeated]

    def with_filled(rows, *references):
        filled = iter(fill_unknown(multi(rows), *map(multi, references)))
        return [next(filled) if row[0] in repeated else row for row in rows]

    base_rows, our_rows, their_rows = (with_filled(base_rows, our_rows, their_rows),
                                       with_filled(our_rows, base_rows, their_rows),
                                       with_filled(their_rows, base_rows, our_rows))

    def unique(rows):
        return {row[0]: row for row in rows if row[0] not in repeated}

    base_u, ours_u, theirs_u = unique(base_rows), unique(our_rows), unique(their_rows)
    result = {name: merge_row(base_u.get(name), ours_u.get(name), theirs_u.get(name))
              for name in set(base_u) | set(ours_u) | set(theirs_u)}

    # Repeated names: whole-row multiset merge, count = ours + theirs - base.
    tup = lambda rows: collections.Counter(tuple(r) for r in rows if r[0] in repeated)  # noqa: E731
    b_multi, o_multi, t_multi = tup(base_rows), tup(our_rows), tup(their_rows)
    keep = {row: max(0, o_multi[row] + t_multi[row] - b_multi[row]) for row in set(o_multi) | set(t_multi)}

    # Output follows our order; rows only on their side go after the row they followed there.
    entries: list[tuple[object, object]] = []  # (identity, row or Conflict)
    claimed: collections.Counter = collections.Counter()
    for row in our_rows:
        name = row[0]
        if name in repeated:
            if claimed[tuple(row)] < keep.get(tuple(row), 0):
                entries.append(((tuple(row), claimed[tuple(row)]), row))
                claimed[tuple(row)] += 1
        elif result[name] is not None:
            entries.append((name, result[name]))

    their_names = {row[0] for row in their_rows if row[0] not in repeated}
    their_multi = collections.Counter(tuple(row) for row in their_rows if row[0] in repeated)

    def on_their_side(identity) -> bool:
        if isinstance(identity, str):
            return identity in their_names
        row, occurrence = identity
        return occurrence < their_multi[row]

    position = {identity: index for index, (identity, _) in enumerate(entries)}
    anchor = -1
    seen: collections.Counter = collections.Counter()
    for row in their_rows:
        name = row[0]
        if name in repeated:
            identity = (tuple(row), seen[tuple(row)])
            seen[tuple(row)] += 1
            if identity not in position:
                if identity[1] >= keep.get(tuple(row), 0):
                    continue
                entry = (identity, row)
            else:
                anchor = position[identity]
                continue
        elif name in position:
            anchor = position[name]
            continue
        elif result[name] is None:
            continue
        else:
            entry = (name, result[name])
        anchor += 1
        while anchor < len(entries) and not on_their_side(entries[anchor][0]):
            anchor += 1  # our own additions at this spot stay first
        entries.insert(anchor, entry)
        position = {identity: index for index, (identity, _) in enumerate(entries)}
    return [content for _, content in entries]


def run(base_path: str, ours_path: str, theirs_path: str, marker_size: int, path_name: str) -> int:
    versions = [read_csv(path) for path in (base_path, ours_path, theirs_path)]
    our_header = versions[1][0]
    header, (base_rows, our_rows, their_rows) = choose_columns(*zip(*versions))

    out = [format_record(header)]
    conflicts = 0
    for entry in merge(base_rows, our_rows, their_rows):
        if isinstance(entry, Conflict):
            conflicts += 1
            out.append("<" * marker_size + " ours" + RECORD_SEPARATOR)
            out.append(format_record(entry.ours) if entry.ours else "")
            out.append("=" * marker_size + RECORD_SEPARATOR)
            out.append(format_record(entry.theirs) if entry.theirs else "")
            out.append(">" * marker_size + " theirs" + RECORD_SEPARATOR)
        else:
            out.append(format_record(entry))
    Path(ours_path).write_bytes("".join(out).encode(ENCODING, ERRORS))
    if header != our_header:
        print(f"{path_name}: converted our rows to the other side's columns", file=sys.stderr)
    elif header != versions[2][0]:
        print(f"{path_name}: converted their rows to our columns", file=sys.stderr)
    if conflicts:
        print(f"{path_name}: {conflicts} row(s) conflict; each is between <<<<<<< and >>>>>>> markers",
              file=sys.stderr)
    return 1 if conflicts else 0


def line_merge(base_path: str, ours_path: str, theirs_path: str, marker_size: int) -> int:
    result = subprocess.run(["git", "merge-file", f"--marker-size={marker_size}", "-L", "ours", "-L", "base",
                             "-L", "theirs", ours_path, base_path, theirs_path], check=False)
    return 0 if result.returncode == 0 else 1


def install() -> int:
    script = Path(__file__).resolve()
    root = Path(subprocess.run(["git", "-C", str(script.parent), "rev-parse", "--show-toplevel"],
                               capture_output=True, text=True, check=True).stdout.strip())
    relative = script.relative_to(root).as_posix()
    python = Path(sys.executable).as_posix()
    command = f'"{python}" "{relative}" %O %A %B %L %P'
    for name, value in (("name", "Components.csv merge by part and column"), ("driver", command)):
        subprocess.run(["git", "-C", str(root), "config", f"merge.{DRIVER_NAME}.{name}", value], check=True)
    attributes = root / ".gitattributes"
    lines = attributes.read_text(encoding="utf-8").splitlines() if attributes.exists() else []
    if ATTRIBUTES_LINE not in lines:
        attributes.write_text("\n".join(lines + [ATTRIBUTES_LINE]) + "\n", encoding="utf-8")
    print(f"Installed: merge.{DRIVER_NAME}.driver = {command}")
    return 0


def main(argv: list[str]) -> int:
    if argv[1:] == ["--install"]:
        return install()
    if len(argv) not in (5, 6):
        print(__doc__, file=sys.stderr)
        return 2
    base_path, ours_path, theirs_path, marker = argv[1:5]
    path_name = argv[5] if len(argv) == 6 else ours_path
    try:
        return run(base_path, ours_path, theirs_path, int(marker), path_name)
    except CannotMerge as reason:
        print(f"{path_name}: merging line by line instead ({reason})", file=sys.stderr)
        return line_merge(base_path, ours_path, theirs_path, int(marker))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
