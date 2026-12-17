from __future__ import annotations

from app.core.database import SessionLocal
from app.repositories.catalog_dedup import CatalogDedupRepository


def test_count_decisions_respects_action_filter() -> None:
    db = SessionLocal()
    try:
        repo = CatalogDedupRepository(db)
        total = repo.count_decisions()
        keep = repo.count_decisions(action="keep")
        reject = repo.count_decisions(action="reject")

        assert total == keep + reject + repo.count_decisions(action="combine")
        assert keep == repo.count_decisions(action="keep_left") + repo.count_decisions(action="keep_right")
    finally:
        db.rollback()
        db.close()
