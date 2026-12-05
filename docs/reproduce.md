# Reproduce the shift

## Browse the evidence without services

Open [the recorded audit](../evidence/audit.html) from a clone in a browser. The [evidence guide](evidence.md) points to the decision, trace exports, and controls. Run `./scripts/test.sh` from the repository root for the service-free Python tests.

## Run the recorded configuration on macOS arm64

Install Python 3.10+, PostgreSQL's `psql` client, Docker with its local engine running, Go 1.26, Node 22.13+, and build tools (`make`, `patch`, `curl`, and `shasum`). Install `llama-server` on your PATH or set `LLAMA_SERVER` to its executable. The recorded server was llama.cpp build 10091 (`b4d6c7d8f`).

Obtain the Qwen2.5 7B Instruct Q4_K_M GGUF. The recorded artifact is the Ollama `qwen2.5:7b` model blob with SHA-256 `2bada8a7450677000f678be90653b85d364de7db25eb5ea54136ada5f3933730`. You can confirm a local copy with `shasum -a 256 "$QWEN_GGUF"`. Model distribution reference: `https://ollama.com/library/qwen2.5:7b`.

Run these two commands from the repository root after installing the prerequisites. The sample expects the GGUF in the repository root. Set the variable to its absolute path if stored elsewhere.

```sh
./scripts/bootstrap-meko.sh
QWEN_GGUF="$PWD/qwen2.5-7b-instruct-q4_k_m.gguf" ./scripts/run-demo.sh
```

The [bootstrap](../scripts/bootstrap-meko.sh) fetches the pinned Meko OSS source and macOS arm64 release `meko-v1.20261126.1`, checks the release archive checksum, and builds the backend and web UI with the [client-usage patch](../app/meko-reported-usage.patch). The Go and Node builds may download their dependencies. Docker may fetch the pinned YugabyteDB image on the first run.

The [runner](../scripts/run-demo.sh) starts a fresh local Meko instance, YugabyteDB container, and offline llama.cpp server. It needs host ports 17777, 15434, and 11438. It disables call-home in the Meko and YugabyteDB configuration and reads the Meko-issued credential into the application process environment. It writes a fresh audit, evidence exports, and service logs beneath `runs/`, prints the audit path, and cleans up the services it started. Use synthetic fixtures when publishing logs or audit exports.

[Shift execution](../app/build_v5.py) and the [run checks](../scripts/check-run.py) cover 12 final decisions, 10 verified drafts, 28 Meko conversation reads, zero missing traces, an unsafe D-06 proposal that stays held, D-07 checkpoint recovery and repeated hash verification, and D-10 controls. A different model or build can produce different proposals or token counts. The expected shift result is 5 approved, 4 held, and 3 rejected.

## Run against manually configured services

On another platform, obtain its matching Meko release with the context engine and models. Apply the included patch to the pinned source, build from its `src/meko` directory with `make VERSION=1.20261126.1-handoff.1 build web_ui`, and place the resulting binary beside the corresponding release assets. Serve the patched build using an isolated data directory and point `MEKO_WEB_UI_DIR` at the built web UI. Use the runner as the reference for llama.cpp, YugabyteDB, and Meko settings.

With services ready, pass the local Meko client credential as `MEKO_API_KEY` in the Python process environment. Configure `MEKO_MCP_URL`, `HANDOFF_LLM_URL`, and the standard PostgreSQL connection environment variables if your setup uses different endpoints. Select a fresh absolute output directory as `OUT`. Run `python3 -B app/build_v5.py --out "$OUT"` from the repository root and open the generated `audit.html`.

The recorded evidence uses the patched Meko OSS build to cross-check client-reported model usage against conversation REST fields. Cloud Portal and Observe require separate validation. This packaging pass checked the service-free suite and packaged artifacts. A fresh three-service run of the new wrapper remains to be verified.
