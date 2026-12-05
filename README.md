# Access Handoff

**Keep guest notices and staff briefings aligned when a venue's step-free route changes.**

When the West entrance lift fails, Access Handoff holds the old route and waits for a signed inspection and venue approval. Two separate model sessions retrieve the approved East route and write the guest notice and staff briefing. East becomes ready after both documents pass the version and integrity checks.

Built for ContextCon Challenge 07 (Show Your Work) with Meko OSS (MCP and REST), YugabyteDB YSQL, and Qwen2.5 through llama.cpp.

[Open the recorded shift audit](evidence/audit.html) · [Evidence and controls](docs/evidence.md) · [Reproduce the shift](docs/reproduce.md) · [Presentation PDF](docs/presentation.pdf)

## See the handoff

| Video time | What the recorded run shows |
| --- | --- |
| 0:00–0:48 | [D-07](evidence/audit.html#D-07) holds West, approves East v2, and gives two writers the same approved route memory. |
| 0:48–1:17 | The first worker exits after the guest notice. A fresh worker reads the Meko checkpoint and completes the pair. Replay preserves both hashes. |
| 1:17–2:14 | [D-10](evidence/audit.html#D-10) uses a shared lesson to ask Facilities for signed evidence. Controls omit the model, lesson, signature, or approval. |
| 2:14–2:42 | [D-06](evidence/audit.html#D-06) blocks an intentionally unsafe proposal. The shift totals 12 decisions, 10 verified drafts, and 0 missing traces. |

To browse the captured audit locally, open [evidence/audit.html](evidence/audit.html) from a clone in a browser. Expand a decision to see its source evidence, drafts, and Meko trace. The packaged audit links to captured traces and works offline.

## Run or test

On macOS arm64, install the prerequisites in [the reproduction guide](docs/reproduce.md), then run the Meko build and the shift from the repository root.

```sh
./scripts/bootstrap-meko.sh
QWEN_GGUF="$PWD/qwen2.5-7b-instruct-q4_k_m.gguf" ./scripts/run-demo.sh
```

For service-free checks, run `./scripts/test.sh` from the repository root. The [test suite](tests/test_handoff.py) exercises the workflow with stand-ins for external services. The packaged run evidence comes from Meko OSS, YugabyteDB, and the local model.

## Scope and license

Harbor Hall, its route reports, signatures, approvals, and Facilities mailbox are synthetic. The shipped prototype is a CLI replay with an interactive audit export. Operator adoption, time savings, Cloud Portal, and Cloud Observe remain unmeasured or unverified. The code is available under the [MIT License](LICENSE). Meko, YugabyteDB, llama.cpp, and the model are separate dependencies subject to their upstream terms.
