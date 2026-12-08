#!/usr/bin/env python3
"""Check hasura-licenses.txt against the inputs it was generated from.

The CLI claims C1a to C7b are the 28 rows of the review of the CLI license
notice done on release v2.50.7-bbb.5; E1 to E9 cover the engine (E7 also cli-ext's
system libraries); M1 the source
code offer that MPL-2.0 section 3.2(a) asks for. Every claim is checked on every
architecture given. Prints one line per claim, writes a Markdown table to
$GITHUB_STEP_SUMMARY when set, and exits 1 if any claim fails.
"""

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

NOTABLE_GO = {
    "golang.org/x/crypto": {"BSD-3-Clause"}, "golang.org/x/net": {"BSD-3-Clause"}, "golang.org/x/sys": {"BSD-3-Clause"},
    "golang.org/x/term": {"BSD-3-Clause"}, "golang.org/x/text": {"BSD-3-Clause"}, "golang.org/x/sync": {"BSD-3-Clause"},
    "google.golang.org/protobuf": {"BSD-3-Clause"}, "github.com/spf13/cobra": {"Apache-2.0"},
    "github.com/spf13/afero": {"Apache-2.0"}, "github.com/spf13/viper": {"MIT"}, "github.com/spf13/cast": {"MIT"},
    "github.com/gin-gonic/gin": {"MIT"}, "github.com/go-git/go-git/v5": {"Apache-2.0"},
    "github.com/go-git/go-billy/v5": {"Apache-2.0"}, "cuelang.org/go": {"Apache-2.0"},
    "go.mongodb.org/mongo-driver/v2": {"Apache-2.0"}, "github.com/ProtonMail/go-crypto": {"BSD-3-Clause"},
    "github.com/cloudflare/circl": {"BSD-3-Clause"}, "github.com/quic-go/quic-go": {"MIT"},
    "github.com/vektah/gqlparser/v2": {"MIT"}, "github.com/sirupsen/logrus": {"MIT"},
    "go.yaml.in/yaml/v2": {"Apache-2.0", "MIT"}, "go.yaml.in/yaml/v3": {"Apache-2.0", "MIT"},
    "github.com/briandowns/spinner": {"Apache-2.0"}, "github.com/skeema/knownhosts": {"Apache-2.0"},
    "github.com/cyphar/filepath-securejoin": {"BSD-3-Clause"}, "github.com/emirpasic/gods": {"BSD-2-Clause", "ISC"},
}
GO_NOTICES = {
    "go.yaml.in/yaml/v2": "Copyright 2011-2016 Canonical Ltd.",
    "go.yaml.in/yaml/v3": "Copyright 2011-2016 Canonical Ltd.",
    "github.com/skeema/knownhosts": "Copyright 2025 Skeema LLC and the Skeema Knownhosts authors",
    "github.com/briandowns/spinner": "Copyright (c) 2022 Brian J. Downs",
}
GO_ALLOWED = {"MIT", "BSD-2-Clause", "BSD-3-Clause", "Apache-2.0", "ISC"}
NPM_ALLOWED = {"MIT", "ISC", "0BSD", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "CC-BY-4.0"}
NPM_NOTABLE = {"graphql": "MIT", "inflection": "MIT", "@babel/core": "MIT", "@ardatan/relay-compiler": "MIT",
               "relay-runtime": "MIT", "fbjs": "MIT", "tslib": "0BSD"}
NPM_HOLDERS = {"graphql": "GraphQL Contributors", "inflection": "dreamerslab", "@babel/core": "Sebastian McKenzie",
               "@ardatan/relay-compiler": "Facebook, Inc.", "relay-runtime": "Facebook, Inc.", "fbjs": "Facebook, Inc.",
               "tslib": "Microsoft Corporation"}
RESTRICTIVE = {"GPL", "MPL-2.0"}


class Checks:
    def __init__(self):
        self.rows = []

    def claim(self, cid, text, ok, measured):
        self.rows.append((cid, text, bool(ok), measured))
        print(f"{'PASS' if ok else 'FAIL'} {cid}: {text} -- {measured}")

    def failed(self):
        return [r for r in self.rows if not r[2]]

    def summary(self):
        lines = ["| Claim | Check | Result | Measured |", "|---|---|---|---|"]
        for cid, text, ok, measured in self.rows:
            lines.append(f"| {cid} | {text} | {'pass' if ok else '**FAIL**'} | {measured.replace('|', '/')} |")
        return "\n".join(lines) + "\n"


def by_section(inv, section):
    return [c for c in inv["components"] if c["section"] == section]


def text_of(inv, comp):
    return "\n".join(inv["texts"][tid] for _label, tid in comp["texts"])


def check_cli(ch, cli_dirs, inv, cur, node_src, trees, repo):
    expect = cur["expect"]
    go_comps = {c["name"]: c for c in by_section(inv, "cli-go")}
    for d in cli_dirs:
        arch = common.read_json(os.path.join(d, "cli.json"))["arch"]
        vm = common.read_text(os.path.join(d, "go-version-m.txt"))
        mods = common.read_tsv(os.path.join(d, "go-modules.tsv"))
        ch.claim(f"C1a/{arch}", "statically linked Go program; the linked modules are in its build information",
                 "CGO_ENABLED=0" in vm and len(mods) == expect["go_modules"] and "=>" not in vm,
                 f"{re.search(r'go[0-9.]+', vm).group(0)}, CGO_ENABLED={'0' if 'CGO_ENABLED=0' in vm else '?'}, "
                 f"{len(mods)} modules (expected {expect['go_modules']}), no replace")
        names = {m["module"] for m in mods}
        missing = sorted(set(NOTABLE_GO) - names)
        ch.claim(f"C1b/{arch}", "the notable Go modules named are linked", not missing,
                 f"{len(NOTABLE_GO) - len(missing)}/{len(NOTABLE_GO)} present" + (f", missing {missing}" if missing else ""))
        bad_sum = [m["module"] for m in mods if not m["buildinfo_sum"] or m["buildinfo_sum"] != m["download_sum"]]
        wrong = {m: sorted(go_comps[m]["spdx"].split(" AND ")) for m, exp in NOTABLE_GO.items()
                 if m in go_comps and set(go_comps[m]["spdx"].split(" AND ")) != exp}
        ch.claim(f"C2a/{arch}", "licenses of the named modules, on sources matching the build's h1 sums",
                 not bad_sum and not wrong, f"h1 mismatches {bad_sum or 'none'}; license mismatches {wrong or 'none'}")
        classes = {}
        for c in go_comps.values():
            if c["name"] == "Go standard library and runtime":
                continue
            for lic in c["spdx"].split(" AND "):
                classes.setdefault(lic, 0)
                classes[lic] += 1
        ch.claim(f"C2b/{arch}", "the Go modules are under MIT, BSD-2-Clause, BSD-3-Clause, Apache-2.0 (gods also ISC)",
                 set(classes) <= GO_ALLOWED, ", ".join(f"{k} {v}" for k, v in sorted(classes.items())))
        notices = {}
        for m in mods:
            for f in (m["files"].split(",") if m["files"] != "-" else []):
                if os.path.basename(f).upper().startswith("NOTICE"):
                    notices[m["module"]] = common.read_text(os.path.join(d, "go", f"{m['module']}@{m['version']}", f))
        ok = set(notices) == set(GO_NOTICES) and all(GO_NOTICES[k] in re.sub(r"\s+", " ", v) for k, v in notices.items())
        ch.claim(f"C2c/{arch}", "the Apache-2.0 NOTICE files are those of yaml v2/v3, knownhosts and spinner, as quoted",
                 ok, f"NOTICE files: {sorted(notices)}")
        rows = [r for r in common.read_tsv(os.path.join(d, "go-list.tsv"))
                if r["module"] == "github.com/cyphar/filepath-securejoin"]
        spdx = {r["spdx"] for r in rows}
        ch.claim(f"C3/{arch}", "only BSD-3-Clause files of filepath-securejoin are compiled",
                 rows and spdx == {"BSD-3-Clause"}, f"{len(rows)} compiled files, SPDX {sorted(spdx)}")
        cli = common.read_json(os.path.join(d, "cli.json"))
        node = common.read_json(os.path.join(d, "node.json"))
        ch.claim(f"C5a/{arch}", "cli-ext is embedded in the CLI and runs a Node.js runtime of the pinned version",
                 cli["cli_ext_embedded"] and node["version"] == "v" + cur["node"]["version"],
                 f"embedded={cli['cli_ext_embedded']}, {node['version']}")
        cfg = node["config"]
        ch.claim(f"C5b/{arch}", "built without npm and the inspector, with small-icu",
                 cfg.get("node_install_npm") is False and cfg.get("v8_enable_inspector") == 0 and cfg.get("icu_small") is True,
                 f"node_install_npm={cfg.get('node_install_npm')}, v8_enable_inspector={cfg.get('v8_enable_inspector')}, icu_small={cfg.get('icu_small')}")
        check_node(ch, arch, d, node, inv, cur, node_src)
        npm = common.read_tsv(os.path.join(d, "npm-packages.tsv"))
        names = {r["name"] for r in npm}
        lics = {}
        for r in npm:
            lics.setdefault(r["license"], set()).add(r["name"])
        ok = (len(names) == expect["npm_package_names"] and set(lics) <= NPM_ALLOWED
              and lics.get("CC-BY-4.0", set()) <= {"caniuse-lite"} and lics.get("0BSD", set()) <= {"tslib"})
        ch.claim(f"C6a/{arch}", "npm packages under MIT, ISC, 0BSD, Apache-2.0, BSD-2/3; CC-BY-4.0 only caniuse-lite",
                 ok, f"{len(names)} names (expected {expect['npm_package_names']}); "
                 + ", ".join(f"{k} {len(v)}" for k, v in sorted(lics.items())))
        npm_comps = {c["name"]: c for c in by_section(inv, "cli-npm")}
        bad = []
        for n, lic in NPM_NOTABLE.items():
            c = npm_comps.get(n)
            if not c or c["spdx"] != lic or NPM_HOLDERS[n] not in text_of(inv, c):
                bad.append(n)
        scoped = all(any(n.startswith(p) for n in names) for p in ("@graphql-codegen/", "@graphql-tools/"))
        ch.claim(f"C6b/{arch}", "notable npm packages present with their license and holder",
                 not bad and scoped and "relay-compiler" not in names, f"mismatches {bad or 'none'}; scopes present={scoped}")
        nested = common.read_tsv(os.path.join(d, "go-package-licenses.tsv"))
        missing = [f"{r['module']}/{r['file']}" for r in nested
                   if r["module"] not in go_comps or r["file"] not in {lbl for lbl, _t in go_comps[r["module"]]["texts"]}]
        ch.claim(f"C8/{arch}", "license files in the directory of a compiled Go package (or its parents) are in the file",
                 not missing, f"{len(nested)} nested files ({', '.join(sorted({r['module'] + '/' + r['file'] for r in nested}))})"
                 + (f"; missing {missing}" if missing else ""))
        elf = common.read_json(os.path.join(d, "elf.json"))
        ch.claim(f"C7a/{arch}", "cli-ext is linked dynamically against glibc, libstdc++ and libgcc_s",
                 {"libstdc++.so.6", "libgcc_s.so.1", "libc.so.6"} <= set(elf["needed"]) and elf["glibcxx"] == "3.4.30",
                 f"NEEDED {elf['needed']}, GLIBCXX {elf['glibcxx']}, GLIBC {elf['glibc']}")
    pf = cur["cli"]["pkg_fetch"]
    lock = common.read_json(os.path.join(repo, "cli-ext", "package-lock.json"))["packages"][pf["lock_key"]]["version"]
    c = next((x for x in by_section(inv, "cli-node") if x["name"] == pf["name"]), None)
    ch.claim("P1", "pkg-fetch, which patches the Node.js sources of the runtime, is listed with an MIT text and its locked version",
             c and c["version"] == lock and "MIT" in common.classify(text_of(inv, c)) and pf["holder"] in text_of(inv, c),
             f"listed {c['version'] if c else 'no'}, lock file {lock}")
    restrictive = []
    for c in inv["components"]:
        if c["section"] in ("cli-go", "cli-npm", "cli-node"):
            if set(c["spdx"].replace(" OR ", " AND ").split(" AND ")) & RESTRICTIVE:
                restrictive.append(c["name"])
    ch.claim("C7b", "no GPL, LGPL, AGPL or MPL licensed code in the CLI", not restrictive,
             f"restrictive components: {restrictive or 'none'}")
    up = trees["upstream"]
    ours = trees["fork"]
    ch.claim("C4", "the cli and cli-ext directories are identical to upstream",
             up.get("cli") == ours.get("cli") and up.get("cli-ext") == ours.get("cli-ext") and up.get("cli"),
             f"cli {ours.get('cli', '?')[:8]} vs {up.get('cli', '?')[:8]}, cli-ext {ours.get('cli-ext', '?')[:8]} vs {up.get('cli-ext', '?')[:8]}")


def check_node(ch, arch, d, node, inv, cur, node_src):
    ncur = cur["node"]
    markers = common.read_json(os.path.join(d, "markers.json"))
    versions = node["versions"]
    comps = {c["name"]: c for c in by_section(inv, "cli-node")}
    _core, sections = common.node_license_sections(node_src.read("LICENSE"))
    groups = {
        "C5c": ["Node.js"], "C5d": ["V8", "array sort builtin of V8, derived from CPython"], "C5e": ["OpenSSL"],
        "C5f": ["ICU"],
        "C5g": ["libuv", "c-ares", "llhttp", "nghttp2", "brotli", "uvwasi", "undici", "Acorn", "amaro", "simdutf", "ada", "merve"],
        "C5h": ["fp16 (in V8)", "fast_float (in V8)"],
        "C5i": ["Punycode.js", "node-fs-extra", "on-exit-leak-free", "sonic-boom", "large_pages"],
        "C5j": ["zstd", "double-conversion (in V8)"], "C5k": ["rapidhash (in V8)"], "C5l": ["zlib"],
        "C5m": ["abseil-cpp (in V8)", "highway (in V8)", "simdjson", "swc", "caja"], "C5n": ["minimatch"],
        "C5o": ["node-heapdump", "rimraf"], "C5p": ["SQLite", "SipHash", "HdrHistogram"],
    }
    add = {a["name"]: a for a in ncur["additional"]}
    grouped = {n for names in groups.values() for n in names}
    uncovered = sorted((set(ncur["included"]) | set(add)) - grouped)
    if uncovered:
        ch.claim(f"C5x/{arch}", "every curated Node.js component is checked by a claim", False, f"not checked: {uncovered}")
    for cid, names in groups.items():
        problems = []
        for n in names:
            c = comps.get(n)
            if not c:
                problems.append(f"{n} not in the file")
                continue
            text = text_of(inv, c)
            if n in ncur["included"]:
                inc = ncur["included"][n]
                probe = inc["probe"]
                present = bool(versions.get(probe["versions"])) if "versions" in probe else markers.get(probe["marker"], 0) > 0
                found = common.classify(text)
                if inc["spdx"] not in found:
                    problems.append(f"{n}: text not recognized as {inc['spdx']} ({sorted(found)})")
                if "GPL" in found and "gpl_reason" not in inc:
                    problems.append(f"{n}: GPL text without a curated reason")
                if not present:
                    problems.append(f"{n}: not found in the runtime ({probe})")
            elif n in add:
                ev = add[n]["evidence"]
                if "node" in ev:
                    present = ev["contains"] in node_src.read(ev["node"])
                elif "versions" in ev:
                    present = bool(versions.get(ev["versions"]))
                else:
                    present = markers.get(ev["marker"], 0) > 0
                if not present:
                    problems.append(f"{n}: evidence {ev} not found")
                spdx = add[n]["spdx"]
                if add[n]["text"].get("same_as") is None and spdx not in ("LicenseRef-PublicDomain",):
                    if spdx not in common.classify(text):
                        problems.append(f"{n}: text not recognized as {spdx}")
            elif n == "Node.js":
                if c["spdx"] != "MIT" or "MIT" not in common.classify(text):
                    problems.append("Node.js core text is not MIT")
        ch.claim(f"{cid}/{arch}", ", ".join(names), not problems, "; ".join(problems) or "present, license as stated")
    problems = []
    for name, location, _body in sections:
        if name in ncur["excluded"]:
            chk = ncur["excluded"][name].get("check", {})
            if "marker_absent" in chk and markers.get(chk["marker_absent"], 0) != 0:
                problems.append(f"{name}: marker {chk['marker_absent']} found")
            if "config" in chk and node["config"].get(chk["config"]) != chk["equals"]:
                problems.append(f"{name}: config {chk['config']}={node['config'].get(chk['config'])}")
            if "versions_empty" in chk and versions.get(chk["versions_empty"]):
                problems.append(f"{name}: versions.{chk['versions_empty']}={versions[chk['versions_empty']]}")
            if name in comps:
                problems.append(f"{name}: listed as part of the runtime")
        elif name not in ncur["included"]:
            problems.append(f"{name}: section not classified")
    ch.claim(f"C5q/{arch}", "the Node.js LICENSE sections not named are not in the runtime", not problems,
             "; ".join(problems) or f"{len(ncur['excluded'])} excluded sections checked, every section classified")


def check_engine(ch, engine_dirs, inv, cur, repo):
    keys = []
    for d in engine_dirs:
        rows = common.read_tsv(os.path.join(d, "units.tsv"))
        keys.append(sorted((r["package"], r["version"], r["license"]) for r in rows))
    ch.claim("E1", "every engine build (distro and architecture) links the same packages with the same licenses",
             all(k == keys[0] for k in keys), f"{len(engine_dirs)} builds, {len(keys[0])} packages each")
    rows = common.read_tsv(os.path.join(engine_dirs[0], "units.tsv"))
    listed = {(c["name"], c["version"]) for c in inv["components"] if c["section"] in ("engine", "engine-excluded")}
    planned = {(r["package"], r["version"]) for r in rows}
    ch.claim("E2", "the file lists exactly the packages the build plan links into exe:graphql-engine",
             listed == planned and len(planned) == cur["expect"]["engine_packages"],
             f"{len(planned)} in the plan (expected {cur['expect']['engine_packages']}), "
             f"missing {sorted(planned - listed)[:5] or 'none'}, extra {sorted(listed - planned)[:5] or 'none'}")
    no_text = [c["name"] for c in by_section(inv, "engine") if not c["texts"]]
    ch.claim("E3", "every engine package comes with a license text", not no_text, f"without text: {no_text or 'none'}")
    restrictive = []
    for c in by_section(inv, "engine"):
        found = set()
        for _label, tid in c["texts"]:
            found |= common.classify(inv["texts"][tid])
        ids = set(c["spdx"].split(" AND "))
        if "GPL" in found or any("GPL" in i for i in ids):
            restrictive.append(c["name"])
    ch.claim("E4", "no GPL, LGPL or AGPL licensed package is linked into the engine", not restrictive,
             f"GPL found in: {restrictive or 'none'}")
    problems = []
    for comp in cur["engine"]["c_components"]:
        if "package" in comp:
            base = os.path.join(engine_dirs[0], "packages")
            pdir = next((p for p in os.listdir(base) if p.startswith(comp["package"] + "-")), None)
            evidence = common.read_text(os.path.join(base, pdir, comp["evidence"]["file"])) if pdir else ""
        else:
            evidence = common.read_text(os.path.join(repo, comp["evidence"]["file"]))
        flat = re.sub(r"[ \t]+", " ", evidence)
        for needle in comp["evidence"]["contains"]:
            if re.sub(r"[ \t]+", " ", needle) not in flat:
                problems.append(f"{comp['name']}: '{needle}' not in {comp['evidence']['file']}")
        c = next((x for x in by_section(inv, "engine-c") if x["name"] == comp["name"]), None)
        if not c or comp["spdx"] not in common.classify(text_of(inv, c)) or not c["holder"]:
            problems.append(f"{comp['name']}: not listed with a {comp['spdx']} text and holder")
    ch.claim("E5", "C libraries compiled in (mimalloc, libdeflate) listed with holder, license and evidence",
             not problems, "; ".join(problems) or "evidence found in the sources")
    hedis = [c for c in inv["components"] if c["name"] == "hedis"]
    ch.claim("E6", "packages of the repository that are not linked (hedis) are not listed", not hedis,
             f"hedis listed: {bool(hedis)}")


def check_libraries(ch, engine_dirs, cli_dirs, cur, text):
    """E7: the libraries the file names as loaded dynamically are exactly the NEEDED entries
    measured in every engine build and in cli-ext."""
    sonames = cur["system_libraries"]["sonames"]
    flat = re.sub(r"\s+", " ", text)
    m = re.search(r"the engine loads (.+?); cli-ext, inside the CLI, loads (.+?)\.", flat)
    named = {"engine": m.group(1).split(", ") if m else None, "cli-ext": m.group(2).split(", ") if m else None}
    problems = []
    measured = {}
    for key, dirs in (("engine", engine_dirs), ("cli-ext", cli_dirs)):
        for d in dirs:
            needed = common.read_json(os.path.join(d, "elf.json"))["needed"]
            unknown = sorted(set(needed) - set(sonames))
            if unknown:
                problems.append(f"{d}: NEEDED without a name {unknown}")
                continue
            names = sorted({sonames[n] for n in needed}, key=lambda n: (n != "glibc", n.lower()))
            measured.setdefault(key, names)
            if names != named[key]:
                problems.append(f"{key} {os.path.basename(d.rstrip('/'))}: measured {names}, file names {named[key]}")
    ch.claim("E7", "the libraries named as loaded dynamically are the NEEDED entries of every engine build and cli-ext",
             m and not problems, "; ".join(problems) or f"engine {measured.get('engine')}; cli-ext {measured.get('cli-ext')}")


# Notices of third-party code: license headers, provenance comments and copyright lines.
MARKER = re.compile(r"Original license|Portions (taken )?from|Vendored from|Taken from|based on (the )?code from"
                    r"|copied from|license for \S+ follows|copyright", re.IGNORECASE)
PROVENANCE = re.compile(r"Original license|Portions|Vendored|Taken from|based on|copied from|license for", re.IGNORECASE)
SOURCE_EXT = (".hs", ".hsc", ".lhs", ".hs-boot")


DERIVED = re.compile(r"Taken from|based on (the )?code from|copied from", re.IGNORECASE)
PACKAGE_REF = re.compile(r"\bpackage\b|hackage\.haskell\.org|github\.com|\b[A-Za-z][\w-]*-\d+(\.\d+)+\b")


def is_notice(line, plan_names=frozenset()):
    """A line that marks third-party code. Copyright lines naming only Hasura are Hasura's own;
    a 'taken from' or 'copied from' comment counts only when it names a package: the word
    package, a Hackage or GitHub address, a name-version, or a hyphenated package name of the
    build plan."""
    if not MARKER.search(line):
        return False
    if not PROVENANCE.search(line) and "hasura" in line.lower():
        return False
    if DERIVED.search(line) and not re.search(r"Original license|Portions|Vendored|license for", line, re.IGNORECASE):
        words = set(re.findall(r"[A-Za-z][\w]*(?:-[A-Za-z0-9]+)+", line))
        return bool(PACKAGE_REF.search(line) or words & plan_names)
    return True


def linked_components(plan):
    """{package: {component names}} of the units in the closure of exe:graphql-engine."""
    units = {u["id"]: u for u in plan["install-plan"]}
    root = next(u["id"] for u in units.values()
                if (u.get("pkg-name"), u.get("component-name")) == ("graphql-engine", "exe:graphql-engine"))
    seen, todo, out = set(), [root], {}
    while todo:
        uid = todo.pop()
        if uid in seen:
            continue
        seen.add(uid)
        u = units[uid]
        comps = [u["component-name"]] if "component-name" in u else [
            c for c in u.get("components", {}) if re.match(r"^lib(:.*)?$", c)]
        out.setdefault(u.get("pkg-name"), set()).update(comps)
        deps = list(u.get("depends", []))
        for c in comps:
            deps += u.get("components", {}).get(c, {}).get("depends", [])
        todo += [d for d in deps if d not in seen]
    return out


def cabal_stanzas(text):
    """[(kind, name, {field: [values]})] of a .cabal file; continuation lines join their field."""
    stanzas, cur, field = [], None, None
    for raw in text.splitlines():
        line = raw.split("--", 1)[0].rstrip() if raw.lstrip().startswith("--") else raw.rstrip()
        if not line.strip():
            continue
        if not line[0].isspace():
            head = line.split()
            cur = (head[0].lower(), head[1] if len(head) > 1 else "", {})
            stanzas.append(cur)
            field = None
            continue
        if cur is None:
            continue
        m = re.match(r"\s*([A-Za-z][A-Za-z0-9-]*)\s*:(.*)$", line)
        if m and (field is None or len(line) - len(line.lstrip()) <= field[1]):
            field = (m.group(1).lower(), len(line) - len(line.lstrip()))
            cur[2].setdefault(field[0], []).extend(re.split(r"[,\s]+", m.group(2).strip()))
        elif field:
            cur[2].setdefault(field[0], []).extend(re.split(r"[,\s]+", line.strip()))
    for _k, _n, fields in stanzas:
        for k in fields:
            fields[k] = [v for v in fields[k] if v]
    return stanzas


def compiled_sources(repo, rel, name, components):
    """Source files of the components of a repository package that the plan links into the
    engine (its main library, the named sublibraries the plan lists, executable
    graphql-engine for graphql-engine), with the common stanzas they import: the modules
    they list, found under their hs-source-dirs (the package directory when none), plus
    their c-sources and main-is."""
    pkg_dir = os.path.join(repo, rel)
    stanzas = cabal_stanzas(common.read_text(os.path.join(pkg_dir, f"{name}.cabal")))
    commons = {n: f for k, n, f in stanzas if k == "common"}
    wanted = []
    for kind, sname, fields in stanzas:
        comp = {"library": "lib" if not sname else f"lib:{sname}", "executable": f"exe:{sname}"}.get(kind)
        if comp and comp in components:
            wanted.append(fields)
    files = set()
    for fields in wanted:
        merged, stack = {}, [fields]
        while stack:
            f = stack.pop()
            for k, v in f.items():
                merged.setdefault(k, []).extend(v)
            stack += [commons[i] for i in f.get("import", []) if i in commons]
        dirs = merged.get("hs-source-dirs") or ["."]
        for mod in merged.get("exposed-modules", []) + merged.get("other-modules", []):
            for d in dirs:
                for ext in SOURCE_EXT:
                    path = os.path.normpath(os.path.join(pkg_dir, d, mod.replace(".", "/") + ext))
                    if os.path.isfile(path):
                        files.add(path)
        for main in merged.get("main-is", []):
            for d in dirs:
                path = os.path.normpath(os.path.join(pkg_dir, d, main))
                if os.path.isfile(path):
                    files.add(path)
        files.update(os.path.normpath(os.path.join(pkg_dir, c)) for c in merged.get("c-sources", []))
    return files


def check_vendored(ch, engine_dirs, inv, cur, repo):
    vend = cur["engine"]["vendored"]
    comps = {c["name"]: c for c in by_section(inv, "engine-vendored")}
    problems = []
    for v in vend:
        for ev in v["evidence"]:
            if ev["contains"] not in common.read_text(os.path.join(repo, ev["file"])):
                problems.append(f"{v['name']}: '{ev['contains']}' not in {ev['file']}")
        if "covered" in v:
            continue
        c = comps.get(v["name"])
        if not c:
            problems.append(f"{v['name']}: not in the file")
        elif v["spdx"] not in common.classify(text_of(inv, c)) or v["holder"] not in text_of(inv, c):
            problems.append(f"{v['name']}: text not {v['spdx']} with holder {v['holder']}")
    ch.claim("E8", "third-party code vendored in repository packages is listed with holder, license and evidence",
             not problems, "; ".join(problems) or f"{len(comps)} listed, {len(vend) - len(comps)} covered by a listed license")
    covered = {os.path.normpath(os.path.join(repo, f))
               for v in vend + cur["engine"]["c_components"] for f in v.get("files", [])}
    rows = [r for r in common.read_tsv(os.path.join(engine_dirs[0], "units.tsv")) if r["source"] == "local"]
    plan = common.read_json(os.path.join(engine_dirs[0], "plan.json"))
    linked = linked_components(plan)
    plan_names = frozenset(u["pkg-name"] for u in plan["install-plan"] if "-" in u.get("pkg-name", ""))
    flagged, empty, counts = [], [], {}
    for r in rows:
        m = re.search(r"this repository \(([^)]*)\)", r["notes"])
        paths = sorted(compiled_sources(repo, m.group(1) if m else "server", r["package"], linked.get(r["package"], set())))
        counts[r["package"]] = len(paths)
        if not paths:
            empty.append(r["package"])
        for path in paths:
            for line in common.read_text(path).splitlines():
                if is_notice(line, plan_names):
                    if path not in covered:
                        flagged.append(f"{os.path.relpath(path, repo)}: {line.strip()[:70]}")
                    break
    detail = "; ".join(flagged + [f"{p}: no source file found" for p in empty])
    ch.claim("E9", "the sources of the linked components of the repository packages carry no third-party notice "
             "without a curated entry", not flagged and not empty,
             detail or f"{sum(counts.values())} source files of {len(rows)} packages scanned ("
             + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + ")")


CLI_MARKER = re.compile(r"borrowed from|adapted from|copied from|taken from|courtesy:|Original license|Vendored from"
                        r"|Portions from|copyright", re.IGNORECASE)
CLI_DERIVED = re.compile(r"adapted from|copied from|taken from", re.IGNORECASE)
CLI_SOURCE_REF = re.compile(r"github\.com|gitlab\.com|golang\.org|\bpackage\b|codebase")


CLI_FROM_HOST = re.compile(r"^\s*//\s*from:?\s+https?://(gist\.github\.com|github\.com|gitlab\.com|bitbucket\.org"
                           r"|codeberg\.org|sr\.ht)/", re.IGNORECASE)


def cli_notice(lines, i):
    """Whether line i of a Go file marks third-party code: 'borrowed from', 'courtesy:', a license
    header phrase, or a copyright line not naming Hasura; 'adapted', 'copied' or 'taken from' only
    when that line or the next names a code source (a repository address, a package, a codebase)."""
    line = lines[i]
    if CLI_FROM_HOST.search(line):  # "// from <address of a code host>": code copied from there
        return True
    if not CLI_MARKER.search(line):
        return False
    if CLI_DERIVED.search(line) and not re.search(r"borrowed from|courtesy:|copyright", line, re.IGNORECASE):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        return bool(CLI_SOURCE_REF.search(line) or CLI_SOURCE_REF.search(nxt))
    if re.search(r"copyright", line, re.IGNORECASE) and "hasura" in line.lower() \
            and not re.search(r"borrowed from|courtesy:|adapted from|copied from|taken from", line, re.IGNORECASE):
        return False
    return True


def check_cli_vendored(ch, cli_dirs, inv, cur, repo):
    """C9: the curated third-party code of the CLI's own sources is listed with holder, license and
    evidence. C10: the compiled, non-test Go files of the CLI's own module carry no third-party
    notice without a curated entry."""
    vend = cur["cli"]["vendored"]
    comps = {c["name"]: c for c in by_section(inv, "cli-vendored")}
    problems = []
    for v in vend:
        for ev in v["evidence"]:
            if ev["contains"] not in common.read_text(os.path.join(repo, ev["file"])):
                problems.append(f"{v['name']}: '{ev['contains']}' not in {ev['file']}")
        if "covered" in v:
            continue
        c = comps.get(v["name"])
        if not c:
            problems.append(f"{v['name']}: not in the file")
        elif v["spdx"] not in common.classify(text_of(inv, c)) or v["holder"].split(" (")[0] not in text_of(inv, c):
            problems.append(f"{v['name']}: text not {v['spdx']} with holder {v['holder']}")
    ch.claim("C9", "third-party code in the CLI's own sources is listed with holder, license and evidence",
             not problems, "; ".join(problems) or f"{len(comps)} listed, {len(vend) - len(comps)} covered by a listed module")
    covered = {os.path.normpath(os.path.join(repo, f)) for v in vend for f in v["files"]}
    for d in cli_dirs:
        arch = common.read_json(os.path.join(d, "cli.json"))["arch"]
        main = re.search(r"^\s*mod\s+(\S+)", common.read_text(os.path.join(d, "go-version-m.txt")), re.MULTILINE).group(1)
        rows = [r for r in common.read_tsv(os.path.join(d, "go-list.tsv")) if r["module"] == main and r["file"] != "-"]
        flagged, packages = [], set()
        for r in rows:
            rel = r["package"][len(main):].lstrip("/")
            packages.add(rel)
            path = os.path.normpath(os.path.join(repo, "cli", rel, r["file"]))
            lines = common.read_text(path).splitlines()
            for i in range(len(lines)):
                if cli_notice(lines, i):
                    if path not in covered:
                        flagged.append(f"{os.path.relpath(path, repo)}:{i + 1}: {lines[i].strip()[:70]}")
                    break
        ch.claim(f"C10/{arch}", "the compiled Go files of the CLI's own module carry no third-party notice without a "
                 "curated entry", rows and not flagged,
                 "; ".join(flagged) or f"{len(rows)} files of {len(packages)} packages scanned")


def check_mpl(ch, inv, text):
    bad = []
    mpl = [c for c in inv["components"] if "MPL" in c["spdx"]]
    for c in mpl:
        url = c["source"]
        if not url or (c["version"] and c["version"] not in url):
            bad.append(c["name"])
        block = f"{c['name']} {c['version']}".strip()
        if f"Source code: {url}" not in text or block not in text:
            bad.append(c["name"] + " (not in the file)")
    ch.claim("M1", "every MPL-2.0 component names its version and where its source code is",
             not bad, f"MPL components: {[c['name'] + ' ' + c['version'] for c in mpl] or 'none'}; problems: {bad or 'none'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--engine", action="append", required=True)
    ap.add_argument("--cli", action="append", required=True)
    ap.add_argument("--node-src", required=True)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--trees", required=True, help="JSON {fork: {cli, cli-ext}, upstream: {cli, cli-ext}} tree ids")
    ap.add_argument("--text", required=True)
    ap.add_argument("--inventory", required=True)
    args = ap.parse_args()
    cur = common.curated()
    inv = common.read_json(args.inventory)
    text = common.read_text(args.text)
    node_src = common.NodeSource(args.node_src, cur["node"]["source_sha256"])
    ch = Checks()
    ch.claim("F1", "the file names the release tag and commit", inv["tag"] in text and inv["commit"] in text,
             f"{inv['tag']} {inv['commit'][:10]}")
    check_cli(ch, sorted(args.cli), inv, cur, node_src, common.read_json(args.trees), args.repo)
    check_engine(ch, sorted(args.engine), inv, cur, args.repo)
    check_libraries(ch, sorted(args.engine), sorted(args.cli), cur, text)
    check_vendored(ch, sorted(args.engine), inv, cur, args.repo)
    check_cli_vendored(ch, sorted(args.cli), inv, cur, args.repo)
    check_mpl(ch, inv, text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### hasura-licenses.txt\n\n" + ch.summary())
    failed = ch.failed()
    print(f"{len(ch.rows) - len(failed)}/{len(ch.rows)} checks pass")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
