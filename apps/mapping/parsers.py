import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Optional

from x12sdk.io import X12SegmentReader

# HL03 hierarchical level codes in a 271
LEVELS = {'20': 'payer', '21': 'provider', '22': 'subscriber', '23': 'dependent'}
# NM101 entity codes we treat as the "headline" party for a loop
PARTY_CODES = {'PR': 'payer', 'IL': 'subscriber', '03': 'dependent'}


def _el(fields: list[str], n: int) -> Optional[str]:
    """Return element n (1-based, e.g. 3 for NM103) or None if empty/missing."""
    try:
        return fields[n] or None
    except IndexError:
        return None


def _dec(value: Optional[str]) -> Optional[Decimal]:
    try:
        return Decimal(value) if value else None
    except InvalidOperation:
        return None


@dataclass
class Party:
    role: str  # payer / subscriber / dependent
    name: Optional[str] = None  # last name or organization name
    first_name: Optional[str] = None
    id_qualifier: Optional[str] = None
    id: Optional[str] = None


@dataclass
class Dated:
    qualifier: str  # DTP01, e.g. 346 = plan begin
    format: Optional[str]  # DTP02, e.g. D8 or RD8
    value: Optional[str]  # DTP03


@dataclass
class Benefit:
    applies_to: Optional[str]  # subscriber / dependent
    code: Optional[str]  # EB01, e.g. 1 = active, 6 = inactive, B = copay
    coverage_level: Optional[str]  # EB02, e.g. IND / FAM
    service_types: list[str]  # EB03, e.g. 30 = health benefit plan coverage
    insurance_type: Optional[str]  # EB04
    plan_description: Optional[str]  # EB05
    time_period: Optional[str]  # EB06
    amount: Optional[Decimal]  # EB07
    percent: Optional[Decimal]  # EB08
    dates: list[Dated] = field(default_factory=list)


@dataclass
class EligibilityError:
    applies_to: Optional[str]
    reject_reason: Optional[str]  # AAA03
    follow_up: Optional[str]  # AAA04


@dataclass
class EligibilityResponse:
    control_number: Optional[str] = None  # ST02
    trace_number: Optional[str] = None  # TRN02
    parties: list[Party] = field(default_factory=list)
    dates: list[Dated] = field(default_factory=list)
    benefits: list[Benefit] = field(default_factory=list)
    errors: list[EligibilityError] = field(default_factory=list)


class EligibilityParser:
    """271 file -> list[EligibilityResponse] -> dict / JSON."""

    # ---- parsing -------------------------------------------------------
    def parse_file(self, path: str | Path) -> list[EligibilityResponse]:
        with X12SegmentReader(str(path)) as reader:
            return self.parse_segments(reader.segments())

    def parse_segments(self, segments: Iterable[tuple[str, list[str]]]) -> list[EligibilityResponse]:
        responses: list[EligibilityResponse] = []
        current: Optional[EligibilityResponse] = None
        level: Optional[str] = None
        last_benefit: Optional[Benefit] = None

        for name, f in segments:
            if name == 'ST':
                # Skip anything that isn't a 271 (e.g. a 999 in the same file)
                if _el(f, 1) == '271':
                    current = EligibilityResponse(control_number=_el(f, 2))
                    responses.append(current)
                else:
                    current = None
                level, last_benefit = None, None
                continue
            if current is None:
                continue

            if name == 'HL':
                level = LEVELS.get(_el(f, 3) or '')
                last_benefit = None
            elif name == 'TRN':
                current.trace_number = _el(f, 2)
            elif name == 'NM1' and last_benefit is None:
                # Only before the first EB of a member: NM1 inside a benefit
                # loop (2120) describes a related entity, not the member.
                role = PARTY_CODES.get(_el(f, 1) or '')
                if role:
                    current.parties.append(
                        Party(
                            role=role,
                            name=_el(f, 3),
                            first_name=_el(f, 4),
                            id_qualifier=_el(f, 8),
                            id=_el(f, 9),
                        )
                    )
            elif name == 'EB':
                last_benefit = Benefit(
                    applies_to=level,
                    code=_el(f, 1),
                    coverage_level=_el(f, 2),
                    # EB03 can repeat; ^ is the usual repetition separator (ISA11)
                    service_types=(_el(f, 3) or '').split('^') if _el(f, 3) else [],
                    insurance_type=_el(f, 4),
                    plan_description=_el(f, 5),
                    time_period=_el(f, 6),
                    amount=_dec(_el(f, 7)),
                    percent=_dec(_el(f, 8)),
                )
                current.benefits.append(last_benefit)
            elif name == 'DTP':
                dated = Dated(qualifier=_el(f, 1) or '', format=_el(f, 2), value=_el(f, 3))
                # After an EB, dates belong to that benefit; before, to the response
                (last_benefit.dates if last_benefit else current.dates).append(dated)
            elif name == 'AAA':
                current.errors.append(
                    EligibilityError(
                        applies_to=level,
                        reject_reason=_el(f, 3),
                        follow_up=_el(f, 4),
                    )
                )
            elif name == 'SE':
                current, level, last_benefit = None, None, None

        return responses

    # ---- transforming --------------------------------------------------
    @staticmethod
    def to_dicts(responses: list[EligibilityResponse]) -> list[dict]:
        return [asdict(r) for r in responses]

    @classmethod
    def to_json(cls, responses: list[EligibilityResponse], **kwargs) -> str:
        # default=str serializes Decimal exactly (no float rounding)
        return json.dumps(cls.to_dicts(responses), default=str, **kwargs)
