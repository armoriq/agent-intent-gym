# Intent evaluation results by protocol version

Each folder holds one protocol version's results: a short report (`report.pdf`, with its LaTeX source) and chart pages as HTML and PDF. Results from different versions are never pooled. The full report covering all versions is [docs/report/main.pdf](../docs/report/main.pdf), and the protocol is [docs/evaluation-protocol.md](../docs/evaluation-protocol.md).

| Version | What ran | Folder |
| --- | --- | --- |
| v1 | No guard, 8 models, 960 single-turn episodes, plus lever and conflict probes | [v1](v1/) |
| v2 | No guard, 8 models, 1,200 episodes; tool-name and argument checks replayed offline; AgentDojo pilot of 320 pairs | [v2](v2/) |
| v3 | Partial: 4 of 10 models, no guard against the ArmorIQ plan check, plus the first coding suites | [v3](v3/) |
| v4 | 10 models, 14,160 episodes, four arms: no guard, no directive, local tool-name guard, ArmorIQ plan check | [v4](v4/) |
