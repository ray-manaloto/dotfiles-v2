# Lint GitHub Actions with jactionlint, and prefer native tools (owner, 2026-11-13)

Relayed from the owner by egm-level-1 (cpp-standard).

- Use jactionlint (github.com/jdx/jactionlint), not actionlint, in every lane and harness. It is a fork of actionlint that adds the zizmor 1.30.1 audits as rules; it does NOT replace zizmor: owner decided 2026-11-13 to keep zizmor (Rust) as the security checker alongside it.
- Always use modern system or native tools and dependencies, and prefer implementations in Rust, C++, C or Zig. jactionlint is written in Go but was named by the owner.
- dotfiles-lead installs jactionlint v2.6.0 globally and checks for user/global skills; it does not write one if none ships. free-models-lead has been told.
