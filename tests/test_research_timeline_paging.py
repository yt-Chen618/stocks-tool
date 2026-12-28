from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

from stocks_tool.application.services.research_records import ResearchRecordsService
from stocks_tool.db.base import Base
from stocks_tool.db.models import MarketEventRecord
from stocks_tool.domain.enums import ExecutionMode
from stocks_tool.domain.models import PreOpenAssessmentRun, PreOpenDownsideAssessment, PreOpenProxySignal
from stocks_tool.repositories.sqlalchemy_market_event_repository import SQLAlchemyMarketEventRepository
from stocks_tool.repositories.sqlalchemy_pre_open_assessment_run_repository import SQLAlchemyPreOpenAssessmentRunRepository
from stocks_tool.repositories.sqlalchemy_research_repository import SQLAlchemyResearchRepository


@compiles(JSONB, "sqlite")
def compile_jsonb(_type, _compiler, **_kwargs):
    return "JSON"


ACCOUNT = "LBPT10087357"
NOW = datetime(2026, 10, 4, 14, 30, 0, 123456, tzinfo=timezone.utc)


def add_run(repo, index, preferred="SPY.US", *, offset=None, account=ACCOUNT):
    day = (NOW - timedelta(days=index)).date()
    analyzed = NOW - timedelta(days=index if offset is None else offset)
    repo.upsert_run(PreOpenAssessmentRun(
        id=f"run-{index}", external_account_id=account, target_session_date=day,
        assessment=PreOpenDownsideAssessment(
            analyzed_at=analyzed, session="pre_open", target_session_date=day, market_open=False,
            downside_score=30, regime="mixed", plain_put_view="wait", preferred_vehicle=preferred,
            trade_action="wait", trade_action_detail="fixture", gap_chase_risk="low",
            gap_chase_detail="fixture", summary="fixture",
            signals=[PreOpenProxySignal(key="qqq", label="QQQ", symbol="qqq.us",
                                      session_price=1, reference_price=1, change_pct=0, signal="flat")]
                    if index == 5 else [],
        ),
    ))


def verify_timeline(session):
    runs = SQLAlchemyPreOpenAssessmentRunRepository(session)
    service = ResearchRecordsService(
        repository=SQLAlchemyResearchRepository(session), pre_open_runs=runs,
        market_events=SQLAlchemyMarketEventRepository(session),
    )
    for index in range(1, 7):
        add_run(runs, index, "QQQ.US" if index == 6 else "SPY.US", offset=2 if index == 3 else None)
    add_run(runs, 10, "QQQ.US", offset=1, account="other")
    for i in (1, 2, 3):
        session.add(MarketEventRecord(
            id=f"event-{i}", title=f"Event {i}", symbol=None, event_type="other", severity="medium",
            source="fixture", scheduled_at=NOW-timedelta(days=2),
        ))
    session.commit()

    def collect(*, size, mode=ExecutionMode.PAPER, **kwargs):
        found, cursor = [], None
        for _ in range(20):
            page = service.get_event_timeline_page(
                external_account_id=ACCOUNT, mode=mode, limit=size, cursor=cursor,
                start=NOW-timedelta(days=9), end=NOW, **kwargs,
            )
            found.extend(item.event_id or item.pre_open_run_id for item in page.items)
            if not page.has_more:
                return found
            assert page.next_cursor and cursor != page.next_cursor
            cursor = page.next_cursor
        raise AssertionError("unbounded timeline pagination")

    expected = ["run-6", "run-5", "run-4", "event-1", "event-2", "event-3", "run-2", "run-3", "run-1"]
    for size in [1, 2, 3, 100]:
        assert collect(size=size) == expected
    assert collect(size=1, symbols=["QQQ.US"]) == ["run-6", "run-5", "event-1", "event-2", "event-3"]
    assert collect(size=1, mode=ExecutionMode.LIVE) == ["event-1", "event-2", "event-3"]


def test_complete_stable_timeline_paging():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        verify_timeline(session)
    engine.dispose()
