# labnet: isolated Docker lab

Owner: Member C. Status: **stub, no containers defined yet.**

This folder will hold the Docker setup for the exam server, the load generator
and the attack containers.

## Safety requirements

Attack tooling (SYN flood, slowloris) may only target containers on this
network, never a real host or IP. The setup must therefore:

- use a Docker network marked `internal: true`, so containers have no route out;
- never use `network_mode: host`, and publish no ports from attack containers;
- make attack tools check that their target is inside the lab subnet, and
  refuse to start otherwise.

Isolation must be tested before the first attack run, and the result saved in
`evidence/raw/`.
