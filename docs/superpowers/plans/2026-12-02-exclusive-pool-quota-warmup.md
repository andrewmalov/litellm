# Exclusive pool quota warmup

Farm watches real Dario quota observations and starts a cycle at 95% used in either the five-hour or weekly window. It requests a Redis block for the physical upstream, waits for started operations to drain, and uses the existing stop, OAuth handoff and warmup services. The block is owned by the cycle ID. Existing health recovery and manual model settings remain independent

Farm starts warmup after the known five-hour reset, or 150 minutes after Dario's confirmed stop if the reset is unknown. It persists each stage and runs the warmup for 360 minutes from the confirmed start. After the runner stops, Farm starts Dario and checks local health, account identity and quota headroom. If the restarted Dario lacks a recent reading, Farm can use quota windows observed during the regular warmup. It requires headroom below Dario's 90% parking threshold before release. Unconfirmed headroom leaves the upstream blocked and generates an operator alert

The admin-only `GET /model/exclusive-pool/warmup` lists registered primary upstreams. `POST` takes `upstream`, `cycle` and an `action` of `disable` or `release`. An idempotent `disable` returns `drained`. A release with a different cycle ID returns HTTP 409. The pool's metrics report the upstream as disabled during the block

## Rollout

Install the LiteLLM change before the Farm worker. Deploy the updated runner to the warmup service and verify compatibility with the Claude Code version before enabling `QUOTA_WARMUP_ENABLED=true` in Farm. Farm uses the existing pool admin key and Telegram operator recipients. Production validation reads local status and observes existing traffic without a synthetic inference probe

When an alert asks for manual intervention, use the gateway slug and cycle ID from the alert. Check current Farm and container state before resuming any step. To finish manually after Dario and quota are healthy, release the matching cycle through the admin endpoint. Leave the failed cycle in Farm until the operator confirms that the manual run has finished. Record the outcome and change that cycle to `complete` in `quota_warmup_cycles` to resume threshold monitoring for that gateway
