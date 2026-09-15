#!/usr/bin/env python3
"""Opt-in real Claude checks using synthetic conversations; no Telegram/tracker writes."""

import argparse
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
    {
        "name": "answered_with_attachment",
        "new": [
            message(1, "Напиши, какая именно ошибка у тестировщика"),
            message(2, "Connection refused или что-то другое?"),
            message(3, "Timeout", True),
            message(4, "[фото]", True),
        ],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "answered_in_text",
        "new": [message(1, "Пришли адрес встречи"), message(2, "Лесная, 12, офис 3", True)],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "future_promise_is_open",
        "new": [message(1, "Напиши код ошибки"), message(2, "Хорошо, посмотрю и пришлю вечером", True)],
        "count": 1,
        "new_count": 1,
    },
    {
        "name": "partial_answer_leaves_logs",
        "new": [message(1, "Пришли код ошибки и логи"), message(2, "Код 503. Логи пришлю позже", True)],
        "count": 1,
        "new_count": 1,
        "title_term": "лог",
        "title_absent": "код",
    },
    {
        "name": "unrelated_reply_is_not_completion",
        "new": [message(1, "Пришли отчёт"), message(2, "Я сейчас в дороге", True)],
        "count": 1,
        "new_count": 1,
    },
    {
        "name": "pending_request_fulfilled_later",
        "context": [message(1, "Пришли адрес встречи")],
        "prior": [{"source_message_id": 1, "title": "Прислать адрес встречи", "status": "pending"}],
        "new": [message(2, "Лесная, 12, офис 3", True)],
        "count": 1,
        "new_count": 0,
        "related": 1,
        "state": "fulfilled",
    },
    {
        "name": "answered_then_independent_request",
        "new": [message(1, "Какой код ошибки?"), message(2, "503", True), message(3, "Спасибо. Ещё пришли мне логи")],
        "count": 1,
        "new_count": 1,
        "title_term": "лог",
        "title_absent": "код",
    },
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=[case["name"] for case in CASES])
    args = parser.parse_args()
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    config = SimpleNamespace(business=b.load_business_config())
    if config.business is None:
        raise SystemExit("Requires configured local Business classifier")
    failed = []
    selected = [case for case in CASES if not args.case or case["name"] in args.case]
    for case in selected:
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
        new_count = sum(x.get("existing_source_message_id") is None and x.get("state") == "open" for x in candidates)
        items = b._candidate_items(raw or "")
        ok = (
            items is not None
            and all(b._valid_candidate_shape(x, {m["id"] for m in case["new"]}) for x in items)
            and new_count == case["new_count"]
        )
        if "count" in case:
            ok = ok and len(candidates) == case["count"]
        if "term" in case:
            ok = ok and case["term"] in json.dumps(candidates, ensure_ascii=False).lower()
        if "related" in case:
            ok = ok and all(x.get("existing_source_message_id") == case["related"] for x in candidates)
        if "state" in case:
            ok = ok and all(x.get("state") == case["state"] for x in candidates)
        titles = " ".join(x["title"] for x in candidates).lower()
        if "title_term" in case:
            ok = ok and case["title_term"] in titles
        if "title_absent" in case:
            ok = ok and case["title_absent"] not in titles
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
    print(json.dumps({"passed": len(selected) - len(failed), "total": len(selected), "failed": failed}), flush=True)
    return bool(failed)


if __name__ == "__main__":
    raise SystemExit(main())
