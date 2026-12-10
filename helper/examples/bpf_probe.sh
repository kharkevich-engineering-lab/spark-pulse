#!/bin/sh
# What this kernel offers eBPF (#246): one key=value per line, read-only, no
# build. Run it on a node as a normal user (root adds nothing but the tracefs
# listing on some kernels) and paste the output into
# docs/research/ebpf-kernel-matrix.md. The keys are the matrix columns and
# helper/tests/bpf_probe_output.rs parses them, so rename one in both places.
# An unreadable or absent fact is `unknown`, never a guess. bpftool is used
# only when present.

has() { command -v "$1" >/dev/null 2>&1; }
emit() { printf '%s=%s\n' "$1" "$2"; }
first() { [ -r "$1" ] && head -n 1 "$1" 2>/dev/null || echo unknown; }

emit kernel "$(uname -r)"
emit arch "$(uname -m)"
emit os "$( [ -r /etc/os-release ] && . /etc/os-release && echo "${PRETTY_NAME:-unknown}" || echo unknown )"

# BTF
if [ -e /sys/kernel/btf/vmlinux ]; then
  emit btf_vmlinux present
  emit btf_vmlinux_bytes "$(wc -c </sys/kernel/btf/vmlinux | tr -d ' ')"
else
  emit btf_vmlinux absent
  emit btf_vmlinux_bytes 0
fi
modules=""
for m in mlx5_ib ib_core ib_uverbs; do
  [ -e "/sys/kernel/btf/$m" ] && modules="${modules:+$modules,}$m"
done
emit btf_modules "${modules:-none}"

# Kernel config
cfg=""
if [ -r "/boot/config-$(uname -r)" ]; then
  cfg="/boot/config-$(uname -r)"
fi
read_config() {
  if [ -n "$cfg" ]; then cat "$cfg"
  elif [ -r /proc/config.gz ]; then zcat /proc/config.gz
  else return 1; fi
}
config="$(read_config 2>/dev/null)"
for opt in DEBUG_INFO_BTF DEBUG_INFO_BTF_MODULES BPF_SYSCALL BPF_JIT BPF_JIT_ALWAYS_ON \
  BPF_LSM KPROBES UPROBE_EVENTS FPROBE PSI CGROUP_BPF; do
  if [ -z "$config" ]; then
    value=unknown
  else
    value="$(printf '%s\n' "$config" | sed -n "s/^CONFIG_$opt=\(.*\)/\1/p" | head -n 1)"
    [ -n "$value" ] || value=n
  fi
  emit "config_$(printf '%s' "$opt" | tr 'A-Z' 'a-z')" "$value"
done

# Policy
emit secure_boot "$( if has mokutil; then mokutil --sb-state 2>/dev/null | sed -n 's/^SecureBoot \(.*\)/\1/p' | head -n 1; else echo unknown; fi )"
lockdown="$(first /sys/kernel/security/lockdown)"
emit lockdown "$(printf '%s' "$lockdown" | sed -n 's/.*\[\(.*\)\].*/\1/p')"
emit unprivileged_bpf_disabled "$(first /proc/sys/kernel/unprivileged_bpf_disabled)"
emit perf_event_paranoid "$(first /proc/sys/kernel/perf_event_paranoid)"
emit kptr_restrict "$(first /proc/sys/kernel/kptr_restrict)"
emit memlock_ulimit "$(ulimit -l 2>/dev/null || echo unknown)"
cg=other
[ -r /sys/fs/cgroup/cgroup.controllers ] && cg=unified
emit cgroup "$cg"

# Tracepoints the candidate probes use. tracefs is root-only on some kernels,
# so an unreadable list is `unknown`, not `absent`.
events=/sys/kernel/tracing/available_events
[ -r "$events" ] || events=/sys/kernel/debug/tracing/available_events
tp() {
  if [ -r "$events" ]; then
    grep -qx "$1" "$events" && echo present || echo absent
  else
    echo unknown
  fi
}
emit tp_oom_mark_victim "$(tp oom:mark_victim)"
emit tp_vmscan_direct_reclaim_begin "$(tp vmscan:mm_vmscan_direct_reclaim_begin)"
emit tp_vmscan_direct_reclaim_end "$(tp vmscan:mm_vmscan_direct_reclaim_end)"
emit tp_vmscan_memcg_reclaim_begin "$(tp vmscan:mm_vmscan_memcg_reclaim_begin)"
emit tp_compaction_begin "$(tp compaction:mm_compaction_begin)"
emit tp_compaction_end "$(tp compaction:mm_compaction_end)"
emit tp_compaction_try_to_compact_pages "$(tp compaction:mm_compaction_try_to_compact_pages)"

# Kernel functions the reg_mr probe attaches to. /proc/kallsyms shows zeros to
# an unprivileged reader with kptr_restrict=1, but the names are listed.
sym() {
  if [ -r /proc/kallsyms ]; then
    grep -qE " [tTdD] $1([[:space:]]|\$)" /proc/kallsyms && echo present || echo absent
  else
    echo unknown
  fi
}
emit sym_ib_umem_get "$(sym ib_umem_get)"
emit sym_mlx5_ib_reg_user_mr "$(sym mlx5_ib_reg_user_mr)"
emit sym_mlx5_ib_reg_user_mr_dmabuf "$(sym mlx5_ib_reg_user_mr_dmabuf)"
emit sym_ib_uverbs_reg_mr "$(sym ib_uverbs_reg_mr)"
emit sym_ib_umem_release "$(sym ib_umem_release)"

# bpftool, when there is one
if has bpftool; then
  emit bpftool "$(bpftool version 2>/dev/null | head -n 1 | tr ' ' '_')"
  emit bpf_features "$(bpftool feature probe kernel 2>/dev/null | grep -c 'is available')"
else
  emit bpftool absent
  emit bpf_features unknown
fi
