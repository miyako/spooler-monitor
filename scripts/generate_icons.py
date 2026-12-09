#!/usr/bin/env python3
"""Optional bootstrap: copy assets/logo.png into missing component icons.

assets/logo.png is the artwork source. The bootstrap copies it unchanged to
Resources/logo.png and wraps the same bytes in a 64x64 PNG-in-SVG
Resources/logo.svg. The committed Resources/logo.png and Resources/logo.svg
are the source of truth once present. This helper only creates icons for a
new project that has none; it never overwrites an existing icon. Use
scripts/validate_icons.py to check icons.
"""
import argparse
import base64
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))


def wrap_svg(png):
    return ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="64" height="64" viewBox="0 0 64 64">\n'
            '  <image x="0" y="0" width="64" height="64" xlink:href="data:image/png;base64,'
            + base64.b64encode(png).decode("ascii") + '"/>\n</svg>\n').encode("ascii")


def generate(root, check=False):
    if check:
        import validate_icons
        validate_icons.validate(root)
        return []
    root = Path(root)
    config = json.loads((root / "template.json").read_text())
    directory = root / "component" / config["repository"] / "Resources"
    targets = [directory / name for name in ("logo.png", "logo.svg")]
    existing = [path for path in targets if path.exists()]
    if len(existing) == len(targets):
        return []
    if existing:
        raise ValueError("refusing to bootstrap icons; existing custom icon would be mismatched: "
                         + ", ".join(str(path) for path in existing))
    source = root / "assets" / "logo.png"
    png = source.read_bytes()
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("assets/logo.png is not a PNG")
    svg = wrap_svg(png)
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for path, content in zip(targets, (png, svg)):
        with open(path, "xb") as handle:
            handle.write(content)
        written.append(path)
    return written


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true",
                        help="validate existing icons (same as scripts/validate_icons.py)")
    args = parser.parse_args()
    try:
        generate(args.root, args.check)
    except (ValueError, OSError, KeyError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
