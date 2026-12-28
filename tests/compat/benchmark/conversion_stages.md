# Read direct and converted evidence side by side

Use this offline diagnostic after [conversion preflight](conversion_readiness.md).
It does not invoke a converter, modify a checkpoint, or grant permission to start
either replay. Use the original private results from the [direct DB Swap](swap_report.md)
and an E8 raw input from the same GitCrab release build. Retain the SHA-256
of each file independently at capture. Each driver must retain its own CE
image pin, checkpoint and fixture. A common revision does not imply a common run.

```bash
python3 -B tests/compat/benchmark/conversion_stages.py \
  --source "$SOURCE_SHA" --binary "$BINARY_SHA256" \
  --swap "$SWAP_RESULTS" "$SWAP_RECEIPT" \
  --e8 "$E8_INPUT" "$E8_RECEIPT" --out "$NEW_PRIVATE_FILE"
python3 -B scripts/compat.py run compat.benchmark.test_conversion_stages --timeout 90
```

For E8 use the original `results/input.json` after round A or the
`results/final.json` from the [resumed workflow](../../../tools/e8/resume.sh).
Use the latter only if the run reached that stage. An A-only capture has no
converted B and the initial subset is insufficient. Supply the executable
digest and clean source commit independently of both reports.

| Record | Source and meaning |
| --- | --- |
| `direct_b` | GitCrab startup and diagnostics on CE data from DB Swap |
| `direct_c` | Rails readiness, mandatory probes and replay gates from DB Swap |
| `migration_only` | The two independent E8 restore diagnostics on SQL copies |
| `converted_forward` | CE to GitCrab converter flags, store checks, origin and inherited reads |
| `converted_reverse` | GitCrab to CE converter flags, store checks, origin and inherited reads |
| `converted_round_b` | Whether the resumed E8 state retained both transferred origins |

The two direct rows retain their own selector totals and first failed checks.
A native startup refusal and a successful native startup both leave conversion
observations unchanged. A successful E8 migration diagnostic cannot establish
a Rails boot. E8 rejects conflicting direct and converted success claims on
the same copy. Within each conversion, missing checks are named by the fixed
store and read lists from [the E8 evaluator](../../../examples/e8.rs).
Both SQL digests, the driver, executable and fenced attempt must agree with
their respective originals. Only private receipts and hashed or fixed fields
belong in this diagnostic.

Exit 0 means both inherited origins were observed in a completed converted
round with the required records. Exit 1 means missing, incomplete or blocked
conversion or replay evidence. Exit 2 rejects a changed receipt, mixed inputs
or invalid output destination. Use the full E8 evaluator and independent
object reconciliation for any stronger claim. This projection does not
verify private identity maps, authenticate the recorder, or prove that
every replayed operation succeeded. It awards no compatibility votes.

The existing [paired launcher](../../../tools/e8/paired.sh) still requires
specific historical migration refusals. This reader is independent of that
launch precondition. Do not edit captured failures or startup records to
make the launcher proceed.
