"""Order a bounded patch preview using the same Git comparison as its full statistics."""
import mmap
import re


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
