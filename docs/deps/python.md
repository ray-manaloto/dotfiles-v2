# Python interpreter policy (mise × uv)

mise owns the interpreter; uv resolves projects and virtualenvs. The integration surface is
`UV_PYTHON`: "To make `uv sync` and `uv run` use mise's interpreter, set `UV_PYTHON` to its path"
(<https://mise.jdx.dev/lang/python.html>).

## Per-project only

`UV_PYTHON = { value = "{{ tools.python.path }}", tools = true }` belongs in a project's
`mise.toml` `[env]` (dotfiles-v2's own root `mise.toml` is the first trial), never in the global
`unix/home/.config/mise/config.toml`. `UV_PYTHON` is equivalent to `--python`, and uv documents
that it takes priority over `.python-version` files ("could be considered breaking", uv 0.6.0
changelog); a global value would silently override the pins of projects such as ty (3.13) and
hermes (3.14). The root `mise.toml` wraps the value in `{% if tools.python is defined %}` because
CI loads no global python tool, and uv treats an empty `UV_PYTHON` as unset.

## Planned after the trial

`UV_PYTHON_PREFERENCE = "only-system"` and `UV_PYTHON_DOWNLOADS = "never"` in the global
`[env]` stop uv from downloading its own interpreters (`~/.local/share/uv/python`, 468 MB on the
Mac host). They land only after the dotfiles-v2 trial is green and ty/hermes are verified under
them; uninstalling unreferenced uv pythons is a separate owner step.
