#!/usr/bin/env python3
"""Generate hasura-licenses.txt, the license file of a release of this fork.

Inputs, as the release build produces them:
  --engine DIR   engine-license-inputs-<distro>-<arch> (collect-engine.py), one per build
  --cli DIR      cli-license-inputs-<arch> (collect-cli.py), one per architecture
  --node-src F   the Node.js source tarball of curated.json (checked against its sha256)
  --repo DIR     this repository (LICENSE, LICENSE-community, the mimalloc sources)

The builds must agree: every engine build must link the same packages with the same
licenses, and both CLI architectures the same Go modules, npm packages and Node.js
components. Anything the inputs cannot decide comes from curated.json, and every
curated entry must be used.

Writes the text file and inventory.json, which test.py checks.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

FORK = "https://github.com/bigbluebutton/hasura-graphql-engine"


class Out:
    def __init__(self):
        self.components = []
        self.texts = {}  # sha -> {"id", "text"}
        self.order = []

    def text_id(self, text):
        norm = text.replace("\r\n", "\n").strip("\n") + "\n"
        sha = hashlib.sha256(norm.encode()).hexdigest()
        if sha not in self.texts:
            self.texts[sha] = {"id": f"T{len(self.texts) + 1}", "text": norm}
            self.order.append(sha)
        return self.texts[sha]["id"]

    def add(self, section, name, version, spdx, texts, source="", holder="", note=""):
        comp = {"section": section, "name": name, "version": version, "spdx": spdx,
                "source": source, "holder": holder, "note": note,
                "texts": [[label, self.text_id(t)] for label, t in texts]}
        self.components.append(comp)
        return comp


def fail(msg):
    raise SystemExit(f"generate.py: {msg}")


def render_text(spec, repo, spdx, holder):
    """(label, text) of a curated text: a standard text with the holder (template), a text kept in
    texts/ (vendored), or a quote of a source file of the repository from one line to another."""
    if "template" in spec:
        text = common.template(spec["template"], holder)
        if "copyright_line" in spec:
            text = re.sub(r"^Copyright .*$", spec["copyright_line"], text, count=1, flags=re.MULTILINE)
        return (f"standard {spdx} text", text)
    if "vendored" in spec:
        return (f"texts/{spec['vendored']}", common.read_text(os.path.join(common.HERE, "texts", spec["vendored"])))
    src = common.read_text(os.path.join(repo, spec["file"]))
    start = src.index(spec["from"])
    end = src.index(spec["to"], start) + len(spec["to"])
    return (f"{spec['file']} (header)", src[start:end])


# ---------------------------------------------------------------- engine

def engine_inventory(dirs):
    keyed = {}
    for d in dirs:
        rows = common.read_tsv(os.path.join(d, "units.tsv"))
        key = [(r["package"], r["version"], r["source"], r["license"], r["license_files"], r["texts"]) for r in rows]
        keyed[d] = key
    first = dirs[0]
    for d in dirs[1:]:
        if keyed[d] != keyed[first]:
            diff = set(keyed[d]) ^ set(keyed[first])
            fail(f"engine inventories differ between {first} and {d}: {sorted(diff)[:5]}")
    return common.read_tsv(os.path.join(first, "units.tsv")), first


def engine_source(row, tag, ghc_version):
    name, version, src, notes = row["package"], row["version"], row["source"], row["notes"]
    if src == "repo-tar" or (src == "pre-existing" and "Hackage" in notes):
        return f"https://hackage.haskell.org/package/{name}-{version}"
    if src == "source-repo":
        m = re.search(r"checkout of (\S+) (\S+)", notes)
        return f"{m.group(1)} (commit {m.group(2)})" if m else ""
    if src == "local":
        m = re.search(r"this repository \(([^)]*)\)", notes)
        path = (m.group(1) if m else "server").rstrip("/.").rstrip("/") or "server"
        return f"{FORK}/tree/{tag}/{path}"
    return f"https://downloads.haskell.org/~ghc/{ghc_version}/ghc-{ghc_version}-src.tar.xz"


def add_engine(out, args, cur, used):
    rows, base = engine_inventory(args.engine)
    summary = common.read_text(os.path.join(base, "summary.txt"))
    ghc_version = re.search(r"compiler: ghc-(\S+)", summary).group(1)
    gs = re.search(r"GHC source: GHC source (\S+) sha256 ([0-9a-f]{64})", summary)
    if gs and (gs.group(1), gs.group(2)) != (cur["engine"]["ghc_source"]["url"], cur["engine"]["ghc_source"]["sha256"]):
        fail(f"GHC source tarball {gs.group(1)} sha256 {gs.group(2)} is not the one pinned in curated.json")
    ecur = cur["engine"]
    repo_license = common.read_text(os.path.join(args.repo, cur["hasura"]["engine"]["file"]))
    for row in rows:
        name, version = row["package"], row["version"]
        pkg_dir = os.path.join(base, "packages", f"{name}-{version}", "license-files")
        files = common.files_under(pkg_dir) if os.path.isdir(pkg_dir) else {}
        files = {("(GHC) " + k[len("ghc-root-"):] if k.startswith("ghc-root-") else k): v
                 for k, v in files.items() if v.strip()}  # an empty LICENSE file is no text
        if "no sha256 match" in row["notes"] or "not in index" in row["notes"]:
            fail(f"{name}-{version}: the .cabal the build used is not in the Hackage index ({row['notes']})")
        if row["texts_missing"] != "-":
            fail(f"{name}-{version}: declared license files missing from the package: {row['texts_missing']}")
        spdx = common.cabal_spdx(row["license"])
        texts = sorted(files.items())
        note = ""
        if name in ecur["chosen_license"]:
            ch = ecur["chosen_license"][name]
            used.add(("chosen_license", name))
            spdx = ch["spdx"]
            texts = [(k, v) for k, v in texts if k in ch["texts"]]
            note = ch["reason"]
        kinds = dict(re.findall(r"([^,\[]+)\[([a-z-]+)\]", row["texts"]))
        has_license_text = any(kinds.get(k) in ("declared", "undeclared", "ghc-root") for k, _v in texts)
        if name in ecur["repository_packages"]["names"]:
            used.add(("repository_packages", name))
            if not has_license_text:
                spdx = ecur["repository_packages"]["spdx"]
                texts = texts + [("LICENSE of this repository", repo_license)]
                note = ecur["repository_packages"]["reason"]
        elif name in ecur["no_text"]:
            used.add(("no_text", name))
            nt = ecur["no_text"][name]
            if row["license"] != nt["declared"]:
                fail(f"{name}-{version} declares license {row['license']}, curated.json expects {nt['declared']}")
            if has_license_text:
                fail(f"{name} is curated as having no license text, but texts were collected: {[k for k, _ in texts]}")
            spdx = nt["spdx"] if nt["spdx"] != "none" else spdx
            note = nt["reason"]
            if nt.get("template"):
                texts = texts + [(f"standard {nt['spdx']} text", common.template(nt["template"], nt["holder"]))]
            elif nt["spdx"] == "LicenseRef-PublicDomain":
                texts = texts + [("public domain statement", f"{name} {version} (author {nt['holder']}) is released into the "
                                  "public domain: its .cabal file declares license PublicDomain and the package ships "
                                  "no license file.")]
            if nt["spdx"] == "none":
                out.add("engine-excluded", name, version, "none", [], note=note)
                continue
        elif not has_license_text:
            fail(f"engine package {name}-{version} ({spdx}) has no license text and no curated entry")
        out.add("engine", name, version, spdx, texts, source=engine_source(row, args.tag, ghc_version), note=note)

    for v in ecur["vendored"]:
        if "covered" in v:
            continue
        texts = [render_text(v["text"], args.repo, v["spdx"], v["holder"])]
        out.add("engine-vendored", v["name"], "", v["spdx"], texts, holder=v["holder"],
                source=f"{FORK}/tree/{args.tag}/{os.path.dirname(v['files'][0])}", note=v["reason"])

    for comp in ecur["c_components"]:
        if "package" in comp:
            pdir = os.path.join(base, "packages", next(p for p in os.listdir(os.path.join(base, "packages"))
                                                        if p.startswith(comp["package"] + "-")))
            text = common.read_text(os.path.join(pdir, "license-files", comp["text"]))
        else:
            text = common.read_text(os.path.join(args.repo, comp["text"]))
        out.add("engine-c", comp["name"], "", comp["spdx"], [(comp["text"], text)],
                holder=comp["holder"], note=comp["reason"])
    return rows


# ---------------------------------------------------------------- cli

def cli_inventory(dirs):
    data = {}
    for d in dirs:
        go = [(r["module"], r["version"], r["buildinfo_sum"]) for r in common.read_tsv(os.path.join(d, "go-modules.tsv"))]
        npm = [(r["dir"], r["name"], r["version"], r["license"]) for r in common.read_tsv(os.path.join(d, "npm-packages.tsv"))]
        node = common.read_json(os.path.join(d, "node.json"))
        data[d] = (go, npm, node["version"], node["versions"])
    first = dirs[0]
    for d in dirs[1:]:
        for i, what in enumerate(["Go modules", "npm packages", "Node.js version", "Node.js component versions"]):
            if data[d][i] != data[first][i]:
                fail(f"{what} differ between {first} and {d}")
    return first


def add_cli(out, args, cur, used, node_src):
    base = cli_inventory(args.cli)
    ccur = cur["cli"]
    hcur = cur["hasura"]
    # Go standard library and modules
    out.add("cli-go", "Go standard library and runtime", re.search(r"go[0-9.]+", common.read_text(
        os.path.join(base, "go-version-m.txt"))).group(0), "BSD-3-Clause",
        [("LICENSE of the Go distribution", common.read_text(os.path.join(base, "go-LICENSE")))],
        source="https://go.dev/dl/", holder="The Go Authors")
    for row in common.read_tsv(os.path.join(base, "go-modules.tsv")):
        mv = f"{row['module']}@{row['version']}"
        files = common.files_under(os.path.join(base, "go", mv)) if row["files"] != "-" else {}
        texts = sorted(files.items())
        note = ""
        lic = set()
        for k, v in texts:
            if not os.path.basename(k).upper().startswith("NOTICE"):
                lic |= common.classify(v)
        spdx = " AND ".join(sorted(lic)) if lic else ""
        if row["module"] in ccur["go_overrides"]:
            ov = ccur["go_overrides"][row["module"]]
            used.add(("go_overrides", row["module"]))
            texts = [(k, v) for k, v in texts if k in ov["texts"] or os.path.basename(k).upper().startswith("NOTICE")]
            spdx, note = ov["spdx"], ov["reason"]
        if not spdx:
            fail(f"Go module {mv}: no license recognized in {[k for k, _ in texts]}")
        out.add("cli-go", row["module"], row["version"], spdx, texts,
                source=f"https://proxy.golang.org/{row['module'].lower()}/@v/{row['version']}.zip")

    # third-party code in the CLI's own sources
    for v in ccur["vendored"]:
        if "covered" in v:
            continue
        out.add("cli-vendored", v["name"], "", v["spdx"],
                [render_text(t, args.repo, v["spdx"], v["holder"]) for t in v["texts"]], holder=v["holder"],
                source=f"{FORK}/tree/{args.tag}/{os.path.dirname(v['files'][0])}", note=v["reason"])

    # cli-ext, pkg and the npm packages
    hc = hcur["cli_ext"]
    out.add("cli-npm", "cli-ext (Hasura)", "", hc["spdx"],
            [(hc["file"], common.read_text(os.path.join(args.repo, hc["file"])))], holder=hc["holder"],
            source=f"{FORK}/tree/{args.tag}/cli-ext", note=hc["reason"])
    pk = ccur["pkg"]
    out.add("cli-npm", pk["name"], "", pk["spdx"], [("LICENSE", common.read_text(os.path.join(base, "extra", pk["text"])))],
            holder=pk["holder"], note=pk["reason"])
    seen = set()
    for row in common.read_tsv(os.path.join(base, "npm-packages.tsv")):
        key = (row["name"], row["version"])
        if key in seen:
            continue
        seen.add(key)
        files = common.files_under(os.path.join(base, "npm", row["dir"])) if row["files"] != "-" else {}
        texts = sorted((k, v) for k, v in files.items() if v.strip())
        spdx = row["license"]
        note = ""
        if not texts:
            if spdx not in ("MIT", "ISC", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause"):
                fail(f"npm package {row['name']}@{row['version']} ({spdx}) ships no license file")
            holder = row["author"] if row["author"] != "-" else f"the {row['name']} authors"
            texts = [(f"standard {spdx} text", common.template(f"{spdx}.txt", holder))]
            note = f"the package ships no license file; its package.json declares {spdx}"
        out.add("cli-npm", row["name"], row["version"], spdx, texts,
                source=f"https://www.npmjs.com/package/{row['name']}/v/{row['version']}", holder=row["author"], note=note)

    # Node.js runtime
    ncur = cur["node"]
    node = common.read_json(os.path.join(base, "node.json"))
    if node["version"] != "v" + ncur["version"]:
        fail(f"cli-ext embeds Node.js {node['version']}, curated.json describes v{ncur['version']}")
    core, sections = common.node_license_sections(node_src.read("LICENSE"))
    out.add("cli-node", "Node.js", ncur["version"], ncur["core"]["spdx"], [("LICENSE (Node.js)", core)],
            holder=ncur["core"]["holder"], source=ncur["source_url"])
    for name, location, body in sections:
        if name in ncur["included"]:
            used.add(("node-included", name))
            text = textwrap.dedent(body).strip()
            text = re.sub(r'^"""\n?|\n?"""$', "", text).strip("\n")
            out.add("cli-node", name, "", ncur["included"][name]["spdx"], [(f"Node.js LICENSE, {location}", text)],
                    note=f"located at {location} in the Node.js sources")
        elif name in ncur["excluded"]:
            used.add(("node-excluded", name))
            out.add("cli-node-excluded", name, "", "none", [], note=ncur["excluded"][name]["reason"])
        else:
            fail(f"the Node.js LICENSE has a section for {name} ({location}) that curated.json does not classify")
    pf = ccur["pkg_fetch"]
    lock = common.read_json(os.path.join(args.repo, "cli-ext", "package-lock.json"))
    out.add("cli-node", pf["name"], lock["packages"][pf["lock_key"]]["version"], pf["spdx"],
            [("license.md", common.read_text(os.path.join(base, "extra", pf["text"])))],
            holder=pf["holder"], source=f"https://www.npmjs.com/package/@yao-pkg/pkg-fetch/v/{lock['packages'][pf['lock_key']]['version']}",
            note=pf["reason"])
    for add in ncur["additional"]:
        t = add["text"]
        if "node" in t:
            texts = [(t["node"], node_src.read(t["node"]))]
        elif "vendored" in t:
            texts = [(f"texts/{t['vendored']}", common.read_text(os.path.join(common.HERE, "texts", t["vendored"])))]
        elif "node_excerpt" in t:
            src = node_src.read(t["node_excerpt"]).splitlines()
            i = next(i for i, line in enumerate(src) if t["from"] in line)
            texts = [(t["node_excerpt"], "\n".join(src[i:i + t["lines"]]))]
        else:
            texts = []
        out.add("cli-node", add["name"], "", add["spdx"], texts, holder=add["holder"],
                note=add["reason"] + (f" (covered by the {t['same_as']} text)" if "same_as" in t else ""))


# ---------------------------------------------------------------- output

SECTIONS = [
    ("hasura", "HASURA GRAPHQL ENGINE AND CLI"),
    ("engine", "GRAPHQL ENGINE: HASKELL PACKAGES LINKED INTO THE EXECUTABLE"),
    ("engine-c", "GRAPHQL ENGINE: C LIBRARIES COMPILED INTO THE EXECUTABLE"),
    ("engine-vendored", "GRAPHQL ENGINE: THIRD-PARTY CODE VENDORED IN PACKAGES OF THIS REPOSITORY"),
    ("cli-go", "CLI: GO STANDARD LIBRARY AND MODULES"),
    ("cli-vendored", "CLI: THIRD-PARTY CODE IN THE SOURCES OF THE CLI ITSELF"),
    ("cli-npm", "CLI: cli-ext AND THE NPM PACKAGES IT BUNDLES"),
    ("cli-node", "CLI: THE NODE.JS RUNTIME EMBEDDED IN cli-ext"),
]


def system_libraries(args, cur):
    """Printed names of the libraries the engine executables and cli-ext load, from their NEEDED entries.
    Builds may differ only in the dynamic loader."""
    sonames = cur["system_libraries"]["sonames"]
    result = {}
    for key, dirs in (("engine", args.engine), ("cli-ext", args.cli)):
        sets = {}
        for d in dirs:
            path = os.path.join(d, "elf.json")
            if not os.path.exists(path):
                fail(f"{d} has no elf.json (NEEDED entries of the executable)")
            sets[d] = common.read_json(path)["needed"]
        first = dirs[0]
        for d in dirs[1:]:
            a = {n for n in sets[d] if not common.LOADER.match(n)}
            b = {n for n in sets[first] if not common.LOADER.match(n)}
            if a != b:
                fail(f"NEEDED entries differ between {first} and {d}: {sorted(a ^ b)}")
        result[key] = common.library_names([n for d in dirs for n in sets[d]], sonames)
    return result


def render(out, args, cur, counts, libs):
    lines = []
    w = lines.append
    w("Hasura GraphQL Engine and CLI: licenses")
    w("")
    w(f"Release {args.tag} of {FORK}")
    w(f"Commit {args.commit}")
    w("")
    for para in [
        "This file covers the executables published with that release: hasura-graphql-engine-<distro>-<arch>, "
        "the Hasura GraphQL Engine community edition, and hasura-cli-linux-<arch>, the Hasura CLI with the cli-ext "
        "helper embedded in it. It is generated by scripts/bbb-licenses in the release build: the engine part from "
        "the cabal build plan of the engine, the CLI part from the CLI executables themselves (their Go build "
        "information, the pkg snapshot of cli-ext and its embedded Node.js runtime).",
        "The engine is a modified build of the Apache-2.0 licensed Hasura GraphQL Engine community edition. The "
        "modifications relative to upstream are listed in BBB-CHANGES.md at the root of the fork. The fork is "
        "maintained by the BigBlueButton project and is not affiliated with, nor endorsed by, Hasura, Inc.; "
        "\"Hasura\" is a trademark of Hasura, Inc. The CLI and cli-ext are built from the cli and cli-ext "
        "directories of the fork, which do not modify upstream.",
        "Each component below names its license, where its source is, and the license texts it ships, by "
        "reference to the texts reproduced once each at the end of this file. "
        + common.library_sentence(libs["engine"], libs["cli-ext"]),
    ]:
        lines.extend(textwrap.wrap(para, 79, break_on_hyphens=False))
        w("")
    lines.extend(textwrap.wrap(
        f"Engine: {counts['engine']} Haskell packages, {counts['engine-c']} C libraries and "
        f"{counts['engine-vendored']} third-party sources vendored in its own packages. "
        f"CLI: {counts['go']} Go modules, {counts['cli-vendored']} third-party sources in its own code, "
        f"{counts['npm']} npm packages and the Node.js "
        f"{cur['node']['version']} runtime.", 79, break_on_hyphens=False))
    w("")

    hcur = cur["hasura"]
    out.add("hasura", "Hasura GraphQL Engine (engine and CLI)", args.tag, hcur["engine"]["spdx"],
            [("LICENSE", common.read_text(os.path.join(args.repo, "LICENSE")))], holder=hcur["engine"]["holder"],
            source=f"{FORK}/tree/{args.tag}", note=f"{hcur['engine']['reason']}; {hcur['cli']['reason']}")
    for n, (key, title) in enumerate(SECTIONS, 1):
        comps = [c for c in out.components if c["section"] == key]
        w("=" * 79)
        w(f"{n}. {title}")
        w("=" * 79)
        w("")
        for c in comps:
            w(f"{c['name']}{' ' + c['version'] if c['version'] else ''}")
            w(f"  License: {c['spdx']}")
            if c["holder"] and c["holder"] != "-":
                w(f"  Copyright: {c['holder']}")
            if c["source"]:
                label = "Source code" if "MPL" in c["spdx"] else "Source"
                w(f"  {label}: {c['source']}")
                if "MPL" in c["spdx"]:
                    w("    (Mozilla Public License 2.0, section 3.2(a): the source code of this component "
                      "is available there)")
            for label, tid in c["texts"]:
                w(f"  Text: [{tid}] {label}")
            if c["note"]:
                for i, ln in enumerate(textwrap.wrap(c["note"], 71, break_on_hyphens=False)):
                    w(("  Note: " if i == 0 else "        ") + ln)
            w("")
        if key == "engine":
            excl = [c for c in out.components if c["section"] == "engine-excluded"]
            for c in excl:
                w(f"{c['name']} {c['version']}")
                w("  License: none (no code linked)")
                for i, ln in enumerate(textwrap.wrap(c["note"], 71, break_on_hyphens=False)):
                    w(("  Note: " if i == 0 else "        ") + ln)
                w("")
        if key == "cli-node":
            excl = sorted(c["name"] for c in out.components if c["section"] == "cli-node-excluded")
            w("Not part of this runtime, although the Node.js LICENSE lists them:")
            for c in [c for c in out.components if c["section"] == "cli-node-excluded"]:
                w(f"  {c['name']}: {c['note']}")
            w("")
    w("=" * 79)
    w(f"{len(SECTIONS) + 1}. LICENSE TEXTS")
    w("=" * 79)
    for sha in out.order:
        t = out.texts[sha]
        w("")
        w(f"----- [{t['id']}] " + "-" * (70 - len(t["id"])))
        w("")
        lines.extend(t["text"].rstrip("\n").splitlines())
    return "\n".join(line.rstrip() for line in lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--engine", action="append", required=True)
    ap.add_argument("--cli", action="append", required=True)
    ap.add_argument("--node-src", required=True)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--commit", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--inventory", required=True)
    args = ap.parse_args()
    args.engine.sort()
    args.cli.sort()

    cur = common.curated()
    node_src = common.NodeSource(args.node_src, cur["node"]["source_sha256"])
    out = Out()
    used = set()
    add_engine(out, args, cur, used)
    add_cli(out, args, cur, used, node_src)

    expected = ({("repository_packages", n) for n in cur["engine"]["repository_packages"]["names"]}
                | {("no_text", n) for n in cur["engine"]["no_text"]}
                | {("chosen_license", n) for n in cur["engine"]["chosen_license"]}
                | {("go_overrides", n) for n in cur["cli"]["go_overrides"]}
                | {("node-included", n) for n in cur["node"]["included"]}
                | {("node-excluded", n) for n in cur["node"]["excluded"]})
    stale = sorted(expected - used)
    if stale:
        fail(f"curated.json entries that match nothing in this build: {stale}")

    counts = {
        "engine": sum(1 for c in out.components if c["section"] == "engine"),
        "engine-c": sum(1 for c in out.components if c["section"] == "engine-c"),
        "engine-vendored": sum(1 for c in out.components if c["section"] == "engine-vendored"),
        "cli-vendored": sum(1 for c in out.components if c["section"] == "cli-vendored"),
        "go": sum(1 for c in out.components if c["section"] == "cli-go") - 1,
        "npm": len({c["name"] for c in out.components if c["section"] == "cli-npm" and c["version"]}),
    }
    libs = system_libraries(args, cur)
    text = render(out, args, cur, counts, libs)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(text)
    with open(args.inventory, "w", encoding="utf-8") as f:
        json.dump({"tag": args.tag, "commit": args.commit, "counts": counts, "system_libraries": libs,
                   "components": out.components,
                   "texts": {out.texts[s]["id"]: out.texts[s]["text"] for s in out.order}}, f, indent=1)
    print(f"{args.out}: {len(text.encode())} bytes, {len(out.components)} components, {len(out.texts)} distinct texts; {counts}")


if __name__ == "__main__":
    main()
