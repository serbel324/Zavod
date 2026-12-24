#!/usr/bin/env python3
"""Publish a reviewed ydbd_slice description for an exact set of dedicated hosts."""
import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zavod.__main__ import default_connection, read_token, request_json
from zavod.protocol import validate_slice_name
from zavod.ydb_deploy import slice_settings


def load_description(source):
    text = source.read_text()
    if source.suffix == ".json":
        return json.loads(text)
    try:
        import yaml
    except ImportError:
        raise ValueError("Install PyYAML on the operator workstation or supply a JSON file") from None
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ValueError(f"Cannot parse the slice YAML ({error})") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="YDB slice name in Zavod")
    parser.add_argument("source", type=Path, help="Reviewed single-file YDB YAML or JSON description")
    parser.add_argument("hosts", nargs="+", help="Expected SSH hostnames, one per dedicated machine")
    args = parser.parse_args()
    try:
        name = validate_slice_name(args.name)
        description = load_description(args.source)
        database, port, components = slice_settings(description, args.hosts)
        content = json.dumps(description, indent=2, allow_nan=False)
        if "CHANGE_ME_HOST_" in content:
            raise ValueError("Replace every host placeholder in the slice description")
        url, token_file = default_connection()
        settings = request_json(url.rstrip("/"), "config", read_token(token_file), {})
        root = Path(settings.get("ydb_root", ""))
        if not root.is_absolute():
            raise ValueError("Set the YDB controller directory in Clusters → Controller settings")
        os.umask(0o077)
        path = root / "slices" / (name + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x") as stream:
            stream.write(content + "\n")
        print(f"{path}  database={database}  grpc={port}  components={' '.join(components)}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
