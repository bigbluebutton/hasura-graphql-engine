# hasura-licenses.txt

The license file of a release of this fork: every component linked into the engine and
the CLI executables, its license, where its source is, and the license texts, each text
once. BigBlueButton ships it next to the binaries, unedited.

How it is made, in `.github/workflows/build-v2.yml`:

1. Each engine build job runs `collect-engine.py` after the build: it follows the library
   dependencies of `exe:graphql-engine` in `dist-newstyle/cache/plan.json` and collects,
   per package, its `.cabal` file and license files (from the Hackage cache, the
   `source-repository-package` checkouts, this repository, or GHC's sources), plus the
   NEEDED entries of the built executable (`readelf -d`), the system libraries it loads.
2. Each CLI job runs `collect-cli.py` after the build: the Go build information of the
   CLI and the license files of its modules (at the module root and in the directory of
   each compiled package and its parents), the npm packages in the pkg snapshot of
   cli-ext, `process.versions`/`process.config` of the Node.js runtime embedded in it,
   its ELF dependencies and the byte markers `curated.json` lists.
3. The `licenses` job runs `generate.py` over all those inputs (every engine build and
   both CLIs must agree), then `test.py`.

`curated.json` holds what the inputs cannot decide, each entry with its reason: packages
without a license file, the license chosen for a dual-licensed package, C libraries
compiled into the engine, third-party code vendored in the repository's own packages and
in the CLI's own Go module (`test.py` scans the compiled sources of both for notices
without an entry), the pinned GHC source tarball, pkg-fetch, which
patches the Node.js sources of the runtime, which sections of the Node.js `LICENSE` are compiled into the
runtime, components of V8 the `LICENSE` does not list, the names printed for the system
libraries the executables load (by soname; an unknown soname fails), and the counts of
the last reviewed inventory. `generate.py` fails on any component it cannot place and on any
curated package, override or Node.js section that no longer matches; `test.py` fails when a
claim stops holding, including the evidence lines of every vendored entry.

After a bump (Hasura, GHC, Go, Node.js, npm or Haskell dependencies), a failing
`licenses` job is the review: read what changed, update `curated.json` (and the counts
under `expect`), and keep every reason true.

Run locally against downloaded inputs:

    python3 scripts/bbb-licenses/generate.py --engine <dir> ... --cli <dir> ... \
      --node-src node-v<version>.tar.xz --tag <tag> --commit <sha> \
      --out hasura-licenses.txt --inventory inventory.json
    python3 scripts/bbb-licenses/test.py --engine <dir> ... --cli <dir> ... \
      --node-src node-v<version>.tar.xz --trees trees.json \
      --text hasura-licenses.txt --inventory inventory.json
