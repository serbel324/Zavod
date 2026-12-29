"""Order a bounded patch preview using the same Git comparison as its full statistics."""
import mmap
import re
import subprocess
import tempfile

from .protocol import Invalid, integer
from .repositories import run_guarded_local
from .runner import Control


def review_blobs(preview):
    # Use full object IDs, never the display spelling of a quoted or renamed path.
    patches = [preview] if "diff" in preview else preview["files"]
    blobs = set()
    for patch in patches:
        for match in re.finditer(r"^index ([a-f0-9]+)\.\.([a-f0-9]+)(?: 100[0-7]{3})?\n"
                                 r"--- .*\n\+\+\+ .*\n@@ ", patch["diff"], re.MULTILINE):
            before, after = match.groups()
            if before.strip("0") and after.strip("0"):
                blobs.add(after)
    return blobs


def review_line_counts(checkout, run_git, blobs):
    # Count LF-delimited lines directly in Git, including a final unterminated
    # line. Batch object IDs to stay below the command-line size limit.
    counts = {}
    blobs = sorted(blobs)
    for offset in range(0, len(blobs), 256):
        result = run_git(checkout, "grep", "--no-color", "--no-textconv", "--threads=1", "-a", "-c",
                         "--basic-regexp", "-e", "^", *blobs[offset:offset + 256], "--", ok_status=(0, 1))
        for line in result.splitlines():
            blob, count = line.split(":")
            counts[blob] = int(count)
    return counts


def review_context(checkout, blobs, request, limit):
    if not isinstance(request, dict):
        raise Invalid("Expected a diff context range.")
    blob = request.get("blob")
    start = integer(request.get("start"), "start")
    count = integer(request.get("count"), "count")
    if not isinstance(blob, str) or blob not in blobs or start < 1 or not 1 <= count <= 30:
        raise Invalid("Invalid diff context range.")

    # Skip even very long lines without materializing the whole blob in memory.
    with tempfile.TemporaryFile() as output:
        result = run_guarded_local(Control(), ["git", "-C", str(checkout), "cat-file", "blob", blob],
                                   pass_fds=(), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE)
        if result.returncode or not output.tell():
            raise Invalid("Could not read diff context.")
        with mmap.mmap(output.fileno(), 0, access=mmap.ACCESS_READ) as data:
            offset = 0
            lines = []
            for number in range(1, start + count):
                if offset >= len(data):
                    raise Invalid("Diff context extends past the end of the file.")
                newline = data.find(b"\n", offset)
                stop = len(data) if newline == -1 else newline
                if number >= start:
                    limit -= stop - offset
                    if limit < 0:
                        raise Invalid("Diff context exceeds the preview limit.")
                    lines.append(data[offset:stop].removesuffix(b"\r").decode(errors="replace"))
                offset = stop + 1
            return {"lines": lines}


def decode_task_diff(patch):
    # Git escapes literal backslashes even with quotePath=false, so \xNN escapes
    # distinguish invalid filename bytes without changing UTF-8 paths or hunk text.
    files = []
    for change in patch.split(b"\ndiff --git "):
        header, marker, hunks = change.partition(b"\n@@ ")
        files.append(header.decode(errors="backslashreplace") + (marker + hunks).decode(errors="replace"))
    return "\ndiff --git ".join(files)


def default_kind(path):
    *folders, name = path.lower().split(b"/")
    if name.endswith((b".md", b".rst", b".adoc")):
        return "production"
    support = (b"test_support", b"test_harness", b"testdata", b"__mocks__", b"__fixtures__")
    if name == b"conftest.py" or any(part in support for part in folders):
        return "test_support"
    if (any(part in (b"test", b"tests", b"__tests__", b"ut") for part in folders)
            or re.search(rb"^test_|^(?:test|tests)\.[^.]+$|[._](?:test|tests|spec|ut)\.[^.]+$", name)):
        return "test"
    return "production"


def numstat(data):
    # With -z a rename/copy has an empty name followed by the two unquoted paths.
    fields = iter(data.split(b"\0"))
    for entry in fields:
        added, removed, path = entry.split(b"\t", 2)
        if not path:
            next(fields)  # old path
            path = next(fields)
        if added == removed == b"-":
            added = removed = 0
        yield path, int(added), int(removed)


def review_preview(output, annotations, limit):
    totals = {scope: dict(files=0, added=0, removed=0) for scope in ("all", "production")}
    preview = []
    result = dict(files=preview, totals=totals, truncated=False)
    if not output.seek(0, 2):
        return result

    # Git emits both formats from the same ordered queue. Index offsets without
    # loading the (potentially much larger than the preview) patch into memory.
    with mmap.mmap(output.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = data.find(b"\0\0") + 2
        order = {}
        for index, entry in enumerate(annotations):
            order.setdefault(entry["path"].encode(), (index, entry["kind"]))
        files = []
        for index, (path, added, removed) in enumerate(numstat(data[:start - 2])):
            if path in order:
                rank, kind = order[path]
            else:
                rank, kind = len(annotations), default_kind(path)
            production = kind == "production"
            for scope in ("all", "production") if production else ("all",):
                totals[scope]["files"] += 1
                totals[scope]["added"] += added
                totals[scope]["removed"] += removed
            files.append((not production, rank, path, index, kind))

        offsets = [start]
        while (boundary := data.find(b"\ndiff --git ", offsets[-1])) != -1:
            offsets.append(boundary + 1)
        if len(files) != len(offsets) or data[start:start + 11] != b"diff --git ":
            # A type change can split one path into two patches. Only the path totals are reliable.
            return dict(diff=decode_task_diff(data[start:start + limit]), truncated=len(data) > start + limit,
                        unclassified=True, totals=totals)
        offsets.append(len(data))

        for _, _, _, index, kind in sorted(files):
            if not limit:
                result["truncated"] = True
                break
            begin, end = offsets[index:index + 2]
            stop = min(end, begin + limit)
            preview.append(dict(kind=kind, diff=decode_task_diff(data[begin:stop]), clipped=stop < end))
            limit -= stop - begin
            if stop < end:
                result["truncated"] = True
                break
    return result
