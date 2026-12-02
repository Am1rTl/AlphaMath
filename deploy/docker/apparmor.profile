abi <abi/4.0>,
#include <tunables/global>

profile alphamath-docker flags=(attach_disconnected,mediate_deleted) {
  file,
  network inet,
  network inet6,
  network netlink raw,
  unix,
  userns,

  # Bubblewrap receives these capabilities only in its own user namespace.
  capability sys_admin,
  capability net_admin,
  capability sys_ptrace,
  capability setpcap,
  capability setuid,
  capability setgid,
  mount,
  pivot_root,
  umount,

  deny @{PROC}/sys/** w,
  deny @{PROC}/sysrq-trigger rwklx,
  deny @{PROC}/kcore rwklx,
  deny /sys/** wklx,
  deny /sys/firmware/** rwklx,
  deny /sys/kernel/security/** rwklx,

  signal (receive) peer=unconfined,
  signal (receive) peer=runc,
  signal (receive) peer=crun,
  signal (send, receive) peer=alphamath-docker,
  ptrace (read, readby) peer=alphamath-docker,
}
