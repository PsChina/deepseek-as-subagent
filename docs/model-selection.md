# DeepSeek model selection

The public delegation API supports exactly two stable model profiles:

- `flash`
- `pro`

All four delegation entry points default to `model="flash"` when the argument is omitted. Flash is the default strong frontier coding-agent tier: `deepseek-flash` serves **DeepSeek-V4.1-Flash-1214** (released 2026-12-14, 1M context, 384K max output, MIT open weights), with parallel tool calling and long-horizon coding/terminal optimizations (model card: https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214). Pro is the flagship difficult-task tier for complex debugging, architecture, difficult cross-file reasoning, high-failure-cost changes, or retry after Flash is insufficient. `deepseek-v4-pro` remains active on **DeepSeek-V4-Pro-0813** (1.6T MoE / 49B active, 1M context, 384K max output) after DeepSeek reverted its earlier September 2026 plan to route `deepseek-v4-pro` traffic to V4.1-Flash. Check the official API docs for current pricing and peak/off-peak schedules: https://api-docs.deepseek.com.

The actual provider model IDs, reasoning effort, and token budgets for each slot are user-configurable in `~/.deepseek-mcp/config.json`:

```json
{
  "flash": "deepseek-flash",
  "flash_reasoning_effort": "high",
  "pro": "deepseek-v4-pro",
  "pro_reasoning_effort": "high",
  "max_output_tokens": 16384,
  "max_total_tokens": 1000000,
  "_reasoning_effort_options": ["provider-default", "none", "low", "high", "max"]
}
```

`max_output_tokens` defaults to `16384` and accepts `1`–`65536` (raise it to `32768` or `65536` for heavy `high`/`max` reasoning turns; lower it for small local context windows). `max_total_tokens` defaults to `1000000` and accepts `1`–`10000000` as the cumulative per-run token budget across all turns.

`_reasoning_effort_options` is a documentation hint only and is ignored at runtime. The effective fields are `flash_reasoning_effort` and `pro_reasoning_effort`. Supported values are `provider-default`, `none`, `low`, `high`, and `max`; `provider-default` sends no reasoning controls, `none` disables thinking, and the other values enable thinking at the selected effort.

Reasoning controls are sent only when the corresponding `*_reasoning_effort` field is explicitly present. When absent, the provider's default applies. New installer-generated configs set both slots to `high`.

The host passes only `model="flash"` or `model="pro"`. The configured provider model IDs and reasoning effort remain internal to deepseek-mcp.

A background job keeps the profile, resolved provider model, and configured reasoning behavior selected when it starts. Steering messages do not change them for an already-running job.

A single `model` config field maps to both slots; do not combine it with `flash` or `pro`.
