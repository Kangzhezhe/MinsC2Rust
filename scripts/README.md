# Scripts

Repository-level entrypoints for the public smoke workflow.

- `smoke_test.sh`: run the `arraylist` translation and validate the exported Rust project.
- `run.sh`: convenience wrapper around `smoke_test.sh`.

Both scripts derive the repository root from their own location, so they can be
executed from any current working directory.

Set `SMOKE_REFERENCE_OUTPUT` to compare with a prior run. To run the larger
benchmarks, see the main README for the CMake setup and then use one of the
following commands.

```bash
cd Tool
./run.sh ../configs/config_c_algorithm.ini
./run.sh ../configs/config_crown.ini
```
