# Short-term Memory Strategy (Implemented)

## Strategy

- Recent window: keep latest `N` dialogue rounds.
- Global summary: maintain an incremental running summary.
- Importance filtering: each new round is scored by LLM (`1-10`) and high-value rounds are retained as key history.

## How context is assembled

Prine memory context now includes:

1. Global conversation summary
2. Known memory facts
3. Key historical turns (importance-ranked, excluding recent window)
4. Recent conversation turns (`N` rounds)

## Config

Configure these values in `config.yaml`:

```yaml
memory:
  recent_rounds: 6
  key_rounds: 4
  importance_threshold: 7
  max_rounds: 160
```

## Storage

Thread memory files remain at:

`/.prine/memory/<thread_id>.json`

New fields:

- `turns`: round-based memory entries with importance metadata
- `global_summary`: compact rolling summary
