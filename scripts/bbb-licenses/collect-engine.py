#!/usr/bin/env python3
"""Collect the license inputs of the graphql-engine executable from a cabal build plan.

Reads dist-newstyle/cache/plan.json, follows the library dependencies of the
exe:graphql-engine component (build tools in exe-depends are not linked and are
listed apart), and copies into the output directory, for every package in that
closure, its .cabal file and the files named by its license-file(s) field.

Where each package comes from, as plan.json says:
  repo-tar     Hackage: the .cabal revision the plan used (pkg-cabal-sha256) from
               the index, the license files from the source tarball cabal downloaded
  source-repo  a source-repository-package of cabal.project: cabal's checkout
               under dist-newstyle/src
  local        a package of this repository
  pre-existing a library shipped with GHC: the license field from ghc-pkg, the
               license files from the package's Hackage tarball or, for the
               libraries GHC does not publish on Hackage, from GHC's source tarball

A package whose .cabal names no license file gets the license-looking files at the
root of its source (LICENSE, LICENCE, COPYING, COPYRIGHT) recorded as undeclared.
NOTICE files at the root are always collected. License-looking files below the root
of a Hackage or source-repository package (the license of a C library it bundles,
for example) are collected as nested; tests and benchmarks are skipped.

Output: units.tsv (one line per package), summary.txt, plan.json, exe-depends.txt,
packages/<name>-<version>/ with the collected files and, with --exe, elf.json: the
NEEDED entries (readelf -d) of the built engine executable, the libraries it loads
dynamically from the system. The exit status is 0 even
when a package has no license or no license text: this script measures; the
generator decides.

Python standard library only.
"""

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request

ROOT_COMPONENT = ("graphql-engine", "exe:graphql-engine")
LINKED_COMPONENT = re.compile(r"^lib(:.*)?$")
FIELD = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)\s*:(.*)$")
LICENSE_NAME = re.compile(r"^(LICEN[CS]E|COPYING|COPYRIGHT)([._-].*)?$", re.IGNORECASE)
NOTICE_NAME = re.compile(r"^NOTICE([._-].*)?$", re.IGNORECASE)
GHC_SRC_URL = "https://downloads.haskell.org/~ghc/{v}/ghc-{v}-src.tar.xz"


def parse_cabal(text):
    """Top-level fields of a .cabal file, lower-case names, continuation lines joined."""
    fields = {}
    current = None
    for raw in text.splitlines():
        line = raw.split("--", 1)[0] if raw.lstrip().startswith("--") else raw
        if not line.strip():
            continue
        if not line[0].isspace():
            match = FIELD.match(line)
            if match:
                current = match.group(1).lower()
                fields[current] = match.group(2).strip()
            else:
                current = None  # a section header (library, executable, flag ...)
        elif current is not None and current in fields:
            fields[current] = (fields[current] + " " + line.strip()).strip()
    return fields


def license_files(fields):
    names = []
    for key in ("license-file", "license-files"):
        for item in re.split(r"[,\s]+", fields.get(key, "")):
            item = item.strip().strip('"')
            if item and item not in names:
                names.append(item)
    return names


def closure(plan):
    units = {u["id"]: u for u in plan["install-plan"]}

    def linked_depends(unit):
        deps = list(unit.get("depends", []))
        for name, comp in unit.get("components", {}).items():
            if LINKED_COMPONENT.match(name):
                deps += comp.get("depends", [])
        return deps

    def tool_depends(unit):
        deps = list(unit.get("exe-depends", []))
        for name, comp in unit.get("components", {}).items():
            if LINKED_COMPONENT.match(name):
                deps += comp.get("exe-depends", [])
        return deps

    roots = [u for u in units.values()
             if (u.get("pkg-name"), u.get("component-name")) == ROOT_COMPONENT]
    if len(roots) != 1:
        sys.exit(f"expected one {ROOT_COMPONENT} unit in plan.json, found {len(roots)}")
    seen, todo, tools = set(), [roots[0]["id"]], set()
    while todo:
        uid = todo.pop()
        if uid in seen:
            continue
        seen.add(uid)
        unit = units[uid]
        todo += [d for d in linked_depends(unit) if d not in seen]
        tools.update(tool_depends(unit))
    seen.discard(roots[0]["id"])
    return [units[i] for i in sorted(seen)], roots[0], sorted(tools), units


class Hackage:
    def __init__(self, cache_dirs):
        self.root = None
        for d in cache_dirs:
            candidate = os.path.join(os.path.expanduser(d), "hackage.haskell.org")
            if os.path.isdir(candidate):
                self.root = candidate
                break
        self.revisions = {}
        index = self.root and os.path.join(self.root, "01-index.tar")
        if index and os.path.exists(index):
            with tarfile.open(index) as tar:
                for member in tar:
                    if member.isfile() and member.name.endswith(".cabal"):
                        data = tar.extractfile(member).read()
                        self.revisions.setdefault(member.name, []).append(data)

    def cabal_revision(self, name, version, sha256):
        """The revision whose sha256 is the one the plan used, else the latest."""
        revs = self.revisions.get(f"{name}/{version}/{name}.cabal", [])
        for data in revs:
            if hashlib.sha256(data).hexdigest() == sha256:
                return data, "index (pkg-cabal-sha256 match)"
        if revs:
            return revs[-1], "index (latest revision, no sha256 match)"
        return None, "not in index"

    def tarball(self, name, version, allow_download):
        local = self.root and os.path.join(self.root, name, version, f"{name}-{version}.tar.gz")
        if local and os.path.exists(local):
            with open(local, "rb") as f:
                return f.read(), "cabal download cache"
        if not allow_download:
            return None, "no tarball in the cabal cache"
        url = f"https://hackage.haskell.org/package/{name}-{version}/{name}-{version}.tar.gz"
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return resp.read(), f"downloaded from {url}"
        except Exception as exc:  # noqa: BLE001 - recorded as a gap
            return None, f"download failed: {exc}"


SKIP_DIRS = re.compile(r"(^|/)(tests?|testsuite|bench(mark)?s?|examples?|docs?)/", re.IGNORECASE)


def pick(names, wanted, nested=False):
    """The declared license files plus root NOTICE files; root license-looking files
    when nothing is declared; with nested, license-looking files below the root.
    Returns {name: 'declared' | 'undeclared' | 'notice' | 'nested'}."""
    chosen = {rel: "declared" for rel in wanted if rel in names}
    root = [n for n in names if "/" not in n]
    for n in root:
        if NOTICE_NAME.match(n) and n not in chosen:
            chosen[n] = "notice"
    if not wanted:
        for n in root:
            if LICENSE_NAME.match(n) and n not in chosen:
                chosen[n] = "undeclared"
    if nested:
        for n in names:
            if ("/" in n and n not in chosen and not SKIP_DIRS.search(n)
                    and (LICENSE_NAME.match(os.path.basename(n)) or NOTICE_NAME.match(os.path.basename(n)))):
                chosen[n] = "nested"
    return chosen


def files_from_tarball(data, name, version, wanted):
    prefix = f"{name}-{version}/"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        members = {m.name[len(prefix):]: m for m in tar.getmembers()
                   if m.isfile() and m.name.startswith(prefix)}
        cabal = members.get(f"{name}.cabal")
        cabal_text = tar.extractfile(cabal).read() if cabal else None
        found = {rel: (tar.extractfile(members[rel]).read(), kind)
                 for rel, kind in pick(members, wanted, nested=True).items()}
    return cabal_text, found


def files_from_dir(base, wanted, nested=False):
    names = []
    for dirpath, _dirs, files in os.walk(base):
        for f in files:
            names.append(os.path.relpath(os.path.join(dirpath, f), base))
    found = {}
    for rel, kind in pick(set(names), wanted, nested).items():
        with open(os.path.join(base, rel), "rb") as f:
            found[rel] = (f.read(), kind)
    return found


class GhcSource:
    """GHC's source tarball, read once, for the libraries GHC does not publish on Hackage."""

    def __init__(self, version, allow_download):
        self.version, self.allow, self.dirs, self.note = version, allow_download, None, ""

    def load(self):
        if self.dirs is not None:
            return
        self.dirs = {}
        if not self.allow:
            self.note = "GHC source not fetched (--no-download)"
            return
        url = GHC_SRC_URL.format(v=self.version)
        try:
            with urllib.request.urlopen(url, timeout=300) as resp:
                data = resp.read()
        except Exception as exc:  # noqa: BLE001 - recorded as a gap
            self.note = f"GHC source download failed: {exc}"
            return
        self.note = f"GHC source {url} sha256 {hashlib.sha256(data).hexdigest()}"
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as tar:
            files = {m.name: m for m in tar.getmembers() if m.isfile()}
            for path, member in files.items():
                self.dirs.setdefault(os.path.dirname(path), {})[os.path.basename(path)] = \
                    tar.extractfile(member).read()
        self.root = os.path.commonpath(list(self.dirs))

    def package(self, name):
        """(.cabal text, {name: (bytes, kind)}, where) of the GHC directory holding <name>.cabal(.in)."""
        self.load()
        for d, files in self.dirs.items():
            cabal = files.get(f"{name}.cabal") or files.get(f"{name}.cabal.in")
            if cabal is None:
                continue
            fields = parse_cabal(cabal.decode("utf-8", "replace"))
            found = {rel: (files[rel], kind) for rel, kind in pick(set(files), license_files(fields)).items()}
            if not found:  # e.g. rts: the license of GHC itself, at the root of the tree
                found = {f"(GHC) {n}": (data, "ghc-root") for n, data in self.dirs.get(self.root, {}).items()
                         if LICENSE_NAME.match(n)}
            return cabal, found, os.path.relpath(d, self.root)
        return None, {}, None


def ghc_pkg_field(ghc_pkg, unit_id, field):
    for selector in (["--ipid", unit_id], [unit_id]):
        try:
            out = subprocess.run([ghc_pkg, "field", *selector, field, "--simple-output"],
                                 capture_output=True, text=True, check=True).stdout
            if out.strip():
                return out.strip()
        except (OSError, subprocess.CalledProcessError):
            continue
    return ""


def find_source_repo_dir(src_root, name, version):
    for dirpath, _dirs, files in os.walk(src_root):
        if f"{name}.cabal" in files:
            with open(os.path.join(dirpath, f"{name}.cabal"), encoding="utf-8", errors="replace") as f:
                if parse_cabal(f.read()).get("version") == version:
                    return dirpath
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--plan", default="dist-newstyle/cache/plan.json")
    ap.add_argument("--src-root", default="dist-newstyle/src")
    ap.add_argument("--cabal-cache", action="append",
                    default=["~/.cache/cabal/packages", "~/.cabal/packages"])
    ap.add_argument("--ghc-pkg", default="ghc-pkg")
    ap.add_argument("--no-download", action="store_true",
                    help="do not fetch Hackage or GHC source tarballs for GHC's own libraries")
    ap.add_argument("--exe", help="the built engine executable, for its NEEDED entries")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    with open(args.plan, encoding="utf-8") as f:
        plan = json.load(f)
    deps, root, tools, units = closure(plan)
    hackage = Hackage(args.cabal_cache)
    ghc_version = str(plan.get("compiler-id", "")).replace("ghc-", "")
    ghc_src = GhcSource(ghc_version, allow_download=not args.no_download)

    out = args.out
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "packages"))
    shutil.copy(args.plan, os.path.join(out, "plan.json"))
    if args.exe:
        dyn = subprocess.run(["readelf", "-d", args.exe], check=True, capture_output=True, text=True).stdout
        with open(os.path.join(out, "elf.json"), "w", encoding="utf-8") as f:
            json.dump({"needed": re.findall(r"\(NEEDED\).*\[(.+?)\]", dyn)}, f, indent=1)

    packages = {}
    for unit in deps:
        packages.setdefault((unit["pkg-name"], unit["pkg-version"]), []).append(unit)

    rows = []
    for (name, version), group in sorted(packages.items()):
        unit = group[0]
        src = unit.get("pkg-src", {}).get("type", unit["type"])
        dest = os.path.join(out, "packages", f"{name}-{version}")
        os.makedirs(dest)
        notes, cabal_text, texts, license_field = [], None, {}, ""

        if src == "repo-tar":
            cabal_text, how = hackage.cabal_revision(name, version, unit.get("pkg-cabal-sha256"))
            notes.append(f"cabal: {how}")
            fields = parse_cabal(cabal_text.decode("utf-8", "replace")) if cabal_text else {}
            data, how = hackage.tarball(name, version, allow_download=False)
            notes.append(f"texts: {how}")
            if data:
                _, texts = files_from_tarball(data, name, version, license_files(fields))
        elif src in ("local", "source-repo"):
            base = (unit["pkg-src"]["path"] if src == "local"
                    else find_source_repo_dir(args.src_root, name, version))
            if base and os.path.isfile(os.path.join(base, f"{name}.cabal")):
                with open(os.path.join(base, f"{name}.cabal"), "rb") as f:
                    cabal_text = f.read()
                fields = parse_cabal(cabal_text.decode("utf-8", "replace"))
                texts = files_from_dir(base, license_files(fields), nested=(src == "source-repo"))
                if src == "local":
                    notes.append(f"cabal: this repository ({os.path.relpath(base)})")
                else:
                    repo = unit["pkg-src"].get("source-repo", {})
                    notes.append(f"cabal: checkout of {repo.get('location')} {repo.get('tag')}")
            else:
                fields = {}
                notes.append("cabal: not found")
        else:  # pre-existing: shipped with GHC
            license_field = ghc_pkg_field(args.ghc_pkg, unit["id"], "license")
            notes.append("license field: ghc-pkg")
            data, how = hackage.tarball(name, version, allow_download=not args.no_download)
            if data:
                cabal_text, _ = files_from_tarball(data, name, version, [])
                fields = parse_cabal(cabal_text.decode("utf-8", "replace")) if cabal_text else {}
                _, texts = files_from_tarball(data, name, version, license_files(fields))
                notes.append(f"texts: Hackage, {how}")
            else:
                cabal_text, texts, where = ghc_src.package(name)
                fields = parse_cabal(cabal_text.decode("utf-8", "replace")) if cabal_text else {}
                notes.append(f"texts: GHC source {where}" if where else f"texts: not found ({how}; {ghc_src.note})")

        if cabal_text:
            with open(os.path.join(dest, f"{name}.cabal"), "wb") as f:
                f.write(cabal_text)
        license_field = license_field or fields.get("license", "")
        wanted = license_files(fields)
        for rel, (data, kind) in texts.items():
            target = os.path.join(dest, "license-files", rel.replace("(GHC) ", "ghc-root-"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(data)
        kinds = {kind for _d, kind in texts.values() if kind not in ("notice", "nested")}
        missing = [rel for rel in wanted if rel not in texts]
        rows.append({
            "package": name, "version": version, "source": src,
            "license": license_field or "-",
            "license_files": ",".join(wanted) or "-",
            "texts": ",".join(f"{rel}[{kind}]" for rel, (_d, kind) in sorted(texts.items())) or "-",
            "has_text": "yes" if kinds else "no",
            "texts_missing": ",".join(missing) or "-",
            "units": len(group), "notes": "; ".join(notes),
        })

    cols = ["package", "version", "source", "license", "license_files", "texts",
            "has_text", "texts_missing", "units", "notes"]
    with open(os.path.join(out, "units.tsv"), "w", encoding="utf-8") as f:
        f.write("\t".join(cols) + "\n")
        for r in rows:
            f.write("\t".join(str(r[c]) for c in cols) + "\n")
    with open(os.path.join(out, "exe-depends.txt"), "w", encoding="utf-8") as f:
        for uid in tools:
            u = units.get(uid, {})
            f.write(f"{u.get('pkg-name', uid)}\t{u.get('pkg-version', '')}\t{uid}\n")

    def names(rs, fmt="{package}"):
        return " ".join(fmt.format(**r) for r in rs)

    no_license = [r for r in rows if r["license"] in ("-", "")]
    no_text = [r for r in rows if r["has_text"] == "no"]
    undeclared = [r for r in rows if "[undeclared]" in r["texts"]]
    partial = [r for r in rows if r["texts_missing"] != "-"]
    by_license, by_source = {}, {}
    for r in rows:
        by_license.setdefault(r["license"], []).append(r["package"])
        by_source[r["source"]] = by_source.get(r["source"], 0) + 1
    lines = [
        f"compiler: {plan.get('compiler-id')} os: {plan.get('os')} arch: {plan.get('arch')}",
        f"root unit: {root['id']}",
        f"packages linked into exe:graphql-engine: {len(rows)} ({len(deps)} units)",
        "by source: " + ", ".join(f"{k} {v}" for k, v in sorted(by_source.items())),
        f"build tools (exe-depends, not linked): {len(tools)}",
        f"without a license field: {len(no_license)} {names(no_license, '{package}({source})')}",
        f"without any license text: {len(no_text)} {names(no_text, '{package}({license})')}",
        f"license text found but not declared in the .cabal: {len(undeclared)} {names(undeclared, '{package}({license})')}",
        f"declared license file missing: {len(partial)} {names(partial, '{package}[{texts_missing}]')}",
        f"GHC source: {ghc_src.note or 'not needed'}",
        "by license field:",
    ]
    for lic, pkgs in sorted(by_license.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        lines.append(f"  {len(pkgs):4d}  {lic}: {' '.join(sorted(pkgs))}")
    summary = "\n".join(lines) + "\n"
    with open(os.path.join(out, "summary.txt"), "w", encoding="utf-8") as f:
        f.write(summary)
    sys.stdout.write(summary)


if __name__ == "__main__":
    main()
