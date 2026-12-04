# TRACTOR benchmark adapter

The adapter runs Tool_py against a checkout of DARPA TRACTOR's
`PUBLIC-Test-Corpus` without changing the normal translation pipeline or writing
into the corpus checkout.

## Isolation

- Translation input contains only `test_case` and its CMake metadata.
- `test_vectors` and the Rust runner are attached only after translation.
- Every official case has a separate config, checkpoint tree, output project,
  and evaluation report under the selected run root.
- CMake's original `compile_commands.json` is preserved. If one C source is
  compiled in multiple environments, the adapter writes
  `compile_commands.tractor.json` and records the mapping in
  `compile_variants.tractor.json`.

## Commands

From the repository root, install the environment described in the main README
and clone the public corpus.

```bash
git clone https://github.com/DARPA-TRACTOR-Program/PUBLIC-Test-Corpus.git benchmarks/PUBLIC-Test-Corpus
```

Record the corpus commit with `git -C benchmarks/PUBLIC-Test-Corpus rev-parse HEAD`
and reuse that commit for comparisons. Set up `configs/config.ini` using the
sample before running translation.


List cases:

```bash
.venv/bin/python Tool/Tool_py/run_tractor_bench.py list \
  --corpus benchmarks/PUBLIC-Test-Corpus \
  --visibility public
```

Run one case end to end:

```bash
.venv/bin/python Tool/Tool_py/run_tractor_bench.py full \
  --corpus benchmarks/PUBLIC-Test-Corpus \
  --visibility public \
  --case 001_helloworld \
  --run-root Output/benchmarks/tractor/run-001 \
  --base-config configs/tractor.ini
```

Run all public cases only with an explicit `--all`:

```bash
.venv/bin/python Tool/Tool_py/run_tractor_bench.py full \
  --corpus benchmarks/PUBLIC-Test-Corpus \
  --visibility public \
  --all \
  --run-root Output/benchmarks/tractor/run-001 \
  --base-config configs/tractor.ini
```

Use `--no-resume` to discard only that case's adapter-owned translation state
before translating it again. Existing corpus files and outputs from other cases
are not touched.

The aggregate report is `<run-root>/aggregate_report.json`. It keeps Tool_py
translation status separate from the official TRACTOR case and vector results.
