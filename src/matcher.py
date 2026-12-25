"""Deterministic weighted job matching engine for Salesforce Developer profile."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from src.models import MatchClassification, MatchResult, RawJob

EXPERIENCE_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:-|to|–|—)\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)",
    re.IGNORECASE,
)
EXPERIENCE_MIN_RE = re.compile(
    r"(?:minimum|min\.?|at\s+least|experience\s*(?:of|:)?|with)\s*(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)",
    re.IGNORECASE,
)
EXPERIENCE_PLUS_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)",
    re.IGNORECASE,
)


class JobMatcher:
    """Evaluates raw job postings against the configured candidate profile."""

    def __init__(self, filters: Dict[str, Any]) -> None:
        self.filters = filters
        self.weights = filters["scoring"]["weights"]
        self.thresholds = filters["scoring"]["thresholds"]
        self.profile = filters["candidate_profile"]
        self.target_titles = [t.lower() for t in filters["target_titles"]]
        self.generic_swe_titles = [t.lower() for t in filters["generic_swe_titles"]]
        self.excluded_keywords = [k.lower() for k in filters["excluded_title_keywords"]]
        self.excluded_only_roles = [r.lower() for r in filters["excluded_only_roles"]]
        self.core_skills = [s.lower() for s in filters["skills"]["core_salesforce"]]
        self.integration_skills = [s.lower() for s in filters["skills"]["integration_and_web"]]
        self.city_aliases: Dict[str, List[str]] = filters["locations"]["cities"]
        self.states = [s.lower() for s in filters["locations"]["states"]]
        self.remote_india = [r.lower() for r in filters["locations"]["remote_india"]]
        self.india_generic = [i.lower() for i in filters["locations"]["india_generic"]]

    def evaluate(self, raw: RawJob, company_locations: str = "") -> MatchResult:
        title_lower = raw.title.strip().lower()
        jd_lower = f"{raw.title}\n{raw.description}".lower()
        reasons: List[str] = []

        # 1. Hard exclusion checks (sales, architect, admin-only, QA-only, BA-only)
        if self._is_excluded_role(title_lower, jd_lower):
            return MatchResult(
                score=0,
                classification=MatchClassification.EXCLUDED,
                should_notify=False,
                is_potential_match=False,
                reasons=["Excluded role type (non-development sales, admin-only, QA-only, BA-only, or senior architect/manager)."],
                extracted_skills=[],
            )

        # 2. Extract skills, experience, location
        extracted_skills = self._extract_skills(jd_lower, raw.skills)
        exp_min, exp_max = self._resolve_experience(raw, jd_lower)
        matched_locs, loc_score, india_unspecified = self._score_location(raw.location, jd_lower, company_locations)

        # 3. Title scoring (max 35)
        title_score, is_salesforce_title, is_generic_swe = self._score_title(title_lower, extracted_skills, jd_lower, reasons)

        # Non-Salesforce generic roles without Salesforce JD signals should be excluded
        if title_score == 0 and not self._has_salesforce_signal(jd_lower, extracted_skills):
            return MatchResult(
                score=0,
                classification=MatchClassification.EXCLUDED,
                should_notify=False,
                is_potential_match=False,
                reasons=["No Salesforce development signal in title or description."],
                extracted_skills=extracted_skills,
                experience_min=exp_min,
                experience_max=exp_max,
                matched_locations=matched_locs,
                india_wide_unspecified=india_unspecified,
            )

        # 4. Skills scoring (max 30)
        skills_score = self._score_skills(extracted_skills, reasons)

        # 5. Experience scoring (max 20)
        exp_score, exp_excluded = self._score_experience(exp_min, exp_max, skills_score, reasons)
        if exp_excluded:
            return MatchResult(
                score=0,
                classification=MatchClassification.EXCLUDED,
                should_notify=False,
                is_potential_match=False,
                reasons=reasons,
                extracted_skills=extracted_skills,
                experience_min=exp_min,
                experience_max=exp_max,
                matched_locations=matched_locs,
                india_wide_unspecified=india_unspecified,
            )

        # 6. Location scoring (max 15)
        if matched_locs:
            reasons.append(f"Preferred location match: {', '.join(matched_locs)}.")
        elif india_unspecified:
            reasons.append("India-wide role (precise city unspecified).")
        elif not raw.location.strip():
            reasons.append("Location not specified in posting; retained for review.")
        else:
            reasons.append(f"Location '{raw.location}' outside primary South India list.")

        # Mandatory certification check (preferential is OK; only flag if strictly mandatory)
        if self._requires_mandatory_certification(jd_lower):
            reasons.append("Note: Posting mentions required Salesforce certification.")

        total_score = min(100, title_score + skills_score + exp_score + loc_score)

        # Requirement 5: Avoid missed opportunities when clearly Salesforce dev & experience missing
        clear_sf_dev = (is_salesforce_title or (is_generic_swe and len(extracted_skills) >= 2)) and len(extracted_skills) >= 1
        if clear_sf_dev and exp_min is None and total_score < self.thresholds["potential"]:
            total_score = self.thresholds["potential"]
            reasons.append("Boosted to Potential match: clear Salesforce development role with unspecified experience.")

        classification = self._classify(total_score)
        should_notify = total_score >= self.thresholds["default_notify"]
        is_potential = self.thresholds["potential"] <= total_score < self.thresholds["good"]

        return MatchResult(
            score=total_score,
            classification=classification,
            should_notify=should_notify,
            is_potential_match=is_potential,
            reasons=reasons,
            extracted_skills=extracted_skills,
            experience_min=exp_min,
            experience_max=exp_max,
            matched_locations=matched_locs,
            india_wide_unspecified=india_unspecified,
        )

    def _is_excluded_role(self, title_lower: str, jd_lower: str) -> bool:
        if any(kw in title_lower for kw in self.excluded_keywords):
            return True
        if title_lower.startswith("hire ") or "hire salesforce" in title_lower:
            return True
        if any(tech in title_lower for tech in (".net ", "dotnet", "java developer", "python developer", "php ", "ios ", "android ")) and "salesforce" not in title_lower:
            return True
        for role in self.excluded_only_roles:
            if role in title_lower and "developer" not in title_lower and "engineer" not in title_lower:
                return True
        # Ordinary non-tech sales job guard
        if "sales" in title_lower and "salesforce" not in title_lower and "sfdc" not in title_lower:
            return True
        return False

    def _has_salesforce_signal(self, jd_lower: str, skills: List[str]) -> bool:
        if "salesforce" in jd_lower or "sfdc" in jd_lower:
            return True
        return any(s in {"apex", "lwc", "lightning web components", "soql", "sosl"} for s in skills)

    def _score_title(
        self,
        title_lower: str,
        skills: List[str],
        jd_lower: str,
        reasons: List[str],
    ) -> Tuple[int, bool, bool]:
        max_pts = int(self.weights["title"])
        for target in self.target_titles:
            if target in title_lower:
                reasons.append(f"Exact/strong target title match ('{target}').")
                return max_pts, True, False

        if ("salesforce" in title_lower or "sfdc" in title_lower) and any(
            kw in title_lower for kw in ("developer", "engineer", "programmer", "technical", "consultant")
        ):
            reasons.append("Salesforce technical role title match.")
            return int(max_pts * 0.9), True, False

        if any(g in title_lower for g in self.generic_swe_titles):
            if "salesforce" in jd_lower or "sfdc" in jd_lower or any(s in {"apex", "lwc", "soql"} for s in skills):
                reasons.append("Generic software engineering title with Salesforce development in description.")
                return int(max_pts * 0.75), False, True
            return 0, False, True

        if "salesforce" in jd_lower and any(s in {"apex", "lwc", "soql"} for s in skills):
            reasons.append("Salesforce development skills found in job description.")
            return int(max_pts * 0.55), False, False

        return 0, False, False

    def _extract_skills(self, jd_lower: str, pre_extracted: List[str]) -> List[str]:
        found: List[str] = []
        seen: set[str] = set()
        for skill in pre_extracted:
            s_norm = skill.strip().lower()
            if s_norm and s_norm not in seen:
                seen.add(s_norm)
                found.append(s_norm)

        for skill in self.core_skills + self.integration_skills:
            pattern = r"\b" + re.escape(skill) + r"\b"
            if re.search(pattern, jd_lower) and skill not in seen:
                seen.add(skill)
                found.append(skill)
        return found

    def _score_skills(self, skills: List[str], reasons: List[str]) -> int:
        max_pts = int(self.weights["skills"])
        core_hits = [s for s in skills if s in self.core_skills]
        integ_hits = [s for s in skills if s in self.integration_skills]

        raw_pts = len(core_hits) * 5 + len(integ_hits) * 3
        score = min(max_pts, raw_pts)
        if skills:
            reasons.append(f"Matched {len(skills)} relevant technical skills ({', '.join(skills[:6])}).")
        else:
            reasons.append("No explicit Salesforce technical skills listed in text.")
        return score

    def _resolve_experience(self, raw: RawJob, jd_lower: str) -> Tuple[Optional[float], Optional[float]]:
        if raw.experience_min is not None or raw.experience_max is not None:
            return raw.experience_min, raw.experience_max

        ranges = EXPERIENCE_RANGE_RE.findall(jd_lower)
        if ranges:
            mins = [float(a) for a, _ in ranges]
            maxs = [float(b) for _, b in ranges]
            return min(mins), max(maxs)

        mins = [float(m) for m in EXPERIENCE_MIN_RE.findall(jd_lower)]
        plus = [float(p) for p in EXPERIENCE_PLUS_RE.findall(jd_lower)]
        all_mins = mins + plus
        if all_mins:
            return min(all_mins), None
        return None, None

    def _score_experience(
        self,
        exp_min: Optional[float],
        exp_max: Optional[float],
        skills_score: int,
        reasons: List[str],
    ) -> Tuple[int, bool]:
        max_pts = int(self.weights["experience"])
        if exp_min is None and exp_max is None:
            reasons.append("Experience requirement not specified (not penalized).")
            return int(max_pts * 0.65), False

        effective_min = exp_min if exp_min is not None else 0.0
        if effective_min > 4.0:
            reasons.append(f"Excluded: strictly requires >4 years experience ({effective_min}+ yrs).")
            return 0, True

        if effective_min <= 3.0:
            reasons.append(f"Experience compatible with ~2 yrs profile ({effective_min}–{exp_max or '+'} yrs).")
            return max_pts, False

        # 3 < effective_min <= 4.0
        if skills_score >= 15:
            reasons.append(f"Stretch experience ({effective_min} yrs) included due to strong skill match.")
            return int(max_pts * 0.7), False

        reasons.append(f"Stretch experience ({effective_min} yrs) with moderate skill overlap.")
        return int(max_pts * 0.4), False

    def _score_location(
        self,
        location_text: str,
        jd_lower: str,
        company_locations: str,
    ) -> Tuple[List[str], int, bool]:
        max_pts = int(self.weights["location"])
        combined = f"{location_text} {company_locations}".lower()
        matched: List[str] = []

        for canonical_city, aliases in self.city_aliases.items():
            if any(re.search(r"\b" + re.escape(alias) + r"\b", combined) for alias in aliases):
                matched.append(canonical_city.title())

        for state in self.states:
            if state in combined:
                matched.append(state.title())

        if any(r in combined or r in jd_lower for r in self.remote_india):
            matched.append("Remote India")

        if matched:
            return list(dict.fromkeys(matched)), max_pts, False

        if any(re.search(r"\b" + re.escape(ind) + r"\b", combined) for ind in self.india_generic):
            return ["India (Unspecified City)"], int(max_pts * 0.7), True

        if not location_text.strip():
            return [], int(max_pts * 0.5), False

        return [], 0, False

    def _requires_mandatory_certification(self, jd_lower: str) -> bool:
        return bool(
            re.search(r"(?:mandatory|must\s+have|required)\s+(?:salesforce\s+)?certification", jd_lower)
        )

    def _classify(self, score: int) -> MatchClassification:
        if score >= self.thresholds["excellent"]:
            return MatchClassification.EXCELLENT
        if score >= self.thresholds["good"]:
            return MatchClassification.GOOD
        if score >= self.thresholds["potential"]:
            return MatchClassification.POTENTIAL
        return MatchClassification.EXCLUDED
