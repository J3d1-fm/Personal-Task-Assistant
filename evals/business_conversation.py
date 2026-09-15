#!/usr/bin/env python3
"""Opt-in real Claude checks using synthetic conversations; no Telegram/tracker writes."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))
import telegram_business as b  # noqa: E402


def message(mid, text, out=False):
    return {"id": mid, "text": text, "out": out}


CASES = [
    {
        "name": "request_and_promise",
        "new": [
            message(1, "Как поступят средства, оплати «бэту»"),
            message(2, "Да, помню", True),
            message(3, "Первым делом переведу Нине", True),
            message(4, "Она как раз вернулась", True),
        ],
        "count": 1,
        "new_count": 1,
        "term": "бэту",
    },
    {
        "name": "explicit_clarification",
        "new": [
            message(1, "Оплати «бэту»"),
            message(2, "Под «бэтой» я имею в виду лицензию BetaKit"),
            message(3, "Ок, оплачу завтра", True),
        ],
        "count": 1,
        "new_count": 1,
        "term": "betakit",
    },
    {
        "name": "independent_actions",
        "new": [
            message(1, "Оплати сервер"),
            message(2, "Ок, оплачу", True),
            message(3, "И отдельно нужно отправить отчёт заказчику до пятницы"),
        ],
        "count": 2,
        "new_count": 2,
    },
    {
        "name": "cancelled_request",
        "new": [message(1, "Оплати сервер"), message(2, "Уже не надо, отменили заказ")],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "accepted_followup",
        "context": [message(1, "Отправь отчёт")],
        "prior": [{"source_message_id": 1, "title": "Отправить отчёт", "status": "accepted", "task_id": 42}],
        "new": [message(2, "Да, помню, отправлю вечером", True)],
        "new_count": 0,
    },
    {
        "name": "pending_clarification",
        "context": [message(1, "Оплати лицензию")],
        "prior": [{"source_message_id": 1, "title": "Оплатить лицензию", "status": "pending"}],
        "new": [message(2, "Речь про BetaKit на год")],
        "count": 1,
        "new_count": 0,
        "related": 1,
        "term": "betakit",
    },
]


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    config = SimpleNamespace(business=b.load_business_config())
    if config.business is None:
        raise SystemExit("Requires configured local Business classifier")
    failed = []
    for case in CASES:
        prompt = b.build_analysis_prompt(
            "Synthetic contact",
            case.get("context", []),
            case["new"],
            suggested=[x["source_message_id"] for x in case.get("prior", [])],
            recent_intents=case.get("prior", []),
            lang="ru",
            min_confidence=0.6,
        )
        raw = b._run_claude(config, prompt)
        candidates = b.parse_candidates(raw or "", {x["id"] for x in case["new"]})
        new_count = sum(x.get("existing_source_message_id") is None for x in candidates)
        ok = b._candidate_items(raw or "") is not None and new_count == case["new_count"]
        if "count" in case:
            ok = ok and len(candidates) == case["count"]
        if "term" in case:
            ok = ok and case["term"] in json.dumps(candidates, ensure_ascii=False).lower()
        if "related" in case:
            ok = ok and all(x.get("existing_source_message_id") == case["related"] for x in candidates)
        if case["name"] == "request_and_promise":
            ok = ok and {1, 3} <= set((candidates[0] if candidates else {}).get("source_message_ids", []))
        print(
            json.dumps(
                {
                    "case": case["name"],
                    "pass": ok,
                    "count": len(candidates),
                    "new_count": new_count,
                    "candidates": candidates,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        if not ok:
            failed.append(case["name"])
    print(json.dumps({"passed": len(CASES) - len(failed), "total": len(CASES), "failed": failed}), flush=True)
    return bool(failed)


if __name__ == "__main__":
    raise SystemExit(main())
