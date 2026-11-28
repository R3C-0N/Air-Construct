"""Spreading a run over several computers (cluster.py), without OpenFOAM or a network:
a fake `ssh` runs the remote commands locally, each node's $HOME being a directory."""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_case import EXAMPLE
from test_runner_phases import FakeSolver

from airconstruct.case import Case
from airconstruct.cluster import (
    NODE_ROOT,
    ClusterConfig,
    Host,
    HostCheck,
    authorize_command,
    check_host,
    install_openfoam,
    install_script,
    openfoam_package,
    parse_check,
)
from airconstruct.runner import LocalBackend, run_case

# The scripts run in Linux (on Windows: inside WSL, through WslBackend). The fake ssh,
# sudo and mpirun below are bash scripts on PATH; on Windows "bash" is WSL's launcher,
# which cannot run them, so the tests that run the scripts (fixture `net`) need a POSIX
# host. The others run everywhere.
POSIX = not sys.platform.startswith("win") and bool(shutil.which("bash") and shutil.which("tar"))

FAKE_SSH = r"""#!/usr/bin/env bash
# fake ssh: ssh [-F cfg] [-o x] [-p n] host cmd... -> run cmd with HOME=$FAKE_NODES/host
echo "$*" >> "$FAKE_NODES/ssh.log"
while [ $# -gt 0 ]; do
  case "$1" in -F|-o|-p|-i|-l) shift 2;; -*) shift;; *) break;; esac
done
h="$1"; shift
if [ -n "$FAKE_SSH_FAIL" ]; then echo "$FAKE_SSH_FAIL" >&2; exit 255; fi
# Windows' own OpenSSH server (cmd.exe): no POSIX shell behind it
if [ -n "$FAKE_SSH_WINDOWS" ]; then echo "The system cannot find the path specified."; exit 1; fi
mkdir -p "$FAKE_NODES/$h"
# the node user's login shell runs the command (FAKE_SSH_SHELL=fish: not a POSIX shell)
HOME="$FAKE_NODES/$h" exec "${FAKE_SSH_SHELL:-bash}" -c "$*"
"""

FAKE_SUDO = r"""#!/usr/bin/env bash
# fake sudo -S [-p prompt] cmd...: checks the password read on stdin
[ "$1" = "-S" ] || exit 9
shift
if [ "$1" = "-p" ]; then shift 2; fi
printf "[sudo] password for %s: " "$(/usr/bin/id -un)" >&2
read -r pw
if [ "$pw" != "$FAKE_SUDO_PW" ]; then
  if [ -n "$FAKE_SUDO_RS" ]; then  # sudo-rs (recent Ubuntu)
    echo "sudo: Authentication failed, try again." >&2
    echo "sudo-rs: Maximum 3 incorrect authentication attempts" >&2
  else
    echo "sudo: 1 incorrect password attempt" >&2
  fi
  exit 1
fi
echo "sudo ok"
exec "$@"
"""

FAKE_ID = r"""#!/usr/bin/env bash
# nodes log in as an ordinary user, even when the tests run as root
if [ "$1" = "-u" ]; then echo 1000; else exec /usr/bin/id "$@"; fi
"""

FAKE_APT = r"""#!/usr/bin/env bash
echo "apt-get $*" >> "$HOME/apt.log"
"""

FAKE_CURL = r"""#!/usr/bin/env bash
echo 'echo repository added'
"""

FAKE_MPIRUN = r"""#!/usr/bin/env bash
if [ "$1" = "--version" ]; then echo "mpirun (Open MPI) 4.1.6"; exit 0; fi
python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "$@" > "$FAKE_NODES/mpirun.json"
"""


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def net(tmp_path, monkeypatch):
    """Fake ssh/mpirun on PATH; returns the directory holding the nodes' homes."""
    if not POSIX:
        pytest.skip("runs the cluster's bash scripts: needs a POSIX host with bash and tar")
    bin_dir, nodes, home = tmp_path / "bin", tmp_path / "nodes", tmp_path / "master"
    for d in (bin_dir, nodes, home):
        d.mkdir()
    _exe(bin_dir / "ssh", FAKE_SSH)
    _exe(bin_dir / "mpirun", FAKE_MPIRUN)
    _exe(bin_dir / "sudo", FAKE_SUDO)
    _exe(bin_dir / "apt-get", FAKE_APT)
    _exe(bin_dir / "curl", FAKE_CURL)
    _exe(bin_dir / "id", FAKE_ID)
    monkeypatch.setenv("FAKE_SUDO_PW", "secret")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NODES", str(nodes))
    monkeypatch.setenv("HOME", str(home))
    for var in ("FAKE_SSH_FAIL", "FAKE_SSH_WINDOWS", "FAKE_SUDO_RS", "FAKE_SSH_SHELL"):
        monkeypatch.delenv(var, raising=False)
    return nodes


def _config(*slots: int) -> ClusterConfig:
    hosts = [Host(address=f"10.0.0.{i + 2}", user="mat", port=2222, slots=s)
             for i, s in enumerate(slots)]
    return ClusterConfig(enabled=True, hosts=hosts)


def _run(argv, cwd) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = LocalBackend(bashrc="").run(argv, cwd, lines.append)
    return code, lines


def _fake_case(root: Path, n: int) -> Path:
    case = root / "box-1234"
    for rel in ("system/controlDict", "system/air/fvSolution", "constant/regionProperties",
                "constant/air/thermophysicalProperties", "constant/air/polyMesh/points"):
        (case / rel).parent.mkdir(parents=True, exist_ok=True)
        (case / rel).write_text(rel)
    for i in range(n):
        p = case / f"processor{i}" / "0" / "air"
        p.mkdir(parents=True)
        (p / "T").write_text(f"T of {i}")
    return case


# --------------------------------------------------------------------------- config


def test_layout_hostfile_and_slots():
    cfg = _config(4, 2)
    cfg.hosts.append(Host(address="10.0.0.9", slots=8, enabled=False))
    assert cfg.total_slots(3) == 9
    layout = cfg.layout(3)
    assert layout[0] == (None, [0, 1, 2])
    assert [p for _, p in layout[1:]] == [[3, 4, 5, 6], [7, 8]]
    assert cfg.hostfile(3) == "localhost slots=3\n10.0.0.2 slots=4\n10.0.0.3 slots=2\n"
    ssh = cfg.ssh_config()
    assert "Host 10.0.0.2\n  Port 2222\n  User mat" in ssh and "10.0.0.9" not in ssh
    assert "BatchMode yes" in ssh


def test_disabled_or_empty_config_is_inactive():
    assert not ClusterConfig().active()
    cfg = _config(4)
    cfg.enabled = False
    assert not cfg.active() and cfg.total_slots(2) == 2


def test_save_load_roundtrip(tmp_path):
    cfg = _config(4)
    cfg.network = "192.168.1.0/24"
    path = tmp_path / "cluster.json"
    cfg.save(path)
    back = ClusterConfig.load(path)
    assert back == cfg
    assert ClusterConfig.load(tmp_path / "missing.json") == ClusterConfig()
    path.write_text(json.dumps({"enabled": True, "hosts": [{"address": "a", "junk": 1}, {}]}))
    assert ClusterConfig.load(path).hosts == [Host(address="a")]


def test_host_validation():
    assert Host(address="192.168.1.20").problem() is None
    assert Host(address="pc-salon.local", user="mat.d").problem() is None
    assert Host(address="a; rm -rf /").problem()
    assert Host(address="a", user="x y").problem()
    assert Host(address="a", port=0).problem()
    assert Host(address="a", slots=0).problem()
    assert Host(address="a", foam_bashrc="/opt/x'; ls").problem()
    assert Host(address="a", foam_bashrc="~/OpenFOAM/OpenFOAM-v2406/etc/bashrc").problem() is None
    bad = ClusterConfig(enabled=True, hosts=[Host(address="bad host")])
    assert bad.problem() and not bad.active()
    assert ClusterConfig(network="eth0; ls").problem()


def test_authorize_command_quotes_key():
    cmd = authorize_command("ssh-ed25519 AAAA airconstruct@pc")
    assert "'ssh-ed25519 AAAA airconstruct@pc' >> ~/.ssh/authorized_keys" in cmd


# --------------------------------------------------------------------------- scripts


def test_sync_copies_each_node_its_processors(tmp_path, net):
    case = _fake_case(tmp_path, 5)
    cfg = _config(2, 1)
    code, lines = _run(cfg.sync_argv(2), case)
    assert code == 0, lines
    a = net / "10.0.0.2" / NODE_ROOT / case.name
    b = net / "10.0.0.3" / NODE_ROOT / case.name
    assert sorted(p.name for p in a.glob("processor*")) == ["processor2", "processor3"]
    assert sorted(p.name for p in b.glob("processor*")) == ["processor4"]
    assert (a / "system/air/fvSolution").exists()
    assert (a / "constant/air/thermophysicalProperties").exists()
    assert not (a / "constant/air/polyMesh").exists()  # the processors carry their mesh
    roots = (case / ".cluster/roots").read_text()
    assert roots == f'( "{tmp_path}" "{a}" "{a}" "{b}" )'
    assert (case / ".cluster/hostfile").read_text() == cfg.hostfile(2)
    assert "Host 10.0.0.2" in (tmp_path / "master/.cache/airconstruct/cluster/ssh_config").read_text()
    assert all("-F" in line for line in (net / "ssh.log").read_text().splitlines())

    # between phases only system/ is sent again
    (case / "system/controlDict").write_text("phase 2")
    (a / "processor2/100").mkdir()
    code, lines = _run(cfg.sync_argv(2, full=False), case)
    assert code == 0, lines
    assert (a / "system/controlDict").read_text() == "phase 2"
    assert (a / "processor2/100").is_dir()  # the node's results are kept


def test_gather_brings_processors_back_and_clean_removes_copies(tmp_path, net):
    case = _fake_case(tmp_path, 3)
    cfg = _config(1)
    assert _run(cfg.sync_argv(2), case)[0] == 0
    node_case = net / "10.0.0.2" / NODE_ROOT / case.name
    (node_case / "processor2/150/air").mkdir(parents=True)
    (node_case / "processor2/150/air/T").write_text("new T")
    code, lines = _run(cfg.gather_argv(2), case)
    assert code == 0, lines
    assert (case / "processor2/150/air/T").read_text() == "new T"
    assert (case / "processor0/0/air/T").read_text() == "T of 0"  # local ranks untouched
    assert not (case / ".cluster/gather.tar").exists()
    assert _run(cfg.clean_argv(2), case)[0] == 0
    assert not node_case.exists()


def test_unreachable_node_fails_sync(tmp_path, net, monkeypatch):
    case = _fake_case(tmp_path, 2)
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host 10.0.0.2 port 2222: Connection refused")
    code, lines = _run(_config(1).sync_argv(1), case)
    assert code != 0
    assert any("Connection refused" in line for line in lines)
    assert _run(_config(1).clean_argv(1), case)[0] == 0  # cleaning never fails


def test_solve_runs_mpirun_over_the_hostfile_with_roots(tmp_path, net):
    case = _fake_case(tmp_path, 3)
    cfg = _config(1)
    cfg.network = "192.168.1.0/24"
    assert _run(cfg.sync_argv(2), case)[0] == 0
    argv = cfg.solve_argv(2, ["chtMultiRegionSimpleFoam", "-parallel"]) + ["-opt-switch", "x=1"]
    code, lines = _run(argv, case)
    assert code == 0, lines
    args = json.loads((net / "mpirun.json").read_text())
    assert args[:6] == ["-np", "3", "--hostfile", ".cluster/hostfile", "--map-by", "slot"]
    i = args.index("plm_rsh_agent")
    assert args[i + 1] == f"{tmp_path}/master/.cache/airconstruct/cluster/ssh-agent"
    assert args[args.index("btl_tcp_if_include") + 1] == "192.168.1.0/24"
    k = args.index("bash")
    assert args[k + 1] == "-c"
    assert args[k + 3:k + 7] == ["chtMultiRegionSimpleFoam", "-parallel", "-opt-switch", "x=1"]
    assert args[k + 7] == "-roots" and args[k + 8] == (case / ".cluster/roots").read_text()


def test_rank_wrapper_sources_the_node_bashrc(tmp_path, net):
    """The program mpirun starts on a node loads that node's OpenFOAM, then the solver."""
    from airconstruct.cluster import RANK_WRAPPER

    node_home = net / "n1"
    rc = node_home / "foam" / "bashrc"
    rc.parent.mkdir(parents=True)
    rc.write_text("export FOAM_OK=yes\n")
    (node_home / NODE_ROOT).mkdir(parents=True)
    (node_home / NODE_ROOT / "foam_bashrc").write_text(str(rc))
    out = subprocess.run(["bash", "-c", RANK_WRAPPER, "bash", "-c", 'echo "$FOAM_OK $0"', "x"],
                         capture_output=True, text=True, env={**os.environ, "HOME": str(node_home)},
                         check=False)
    assert out.stdout.strip() == "yes x"


def test_host_check_without_openfoam_on_the_node(net):
    res = check_host(Host(address="10.0.0.5", slots=1), LocalBackend(bashrc=""))
    assert isinstance(res, HostCheck)
    assert not res.ok and "OpenFOAM" in res.message
    assert res.details.get("node_writable") == "1"
    assert res.details.get("node_mpi", "").startswith("mpirun (Open MPI)")


def test_host_check_reports_ssh_refusal(net, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_FAIL", "mat@10.0.0.5: Permission denied (publickey).")
    res = check_host(Host(address="10.0.0.5"), LocalBackend(bashrc=""))
    assert not res.ok and "authorized_keys" in res.message


def test_parse_check_versions():
    good = ("local_version=v2406\nlocal_mpi=mpirun (Open MPI) 4.1.6\nssh=ok\nnode_host=pc2\n"
            "node_cores=8\nnode_version=v2406\nnode_solver=/usr/bin/chtMultiRegionSimpleFoam\n"
            "node_mpi=mpirun (Open MPI) 4.1.2\nnode_writable=1\n")
    res = parse_check(good, Host(address="pc2", slots=6))
    assert res.ok and res.cores == 8 and "pc2 prête" in res.message
    res = parse_check(good.replace("node_version=v2406", "node_version=v2312"),
                      Host(address="pc2", slots=10))
    assert not res.ok and "v2312" in res.message and "10 cœurs" in res.message
    res = parse_check(good.replace("4.1.2", "5.0.3"), Host(address="pc2"))
    assert not res.ok and "5.0.3" in res.message


# --------------------------------------------------------------------------- runner


class ClusterSolver(FakeSolver):
    def __init__(self):
        super().__init__()
        self.commands: list[list[str]] = []

    def run(self, argv, cwd, on_line=None):
        self.commands.append(list(argv))
        code = super().run(argv, cwd, on_line)
        if "chtMultiRegionSimpleFoam" in argv:  # the iteration the solver wrote
            out = Path(cwd) / "processor0" / str(self.it)
            out.mkdir(parents=True, exist_ok=True)
            (out / "T").write_text("T")
        return code


def test_run_case_spreads_the_solver_over_the_cluster(tmp_path):
    case = Case.load(EXAMPLE)
    case.solver.iterations = 300
    case.solver.cores = 2
    backend = ClusterSolver()
    res = run_case(case, tmp_path, backend, cluster=_config(3))
    assert res.success
    names = [c[3] if c[:2] == ["bash", "-c"] else c[0] for c in backend.commands]
    first = names.index("airconstruct-cluster-sync")
    assert names[first - 1] == "decomposePar"
    solves = [i for i, c in enumerate(backend.commands) if "chtMultiRegionSimpleFoam" in c]
    # every solver launch follows a sync; only the first one sends the whole case
    assert all(names[i - 1] == "airconstruct-cluster-sync" for i in solves)
    modes = [backend.commands[i - 1][7] for i in solves]
    assert modes[0] == "full" and set(modes[1:]) == {"system"}
    assert names[-3:] == ["airconstruct-cluster-gather", "reconstructPar",
                          "airconstruct-cluster-clean"]
    solve = backend.commands[solves[0]]
    assert solve[3] == "airconstruct-cluster-solve" and "5" in solve  # -np 5 = 2 here + 3
    decomp = (res.case_dir / "system/decomposeParDict").read_text()
    assert "numberOfSubdomains 5;" in decomp
    assert Case.load(res.case_dir / "case.yaml").solver.cores == 2  # saved as entered


def test_inactive_cluster_changes_nothing(tmp_path):
    case = Case.load(EXAMPLE)
    case.solver.iterations = 200
    backend = ClusterSolver()
    assert run_case(case, tmp_path, backend, cluster=ClusterConfig()).success
    assert not any(c[:2] == ["bash", "-c"] for c in backend.commands)


# --------------------------------------------------------------------------- install


def test_openfoam_package_follows_the_local_version():
    assert openfoam_package("v2312") == ("openfoam2312-default",
                                         "/usr/lib/openfoam/openfoam2312/etc/bashrc")
    assert openfoam_package("")[0] == "openfoam2406-default"
    script = install_script("v2312")
    assert "apt-get install -y openfoam2312-default openmpi-bin" in script
    assert "2406" not in script


def test_install_openfoam_on_a_node_with_sudo(net):
    lines, progress = [], []
    res = install_openfoam(Host(address="10.0.0.7", user="mat"), "secret", "v2312",
                           LocalBackend(bashrc=""), lines.append, progress.append)
    assert res.ok, lines
    assert res.foam_bashrc == "/usr/lib/openfoam/openfoam2312/etc/bashrc"
    assert progress[-1] == 1.0 and progress == sorted(progress)
    assert any("connected" in line for line in lines)
    assert any("step 4/4 openfoam2312-default" in line for line in lines)
    apt = (net / "10.0.0.7" / "apt.log").read_text()
    assert "install -y openfoam2312-default openmpi-bin" in apt
    assert "secret" not in "\n".join(lines)  # the password is never echoed
    assert "secret" not in (net / "ssh.log").read_text()


def test_install_openfoam_wrong_password(net):
    res = install_openfoam(Host(address="10.0.0.7"), "nope", "v2406", LocalBackend(bashrc=""))
    assert not res.ok and "mot de passe sudo refusé" in res.message
    assert not (net / "10.0.0.7" / "apt.log").exists()


def test_missing_or_other_openfoam_is_installable():
    base = ("local_version=v2406\nlocal_mpi=mpirun (Open MPI) 4.1.6\nssh=ok\nnode_cores=8\n"
            "node_mpi=mpirun (Open MPI) 4.1.6\nnode_writable=1\n")
    assert parse_check(base, Host(address="a")).installable
    other = base + "node_version=v2312\nnode_solver=/x\n"
    assert parse_check(other, Host(address="a")).installable
    same = base + "node_version=v2406\nnode_solver=/x\n"
    assert not parse_check(same, Host(address="a")).installable


def test_install_openfoam_wrong_password_with_sudo_rs(net, monkeypatch):
    monkeypatch.setenv("FAKE_SUDO_RS", "1")
    lines = []
    res = install_openfoam(Host(address="10.0.0.7"), "nope", "v2406", LocalBackend(bashrc=""),
                           lines.append)
    assert not res.ok and "mot de passe sudo refusé" in res.message
    assert any("Authentication failed" in line for line in lines)  # shown in the log


def test_windows_ssh_server_is_explained(net, monkeypatch):
    """Port 22 of a Windows PC reaches Windows' OpenSSH (cmd.exe), not Ubuntu in WSL."""
    monkeypatch.setenv("FAKE_SSH_WINDOWS", "1")
    res = check_host(Host(address="10.0.0.8", port=22), LocalBackend(bashrc=""))
    assert not res.ok and "serveur SSH de Windows" in res.message and "2222" in res.message
    assert not res.installable
    res = install_openfoam(Host(address="10.0.0.8", port=22), "secret", "v2406",
                           LocalBackend(bashrc=""))
    assert not res.ok and "serveur SSH de Windows" in res.message
    assert not (net / "10.0.0.8" / "apt.log").exists()


def test_stream_script_stops_a_silent_command():
    from airconstruct.cluster import IDLE_TIMEOUT_CODE, stream_script

    if not POSIX:
        pytest.skip("needs a POSIX shell")
    lines = []
    code = stream_script(LocalBackend(bashrc=""), ["sh", "-c", "echo start; sleep 30"], "",
                         lines.append, idle_timeout=0.5)
    assert code == IDLE_TIMEOUT_CODE and lines == ["start"]


def test_host_check_with_openfoam_whose_bashrc_reads_stdin(net):
    """Sourcing OpenFOAM's bashrc on the node used to swallow the rest of a probe sent on
    stdin ("bash -s"): the test then failed with an empty SSH error."""
    home = net / "10.0.0.9"
    etc = home / "OpenFOAM" / "OpenFOAM-v2406" / "etc"
    bin_dir = home / "OpenFOAM" / "bin"
    etc.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    _exe(bin_dir / "chtMultiRegionSimpleFoam", "#!/bin/sh\n")
    (etc / "bashrc").write_text(
        "cat >/dev/null\n"  # reads stdin, as some setups do
        "export WM_PROJECT_VERSION=v2406\n"
        f'export PATH="{bin_dir}:$PATH"\n')
    res = check_host(Host(address="10.0.0.9", slots=1), LocalBackend(bashrc=""))
    assert res.details.get("node_version") == "v2406", res.details
    assert res.ok, res.message


def test_empty_ssh_error_is_explained():
    res = parse_check("local_version=v2406\nssh_error=\n", Host(address="a"))
    assert not res.ok and "sans message" in res.message and "local_" not in res.message
    res = parse_check("ssh=ok\nnode_shell=airconstruct-shell:Linux %OS%\nnode_exit=1\n"
                      "node_output=bash: line 1: oops\n", Host(address="a"))
    assert not res.ok and "rien renvoyé (code 1) : bash: line 1: oops" in res.message


def test_missing_local_mpirun_is_reported():
    text = ("local_version=v2406\nlocal_mpi=\nssh=ok\nnode_host=pc2\nnode_cores=8\n"
            "node_version=v2406\nnode_solver=/x\nnode_mpi=mpirun (Open MPI) 4.1.6\n"
            "node_writable=1\n")
    res = parse_check(text, Host(address="pc2"))
    assert not res.ok and "sur cet ordinateur" in res.message and "openmpi-bin" in res.message


def test_host_check_when_the_openfoam_bashrc_ends_the_shell(net):
    etc = net / "10.0.0.10" / "OpenFOAM" / "OpenFOAM-v2406" / "etc"
    etc.mkdir(parents=True)
    (etc / "bashrc").write_text("exit 1\n")
    res = check_host(Host(address="10.0.0.10", slots=1), LocalBackend(bashrc=""))
    assert not res.ok and "s'est arrêté en chargeant" in res.message
    assert "OpenFOAM-v2406/etc/bashrc" in res.message


# Like OpenFOAM's etc/bashrc: its arguments are settings, and one that is a file gets
# sourced, so given its own path it sources itself until the shell dies.
_ARGS_BASHRC = ('for a in "$@"; do [ -f "$a" ] && exit 1; done\n'
                "export WM_PROJECT_VERSION=v2406\n")


def test_host_check_with_a_bashrc_set_on_the_host(net):
    """Mat's test failed with "le shell s'est arrêté" although sourcing the bashrc by hand
    worked: the probe sourced it with the probe's own arguments (its path)."""
    home = net / "10.0.0.11"
    etc = home / "OpenFOAM" / "OpenFOAM-v2406" / "etc"
    bin_dir = home / "OpenFOAM" / "bin"
    etc.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    _exe(bin_dir / "chtMultiRegionSimpleFoam", "#!/bin/sh\n")
    (etc / "bashrc").write_text(_ARGS_BASHRC + f'export PATH="{bin_dir}:$PATH"\n')
    host = Host(address="10.0.0.11", slots=1, foam_bashrc=str(etc / "bashrc"))
    res = check_host(host, LocalBackend(bashrc=""))
    assert res.details.get("node_version") == "v2406", res.details
    assert res.ok, res.message


def test_rank_wrapper_does_not_pass_its_arguments_to_the_bashrc(tmp_path, net):
    from airconstruct.cluster import RANK_WRAPPER

    node_home = net / "n2"
    rc = node_home / "foam" / "bashrc"
    rc.parent.mkdir(parents=True)
    rc.write_text(_ARGS_BASHRC)
    (node_home / NODE_ROOT).mkdir(parents=True)
    (node_home / NODE_ROOT / "foam_bashrc").write_text(str(rc))
    out = subprocess.run(["bash", "-c", RANK_WRAPPER, "bash", "-c",
                          'echo "$WM_PROJECT_VERSION"', str(rc)],
                         capture_output=True, text=True, env={**os.environ, "HOME": str(node_home)},
                         check=False)
    assert out.stdout.strip() == "v2406"


@pytest.mark.skipif(shutil.which("fish") is None, reason="needs fish")
def test_nodes_whose_login_shell_is_fish(tmp_path, net, monkeypatch):
    """SSH runs commands with the user's login shell: fish does not parse sh syntax
    (if ...; then, $(...) in old versions). Every remote command must still work."""
    monkeypatch.setenv("FAKE_SSH_SHELL", "fish")
    case = _fake_case(tmp_path, 3)
    cfg = _config(1)
    code, lines = _run(cfg.sync_argv(2), case)
    assert code == 0, lines
    node_case = net / "10.0.0.2" / NODE_ROOT / case.name
    assert (node_case / "processor2").is_dir()
    assert _run(cfg.gather_argv(2), case)[0] == 0
    assert _run(cfg.clean_argv(2), case)[0] == 0 and not node_case.exists()
    res = check_host(Host(address="10.0.0.5", slots=1), LocalBackend(bashrc=""))
    assert "node_writable" in res.details and "OpenFOAM" in res.message, res.message
    lines = []
    res = install_openfoam(Host(address="10.0.0.7"), "secret", "v2406", LocalBackend(bashrc=""),
                           lines.append)
    assert res.ok, lines


def test_mpirun_agent_runs_the_daemon_command_in_bash(tmp_path, net, monkeypatch):
    """mpirun starts its daemons through the generated agent (plm_rsh_agent) with bash
    syntax; the agent must get it to bash on the node."""
    from airconstruct.cluster import SSH_AGENT

    if shutil.which("fish"):
        monkeypatch.setenv("FAKE_SSH_SHELL", "fish")
    case = _fake_case(tmp_path, 2)
    assert _run(_config(1).sync_argv(1), case)[0] == 0
    agent = tmp_path / "master" / SSH_AGENT
    out = subprocess.run([str(agent), "10.0.0.2", "PATH=/usr/bin:$PATH ; export PATH ;",
                          "echo", "daemon", "$((1+1))"], capture_output=True, text=True,
                         check=False)
    assert out.stdout.strip() == "daemon 2", out.stderr
