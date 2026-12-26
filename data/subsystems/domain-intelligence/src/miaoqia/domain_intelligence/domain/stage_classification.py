"""Strategy & Chain-of-Responsibility registry for notice stage classification.

Single pure-domain source of truth eliminating duplicated `if/elif/else` stage branching across
`award_lines.py`, `project_ledger_reducer.py`, and `lifecycle.py`.
Zero SQLAlchemy, psycopg, or kernel imports (import-linter R5 safe), zero new compiled regexes.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from miaoqia.sdk import canon as _canon

AwardAmendmentPredicate = Callable[[str, str | None, bool], bool]

_TENDER_NOTICE_TYPES: frozenset[str] = frozenset({
    "tender",
    "prequalification",
    "intent",
    "plan",
    "inquiry",
    "consultation",
    "negotiation",
    "single_source",
    "price_limit",
    "framework",
})

# Table-driven stage lookup: notice_type -> (line_stage, line_rank, reducer_stage, reducer_rank, lifecycle_stage)
_DEFAULT_STAGE_TABLE: Mapping[str, tuple[str, int, str, int, str]] = {
    "contract": ("contract", 3, "contract", 3, "contracted"),
    "acceptance": ("other", -1, "contract", 3, "accepted"),
    "award": ("award", 2, "award", 2, "awarded"),
    "candidate": ("candidate", 1, "candidate", 1, "candidate_published"),
    "amendment": ("other", -1, "tender", 0, "amended"),
    "clarification": ("other", -1, "tender", 0, "amended"),
    "termination": ("other", -1, "ending", -1, "terminated"),
    "failure": ("other", -1, "ending", -1, "failed"),
    "intent": ("tender", 0, "tender", 0, "intent"),
    "plan": ("tender", 0, "tender", 0, "intent"),
    "supplier_enrollment": ("other", -1, "tender", 0, "intent"),
}

_ACCEPTANCE_LIFECYCLE_TABLE: Mapping[str, str] = {
    "failed": "acceptance_failed",
    "partial": "partially_accepted",
}

_VOID_RESULT_TITLE_CUES: tuple[str, ...] = ("流标", "废标")


@dataclass(frozen=True)
class StageClassificationInput:
    """Normalized notice view shared across full domain facts and compact ledger records."""

    notice_type: str
    title: str
    amended_stage: str | None = None
    acceptance_result: str | None = None
    has_award_winner_entry: bool = False
    has_candidate_entry: bool = False

    @classmethod
    def from_fact(
        cls,
        fact: Mapping[str, Any],
        *,
        title_override: str | None = None,
        acceptance_result_override: str | None = None,
    ) -> StageClassificationInput:
        raw_nt = fact.get("notice_type")
        nt = str(raw_nt if raw_nt is not None else "tender").strip().lower()
        if title_override is not None:
            title = title_override
        else:
            t_obj = fact.get("title")
            title = str(t_obj.get("value") or "") if isinstance(t_obj, Mapping) else str(t_obj or "")

        amd_obj = fact.get("amendment")
        amended_stage = (
            str(amd_obj.get("amended_stage") or "").strip().lower() or None
            if isinstance(amd_obj, Mapping)
            else (str(fact.get("amended_stage") or "").strip().lower() or None)
        )

        acc_res = acceptance_result_override
        if acc_res is None:
            acc_obj = fact.get("acceptance")
            if isinstance(acc_obj, Mapping):
                acc_res = str(acc_obj.get("result") or "").strip().lower() or None

        has_aw_win = False
        has_cand = False
        for lot in fact.get("lots") or ():
            if not isinstance(lot, Mapping):
                continue
            for br in lot.get("bid_results") or ():
                if not isinstance(br, Mapping):
                    continue
                br_stage = br.get("stage")
                is_win = br.get("is_winner")
                if is_win is True or (br_stage == "award" and is_win is not False):
                    has_aw_win = True
                if br_stage == "candidate":
                    has_cand = True
            if lot.get("winners"):
                has_aw_win = True

        return cls(
            notice_type=nt,
            title=title,
            amended_stage=amended_stage,
            acceptance_result=acc_res,
            has_award_winner_entry=has_aw_win,
            has_candidate_entry=has_cand,
        )

    @classmethod
    def from_ledger_record(cls, rec: Mapping[str, Any]) -> StageClassificationInput:
        nt = str(rec.get("nt") or "tender").strip().lower()
        title = str(rec.get("t") or "")
        amd_obj = rec.get("amd")
        amended_stage = (
            str(amd_obj.get("amended_stage") or "").strip().lower() or None
            if isinstance(amd_obj, Mapping)
            else None
        )
        has_aw_win = False
        has_cand = False
        for lot in rec.get("lots") or ():
            if not isinstance(lot, Mapping):
                continue
            for br in lot.get("br") or ():
                if not isinstance(br, Mapping):
                    continue
                bst = br.get("st")
                iw = br.get("iw")
                if iw is True or (bst == "award" and iw is not False):
                    has_aw_win = True
                if bst == "candidate":
                    has_cand = True
            if lot.get("ws"):
                has_aw_win = True
        return cls(
            notice_type=nt,
            title=title,
            amended_stage=amended_stage,
            has_award_winner_entry=has_aw_win,
            has_candidate_entry=has_cand,
        )


@dataclass(frozen=True)
class StageDecision:
    """Unified classification output consumed by line extractors, ledger reducer, and lifecycle."""

    line_stage: str
    line_stage_rank: int
    reducer_stage: str
    reducer_stage_rank: int
    lifecycle_stage: str
    effective_member_type: str
    is_non_award_rejection: bool = False
    is_void_failure: bool = False


class StageClassificationStrategy(Protocol):
    """Single rule in the notice-stage Chain of Responsibility."""

    def try_classify(
        self,
        inp: StageClassificationInput,
        is_award_amend: AwardAmendmentPredicate,
    ) -> StageDecision | None: ...


class NonAwardRejectionStageStrategy:
    """Demote `未入围公示` / rejected-bidder notices mislabeled as award/contract (`F-05`)."""

    def try_classify(
        self,
        inp: StageClassificationInput,
        is_award_amend: AwardAmendmentPredicate,
    ) -> StageDecision | None:
        if inp.notice_type in ("award", "contract") and inp.title and _canon.is_non_award_rejection_title(inp.title):
            return StageDecision(
                line_stage="other",
                line_stage_rank=-1,
                reducer_stage="other",
                reducer_stage_rank=-1,
                lifecycle_stage="announced",
                effective_member_type="other",
                is_non_award_rejection=True,
            )
        return None


class VoidedAwardNoticeStageStrategy:
    """Demote mistyped `notice_type='award'` notices with `流标/废标` title and zero winners for line extraction."""

    def try_classify(
        self,
        inp: StageClassificationInput,
        is_award_amend: AwardAmendmentPredicate,
    ) -> StageDecision | None:
        if (
            inp.notice_type == "award"
            and not inp.has_award_winner_entry
            and any(cue in inp.title for cue in _VOID_RESULT_TITLE_CUES)
        ):
            return StageDecision(
                line_stage="other",
                line_stage_rank=-1,
                reducer_stage="award",
                reducer_stage_rank=2,
                lifecycle_stage="awarded",
                effective_member_type="award",
                is_void_failure=True,
            )
        return None


class AmendmentStageStrategy:
    """Promote result-modifying amendments to award/candidate; keep ordinary amendments open."""

    def try_classify(
        self,
        inp: StageClassificationInput,
        is_award_amend: AwardAmendmentPredicate,
    ) -> StageDecision | None:
        if inp.notice_type != "amendment":
            return None
        if is_award_amend(inp.title, inp.amended_stage, inp.has_award_winner_entry):
            return StageDecision(
                line_stage="award",
                line_stage_rank=2,
                reducer_stage="award",
                reducer_stage_rank=3,
                lifecycle_stage="awarded",
                effective_member_type="award",
            )
        if inp.has_candidate_entry:
            return StageDecision(
                line_stage="candidate",
                line_stage_rank=1,
                reducer_stage="tender",
                reducer_stage_rank=0,
                lifecycle_stage="amended",
                effective_member_type="amendment",
            )
        return None


class AcceptanceStageStrategy:
    """Table-driven lifecycle mapping for contract acceptance notices."""

    def try_classify(
        self,
        inp: StageClassificationInput,
        is_award_amend: AwardAmendmentPredicate,
    ) -> StageDecision | None:
        if inp.notice_type != "acceptance":
            return None
        lc = _ACCEPTANCE_LIFECYCLE_TABLE.get(inp.acceptance_result or "", "accepted")
        return StageDecision(
            line_stage="other",
            line_stage_rank=-1,
            reducer_stage="contract",
            reducer_stage_rank=3,
            lifecycle_stage=lc,
            effective_member_type="acceptance",
        )


class TableDrivenDefaultStageStrategy:
    """Fallback dictionary lookup eliminating multi-branch `if/elif` chains."""

    def try_classify(
        self,
        inp: StageClassificationInput,
        is_award_amend: AwardAmendmentPredicate,
    ) -> StageDecision | None:
        nt = inp.notice_type
        entry = _DEFAULT_STAGE_TABLE.get(nt)
        if entry is not None:
            l_stg, l_rk, r_stg, r_rk, lc_stg = entry
            return StageDecision(
                line_stage=l_stg,
                line_stage_rank=l_rk,
                reducer_stage=r_stg,
                reducer_stage_rank=r_rk,
                lifecycle_stage=lc_stg,
                effective_member_type=nt,
            )
        if nt in _TENDER_NOTICE_TYPES:
            return StageDecision(
                line_stage="tender",
                line_stage_rank=0,
                reducer_stage="tender",
                reducer_stage_rank=0,
                lifecycle_stage="announced",
                effective_member_type=nt,
            )
        return StageDecision(
            line_stage="other",
            line_stage_rank=-1,
            reducer_stage="tender",
            reducer_stage_rank=0,
            lifecycle_stage="announced" if not nt else "",
            effective_member_type=nt or "tender",
        )


class NoticeStageClassifier:
    """Composable Chain-of-Responsibility classifier for notice stages."""

    def __init__(self, strategies: Sequence[StageClassificationStrategy] | None = None) -> None:
        self._strategies: tuple[StageClassificationStrategy, ...] = tuple(
            strategies
            or (
                NonAwardRejectionStageStrategy(),
                VoidedAwardNoticeStageStrategy(),
                AmendmentStageStrategy(),
                AcceptanceStageStrategy(),
                TableDrivenDefaultStageStrategy(),
            )
        )

    def classify(
        self,
        inp: StageClassificationInput,
        *,
        is_award_amend: AwardAmendmentPredicate,
    ) -> StageDecision:
        for strategy in self._strategies:
            decision = strategy.try_classify(inp, is_award_amend)
            if decision is not None:
                return decision
        return TableDrivenDefaultStageStrategy().try_classify(inp, is_award_amend)  # type: ignore[return-value]


DEFAULT_STAGE_CLASSIFIER = NoticeStageClassifier()
