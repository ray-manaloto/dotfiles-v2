# Native operations behind the secret tasks

Reviewed on 2026-12-03 against Doppler CLI 3.77.1, fnox 1.51.0, mise 2026.12.2 and hk 2.15.0. The tasks select the credential and target, apply the owner's write policy and delegate storage operations to Doppler.

| Current behaviour | Native support and gap | Decision |
| --- | --- | --- |
| Read the new value from stdin and suppress value output | One bare key selects stdin. The CLI reads lines, joins them with newlines and supports silent, noninteractive operation. The value stays out of argv. [Doppler set source] | Use the native write inside the wrapper. Reserve stdin for this call. |
| Add only an absent key, replace only an existing key | Doppler sends an upsert. Its set flags provide neither precondition. fnox ordinary set updates its config, and its force flag applies to generated values. Its Doppler provider implements retrieval and connection testing. [Doppler set source], [fnox set], [fnox provider] | Keep the explicit mode and fail-closed names lookup. The lookup and write are separate requests, so concurrent writers can race. |
| Reject failed or ambiguous names listings | Names-only JSON maps each name to an empty object. The caller must check command success and validate the response before testing membership. [Doppler names printer] | Keep the response check. |
| Refuse to overwrite whole or embedded references | Raw get exposes the stored expression. A type such as directReference describes a value, while ordinary strings can also contain references. Set has no guard for the previous raw value. [Doppler set source], [Doppler references] | Keep the raw-value check, suppress its output and refuse failed reads. |
| Validate names, default project and config, allow owner writes to pc | Doppler supports project, config and scoped login. Its command flags do not enforce this repository's name convention or restrict who may select the personal login. [Doppler set source], [Doppler scopes] | Keep the policy wrapper and dcg guard. Owners can pipe input into `mise run secret:set --owner --project dotfiles --config pc NAME`. |
| Delete approved names from dotfiles/dev_personal | Doppler deletes multiple names and supports confirmation suppression. fnox remove and its delete alias remove local config entries only. [Doppler set source], [fnox remove] | Keep a thin wrapper for the fixed target, names and cache invalidation. Owner approval precedes invocation. |
| List remote names without values | Doppler already has a names-only endpoint. fnox list enumerates the selected profile's configured keys. [Doppler names printer], [fnox list] | Keep the one-command alias to pin the target and output mode. |
| Refresh fnox after a successful mutation | Native daemon clear evicts the cache. Its public command can fail when no daemon socket exists. [fnox cache] | Delegate eviction. Keep optional-install and absent-daemon handling, and propagate other failures. |
| Diagnose config and provider authentication | fnox doctor and provider test cover these operations. Doppler provider tests use the provider's own target and credentials. [fnox doctor], [fnox provider] | Call the native diagnostics. Keep the separate check of the default Doppler CLI login for the fixed target. |
| Check every profile and promote warnings to errors | fnox profiles has a completion mode that prints one name per line. Check operates on the active profile with all and strict flags. Profile layering can mask a failing entry. [fnox profiles], [fnox check] | Use native name enumeration and check each profile separately. |
| Check the local Doppler credential file for plaintext tokens | Provider connectivity does not establish how the CLI credential was stored. hk's leak-scanner builtins operate on selected files. [fnox provider], [hk builtins] | Keep the local, value-suppressing storage-policy check. |
| Inject and redact task secrets | mise integrates with fnox for task execution. Its set command writes mise configuration and supports stdin and optional age encryption. Redaction controls display. [mise secrets], [mise set] | Use mise for dispatch and injection. Retain Doppler as the write destination. |
| Block agent use of the owner's login | hk runs repository hooks. It cannot mediate a shell command before the agent runs it. [hk hooks] | Keep the dcg command guard and the managed agent rule. |

fnox merged opt-in `read_only` protection on December 3, after the latest release, v1.51.0. `fnox set` checks the local configuration for a protected entry. The secret task writes through Doppler, where create and replace depend on remote key existence and replace also depends on the current raw value. The fnox flag checks neither remote condition. [fnox read_only change], [fnox release]

[fnox read_only change]: https://github.com/jdx/fnox/pull/1310
[fnox release]: https://github.com/jdx/fnox/releases/tag/v1.51.0
[Doppler set source]: https://github.com/DopplerHQ/cli/blob/3.77.1/pkg/cmd/secrets.go
[Doppler names printer]: https://github.com/DopplerHQ/cli/blob/3.77.1/pkg/printer/enclave.go
[Doppler references]: https://docs.doppler.com/docs/secrets
[Doppler scopes]: https://docs.doppler.com/docs/cli
[fnox set]: https://github.com/jdx/fnox/blob/v1.51.0/src/commands/set.rs
[fnox provider]: https://github.com/jdx/fnox/blob/v1.51.0/crates/fnox-core/src/providers/doppler.rs
[fnox remove]: https://github.com/jdx/fnox/blob/v1.51.0/src/commands/remove.rs
[fnox list]: https://github.com/jdx/fnox/blob/v1.51.0/src/commands/list.rs
[fnox cache]: https://github.com/jdx/fnox/blob/v1.51.0/src/daemon.rs
[fnox doctor]: https://github.com/jdx/fnox/blob/v1.51.0/src/commands/doctor.rs
[fnox profiles]: https://github.com/jdx/fnox/blob/v1.51.0/src/commands/profiles.rs
[fnox check]: https://github.com/jdx/fnox/blob/v1.51.0/src/commands/check.rs
[mise secrets]: https://github.com/jdx/mise/blob/v2026.12.2/docs/environments/secrets/fnox.md
[mise set]: https://mise.jdx.dev/cli/set.html
[hk builtins]: https://hk.jdx.dev/builtins
[hk hooks]: https://hk.jdx.dev/hooks
