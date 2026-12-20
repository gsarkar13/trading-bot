"""Keep the `strategies` table in step with the seed rows and the plugin registry.

* Missing rows are inserted from `SEED_ROWS` (with a `strategy_history` entry).
* For existing rows, only `code_status` is refreshed: it is a cached display value,
  always recomputed from the plugin registry (DECISIONS.md D6). The trader's own edits
  (priority, active, requested mode, notes, stage) are never overwritten.
* A row whose seed stage is dropped/excluded is switched off once (D157).
* The paper strategies start ON in PAPER (D110): a new row is inserted active, and an
  existing row that is still exactly as seeded (version 1: never switched by the trader,
  a breaker or the drift monitor) is switched on once, with a history entry.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import StrategyHistory, StrategyRow
from app.strategies.registry import SEED_ROWS, code_status


def sync_strategies_table(session: Session, now: dt.datetime) -> list[str]:
    """Return the ids of rows inserted. Caller commits."""
    # The plugins must be registered before "implemented" is judged: without this import
    # a caller that had not loaded them (update.sh -> init_db) saw every strategy as a
    # placeholder and switched them ALL OFF on each update (D110).
    import app.strategies.plugins  # noqa: F401

    existing = {r.id: r for r in session.scalars(select(StrategyRow))}
    inserted = []
    for seed in SEED_ROWS:
        row = existing.get(seed.id)
        status = code_status(seed.id).value
        on = seed.default_active and status == "implemented"  # never a placeholder
        if row is None:
            row = StrategyRow(
                id=seed.id,
                priority=seed.priority,
                name=seed.name,
                segment=seed.segment.value,
                underlyings=",".join(seed.underlyings),
                stage=seed.stage.value,
                code_status=status,
                active=on,
                requested_mode="PAPER",
                gate_status="not_run",
                notes=seed.notes,
                version=1,
                updated_at=now,
            )
            session.add(row)
            session.flush()
            session.add(
                StrategyHistory(
                    strategy_id=seed.id,
                    version=1,
                    changed_at=now,
                    changed_by="seed",
                    reason="initial seed row",
                    snapshot={
                        "priority": seed.priority,
                        "stage": seed.stage.value,
                        "code_status": status,
                        "active": on,
                        "requested_mode": "PAPER",
                    },
                )
            )
            inserted.append(seed.id)
            continue
        if on and not row.active and row.version == 1 and row.requested_mode == "PAPER":
            row.active, row.version, row.updated_at = True, 2, now
            session.add(
                StrategyHistory(
                    strategy_id=seed.id,
                    version=2,
                    changed_at=now,
                    changed_by="seed",
                    reason="paper strategies on by default (D110)",
                    snapshot={"active": True, "requested_mode": "PAPER"},
                )
            )
        # A strategy the seed has dropped is switched off once (D157): it can't be
        # switched on again (registry.can_activate) and no longer runs on paper.
        # The stage too, even when the row is already off: the dashboard's Paper batch
        # picks rows by stage and its switch-on would be refused (Codex on PR #115).
        gone = seed.stage.value in ("dropped", "excluded")
        if gone and (row.active or row.stage != seed.stage.value):
            row.active, row.stage, row.version = False, seed.stage.value, row.version + 1
            row.updated_at = now
            session.add(
                StrategyHistory(
                    strategy_id=seed.id,
                    version=row.version,
                    changed_at=now,
                    changed_by="seed",
                    reason=f"stage {seed.stage.value} in the seed: switched off (D157)",
                    snapshot={"active": False, "stage": seed.stage.value},
                )
            )
        if row.code_status != status:
            row.code_status = status
            row.updated_at = now
            # A placeholder can never be active (section 6.2).
            if status != "implemented":
                row.active = False
    return inserted
