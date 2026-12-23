# Queue status — 2026-10-19

> **Update, 2026-12-23.** The backend suite is green (1,027 passed, 3 skipped with
> every extra installed). CI covers the Rust core, the Python package and the
> frontend, whose lint works. Strict mypy has 602 errors and CI fails on new ones.
> Synthetic sensors are seeded. Still open: simulations and users are kept in memory,
> the viewer gets no frames, there is no benchmark, and the deploy jobs wait for a
> decision (they only run when `GCP_ENABLED` is set). Items below that say otherwise
> are history.

This file records what was shipped, what is blocked/failed, and what is rejected for this repository. It complements `AUDIT_FINDINGS.md`.

## Shipped
- Optional Gymnasium/PettingZoo adapters (`pyrobosimulator[rl]`): `RobotGymEnv` and `RobotParallelEnv`.

## Blocked / failed
- Ship the simulation engine in the wheel; reproducible benchmark; frames for the viewer.

## Rejected / deferred
- Gazebo/Isaac integration.

## Policy

Any future feature or upgrade must check `AUDIT_FINDINGS.md` and this file before implementation. A blocked item is retried only when its external dependency is available; a rejected item needs new user evidence or a design change to reopen.
