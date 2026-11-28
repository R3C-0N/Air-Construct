# Distributed runs over several computers

`airconstruct/cluster.py` spreads one OpenFOAM run over the computers of the local
network. In the app: **Simulation > Solveur > Autres ordinateurs…**; on the command line:
`airconstruct run case.yaml --cluster` (uses the same saved settings).

## How it works

* The computer that starts the run (the *master*, Linux or WSL2) keeps the case.
  `runner.resolve_cores(case)` (auto or `case.solver.cores`) stays the number of
  processes **here**; each active computer adds its own (`Host.slots`).
  `cluster.ClusterPlan` (a `runner.ParallelPlan`) decomposes into the total.
* No shared folder: the run uses OpenFOAM's distributed mode (`-roots`). Before each
  solver phase the master copies `system/`, `constant/` (without the mesh) and the
  `processorN` directories of the ranks a node runs to
  `~/.cache/airconstruct/cluster/<case>` on that node (`tar` over `ssh`). Between
  phases only `system/` is sent again. Each rank keeps its processor directory on its
  own machine.
* The solver starts with `mpirun --hostfile .cluster/hostfile --map-by slot` and a
  generated SSH config (`~/.cache/airconstruct/cluster/ssh_config`: port, user,
  key `~/.ssh/airconstruct_ed25519`, `BatchMode`). Each rank sources its node's
  OpenFOAM bashrc. Stopping a phase still works: the master rank, which runs here,
  reads the stop file (and mpirun forwards signals to every rank).
* At the end (converged, out of iterations or stopped) the nodes' processor directories
  come back, `reconstructPar` runs on the master, then the nodes' copies are deleted.
* Settings are per computer (not in the project): `%APPDATA%\AirConstruct\cluster.json`
  on Windows, `~/.config/airconstruct/cluster.json` elsewhere
  (`AIRCONSTRUCT_CLUSTER_CONFIG` overrides it).

## Requirements on every node

Same OpenFOAM version (openfoam.com) and Open MPI major.minor as the master, an SSH
server reachable without password, and (Windows) WSL in mirrored networking mode with
the SSH port and MPI ports (`port_min` .. `port_min + 199`, default 50000-50199) open in
the Hyper-V firewall. The master must be reachable the same way. The dialog's *Tester*
checks SSH, OpenFOAM and MPI versions, core count and write access. When OpenFOAM is
missing or another version, *Installer OpenFOAM* runs the local installation script
(`foam_setup.INSTALL_SCRIPT`, same openfoam.com release as the master, plus
`openmpi-bin`) on the node over SSH, as root through `sudo -S` (the password asked in
the dialog goes through stdin only, never stored), then sets the node's bashrc and
tests it again (`cluster.install_openfoam`). Its guide
(`cluster.NODE_SETUP_GUIDE`) gives the commands.

Wired Ethernet is strongly recommended: MPI exchanges at every iteration, and over
Wi-Fi a distributed run is often slower than the master alone. The gain is real for
large meshes (several hundred thousand cells).
