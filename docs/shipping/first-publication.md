# Before first publication

Run `pub:gate` before the first public push, PR, report upload or release,
and before changing a private repository's visibility to public. Use a complete
local copy. Qualify each branch and tag that will become visible, including
older refs when changing visibility. Supply the exact PR text, release title and every directory
of generated files that will be published. Keep those inputs fixed through
publication and rerun the gate if any input changes.

From the dotfiles-v2 checkout, run:

```sh
mise run pub:gate --repo ../release-project --ref refs/heads/main \
  --pr-title-file ./title.txt --pr-body-file ./body.md \
  --release-title-file ./release-title.txt \
  --artifacts ./dist --artifacts ./reports --markers-file ./private-phrases.txt
```

The gate scans the destination branch or tag name. For a rename, detached HEAD
or raw object ID, pass the full destination with `--publish-ref refs/heads/name`
or `--publish-ref refs/tags/name`. Stage each artifact directory under its final
upload name. The gate scans that root name and the paths beneath it.

The gate reads local Git objects, including historical blobs, tree names, tag
annotations, commit identities, messages and diffs. Each input passes through
the inventory privacy checks and betterleaks. Artifact symlinks and special files
require a new publication bundle containing the intended regular files.

The gate qualifies text in UTF-8 and BOM-marked UTF-16/32, including escaped
JSON keys and values. It refuses opaque binary files, compressed archives and
Git LFS pointers because their underlying contents require separate inspection.
A pass on unpacked files only qualifies those files. The inventory hostname
rules cover the scanning host, its configured SSH target `pc`, and tailnet
names. Include private names known only to other hosts in the phrases file.

If a historical binary causes a refusal, the original ref stays unqualified.
To publish a text-only source export, create a separate repository from the
reviewed files, run the gate on that repository and publish only its qualified
refs. Removing a binary in a later commit leaves its earlier blob reachable.

For synthetic markers, join the prefix `PRIVATE-PROSE`, an opening square
bracket, a nonempty label, and a closing square bracket. For private wording,
supply a file with one literal phrase per line. Matches include unknown nested
JSON fields. Keep the phrase file outside the publication bundle.

A refusal exits nonzero and identifies the source without printing the matched
text, for example `pub:gate REFUSED: PR body contains a private marker`.
An unreadable report or incomplete history also refuses publication. On
`pub:gate PASS`, use the exact inputs that were scanned.
