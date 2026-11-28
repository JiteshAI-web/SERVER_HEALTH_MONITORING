# Rule engine

## Rule-based reasoning engine

See the [diagram in the README](../README.md#3-rule-based-reasoning-engine).

Conditions are numeric comparisons with operators `gt`, `ge`, `lt`, `le`, `eq` and `ne`, or recursively nested `all` and `any` groups. YAML is parsed with `safe_load` and checked by Pydantic. A comparison with an unavailable measurement returns unknown. An AND group can resolve false from one false branch. An OR group can resolve true from one true branch. Clearing an active rule requires readable inputs for the entire clear expression, an explicitly true clear expression and a false activation condition.

```yaml
- id: CPU-001
  severity: WARNING
  priority: 20
  duration_seconds: 60
  when: {metric: utilization_pct, op: ge, value: 80}
  clear_when: {metric: utilization_pct, op: lt, value: 75}
  explanation: Sustained CPU utilization exceeded the warning threshold.
  action: Investigate CPU-intensive processes and optimize workload scheduling.
```

`duration_seconds: 0` is immediate. Timing uses a monotonic clock during live runs. A false or unknown result, missing required input or a scheduling gap beyond the stale limit breaks a pending streak. An active rule remains latched through indecisive observations and within its hysteresis band. When multiple rules are active, CRITICAL ranks ahead of WARNING, then larger priority ranks ahead of smaller priority. Rule ID provides a deterministic tie-breaker.

CPU-013 sets the required metric list and number of missing intervals. By default, utilization and normalized load are required so sensorless systems can still monitor CPU operation. Add `temperature_c` on systems that must expose readable CPU temperature. Delays beyond `stale_interval_factor × monitor_interval_seconds` interrupt rule durations and recovery. A confirmed data failure can take precedence over a warning.

CPU-014 verifies that required measurements are fresh, active and pending conditions have subsided, and previously triggered rules have valid clear evidence throughout the stability window. CPU-012 monitors corrected EDAC counts as WARNING. CPU-012-UE monitors uncorrected EDAC counts as CRITICAL. Adjust thresholds and clear conditions together and inspect the corresponding evaluation records after changes.
