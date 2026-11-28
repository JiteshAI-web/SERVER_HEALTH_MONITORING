# Architecture

## Overall system architecture

```mermaid
flowchart LR
    Linux["Ubuntu CPU and kernel interfaces"] --> Agent["CPU health agent"]
    Config["YAML rules and environment settings"] --> Agent
    Agent --> Logs["Rotating local JSON Lines"]
    Agent --> Console["Live terminal or journal"]
    Agent --> Telegram["Optional Telegram Bot API"]
    Telegram --> Operator["Server operator"]
    Logs --> Operator
```

## 2. Agentic architecture

```mermaid
flowchart TD
    Orchestrator --> Perception --> Analysis --> Reasoning --> Decision
    Analysis <--> Memory["Observation deque"]
    Decision <--> Verification
    Decision --> Planning["Maintenance planning"]
    Planning --> Notification
    Orchestrator --> History["Structured events"]
    Notification --> History
```

Collectors are independent of rules and notifications. Analysis produces a named metric mapping. The reasoning layer evaluates that mapping and keeps rule duration and latch state. The decision layer ranks active rules and delegates stability checks to the verifier. The asynchronous notification worker owns HTTP requests and can retry without blocking sampling.

## 4. FSM state transitions

```mermaid
stateDiagram-v2
    [*] --> INITIALIZING
    INITIALIZING --> HEALTHY
    INITIALIZING --> WARNING
    INITIALIZING --> CRITICAL
    INITIALIZING --> UNKNOWN
    HEALTHY --> WARNING
    HEALTHY --> CRITICAL
    HEALTHY --> UNKNOWN
    WARNING --> CRITICAL
    WARNING --> UNKNOWN
    WARNING --> RECOVERY
    CRITICAL --> WARNING
    CRITICAL --> UNKNOWN
    CRITICAL --> RECOVERY
    UNKNOWN --> WARNING
    UNKNOWN --> CRITICAL
    UNKNOWN --> RECOVERY
    RECOVERY --> WARNING
    RECOVERY --> CRITICAL
    RECOVERY --> UNKNOWN
    RECOVERY --> HEALTHY
```

State retention is implicit. Missing data preserves an active critical rule until valid clear evidence is available. During recovery, missing required metrics or missing inputs from a previously activated rule suspend verification and reset its timer.

## 5. System execution workflow

```mermaid
flowchart TD
    Wait["Wait for next sample"] --> Collect["Collect hardware data"]
    Collect --> Validate["Validate observation and availability"]
    Validate --> Analyze["Update historical analysis"]
    Analyze --> Evaluate["Evaluate rules"]
    Evaluate --> Decide["Rank severity and verify stability"]
    Decide --> Plan["Plan maintenance on activation"]
    Plan --> Record["Record observations, decisions and recovery"]
    Record --> Notify["Queue eligible notifications"]
    Notify --> Wait
    Collect -->|Collection failure| Missing["Log error and evaluate missing data"]
    Missing --> Validate
```

## 6. Telegram notification workflow

```mermaid
flowchart TD
    Event["Alert event"] --> Enabled{"Real mode and delivery enabled?"}
    Enabled -->|No| Local["Log simulation or disabled delivery"]
    Enabled -->|Yes| Cooldown{"Cooldown elapsed?"}
    Cooldown -->|No| Suppress["Log suppression"]
    Cooldown -->|Yes| Queue["Enqueue without blocking"]
    Queue -->|Full| Drop["Log queue overflow"]
    Queue --> Worker["HTTPX delivery worker"]
    Worker --> Result{"Telegram accepted the alert?"}
    Result -->|Yes| Delivered["Log delivery"]
    Result -->|Transient failure with attempts left| Backoff["Wait for backoff or retry_after"]
    Backoff --> Worker
    Result -->|Permanent failure or attempts exhausted| Failed["Log failure"]
```

## 7. Proactive maintenance feedback loop

See the [diagram in the README](../README.md#1-overall-system-architecture

```mermaid
flowchart-lr
----linux["ubuntu-cpu-and-kernel-interfaces"]--->-agent["cpu-health-agent"]
----config["yaml-rules-and-environment-settings"]--->-agent
----agent--->-logs["rotating-local-json-lines"]
----agent--->-console["live-terminal-or-journal"]
----agent--->-telegram["optional-telegram-bot-api"]
----telegram--->-operator["server-operator"]
----logs--->-operator
```

##-2.-agentic-architecture

```mermaid
flowchart-td
----orchestrator--->-perception--->-analysis--->-reasoning--->-decision
----analysis-<-->-memory["observation-deque"]
----decision-<-->-verification
----decision--->-planning["maintenance-planning"]
----planning--->-notification
----orchestrator--->-history["structured-events"]
----notification--->-history
```

collectors-are-independent-of-rules-and-notifications.-analysis-produces-a-named-metric-mapping.-the-reasoning-layer-evaluates-that-mapping-and-keeps-rule-duration-and-latch-state.-the-decision-layer-ranks-active-rules-and-delegates-stability-checks-to-the-verifier.-the-asynchronous-notification-worker-owns-http-requests-and-can-retry-without-blocking-sampling.

##-4.-fsm-state-transitions

```mermaid
statediagram-v2
----[*]--->-initializing
----initializing--->-healthy
----initializing--->-warning
----initializing--->-critical
----initializing--->-unknown
----healthy--->-warning
----healthy--->-critical
----healthy--->-unknown
----warning--->-critical
----warning--->-unknown
----warning--->-recovery
----critical--->-warning
----critical--->-unknown
----critical--->-recovery
----unknown--->-warning
----unknown--->-critical
----unknown--->-recovery
----recovery--->-warning
----recovery--->-critical
----recovery--->-unknown
----recovery--->-healthy
```

state-retention-is-implicit.-missing-data-preserves-an-active-critical-rule-until-valid-clear-evidence-is-available.-during-recovery,-missing-required-metrics-or-missing-inputs-from-a-previously-activated-rule-suspend-verification-and-reset-its-timer.

##-5.-system-execution-workflow

```mermaid
flowchart-td
----wait["wait-for-next-sample"]--->-collect["collect-hardware-data"]
----collect--->-validate["validate-observation-and-availability"]
----validate--->-analyze["update-historical-analysis"]
----analyze--->-evaluate["evaluate-rules"]
----evaluate--->-decide["rank-severity-and-verify-stability"]
----decide--->-plan["plan-maintenance-on-activation"]
----plan--->-record["record-observations,-decisions-and-recovery"]
----record--->-notify["queue-eligible-notifications"]
----notify--->-wait
----collect--->|collection-failure|-missing["log-error-and-evaluate-missing-data"]
----missing--->-validate
```

##-6.-telegram-notification-workflow

```mermaid
flowchart-td
----event["alert-event"]--->-enabled{"real-mode-and-delivery-enabled?"}
----enabled--->|no|-local["log-simulation-or-disabled-delivery"]
----enabled--->|yes|-cooldown{"cooldown-elapsed?"}
----cooldown--->|no|-suppress["log-suppression"]
----cooldown--->|yes|-queue["enqueue-without-blocking"]
----queue--->|full|-drop["log-queue-overflow"]
----queue--->-worker["httpx-delivery-worker"]
----worker--->-result{"telegram-accepted-the-alert?"}
----result--->|yes|-delivered["log-delivery"]
----result--->|transient-failure-with-attempts-left|-backoff["wait-for-backoff-or-retry_after"]
----backoff--->-worker
----result--->|permanent-failure-or-attempts-exhausted|-failed["log-failure"]
```

##-7.-proactive-maintenance-feedback-loop).
