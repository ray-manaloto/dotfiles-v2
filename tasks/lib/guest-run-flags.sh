# shellcheck shell=bash
# Host-equivalent development guest run flags (D46). The one source for every
# development guest launcher: container:up (pc, mac and project guests, their
# preflight) and the cpp:cert probe runner. docker/ubuntu/host-equivalent.jq
# checks the same settings on a live container.
#
# guest_run_flags <pc|mac|local> [hostname] sets the global array guest_flags.
#  - --privileged with seccomp and AppArmor explicitly unconfined: the guest is
#    for reproducibility, not isolation (pc is one trust domain).
#  - Host pid, ipc, network and cgroup namespaces; not the host UTS namespace, so each guest
#    keeps its own hostname and Tailscale node name.
#  - --init stays recorded (HostConfig.Init) but Docker starts tini only in a
#    private pid namespace (moby daemon/oci_linux.go, PidMode.IsPrivate). Under
#    --pid=host the guest command is a child of containerd-shim-runc-v2, a child
#    subreaper, which reaps the guest's orphans (probed on pc: no zombies).
#  - pc only: bind the host tracefs, debugfs, bpffs and BTF into the guest. A
#    privileged guest gets a fresh sysfs without these nested mounts. On Docker
#    Desktop the sources are not the Linux VM's kernel filesystems, so mac reports
#    tracing and eBPF as unsupported-on-target instead. cpp:cert --target local
#    may be either engine, so it gets the mac set.
#  - With a hostname: --hostname plus an /etc/hosts entry for it. Under
#    --network host Docker copies the host's /etc/hosts, so without the entry
#    every sudo stalls on a DNS lookup of the guest name.
guest_run_flags() {
	if command -v cpp-core-guest-run-flags >/dev/null 2>&1; then
		local printed flag
		printed="$(cpp-core-guest-run-flags "$@")" || return
		guest_flags=()
		while IFS= read -r flag; do
			[[ -n ${flag} ]] || continue
			guest_flags+=("${flag}")
		done <<<"${printed}"
		return 0
	fi
	local target="$1" hostname="${2:-}"
	guest_flags=(
		--init
		-e container=docker
		--privileged
		--security-opt seccomp=unconfined
		--security-opt apparmor=unconfined
		--pid host
		--ipc host
		--network host
		--cgroupns host
		--ulimit memlock=-1
		--ulimit nofile=1048576
		--ulimit core=-1
		--ulimit rtprio=99
	)
	case "${target}" in
	pc)
		guest_flags+=(
			--mount "type=bind,src=/sys/kernel/tracing,dst=/sys/kernel/tracing"
			--mount "type=bind,src=/sys/kernel/debug,dst=/sys/kernel/debug"
			--mount "type=bind,src=/sys/fs/bpf,dst=/sys/fs/bpf"
			--mount "type=bind,src=/sys/kernel/btf,dst=/sys/kernel/btf,readonly"
		)
		;;
	mac | local) ;;
	*)
		echo "guest_run_flags: unknown target '${target}' (expected pc, mac or local)" >&2
		return 1
		;;
	esac
	if [[ -n ${hostname} ]]; then
		guest_flags+=(--hostname "${hostname}" --add-host "${hostname}:127.0.1.1")
	fi
}
