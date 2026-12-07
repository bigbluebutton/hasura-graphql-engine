#!/usr/bin/env python3
"""Collect the license inputs of a built Hasura CLI and of the cli-ext it embeds.

Run from the repository root of the cli job, after the CLI is built. Writes into
--out:

  go-version-m.txt     `go version -m` of the CLI: Go version, build settings and the
                       modules linked into it
  go-modules.tsv       per linked module: version, the h1 sum of the build information,
                       the h1 sum `go mod download` reports, and the files collected
  go/<module>@<ver>/   the license-looking and NOTICE files at the root of the module and,
                       keeping their relative path, those in the directory of each
                       compiled package of the module and in its parents up to the root
  go-package-licenses.tsv  those nested files, with the compiled packages they apply to
  go-list.tsv          per compiled Go package: module, package, and for the modules listed
                       in curated.json (go_compiled_files) and the CLI's own module, each
                       compiled file with its SPDX line
  go-LICENSE           the license of the Go standard library and runtime (GOROOT)
  npm-packages.tsv     the npm packages in the pkg snapshot of cli-ext, with
                       name, version, license field and author from their package.json
  npm/<dir>/           the license-looking files of each of those packages
  node.json            process.version, process.versions and process.config of the
                       Node.js runtime embedded in cli-ext
  elf.json             NEEDED libraries and the highest GLIBC/GLIBCXX versions of cli-ext
  markers.json         how often each byte marker of curated.json occurs in cli-ext
  cli.json             sha256 of both executables and whether cli-ext is embedded
  extra/               the files curated.json names for the CLI (cli-ext, pkg)

Python standard library, go, readelf and the cli-ext executable itself.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

LICENSE_NAME = re.compile(r"^(LICEN[CS]E|COPYING|COPYRIGHT|NOTICE|UNLICENSE)([._-].*)?$", re.IGNORECASE)
SPDX = re.compile(rb"SPDX-License-Identifier:\s*([^\r\n*]+)")
NODE_INFO = (
    "const v=process.config.variables;"
    "console.log(JSON.stringify({version:process.version,arch:process.arch,"
    "versions:process.versions,config:v}))"
)


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw).stdout


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_license_files(src_dir, dest_dir):
    copied = []
    for name in sorted(os.listdir(src_dir)):
        path = os.path.join(src_dir, name)
        if os.path.isfile(path) and LICENSE_NAME.match(name):
            os.makedirs(dest_dir, exist_ok=True)
            shutil.copyfile(path, os.path.join(dest_dir, name))
            copied.append(name)
    return copied


def parse_buildinfo(text):
    mods = []
    for line in text.splitlines():
        parts = line.strip().split("\t")
        if parts[0] == "dep" and len(parts) >= 3:
            mods.append({"path": parts[1], "version": parts[2],
                         "sum": parts[3] if len(parts) > 3 else ""})
        elif parts[0] == "=>":
            sys.exit(f"replaced module in the build information: {line.strip()}")
    return mods


def compiled_packages(args):
    """go list -deps of ./cmd/hasura for the target: (module, package, dir, go files, module dir)."""
    env = dict(os.environ, GOOS="linux", GOARCH=args.arch, CGO_ENABLED="0")
    listing = run(["go", "list", "-deps", "-f",
                   "{{if .Module}}{{.Module.Path}}{{else}}std{{end}}\t{{.ImportPath}}\t{{.Dir}}\t"
                   "{{join .GoFiles \",\"}}\t{{if .Module}}{{.Module.Dir}}{{end}}",
                   "./cmd/hasura"], cwd=args.go_dir, env=env)
    return [line.split("\t") for line in listing.splitlines()]


def nested_license_files(pkg_dir, mod_dir):
    """License-looking files of a package directory and of each parent up to (not including)
    the module root, as paths relative to the module root."""
    found = []
    d = os.path.abspath(pkg_dir)
    root = os.path.abspath(mod_dir)
    while d != root and d.startswith(root + os.sep):
        for name in sorted(os.listdir(d)):
            if os.path.isfile(os.path.join(d, name)) and LICENSE_NAME.match(name):
                found.append(os.path.relpath(os.path.join(d, name), root))
        d = os.path.dirname(d)
    return found


def collect_go(args, curated, out):
    info = run(["go", "version", "-m", args.cli])
    with open(os.path.join(out, "go-version-m.txt"), "w") as f:
        f.write(info)
    packages = compiled_packages(args)
    nested = {}  # module -> {relative path: [packages]}
    for module, package, directory, _files, mod_dir in packages:
        if module == "std" or not mod_dir:
            continue
        for rel in nested_license_files(directory, mod_dir):
            nested.setdefault(module, {}).setdefault(rel, []).append(package)

    env = dict(os.environ, GOFLAGS="-mod=mod")
    rows = []
    for mod in parse_buildinfo(info):
        mv = f"{mod['path']}@{mod['version']}"
        meta = json.loads(run(["go", "mod", "download", "-json", mv], cwd=args.go_dir, env=env))
        files = copy_license_files(meta["Dir"], os.path.join(out, "go", mv))
        for rel in sorted(nested.get(mod["path"], {})):
            dest = os.path.join(out, "go", mv, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copyfile(os.path.join(meta["Dir"], rel), dest)
            files.append(rel)
        rows.append([mod["path"], mod["version"], mod["sum"], meta.get("Sum", ""), ",".join(files) or "-"])
    with open(os.path.join(out, "go-modules.tsv"), "w") as f:
        f.write("module\tversion\tbuildinfo_sum\tdownload_sum\tfiles\n")
        for r in rows:
            f.write("\t".join(r) + "\n")
    with open(os.path.join(out, "go-package-licenses.tsv"), "w") as f:
        f.write("module\tfile\tpackages\n")
        for module in sorted(nested):
            for rel, pkgs in sorted(nested[module].items()):
                f.write(f"{module}\t{rel}\t{','.join(sorted(pkgs))}\n")

    goroot = run(["go", "env", "GOROOT"]).strip()
    shutil.copyfile(os.path.join(goroot, "LICENSE"), os.path.join(out, "go-LICENSE"))

    main = re.search(r"^\s*mod\s+(\S+)", info, re.MULTILINE).group(1)
    watched = set(curated["cli"]["go_compiled_files"]) | {main}
    with open(os.path.join(out, "go-list.tsv"), "w") as f:
        f.write("module\tpackage\tfile\tspdx\n")
        for module, package, directory, files, _mod_dir in packages:
            if module not in watched:
                f.write(f"{module}\t{package}\t-\t-\n")
                continue
            for name in filter(None, files.split(",")):
                with open(os.path.join(directory, name), "rb") as src:
                    m = SPDX.search(src.read(4096))
                spdx = m.group(1).decode().strip() if m else "-"
                f.write(f"{module}\t{package}\t{name}\t{spdx}\n")


def snapshot_paths(data):
    start = data.find(b'{"/snapshot/')
    if start < 0:
        sys.exit("no pkg snapshot table found in cli-ext")
    table, _ = json.JSONDecoder().raw_decode(data[start:start + (64 << 20)].decode("utf-8", "replace"))
    return table


def collect_npm(args, out):
    with open(args.cli_ext, "rb") as f:
        data = f.read()
    table = snapshot_paths(data)
    prefix = "/snapshot/cli-ext/"
    rows = []
    for key in sorted(table):
        if not (key.startswith(prefix + "node_modules/") and key.endswith("/package.json")):
            continue
        rel = key[len(prefix):-len("/package.json")]
        disk = os.path.join(args.cli_ext_dir, rel)
        with open(os.path.join(disk, "package.json"), encoding="utf-8") as f:
            meta = json.load(f)
        if not meta.get("name") or not meta.get("version"):
            continue  # a nested package.json that only sets module options
        if rel.rsplit("node_modules/", 1)[-1] != meta["name"]:
            continue  # a package.json inside a package (cross-fetch/polyfill), not a package
        lic = meta.get("license", "")
        if isinstance(lic, dict):
            lic = lic.get("type", "")
        if not lic and isinstance(meta.get("licenses"), list):
            lic = " OR ".join(x.get("type", "") for x in meta["licenses"] if isinstance(x, dict))
        author = meta.get("author", "")
        if isinstance(author, dict):
            author = author.get("name", "")
        files = copy_license_files(disk, os.path.join(out, "npm", rel))
        rows.append([rel, meta["name"], meta["version"], lic or "-", str(author or "-").replace("\t", " "),
                     ",".join(files) or "-"])
    with open(os.path.join(out, "npm-packages.tsv"), "w", encoding="utf-8") as f:
        f.write("dir\tname\tversion\tlicense\tauthor\tfiles\n")
        for r in rows:
            f.write("\t".join(r) + "\n")
    return data


def collect_node(args, out, data, curated):
    env = dict(os.environ, PKG_EXECPATH="PKG_INVOKE_NODEJS")
    info = json.loads(run([os.path.abspath(args.cli_ext), "-e", NODE_INFO], env=env))
    with open(os.path.join(out, "node.json"), "w") as f:
        json.dump(info, f, indent=1, sort_keys=True)

    dyn = run(["readelf", "-d", args.cli_ext])
    ver = run(["readelf", "-V", args.cli_ext])

    def highest(prefix):
        found = re.findall(prefix + r"_([0-9.]+)", ver)
        return max(found, key=lambda v: tuple(int(x) for x in v.split("."))) if found else ""

    elf = {"needed": re.findall(r"\(NEEDED\).*\[(.+?)\]", dyn),
           "glibc": highest("GLIBC"), "glibcxx": highest("GLIBCXX")}
    with open(os.path.join(out, "elf.json"), "w") as f:
        json.dump(elf, f, indent=1)

    markers = {m: data.count(m.encode()) for m in curated["cli"]["markers"]}
    with open(os.path.join(out, "markers.json"), "w") as f:
        json.dump(markers, f, indent=1, sort_keys=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--arch", required=True, choices=["amd64", "arm64"])
    ap.add_argument("--cli", required=True, help="the built hasura CLI")
    ap.add_argument("--cli-ext", default="cli-ext/cli-ext", help="the packaged cli-ext")
    ap.add_argument("--cli-ext-dir", default="cli-ext", help="cli-ext sources with node_modules")
    ap.add_argument("--go-dir", default="cli")
    ap.add_argument("--curated", default=os.path.join(os.path.dirname(__file__), "curated.json"))
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    with open(args.curated, encoding="utf-8") as f:
        curated = json.load(f)

    if os.path.exists(args.out):
        shutil.rmtree(args.out)
    os.makedirs(args.out)
    collect_go(args, curated, args.out)
    data = collect_npm(args, args.out)
    collect_node(args, args.out, data, curated)

    with open(args.cli, "rb") as f:
        cli_bytes = f.read()
    embedded = cli_bytes.find(data[:1 << 20]) >= 0
    with open(os.path.join(args.out, "cli.json"), "w") as f:
        json.dump({"arch": args.arch, "cli_sha256": sha256(args.cli),
                   "cli_ext_sha256": sha256(args.cli_ext), "cli_ext_embedded": embedded}, f, indent=1)

    for name, rel in curated["cli"]["extra_files"].items():
        dest = os.path.join(args.out, "extra", name)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(rel, dest)

    with open(os.path.join(args.out, "go-modules.tsv")) as f:
        go_count = sum(1 for _ in f) - 1
    with open(os.path.join(args.out, "npm-packages.tsv")) as f:
        npm_count = sum(1 for _ in f) - 1
    print(f"Go modules: {go_count}; npm package directories: {npm_count}; cli-ext embedded: {embedded}")


if __name__ == "__main__":
    main()
