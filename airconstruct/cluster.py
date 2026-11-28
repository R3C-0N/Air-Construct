"""Spread one OpenFOAM run over several computers of the local network (MPI cluster).

Owned by: workstream "cluster".

The computer that starts the run (the "master": Linux, or WSL2 on Windows) keeps the
case. Other computers ("nodes") lend their cores. Each node needs:

* the same OpenFOAM version as the master (openfoam.com edition) and Open MPI, in Linux
  or in WSL2;
* an SSH server the master can reach without a password (the master's public key in the
  node's ``~/.ssh/authorized_keys``);
* on Windows, WSL in *mirrored* networking mode so the node's WSL is reachable on the
  LAN, and the SSH and MPI ports open in the firewall (see ``NODE_SETUP_GUIDE``).

No shared folder is needed. The run uses OpenFOAM's *distributed* mode: before each
solver phase the master copies ``system``, ``constant`` (without the mesh) and the
``processorN`` directories of the ranks a node runs to
``<node home>/.cache/airconstruct/cluster/<case>``, and starts the solver with
``mpirun --hostfile`` and ``-roots``. Each rank keeps reading and writing its own
processor directory on its own machine. Before ``reconstructPar`` the master brings the
nodes' processor directories back.

Every command is a fixed bash script run through the runner's backend, with the
generated settings (SSH config, hostfile...) passed as arguments, so the same code
works on Linux and through WSL.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .runner import ParallelPlan

#: where a node keeps the copies of the cases it helps with (relative to its $HOME)
NODE_ROOT = ".cache/airconstruct/cluster"
#: SSH key the master uses for its nodes (created on demand, no passphrase)
KEY_FILE = "~/.ssh/airconstruct_ed25519"
#: generated SSH configuration on the master (relative to its $HOME)
SSH_CONFIG = ".cache/airconstruct/cluster/ssh_config"
#: ssh wrapper mpirun uses to start its daemons (runs them in bash on the node)
SSH_AGENT = ".cache/airconstruct/cluster/ssh-agent"
#: files the master writes in the case directory for a distributed run
CLUSTER_DIR = ".cluster"
DEFAULT_PORT_MIN = 50000  # MPI uses DEFAULT_PORT_MIN .. +199 (open them in the firewall)
SOLVER = "chtMultiRegionSimpleFoam"

ADDRESS_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.:-]*[A-Za-z0-9])?$")
USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


@dataclass
class Host:
    """A computer of the network lending its cores."""

    address: str  # IP address or host name, as reachable from the master
    user: str = ""  # SSH user ("" = same user as on the master)
    port: int = 22  # SSH port (2222 is usual for a WSL node next to Windows' own SSH)
    slots: int = 4  # cores used on this computer
    label: str = ""  # free name shown in the interface
    foam_bashrc: str = ""  # OpenFOAM etc/bashrc on the node ("" = search for it)
    enabled: bool = True

    def problem(self) -> str | None:
        """Why this host cannot be used as entered (None if it can)."""
        if not ADDRESS_RE.match(self.address or ""):
            return "adresse invalide"
        if self.user and not USER_RE.match(self.user):
            return "nom d'utilisateur invalide"
        if not 1 <= int(self.port) <= 65535:
            return "port invalide"
        if int(self.slots) < 1:
            return "il faut au moins 1 cœur"
        if self.foam_bashrc and not re.fullmatch(r"[~/][A-Za-z0-9_./~+-]*", self.foam_bashrc):
            return "chemin du bashrc OpenFOAM invalide"
        return None

    @property
    def name(self) -> str:
        return self.label or self.address


@dataclass
class ClusterConfig:
    """Which computers take part in the runs started on this computer."""

    enabled: bool = False
    hosts: list[Host] = field(default_factory=list)
    network: str = ""  # e.g. "192.168.1.0/24": network interface MPI must use ("" = any)
    port_min: int = DEFAULT_PORT_MIN

    # -- persistence

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> ClusterConfig:
        hosts = []
        for h in data.get("hosts", []) or []:
            known = {k: v for k, v in dict(h).items() if k in Host.__dataclass_fields__}
            if known.get("address"):
                hosts.append(Host(**known))
        return cls(enabled=bool(data.get("enabled", False)), hosts=hosts,
                   network=str(data.get("network", "") or ""),
                   port_min=int(data.get("port_min", DEFAULT_PORT_MIN) or DEFAULT_PORT_MIN))

    @classmethod
    def load(cls, path: Path | None = None) -> ClusterConfig:
        path = Path(path) if path else config_path()
        try:
            return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path | None = None) -> None:
        path = Path(path) if path else config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(path)

    # -- layout

    def active_hosts(self) -> list[Host]:
        if not self.enabled:
            return []
        return [h for h in self.hosts if h.enabled and h.problem() is None]

    def active(self) -> bool:
        return bool(self.active_hosts())

    def total_slots(self, local_slots: int) -> int:
        return max(1, int(local_slots)) + sum(int(h.slots) for h in self.active_hosts())

    def problem(self) -> str | None:
        """Why the configuration cannot be used (None if it can)."""
        if self.network and not re.fullmatch(r"[0-9.]+/\d{1,2}|[A-Za-z0-9_.-]+", self.network):
            return "réseau invalide (exemple : 192.168.1.0/24)"
        if not 1024 <= self.port_min <= 65335:
            return "premier port MPI invalide"
        for h in self.hosts:
            p = h.problem()
            if p and h.enabled:
                return f"{h.name} : {p}"
        return None

    def layout(self, local_slots: int) -> list[tuple[Host | None, list[int]]]:
        """Processor (rank) numbers of each computer, in hostfile order. None = master.
        mpirun --map-by slot fills the hostfile entries in order."""
        out: list[tuple[Host | None, list[int]]] = []
        n = max(1, int(local_slots))
        out.append((None, list(range(n))))
        for h in self.active_hosts():
            out.append((h, list(range(n, n + int(h.slots)))))
            n += int(h.slots)
        return out

    # -- generated files

    def ssh_config(self) -> str:
        """SSH client configuration used by every connection to the nodes (and by mpirun
        to start its daemons there)."""
        lines = ["# generated by Air-Construct: computers that help with the runs", ""]
        for h in self.active_hosts() if self.enabled else []:
            lines.append(f"Host {h.address}")
            lines.append(f"  Port {int(h.port)}")
            if h.user:
                lines.append(f"  User {h.user}")
            lines.append("")
        lines += [
            "Host *",
            f"  IdentityFile {KEY_FILE}",
            "  IdentityFile ~/.ssh/id_ed25519",
            "  IdentityFile ~/.ssh/id_rsa",
            "  BatchMode yes",
            "  StrictHostKeyChecking accept-new",
            "  ConnectTimeout 10",
            "  ServerAliveInterval 30",
            "",
        ]
        return "\n".join(lines)

    def hostfile(self, local_slots: int) -> str:
        lines = [f"localhost slots={max(1, int(local_slots))}"]
        lines += [f"{h.address} slots={int(h.slots)}" for h in self.active_hosts()]
        return "\n".join(lines) + "\n"

    def mpi_options(self) -> list[str]:
        opts = ["--mca", "plm_rsh_agent", f"$HOME/{SSH_AGENT}"]
        if self.network:
            opts += ["--mca", "btl_tcp_if_include", self.network,
                     "--mca", "oob_tcp_if_include", self.network]
        p = int(self.port_min)
        opts += ["--mca", "btl_tcp_port_min_v4", str(p),
                 "--mca", "btl_tcp_port_range_v4", "100",
                 "--mca", "oob_tcp_dynamic_ipv4_ports", f"{p + 100}-{p + 199}"]
        return opts

    def host_args(self, local_slots: int) -> list[str]:
        """address, OpenFOAM bashrc and processor list of every node (3 args each)."""
        args: list[str] = []
        for h, procs in self.layout(local_slots)[1:]:
            assert h is not None
            args += [h.address, h.foam_bashrc, " ".join(f"processor{i}" for i in procs)]
        return args

    # -- commands for runner.run_case (run in the case directory through the backend)

    def sync_argv(self, local_slots: int, full: bool = True) -> list[str]:
        """Copy the case to the nodes (full=False: only ``system``, which the runner
        edits between phases) and write the hostfile and -roots list."""
        return ["bash", "-c", SYNC_SCRIPT, "airconstruct-cluster-sync",
                self.ssh_config(), self.hostfile(local_slots), str(max(1, int(local_slots))),
                "full" if full else "system", *self.host_args(local_slots)]

    def solve_argv(self, local_slots: int, solver_argv: list[str]) -> list[str]:
        """mpirun over every computer. Extra arguments appended by the runner go to the
        solver. Ends with ``exec mpirun`` so the backend's signals reach mpirun, which
        forwards SIGUSR1 (write now) to every rank."""
        total = self.total_slots(local_slots)
        mpi = ["-np", str(total), "--hostfile", f"{CLUSTER_DIR}/hostfile", "--map-by", "slot",
               *self.mpi_options()]
        return ["bash", "-c", SOLVE_SCRIPT, "airconstruct-cluster-solve",
                str(len(mpi)), *mpi, *solver_argv]

    def gather_argv(self, local_slots: int) -> list[str]:
        """Bring the nodes' processor directories back into the case."""
        return ["bash", "-c", GATHER_SCRIPT, "airconstruct-cluster-gather",
                self.ssh_config(), *self.host_args(local_slots)]

    def clean_argv(self, local_slots: int) -> list[str]:
        """Delete the copies of the case on the nodes (never fails)."""
        return ["bash", "-c", CLEAN_SCRIPT, "airconstruct-cluster-clean",
                self.ssh_config(), *self.host_args(local_slots)]


@dataclass
class ClusterPlan(ParallelPlan):
    """runner.ParallelPlan over this computer and the active hosts of ``config``:
    ``local_cores`` processes here, then each host's slots (``cores`` is the total)."""

    config: ClusterConfig = field(default_factory=ClusterConfig)
    local_cores: int = 1

    @classmethod
    def of(cls, config: ClusterConfig, local_cores: int) -> ClusterPlan:
        local = max(1, int(local_cores))
        return cls(cores=config.total_slots(local), config=config, local_cores=local)

    def solve(self, app: str) -> list[str]:
        return self.config.solve_argv(self.local_cores, [app, "-parallel"])

    def sync(self, full: bool = True) -> list[str]:
        """Before each solver launch: copy the case (full) or system/ to the hosts."""
        return self.config.sync_argv(self.local_cores, full)

    def gather(self) -> list[str]:
        """Before reconstructPar: bring the hosts' processor directories back."""
        return self.config.gather_argv(self.local_cores)

    def clean(self) -> list[str]:
        """After the run: delete the hosts' copies (never fails)."""
        return self.config.clean_argv(self.local_cores)


def config_path() -> Path:
    """Where the cluster configuration of this computer is kept."""
    env = os.environ.get("AIRCONSTRUCT_CLUSTER_CONFIG")
    if env:
        return Path(env)
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return base / "AirConstruct" / "cluster.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "airconstruct" / "cluster.json"


# --------------------------------------------------------------------------- scripts
# Common prologue: $1 = SSH config text, written to $HOME/SSH_CONFIG; defines `node`
# (ssh to a node) and makes sure the master's key exists.
AGENT_SCRIPT = (
    "#!/bin/bash\n"
    "# generated by Air-Construct: ssh for mpirun, runs the command in bash on the node\n"
    'o=(); while [ "${1#-}" != "$1" ]; do o+=("$1"); shift; done\n'
    'h="$1"; shift\n'
    'c=$(printf "%s" "$*" | base64 | tr -d "\\n")\n'
    f'exec ssh -F "$HOME/{SSH_CONFIG}" "${{o[@]}}" "$h" '
    '"bash -c \'eval \\"\\$(echo $c | base64 -d)\\"\'"'
)

_PROLOGUE = (
    f'cfg="$HOME/{SSH_CONFIG}"; mkdir -p "$(dirname "$cfg")" ~/.ssh || exit 1; '
    'printf "%s" "$1" > "$cfg"; shift; '
    f'key={KEY_FILE.replace("~", "$HOME")}; '
    '[ -f "$key" ] || ssh-keygen -q -t ed25519 -N "" -C "airconstruct@$(hostname)" -f "$key" '
    '>/dev/null 2>&1; '
    # node HOST CMD...: CMD is a POSIX shell command, run by bash on the node whatever
    # the user's login shell (fish, zsh...): it travels in base64 inside a command that
    # every shell parses the same way. stdin and stdout pass through.
    'node() { local n="$1" c; shift; c=$(printf "%s" "$*" | base64 | tr -d "\\n"); '
    'ssh -F "$cfg" "$n" "bash -c \'eval \\"\\$(echo $c | base64 -d)\\"\'"; }; '
    # the same for mpirun (plm_rsh_agent): its daemons start with bash commands
    f'agent="$HOME/{SSH_AGENT}"; printf "%s\\n" {shlex.quote(AGENT_SCRIPT)} > "$agent" '
    '&& chmod +x "$agent"; '
)

# Remote command creating the node's work root and printing it.
_REMOTE_ROOT = f'mkdir -p "$HOME/{NODE_ROOT}" && cd "$HOME/{NODE_ROOT}" && pwd'

# $1 ssh config, $2 hostfile, $3 local slots, $4 full|system, then (address, bashrc,
# processors) per node. Writes .cluster/hostfile and .cluster/roots (the -roots value).
SYNC_SCRIPT = (
    "# airconstruct-cluster-sync\n" + _PROLOGUE +
    f'mkdir -p {CLUSTER_DIR} || exit 1; printf "%s" "$1" > {CLUSTER_DIR}/hostfile; '
    'nloc="$2"; mode="$3"; shift 3; '
    'case_name=$(basename "$PWD"); here=$(dirname "$PWD"); roots=""; '
    'i=1; while [ "$i" -lt "$nloc" ]; do roots="$roots \\"$here\\""; i=$((i+1)); done; '
    'while [ $# -ge 3 ]; do h="$1"; b="$2"; procs="$3"; shift 3; '
    f'  root=$(node "$h" {shlex.quote(_REMOTE_ROOT)}) || '
    '{ echo "cannot reach $h over SSH" >&2; exit 2; }; '
    '  dest="$root/$case_name"; '
    '  echo "--- $h: $procs -> $dest"; '
    '  if [ "$mode" = full ]; then '
    '    node "$h" "rm -rf \\"$dest\\" && mkdir -p \\"$dest\\" && printf %s '
    '\\"$b\\" > \\"$root/foam_bashrc\\"" || exit 3; '
    "    tar -cf - --exclude='constant/polyMesh' --exclude='constant/*/polyMesh' "
    '      system constant $procs | node "$h" "tar -xf - -C \\"$dest\\"" || exit 3; '
    '  else '
    '    tar -cf - system | node "$h" "tar -xf - -C \\"$dest\\"" || exit 3; '
    '  fi; '
    '  for p in $procs; do roots="$roots \\"$dest\\""; done; '
    'done; '
    f'printf "(%s )" "$roots" > {CLUSTER_DIR}/roots; '
    f'echo "--- roots: $(cat {CLUSTER_DIR}/roots)"'
)

# Sources the node's OpenFOAM, then runs the solver ($0 "$@"). Used as the program mpirun
# starts on every computer.
RANK_WRAPPER = (
    f'f="$HOME/{NODE_ROOT}/foam_bashrc"; b=""; [ -f "$f" ] && b=$(cat "$f"); '
    'if [ -z "$b" ] && ! command -v "$0" >/dev/null 2>&1; then '
    "b=$(ls -d /usr/lib/openfoam/openfoam*/etc/bashrc /opt/openfoam*/etc/bashrc "
    '"$HOME"/OpenFOAM/OpenFOAM-v*/etc/bashrc 2>/dev/null | sort -V | tail -n 1); fi; '
    # sourced from a function called without arguments: OpenFOAM's bashrc reads its
    # arguments as settings and sources those that are files, so with the script's own
    # ("$1" = this bashrc) it sources itself until the shell dies
    '_foamsrc() { . "${b/#\\~/$HOME}" >/dev/null 2>&1 </dev/null; }; '
    '[ -z "$b" ] || _foamsrc; exec "$0" "$@"'
)

# $1 number of mpirun options N, $2..$N+1 the options, then the solver argv.
SOLVE_SCRIPT = (
    "# airconstruct-cluster-solve\n"
    'n="$1"; shift; mpi=(); while [ "$n" -gt 0 ]; do '
    'mpi+=("${1//\\$HOME/$HOME}"); shift; n=$((n-1)); done; '
    f'[ -f {CLUSTER_DIR}/roots ] || {{ echo "{CLUSTER_DIR}/roots missing" >&2; exit 2; }}; '
    # Open MPI 5 (PRRTE) reads its launcher settings under other names
    f'export PRTE_MCA_plm_ssh_agent="$HOME/{SSH_AGENT}"; '
    f'exec mpirun "${{mpi[@]}}" bash -c {shlex.quote(RANK_WRAPPER)} "$@" '
    f'-roots "$(cat {CLUSTER_DIR}/roots)"'
)

# $1 ssh config, then (address, bashrc, processors) per node.
GATHER_SCRIPT = (
    "# airconstruct-cluster-gather\n" + _PROLOGUE +
    f'mkdir -p {CLUSTER_DIR} || exit 1; case_name=$(basename "$PWD"); '
    'while [ $# -ge 3 ]; do h="$1"; procs="$3"; shift 3; '
    f'  root=$(node "$h" {shlex.quote(_REMOTE_ROOT)}) || '
    '{ echo "cannot reach $h over SSH" >&2; exit 2; }; '
    '  echo "--- $h: bringing back $procs"; '
    f'  node "$h" "cd \\"$root/$case_name\\" && tar -cf - $procs" > {CLUSTER_DIR}/gather.tar '
    '|| exit 3; '
    f'  rm -rf $procs && tar -xf {CLUSTER_DIR}/gather.tar || exit 3; '
    f'  rm -f {CLUSTER_DIR}/gather.tar; '
    'done'
)

# $1 ssh config, then (address, bashrc, processors) per node.
CLEAN_SCRIPT = (
    "# airconstruct-cluster-clean\n" + _PROLOGUE +
    'case_name=$(basename "$PWD"); '
    'while [ $# -ge 3 ]; do h="$1"; shift 3; '
    f'  node "$h" "rm -rf \\"\\$HOME/{NODE_ROOT}/$case_name\\"" || '
    'echo "(could not clean $h)"; '
    'done; exit 0'
)

# Sets $shell to what the node's login shell answers and $code to ssh's exit code. A
# Linux shell prints "airconstruct-shell:Linux"; Windows' own OpenSSH server (cmd.exe or
# PowerShell, e.g. port 22 of a Windows PC instead of the SSH server inside WSL) does
# not. ssh exits with 255 when it could not connect. Never reads the caller's stdin.
_SHELL_CHECK = (
    'shell=$(ssh -F "$cfg" "$h" uname -s </dev/null 2>&1); code=$?; '
    'if printf "%s\\n" "$shell" | grep -qx Linux; then shell="airconstruct-shell:Linux"; fi; '
)

#: why a node whose SSH server is Windows' own cannot be used
WINDOWS_SHELL_HELP = (
    "ce port mène au serveur SSH de Windows, pas à celui d'Ubuntu (WSL) : indiquez le "
    "port du serveur SSH lancé dans WSL (2222 si vous avez suivi le guide)"
)

# $1 ssh config, $2 address, $3 bashrc on the node. Prints key=value lines, local_* for
# the master, then the node's (prefixed node_).
_PROBE = (
    # what does not need OpenFOAM first: if sourcing its bashrc ends the shell, the test
    # still says so instead of returning nothing
    'echo "host=$(hostname)"; echo "cores=$(nproc 2>/dev/null)"; '
    f'mkdir -p "$HOME/{NODE_ROOT}" 2>/dev/null && [ -w "$HOME/{NODE_ROOT}" ] '
    '&& echo "writable=1"; '
    'b="$1"; if [ -z "$b" ] && ! command -v chtMultiRegionSimpleFoam >/dev/null 2>&1; then '
    "b=$(ls -d /usr/lib/openfoam/openfoam*/etc/bashrc /opt/openfoam*/etc/bashrc "
    '"$HOME"/OpenFOAM/OpenFOAM-v*/etc/bashrc 2>/dev/null | sort -V | tail -n 1); fi; '
    'echo "bashrc=$b"; '
    # </dev/null: OpenFOAM's bashrc must not read the caller's stdin
    # sourced from a function called without arguments: OpenFOAM's bashrc reads its
    # arguments as settings and sources those that are files, so with the script's own
    # ("$1" = this bashrc) it sources itself until the shell dies
    '_foamsrc() { . "${b/#\\~/$HOME}" >/dev/null 2>&1 </dev/null; }; '
    '[ -z "$b" ] || _foamsrc; '
    'echo "sourced=1"; '
    'echo "version=${WM_PROJECT_VERSION:-}"; '
    'echo "solver=$(command -v chtMultiRegionSimpleFoam)"; '
    'echo "mpi=$(mpirun --version 2>/dev/null | head -n 1)"; '
    'echo "orted=$(command -v orted prted 2>/dev/null | head -n 1)"; exit 0'
)
TEST_SCRIPT = (
    "# airconstruct-cluster-test\n" + _PROLOGUE +
    f'h="$1"; b="$2"; probe={shlex.quote(_PROBE)}; '
    'bash -c "$probe" probe "" | sed "s/^/local_/"; '
    'echo "local_ips=$(hostname -I 2>/dev/null)"; '
    + _SHELL_CHECK +
    'if [ $code -eq 255 ]; then '
    'echo "ssh_error=$(echo "$shell" | tail -n 3 | tr "\\n" " ")"; exit 0; fi; '
    'echo "ssh=ok"; echo "node_shell=$(echo "$shell" | tr "\\r\\n" "  ")"; '
    'case "$shell" in *airconstruct-shell:Linux*) ;; *) exit 0;; esac; '
    # the probe goes as an argument (base64): sent on stdin to "bash -s", anything in
    # it that reads stdin (e.g. sourcing OpenFOAM's bashrc) would swallow the rest
    'p64=$(printf "%s" "$probe" | base64 | tr -d "\\n"); '
    'out=$(node "$h" "bash -c \\"\\$(echo $p64 | base64 -d)\\" probe \'$b\'" '
    '</dev/null 2>&1); code=$?; '
    'if [ $code -eq 255 ]; then '
    'echo "ssh_error=$(echo "$out" | tail -n 3 | tr "\\n" " ")"; exit 0; fi; '
    'echo "node_exit=$code"; '
    'echo "$out" | grep "^[a-z_]*=" | sed "s/^/node_/"; '
    'echo "node_output=$(echo "$out" | grep -v "^[a-z_]*=" | tail -n 3 | tr "\\n" " ")"'
)

# Prints the master's public key (created if needed) and its addresses.
KEY_SCRIPT = (
    "# airconstruct-cluster-key\n" + _PROLOGUE +
    'echo "key=$(cat "$key.pub")"; echo "ips=$(hostname -I 2>/dev/null)"; '
    'echo "user=$(id -un)"'
)


# --------------------------------------------------------------------------- checks


@dataclass
class HostCheck:
    """Result of testing one node from the master."""

    ok: bool
    message: str  # one line, in French, for the interface
    details: dict = field(default_factory=dict)
    cores: int | None = None  # cores the node reports
    #: OpenFOAM is missing on the node or is another version: install_openfoam can fix it
    installable: bool = False


def parse_check(text: str, host: Host) -> HostCheck:
    info: dict[str, str] = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep and re.fullmatch(r"[a-z_]+", k):
            info[k] = v.strip()
    if "ssh_error" in info or info.get("ssh") != "ok":
        err = info.get("ssh_error", "")
        if not err:
            return HostCheck(False, "SSH : la connexion a échoué sans message d'erreur "
                             "(vérifiez l'adresse, le port et l'utilisateur)", info)
        if "Permission denied" in err:
            why = ("connexion refusée : la clé de cet ordinateur n'est pas dans "
                   "~/.ssh/authorized_keys sur la machine distante")
        elif re.search(r"Connection refused", err):
            why = "aucun serveur SSH ne répond sur ce port (sshd lancé ? bon port ?)"
        elif re.search(r"timed out|No route to host|Network is unreachable", err):
            why = "machine injoignable (adresse, réseau ou pare-feu)"
        elif re.search(r"Could not resolve|Name or service not known", err):
            why = "nom de machine inconnu, essayez son adresse IP"
        elif re.search(r"REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification", err):
            why = "la clé de la machine distante a changé (supprimez-la de ~/.ssh/known_hosts)"
        else:
            why = err or "échec de la connexion SSH"
        return HostCheck(False, f"SSH : {why}", info)
    shell = info.get("node_shell")
    if shell is not None and "airconstruct-shell:Linux" not in shell:
        return HostCheck(False, f"{host.name} : {WINDOWS_SHELL_HELP}", info)
    if "node_host" in info and "node_sourced" not in info and info.get("node_bashrc"):
        return HostCheck(False, f"{host.name} : le shell s'est arrêté en chargeant "
                         f"{info['node_bashrc']} (bashrc d'OpenFOAM) ; essayez-le à la main "
                         "sur la machine avec « bash -c '. <ce fichier>; echo ok' »", info)
    probed = ("node_host", "node_cores", "node_writable", "node_mpi", "node_solver")
    if not any(k in info for k in probed):  # connected, but the probe printed nothing
        out = info.get("node_output", "").strip()
        return HostCheck(False, f"{host.name} : le test n'a rien renvoyé (code "
                         f"{info.get('node_exit', '?')})" + (f" : {out}" if out else ""), info)
    cores = None
    try:
        cores = int(info.get("node_cores", ""))
    except ValueError:
        pass
    problems = []
    lv, nv = info.get("local_version", ""), info.get("node_version", "")
    installable = False
    if not info.get("node_solver"):
        problems.append("OpenFOAM (chtMultiRegionSimpleFoam) introuvable")
        installable = True
    elif lv and nv and lv != nv:
        problems.append(f"OpenFOAM {nv} au lieu de {lv} sur cet ordinateur")
        installable = True
    lm, nm = info.get("local_mpi", ""), info.get("node_mpi", "")
    if not lm:
        problems.append("Open MPI (mpirun) introuvable sur cet ordinateur : "
                        "sudo apt-get install -y openmpi-bin")
    if not nm:
        problems.append("Open MPI (mpirun) introuvable")
    elif lm and _mpi_version(lm) and _mpi_version(nm) != _mpi_version(lm):
        problems.append(f"{nm} au lieu de {lm}")
    if info.get("node_writable") != "1":
        problems.append(f"impossible d'écrire dans ~/{NODE_ROOT}")
    if cores is not None and host.slots > cores:
        problems.append(f"{host.slots} cœurs demandés, la machine en a {cores}")
    name = info.get("node_host", host.address)
    if problems:
        return HostCheck(False, f"{name} : " + " ; ".join(problems), info, cores, installable)
    return HostCheck(True, f"{name} prête : OpenFOAM {nv or '?'}, {cores or '?'} cœurs", info,
                     cores)


def _mpi_version(line: str) -> str:
    m = re.search(r"(\d+\.\d+)", line)
    return m.group(1) if m else ""


def run_script(backend, argv: list[str], timeout: float = 60) -> tuple[int, str]:
    """Run a standalone command (no case directory) through the backend. Returns
    (exit code, output)."""
    if hasattr(backend, "_call"):  # WslBackend
        from .wsl import _decode

        proc = backend._call(argv, check=False)
        return proc.returncode, _decode(proc.stdout) + _decode(proc.stderr)
    full = backend._argv(argv) if hasattr(backend, "_argv") else argv
    try:
        proc = subprocess.run(full, capture_output=True, text=True, timeout=timeout, check=False,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return proc.returncode, proc.stdout + proc.stderr


def check_host(host: Host, backend=None, config: ClusterConfig | None = None) -> HostCheck:
    """Connect to `host` from this computer and check it can take part in a run."""
    problem = host.problem()
    if problem:
        return HostCheck(False, problem)
    if backend is None:
        from .runner import detect_backend

        backend = detect_backend()
    cfg = ClusterConfig(enabled=True, hosts=[Host(**{**asdict(host), "enabled": True})],
                        network=config.network if config else "")
    try:
        code, out = run_script(backend, ["bash", "-c", TEST_SCRIPT, "airconstruct-cluster-test",
                                         cfg.ssh_config(), host.address, host.foam_bashrc])
    except Exception as e:  # noqa: BLE001 - shown to the user
        return HostCheck(False, f"test impossible : {e}")
    if code != 0 and "ssh=" not in out and "ssh_error=" not in out:
        return HostCheck(False, f"test impossible : {out.strip()[-200:]}")
    return parse_check(out, host)


@dataclass
class MasterInfo:
    public_key: str = ""
    addresses: list[str] = field(default_factory=list)
    user: str = ""
    error: str = ""


def master_info(backend=None) -> MasterInfo:
    """This computer's SSH public key for the nodes (created if needed) and addresses."""
    if backend is None:
        from .runner import detect_backend

        backend = detect_backend()
    try:
        code, out = run_script(backend, ["bash", "-c", KEY_SCRIPT, "airconstruct-cluster-key",
                                         ClusterConfig().ssh_config()])
    except Exception as e:  # noqa: BLE001
        return MasterInfo(error=str(e))
    info = MasterInfo()
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k == "key":
            info.public_key = v.strip()
        elif k == "ips":
            info.addresses = [a for a in v.split() if ":" not in a]
        elif k == "user":
            info.user = v.strip()
    if not info.public_key:
        info.error = out.strip()[-300:] or f"exit {code}"
    return info


# --------------------------------------------------------------------------- install


def openfoam_package(version: str = "") -> tuple[str, str]:
    """(apt package, etc/bashrc) of the openfoam.com release `version` ("v2406"), the
    one this computer runs; the version Air-Construct installs when unknown."""
    from .foam_setup import OPENFOAM_PACKAGE

    m = re.fullmatch(r"v?(\d{4})", (version or "").strip())
    num = m.group(1) if m else re.search(r"\d{4}", OPENFOAM_PACKAGE).group(0)
    return f"openfoam{num}-default", f"/usr/lib/openfoam/openfoam{num}/etc/bashrc"


def install_script(version: str = "") -> str:
    """The script the local installation runs (foam_setup.INSTALL_SCRIPT), for the
    openfoam.com release `version`. Also installs Open MPI's tools explicitly."""
    from .foam_setup import INSTALL_SCRIPT, OPENFOAM_PACKAGE

    package, _ = openfoam_package(version)
    return INSTALL_SCRIPT.replace(OPENFOAM_PACKAGE, package).replace(
        f"apt-get install -y {package}\n", f"apt-get install -y {package} openmpi-bin\n")


# $1 ssh config, $2 address, $3 base64 of the install script. stdin: the node's sudo
# password (one line, possibly empty). Runs the script as root on the node.
REMOTE_INSTALL_SCRIPT = (
    "# airconstruct-cluster-install\n" + _PROLOGUE +
    'h="$1"; s="$2"; echo "== airconstruct: connecting to $h"; ' + _SHELL_CHECK +
    'if [ $code -eq 255 ]; then echo "$shell"; echo "airconstruct: ssh failed"; exit 5; fi; '
    'case "$shell" in *airconstruct-shell:Linux*) ;; *) echo "$shell"; '
    'echo "airconstruct: not a Linux shell"; exit 4;; esac; '
    'echo "== airconstruct: connected, running sudo"; '
    'node "$h" "if [ \\$(id -u) = 0 ]; then bash -c \\"\\$(echo $s | base64 -d)\\"; '
    'elif ! command -v sudo >/dev/null 2>&1; then echo \'airconstruct: sudo not found\'; '
    'exit 6; else sudo -S bash -c \\"\\$(echo $s | base64 -d)\\"; fi" 2>&1'
)

#: what sudo (classic sudo and sudo-rs, the default on recent Ubuntu) prints when the
#: password is wrong, missing or the user may not use sudo
SUDO_REFUSED = (
    r"incorrect password|Sorry, try again|no password was provided|password is required|"
    r"not in the sudoers|incorrect authentication attempt|Authentication failed|"
    r"authentication failure|Maximum \d+ incorrect|is not allowed to run sudo|"
    r"a terminal is required"
)

#: progress markers of foam_setup.INSTALL_SCRIPT -> fraction done
INSTALL_MARKERS = {"connecting": 0.0, "connected": 0.02, "step 1/4": 0.05, "step 2/4": 0.15, "step 3/4": 0.25, "step 4/4": 0.35,
                   "done": 1.0}


@dataclass
class InstallResult:
    ok: bool
    message: str  # in French, for the interface
    foam_bashrc: str = ""  # bashrc to use on the node (set it on the Host)


#: an installation that prints nothing for this long is stuck (e.g. waiting for input)
INSTALL_IDLE_TIMEOUT_S = 30 * 60
IDLE_TIMEOUT_CODE = 124


def stream_script(backend, argv: list[str], stdin_text: str,
                  on_line: Callable[[str], None] | None = None,
                  idle_timeout: float | None = None) -> int:
    """Run a standalone command through the backend, feeding stdin_text (never logged)
    and streaming its output lines. Killed (exit IDLE_TIMEOUT_CODE) when it prints
    nothing for idle_timeout seconds."""
    import threading
    import time

    if hasattr(backend, "_base"):  # WslBackend
        cmd, env = backend._base() + argv, backend._env()
        flags = backend._flags()
    else:
        cmd = backend._argv(argv) if hasattr(backend, "_argv") else argv
        env, flags = None, 0
    posix = os.name == "posix"
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, env=env, creationflags=flags,
                            start_new_session=posix)
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(stdin_text.encode())
        proc.stdin.close()
    except OSError:
        pass
    last = [time.monotonic()]
    timed_out = threading.Event()
    done = threading.Event()

    def watchdog() -> None:
        while not done.wait(min(5.0, idle_timeout / 4)):
            if time.monotonic() - last[0] > idle_timeout:
                timed_out.set()
                try:  # the whole group: a child left holding the pipe would block reading
                    if posix:
                        os.killpg(proc.pid, 9)
                    else:
                        proc.kill()
                except OSError:
                    pass
                return

    if idle_timeout:
        threading.Thread(target=watchdog, daemon=True).start()
    try:
        for raw in proc.stdout:
            last[0] = time.monotonic()
            if on_line:
                on_line(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        code = proc.wait()
    finally:
        done.set()
    return IDLE_TIMEOUT_CODE if timed_out.is_set() else code


def install_openfoam(host: Host, password: str = "", version: str = "", backend=None,
                     on_line: Callable[[str], None] | None = None,
                     on_progress: Callable[[float], None] | None = None) -> InstallResult:
    """Install on `host`, over SSH, the OpenFOAM release this computer runs (`version`,
    e.g. "v2406"), the way Air-Construct installs it locally (openfoam.com apt
    repository). Needs a Debian/Ubuntu node (or Ubuntu in WSL) and the sudo password of
    the SSH user (empty if sudo needs none, or if the user is root). The password goes
    to sudo through stdin only."""
    import base64

    problem = host.problem()
    if problem:
        return InstallResult(False, problem)
    if backend is None:
        from .runner import detect_backend

        backend = detect_backend()
    package, bashrc = openfoam_package(version)
    script = base64.b64encode(install_script(version).encode()).decode()
    cfg = ClusterConfig(enabled=True, hosts=[Host(**{**asdict(host), "enabled": True})])
    tail: list[str] = []

    def line(text: str) -> None:
        tail.append(text)
        del tail[:-8]
        for marker, frac in INSTALL_MARKERS.items():
            if f"airconstruct: {marker}" in text and on_progress:
                on_progress(frac)
        if on_line:
            on_line(text)

    try:
        code = stream_script(backend, ["bash", "-c", REMOTE_INSTALL_SCRIPT,
                                       "airconstruct-cluster-install", cfg.ssh_config(),
                                       host.address, script], password + "\n", line,
                            idle_timeout=INSTALL_IDLE_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001 - shown to the user
        return InstallResult(False, f"installation impossible : {e}")
    text = "\n".join(tail)
    if code == 0:
        return InstallResult(True, f"OpenFOAM installé ({package})", bashrc)
    if code == IDLE_TIMEOUT_CODE:
        why = (f"plus aucune nouvelle de la machine depuis {INSTALL_IDLE_TIMEOUT_S // 60} min, "
               "installation interrompue (voir le journal)")
    elif code == 4 or "airconstruct: not a Linux shell" in text:
        why = WINDOWS_SHELL_HELP
    elif code == 6 or "airconstruct: sudo not found" in text:
        why = "sudo n'est pas installé sur cette machine (connectez-vous en root, ou installez sudo)"
    elif re.search(SUDO_REFUSED, text, re.IGNORECASE):
        why = ("mot de passe sudo refusé (ou cet utilisateur n'a pas le droit "
               "d'utiliser sudo)")
    elif code == 3 or "apt-get not found" in text:
        why = "cette machine n'utilise pas apt-get (Debian ou Ubuntu nécessaire)"
    elif code == 5 or re.search(r"Permission denied \(|Connection refused|timed out|No route",
                                text):
        why = "connexion SSH impossible, testez d'abord la machine"
    else:
        last = next((t for t in reversed(tail) if t.strip()), "")
        why = f"échec (code {code})" + (f" : {last}" if last else "")
    return InstallResult(False, f"Installation d'OpenFOAM : {why}")


def authorize_command(public_key: str) -> str:
    """Command to run on a node to let this computer in."""
    return ("mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo " + shlex.quote(public_key)
            + " >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys")


NODE_SETUP_GUIDE = """\
Préparer un ordinateur qui aide aux calculs (à faire une fois par machine)

1. Linux : Ubuntu ou Debian (sous Windows : Ubuntu dans WSL2). OpenFOAM peut être
   installé depuis cette fenêtre : une fois la machine ajoutée et testée, « Installer
   OpenFOAM » y installe la même version que sur cet ordinateur (il faut le mot de
   passe Linux de l'utilisateur, pour sudo).

2. Installer le serveur SSH (dans Ubuntu / WSL) :
       sudo apt-get install -y openssh-server
   Sous Windows, utiliser le port 2222 pour ne pas gêner le SSH de Windows :
       echo "Port 2222" | sudo tee /etc/ssh/sshd_config.d/airconstruct.conf
       sudo systemctl enable --now ssh   (ou : sudo service ssh start)

3. Autoriser cet ordinateur : coller dans le terminal Ubuntu de la machine la commande
   « Autoriser cet ordinateur » affichée plus haut.

4. Sous Windows uniquement, rendre WSL joignable sur le réseau (dans PowerShell) :
   a) mode réseau « mirrored » (Windows 11 22H2 ou plus récent) :
       Add-Content "$env:USERPROFILE\\.wslconfig" "`n[wsl2]`nnetworkingMode=mirrored"
       wsl --shutdown
   b) ouvrir les ports SSH et MPI (PowerShell en administrateur) :
       New-NetFirewallHyperVRule -Name AirConstruct -DisplayName "Air-Construct" `
         -Direction Inbound -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' `
         -Protocol TCP -LocalPorts 2222,50000-50199
   Faire de même (4a et 4b) sur cet ordinateur-ci s'il est sous Windows : les
   machines distantes doivent aussi pouvoir le joindre.

5. Ajouter la machine ci-dessous (adresse IP, utilisateur Linux, port), puis « Tester ».

Conseils : un réseau filaire (Ethernet) est fortement recommandé, le Wi-Fi ralentit
beaucoup les échanges. Le gain est réel pour les grands maillages (plusieurs centaines
de milliers de mailles) ; pour un petit modèle, les cœurs de cet ordinateur suffisent.
Pendant le calcul, les machines distantes doivent rester allumées et connectées.
"""
