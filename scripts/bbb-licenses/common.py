"""Helpers shared by generate.py and test.py: license text classification and input readers."""

import csv
import json
import os
import re
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))

# Phrases that identify a license text. A text may carry several licenses (dual
# licensing, or a component that bundles others), so every match is returned.
SIGNATURES = [
    ("Apache-2.0", [r"Apache License,?\s+Version 2\.0", r"www\.apache\.org/licenses/LICENSE-2\.0"]),
    ("MIT", [r"Permission is hereby granted, free of charge, to any person obtaining"]),
    ("BSD-3-Clause", [r"Neither the name of", r"names? of (its|the|their) contributors may be used"]),
    ("BSD-2-Clause", [r"Redistributions? (of|in) (source|binary)"]),
    ("ISC", [r"Permission to use, copy, modify, and(/or)? distribute this software for any\s+purpose with or without fee is hereby granted, provided that the above\s+copyright notice"]),
    ("0BSD", [r"Permission to use, copy, modify, and/or distribute this software for any\s+purpose with or without fee is hereby granted\.\s"]),
    ("MPL-2.0", [r"Mozilla Public License,?\s+(v\. |version )?2\.0"]),
    ("GPL", [r"GNU (AFFERO |LESSER |LIBRARY )?GENERAL PUBLIC LICENSE"]),
    ("Unicode-3.0", [r"UNICODE LICENSE V3"]),
    ("Zlib", [r"altered source versions must be plainly marked as such"]),
    ("BlueOak-1.0.0", [r"Blue Oak Model License"]),
    ("CC0-1.0", [r"CC0 1\.0 Universal", r"creativecommons\.org/publicdomain/zero/1\.0",
                 r"dedicated all copyright and related and neighboring rights to this software to the public domain worldwide"]),
    ("CC-BY-4.0", [r"Attribution 4\.0 International"]),
    ("PSF-2.0", [r"PYTHON SOFTWARE FOUNDATION LICENSE VERSION 2"]),
    ("public-domain", [r"disclaims copyright to this source code", r"dedicated to the public domain",
                       r"released into the public domain", r"\bThe Unlicense\b|unlicense\.org"]),
]
COMPILED = [(spdx, [re.compile(p, re.IGNORECASE) for p in pats]) for spdx, pats in SIGNATURES]


def classify(text):
    """Set of license ids whose signature occurs in the text."""
    flat = re.sub(r"\s+", " ", text)
    found = {spdx for spdx, pats in COMPILED if any(p.search(flat) for p in pats)}
    if "BSD-3-Clause" in found:
        found.discard("BSD-2-Clause")
    if "ISC" in found:
        found.discard("0BSD")
    if "MPL-2.0" in found:
        found.discard("GPL")  # the MPL names the GNU licenses as its Secondary Licenses
    return found


CABAL_SPDX = {"BSD3": "BSD-3-Clause", "BSD2": "BSD-2-Clause", "PublicDomain": "LicenseRef-PublicDomain",
              "OtherLicense": "LicenseRef-Other", "Apache-2": "Apache-2.0", "MPL-2": "MPL-2.0"}


def cabal_spdx(value):
    value = (value or "").strip()
    return CABAL_SPDX.get(value, value)


def read_tsv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def curated():
    return read_json(os.path.join(HERE, "curated.json"))


LOADER = re.compile(r"^ld-linux[-.]")


def library_names(needed, sonames):
    """Printed names of NEEDED entries, glibc first, then alphabetical; raises on an unknown soname."""
    unknown = sorted(set(needed) - set(sonames))
    if unknown:
        raise SystemExit(f"NEEDED entries without a name in curated.json system_libraries: {unknown}")
    names = {sonames[n] for n in needed}
    return sorted(names, key=lambda n: (n != "glibc", n.lower()))


def library_sentence(engine, cli_ext):
    return (f"Libraries the executables load dynamically from the system are not part of them and are not "
            f"listed: the engine loads {', '.join(engine)}; cli-ext, inside the CLI, loads {', '.join(cli_ext)}.")


def read_text(path):
    with open(path, "rb") as f:
        return f.read().decode("utf-8", "replace")


def template(name, holder):
    """A standard license text (texts/<name>) with the copyright placeholder filled in."""
    text = read_text(os.path.join(HERE, "texts", name))
    text = re.sub(r"Copyright (\(c\) )?<year> <(owner|copyright holders)>\.?", f"Copyright \\1{holder}", text)
    return text


def files_under(base):
    out = {}
    for dirpath, _dirs, files in os.walk(base):
        for f in files:
            path = os.path.join(dirpath, f)
            out[os.path.relpath(path, base)] = read_text(path)
    return out


class NodeSource:
    """The Node.js source tarball the CLI's runtime is built from, checked against curated.json."""

    def __init__(self, path, expected_sha256):
        import hashlib
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != expected_sha256:
            raise SystemExit(f"{path}: sha256 {h.hexdigest()} is not the pinned {expected_sha256}")
        self.path = path
        self._files = {}

    def read(self, rel):
        if rel not in self._files:
            with tarfile.open(self.path, "r:xz") as tar:
                prefix = tar.getmembers()[0].name.split("/")[0]
                member = tar.getmember(f"{prefix}/{rel}")
                self._files[rel] = tar.extractfile(member).read().decode("utf-8", "replace")
        return self._files[rel]


SECTION = re.compile(r"^- (.+?), located at (\S+?),? is licensed as follows:\s*$", re.MULTILINE)


def node_license_sections(text):
    """(core text, [(name, location, text)]) of the Node.js LICENSE file."""
    marker = "The externally maintained libraries used by Node.js are:"
    core, _, rest = text.partition(marker)
    matches = list(SECTION.finditer(rest))
    sections = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(rest)
        body = rest[m.end():end].strip("\n")
        sections.append((m.group(1), m.group(2), body))
    return core.strip() + "\n", sections

